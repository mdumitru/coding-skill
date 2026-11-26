#!/usr/bin/env python3
"""Finish a faur task: context, dry-run, owned preview teardown, then the real faur finish.

With --remove (a task already shipped as a PR), the faur step is
`faur worktree remove` instead: the worktree goes away without integration.
After the worktree is verifiably gone, the task's completed plan and its
execution journal move into `_plans/completed/`.

Self-contained by design: it reads the documented generic runtime records and
hostname registry itself and never imports another skill. A teardown failure
blocks the real finish and keeps the worktree and its recovery state.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

LOGGER = logging.getLogger('finish')
SCHEMA_VERSION = 1
TOOLS_DIR = 'worktree-tools'
PROTOCOL_FILE = 'protocol.json'
FAUR_RUNS = '_runs'
RECORD_FILE = 'runtime.json'
RUNTIME_ENV = 'WORKTREE_RUNTIME_ID'
PLANS_DIR = '_plans'
COMPLETED_DIR = 'completed'
STATE_DIR = '.state'
STATE_SUFFIXES = ('.json', '.run.json')
FENCE = re.compile(r'^\s*(```|~~~)')
PENDING_CHECKBOX = re.compile(r'^(?:  )?- \[ \] \S')
WORKTREE_FIELD = re.compile(r'^Worktree:\s*`?([^`\s]+)`?\s*$')
SLUG_RE = re.compile(r'^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$')
RECORD_FIELDS = ('schema_version', 'runtime_id', 'plan_slug', 'hostname', 'task_id', 'worktree', 'common_dir', 'adapter',
                 'state_dir', 'phase', 'pairing', 'start_args', 'services', 'updated_at', 'error')
RECORD_PHASES = frozenset({'starting', 'running', 'stopping', 'stopped', 'failed', 'tearing-down', 'torn-down'})
MAX_JSON_BYTES = 256 * 1024
MAX_TEXT = 4000
SECRET_TEXT = re.compile(r'(?i)\b(password|passwd|secret|token|api[-_]?key|authorization|cookie)\b(\s*[=:]\s*)("[^"]*"|\S+)')
DEFAULT_TIMEOUT = 600.0


class FinishError(Exception):
    """Finish cannot safely proceed; state is preserved for recovery."""


@dataclass(frozen=True)
class TaskFacts:
    name: str
    task_id: str
    path: Path
    root: Path
    common_dir: str


@dataclass
class Record:
    schema_version: int
    runtime_id: str
    plan_slug: str
    hostname: str
    task_id: str
    worktree: str
    common_dir: str
    adapter: str
    state_dir: str
    phase: str
    pairing: str | None = None
    start_args: list[str] = field(default_factory=list)
    services: list[dict[str, object]] = field(default_factory=list)
    updated_at: str = ''
    error: str | None = None


# ----------------------------------------------------------------- pure rules


def bounded(text: str, limit: int = MAX_TEXT) -> str:
    scrubbed = SECRET_TEXT.sub(r'\1\2<redacted>', text)
    return scrubbed if len(scrubbed) <= limit else scrubbed[:limit] + '...'


def runtime_id_for(common_dir: str, task_id: str, plan_slug: str) -> str:
    """Must equal the task-workflow derivation; contract tests pin both."""
    return 'rt-' + hashlib.sha256(f'{common_dir}\0{task_id}\0{plan_slug}'.encode()).hexdigest()[:20]


def parse_record(data: object, location: Path) -> Record:
    """Strictly parse a generic runtime record; malformed manifests never run commands."""
    if not isinstance(data, dict) or set(data) - set(RECORD_FIELDS) or data.get('schema_version') != SCHEMA_VERSION or type(data.get('schema_version')) is not int:
        raise FinishError(f'malformed or incompatible runtime record {location}; preserved for review')
    try:
        record = Record(**data)
    except TypeError as exc:
        raise FinishError(f'malformed runtime record {location}: {exc}') from exc
    strings = ('runtime_id', 'plan_slug', 'hostname', 'task_id', 'worktree', 'common_dir', 'adapter', 'state_dir', 'phase')
    if (any(not isinstance(getattr(record, n), str) for n in strings) or record.phase not in RECORD_PHASES
            or not SLUG_RE.fullmatch(record.plan_slug) or not SLUG_RE.fullmatch(record.adapter)
            or not isinstance(record.start_args, list) or any(not isinstance(a, str) for a in record.start_args)):
        raise FinishError(f'malformed runtime record {location}; preserved for review')
    return record


def ownership_error(record: Record, task: TaskFacts, directory: Path) -> str | None:
    """None when the record is fully consistent with this task; otherwise why it is unsafe."""
    expected = {
        'hostname': f'{record.plan_slug}.localhost',
        'runtime_id': runtime_id_for(task.common_dir, task.task_id, record.plan_slug),
        'worktree': str(task.path),
        'common_dir': task.common_dir,
        'state_dir': str(directory / 'state'),
    }
    if directory.name != record.plan_slug:
        return f'record {directory} names plan {record.plan_slug}'
    for key, value in expected.items():
        if getattr(record, key) != value:
            return f'record {directory} has inconsistent {key}'
    return None


def teardown_argv(executable: Path, record: Record) -> list[str]:
    return [str(executable), '--plan-slug', record.plan_slug, '--hostname', record.hostname, '--task-id', record.task_id,
            '--state-dir', record.state_dir, '--json', '--teardown']


def response_error(data: object, record: Record) -> str | None:
    """Teardown counts only when the owner adapter confirms stopped/absent for this runtime."""
    if not isinstance(data, dict) or type(data.get('schema_version')) is not int or data.get('schema_version') != SCHEMA_VERSION:
        return 'incompatible teardown response schema'
    if data.get('operation') != 'stop':
        return 'teardown response names another operation'
    for key in ('plan_slug', 'task_id', 'worktree', 'runtime_id'):
        if data.get(key) != getattr(record, key):
            return f'teardown response {key} does not match the runtime'
    if data.get('success') is not True or data.get('status') not in {'stopped', 'absent'}:
        readiness = data.get('readiness')
        detail = readiness.get('detail', '') if isinstance(readiness, dict) else ''
        return f'adapter did not confirm teardown (status {data.get("status")!r}): {bounded(str(detail), 500)}'
    return None


def plan_pending(content: str) -> bool:
    """True when any task or group checkbox outside fenced examples is unchecked."""
    fenced = False
    for line in content.splitlines():
        if FENCE.match(line):
            fenced = not fenced
        elif not fenced and PENDING_CHECKBOX.match(line):
            return True
    return False


def plan_worktree(content: str) -> str | None:
    fenced = False
    for line in content.splitlines():
        if FENCE.match(line):
            fenced = not fenced
        elif not fenced and (match := WORKTREE_FIELD.match(line)):
            return match[1]
    return None


# -------------------------------------------------------------------- effects


def atomic_write(path: Path, content: str) -> None:
    if path.is_symlink():
        raise FinishError(f'refusing symlink state destination: {path}')
    fd, name = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def exclusive_lock(lock: Path, description: str) -> Iterator[None]:
    if lock.is_symlink():
        raise FinishError(f'refusing symlink lock: {lock}')
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise FinishError(f'{description} is locked: {lock}; inspect its PID and preserve evidence before removing a stale lock') from exc
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump({'pid': os.getpid(), 'owner': 'finish'}, stream)
        yield
    finally:
        lock.unlink()


def read_json(path: Path, description: str) -> object:
    if path.is_symlink() or not path.is_file():
        raise FinishError(f'{description} is missing or not a regular file: {path}')
    try:
        text = path.read_text(encoding='utf-8')
        if len(text.encode()) > MAX_JSON_BYTES:
            raise FinishError(f'{description} is too large: {path}')
        return json.loads(text)
    except (OSError, UnicodeError, ValueError) as exc:
        raise FinishError(f'cannot read {description} {path}: {exc}; preserved for review') from exc


def run_faur(runner: list[str], cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run([*runner, *args], cwd=cwd, capture_output=True, text=True)
    except OSError as exc:
        raise FinishError(f'faur unavailable: {exc}; install a version supporting context JSON or pass --faur-argv') from exc


def task_facts(runner: list[str], cwd: Path, name: str) -> TaskFacts:
    """Consume faur's immutable task record from version-1 context JSON."""
    result = run_faur(runner, cwd, 'context', name, '--json')
    try:
        data = json.loads(result.stdout)
    except ValueError as exc:
        raise FinishError(f'faur context lacks the JSON contract: {bounded(result.stderr.strip() or result.stdout.strip())}') from exc
    if not isinstance(data, dict) or type(data.get('schema_version')) is not int or data['schema_version'] != 1 or data.get('command') != 'context':
        raise FinishError('unsupported faur context schema; require schema_version 1')
    if result.returncode or data.get('ok') is not True:
        raise FinishError(f'faur context {name} failed: {bounded(str(data.get("error") or result.stderr.strip()))}')
    workspace, worktree, task = data.get('workspace'), data.get('worktree'), data.get('task')
    if not isinstance(workspace, dict) or not isinstance(worktree, dict) or not isinstance(task, dict):
        raise FinishError('faur context is missing workspace/worktree/task objects')
    if task.get('status') != 'valid' or not isinstance(task.get('record'), dict):
        raise FinishError(f'{name} has no valid faur task record ({task.get("status")}); preview teardown needs an immutable task ID')
    record = task['record']
    task_id, path, root, common = record.get('task_id'), worktree.get('path'), workspace.get('root'), workspace.get('common_dir')
    if not all(isinstance(v, str) and v for v in (task_id, path, root, common)):
        raise FinishError('faur context lacks task ID, worktree path, or workspace identity')
    resolved = Path(path).resolve()
    if str(resolved) != path or not resolved.is_dir() or worktree.get('name') != name:
        raise FinishError('faur worktree path is not canonical and present')
    if str(Path(root).resolve()) != root or Path(common).resolve() != Path(root) / '.bare':
        raise FinishError('faur workspace root/common directory is not canonical')
    return TaskFacts(name, str(task_id), resolved, Path(root), str(common))


