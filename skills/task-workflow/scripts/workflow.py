#!/usr/bin/env python3
"""Run journaled task workflows; never infer faur inventory or execute shell strings."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import shlex
import subprocess
import sys
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from plan_file import (MAX_PARALLEL, SLUG_RE, GitContext, Plan, PlanFileError, Task, git_context, git_output,
                       Group, group_digest, group_message, group_message_error, lane_state_dir, mark_group_complete, mark_group_integrated,
                       message_error, successful_evidence, json_strings, parse_plan, read_plan, replace_plan, resolve_plan, set_identity)
from policy import org_repo
from state_io import StateError, atomic_write, exclusive_lock, lanes_root, plan_lock, plan_lanes_dir

LOGGER = logging.getLogger('workflow')


@dataclass(frozen=True)
class Identity:
    path: str
    branch: str
    common_dir: str
    name: str | None = None
    task_id: str | None = None


@dataclass
class ActiveTask:
    task_id: str
    start_head: str
    phase: str = 'begun'
    tree: str | None = None
    commit: str | None = None
    evidence: list[dict[str, object]] = field(default_factory=list)
    changes: list[str] = field(default_factory=list)
    error: str | None = None
    commit_failed: bool = False


@dataclass
class ActiveGroup:
    group_id: str
    assignment: str
    start_head: str
    phase: str = 'assigned'
    end_head: str | None = None
    evidence: list[dict[str, object]] = field(default_factory=list)
    checkpoint: str | None = None
    error: str | None = None
    # Squash groups (protocol 2): the verified WIP head and tree, then the squash commit.
    wip_head: str | None = None
    tree: str | None = None
    commit: str | None = None


@dataclass
class Execution:
    schema_version: int
    plan_path: str
    common_dir: str
    plan_digest: str
    phase: str
    runner: list[str]
    origin: str
    identity: Identity | None = None
    launch: dict[str, object] | None = None
    response: dict[str, object] | None = None
    active: ActiveTask | None = None
    records: list[dict[str, object]] = field(default_factory=list)
    requested_slug: str | None = None
    preview: dict[str, object] | None = None
    pending_digest: str | None = None
    revision: str | None = None
    group_protocol: int = 0
    active_group: ActiveGroup | None = None
    group_records: list[dict[str, object]] = field(default_factory=list)
    # Protocol 3 (parallel lanes): in-flight lanes and requeued groups by group ID, and the order groups landed.
    lanes: dict[str, dict[str, object]] = field(default_factory=dict)
    requeued: dict[str, dict[str, object]] = field(default_factory=dict)
    integration_order: list[str] = field(default_factory=list)
    # Protocol 3: the task HEAD when execution started; the first integration starts from it.
    start_head: str | None = None
    # Protocol 3: an execution's own cap on lanes in flight (`start --parallel`), replacing the plan's N.
    lane_limit: int | None = None


LANE_FIELDS = ('lanes', 'requeued', 'integration_order', 'start_head', 'lane_limit')
LANE_ENTRY = {'assignment': str, 'path': str, 'base': str, 'digest': str, 'status': str, 'exclusive': bool, 'attempt': int}
LANE_STATUSES = {'dispatching', 'dispatched', 'integrating', 'requeueing'}
# A lane integration's journaled intent moves through these phases, in order.
INTEGRATION_PHASES = ('started', 'picked', 'verified', 'committed', 'checkpointing')
INTEGRATION_MODES = {'fast-forward', 'cherry-pick', 'no-change'}
MERGE_DRIVER = 'task-workflow-json'
LANE_PHASES = {'assigned', 'released', 'squashing', 'verified'}


@dataclass
class LaneState:
    """One lane's own journal: its active child, child records and group phase."""
    schema_version: int
    plan_path: str
    group_id: str
    assignment: str
    path: str
    base: str
    digest: str
    active: ActiveTask | None = None
    records: list[dict[str, object]] = field(default_factory=list)
    active_group: ActiveGroup | None = None


def object_value(value: object, description: str) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(k, str) for k in value):
        raise StateError(f'{description} must be a JSON object')
    return value


def string_value(value: object, description: str) -> str:
    if not isinstance(value, str) or not value:
        raise StateError(f'{description} must be a nonempty string')
    return value


def state_path(plan: Path) -> Path:
    directory = plan.parent / '.state'
    if directory.resolve() != directory or directory.is_symlink():
        raise StateError('state directory escapes canonical plan root')
    path = directory / f'{plan.stem}.json'
    if path.is_symlink():
        raise StateError('state file is a symlink')
    return path


def save(plan: Path, state: Execution) -> None:
    data = asdict(state)
    if state.group_protocol != 3:
        # Sequential journals keep their exact shape; lane fields exist only under protocol 3.
        for key in LANE_FIELDS:
            if not data[key]:
                data.pop(key)
    atomic_write(state_path(plan), json.dumps(data, sort_keys=True, indent=2) + '\n')


def validate_lane_fields(state: Execution) -> None:
    for key in ('lanes', 'requeued'):
        value = object_value(getattr(state, key), key)
        if any(not isinstance(v, dict) for v in value.values()):
            raise StateError(f'invalid {key} entries')
    if not isinstance(state.integration_order, list) or any(not isinstance(x, str) or not x for x in state.integration_order) \
            or len(set(state.integration_order)) != len(state.integration_order):
        raise StateError('invalid integration order')
    if state.group_protocol != 3 and (state.lanes or state.requeued or state.integration_order or state.start_head is not None
                                      or state.lane_limit is not None):
        raise StateError('lane state requires group protocol 3')
    if state.start_head is not None:
        string_value(state.start_head, 'execution start HEAD')
    if state.lane_limit is not None and (type(state.lane_limit) is not int or not 1 <= state.lane_limit <= MAX_PARALLEL):
        raise StateError(f'lane limit must be an integer from 1 to {MAX_PARALLEL}')
    for group_id, entry in state.lanes.items():
        for key, kind in LANE_ENTRY.items():
            if type(entry.get(key)) is not kind or (kind is str and not entry[key]):
                raise StateError(f'lane {group_id} has an invalid {key}')
        if entry['status'] not in LANE_STATUSES or entry['attempt'] < 1 or not Path(str(entry['path'])).is_absolute():
            raise StateError(f'lane {group_id} has an invalid status, attempt or path')
        intent = entry.get('integration')
        if (entry['status'] == 'integrating') != (intent is not None):
            raise StateError(f'lane {group_id} integration intent does not match its status')
        if (entry['status'] == 'requeueing') != (entry.get('requeue') is not None):
            raise StateError(f'lane {group_id} requeue intent does not match its status')
        if entry.get('requeue') is not None:
            requeue = object_value(entry['requeue'], f'lane {group_id} requeue')
            if (requeue.get('hint') is None) != (requeue.get('ref') is None) or not isinstance(requeue.get('reason'), str):
                raise StateError(f'lane {group_id} has an invalid requeue intent')
        if intent is not None:
            intent = object_value(intent, f'lane {group_id} integration')
            if intent.get('phase') not in INTEGRATION_PHASES or intent.get('mode') not in INTEGRATION_MODES:
                raise StateError(f'lane {group_id} has an unknown integration phase or mode')
            for key in ('head', 'commit', 'base', 'wip_head'):
                string_value(intent.get(key), f'lane {group_id} integration {key}')
            for key in ('records', 'lane_evidence', 'evidence'):
                if not isinstance(intent.get(key), list) or any(not isinstance(x, dict) for x in intent[key]):
                    raise StateError(f'lane {group_id} integration has invalid {key}')
    if set(state.lanes) & set(state.integration_order):
        raise StateError('an integrated group still has a lane')


def load(plan: Path) -> Execution:
    try:
        data = object_value(json.loads(state_path(plan).read_text()), 'execution state')
        if type(data.get('schema_version')) is not int or data.get('schema_version') != 1 or data.get('plan_path') != str(plan):
            raise StateError('unsupported or mismatching execution state identity')
        identity = Identity(**object_value(data.pop('identity'), 'identity')) if data.get('identity') is not None else data.pop('identity', None)
        active = ActiveTask(**object_value(data.pop('active'), 'active task')) if data.get('active') is not None else data.pop('active', None)
        active_group = ActiveGroup(**object_value(data.pop('active_group'), 'active group')) if data.get('active_group') is not None else data.pop('active_group', None)
        state = Execution(**data, identity=identity, active=active, active_group=active_group)
        if type(state.group_protocol) is not int or state.group_protocol not in {0, 1, 2, 3}:
            raise StateError('unsupported execution group protocol')
        validate_lane_fields(state)
        if not isinstance(state.group_records, list) or any(not isinstance(x, dict) for x in state.group_records):
            raise StateError('invalid group records')
        if active_group:
            if active_group.phase not in {'assigned', 'released', 'squashing', 'checkpointing'}:
                raise StateError('unknown group checkpoint phase')
            for label, value in [('group ID', active_group.group_id), ('assignment', active_group.assignment), ('group start HEAD', active_group.start_head)]:
                string_value(value, label)
            if not isinstance(active_group.evidence, list) or any(not isinstance(x, dict) for x in active_group.evidence):
                raise StateError('invalid group evidence')
        if not isinstance(state.runner, list) or not state.runner or any(not isinstance(x, str) or not x for x in state.runner):
            raise StateError('invalid recorded argv runner')
        if not isinstance(state.records, list) or any(not isinstance(x, dict) for x in state.records):
            raise StateError('invalid task records')
        for label, value in [('common_dir', state.common_dir), ('plan_digest', state.plan_digest), ('phase', state.phase), ('origin', state.origin)]:
            string_value(value, label)
        if state.phase not in {'prepared', 'creating', 'created', 'ready', 'revising'}:
            raise StateError('unknown execution phase')
        if state.identity:
            for label, value in [('path', state.identity.path), ('branch', state.identity.branch), ('identity common_dir', state.identity.common_dir)]:
                string_value(value, label)
        if state.active:
            if state.active.phase not in {'begun', 'committing', 'committed', 'no-change'}:
                raise StateError('unknown active transaction phase')
            string_value(state.active.task_id, 'active task ID')
            string_value(state.active.start_head, 'active start HEAD')
            if not isinstance(state.active.evidence, list) or not isinstance(state.active.changes, list) or any(not isinstance(x, str) for x in state.active.changes):
                raise StateError('invalid active evidence/paths')
            if type(state.active.commit_failed) is not bool:
                raise StateError('invalid active commit failure marker')
        return state
    except (OSError, ValueError, TypeError) as exc:
        raise StateError(f'cannot read execution state: {exc}') from exc


def lane_state_path(plan: Path, group_id: str) -> Path:
    directory = lane_state_dir(plan)
    if directory.is_symlink() or directory.resolve().parent != state_path(plan).parent:
        raise StateError('lane state directory escapes canonical plan root')
    path = directory / f'{group_id}.json'
    if path.is_symlink():
        raise StateError('lane state file is a symlink')
    return path


