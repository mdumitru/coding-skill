#!/usr/bin/env python3
"""Resolve, parse, and safely mutate the documented Markdown task grammar."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import subprocess
import sys
import textwrap
from dataclasses import asdict, dataclass, field
from pathlib import Path

# Permit direct execution and importlib loading without another installed skill.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from state_io import StateError, atomic_write, lanes_root, plan_lock, repo_digest
from policy import org_repo, subject_error

LOGGER = logging.getLogger('plan-file')
SLUG_RE = re.compile(r'^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$')
MAX_PLAN_SLUG = 63
HASH_RE = re.compile(r'^[0-9a-f]{40}(?:[0-9a-f]{24})?$')
CHECKBOX = re.compile(r'^- \[([ xX])\] (\S.*)$')
METADATA = re.compile(r'^(  |    )- (Group|Task|Commit|Body|Paths|Verify|Evidence|Outcome|After):\s*(.*)$')
RESERVED = re.compile(r'^\s*(?:-\s*)?(Group|Task|Commit|Body|Paths|Verify|Evidence|Outcome|After|Done when|Worktree|Launch worktree|Launch branch|Parallel|Lane links|Merge json):', re.I)
# Top-level metadata lines, all before the first checkbox.
TOP_FIELD = re.compile(r'^(Worktree|Launch worktree|Launch branch|Parallel|Lane links|Merge json):\s*(.*)$')
IDENTITY_FIELDS = ('Worktree', 'Launch worktree', 'Launch branch')
MAX_PARALLEL = 8
GLOB_CHARS = '*?['


class PlanFileError(Exception):
    """An actionable plan resolution or validation failure."""


@dataclass(frozen=True)
class LaneSidecar:
    """The `<group-id>.json` file beside a lane worktree: which plan and token own that lane."""
    plan_path: str
    common_dir: str
    slug: str
    group_id: str
    assignment: str


@dataclass(frozen=True)
class GitContext:
    common_dir: Path
    plan_root: Path
    is_faur: bool
    lane: LaneSidecar | None = None


@dataclass(frozen=True)
class TaskCounts:
    total: int
    pending: int
    completed: int


@dataclass(frozen=True)
class Task:
    id: str
    title: str
    completed: bool
    line: int
    end: int
    explicit_id: bool
    done_when: str
    commit: str | None
    paths: list[str]
    verify: list[list[str]]
    evidence: list[dict[str, object]]
    outcome: str | None
    group_id: str | None = None
    indent: int = 0
    body: str | None = None


@dataclass(frozen=True)
class Group:
    id: str
    title: str
    completed: bool
    line: int
    end: int
    done_when: str
    verify: list[list[str]]
    evidence: list[dict[str, object]]
    task_ids: list[str]
    commit: str | None = None
    body: str | None = None
    outcome: str | None = None
    after: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Plan:
    content: str
    worktree: str | None
    launch_worktree: str | None
    launch_branch: str | None
    tasks: list[Task]
    groups: list[Group] = field(default_factory=list)
    parallel: int = 1
    lane_links: list[str] = field(default_factory=list)
    merge_json: list[str] = field(default_factory=list)

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.content.encode()).hexdigest()

    @property
    def squash(self) -> bool:
        """Groups with their own Commit squash their children's WIP commits into one."""
        return bool(self.groups) and self.groups[0].commit is not None

    def group(self, group_id: str | None) -> Group | None:
        return next((g for g in self.groups if g.id == group_id), None)


@dataclass(frozen=True)
class ValidationResult:
    path: str
    faur: bool
    worktree: str | None
    tasks: TaskCounts
    groups: TaskCounts = field(default_factory=lambda: TaskCounts(0, 0, 0))


def git_output(cwd: Path, *args: str) -> str:
    try:
        return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        raise PlanFileError(f'cannot determine Git context: {detail}') from exc


def git_context(cwd: Path | None = None) -> GitContext:
    start = (cwd or Path.cwd()).resolve()
    common = Path(git_output(start, 'rev-parse', '--git-common-dir'))
    common = (start / common).resolve() if not common.is_absolute() else common.resolve()
    faur = common.name == '.bare'
    lane = lane_sidecar(start, common)
    if lane is not None:
        # A lane's own toplevel holds no plans; its sidecar names the canonical plan.
        root = Path(lane.plan_path).parent.parent
    else:
        root = common.parent if faur else Path(git_output(start, 'rev-parse', '--show-toplevel')).resolve()
    expected = root / '_plans'
    resolved = expected.resolve()
    if resolved != expected:
        raise PlanFileError(f'plan root escapes expected directory through a symlink: {expected}')
    return GitContext(common, resolved, faur, lane)