def faur_finish(runner: list[str], cwd: Path, name: str, branch: str | None, *, dry_run: bool, remove: bool = False) -> str:
    """Run faur finish, or faur remove (no integration; safe branch delete) for a task shipped as a PR."""
    if remove:
        args = ['remove', name, *(['--dry-run'] if dry_run else [])]
    else:
        args = ['finish', name, *(['--branch', branch] if branch else []), *(['--dry-run'] if dry_run else [])]
    result = run_faur(runner, cwd, *args)
    output = bounded((result.stdout + result.stderr).strip())
    if result.returncode:
        raise FinishError(f'faur {" ".join(args)} failed (exit {result.returncode}): {output}')
    return output


def owned_records(task: TaskFacts) -> list[tuple[Path, Record]]:
    """Every runtime record of this task; unreadable records block finish rather than being skipped."""
    runs = task.root / FAUR_RUNS
    if runs.is_symlink():
        raise FinishError(f'refusing symlinked runtime directory: {runs}')
    if not runs.exists():
        return []
    owned: list[tuple[Path, Record]] = []
    for directory in sorted(runs.iterdir()):
        location = directory / RECORD_FILE
        if directory.is_symlink() or location.is_symlink():
            raise FinishError(f'refusing symlinked runtime state: {directory}')
        if not directory.is_dir() or not location.exists():
            continue
        record = parse_record(read_json(location, 'runtime record'), location)
        if record.task_id != task.task_id:
            continue
        error = ownership_error(record, task, directory)
        if error:
            raise FinishError(f'{error}; refusing to run commands from an inconsistent manifest')
        owned.append((directory, record))
    return owned