@contextmanager
def lane_lock(plan: Path, group_id: str) -> Iterator[None]:
    """Per-lane lock; taken after the plan lock when both are needed, never before it."""
    path = lane_state_path(plan, group_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(path.with_suffix('.lock'), f'lane {group_id}', plan=str(plan), group=group_id):
        yield


def save_lane(plan: Path, lane: LaneState) -> None:
    atomic_write(lane_state_path(plan, lane.group_id), json.dumps(asdict(lane), sort_keys=True, indent=2) + '\n')


def load_lane(plan: Path, group_id: str) -> LaneState:
    try:
        data = object_value(json.loads(lane_state_path(plan, group_id).read_text()), 'lane state')
        if type(data.get('schema_version')) is not int or data.get('schema_version') != 1 \
                or data.get('plan_path') != str(plan) or data.get('group_id') != group_id:
            raise StateError('unsupported or mismatching lane state identity')
        active = ActiveTask(**object_value(data.pop('active'), 'lane active task')) if data.get('active') is not None else data.pop('active', None)
        group = ActiveGroup(**object_value(data.pop('active_group'), 'lane group')) if data.get('active_group') is not None else data.pop('active_group', None)
        lane = LaneState(**data, active=active, active_group=group)
        for label in ('assignment', 'path', 'base', 'digest'):
            string_value(getattr(lane, label), f'lane {label}')
        if not isinstance(lane.records, list) or any(not isinstance(x, dict) for x in lane.records):
            raise StateError('invalid lane child records')
        if group is None or group.group_id != group_id or group.assignment != lane.assignment or group.start_head != lane.base:
            raise StateError('lane group phase does not match its lane')
        if group.phase not in LANE_PHASES:
            raise StateError('unknown lane group phase')
        if not isinstance(group.evidence, list) or any(not isinstance(x, dict) for x in group.evidence):
            raise StateError('invalid lane group evidence')
        if active is not None:
            if active.phase not in {'begun', 'committing', 'committed', 'no-change'}:
                raise StateError('unknown lane child transaction phase')
            string_value(active.task_id, 'lane active task ID')
            string_value(active.start_head, 'lane active start HEAD')
        return lane
    except (OSError, ValueError, TypeError) as exc:
        raise StateError(f'cannot read lane state: {exc}') from exc


def lane_path(common_dir: str, slug: str, group_id: str) -> Path:
    """`<lanes-root>/<repo-digest>/<slug>/<group-id>`; its sidecar sits beside it as `<group-id>.json`."""
    return plan_lanes_dir(common_dir, slug) / group_id


def run_faur(runner: list[str], cwd: Path, *args: str) -> dict[str, object]:
    """Require a clean versioned JSON envelope before trusting any identity."""
    try:
        result = subprocess.run([*runner, *args], cwd=cwd, capture_output=True, text=True)
    except OSError as exc:
        raise StateError(f'faur unavailable: {exc}; install a version supporting context/task JSON or supply --faur-argv') from exc
    try:
        data = object_value(json.loads(result.stdout), 'faur response')
    except (ValueError, StateError) as exc:
        raise StateError(f'faur lacks the required JSON contract: {result.stderr.strip() or result.stdout.strip()}') from exc
    if type(data.get('schema_version')) is not int or data['schema_version'] != 1 or data.get('command') != args[0]:
        raise StateError('unsupported faur JSON schema/command; require schema_version 1')
    if result.returncode or data.get('ok') is not True:
        raise StateError(f'faur {args[0]} failed: {data.get("error", result.stderr.strip())}')
    return data


def context_identity(data: dict[str, object], expected_common: str) -> Identity:
    workspace = object_value(data.get('workspace'), 'faur workspace')
    if workspace.get('common_dir') != expected_common:
        raise StateError('faur returned a different Git common directory')
    worktree = object_value(data.get('worktree'), 'faur worktree')
    path = string_value(worktree.get('path'), 'worktree.path')
    if str(Path(path).resolve()) != path or not Path(path).is_dir():
        raise StateError('faur worktree path is not canonical and present')
    lookup = object_value(data.get('task'), 'task context')
    status = lookup.get('status')
    if status not in {'none', 'valid'}:
        raise StateError(f'faur task metadata is {status}: {lookup.get("error")}')
    record = object_value(lookup.get('record'), 'task record') if status == 'valid' else None
    return Identity(path, string_value(worktree.get('branch'), 'branch'), expected_common,
                    string_value(worktree.get('name'), 'name'), string_value(record.get('task_id'), 'task ID') if record else None)


def created_identity(data: dict[str, object], common: str) -> Identity:
    worktree = object_value(data.get('worktree'), 'created worktree')
    record = object_value(data.get('task'), 'created task record')
    if record.get('schema_version') != 1 or object_value(record.get('workspace'), 'task workspace').get('common_dir') != common:
        raise StateError('created task record schema/workspace mismatch')
    task_id = string_value(data.get('task_id'), 'created task ID')
    if record.get('task_id') != task_id or data.get('dry_run') is not False:
        raise StateError('created task ID mismatch or unexpected preview')
    if record.get('phase') != 'ready':
        raise StateError(f'faur task creation/setup incomplete: {record.get("phase")}')
    return Identity(string_value(worktree.get('path'), 'path'), string_value(worktree.get('branch'), 'branch'), common,
                    string_value(worktree.get('name'), 'name'), task_id)


def plain_identity(context: GitContext, cwd: Path) -> Identity:
    root = Path(git_output(cwd, 'rev-parse', '--show-toplevel')).resolve()
    branch = git_output(root, 'symbolic-ref', '--quiet', '--short', 'HEAD')
    actual = git_context(root)
    if actual.common_dir != context.common_dir:
        raise StateError('plain worktree belongs to a different repository')
    return Identity(str(root), branch, str(actual.common_dir))


def check_identity(state: Execution, context: GitContext, *, require_cwd: bool = True) -> Path:
    identity = state.identity
    if identity is None or state.common_dir != str(context.common_dir):
        raise StateError('missing or mismatching repository identity')
    path = Path(identity.path)
    if not path.is_dir() or path.resolve() != path:
        raise StateError('recorded worktree is missing or moved')
    if require_cwd and not Path.cwd().resolve().is_relative_to(path):
        raise StateError(f'run this command from recorded worktree: {path}')
    current = context_identity(run_faur(state.runner, path, 'context', '--json'), state.common_dir) if context.is_faur else plain_identity(context, path)
    if current != identity:
        raise StateError('recorded worktree branch/path/task identity changed')
    return path


def in_progress(path: Path) -> bool:
    for name in ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-merge', 'rebase-apply', 'BISECT_START'):
        target = Path(git_output(path, 'rev-parse', '--git-path', name))
        if (path / target).exists():
            return True
    return False


def clean(path: Path) -> bool:
    return not git_output(path, 'status', '--porcelain', '--untracked-files=all')


def sync_git(path: Path, *args: str) -> str:
    result = subprocess.run(['git', *args], cwd=path, capture_output=True, text=True)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise StateError(f"git {' '.join(args)} failed in {path}: {detail}")
    return result.stdout.strip()


def remote_upstream(path: Path, branch: str, remotes: list[str], runner: list[str],
                    faur_data: dict[str, object] | None) -> str:
    """Resolve the branch's remote upstream, following recorded task bases when needed."""
    start_branch = branch
    seen: set[str] = set()
    remote_refs = set(git_output(path, 'for-each-ref', '--format=%(refname)', 'refs/remotes').splitlines())
    while branch not in seen:
        seen.add(branch)
        upstream = git_output(path, 'for-each-ref', '--format=%(upstream)', f'refs/heads/{branch}')
        if upstream and not upstream.startswith('refs/heads/'):
            return upstream
        if upstream:
            branch, faur_data = upstream.removeprefix('refs/heads/'), None
            continue
        matches = [f'refs/remotes/{remote}/{branch}' for remote in remotes
                   if f'refs/remotes/{remote}/{branch}' in remote_refs]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            break
        lookup = object_value(faur_data.get('task'), 'task context') if faur_data else {}
        if lookup.get('status') != 'valid':
            break
        record = object_value(lookup.get('record'), 'task record')
        base = object_value(record.get('base', {}), 'task base')
        if base.get('explicit') is True:
            ref = string_value(base.get('ref'), 'task base ref')
            if ref in remote_refs or f'refs/remotes/{ref}' in remote_refs:
                return ref if ref in remote_refs else f'refs/remotes/{ref}'
            branch, faur_data = ref.removeprefix('refs/heads/'), None
            continue
        launch = object_value(record.get('launch'), 'task launch')
        launch_path = Path(string_value(launch.get('path'), 'task launch path'))
        faur_data = run_faur(runner, launch_path, 'context', '--json')
        identity = context_identity(faur_data, str(git_context(path).common_dir))
        if identity.path != str(launch_path) or identity.branch != launch.get('branch'):
            raise StateError(f'recorded task launch changed: {launch_path}')
        branch = identity.branch
    raise StateError(f'cannot determine a unique remote upstream for {start_branch}; configure its upstream or select a tracked worktree')


def sync_branch(path: Path, *, runner: list[str], faur_data: dict[str, object] | None = None) -> str:
    """Fetch every configured remote and apply only a safe fast-forward to the target."""
    branch = git_output(path, 'symbolic-ref', '--quiet', '--short', 'HEAD')
    if in_progress(path):
        raise StateError(f'finish the Git operation in progress before syncing {path}')
    before = git_output(path, 'rev-parse', 'HEAD')
    remotes = git_output(path, 'remote').splitlines()
    if not remotes:
        LOGGER.info('no Git remotes configured for %s', path)
        return before
    for remote in remotes:
        sync_git(path, 'fetch', '--prune', '--', remote)
    upstream = remote_upstream(path, branch, remotes, runner, faur_data)
    upstream_head = sync_git(path, 'rev-parse', '--verify', f'{upstream}^{{commit}}')
    if git_output(path, 'symbolic-ref', '--quiet', '--short', 'HEAD') != branch:
        raise StateError(f'branch changed while fetching in {path}; retry from the intended worktree')
    sync_git(path, 'merge', '--ff-only', '--no-autostash', '--no-overwrite-ignore', upstream_head)
    head = git_output(path, 'rev-parse', 'HEAD')
    LOGGER.info('%s %s %s at %s', branch, 'fast-forwarded to' if head != before else 'contains', upstream, head)
    return head


def lane_limit(plan: Plan, state: Execution) -> int:
    """Lanes allowed in flight: the execution's `start --parallel` override, else the plan's `Parallel:`."""
    return state.lane_limit if state.lane_limit is not None else plan.parallel


def check_parallel_override(plan: Plan, parallel: int | None) -> None:
    if parallel is None:
        return
    if plan.parallel < 2:
        raise StateError('--parallel requires a plan with Parallel: N >= 2; a sequential plan cannot switch to lanes')
    if not 1 <= parallel <= MAX_PARALLEL:
        raise StateError(f'--parallel requires an integer from 1 to {MAX_PARALLEL}')


def set_lane_limit(path: Path, plan: Plan, state: Execution, parallel: int | None) -> None:
    """Record an execution's lane cap; the plan's N is the default and is never rewritten."""
    if parallel is None:
        return
    value = None if parallel == plan.parallel else parallel
    if value != state.lane_limit:
        LOGGER.info('lane limit for this execution: %s (plan Parallel: %s)', parallel, plan.parallel)
        state.lane_limit = value
        save(path, state)


def start(slug: str, *, runner: list[str], existing: str | None = None, recover_task_id: str | None = None,
          parallel: int | None = None) -> Execution:
    path, context = resolve_plan(slug)
    with plan_lock(path):
        plan = read_plan(path, context, runtime=True)
        check_parallel_override(plan, parallel)
        common = str(context.common_dir)
        if state_path(path).exists():
            state = load(path)
            if state.common_dir != common or state.runner != runner:
                raise StateError('startup repository/argv runner changed; use the recorded runner')
            if state.phase == 'ready':
                if plan.digest != state.plan_digest:
                    raise StateError('plan drift since startup; state preserved')
                check_identity(state, context)
                set_lane_limit(path, plan, state, parallel)
                return state
            if state.origin != str(Path.cwd().resolve()):
                raise StateError('resume startup from its recorded origin directory')
        else:
            state = Execution(1, str(path), common, plan.digest, 'prepared', runner, str(Path.cwd().resolve()), requested_slug=plan.worktree, group_protocol=group_protocol(plan))
            if any(g.completed for g in plan.groups):
                raise StateError('checked groups require their original execution checkpoint journal; cannot adopt bare group Evidence')
            if context.is_faur and existing:
                data = run_faur(runner, Path.cwd(), 'context', '--json')
                context_identity(data, common)
                state.launch = object_value(data.get('worktree'), 'launch')
                reused = run_faur(runner, Path.cwd(), 'context', existing, '--json')
                state.identity = context_identity(reused, common)
                sync_branch(Path(state.identity.path), runner=runner, faur_data=reused)
                state.response = reused
                if state.identity.task_id is None and plan.launch_worktree:
                    legacy_launch = run_faur(runner, Path(plan.launch_worktree), 'context', '--json')
                    checked = context_identity(legacy_launch, common)
                    if checked.path != plan.launch_worktree or checked.branch != plan.launch_branch:
                        raise StateError('legacy launch metadata disagrees with faur context')
                    state.launch = object_value(legacy_launch.get('worktree'), 'legacy launch')
                state.phase = 'created'
            elif not context.is_faur:
                if existing:
                    raise StateError('--existing is only valid in a faur workspace')
                state.identity = plain_identity(context, Path.cwd())
                sync_branch(Path(state.identity.path), runner=runner)
                state.phase = 'created'
            if state.phase == 'created':
                save(path, state)
        if state.phase == 'creating' and state.response is not None:
            state.identity = created_identity(state.response, common)
            state.phase = 'created'
            save(path, state)
        if state.phase == 'creating':
            # No second add: an unacknowledged subprocess may already have succeeded.
            if not recover_task_id:
                raise StateError('startup interrupted before durable faur response; inspect faur context and retry with --recover-task-id <immutable-id>; no second task will be created')
            preview = object_value(state.preview, 'creation preview')
            name = string_value(object_value(preview.get('worktree'), 'preview worktree').get('name'), 'preview name')
            recovered = run_faur(runner, Path.cwd(), 'context', name, '--json')
            identity = context_identity(recovered, common)
            lookup = object_value(recovered.get('task'), 'recovered lookup')
            record = object_value(lookup.get('record'), 'recovered record')
            if identity.task_id != recover_task_id or record.get('requested_slug') != state.requested_slug:
                raise StateError('recovery task ID/request does not match startup intent')
            launch = object_value(record.get('launch'), 'recovered launch')
            if state.launch is None or any(launch.get(k) != state.launch.get(k) for k in ('path', 'branch', 'head')):
                raise StateError('recovery launch identity changed')
            state.response = {'task': record, 'worktree': recovered['worktree'], 'launch': launch}
            state.identity = identity
            state.phase = 'created'
            save(path, state)
        if state.phase == 'prepared':
            if plan.digest != state.plan_digest:
                raise StateError('plan drift before creation')
            data = run_faur(runner, Path.cwd(), 'context', '--json')
            launch = context_identity(data, common)
            head = sync_branch(Path(launch.path), runner=runner, faur_data=data)
            state.launch = {**object_value(data.get('worktree'), 'launch'), 'head': head}
            # Faur selects the task identity using the refs fetched by sync_branch.
            add = ('add', str(state.requested_slug), '--task', '--unique', '--json', '--no-fetch')
            state.preview = run_faur(runner, Path.cwd(), *add, '--dry-run')
            if state.preview.get('dry_run') is not True or not isinstance(state.preview.get('worktree'), dict):
                raise StateError('faur does not support strict task creation previews')
            state.phase = 'creating'
            save(path, state)
            response = run_faur(runner, Path.cwd(), *add)
            state.response = response
            save(path, state)  # Preserve acknowledgement even if validation fails.
            state.identity = created_identity(response, common)
            state.phase = 'created'
            save(path, state)
        if state.phase != 'created' or state.identity is None:
            raise StateError(f'unsupported startup journal phase: {state.phase}')
        if context.is_faur:
            response = object_value(state.response, 'startup response')
            launch = response.get('launch')
            if launch is None and state.identity.task_id:
                record = object_value(object_value(response.get('task'), 'lookup').get('record'), 'task record')
                launch = record.get('launch')
            launch = object_value(launch if launch is not None else state.launch, 'launch identity')
            content = set_identity(plan, str(state.identity.name), string_value(launch.get('path'), 'launch path'), string_value(launch.get('branch'), 'launch branch'))
            expected = hashlib.sha256(content.encode()).hexdigest()
            if plan.digest != state.plan_digest and plan.digest != expected:
                raise StateError('plan drift after creation; task identity preserved')
            state.pending_digest = expected
            # Journal expected replacement before writing Markdown.
            save(path, state)
            if plan.content != content:
                plan = replace_plan(path, context, plan, content)
        from completion import import_completed
        state.records = import_completed(Path(state.identity.path), plan)
        if state.group_protocol == 3 and state.start_head is None:
            state.start_head = git_output(Path(state.identity.path), 'rev-parse', 'HEAD')
        if parallel is not None:
            state.lane_limit = None if parallel == plan.parallel else parallel
        state.plan_digest = plan.digest
        state.pending_digest = None
        state.phase = 'ready'
        save(path, state)
        check_identity(state, context, require_cwd=False)
        return state


def group_protocol(plan: Plan) -> int:
    """0 flat, 1 grouped with verified child commits, 2 grouped with one squash commit per group,
    3 squash groups run in parallel lanes (`Parallel: N` with N >= 2)."""
    if plan.parallel >= 2:
        return 3
    return (2 if plan.squash else 1) if plan.groups else 0


def begin(slug: str, *, group_id: str | None = None, assignment: str | None = None) -> Execution | LaneState:
    path, context = resolve_plan(slug)
    if lane_protocol(path):
        return lane_begin(path, context, group_id, assignment)
    with plan_lock(path):
        plan = read_plan(path, context, runtime=True)
        state = load(path)
        worktree = check_identity(state, context)
        if state.phase != 'ready' or plan.digest != state.plan_digest:
            raise StateError('startup incomplete or plan drift; state preserved')
        task = next((t for t in plan.tasks if not t.completed), None)
        check_scope(plan, state, group_id, assignment, task)
        if task is None:
            raise StateError('all tasks are already complete')
        if state.active:
            if state.active.task_id != task.id:
                raise StateError('another task is already active')
            return state
        if not clean(worktree) or in_progress(worktree):
            raise StateError('begin requires a clean worktree without Git operations in progress')
        try:
            error = message_error(task, org=org_repo(worktree))
        except ValueError as exc:
            raise StateError(str(exc)) from exc
        if error:
            raise StateError(f'{error}; revise the plan before beginning')
        state.active = ActiveTask(task.id, git_output(worktree, 'rev-parse', 'HEAD'))
        save(path, state)
        return state


def check_scope(plan: Plan, state: Execution, group_id: str | None,
                assignment: str | None, task: Task | None = None, *, lane: LaneState | None = None) -> None:
    if lane is not None:
        # A lane works on its own group, wherever that group sits in plan order.
        group = lane.active_group
        if state.group_protocol != 3 or group is None or group.group_id != group_id or group.assignment != assignment:
            raise StateError('wrong or stale lane assignment; use the token lane-dispatch returned')
        if group.phase != 'assigned':
            raise StateError('lane assignment is released or verified; child execution refused')
        if task is not None and task.group_id != group.group_id:
            raise StateError('worker cannot advance across its execution group boundary')
        return
    if not plan.groups:
        if state.group_protocol or state.active_group or state.group_records or group_id or assignment:
            raise StateError('flat execution does not accept group assignments')
        return
    active = state.active_group
    if state.group_protocol not in {1, 2} or active is None:
        raise StateError('grouped execution requires group-begin and a durable assignment')
    if active.group_id != group_id or active.assignment != assignment:
        raise StateError('wrong or stale group assignment; use the recorded group and assignment')
    if active.phase != 'assigned':
        raise StateError('worker assignment is released or checkpointing; child execution refused')
    pending = next((g for g in plan.groups if not g.completed), None)
    if pending is None or pending.id != active.group_id or (task is not None and task.group_id != pending.id):
        raise StateError('worker cannot advance across its execution group boundary')


def group_ready(path: Path, context: GitContext, plan: Plan, state: Execution,
                *, recovery: bool = False) -> Path:
    worktree = check_identity(state, context)
    if not plan.groups or state.group_protocol not in {1, 2}:
        raise StateError('operation requires a grouped execution journal')
    if state.phase != 'ready' or (state.pending_digest and not recovery) or (plan.digest != state.plan_digest and not (recovery and plan.digest == state.pending_digest)):
        raise StateError('unresolved transaction or plan drift; preserve group journal')
    if state.active and not recovery:
        raise StateError('child transaction remains active; finish that exact child first')
    squashing = recovery and state.active_group is not None and state.active_group.phase == 'squashing'
    if in_progress(worktree) or (not clean(worktree) and not squashing):
        raise StateError('group operation requires a clean worktree without Git operations')
    return worktree


def group_next(slug: str) -> dict[str, object]:
    path, context = resolve_plan(slug)
    with plan_lock(path):
        plan = read_plan(path, context, runtime=True)
        state = load(path)
        group_ready(path, context, plan, state)
        from completion import validate_prefix, validate_groups
        worktree = Path(state.identity.path)
        validate_prefix(worktree, plan, state)
        validate_groups(plan, state)
        group = next((g for g in plan.groups if not g.completed), None)
        return {'group': asdict(group) if group else None,
                'assignment': asdict(state.active_group) if state.active_group else None}


def group_begin(slug: str, group_id: str) -> Execution:
    path, context = resolve_plan(slug)
    with plan_lock(path):
        plan = read_plan(path, context, runtime=True)
        state = load(path)
        worktree = group_ready(path, context, plan, state)
        from completion import validate_prefix, validate_groups
        validate_prefix(worktree, plan, state)
        validate_groups(plan, state)
        group = next((g for g in plan.groups if not g.completed), None)
        if group is None or group.id != group_id:
            raise StateError('group-begin requires the next pending group ID')
        try:
            error = group_message_error(group, org=org_repo(worktree))
        except ValueError as exc:
            raise StateError(str(exc)) from exc
        if error:
            raise StateError(f'{error}; revise the plan before beginning')
        if state.active_group:
            if state.active_group.group_id != group_id or state.active_group.phase != 'assigned':
                raise StateError('existing assignment must be recovered or checkpointed; never replace it')
            return state
        state.active_group = ActiveGroup(group_id, uuid.uuid4().hex, git_output(worktree, 'rev-parse', 'HEAD'))
        save(path, state)
        return state


def assigned_group(plan: Plan, state: Execution, group_id: str, assignment: str) -> Group:
    active = state.active_group
    if active is None or active.group_id != group_id or active.assignment != assignment:
        raise StateError('wrong or stale group assignment')
    group = next((g for g in plan.groups if g.id == group_id), None)
    if group is None:
        raise StateError('assigned group is missing from plan')
    return group


def group_release(slug: str, group_id: str, assignment: str) -> Execution | LaneState:
    """Coordinator calls only after its worker has returned; never replaces a token."""
    path, context = resolve_plan(slug)
    if lane_protocol(path):
        return lane_release(path, context, group_id, assignment)
    with plan_lock(path):
        plan = read_plan(path, context, runtime=True)
        state = load(path)
        worktree = group_ready(path, context, plan, state)
        group = assigned_group(plan, state, group_id, assignment)
        if any(not t.completed for t in plan.tasks if t.group_id == group_id):
            raise StateError('release requires every assigned child complete')
        from completion import validate_prefix, validate_groups
        validate_prefix(worktree, plan, state)
        validate_groups(plan, state)
        if group.completed or state.active_group.phase not in {'assigned', 'released'}:
            raise StateError('assignment cannot be released in its current phase')
        state.active_group.phase = 'released'
        save(path, state)
        return state


def group_complete(slug: str, group_id: str, assignment: str, *, accepted: bool) -> Execution | LaneState:
    path, context = resolve_plan(slug)
    if lane_protocol(path):
        return lane_group_complete(path, context, group_id, assignment, accepted=accepted)
    with plan_lock(path):
        plan = read_plan(path, context, runtime=True)
        state = load(path)
        worktree = group_ready(path, context, plan, state, recovery=True)
        if state.active:
            raise StateError('group completion requires no active child transaction')
        group = assigned_group(plan, state, group_id, assignment)
        active = state.active_group
        assert active
        if not accepted:
            raise StateError('judge group Done when and pass --accepted before checkpointing')
        if active.phase not in {'released', 'squashing', 'checkpointing'}:
            raise StateError('wait for worker return then group-release before checkpointing')
        from completion import squash, validate_prefix, validate_groups, verification
        try:
            validate_prefix(worktree, plan, state)
            # During recovery the Markdown may already contain this checkpoint.
            validate_groups(plan, state, recovering=group_id if active.phase == 'checkpointing' else None)
            if group.commit is not None and group_message_error(group, org=org_repo(worktree)):
                raise StateError(f'{group_message_error(group, org=org_repo(worktree))}; revise the group Commit')
            head = git_output(worktree, 'rev-parse', 'HEAD')
            group_tasks = [r for r in state.records if r.get('task_id') in group.task_ids]
            if len(group_tasks) != len(group.task_ids) or group_tasks[0].get('start_head') != active.start_head:
                raise StateError('group child evidence prefix does not match assignment boundary')
            if active.phase == 'released':
                if group.completed:
                    raise StateError('group Markdown completed without checkpoint intent')
                active.error = None
                active.evidence = []
                for argv in group.verify:
                    entry = verification(argv, worktree)
                    active.evidence.append(entry)
                    save(path, state)
                    if path.read_text() != plan.content or git_output(worktree, 'rev-parse', 'HEAD') != head:
                        raise StateError('group verification changed plan or HEAD; preserve journal')
                    if not clean(worktree) or in_progress(worktree):
                        raise StateError('group verification mutated worktree; review changes before retry')
                    if entry['exit_code'] != 0:
                        raise StateError(f'group verification failed for {argv}: {entry.get("stderr", "")}')
                if group.commit is None:
                    active.end_head = head
                    active.checkpoint = mark_group_complete(plan, group_id, active.evidence)
                    state.pending_digest = hashlib.sha256(active.checkpoint.encode()).hexdigest()
                    active.phase = 'checkpointing'
                else:
                    # Journal the verified WIP head and tree before rewriting any commit.
                    active.wip_head = head
                    active.tree = git_output(worktree, 'rev-parse', 'HEAD^{tree}')
                    active.commit = None
                    active.phase = 'squashing'
                save(path, state)
            if active.phase == 'squashing':
                if not successful_evidence(group.verify, active.evidence):
                    raise StateError('squash requires the journaled successful group evidence')
                try:
                    commit = squash(worktree, active, group)
                except StateError as exc:
                    if git_output(worktree, 'rev-parse', 'HEAD') == active.wip_head:
                        # The WIP chain is restored; a fix-up child or a revised Commit comes next.
                        active.phase = 'released'
                        active.wip_head = active.tree = None
                    raise exc
                head = git_output(worktree, 'rev-parse', 'HEAD')
                active.commit = commit
                active.end_head = head
                active.checkpoint = mark_group_complete(plan, group_id, active.evidence, outcome=commit)
                state.pending_digest = hashlib.sha256(active.checkpoint.encode()).hexdigest()
                active.phase = 'checkpointing'
                save(path, state)
            if active.end_head != head or not successful_evidence(group.verify, active.evidence) or active.checkpoint is None:
                raise StateError('group checkpoint HEAD/evidence drift; preserve journal')
            if hashlib.sha256(active.checkpoint.encode()).hexdigest() != state.pending_digest:
                raise StateError('group checkpoint content differs from journal digest')
            proposed = parse_plan(active.checkpoint, is_faur=context.is_faur, runtime=True)
            expected_group = next(g for g in proposed.groups if g.id == group_id)
            if not expected_group.completed or expected_group.evidence != active.evidence:
                raise StateError('group checkpoint Markdown differs from recorded evidence')
            if plan.digest == state.pending_digest:
                updated = plan
            else:
                expected = mark_group_complete(plan, group_id, active.evidence, outcome=active.commit)
                if expected != active.checkpoint:
                    raise StateError('group checkpoint content drift')
                updated = replace_plan(path, context, plan, active.checkpoint)
            record = {'group_id': group_id, 'assignment': assignment,
                      'start_head': active.start_head, 'end_head': head,
                      'task_ids': group.task_ids, 'accepted': True, 'evidence': active.evidence}
            if group.commit is not None:
                record.update({'wip_head': active.wip_head, 'tree': active.tree, 'commit': active.commit})
            state.group_records.append(record)
            state.plan_digest = updated.digest
            state.pending_digest = None
            state.active_group = None
            save(path, state)
            return state
        except (StateError, OSError, PlanFileError, subprocess.CalledProcessError) as exc:
            # A failed final state write must leave the durable checkpoint intent intact.
            if state.active_group is not None:
                state.active_group.error = str(exc)
                save(path, state)
            raise


class LaneRefused(StateError):
    """Dispatch refused a lane it was building; the half-made lane is removed."""


def lane_coordinator(context: GitContext, plan: Plan, state: Execution, *, read_only: bool = False) -> Path:
    """Coordinator lane commands run from the task worktree on a ready protocol-3 journal.

    read_only (lane-status) also accepts the pending checkpoint of an interrupted integration, to report it.
    """
    worktree = check_identity(state, context)
    if state.group_protocol != 3:
        raise StateError('lane commands require a Parallel plan (group protocol 3)')
    pending = state.pending_digest
    checkpointing = read_only and pending is not None and any(
        e['status'] == 'integrating' and isinstance(e.get('integration'), dict)
        and e['integration'].get('phase') == 'checkpointing' for e in state.lanes.values())
    if state.phase != 'ready' or (pending and not checkpointing) or plan.digest not in {state.plan_digest, pending}:
        raise StateError('unresolved transaction or plan drift; preserve the lane journals')
    if state.active or state.active_group:
        raise StateError('protocol 3 runs children only inside lanes; resolve the sequential transaction first')
    return worktree


def lane_schedule(plan: Plan, state: Execution) -> dict[str, object]:
    """Dispatchable groups under the conflict graph, the in-flight lanes and the exclusive rules."""
    import schedule
    graph = schedule.conflicts(plan)
    integrated = set(state.integration_order)
    in_flight = set(state.lanes)
    done = integrated | {g.id for g in plan.groups if g.completed}
    order = {g.id: i for i, g in enumerate(plan.groups)}
    candidates = schedule.ready(plan, integrated, in_flight, graph=graph)
    blocked: dict[str, list[str]] = {}
    for group in plan.groups:
        if group.id in done or group.id in in_flight or group.id in candidates:
            continue
        blocked[group.id] = sorted((n for n in graph.get(group.id, set())
                                    if n in in_flight or (order[n] < order[group.id] and n not in done)), key=order.get)
    exclusive_pending = [g.id for g in plan.groups if g.id in state.requeued and g.id not in in_flight and g.id not in done]
    running_exclusive = sorted((g for g, e in state.lanes.items() if e['exclusive']), key=order.get)
    ready_exclusive = [g for g in candidates if g in state.requeued]
    if running_exclusive:
        dispatchable: list[str] = []
        blocked.update({g: running_exclusive for g in candidates})
    elif ready_exclusive:
        # A ready requeued group drains the lanes and then runs alone; nothing else starts meanwhile.
        first = ready_exclusive[0]
        dispatchable = [] if in_flight else [first]
        blocked.update({g: [first] for g in candidates if g != first})
        if in_flight:
            blocked[first] = sorted(in_flight, key=order.get)
    else:
        dispatchable = candidates
    return {'ready': dispatchable, 'blocked': blocked, 'exclusive_pending': exclusive_pending}


def lane_status(slug: str) -> dict[str, object]:
    """Read-only coordinator view: in-flight lanes, ready and blocked groups, pending exclusive groups, N."""
    path, context = resolve_plan(slug)
    plan = read_plan(path, context, runtime=True)
    state = load(path)
    lane_coordinator(context, plan, state, read_only=True)
    lanes: dict[str, dict[str, object]] = {}
    for group_id, entry in state.lanes.items():
        journal = lane_state_path(path, group_id)
        lane = load_lane(path, group_id) if journal.exists() else None
        lanes[group_id] = {**entry, 'phase': lane.active_group.phase if lane and lane.active_group else None,
                           'commit': lane.active_group.commit if lane and lane.active_group else None}
        intent = entry.get('integration')
        if isinstance(intent, dict):
            # The intent holds records, evidence and the Markdown checkpoint; report only where it stands.
            lanes[group_id]['integration'] = {k: intent.get(k) for k in ('phase', 'mode', 'error')}
    limit = lane_limit(plan, state)
    return {'parallel': plan.parallel, 'limit': limit, 'slots': max(0, limit - len(state.lanes)), 'lanes': lanes,
            'requeued': state.requeued, 'integrated': state.integration_order, **lane_schedule(plan, state)}


def worktree_entries(cwd: Path) -> dict[Path, dict[str, str]]:
    """`git worktree list --porcelain` as {resolved path: attributes}."""
    entries: dict[Path, dict[str, str]] = {}
    current: dict[str, str] | None = None
    for line in git_output(cwd, 'worktree', 'list', '--porcelain').splitlines():
        if line.startswith('worktree '):
            current = {}
            entries[Path(line.removeprefix('worktree ')).resolve()] = current
        elif current is not None and line:
            key, _, value = line.partition(' ')
            current[key] = value
    return entries


def lane_sidecar_path(lane: Path) -> Path:
    return lane.parent / f'{lane.name}.json'


def lane_directory(lane: Path) -> None:
    """Create the private lane parents, refusing symlinked components below the lanes root."""
    root = lanes_root()
    for directory in (root.parent, root, lane.parent.parent, lane.parent):
        if directory.is_symlink():
            raise StateError(f'refusing symlinked lane directory: {directory}')
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)