def lane_sidecar(start: Path, common: Path) -> LaneSidecar | None:
    """Return the sidecar when start lies in a lane worktree under the lanes root, else None."""
    root = lanes_root()
    if not start.is_relative_to(root):
        return None
    result = subprocess.run(['git', 'rev-parse', '--show-toplevel'], cwd=start, capture_output=True, text=True)
    if result.returncode:
        return None
    top = Path(result.stdout.strip()).resolve()
    if top.parent.parent.parent != root:
        return None
    if top.parent.parent.name != repo_digest(common):
        raise PlanFileError(f'lane {top} belongs to another repository than {common}')
    sidecar = top.parent / f'{top.name}.json'
    if sidecar.is_symlink() or not sidecar.is_file():
        raise PlanFileError(f'lane sidecar is missing or not a regular file: {sidecar}')
    try:
        data = json.loads(sidecar.read_text(encoding='utf-8'))
        lane = LaneSidecar(**data)
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        raise PlanFileError(f'lane sidecar is unreadable: {sidecar}: {exc}') from exc
    if any(not isinstance(v, str) or not v for v in asdict(lane).values()):
        raise PlanFileError(f'lane sidecar fields must be nonempty strings: {sidecar}')
    if lane.common_dir != str(common):
        raise PlanFileError(f'lane sidecar names another Git common directory: {sidecar}')
    if (lane.slug, lane.group_id) != (top.parent.name, top.name):
        raise PlanFileError(f'lane sidecar does not match its lane directory: {sidecar}')
    plan = Path(lane.plan_path)
    if not plan.is_absolute() or plan.parent.name != '_plans' or plan.name != f'{lane.slug}.md':
        raise PlanFileError(f'lane sidecar plan path is not a canonical plan: {plan}')
    if common.name == '.bare':
        consistent = plan.parent == common.parent / '_plans'
    else:
        owner = git_context(plan.parent.parent)
        consistent = owner.lane is None and owner.common_dir == common and owner.plan_root == plan.parent
    if not consistent:
        raise PlanFileError(f'lane sidecar plan belongs to another repository or worktree: {plan}')
    return lane


def resolve_plan(slug: str, *, cwd: Path | None = None, create_parent: bool = False) -> tuple[Path, GitContext]:
    if slug.endswith('.md'):
        raise PlanFileError('plan slug must omit the .md suffix')
    if not SLUG_RE.fullmatch(slug):
        raise PlanFileError('plan slug must be lowercase kebab-case and start with a letter')
    if len(slug) > MAX_PLAN_SLUG:
        raise PlanFileError(f'plan slug must be at most {MAX_PLAN_SLUG} characters')
    context = git_context(cwd)
    if context.lane is not None and context.lane.slug != slug:
        raise PlanFileError(f'this lane belongs to plan {context.lane.slug}, not {slug}')
    expected = context.plan_root / f'{slug}.md'
    path = expected.resolve()
    if path != expected:
        raise PlanFileError(f'plan path escapes or aliases another file through a symlink: {expected}')
    if create_parent:
        context.plan_root.mkdir(parents=True, exist_ok=True)
    elif not path.is_file():
        raise PlanFileError(f'plan file does not exist: {path}')
    if path.exists() and not path.is_file():
        raise PlanFileError(f'plan path is not a regular file: {path}')
    return path, context


def visible_lines(content: str) -> list[str]:
    """Blank fenced examples without changing source line positions."""
    result: list[str] = []
    fence = ''
    for line in content.splitlines():
        match = re.match(r'^\s*(`{3,}|~{3,})', line)
        if match:
            token = match.group(1)
            if not fence:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence):
                fence = ''
            result.append('')
        else:
            result.append('' if fence else line)
    return result


def json_strings(raw: str, field: str) -> list[str]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PlanFileError(f'{field}: requires a JSON argument/pattern array: {exc.msg}') from exc
    if not isinstance(value, list) or not value or any(not isinstance(x, str) or not x or '\x00' in x for x in value):
        raise PlanFileError(f'{field}: requires a nonempty JSON array of nonempty strings')
    return value


def relative_patterns(values: list[str], field: str) -> list[str]:
    """Repository-relative path patterns: no absolute path, parent traversal, or backslash."""
    if any(p.startswith('/') or '..' in Path(p).parts or '\\' in p for p in values):
        raise PlanFileError(f'{field} must be relative patterns without parent traversal')
    return values


def parse_parallel(raw: str) -> int:
    if not re.fullmatch(r'[1-9]\d*', raw) or not 1 <= int(raw) <= MAX_PARALLEL:
        raise PlanFileError(f'Parallel: requires an integer from 1 to {MAX_PARALLEL}')
    return int(raw)


def parse_lane_links(raw: str) -> list[str]:
    links = relative_patterns(json_strings(raw, 'Lane links'), 'Lane links')
    for link in links:
        if any(c in link for c in GLOB_CHARS):
            raise PlanFileError(f'Lane links entry {link!r} must be a literal path, not a glob')
        if not Path(link).parts or Path(link).parts == ('.',):
            raise PlanFileError(f'Lane links entry {link!r} must name a path inside the repository')
    if len(set(links)) != len(links):
        raise PlanFileError('Lane links must not repeat a path')
    return links


def parse_after(raw: str, group_id: str, earlier: list[str], known: set[str]) -> list[str]:
    after = json_strings(raw, 'After')
    for name in after:
        if not SLUG_RE.fullmatch(name):
            raise PlanFileError(f'group {group_id} After entry {name!r} is not a group ID')
        if name not in earlier:
            where = 'a later or the same group' if name in known else 'an unknown group'
            raise PlanFileError(f'group {group_id} After names {where}: {name}; After may name earlier groups only')
    if len(set(after)) != len(after):
        raise PlanFileError(f'group {group_id} After must not repeat a group')
    return after


def parse_evidence(values: list[str]) -> list[dict[str, object]]:
    evidence: list[dict[str, object]] = []
    for raw in values:
        try:
            item = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise PlanFileError('Evidence must be a JSON object') from exc
        if not isinstance(item, dict) or not item:
            raise PlanFileError('Evidence must be a nonempty JSON object')
        evidence.append(item)
    return evidence