def stop_executable(task: TaskFacts) -> Path:
    """Resolve the adapter from the validated task root, never from a manifest path."""
    tools = task.path / TOOLS_DIR
    for path in (tools, tools / 'stop', tools / PROTOCOL_FILE):
        if path.is_symlink():
            raise FinishError(f'refusing symlinked adapter path: {path}')
    executable = tools / 'stop'
    if not executable.resolve().is_relative_to(task.path) or not executable.is_file() or not os.access(executable, os.X_OK):
        raise FinishError(f'missing required lifecycle tool {TOOLS_DIR}/stop in {task.path}; cannot tear down the preview')
    return executable


def adapter_kind(task: TaskFacts) -> str:
    data = read_json(task.path / TOOLS_DIR / PROTOCOL_FILE, 'preview protocol')
    if not isinstance(data, dict) or type(data.get('schema_version')) is not int or data.get('schema_version') != SCHEMA_VERSION:
        raise FinishError(f'incompatible preview protocol in {task.path}; require schema_version {SCHEMA_VERSION}')
    kind = data.get('adapter')
    if not isinstance(kind, str) or not SLUG_RE.fullmatch(kind):
        raise FinishError('preview protocol adapter kind is malformed')
    return kind


def registry_dir(environment: Mapping[str, str] | None = None) -> Path:
    """Same location as the task-workflow writer; contract tests pin both."""
    env = os.environ if environment is None else environment
    raw = env.get('XDG_STATE_HOME', '')
    base = Path(raw) if raw and Path(raw).is_absolute() else Path(env.get('HOME') or Path.home()) / '.local' / 'state'
    return base / 'coding-skill' / 'preview-hostnames'