def link_lane(worktree: Path, lane: Path, links: list[str]) -> None:
    """Symlink each Lane links entry from the task worktree; each must exist there and be ignored in the lane."""
    for link in links:
        source, target = worktree / link, lane / link
        if not source.exists():
            raise LaneRefused(f'Lane links entry {link} is missing in the task worktree {worktree}')
        if target.is_symlink():
            if os.readlink(target) != str(source):
                raise LaneRefused(f'Lane links entry {link} already links elsewhere in the lane')
        elif target.exists():
            raise LaneRefused(f'Lane links entry {link} already exists in the lane; it must be untracked and ignored')
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(source, target)
        result = subprocess.run(['git', 'check-ignore', '-q', '--', link], cwd=lane, capture_output=True, text=True)
        if result.returncode == 1:
            raise LaneRefused(f'Lane links entry {link} is not Git-ignored in the lane; ignore it without a trailing '
                              'slash (a directory-only pattern does not match a symlink)')
        if result.returncode:
            raise StateError(f'git check-ignore failed for {link}: {result.stderr.strip()}')


def remove_lane(plan: Path, worktree: Path, group_id: str, lane: Path, links: list[str]) -> None:
    """Remove a lane worktree, its links, sidecar and journal; never follow a link into the task worktree."""
    for link in links:
        target = lane / link
        if target.is_symlink():
            target.unlink()
    if lane.resolve() in worktree_entries(worktree):
        sync_git(worktree, 'worktree', 'remove', '--force', str(lane))
    elif lane.is_dir() and not any(lane.iterdir()):
        lane.rmdir()
    elif lane.exists() or lane.is_symlink():
        raise StateError(f'unregistered lane directory is not empty; review it: {lane}')
    lane_sidecar_path(lane).unlink(missing_ok=True)
    lane_state_path(plan, group_id).unlink(missing_ok=True)
    for directory in (lane.parent, lane.parent.parent):
        # Drop the plan's and repository's lane directories once their last lane is gone.
        if directory.is_dir() and not directory.is_symlink() and not any(directory.iterdir()):
            directory.rmdir()