def explicit_id(raw: str, kind: str) -> str:
    match = re.fullmatch(r'(?:`([a-z][a-z0-9-]*)`|([a-z][a-z0-9-]*))', raw)
    if match is None or not SLUG_RE.fullmatch(match[1] or match[2]):
        raise PlanFileError(f'malformed {kind} ID: {raw}')
    return match[1] or match[2]


def parse_plan(content: str, *, is_faur: bool, runtime: bool = False) -> Plan:
    lines = visible_lines(content)
    if not any(re.fullmatch(r'# TODO:\s*\S.*', line) for line in lines):
        raise PlanFileError('plan must contain a # TODO: title outside fenced examples')
    top: dict[str, str] = {}
    starts: list[int] = []
    for i, line in enumerate(lines):
        if re.match(r'^\s*-\s*\[', line):
            if not re.fullmatch(r'(?:  )?- \[([ xX])\] (\S.*)', line):
                raise PlanFileError(f'malformed, nested, or unsupported checkbox on line {i + 1}; only groups and one child level are supported')
            starts.append(i)
        match = TOP_FIELD.match(line)
        if match:
            if starts or match[1] in top:
                raise PlanFileError(f'duplicate or misplaced {match[1]} field on line {i + 1}')
            raw = match[2]
            value = raw[1:-1] if raw.startswith('`') and raw.endswith('`') else raw
            if match[1] not in IDENTITY_FIELDS:
                top[match[1]] = value.strip()
                continue
            if not value or '`' in value or (match[1] != 'Launch worktree' and re.search(r'\s', value)):
                raise PlanFileError(f'malformed {match[1]} field')
            top[match[1]] = value
    parallel = parse_parallel(top['Parallel']) if 'Parallel' in top else 1
    lane_links = parse_lane_links(top['Lane links']) if 'Lane links' in top else []
    merge_json = relative_patterns(json_strings(top['Merge json'], 'Merge json'), 'Merge json') if 'Merge json' in top else []
    for name in ('Lane links', 'Merge json'):
        if name in top and parallel < 2:
            raise PlanFileError(f'{name}: requires Parallel: N with N >= 2')
    if not is_faur and any(key in top for key in IDENTITY_FIELDS):
        raise PlanFileError('plain-repository plan must not contain worktree metadata')
    if is_faur and ('Worktree' not in top or not SLUG_RE.fullmatch(top['Worktree'])):
        raise PlanFileError('faur plan must contain exactly one valid Worktree: slug')
    if ('Launch worktree' in top) != ('Launch branch' in top):
        raise PlanFileError('launch metadata must contain both Launch worktree and Launch branch')
    if 'Launch worktree' in top and not Path(top['Launch worktree']).is_absolute():
        raise PlanFileError('Launch worktree must be an absolute path')
    if not starts:
        raise PlanFileError('plan must contain at least one checkbox task')
    reserved_ids = {explicit_id(m[3], m[2]) for line in lines
                    if (m := METADATA.fullmatch(line)) and m[2] in {'Task', 'Group'}}
    group_ids = {explicit_id(m[3], m[2]) for line in lines
                 if (m := METADATA.fullmatch(line)) and m[2] == 'Group'}
    tasks: list[Task] = []
    groups: list[Group] = []
    consumed: set[int] = set()
    seen_ids: set[str] = set()
    grouped: bool | None = None
    current: Group | None = None
    for n, start in enumerate(starts):
        indent = len(lines[start]) - len(lines[start].lstrip())
        end = starts[n + 1] if n + 1 < len(starts) else len(lines)
        section = next((i for i in range(start + 1, end) if re.match(r'^#{1,6} ', lines[i])), end)
        fields: dict[str, list[str]] = {}
        done: list[str] = []
        prefix = ' ' * (indent + 2)
        for i in range(start + 1, section):
            line = lines[i]
            if re.match(r'^' + prefix + r'- Done when(?::|\s)\s*\S', line, re.I):
                done.append(re.sub(r'^' + prefix + r'- Done when:?\s*', '', line, flags=re.I))
                consumed.add(i)
            match = METADATA.fullmatch(line)
            if match and match[1] == prefix:
                fields.setdefault(match[2], []).append(match[3])
                consumed.add(i)
        if len(done) != 1:
            raise PlanFileError(f'checkbox task on line {start + 1} requires one subordinate Done when clause')
        for key, values in fields.items():
            if key not in {'Verify', 'Evidence'} and len(values) != 1:
                raise PlanFileError(f'duplicate {key} on task line {start + 1}')
        is_group = 'Group' in fields
        if indent == 0:
            if grouped is not None and grouped != is_group:
                raise PlanFileError('mixed flat tasks and execution groups are forbidden')
            grouped = is_group
            current = None
        elif not grouped or not groups:
            raise PlanFileError('nested task requires a top-level Group ID')
        else:
            current = groups[-1]
            if any(re.match(r'^#{1,6} ', line) for line in lines[current.line + 1:start]):
                raise PlanFileError('child task must remain inside its group before a heading')
        if is_group and indent:
            raise PlanFileError('nested groups are forbidden')
        kind = 'Group' if is_group else 'Task'
        if kind in fields:
            item_id = explicit_id(fields[kind][0], kind)
        else:
            candidate = len(tasks) + 1
            item_id = f'task-{candidate}'
            while item_id in reserved_ids or item_id in seen_ids:
                candidate += 1
                item_id = f'task-{candidate}'
        if item_id in seen_ids:
            raise PlanFileError(f'invalid or duplicate {kind} ID: {item_id}')
        seen_ids.add(item_id)
        match = CHECKBOX.fullmatch(lines[start][indent:])
        assert match
        completed = match[1].lower() == 'x'
        verify = [json_strings(v, 'Verify') for v in fields.get('Verify', [])]
        evidence = parse_evidence(fields.get('Evidence', []))
        commit = fields.get('Commit', [None])[0]
        if commit is not None and (error := subject_error(commit)):
            raise PlanFileError(error)
        body = fields.get('Body', [None])[0]
        if body is not None and (commit is None or not body.strip() or body != body.strip()):
            raise PlanFileError(f'Body on task line {start + 1} must be nonempty, unpadded, and accompany Commit')
        outcome = fields.get('Outcome', [None])[0]
        if outcome is not None and outcome != 'no-change' and not HASH_RE.fullmatch(outcome):
            raise PlanFileError('Outcome requires a full commit hash or no-change')
        if is_group:
            if any(key not in {'Group', 'Verify', 'Evidence', 'Commit', 'Body', 'Outcome', 'After'} for key in fields):
                raise PlanFileError(f'group {item_id} contains child-only metadata')
            if 'After' in fields and parallel < 2:
                raise PlanFileError(f'group {item_id} After requires Parallel: N with N >= 2')
            after = parse_after(fields['After'][0], item_id, [g.id for g in groups], group_ids) if 'After' in fields else []
            if not verify:
                raise PlanFileError(f'group {item_id} requires at least one Verify')
            if outcome is not None and commit is None:
                raise PlanFileError(f'group {item_id} Outcome requires a group Commit')
            if groups and (commit is None) != (groups[0].commit is None):
                raise PlanFileError('either every group or no group may carry a squash Commit')
            group_end = next((i for i in starts[n + 1:] if not lines[i].startswith(' ')), len(lines))
            groups.append(Group(item_id, match[2], completed, start, group_end, done[0], verify, evidence, [],
                                commit, body, outcome, after))
            continue
        if 'Group' in fields:
            raise PlanFileError('misplaced Group metadata')
        if 'After' in fields:
            raise PlanFileError(f'After on task line {start + 1} is group metadata; place it with its group before the children')
        squash_child = current is not None and current.commit is not None
        if squash_child and any(key in fields for key in ('Commit', 'Body', 'Verify')):
            raise PlanFileError(f'child {item_id} of squash group {current.id} must not carry Commit, Body, or Verify; its group commits and verifies')
        raw_paths = fields.get('Paths', [''])[0]
        legacy_paths = raw_paths and not raw_paths.startswith('[') and 'Commit' not in fields and 'Verify' not in fields
        paths = relative_patterns(json_strings(raw_paths, 'Paths'), 'Paths') if raw_paths and not legacy_paths else []
        task = Task(item_id, match[2], completed, start, end, 'Task' in fields,
                    done[0], commit, paths, verify, evidence, outcome, current.id if current else None, indent, body)
        if runtime:
            required = [('Task', task.explicit_id), ('Commit', commit), ('Paths', paths), ('Verify', verify)]
            if squash_child:
                required = [required[0], required[2]]
            missing = [key for key, present in required if not present]
            if missing:
                raise PlanFileError(f'task {item_id} missing executable fields: {", ".join(missing)}')
        if current:
            current.task_ids.append(item_id)
        tasks.append(task)
    for i, line in enumerate(lines):
        if RESERVED.match(line) and i not in consumed and not TOP_FIELD.match(line):
            raise PlanFileError(f'malformed or misplaced metadata on line {i + 1}')
    if parallel >= 2 and not (grouped and groups[0].commit is not None):
        raise PlanFileError(f'Parallel: {parallel} requires a squash plan: execution groups that each carry a Commit')
    if grouped:
        pending_seen = False
        # Parallel lanes integrate groups out of plan order, checking a group and its children together.
        laned = parallel >= 2
        for group in groups:
            children = [t for t in tasks if t.group_id == group.id]
            if not children:
                raise PlanFileError(f'empty group {group.id} requires child tasks')
            if group.completed and ((pending_seen and not laned) or any(not t.completed for t in children)):
                raise PlanFileError(f'inconsistent completion state for group {group.id}')
            if laned and not group.completed and any(t.completed for t in children):
                raise PlanFileError(f'parallel group {group.id} checks its children only when it integrates')
            if not group.completed:
                pending_seen = True
            if group.completed and not successful_evidence(group.verify, group.evidence):
                raise PlanFileError(f'completed group {group.id} requires matching successful Evidence')
            if not group.completed and group.evidence:
                raise PlanFileError(f'pending group {group.id} cannot carry completion Evidence')
            if group.commit is not None and group.completed != (group.outcome is not None):
                raise PlanFileError(f'squash group {group.id} requires an Outcome exactly when completed')
        pending_task_seen = False
        pending_group = next((g.id for g in groups if not g.completed), None)
        for task in tasks:
            if not task.completed:
                pending_task_seen = True
            elif (pending_task_seen and not laned) or not task.outcome or not child_evidence_ok(task):
                raise PlanFileError(f'inconsistent completion state or missing Outcome/Evidence for child {task.id}')
            if not task.completed and (task.outcome or task.evidence):
                raise PlanFileError(f'pending child {task.id} cannot carry completion records')
            group_index = next(i for i, g in enumerate(groups) if g.id == task.group_id)
            pending_index = next((i for i, g in enumerate(groups) if g.id == pending_group), len(groups))
            if task.completed and group_index > pending_index and not laned:
                raise PlanFileError('completed child cannot follow an uncheckpointed group')
    return Plan(content, top.get('Worktree'), top.get('Launch worktree'), top.get('Launch branch'), tasks, groups,
                parallel, lane_links, merge_json)