def lanes_dir(common_dir: str, slug: str, environment: Mapping[str, str] | None = None) -> Path:
    """Same location as task-workflow's lane worktrees (`<lanes-root>/<repo-digest>/<slug>`); contract tests pin both."""
    env = os.environ if environment is None else environment
    raw = env.get('XDG_STATE_HOME', '')
    base = Path(raw) if raw and Path(raw).is_absolute() else Path(env.get('HOME') or Path.home()) / '.local' / 'state'
    digest = hashlib.sha256(str(Path(common_dir).resolve()).encode()).hexdigest()[:16]
    return base.resolve() / 'coding-skill' / 'lanes' / digest / slug


def live_lanes(task: TaskFacts, archive: PlanArchive | None) -> list[str]:
    """In-flight lanes of the located plan journal and leftover lane directories, by name."""
    if archive is None:
        return []
    problems: list[str] = []
    journal = archive.plan.parent / STATE_DIR / f'{archive.slug}.json'
    if journal.is_file() and not journal.is_symlink():
        try:
            data = json.loads(journal.read_text(encoding='utf-8'))
        except (OSError, UnicodeError, ValueError) as exc:
            raise FinishError(f'cannot read the execution journal {journal} to check for lanes: {exc}') from exc
        lanes = data.get('lanes') if isinstance(data, dict) else None
        if isinstance(lanes, dict) and lanes:
            problems.append(f'in-flight lanes {", ".join(sorted(lanes))}')
    directory = lanes_dir(task.common_dir, archive.slug)
    if directory.is_dir() and (names := sorted(p.name for p in directory.iterdir())):
        problems.append(f'leftover lane directories in {directory}: {", ".join(names)}')
    return problems


def release_claim(record: Record) -> None:
    """Remove only this runtime's claim; foreign or corrupt registries are preserved and reported."""
    registry = registry_dir()
    path = registry / f'{record.hostname}.json'
    if registry.is_symlink() or not path.exists():
        return
    with exclusive_lock(registry / f'{record.hostname}.lock', f'hostname {record.hostname}'):
        data = read_json(path, 'hostname claims')
        if not isinstance(data, dict) or data.get('schema_version') != SCHEMA_VERSION or data.get('hostname') != record.hostname or not isinstance(data.get('claims'), list):
            raise FinishError(f'corrupt hostname registry {path}; preserved for review')
        claims = data['claims']
        if any(not isinstance(c, dict) for c in claims):
            raise FinishError(f'corrupt hostname registry {path}; preserved for review')
        own = [c for c in claims if c.get('runtime_id') == record.runtime_id]
        if any(c.get('task_id') != record.task_id for c in own):
            raise FinishError(f'hostname claim for {record.runtime_id} belongs to a foreign task')
        remaining = [c for c in claims if c.get('runtime_id') != record.runtime_id]
        if not own:
            return
        if remaining:
            atomic_write(path, json.dumps({**data, 'claims': remaining}, sort_keys=True, indent=2) + '\n')
        else:
            path.unlink()


@dataclass(frozen=True)
class PlanArchive:
    slug: str
    plan: Path
    destination: Path
    skip: str | None = None


def journal_path_of(journal: Path) -> str | None:
    """The worktree path an execution journal recorded, or None when unreadable or absent."""
    if journal.is_symlink() or not journal.is_file():
        return None
    try:
        data = json.loads(journal.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, ValueError):
        return None
    identity = data.get('identity') if isinstance(data, dict) else None
    path = identity.get('path') if isinstance(identity, dict) else None
    return path if isinstance(path, str) else None