def create_lane(path: Path, plan: Plan, state: Execution, worktree: Path, group_id: str, entry: dict[str, object]) -> None:
    """Each step is idempotent, so a repeated dispatch resumes an interrupted one."""
    lane, base, token = Path(str(entry['path'])), str(entry['base']), str(entry['assignment'])
    lane_directory(lane)
    registered = worktree_entries(worktree).get(lane.resolve())
    if registered is None:
        if lane.exists() or lane.is_symlink():
            raise StateError(f'leftover lane directory blocks dispatch; review and remove it: {lane}')
        sync_git(worktree, 'worktree', 'add', '--detach', str(lane), base)
    elif 'detached' not in registered or registered.get('HEAD') != base:
        raise StateError(f'registered lane is not a detached worktree at its base: {lane}')
    sidecar = {'plan_path': str(path), 'common_dir': state.common_dir, 'slug': path.stem,
               'group_id': group_id, 'assignment': token}
    atomic_write(lane_sidecar_path(lane), json.dumps(sidecar, sort_keys=True, indent=2) + '\n')
    link_lane(worktree, lane, plan.lane_links)
    with lane_lock(path, group_id):
        if lane_state_path(path, group_id).exists():
            if load_lane(path, group_id).assignment != token:
                raise StateError(f'lane journal for {group_id} belongs to another assignment')
        else:
            save_lane(path, LaneState(1, str(path), group_id, token, str(lane), base, str(entry['digest']),
                                      active_group=ActiveGroup(group_id, token, base)))