def lane_state_dir(plan_path: Path) -> Path:
    """`_plans/.state/<slug>.lanes`: one journal and one lock per dispatched group."""
    return plan_path.parent / '.state' / f'{plan_path.stem}.lanes'


def group_digest(plan: Plan, group_id: str) -> str:
    """sha256 of the Context and decisions section plus one group's block.

    Lane operations compare only this digest, so other groups being checked or
    revised is not drift for a lane.
    """
    group = plan.group(group_id)
    if group is None:
        raise PlanFileError(f'unknown group: {group_id}')
    lines = plan.content.splitlines()
    visible = visible_lines(plan.content)
    context = ''
    start = next((i for i, line in enumerate(visible) if line == '## Context and decisions'), None)
    if start is not None:
        end = next((i for i in range(start + 1, len(visible))
                    if re.match(r'^#{1,2} ', visible[i]) or CHECKBOX.match(visible[i])), len(visible))
        context = '\n'.join(lines[start:end]).strip()
    block = '\n'.join(lines[group.line:group.end]).rstrip()
    return hashlib.sha256(f'{context}\0{block}'.encode()).hexdigest()


def lane_next(path: Path, plan: Plan, lane: LaneSidecar) -> Task | None:
    """The next child of a lane's group: its active child, else the first one its journal lacks."""
    journal = lane_state_dir(path) / f'{lane.group_id}.json'
    try:
        data = json.loads(journal.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, ValueError) as exc:
        raise PlanFileError(f'cannot read lane journal {journal}: {exc}') from exc
    if not isinstance(data, dict) or data.get('assignment') != lane.assignment or data.get('group_id') != lane.group_id:
        raise PlanFileError(f'lane journal does not match this lane: {journal}')
    records = data.get('records')
    active = data.get('active')
    if not isinstance(records, list) or (active is not None and not isinstance(active, dict)):
        raise PlanFileError(f'lane journal is malformed: {journal}')
    children = [t for t in plan.tasks if t.group_id == lane.group_id]
    if active is not None:
        return next((t for t in children if t.id == active.get('task_id')), None)
    done = {r.get('task_id') for r in records if isinstance(r, dict)}
    return next((t for t in children if t.id not in done), None)