def find_plan(task: TaskFacts) -> PlanArchive | None:
    """Locate this task's plan: by journal identity path, else by its Worktree: field."""
    plans = task.root / PLANS_DIR
    if plans.is_symlink() or not plans.is_dir():
        return None
    slug = next((j.name.removesuffix('.json') for j in sorted((plans / STATE_DIR).glob('*.json'))
                 if not j.name.endswith('.run.json') and journal_path_of(j) == str(task.path)), None)
    if slug is None:
        for candidate in sorted(plans.glob('*.md')):
            try:
                if candidate.is_file() and not candidate.is_symlink() and plan_worktree(candidate.read_text(encoding='utf-8')) == task.name:
                    slug = candidate.stem
                    break
            except (OSError, UnicodeError):
                continue
    if slug is None or not SLUG_RE.fullmatch(slug):
        return None
    plan = plans / f'{slug}.md'
    destination = plans / COMPLETED_DIR / plan.name
    if plan.is_symlink() or not plan.is_file():
        return PlanArchive(slug, plan, destination, 'plan is not a regular file')
    try:
        pending = plan_pending(plan.read_text(encoding='utf-8'))
    except (OSError, UnicodeError) as exc:
        return PlanArchive(slug, plan, destination, f'plan is unreadable: {exc}')
    if pending:
        return PlanArchive(slug, plan, destination, 'plan has pending tasks or groups')
    if (plans / STATE_DIR / f'{slug}.lock').exists():
        return PlanArchive(slug, plan, destination, 'plan is locked')
    if (plans / COMPLETED_DIR).is_symlink():
        raise FinishError(f'refusing symlinked completed-plan directory: {plans / COMPLETED_DIR}')
    for source, target in archive_moves(plans, slug):
        if source.exists() and (target.exists() or target.is_symlink()):
            raise FinishError(f'completed plan destination already exists: {target}; rename or remove it before finishing')
    return PlanArchive(slug, plan, destination)


def archive_moves(plans: Path, slug: str) -> list[tuple[Path, Path]]:
    completed = plans / COMPLETED_DIR
    return [(plans / f'{slug}.md', completed / f'{slug}.md'),
            *((plans / STATE_DIR / f'{slug}{s}', completed / STATE_DIR / f'{slug}{s}') for s in STATE_SUFFIXES)]


def archive_plan(archive: PlanArchive) -> dict[str, object]:
    """Move the plan and its journal into _plans/completed/ without ever overwriting."""
    plans = archive.plan.parent
    moved: list[str] = []
    try:
        (plans / COMPLETED_DIR / STATE_DIR).mkdir(parents=True, exist_ok=True)
        for source, target in archive_moves(plans, archive.slug):
            if source.is_symlink() or not source.is_file():
                continue
            os.link(source, target)  # fails instead of replacing an existing archive
            source.unlink()
            moved.append(str(target))
    except OSError as exc:
        LOGGER.warning('plan %s was not fully archived: %s', archive.slug, exc)
        return {'plan': archive.slug, 'result': 'failed', 'error': bounded(str(exc)), 'moved': moved}
    return {'plan': archive.slug, 'result': 'archived', 'destination': str(archive.destination), 'moved': moved}


def save_record(location: Path, record: Record) -> None:
    record.updated_at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    atomic_write(location, json.dumps(asdict(record), sort_keys=True, indent=2) + '\n')