def lane_report(group_id: str, entry: dict[str, object], state: Execution) -> dict[str, object]:
    return {'group_id': group_id, **entry, 'hint': state.requeued.get(group_id)}


def busy_lane(state: Execution, action: str, group_id: str) -> None:
    """Integration is serial: refuse another lane command while a lane is integrating or requeueing."""
    for other, entry in state.lanes.items():
        if other != group_id and entry['status'] in {'integrating', 'requeueing'}:
            command = 'lane-integrate' if entry['status'] == 'integrating' else 'lane-requeue'
            raise StateError(f'cannot {action} {group_id} while lane {other} is {entry["status"]}; '
                             f'resume it first with {command} --group {other}')


def lane_dispatch(slug: str, group_id: str) -> dict[str, object]:
    """Create a detached lane for one ready group and return its token; a repeat returns the same lane."""
    path, context = resolve_plan(slug)
    with plan_lock(path):
        plan = read_plan(path, context, runtime=True)
        state = load(path)
        # Before the coordinator checks: a checkpointing integration leaves a pending digest it would refuse unnamed.
        busy_lane(state, 'dispatch', group_id)
        worktree = lane_coordinator(context, plan, state)
        entry = state.lanes.get(group_id)
        if entry is None:
            group = plan.group(group_id)
            if group is None:
                raise StateError(f'unknown group: {group_id}')
            if group.completed or group_id in state.integration_order:
                raise StateError(f'group {group_id} is already integrated')
            schedule = lane_schedule(plan, state)
            if group_id not in schedule['ready']:
                blockers = schedule['blocked'].get(group_id, [])
                raise StateError(f'group {group_id} is not ready; blocked by: {", ".join(blockers) or "nothing dispatchable"}')
            limit = lane_limit(plan, state)
            if len(state.lanes) >= limit:
                source = f'Parallel: {plan.parallel}' if state.lane_limit is None else f'the execution limit of {limit}'
                raise StateError(f'{len(state.lanes)} lanes are in flight; {source} allows no more')
            try:
                error = group_message_error(group, org=org_repo(worktree))
            except ValueError as exc:
                raise StateError(str(exc)) from exc
            if error:
                raise StateError(f'{error}; revise the plan before dispatching')
            if in_progress(worktree) or not clean(worktree):
                raise StateError('dispatch requires a clean task worktree without Git operations in progress')
            lane = lane_path(state.common_dir, slug, group_id)
            if lane.exists() or lane.is_symlink() or lane_sidecar_path(lane).exists() or lane_state_path(path, group_id).exists():
                raise StateError(f'leftover lane state blocks dispatch of {group_id}; review and remove it: {lane}')
            requeued = state.requeued.get(group_id)
            entry = {'assignment': uuid.uuid4().hex, 'path': str(lane), 'base': git_output(worktree, 'rev-parse', 'HEAD'),
                     'digest': group_digest(plan, group_id), 'status': 'dispatching',
                     'exclusive': requeued is not None, 'attempt': 1 + (int(requeued.get('attempt', 1)) if requeued else 0)}
            state.lanes[group_id] = entry
            # Journal the lane before creating it, so an interruption resumes instead of leaking it.
            save(path, state)
        if entry['status'] in {'integrating', 'requeueing'}:
            command = 'lane-integrate' if entry['status'] == 'integrating' else 'lane-requeue'
            raise StateError(f'lane {group_id} is {entry["status"]}; resume it with {command}')
        if entry['status'] == 'dispatching':
            try:
                create_lane(path, plan, state, worktree, group_id, entry)
            except (StateError, OSError, PlanFileError) as exc:
                try:
                    remove_lane(path, worktree, group_id, Path(str(entry['path'])), plan.lane_links)
                except (StateError, OSError) as cleanup:
                    raise StateError(f'{exc}; removing the half-made lane also failed, lane journal kept: {cleanup}') from exc
                del state.lanes[group_id]
                save(path, state)
                raise
            entry['status'] = 'dispatched'
            save(path, state)
            LOGGER.info('dispatched %s into %s', group_id, entry['path'])
        return lane_report(group_id, entry, state)


def lane_protocol(path: Path) -> bool:
    """True when the plan's journal runs protocol 3; any unreadable journal takes the sequential path."""
    try:
        data = json.loads(state_path(path).read_text())
    except (OSError, ValueError, StateError):
        return False
    return isinstance(data, dict) and data.get('group_protocol') == 3


def lane_group_name(group_id: str | None) -> str:
    """A lane group ID is a slug before it names any lock or journal file."""
    if not isinstance(group_id, str) or not SLUG_RE.fullmatch(group_id):
        raise StateError('protocol 3 requires --group and --assignment from lane-dispatch')
    return group_id


@dataclass
class LaneScope:
    plan: Plan
    state: Execution
    lane: LaneState
    group: Group
    worktree: Path
    task_worktree: Path


def lane_plan_unchanged(path: Path, context: GitContext, lane: LaneState) -> bool:
    """Only this lane's group digest counts: other groups being checked or revised is not drift."""
    return group_digest(read_plan(path, context, runtime=True), lane.group_id) == lane.digest


def lane_scope(path: Path, context: GitContext, group_id: str | None, assignment: str | None,
               *, from_lane: bool = True) -> LaneScope:
    """Check the token, task identity, lane registration and group digest; hold the lane lock.

    The plan lock is never taken: the plan is read once and compared by group digest only.
    """
    group_id = lane_group_name(group_id)
    state = load(path)
    entry = state.lanes.get(group_id)
    if state.group_protocol != 3 or entry is None or entry['assignment'] != assignment or entry['status'] != 'dispatched':
        raise StateError('wrong or stale lane assignment; use the token lane-dispatch returned')
    task_worktree = check_identity(state, context, require_cwd=False)
    worktree = Path(str(entry['path']))
    cwd = Path.cwd().resolve()
    if from_lane and not cwd.is_relative_to(worktree):
        raise StateError(f'run lane operations from the lane, not the task worktree: {worktree}')
    if not from_lane and not (cwd.is_relative_to(worktree) or cwd.is_relative_to(task_worktree)):
        raise StateError(f'run this command from the task worktree or the lane: {worktree}')
    if cwd.is_relative_to(worktree) and (context.lane is None or context.lane.group_id != group_id
                                         or context.lane.assignment != assignment):
        raise StateError('lane sidecar does not match this assignment')
    registered = worktree_entries(task_worktree).get(worktree.resolve())
    if registered is None or 'detached' not in registered:
        raise StateError(f'lane is not a registered detached worktree of this repository: {worktree}')
    if subprocess.run(['git', 'merge-base', '--is-ancestor', str(entry['base']), 'HEAD'],
                      cwd=worktree, capture_output=True).returncode:
        raise StateError('lane HEAD does not descend from its recorded base')
    lane = load_lane(path, group_id)
    if (lane.assignment, lane.path, lane.base, lane.digest) != (assignment, str(worktree), entry['base'], entry['digest']):
        raise StateError('lane journal disagrees with the dispatched lane')
    plan = read_plan(path, context, runtime=True)
    group = plan.group(group_id)
    if group is None or group.completed:
        raise StateError(f'lane group {group_id} is missing or already checked in the plan')
    if group_digest(plan, group_id) != lane.digest:
        raise StateError('lane group plan drift since dispatch; lane journal preserved')
    return LaneScope(plan, state, lane, group, worktree, task_worktree)


def lane_begin(path: Path, context: GitContext, group_id: str | None, assignment: str | None) -> LaneState:
    with lane_lock(path, lane_group_name(group_id)):
        scope = lane_scope(path, context, group_id, assignment)
        lane, worktree = scope.lane, scope.worktree
        done = {r.get('task_id') for r in lane.records}
        task = next((t for t in scope.plan.tasks if t.group_id == scope.group.id and t.id not in done), None)
        if lane.active is not None:
            task = next((t for t in scope.plan.tasks if t.id == lane.active.task_id), None)
        check_scope(scope.plan, scope.state, group_id, assignment, task, lane=lane)
        if task is None:
            raise StateError('worker cannot advance across its execution group boundary; every lane child is complete')
        if lane.active:
            return lane
        if not clean(worktree) or in_progress(worktree):
            raise StateError('begin requires a clean lane without Git operations in progress')
        lane.active = ActiveTask(task.id, git_output(worktree, 'rev-parse', 'HEAD'))
        save_lane(path, lane)
        return lane


def lane_chain(worktree: Path, scope: LaneScope, *, head: str | None) -> None:
    """Child records cover the group in order, contiguous from the lane base, ending at head when given."""
    from completion import record_valid
    lane = scope.lane
    if [r.get('task_id') for r in lane.records] != scope.group.task_ids:
        raise StateError('release requires every assigned child complete, in plan order')
    previous = lane.base
    tasks = {t.id: t for t in scope.plan.tasks}
    for record in lane.records:
        if record.get('start_head') != previous:
            raise StateError('lane child commit chain is not contiguous')
        if head is not None:
            record_valid(worktree, tasks[str(record['task_id'])], record)
        previous = str(record.get('end_head'))
    if head is not None and previous != head:
        raise StateError('unrecorded commits follow the lane child chain')


def lane_release(path: Path, context: GitContext, group_id: str | None, assignment: str | None) -> LaneState:
    with lane_lock(path, lane_group_name(group_id)):
        scope = lane_scope(path, context, group_id, assignment)
        lane = scope.lane
        if lane.active is not None:
            raise StateError('child transaction remains active; finish that exact child first')
        if lane.active_group.phase not in {'assigned', 'released'}:
            raise StateError('assignment cannot be released in its current phase')
        if not clean(scope.worktree) or in_progress(scope.worktree):
            raise StateError('release requires a clean lane without Git operations')
        lane_chain(scope.worktree, scope, head=git_output(scope.worktree, 'rev-parse', 'HEAD'))
        lane.active_group.phase = 'released'
        save_lane(path, lane)
        return lane