def successful_evidence(verify: list[list[str]], evidence: list[dict[str, object]]) -> bool:
    return bool(verify) and len(verify) == len(evidence) and all(
        type(item.get('exit_code')) is int and item.get('exit_code') == 0 and item.get('argv') == argv
        for argv, item in zip(verify, evidence))


def squash_child(task: Task) -> bool:
    """A grouped child without its own Commit is a WIP step of a squash group."""
    return task.group_id is not None and task.commit is None


def child_evidence_ok(task: Task) -> bool:
    """Squash children run no verification of their own; every other task needs its Evidence."""
    if squash_child(task) and not task.verify:
        return not task.evidence
    return successful_evidence(task.verify, task.evidence)


def format_message(subject: str, body: str | None) -> str:
    """Subject, then the optional body wrapped at 72 columns."""
    if body is None:
        return subject
    wrapped = textwrap.fill(body, 72, break_long_words=False, break_on_hyphens=False)
    return f'{subject}\n\n{wrapped}'


def commit_message(task: Task) -> str:
    """The exact message the runner commits; squash children get a temporary WIP subject."""
    if squash_child(task):
        return f'wip({task.id}): squashed at group completion'
    return format_message(str(task.commit), task.body)


def group_message(group: Group) -> str:
    if group.commit is None:
        raise PlanFileError(f'group {group.id} has no squash Commit')
    return format_message(group.commit, group.body)


def message_error(task: Task, *, org: bool) -> str | None:
    if squash_child(task):
        return None
    error = subject_error(commit_message(task), allow_body=task.body is not None, org=org)
    return f'task {task.id}: {error}' if error else None


def group_message_error(group: Group, *, org: bool) -> str | None:
    if group.commit is None:
        return None
    error = subject_error(group_message(group), allow_body=group.body is not None, org=org)
    return f'group {group.id}: {error}' if error else None


def read_plan(path: Path, context: GitContext, *, runtime: bool = False) -> Plan:
    try:
        return parse_plan(path.read_text(encoding='utf-8'), is_faur=context.is_faur, runtime=runtime)
    except (OSError, UnicodeError) as exc:
        raise PlanFileError(f'cannot read plan {path}: {exc}') from exc


def replace_plan(path: Path, context: GitContext, previous: Plan, content: str) -> Plan:
    """Call while holding the plan lock; reject concurrent edits and bad replacements."""
    if path.read_text(encoding='utf-8') != previous.content:
        raise PlanFileError('plan changed during transaction; preserve state and review drift')
    updated = parse_plan(content, is_faur=context.is_faur)
    atomic_write(path, content)
    return updated


def migrate_ids(plan: Plan) -> str:
    lines = plan.content.splitlines(keepends=True)
    for task in reversed(plan.tasks):
        if not task.explicit_id:
            lines.insert(task.line + 1, f'{" " * (task.indent + 2)}- Task: {task.id}\n')
    return ''.join(lines)