def teardown(task: TaskFacts, directory: Path, record: Record, *, timeout: float) -> dict[str, object]:
    """Quiesce and delete one owned runtime through the repository's stop --teardown."""
    location = directory / RECORD_FILE
    with exclusive_lock(directory / 'runtime.lock', f'preview runtime {record.plan_slug}'):
        record = parse_record(read_json(location, 'runtime record'), location)
        if ownership_error(record, task, directory) or record.task_id != task.task_id:
            raise FinishError(f'runtime record {location} changed ownership during finish')
        if record.phase == 'torn-down':
            release_claim(record)
            return {'runtime_id': record.runtime_id, 'plan_slug': record.plan_slug, 'result': 'already torn down'}
        executable = stop_executable(task)
        kind = adapter_kind(task)
        if kind != record.adapter:
            raise FinishError(f'repository adapter {kind} differs from recorded {record.adapter}; teardown blocked')
        record.phase, record.error = 'tearing-down', None
        save_record(location, record)
        started = time.monotonic()
        try:
            result = subprocess.run(teardown_argv(executable, record), cwd=task.path, env={**os.environ, RUNTIME_ENV: record.runtime_id},
                                    capture_output=True, text=True, errors='replace', timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            record.error = bounded(f'teardown could not complete: {exc}')
            save_record(location, record)
            raise FinishError(f'{record.error}; worktree and runtime record retained') from exc
        try:
            data: object = json.loads(result.stdout) if len(result.stdout) <= MAX_JSON_BYTES else None
        except ValueError:
            data = None
        error = response_error(data, record)
        if error is None and result.returncode:
            error = f'teardown exited {result.returncode}'
        if error:
            record.error = bounded(f'{error}: {result.stderr.strip()}' if result.stderr.strip() else error)
            save_record(location, record)
            raise FinishError(f'preview teardown failed for {record.plan_slug}: {record.error}; real finish blocked, worktree and {location} retained')
        release_claim(record)
        record.phase, record.services = 'torn-down', []
        save_record(location, record)
        return {'runtime_id': record.runtime_id, 'plan_slug': record.plan_slug, 'result': 'torn down', 'duration_seconds': round(time.monotonic() - started, 3)}


def finish(name: str, *, branch: str | None, runner: list[str], dry_run: bool = False, timeout: float = DEFAULT_TIMEOUT,
           remove: bool = False) -> dict[str, object]:
    if remove and branch:
        raise FinishError('--remove does not integrate, so it takes no --branch')
    cwd = Path.cwd()
    task = task_facts(runner, cwd, name)
    records = owned_records(task)
    archive = find_plan(task)
    if (lanes := live_lanes(task, archive)):
        assert archive is not None
        raise FinishError(f'plan {archive.slug} still has parallel lanes: {"; ".join(lanes)}; integrate them or '
                          'lane-requeue them, and remove leftover lanes, before finishing')
    preflight = faur_finish(runner, cwd, name, branch, dry_run=True, remove=remove)
    report: dict[str, object] = {'task': name, 'task_id': task.task_id, 'worktree': str(task.path), 'branch': branch,
                                 'mode': 'remove' if remove else 'finish', 'dry_run': dry_run, 'preflight': preflight,
                                 'previews': [{'runtime_id': r.runtime_id, 'plan_slug': r.plan_slug, 'phase': r.phase} for _, r in records],
                                 'plan_archive': archive_preview(archive)}
    if dry_run:
        report['teardown'] = 'not run during dry-run'
        return report
    report['teardown'] = [teardown(task, directory, record, timeout=timeout) for directory, record in records]
    report['finish'] = faur_finish(runner, cwd, name, branch, dry_run=False, remove=remove)
    if task.path.exists():
        raise FinishError(f'faur {"remove" if remove else "finish"} reported success but {task.path} still exists; runtime records retained')
    for directory, _ in records:
        # Cleanup state is discarded only after verified removal (and integration, for finish).
        if not directory.is_symlink() and directory.parent == task.root / FAUR_RUNS:
            shutil.rmtree(directory)
    if archive is not None and archive.skip is None:
        report['plan_archive'] = archive_plan(archive)
    return report


def archive_preview(archive: PlanArchive | None) -> dict[str, object]:
    if archive is None:
        return {'result': 'skipped', 'reason': 'no plan found for this task'}
    if archive.skip:
        return {'plan': archive.slug, 'result': 'skipped', 'reason': archive.skip}
    return {'plan': archive.slug, 'result': 'pending', 'destination': str(archive.destination)}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('name', help='task worktree name returned by faur creation')
    parser.add_argument('--branch', help='destination for an exact "finish [<task>] in <branch>"')
    parser.add_argument('--remove', action='store_true', help='remove without integrating (task already shipped as a PR)')
    parser.add_argument('--dry-run', action='store_true', help='context and faur preflight only; no teardown')
    parser.add_argument('--faur-argv', default='["faur", "worktree"]', help='JSON executable argv prefix')
    parser.add_argument('--timeout', type=float, default=DEFAULT_TIMEOUT, help='seconds per teardown')
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s', stream=sys.stderr)
    args = build_parser().parse_args(argv)
    try:
        runner = json.loads(args.faur_argv)
        if not isinstance(runner, list) or not runner or any(not isinstance(x, str) or not x for x in runner):
            raise FinishError('--faur-argv requires a nonempty JSON array of strings')
        print(json.dumps(finish(args.name, branch=args.branch, runner=runner, dry_run=args.dry_run, timeout=args.timeout,
                                remove=args.remove), sort_keys=True))
        return 0
    except (FinishError, OSError, ValueError) as exc:
        LOGGER.error('%s', bounded(str(exc)))
        return 2


if __name__ == '__main__':
    sys.exit(main())