def lane_group_complete(path: Path, context: GitContext, group_id: str | None, assignment: str | None,
                        *, accepted: bool) -> LaneState:
    """Verify and squash inside the lane, then journal `verified`; integration writes the Markdown later."""
    from completion import squash, verification
    with lane_lock(path, lane_group_name(group_id)):
        scope = lane_scope(path, context, group_id, assignment)
        lane, worktree, group = scope.lane, scope.worktree, scope.group
        active = lane.active_group
        assert active is not None
        if lane.active is not None:
            raise StateError('group completion requires no active child transaction')
        if not accepted:
            raise StateError('judge group Done when and pass --accepted before checkpointing')
        if active.phase == 'verified':
            return lane
        if active.phase not in {'released', 'squashing'}:
            raise StateError('wait for worker return then group-release before checkpointing')
        if in_progress(worktree):
            raise StateError('group operation requires a lane without Git operations')
        try:
            if active.phase == 'released':
                head = git_output(worktree, 'rev-parse', 'HEAD')
                if not clean(worktree):
                    raise StateError('group operation requires a clean lane')
                lane_chain(worktree, scope, head=head)
                error = group_message_error(group, org=org_repo(worktree))
                if error:
                    raise StateError(f'{error}; revise the group Commit')
                active.error = None
                active.evidence = []
                for argv in group.verify:
                    entry = verification(argv, worktree)
                    active.evidence.append(entry)
                    save_lane(path, lane)
                    if not lane_plan_unchanged(path, context, lane) or git_output(worktree, 'rev-parse', 'HEAD') != head:
                        raise StateError('group verification changed plan or HEAD; preserve journal')
                    if not clean(worktree) or in_progress(worktree):
                        raise StateError('group verification mutated the lane; review changes before retry')
                    if entry['exit_code'] != 0:
                        raise StateError(f'group verification failed for {argv}: {entry.get("stderr", "")}')
                active.wip_head = head
                active.tree = git_output(worktree, 'rev-parse', 'HEAD^{tree}')
                active.commit = None
                active.phase = 'squashing'
                save_lane(path, lane)
            if not successful_evidence(group.verify, active.evidence):
                raise StateError('squash requires the journaled successful group evidence')
            lane_chain(worktree, scope, head=None)
            try:
                commit = squash(worktree, active, group)
            except StateError:
                if git_output(worktree, 'rev-parse', 'HEAD') == active.wip_head:
                    # The WIP chain is restored; a fix-up child or a revised Commit comes next.
                    active.phase = 'released'
                    active.wip_head = active.tree = None
                raise
            active.commit = commit
            active.end_head = git_output(worktree, 'rev-parse', 'HEAD')
            active.phase = 'verified'
            save_lane(path, lane)
            LOGGER.info('lane %s verified at %s', group_id, commit)
            return lane
        except (StateError, OSError, PlanFileError, subprocess.CalledProcessError, ValueError) as exc:
            active.error = str(exc)
            save_lane(path, lane)
            raise


class IntegrationFailed(StateError):
    """The lane's commit does not land on the task branch: a conflict, a failed re-Verify or a refused commit."""


def merge_options(path: Path, plan: Plan) -> list[str]:
    """`-c` options routing Merge json paths to the JSON driver; never written to repository config."""
    if not plan.merge_json:
        return []
    attributes = lane_state_dir(path) / 'merge.gitattributes'
    atomic_write(attributes, ''.join(f'{pattern} merge={MERGE_DRIVER}\n' for pattern in plan.merge_json))
    driver = Path(__file__).resolve().parent / 'json_merge.py'
    command = f'{shlex.quote(sys.executable)} {shlex.quote(str(driver))} %O %A %B'
    return ['-c', f'core.attributesFile={attributes}', '-c', f'merge.{MERGE_DRIVER}.name=task-workflow JSON merge',
            '-c', f'merge.{MERGE_DRIVER}.driver={command}']


def integration_intent(path: Path, context: GitContext, plan: Plan, state: Execution, worktree: Path,
                       group_id: str, assignment: str) -> dict[str, object]:
    """Check a verified lane and the clean task worktree; return the intent journaled before HEAD moves."""
    scope = lane_scope(path, context, group_id, assignment, from_lane=False)
    lane, group = scope.lane, scope.group
    active = lane.active_group
    assert active is not None
    if lane.active is not None or active.phase != 'verified' or active.commit is None or active.wip_head is None:
        raise StateError(f'lane {group_id} is not verified; run group-release and group-complete --accepted in the lane first')
    if in_progress(scope.worktree) or not clean(scope.worktree) or git_output(scope.worktree, 'rev-parse', 'HEAD') != active.end_head:
        raise StateError(f'lane {group_id} changed after its verification; review it or lane-requeue it')
    if not successful_evidence(group.verify, active.evidence):
        raise StateError(f'lane {group_id} lacks its successful group Verify evidence')
    lane_chain(scope.worktree, scope, head=None)
    if lane.records[-1].get('end_head') != active.wip_head:
        raise StateError(f'lane {group_id} squash does not cover its WIP chain')
    from completion import commit_facts
    if active.commit == 'no-change':
        if active.tree != git_output(scope.worktree, 'rev-parse', f'{lane.base}^{{tree}}'):
            raise StateError(f'lane {group_id} no-change outcome does not match its base')
    else:
        facts = commit_facts(scope.worktree, active.commit)
        if (facts.parent, facts.tree, facts.message) != (lane.base, active.tree, group_message(group)):
            raise StateError(f'lane {group_id} commit no longer matches its verified tree and message')
    if in_progress(worktree) or not clean(worktree):
        raise StateError('integration requires a clean task worktree without Git operations in progress')
    try:
        error = group_message_error(group, org=org_repo(worktree))
    except ValueError as exc:
        raise StateError(str(exc)) from exc
    if error:
        raise StateError(f'{error}; revise the group Commit')
    head = git_output(worktree, 'rev-parse', 'HEAD')
    if subprocess.run(['git', 'merge-base', '--is-ancestor', lane.base, head], cwd=worktree, capture_output=True).returncode:
        raise StateError(f'lane {group_id} base is not on the task branch')
    mode = 'no-change' if active.commit == 'no-change' else 'fast-forward' if head == lane.base else 'cherry-pick'
    return {'phase': 'started', 'mode': mode, 'head': head, 'commit': active.commit, 'base': lane.base,
            'wip_head': active.wip_head, 'lane_tree': active.tree, 'records': lane.records,
            'lane_evidence': active.evidence, 'tree': None, 'evidence': [], 'result': None, 'checkpoint': None}


def restore_task_worktree(worktree: Path, head: str) -> None:
    """Return the task worktree to its journaled pre-integration HEAD; it was clean when the intent was journaled."""
    sync_git(worktree, 'reset', '--quiet', '--hard', head)
    sync_git(worktree, 'clean', '-fdq')
    if git_output(worktree, 'rev-parse', 'HEAD') != head or not clean(worktree) or in_progress(worktree):
        raise StateError(f'cannot restore the task worktree to {head}; review it before retrying')


def staged_only(worktree: Path) -> bool:
    """True when every change is staged: no unstaged edits and no untracked files."""
    return (subprocess.run(['git', 'diff', '--quiet'], cwd=worktree).returncode == 0
            and not git_output(worktree, 'ls-files', '--others', '--exclude-standard'))


def integrate_steps(path: Path, context: GitContext, plan: Plan, state: Execution, worktree: Path,
                    group: Group, entry: dict[str, object]) -> None:
    """Move HEAD for one journaled intent; every phase resumes after an interruption."""
    from completion import commit_facts, verification
    intent = entry['integration']
    assert isinstance(intent, dict)
    pre, commit, mode = str(intent['head']), str(intent['commit']), intent['mode']
    if intent['phase'] == 'started':
        head = git_output(worktree, 'rev-parse', 'HEAD')
        if mode == 'no-change':
            intent.update(result='no-change', evidence=intent['lane_evidence'], phase='committed')
        elif mode == 'fast-forward':
            if head == pre:
                sync_git(worktree, 'merge', '--ff-only', '--no-autostash', '--quiet', commit)
            elif head != commit:
                raise StateError('task HEAD moved during the integration; preserve the journal for review')
            intent.update(result=commit, evidence=intent['lane_evidence'], phase='committed')
        else:
            if head != pre:
                raise StateError('task HEAD moved during the integration; preserve the journal for review')
            if not clean(worktree) or in_progress(worktree):
                restore_task_worktree(worktree, pre)  # An interrupted pick; the intent proves it was clean.
            result = subprocess.run(['git', *merge_options(path, plan), 'cherry-pick', '--no-commit', commit],
                                    cwd=worktree, capture_output=True, text=True)
            if result.returncode or git_output(worktree, 'ls-files', '--unmerged'):
                detail = (result.stderr.strip() or result.stdout.strip())[-2000:]
                raise IntegrationFailed(f'cherry-pick of {commit} conflicts with the task branch: {detail}')
            intent.update(tree=git_output(worktree, 'write-tree'), evidence=[], phase='picked')
        save(path, state)
    if intent['phase'] == 'picked':
        def unchanged() -> bool:
            return (git_output(worktree, 'rev-parse', 'HEAD') == pre and staged_only(worktree)
                    and git_output(worktree, 'write-tree') == intent['tree'] and not in_progress(worktree))
        if not unchanged():
            raise StateError('the picked index drifted from the journaled tree; preserve the journal for review')
        intent['evidence'] = []
        for argv in group.verify:
            check = verification(argv, worktree)
            intent['evidence'].append(check)
            save(path, state)
            if path.read_text(encoding='utf-8') != plan.content:
                raise StateError('plan changed during integration verification; preserve the journal')
            if not unchanged():
                raise IntegrationFailed('integration verification mutated the task worktree')
            if check['exit_code'] != 0:
                raise IntegrationFailed(f'integration verification failed for {argv}: {check.get("stderr", "")}')
        intent['phase'] = 'verified'
        save(path, state)
    if intent['phase'] == 'verified':
        if not successful_evidence(group.verify, intent['evidence']):
            raise StateError('integration commit requires the journaled successful Verify evidence')
        message, tree = group_message(group), str(intent['tree'])
        head = git_output(worktree, 'rev-parse', 'HEAD')
        if head == pre and tree == git_output(worktree, 'rev-parse', f'{pre}^{{tree}}'):
            intent['result'] = 'no-change'  # The task branch already holds this lane's change.
        else:
            if head == pre:
                if git_output(worktree, 'write-tree') != tree or not staged_only(worktree):
                    raise StateError('the picked index drifted from the journaled tree; preserve the journal for review')
                result = subprocess.run(['git', 'commit', '--quiet', '-m', message], cwd=worktree, capture_output=True, text=True)
                if result.returncode:
                    detail = (result.stderr.strip() or result.stdout.strip())[-2000:]
                    raise IntegrationFailed(f'integration commit refused: {detail}')
                head = git_output(worktree, 'rev-parse', 'HEAD')
            facts = commit_facts(worktree, head)
            if (facts.parent, facts.tree, facts.message) != (pre, tree, message):
                raise IntegrationFailed('the integration commit differs from the verified tree or group message')
            if not clean(worktree):
                raise IntegrationFailed('a commit hook changed the task worktree during integration')
            intent['result'] = head
        intent['phase'] = 'committed'
        save(path, state)
    if intent['phase'] == 'committed':
        result = str(intent['result'])
        if git_output(worktree, 'rev-parse', 'HEAD') != (pre if result == 'no-change' else result):
            raise StateError('task HEAD differs from the journaled integration; preserve the journal for review')
        outcomes = {str(r['task_id']): str(r['outcome']) for r in intent['records']}
        content = mark_group_integrated(plan, group.id, outcomes, intent['evidence'], outcome=result)
        intent['checkpoint'] = content
        state.pending_digest = hashlib.sha256(content.encode()).hexdigest()
        intent['phase'] = 'checkpointing'
        save(path, state)