def set_identity(plan: Plan, worktree: str, launch_path: str, launch_branch: str) -> str:
    lines = plan.content.splitlines(keepends=True)
    visible = visible_lines(plan.content)
    for i in reversed(range(len(lines))):
        if re.match(r'^(Worktree|Launch worktree|Launch branch):', visible[i]):
            del lines[i]
    title = next(i for i, line in enumerate(lines) if line.startswith('# TODO:'))
    while title + 1 < len(lines) and not lines[title + 1].strip():
        del lines[title + 1]
    lines[title + 1:title + 1] = [f'\nWorktree: `{worktree}`\n', f'Launch worktree: `{launch_path}`\n', f'Launch branch: `{launch_branch}`\n\n']
    return ''.join(lines)


def mark_complete(plan: Plan, task_id: str, *, outcome: str, evidence: list[dict[str, object]]) -> str:
    task = next((t for t in plan.tasks if t.id == task_id), None)
    unverified = task is not None and squash_child(task) and not task.verify
    if unverified and evidence:
        raise PlanFileError('squash children carry no verification evidence')
    if not unverified and not evidence or any(type(e.get('exit_code')) is not int or e.get('exit_code') != 0 or not e.get('argv') for e in evidence):
        raise PlanFileError('completion requires successful verification evidence')
    if outcome != 'no-change' and not HASH_RE.fullmatch(outcome):
        raise PlanFileError('completion requires a full commit hash or verified no-change outcome')
    if task is None or task.completed or next((t.id for t in plan.tasks if not t.completed), None) != task_id:
        raise PlanFileError('completion requires the next pending task')
    lines = plan.content.splitlines(keepends=True)
    lines[task.line] = lines[task.line].replace('- [ ]', '- [x]', 1)
    prefix = ' ' * (task.indent + 2)
    added = [f'{prefix}- Outcome: {outcome}\n'] + [f'{prefix}- Evidence: {json.dumps(e, sort_keys=True)}\n' for e in evidence]
    lines[task.line + 1:task.line + 1] = added
    return ''.join(lines)


def mark_group_complete(plan: Plan, group_id: str, evidence: list[dict[str, object]], *, outcome: str | None = None) -> str:
    group = next((g for g in plan.groups if not g.completed), None)
    if group is None or group.id != group_id:
        raise PlanFileError('group completion requires the next pending group')
    if any(not t.completed for t in plan.tasks if t.group_id == group_id):
        raise PlanFileError('group completion requires every child complete')
    if not successful_evidence(group.verify, evidence):
        raise PlanFileError('group completion requires matching successful Evidence')
    if (group.commit is None) != (outcome is None):
        raise PlanFileError('a squash group completion requires its Outcome; other groups take none')
    if outcome is not None and outcome != 'no-change' and not HASH_RE.fullmatch(outcome):
        raise PlanFileError('group Outcome requires a full commit hash or no-change')
    lines = plan.content.splitlines(keepends=True)
    lines[group.line] = lines[group.line].replace('- [ ]', '- [x]', 1)
    added = [f'  - Outcome: {outcome}\n'] if outcome is not None else []
    added += [f'  - Evidence: {json.dumps(e, sort_keys=True)}\n' for e in evidence]
    lines[group.line + 1:group.line + 1] = added
    return ''.join(lines)


def mark_group_integrated(plan: Plan, group_id: str, outcomes: dict[str, str],
                          evidence: list[dict[str, object]], *, outcome: str) -> str:
    """Check one parallel group and all its children at integration, in any plan order.

    Each child's Outcome is its lane WIP commit (or no-change); the group's
    Outcome is the integrated commit and its Evidence the Verify that ran last.
    """
    group = plan.group(group_id)
    if plan.parallel < 2 or group is None or group.commit is None:
        raise PlanFileError('integration checks a squash group of a Parallel plan')
    if group.completed:
        raise PlanFileError(f'group {group_id} is already checked')
    children = [t for t in plan.tasks if t.group_id == group_id]
    if any(t.completed for t in children) or sorted(outcomes) != sorted(group.task_ids):
        raise PlanFileError(f'integration of {group_id} requires an Outcome for each of its pending children')
    if not successful_evidence(group.verify, evidence):
        raise PlanFileError('group completion requires matching successful Evidence')
    for value in (outcome, *outcomes.values()):
        if value != 'no-change' and not HASH_RE.fullmatch(value):
            raise PlanFileError('integration Outcome requires a full commit hash or no-change')
    lines = plan.content.splitlines(keepends=True)
    # Insert from the bottom so earlier line numbers stay valid.
    for task in reversed(children):
        lines[task.line] = lines[task.line].replace('- [ ]', '- [x]', 1)
        lines[task.line + 1:task.line + 1] = [f'{" " * (task.indent + 2)}- Outcome: {outcomes[task.id]}\n']
    lines[group.line] = lines[group.line].replace('- [ ]', '- [x]', 1)
    added = [f'  - Outcome: {outcome}\n'] + [f'  - Evidence: {json.dumps(e, sort_keys=True)}\n' for e in evidence]
    lines[group.line + 1:group.line + 1] = added
    return ''.join(lines)


def squash_size_warning(plan: Plan) -> str | None:
    """Squash groups are sized by shared context, not by commit count; flag one-child-group plans."""
    if not plan.squash or len(plan.groups) < 2:
        return None
    single = sum(len(g.task_ids) == 1 for g in plan.groups)
    if single * 2 <= len(plan.groups):
        return None
    return (f'{single} of {len(plan.groups)} squash groups have one child; size groups by shared context '
            'and verification cost, not by commit count, and merge related ones')