def integrate_checkpoint(path: Path, context: GitContext, plan: Plan, state: Execution, worktree: Path,
                         group_id: str, entry: dict[str, object]) -> None:
    """Check the group in Markdown, remove the lane, then record the integration; resumable throughout."""
    intent = entry['integration']
    assert isinstance(intent, dict) and intent['phase'] == 'checkpointing'
    checkpoint = str(intent['checkpoint'])
    if hashlib.sha256(checkpoint.encode()).hexdigest() != state.pending_digest:
        raise StateError('integration checkpoint differs from its journaled digest')
    result = str(intent['result'])
    end = git_output(worktree, 'rev-parse', 'HEAD')
    if end != (str(intent['head']) if result == 'no-change' else result):
        raise StateError('task HEAD differs from the journaled integration; preserve the journal for review')
    if plan.digest == state.pending_digest:
        updated = plan
    else:
        outcomes = {str(r['task_id']): str(r['outcome']) for r in intent['records']}
        if mark_group_integrated(plan, group_id, outcomes, intent['evidence'], outcome=result) != checkpoint:
            raise StateError('integration checkpoint content drift')
        updated = replace_plan(path, context, plan, checkpoint)
    remove_lane(path, worktree, group_id, Path(str(entry['path'])), updated.lane_links)
    group = updated.group(group_id)
    assert group is not None
    state.records.extend(intent['records'])
    state.group_records.append({
        'group_id': group_id, 'assignment': entry['assignment'], 'start_head': intent['head'], 'end_head': end,
        'task_ids': group.task_ids, 'accepted': True, 'evidence': intent['evidence'],
        'wip_head': intent['wip_head'], 'tree': git_output(worktree, 'rev-parse', 'HEAD^{tree}'), 'commit': result,
        'base': intent['base'], 'lane_commit': intent['commit'], 'mode': intent['mode'], 'attempt': entry['attempt']})
    hint = state.requeued.pop(group_id, None)
    if hint is not None:
        if hint.get('ref'):
            sync_git(worktree, 'update-ref', '-d', str(hint['ref']))
        state.group_records[-1]['requeued'] = hint
    state.integration_order.append(group_id)
    del state.lanes[group_id]
    state.plan_digest = updated.digest
    state.pending_digest = None
    save(path, state)
    LOGGER.info('integrated %s as %s (%s)', group_id, result, intent['mode'])


class LaneRequeued(StateError):
    """A lane was removed and its group requeued as exclusive; `requeued` holds the hint."""

    def __init__(self, group_id: str, requeued: dict[str, object]) -> None:
        self.group_id, self.requeued = group_id, requeued
        where = f'hint {requeued["ref"]} ({requeued["hint"]})' if requeued.get('ref') else 'no lane commit to keep'
        super().__init__(f'requeued {group_id} as exclusive after: {requeued["reason"]}; {where}')


def hint_ref(slug: str, group_id: str, attempt: int) -> str:
    return f'refs/task-workflow/{slug}/{group_id}/attempt-{attempt}'


def requeue_steps(path: Path, plan: Plan, state: Execution, worktree: Path, group_id: str, entry: dict[str, object]) -> None:
    """Keep the hint ref, remove the lane, then record the group as requeued; each step repeats safely."""
    requeue = entry['requeue']
    assert isinstance(requeue, dict)
    if requeue['ref']:
        sync_git(worktree, 'update-ref', str(requeue['ref']), str(requeue['hint']))
    remove_lane(path, worktree, group_id, Path(str(entry['path'])), plan.lane_links)
    state.requeued[group_id] = {'hint': requeue['hint'], 'ref': requeue['ref'], 'attempt': entry['attempt'],
                                'reason': requeue['reason']}
    del state.lanes[group_id]
    save(path, state)
    LOGGER.warning('requeued %s as exclusive: %s', group_id, requeue['reason'])


def requeue_lane(path: Path, plan: Plan, state: Execution, worktree: Path, group_id: str,
                 entry: dict[str, object], hint: str | None, reason: str) -> None:
    """Journal the requeue intent, then run it; a group is requeued at most once."""
    if group_id in state.requeued:
        raise StateError(f'group {group_id} was already requeued once; resume its lane with a fresh worker, '
                         'or add a fix-up child to it with revise')
    entry['status'] = 'requeueing'
    entry['requeue'] = {'hint': hint, 'ref': hint_ref(path.stem, group_id, int(entry['attempt'])) if hint else None,
                        'reason': reason}
    save(path, state)
    requeue_steps(path, plan, state, worktree, group_id, entry)


def abandoned_hint(path: Path, worktree: Path, group_id: str, entry: dict[str, object]) -> str | None:
    """The newest commit an abandoned lane made beyond its base, from the lane or its journal."""
    lane, base = Path(str(entry['path'])), str(entry['base'])
    candidates: list[str] = []
    if lane.resolve() in worktree_entries(worktree) and lane.is_dir():
        result = subprocess.run(['git', 'rev-parse', '--verify', '--quiet', 'HEAD^{commit}'], cwd=lane, capture_output=True, text=True)
        if result.returncode == 0:
            candidates.append(result.stdout.strip())
    if lane_state_path(path, group_id).exists():
        try:
            journal = load_lane(path, group_id)
        except StateError as exc:
            LOGGER.warning('ignoring the unreadable journal of abandoned lane %s: %s', group_id, exc)
        else:
            group = journal.active_group
            candidates += [c for c in (group.commit if group else None, group.wip_head if group else None) if c]
            candidates += [str(r['end_head']) for r in reversed(journal.records) if isinstance(r.get('end_head'), str)]
    for commit in candidates:
        if commit != 'no-change' and commit != base and subprocess.run(
                ['git', 'cat-file', '-e', f'{commit}^{{commit}}'], cwd=worktree, capture_output=True).returncode == 0:
            return commit
    return None


def lane_requeue(slug: str, group_id: str, assignment: str) -> dict[str, object]:
    """Discard an abandoned lane after its worker stopped, keeping any lane commit under a hint ref."""
    path, context = resolve_plan(slug)
    group_id = lane_group_name(group_id)
    with plan_lock(path), lane_lock(path, group_id):
        plan = read_plan(path, context, runtime=True)
        state = load(path)
        entry = state.lanes.get(group_id)
        if state.group_protocol != 3 or entry is None or entry['assignment'] != assignment:
            raise StateError('wrong or stale lane assignment; use the token lane-dispatch returned')
        if entry['status'] == 'requeueing':
            worktree = check_identity(state, context)
            if state.phase != 'ready' or state.pending_digest or plan.digest != state.plan_digest:
                raise StateError('unresolved transaction or plan drift; preserve the lane journals')
            requeue_steps(path, plan, state, worktree, group_id, entry)
        elif entry['status'] == 'integrating':
            raise StateError(f'lane {group_id} is integrating; resume lane-integrate, which requeues failed integrations itself')
        else:
            worktree = lane_coordinator(context, plan, state)
            hint = abandoned_hint(path, worktree, group_id, entry)
            requeue_lane(path, plan, state, worktree, group_id, entry, hint, 'abandoned lane discarded by lane-requeue')
        return {'group_id': group_id, **state.requeued[group_id]}


def lane_integrate(slug: str, group_id: str, assignment: str) -> Execution:
    """Land one verified lane on the task branch: fast-forward, or cherry-pick, re-Verify and commit.

    The intent is journaled before HEAD moves; a repeat resumes it. Only a landed
    commit checks the group in Markdown, appends the records and removes the lane.
    """
    path, context = resolve_plan(slug)
    group_id = lane_group_name(group_id)
    with plan_lock(path), lane_lock(path, group_id):
        plan = read_plan(path, context, runtime=True)
        state = load(path)
        entry = state.lanes.get(group_id)
        if state.group_protocol != 3 or entry is None or entry['assignment'] != assignment:
            raise StateError('wrong or stale lane assignment; use the token lane-dispatch returned')
        if entry['status'] == 'dispatched':
            busy_lane(state, 'integrate', group_id)
            worktree = lane_coordinator(context, plan, state)
            intent = integration_intent(path, context, plan, state, worktree, group_id, assignment)
            entry['status'], entry['integration'] = 'integrating', intent
            # Journal the intent before HEAD moves.
            save(path, state)
        elif entry['status'] == 'integrating':
            worktree = check_identity(state, context)
            pending = state.pending_digest
            if state.phase != 'ready' or state.active or state.active_group or plan.digest not in {state.plan_digest, pending}:
                raise StateError('unresolved transaction or plan drift; preserve the lane journals')
            if pending is not None and entry['integration'].get('phase') != 'checkpointing':
                raise StateError('another transaction is pending; preserve the lane journals')
        else:
            raise StateError(f'lane {group_id} is still being dispatched; repeat lane-dispatch first')
        group = plan.group(group_id)
        if group is None:
            raise StateError(f'lane group {group_id} is missing from the plan')
        try:
            integrate_steps(path, context, plan, state, worktree, group, entry)
        except IntegrationFailed as exc:
            intent = entry['integration']
            try:
                restore_task_worktree(worktree, str(intent['head']))
            except (StateError, OSError, subprocess.CalledProcessError) as restore:
                # Keep the intent: a rerun resumes it, meets the same failure and restores again.
                intent['error'] = f'{exc}; restoring the task worktree failed: {restore}'
                save(path, state)
                raise StateError(f'{intent["error"]}; fix the task worktree and rerun lane-integrate') from restore
            del entry['integration']
            entry['status'] = 'dispatched'
            if group_id in state.requeued:
                save(path, state)
                raise IntegrationFailed(f'{exc}; {group_id} was already requeued once, so its lane is kept: '
                                        'add a fix-up child to it with revise') from exc
            hint = None if intent['commit'] == 'no-change' else str(intent['commit'])
            requeue_lane(path, plan, state, worktree, group_id, entry, hint, str(exc))
            raise LaneRequeued(group_id, state.requeued[group_id]) from exc
        except (StateError, OSError, PlanFileError, subprocess.CalledProcessError) as exc:
            # Anything else keeps the intent for a resuming lane-integrate.
            entry['integration']['error'] = str(exc)
            save(path, state)
            raise
        finally:
            (lane_state_dir(path) / 'merge.gitattributes').unlink(missing_ok=True)
        try:
            integrate_checkpoint(path, context, plan, state, worktree, group_id, entry)
        except (StateError, OSError, PlanFileError, subprocess.CalledProcessError) as exc:
            if group_id in state.lanes:
                entry['integration']['error'] = str(exc)
                save(path, state)
            raise
        return state


def added_tasks(previous: Plan, proposed: Plan, state: Execution) -> set[str]:
    """Return new task IDs; each must be pending and follow every completed or active task."""
    known = [t.id for t in previous.tasks]
    if [t.id for t in proposed.tasks if t.id in set(known)] != known:
        raise StateError('revision must preserve stable task IDs and order')
    positions = {t.id: i for i, t in enumerate(proposed.tasks)}
    started = [t.id for t in previous.tasks if t.completed] + ([state.active.task_id] if state.active else [])
    boundary = max((positions[i] for i in started), default=-1)
    added = [t for t in proposed.tasks if t.id not in set(known)]
    for task in added:
        if task.completed or positions[task.id] < boundary:
            raise StateError(f'added task {task.id} must be pending and follow every completed or active task')
    return {t.id for t in added}


def appended_groups(previous: Plan, proposed: Plan, added: set[str]) -> list[str]:
    """Return new trailing group IDs; existing groups keep IDs, order, and membership apart from added children."""
    count = len(previous.groups)
    existing, appended = proposed.groups[:count], proposed.groups[count:]
    if [(g.id, [i for i in g.task_ids if i not in added]) for g in existing] != [(g.id, g.task_ids) for g in previous.groups]:
        raise StateError('revision must preserve group IDs, order, and membership; '
                         'it may only add children or append groups after the last group')
    if appended and not previous.groups:
        raise StateError('a plan without groups takes trailing tasks, not groups')
    known = {t.id for t in previous.tasks} | {g.id for g in previous.groups}
    for group in appended:
        if group.id in known or group.completed or not group.task_ids or not set(group.task_ids) <= added:
            raise StateError(f'appended group {group.id} must have a new ID, stay pending, and contain only new pending children')
    return [g.id for g in appended]


def message_only(previous: Plan, proposed: Plan, group_id: str) -> bool:
    """True when a squash plan changes only the released group's Commit/Body."""
    old_group, new_group = previous.group(group_id), proposed.group(group_id)
    if not previous.squash or old_group is None or new_group is None or (
            (old_group.commit, old_group.body) == (new_group.commit, new_group.body)):
        return False

    def shape(plan: Plan) -> tuple[object, object]:
        groups = [{k: v for k, v in asdict(g).items() if k not in {'line', 'end'} and not (g.id == group_id and k in {'commit', 'body'})}
                  for g in plan.groups]
        tasks = [{k: v for k, v in asdict(t).items() if k not in {'line', 'end'}} for t in plan.tasks]
        return groups, tasks
    return shape(previous) == shape(proposed)


def task_fields(task: Task) -> dict[str, object]:
    return {k: v for k, v in asdict(task).items() if k not in {'line', 'end'}}


def lane_revision(previous: Plan, proposed: Plan, state: Execution, lanes: dict[str, LaneState]) -> set[str]:
    """Protocol 3: return added child IDs; groups with a lane only gain trailing fix-up children."""
    known = [t.id for t in previous.tasks]
    if [t.id for t in proposed.tasks if t.id in set(known)] != known:
        raise StateError('revision must preserve stable task IDs and order')
    added = {t.id for t in proposed.tasks if t.id not in set(known)}
    for task in proposed.tasks:
        if task.id not in added:
            continue
        group = proposed.group(task.group_id)
        assert group is not None
        existing = [i for i in group.task_ids if i not in added]
        if task.completed or group.task_ids[:len(existing)] != existing:
            raise StateError(f'added task {task.id} must be pending and follow the existing children of its group')
    if state.lanes and (proposed.parallel, proposed.lane_links, proposed.merge_json) != (
            previous.parallel, previous.lane_links, previous.merge_json):
        raise StateError('Parallel, Lane links and Merge json cannot change while lanes are in flight')
    old_tasks = {t.id: t for t in previous.tasks}
    new_tasks = {t.id: t for t in proposed.tasks}
    for group_id, entry in state.lanes.items():
        if entry['status'] != 'dispatched':
            raise StateError(f'lane {group_id} is {entry["status"]}; resume it before revising')
        old, new = previous.group(group_id), proposed.group(group_id)
        assert old is not None
        strip = {'line', 'end', 'task_ids'}
        if new is None or {k: v for k, v in asdict(old).items() if k not in strip} != {
                k: v for k, v in asdict(new).items() if k not in strip} or any(
                task_fields(old_tasks[i]) != task_fields(new_tasks[i]) for i in old.task_ids):
            raise StateError(f'group {group_id} has a lane: revise may only add fix-up children to it '
                             '(After, Paths, Commit and the other fields stay as dispatched)')
        phase = lanes[group_id].active_group.phase
        if set(new.task_ids) & added and phase not in {'assigned', 'released', 'verified'}:
            raise StateError(f'lane {group_id} is {phase}; finish group-complete before adding a fix-up child')
    import schedule
    graph = schedule.conflicts(proposed)
    for group_id in state.lanes:
        if clash := sorted(graph.get(group_id, set()) & set(state.lanes)):
            raise StateError(f'revision makes in-flight lane {group_id} conflict with {", ".join(clash)}')
    return added


def revise_lanes(path: Path, plan: Plan, state: Execution) -> None:
    """Re-record each lane's group digest; reopen a released or verified lane that gained a child.

    Called under the plan lock and every lane lock; each step repeats safely when a revision resumes.
    """
    for group_id, entry in state.lanes.items():
        lane = load_lane(path, group_id)
        group = plan.group(group_id)
        active = lane.active_group
        assert group is not None and active is not None
        if active.phase in {'released', 'verified'} and [r.get('task_id') for r in lane.records] != group.task_ids:
            worktree = Path(str(entry['path']))
            if active.phase == 'verified' and git_output(worktree, 'rev-parse', 'HEAD') != active.wip_head:
                # The index keeps the squashed tree, which is the WIP tree: the WIP chain is back.
                sync_git(worktree, 'reset', '--quiet', '--soft', str(active.wip_head))
            LOGGER.info('reopening lane %s for added children', group_id)
            lane.active_group = ActiveGroup(group_id, lane.assignment, lane.base)
        lane.digest = entry['digest'] = group_digest(plan, group_id)
        save_lane(path, lane)


def revise(slug: str, content_path: Path | None) -> Execution:
    """Record an approved pending-task decision without losing runtime evidence."""
    path, context = resolve_plan(slug)
    with plan_lock(path), ExitStack() as lane_locks:
        previous = read_plan(path, context, runtime=True)
        state = load(path)
        check_identity(state, context)
        # Lock order: the plan lock first, then every lane lock, never the reverse.
        for group_id in sorted(state.lanes):
            lane_locks.enter_context(lane_lock(path, group_id))
        lanes = {group_id: load_lane(path, group_id) for group_id in state.lanes if state.lanes[group_id]['status'] == 'dispatched'}
        if state.phase == 'revising':
            if state.revision is None or state.pending_digest is None:
                raise StateError('incomplete revision journal')
            content = state.revision
            if content_path and content_path.read_text() != content:
                raise StateError('revision retry content differs from journal')
            if previous.digest not in {state.plan_digest, state.pending_digest}:
                raise StateError('plan drift during revision')
        else:
            if state.phase != 'ready' or previous.digest != state.plan_digest or state.pending_digest:
                raise StateError('revision requires a matching ready plan')
            if state.active and state.active.phase != 'begun':
                raise StateError('finish active completion recovery before revising')
            if content_path is None:
                raise StateError('revision requires --content with approved Markdown')
            content = content_path.read_text(encoding='utf-8')
            proposed = parse_plan(content, is_faur=context.is_faur, runtime=True)
            if (proposed.worktree, proposed.launch_worktree, proposed.launch_branch) != (previous.worktree, previous.launch_worktree, previous.launch_branch):
                raise StateError('revision must preserve worktree identity')
            if proposed.squash != previous.squash:
                raise StateError('revision cannot switch between squash groups and per-child commits')
            if (proposed.parallel >= 2) != (previous.parallel >= 2):
                raise StateError('revision cannot switch between Parallel lanes and sequential execution')
            added = lane_revision(previous, proposed, state, lanes) if state.group_protocol == 3 else added_tasks(previous, proposed, state)
            appended_groups(previous, proposed, added)
            active_group = state.active_group
            reopened = active_group is not None and active_group.phase == 'released' and any(
                t.id in added and t.group_id == active_group.group_id for t in proposed.tasks)
            if active_group and active_group.phase != 'assigned' and not reopened and not (
                    active_group.phase == 'released' and message_only(previous, proposed, active_group.group_id)):
                raise StateError('finish released/checkpointing group before revising, or add a fix-up child to it')
            for old_group, new_group in zip(previous.groups, proposed.groups):
                old_fields = {k: v for k, v in asdict(old_group).items() if k not in {'line', 'end'}}
                new_fields = {k: v for k, v in asdict(new_group).items() if k not in {'line', 'end'}}
                if old_group.completed != new_group.completed or (old_group.completed and old_fields != new_fields):
                    raise StateError('revision must preserve completed group content/evidence and checked state')
            proposed_tasks = {t.id: t for t in proposed.tasks}
            for old in previous.tasks:
                new = proposed_tasks[old.id]
                if old.completed != new.completed:
                    raise StateError('revision cannot change checked state')
                old_fields = {k: v for k, v in asdict(old).items() if k not in {'line', 'end'}}
                new_fields = {k: v for k, v in asdict(new).items() if k not in {'line', 'end'}}
                if old.completed and old_fields != new_fields:
                    raise StateError('revision cannot change completed task evidence/content')
            if reopened:
                # A released group that gains a fix-up child goes back to its worker; no checkpoint exists yet.
                assert active_group
                LOGGER.info('reopening released group %s for added children', active_group.group_id)
                active_group.phase = 'assigned'
                active_group.evidence = []
                active_group.error = None
            state.revision = content
            state.pending_digest = proposed.digest
            state.phase = 'revising'
            save(path, state)
        if previous.content != content:
            updated = replace_plan(path, context, previous, content)
        else:
            updated = previous
        if state.group_protocol == 3:
            revise_lanes(path, updated, state)
        state.plan_digest = updated.digest
        state.phase = 'ready'
        state.pending_digest = None
        state.revision = None
        save(path, state)
        return state


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='operation', required=True)
    sync = sub.add_parser('sync', help='fetch remotes and fast-forward the current worktree before planning')
    sync.add_argument('--faur-argv', default='["faur", "worktree"]', help='JSON executable argv prefix')
    for name in ('start', 'begin', 'complete', 'audit', 'report', 'revise', 'group-next', 'group-begin', 'group-release', 'group-complete',
                 'lane-status', 'lane-dispatch', 'lane-integrate', 'lane-requeue'):
        p = sub.add_parser(name)
        p.add_argument('slug')
        if name == 'start':
            p.add_argument('--faur-argv', default='["faur", "worktree"]', help='JSON executable argv prefix')
            p.add_argument('--existing', help='explicitly authorized existing faur worktree name')
            p.add_argument('--recover-task-id', help='explicit immutable ID for unacknowledged creation recovery')
            p.add_argument('--parallel', type=int, help="lanes in flight for this execution, overriding a parallel plan's N")
        if name in {'begin', 'complete', 'group-begin', 'group-release', 'group-complete', 'lane-dispatch', 'lane-integrate', 'lane-requeue'}:
            p.add_argument('--group', required=name.startswith(('group-', 'lane-')))
        if name in {'begin', 'complete', 'group-release', 'group-complete', 'lane-integrate', 'lane-requeue'}:
            p.add_argument('--assignment', required=name.startswith(('group-', 'lane-')))
        if name == 'group-complete':
            p.add_argument('--accepted', action='store_true')
        if name == 'revise':
            p.add_argument('--content', type=Path)
        if name == 'report':
            p.add_argument('--markdown', action='store_true')
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
    args = build_parser().parse_args(argv)
    try:
        if args.operation == 'sync':
            runner = json_strings(args.faur_argv, 'faur argv')
            context = git_context()
            data = run_faur(runner, Path.cwd(), 'context', '--json') if context.is_faur else None
            identity = context_identity(data, str(context.common_dir)) if data else plain_identity(context, Path.cwd())
            sync_branch(Path(identity.path), runner=runner, faur_data=data)
            return 0
        if args.operation == 'start':
            state = start(args.slug, runner=json_strings(args.faur_argv, 'faur argv'), existing=args.existing, recover_task_id=args.recover_task_id,
                          parallel=args.parallel)
        elif args.operation == 'group-next':
            print(json.dumps(group_next(args.slug), sort_keys=True))
            return 0
        elif args.operation in {'lane-status', 'lane-dispatch'}:
            result = lane_status(args.slug) if args.operation == 'lane-status' else lane_dispatch(args.slug, args.group)
            print(json.dumps(result, sort_keys=True))
            return 0
        elif args.operation == 'lane-integrate':
            try:
                state = lane_integrate(args.slug, args.group, args.assignment)
            except LaneRequeued as exc:
                # Exit 3: not integrated, but handled: the group waits to rerun exclusively.
                LOGGER.warning('%s', exc)
                print(json.dumps({'group_id': exc.group_id, **exc.requeued}, sort_keys=True))
                return 3
        elif args.operation == 'lane-requeue':
            print(json.dumps(lane_requeue(args.slug, args.group, args.assignment), sort_keys=True))
            return 0
        elif args.operation == 'group-begin':
            state = group_begin(args.slug, args.group)
        elif args.operation == 'group-release':
            state = group_release(args.slug, args.group, args.assignment)
        elif args.operation == 'group-complete':
            state = group_complete(args.slug, args.group, args.assignment, accepted=args.accepted)
        elif args.operation == 'revise':
            state = revise(args.slug, args.content)
        elif args.operation == 'begin':
            state = begin(args.slug, group_id=args.group, assignment=args.assignment)
        else:
            from completion import complete, audit, report
            if args.operation == 'report':
                print(report(args.slug, markdown=args.markdown))
                return 0
            state = complete(args.slug, group_id=args.group, assignment=args.assignment) if args.operation == 'complete' else audit(args.slug)
        print(json.dumps(asdict(state), sort_keys=True))
        return 0
    except (PlanFileError, StateError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        LOGGER.error('%s', exc)
        return 2


if __name__ == '__main__':
    # Deferred completion imports must share these dataclasses in CLI processes.
    sys.modules['workflow'] = sys.modules[__name__]
    sys.exit(main())