def validate_plan(slug: str, *, cwd: Path | None = None, runtime: bool = False) -> ValidationResult:
    path, context = resolve_plan(slug, cwd=cwd)
    plan = read_plan(path, context, runtime=runtime)
    if runtime:
        try:
            org = org_repo(cwd or Path.cwd())
        except (OSError, ValueError) as exc:
            raise PlanFileError(str(exc)) from exc
        errors = [e for t in plan.tasks if not t.completed and (e := message_error(t, org=org))]
        errors += [e for g in plan.groups if not g.completed and (e := group_message_error(g, org=org))]
        if errors:
            raise PlanFileError('; '.join(errors))
    if (warning := squash_size_warning(plan)):
        LOGGER.warning('%s', warning)
    if plan.parallel >= 2:
        import schedule
        LOGGER.info('%s', schedule.summary(plan))
    completed = sum(t.completed for t in plan.tasks)
    groups_done = sum(g.completed for g in plan.groups)
    return ValidationResult(str(path), context.is_faur, plan.worktree, TaskCounts(len(plan.tasks), len(plan.tasks) - completed, completed), TaskCounts(len(plan.groups), len(plan.groups) - groups_done, groups_done))


@dataclass(frozen=True)
class PruneTarget:
    slug: str
    path: str
    branch: str | None
    worktree: str | None
    reason: str | None


def registered_worktrees(cwd: Path) -> tuple[set[Path], set[str]]:
    paths: set[Path] = set()
    branches: set[str] = set()
    for line in git_output(cwd, 'worktree', 'list', '--porcelain').splitlines():
        if line.startswith('worktree '):
            paths.add(Path(line.removeprefix('worktree ')).resolve())
        elif line.startswith('branch refs/heads/'):
            branches.add(line.removeprefix('branch refs/heads/'))
    return paths, branches


def branch_exists(cwd: Path, branch: str) -> bool:
    result = subprocess.run(['git', 'rev-parse', '--verify', '--quiet', f'refs/heads/{branch}'], cwd=cwd, capture_output=True, text=True)
    if result.returncode not in {0, 1}:
        raise PlanFileError(f'cannot inspect branch {branch}: {result.stderr.strip()}')
    return result.returncode == 0


def journal_identity(journal: Path) -> tuple[str | None, str | None, str | None]:
    """Return (branch, path, blocker) from an execution journal, if one exists."""
    if journal.is_symlink():
        return None, None, 'execution journal is a symlink'
    if not journal.exists():
        return None, None, None
    try:
        data = json.loads(journal.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, ValueError) as exc:
        return None, None, f'execution journal is unreadable: {exc}'
    if not isinstance(data, dict):
        return None, None, 'execution journal is not an object'
    if any(data.get(key) is not None for key in ('active', 'active_group', 'pending_digest', 'revision')):
        return None, None, 'execution journal has an unfinished transaction'
    identity = data.get('identity')
    if identity is None:
        return None, None, None
    if not isinstance(identity, dict) or not all(isinstance(identity.get(k), str) and identity.get(k) for k in ('branch', 'path')):
        return None, None, 'execution journal identity is malformed'
    return identity['branch'], identity['path'], None


def live_lanes(journal: Path, common_dir: Path, slug: str) -> str | None:
    """Why a plan's lanes block pruning: in-flight lanes in its journal or leftover lane directories."""
    reasons: list[str] = []
    if journal.is_file() and not journal.is_symlink():
        try:
            data = json.loads(journal.read_text(encoding='utf-8'))
        except (OSError, UnicodeError, ValueError):
            data = None  # journal_identity reports an unreadable journal.
        lanes = data.get('lanes') if isinstance(data, dict) else None
        if isinstance(lanes, dict) and lanes:
            reasons.append(f'in-flight lanes: {", ".join(sorted(lanes))}')
    directory = lanes_root() / repo_digest(common_dir) / slug
    if directory.is_dir() and (names := sorted(p.name for p in directory.iterdir())):
        reasons.append(f'leftover lane directories in {directory}: {", ".join(names)}')
    return '; '.join(reasons) or None


def prune_target(path: Path, context: GitContext, cwd: Path, live: tuple[set[Path], set[str]], *, holding_lock: bool = False) -> PruneTarget:
    """Decide whether one plan is complete and fully detached from Git and preview state."""
    slug = path.stem
    root = context.plan_root.parent
    state = context.plan_root / '.state'

    def skip(reason: str, branch: str | None = None, worktree: str | None = None) -> PruneTarget:
        return PruneTarget(slug, str(path), branch, worktree, reason)

    if path.is_symlink() or not path.is_file():
        return skip('plan is not a regular file')
    if not SLUG_RE.fullmatch(slug) or len(slug) > MAX_PLAN_SLUG:
        return skip('plan name is not a valid slug')
    try:
        plan = read_plan(path, context)
    except PlanFileError as exc:
        return skip(f'plan does not parse: {exc}')
    if not plan.tasks:
        return skip('plan has no tasks')
    if (lanes := live_lanes(state / f'{slug}.json', context.common_dir, slug)):
        return skip(f'plan has parallel lanes: {lanes}')
    if any(not t.completed for t in plan.tasks) or any(not g.completed for g in plan.groups):
        return skip('plan has pending tasks or groups')
    branch, worktree, blocker = journal_identity(state / f'{slug}.json')
    if blocker:
        return skip(blocker)
    if branch is None:
        if plan.worktree is None:
            return skip('plan records no worktree')
        branch, worktree = plan.worktree, str(root / plan.worktree)
    if not holding_lock and (state / f'{slug}.lock').exists():
        return skip('plan is locked', branch, worktree)
    paths, branches = live
    if worktree is not None and (Path(worktree).exists() or Path(worktree).resolve() in paths):
        return skip('worktree still exists', branch, worktree)
    if branch in branches or branch_exists(cwd, branch):
        return skip('branch still exists', branch, worktree)
    runs = root / ('_runs' if context.is_faur else '.worktree-runs') / slug
    if runs.exists() or runs.is_symlink():
        return skip(f'preview runtime state remains: {runs}', branch, worktree)
    return PruneTarget(slug, str(path), branch, worktree, None)


def prune_plans(*, cwd: Path | None = None, apply: bool = False) -> dict[str, object]:
    """Report, and with apply delete, completed plans whose worktree and branch are gone."""
    start = (cwd or Path.cwd()).resolve()
    context = git_context(start)
    if not context.plan_root.is_dir():
        return {'applied': apply, 'deleted': [], 'candidates': [], 'skipped': []}
    live = registered_worktrees(start)
    targets = [prune_target(p, context, start, live) for p in sorted(context.plan_root.glob('*.md'))]
    candidates = [t for t in targets if t.reason is None]
    skipped = [asdict(t) for t in targets if t.reason is not None]
    deleted: list[dict[str, object]] = []
    if apply:
        for target in candidates:
            path = Path(target.path)
            try:
                with plan_lock(path):
                    # Re-decide under the lock so a concurrent start or edit wins.
                    current = prune_target(path, context, start, registered_worktrees(start), holding_lock=True)
                    if current.reason is not None:
                        skipped.append(asdict(current))
                        continue
                    (context.plan_root / '.state' / f'{target.slug}.json').unlink(missing_ok=True)
                    path.unlink()
            except (StateError, OSError) as exc:
                skipped.append(asdict(PruneTarget(target.slug, target.path, target.branch, target.worktree, f'deletion failed: {exc}')))
                continue
            LOGGER.info('deleted plan %s', target.slug)
            deleted.append(asdict(target))
    return {'applied': apply, 'deleted': deleted, 'candidates': [asdict(t) for t in candidates], 'skipped': skipped}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='operation', required=True)
    for name in ('resolve', 'validate', 'init', 'next', 'complete'):
        p = sub.add_parser(name)
        p.add_argument('slug')
        if name == 'resolve':
            p.add_argument('--create-parent', action='store_true')
            p.add_argument('--json', action='store_true')
        elif name in {'validate', 'next'}:
            p.add_argument('--runtime', action='store_true')
        elif name == 'init':
            p.add_argument('--content', type=Path, help='UTF-8 Markdown input file')
            p.add_argument('--migrate', action='store_true', help='add stable IDs to an existing plan')
    plan_schedule = sub.add_parser('schedule', help='print the conflict graph, rounds and hot paths of pending groups')
    plan_schedule.add_argument('slug')
    prune = sub.add_parser('prune', help='list completed plans whose worktree and branch are gone')
    prune.add_argument('--yes', action='store_true', help='delete the listed plans and their execution journals')
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
    args = build_parser().parse_args(argv)
    try:
        if args.operation == 'complete':
            # Completion is a transaction, never an arbitrary checkbox mutation.
            from workflow import main as workflow_main
            return workflow_main(['complete', args.slug])
        if args.operation == 'prune':
            print(json.dumps(prune_plans(apply=args.yes), sort_keys=True))
            return 0
        path, context = resolve_plan(args.slug, create_parent=args.operation == 'init' or (args.operation == 'resolve' and args.create_parent))
        if args.operation == 'resolve':
            print(json.dumps({'path': str(path), 'plan_root': str(context.plan_root), 'faur': context.is_faur}, sort_keys=True) if args.json else path)
        elif args.operation == 'init':
            with plan_lock(path):
                if args.migrate:
                    plan = read_plan(path, context)
                    replace_plan(path, context, plan, migrate_ids(plan))
                else:
                    if args.content is None:
                        raise PlanFileError('init requires --content or --migrate')
                    content = args.content.read_text(encoding='utf-8')
                    plan = parse_plan(content, is_faur=context.is_faur)
                    atomic_write(path, migrate_ids(plan), exclusive=True)
            print(json.dumps(asdict(validate_plan(args.slug)), sort_keys=True))
        elif args.operation == 'schedule':
            import schedule
            print(json.dumps(schedule.schedule(read_plan(path, context)), sort_keys=True))
        elif args.operation == 'next':
            plan = read_plan(path, context, runtime=args.runtime)
            if context.lane is not None:
                # A lane's children stay pending in Markdown until integration; its journal knows progress.
                task = lane_next(path, plan, context.lane)
            else:
                task = next((t for t in plan.tasks if not t.completed), None)
            print(json.dumps(asdict(task) if task else None, sort_keys=True))
        else:
            print(json.dumps(asdict(validate_plan(args.slug, runtime=args.runtime)), sort_keys=True))
        return 0
    except (PlanFileError, StateError, OSError, UnicodeError) as exc:
        LOGGER.error('%s', exc)
        return 2


if __name__ == '__main__':
    sys.exit(main())
