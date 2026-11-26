#!/usr/bin/env python3
"""Git change inspection and journaled completion, kept within this skill."""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from plan_file import (Group, Plan, Task, commit_message, group_message, lane_state_dir, message_error, squash_child,
                       successful_evidence, git_output, mark_complete, read_plan, replace_plan, resolve_plan)
from policy import forbidden_path, org_repo, subject_error
from state_io import StateError, plan_lanes_dir, plan_lock


@dataclass(frozen=True)
class Changes:
    paths: list[str]
    staged: list[str]
    unstaged: list[str]
    fingerprint: str
    content_digest: str = ''


def git_bytes(path: Path, *args: str) -> bytes:
    return subprocess.run(['git', *args], cwd=path, check=True, capture_output=True).stdout


def names(data: bytes) -> list[str]:
    return [p.decode('utf-8', 'surrogateescape') for p in data.split(b'\0') if p]


def content_digest(path: Path, paths: list[str]) -> str:
    digest = hashlib.sha256()
    for name in paths:
        file = path / name
        digest.update(os.fsencode(name))
        if file.is_symlink():
            digest.update(b'link' + os.fsencode(os.readlink(file)))
        elif file.is_file():
            digest.update(b'file' + str(file.stat().st_mode & 0o111).encode() + file.read_bytes())
        elif not file.exists():
            digest.update(b'deleted')
        else:
            raise StateError(f'unsupported changed object: {name}')
    return digest.hexdigest()


def inspect(path: Path) -> Changes:
    staged = names(git_bytes(path, 'diff', '--cached', '--name-only', '--no-renames', '-z'))
    unstaged = names(git_bytes(path, 'diff', '--name-only', '--no-renames', '-z'))
    untracked = names(git_bytes(path, 'ls-files', '--others', '--exclude-standard', '-z'))
    digest = hashlib.sha256()
    for args in (('diff', '--binary', '--no-ext-diff', '--no-textconv', '--no-renames'), ('diff', '--cached', '--binary', '--no-ext-diff', '--no-textconv', '--no-renames')):
        digest.update(git_bytes(path, *args))
    for name in sorted(untracked):
        file = path / name
        digest.update(os.fsencode(name))
        if file.is_symlink():
            digest.update(os.fsencode(os.readlink(file)))
        elif file.is_file():
            digest.update(file.read_bytes())
            digest.update(str(file.stat().st_mode).encode())
        else:
            raise StateError(f'unsupported untracked object: {name}')
    changed_paths = sorted(set(staged + unstaged + untracked))
    return Changes(changed_paths, sorted(staged), sorted(unstaged), digest.hexdigest(), content_digest(path, changed_paths))


def guard(changes: Changes, task: Task, *, allow_partial: bool = False) -> None:
    unexpected = [p for p in changes.paths if forbidden_path(p) or not any(fnmatch.fnmatchcase(p, pattern) for pattern in task.paths)]
    if unexpected:
        raise StateError(f'unauthorized changed/staged paths: {", ".join(unexpected)}')
    partial = sorted(set(changes.staged) & set(changes.unstaged))
    if partial and not allow_partial:
        raise StateError(f'partial staging refused; preserve and review files: {", ".join(partial)}')


def evidence_valid(task: Task, evidence: object) -> bool:
    if squash_child(task) and not task.verify:
        return evidence == []
    return (isinstance(evidence, list) and len(evidence) == len(task.verify)
            and all(isinstance(item, dict) and type(item.get('exit_code')) is int and item.get('exit_code') == 0 and item.get('argv') == argv
                    for item, argv in zip(evidence, task.verify)))


def verification(argv: list[str], worktree: Path) -> dict[str, object]:
    try:
        result = subprocess.run(argv, cwd=worktree, capture_output=True, text=True, errors='replace')
        return {'argv': argv, 'exit_code': result.returncode, 'stdout': result.stdout[:4000],
                'stderr': result.stderr[:4000],
                'output_sha256': hashlib.sha256((result.stdout + result.stderr).encode()).hexdigest()}
    except OSError as exc:
        return {'argv': argv, 'exit_code': 127, 'stderr': str(exc)}


@dataclass(frozen=True)
class CommitFacts:
    parent: str
    tree: str
    message: str
    paths: list[str]


def commit_facts(path: Path, commit: str) -> CommitFacts:
    try:
        parent = git_output(path, 'rev-parse', f'{commit}^')
        tree = git_output(path, 'rev-parse', f'{commit}^{{tree}}')
        message = git_output(path, 'show', '-s', '--format=%B', commit)
        changed = names(git_bytes(path, 'diff-tree', '--no-commit-id', '--name-only', '--no-renames', '-r', '-z', commit))
        return CommitFacts(parent, tree, message, changed)
    except (subprocess.CalledProcessError, OSError) as exc:
        raise StateError(f'cannot inspect recorded commit {commit}: {exc}') from exc


def record_valid(path: Path, task: Task, record: dict[str, object], *, squashed: bool = False) -> None:
    """Check one child record; a squashed WIP commit is replaced by its group commit, so skip its ancestry."""
    if record.get('task_id') != task.id or not evidence_valid(task, record.get('evidence')):
        raise StateError(f'task {task.id} lacks complete successful verification records')
    outcome = record.get('outcome')
    end_head = record.get('end_head')
    if not isinstance(end_head, str):
        raise StateError(f'task {task.id} has no recorded HEAD')
    if squashed:
        if outcome != 'no-change' and outcome != end_head:
            raise StateError(f'squashed task {task.id} record is inconsistent')
        return
    if subprocess.run(['git', 'merge-base', '--is-ancestor', end_head, 'HEAD'], cwd=path, capture_output=True).returncode:
        raise StateError(f'task {task.id} commit ancestry was rewritten')
    if outcome == 'no-change':
        if record.get('start_head') != end_head or record.get('tree') != git_output(path, 'rev-parse', f'{end_head}^{{tree}}'):
            raise StateError('no-change outcome does not match its recorded start HEAD')
    elif isinstance(outcome, str):
        facts = commit_facts(path, outcome)
        parent, tree, message, paths = facts.parent, facts.tree, facts.message, facts.paths
        if (outcome != end_head or parent != record.get('start_head') or tree != record.get('tree') or message != commit_message(task)
                or (not squash_child(task) and subject_error(message, allow_body=task.body is not None))):
            raise StateError(f'task {task.id} recorded commit no longer matches transaction')
        guard(Changes(paths, [], [], ''), task)
    else:
        raise StateError(f'task {task.id} has invalid outcome')


def import_completed(path: Path, plan: Plan) -> list[dict[str, object]]:
    """Adopt explicit legacy commit/evidence records, never bare checkboxes."""
    records: list[dict[str, object]] = []
    saw_pending = False
    for task in plan.tasks:
        if not task.completed:
            saw_pending = True
            continue
        if saw_pending:
            raise StateError('completed task occurs after a pending task')
        if squash_child(task):
            raise StateError(f'completed squash child {task.id} cannot be adopted without its original execution journal')
        if not task.outcome or task.outcome == 'no-change' or not evidence_valid(task, task.evidence):
            raise StateError(f'completed task {task.id} requires a commit Outcome and matching Evidence before startup')
        facts = commit_facts(path, task.outcome)
        parent, tree, message, paths = facts.parent, facts.tree, facts.message, facts.paths
        record = {'task_id': task.id, 'outcome': task.outcome, 'start_head': parent, 'end_head': task.outcome, 'tree': tree, 'evidence': task.evidence}
        record_valid(path, task, record)
        records.append(record)
    return records


def finalize(slug: str, state: object, plan: Plan, record: dict[str, object]) -> object:
    # Imports are deferred to avoid the workflow/completion module cycle.
    import workflow as runtime
    assert isinstance(state, runtime.Execution)
    path, context = resolve_plan(slug)
    task_id = str(record['task_id'])
    pending_content = mark_complete(plan, task_id, outcome=str(record['outcome']), evidence=record['evidence'])
    state.pending_digest = hashlib.sha256(pending_content.encode()).hexdigest()
    runtime.save(path, state)
    updated = replace_plan(path, context, plan, pending_content)
    if not any(r.get('task_id') == task_id for r in state.records):
        state.records.append(record)
    state.active = None
    state.pending_digest = None
    state.plan_digest = updated.digest
    runtime.save(path, state)
    return state


def transact(worktree: Path, task: Task, active: object, *, save: Callable[[], None],
             finalize: Callable[[dict[str, object]], object],
             recorded: Callable[[dict[str, object]], object | None],
             plan_unchanged: Callable[[], bool]) -> object:
    """Verify, stage and commit one begun child; resumable at every journaled phase.

    The caller owns the journal: `save` persists `active`, `finalize` records the
    finished child, `recorded` adopts a completion its plan already shows, and
    `plan_unchanged` detects plan drift during verification.
    """
    if runtime_in_progress(worktree):
        raise StateError('Git operation in progress; completion refused')
    head = git_output(worktree, 'rev-parse', 'HEAD')
    if active.phase == 'no-change':
        if head != active.start_head or not clean(worktree) or not evidence_valid(task, active.evidence):
            raise StateError('no-change transaction drift; preserve journal')
        record = {'task_id': task.id, 'outcome': 'no-change', 'start_head': head, 'end_head': head, 'tree': git_output(worktree, 'rev-parse', 'HEAD^{tree}'), 'evidence': active.evidence}
        done = recorded(record)
        if done is not None:
            return done
        return finalize(record)
    if active.phase in {'committing', 'committed'}:
        if active.tree is None or not evidence_valid(task, active.evidence):
            raise StateError('incomplete commit transaction evidence')
        if head != active.start_head:
            facts = commit_facts(worktree, head)
            parent, tree, message, paths = facts.parent, facts.tree, facts.message, facts.paths
            if parent != active.start_head or tree != active.tree or message != commit_message(task) or sorted(paths) != sorted(active.changes):
                raise StateError('HEAD changed beyond expected commit; preserve journal for review')
            active.commit = head
            active.phase = 'committed'
            save()
        elif active.phase == 'committed':
            raise StateError('recorded commit is missing or history was rewritten')
        else:
            # An interrupted commit must retain its exact intent. A known failed
            # commit may instead be corrected on the same task paths, but the
            # corrected content is reverified before replacing that intent.
            current = inspect(worktree)
            intent_matches = (
                not current.unstaged
                and current.paths == active.changes
                and current.staged == active.changes
                and git_output(worktree, 'write-tree') == active.tree
            )
            legacy_commit_failure = bool(
                active.error and active.error.startswith('commit failed;')
            )
            if not intent_matches and not (
                active.commit_failed or legacy_commit_failure
            ):
                raise StateError('staged tree drift since commit intent')
            if not intent_matches:
                guard(current, task, allow_partial=True)
                if current.paths != active.changes:
                    raise StateError(
                        'failed-commit correction must preserve the original task paths'
                    )
                refreshed_evidence: list[dict[str, object]] = []
                for argv in task.verify:
                    entry = verification(argv, worktree)
                    refreshed_evidence.append(entry)
                    if entry['exit_code'] != 0:
                        active.evidence = refreshed_evidence
                        save()
                        raise StateError(
                            f'verification failed for {argv}: {entry.get("stderr", "")}'
                        )
                if not plan_unchanged():
                    raise StateError('plan drift during failed-commit recovery')
                after = inspect(worktree)
                guard(after, task, allow_partial=True)
                if after != current:
                    raise StateError(
                        'verification mutated task files/staging; review changes and retry'
                    )
                if git_output(worktree, 'rev-parse', 'HEAD') != active.start_head:
                    raise StateError('verification changed HEAD')
                subprocess.run(
                    ['git', 'add', '--all', '--', *active.changes],
                    cwd=worktree,
                    check=True,
                    capture_output=True,
                )
                staged = inspect(worktree)
                guard(staged, task)
                if (
                    staged.unstaged
                    or staged.paths != active.changes
                    or staged.staged != active.changes
                    or staged.content_digest != current.content_digest
                ):
                    raise StateError(
                        'failed-commit correction drifted or staging is incomplete'
                    )
                active.evidence = refreshed_evidence
                active.tree = git_output(worktree, 'write-tree')
                active.error = None
                active.commit_failed = False
                save()
        if active.phase == 'committed':
            if not clean(worktree):
                raise StateError('worktree changed after commit; preserve journal and changes')
            record = {'task_id': task.id, 'outcome': active.commit, 'start_head': active.start_head, 'end_head': active.commit, 'tree': active.tree, 'evidence': active.evidence}
            done = recorded(record)
            if done is not None:
                return done
            return finalize(record)
    elif head != active.start_head:
        raise StateError('HEAD changed after begin; expected commit was not journaled')
    changes = inspect(worktree)
    guard(changes, task)
    if active.phase == 'committing' and (changes.unstaged or changes.paths != active.changes or changes.staged != active.changes):
        raise StateError('task changes drifted since commit intent')
    if active.phase != 'committing':
        active.evidence = []
        active.error = None
        for argv in task.verify:
            entry = verification(argv, worktree)
            active.evidence.append(entry)
            save()
            if entry['exit_code'] != 0:
                raise StateError(f'verification failed for {argv}: {entry.get("stderr", "")}')
        if not plan_unchanged():
            raise StateError('plan drift during verification')
        after = inspect(worktree)
        guard(after, task)
        if after != changes:
            raise StateError('verification mutated task files/staging; review changes and retry')
        if git_output(worktree, 'rev-parse', 'HEAD') != active.start_head:
            raise StateError('verification changed HEAD')
        if not changes.paths:
            record = {'task_id': task.id, 'outcome': 'no-change', 'start_head': head, 'end_head': head, 'tree': git_output(worktree, 'rev-parse', 'HEAD^{tree}'), 'evidence': active.evidence}
            active.phase = 'no-change'
            # Journal no-change completion just like a committed transaction.
            active.commit = head
            save()
            return finalize(record)
        try:
            error = message_error(task, org=org_repo(worktree))
        except ValueError as exc:
            raise StateError(str(exc)) from exc
        if error:
            raise StateError(f'{error}; revise the plan')
        # Stage explicit known paths only. -- handles option-like filenames.
        to_stage = [p for p in changes.paths if p not in changes.staged]
        if to_stage:
            subprocess.run(['git', 'add', '--all', '--', *to_stage], cwd=worktree, check=True, capture_output=True)
        staged = inspect(worktree)
        guard(staged, task)
        if staged.unstaged or staged.paths != changes.paths or staged.staged != changes.paths or staged.content_digest != changes.content_digest:
            raise StateError('changes drifted or staging is incomplete')
        active.tree = git_output(worktree, 'write-tree')
        active.changes = changes.paths
        active.phase = 'committing'
        save()
    # Squash children are temporary WIP commits: hooks run once, on the group's squash commit.
    no_verify = ['--no-verify'] if squash_child(task) else []
    result = subprocess.run(['git', 'commit', *no_verify, '-m', commit_message(task)], cwd=worktree, capture_output=True, text=True)
    if result.returncode:
        active.commit_failed = True
        raise StateError(f'commit failed; pending task and staged work retained: {result.stderr.strip()}')
    commit = git_output(worktree, 'rev-parse', 'HEAD')
    facts = commit_facts(worktree, commit)
    parent, tree, message, paths = facts.parent, facts.tree, facts.message, facts.paths
    if parent != active.start_head or tree != active.tree or message != commit_message(task) or sorted(paths) != sorted(active.changes):
        raise StateError('commit hook changed the expected commit; inspect journal')
    active.commit = commit
    active.phase = 'committed'
    save()
    if not clean(worktree):
        raise StateError('commit hook changed worktree; completion not finalized')
    record = {'task_id': task.id, 'outcome': commit, 'start_head': active.start_head, 'end_head': commit, 'tree': tree, 'evidence': active.evidence}
    return finalize(record)


def complete(slug: str, *, group_id: str | None = None, assignment: str | None = None) -> object:
    import workflow as runtime
    path, context = resolve_plan(slug)
    if runtime.lane_protocol(path):
        return lane_complete(path, context, group_id, assignment)
    with plan_lock(path):
        plan = read_plan(path, context, runtime=True)
        state = runtime.load(path)
        worktree = runtime.check_identity(state, context)
        active = state.active
        if state.phase != 'ready' or active is None:
            raise StateError('completion requires an active begun task')
        task = next((t for t in plan.tasks if t.id == active.task_id), None)
        if task is None:
            raise StateError('active task is missing from plan')
        runtime.check_scope(plan, state, group_id, assignment, task)
        try:
            if plan.digest != state.plan_digest:
                if not (active.phase in {'committed', 'no-change'} and task.completed and state.pending_digest == plan.digest):
                    raise StateError('plan drift; completion journal preserved')

            def recorded(record: dict[str, object]) -> object | None:
                """Markdown already holds this completion: adopt it into the journal."""
                if not task.completed:
                    return None
                if task.outcome != record['outcome'] or task.evidence != record['evidence']:
                    kind = 'no-change' if record['outcome'] == 'no-change' else 'completed'
                    raise StateError(f'{kind} Markdown disagrees with transaction')
                if not any(r.get('task_id') == task.id for r in state.records):
                    state.records.append(record)
                state.active = None
                state.plan_digest = plan.digest
                state.pending_digest = None
                runtime.save(path, state)
                return state
            return transact(worktree, task, active, save=lambda: runtime.save(path, state),
                            finalize=lambda record: finalize(slug, state, plan, record), recorded=recorded,
                            plan_unchanged=lambda: path.read_text() == plan.content)
        except (StateError, OSError, subprocess.CalledProcessError) as exc:
            if state.active is not None:
                state.active.error = str(exc)
                runtime.save(path, state)
            raise


def lane_complete(path: Path, context: object, group_id: str | None, assignment: str | None) -> object:
    """Complete a lane's begun child under the lane lock; the plan Markdown is never written."""
    import workflow as runtime
    with runtime.lane_lock(path, runtime.lane_group_name(group_id)):
        scope = runtime.lane_scope(path, context, group_id, assignment)
        lane, worktree = scope.lane, scope.worktree
        active = lane.active
        if active is None:
            raise StateError('completion requires an active begun task')
        task = next((t for t in scope.plan.tasks if t.id == active.task_id), None)
        if task is None:
            raise StateError('active task is missing from plan')
        runtime.check_scope(scope.plan, scope.state, group_id, assignment, task, lane=lane)

        def finalize_lane(record: dict[str, object]) -> object:
            lane.records.append(record)
            lane.active = None
            runtime.save_lane(path, lane)
            return lane
        try:
            return transact(worktree, task, active, save=lambda: runtime.save_lane(path, lane),
                            finalize=finalize_lane, recorded=lambda record: None,
                            plan_unchanged=lambda: runtime.lane_plan_unchanged(path, context, lane))
        except (StateError, OSError, subprocess.CalledProcessError) as exc:
            if lane.active is not None:
                lane.active.error = str(exc)
                runtime.save_lane(path, lane)
            raise


def squash_records(state: object) -> dict[str, dict[str, object]]:
    """Squash facts per group: checkpointed records plus an active squash in progress."""
    import workflow as runtime
    assert isinstance(state, runtime.Execution)
    squashed = {str(r['group_id']): r for r in state.group_records if 'commit' in r}
    active = state.active_group
    if active and active.phase in {'squashing', 'checkpointing'} and active.wip_head is not None:
        squashed[active.group_id] = {'group_id': active.group_id, 'start_head': active.start_head,
                                     'wip_head': active.wip_head, 'tree': active.tree,
                                     'commit': active.commit, 'end_head': active.end_head}
    return squashed


def squash_commit_valid(worktree: Path, group: Group, record: dict[str, object]) -> None:
    """The group's squash commit replaces its WIP chain: same parent, same tree, the group message."""
    commit, start, end = record.get('commit'), record.get('start_head'), record.get('end_head')
    if commit == 'no-change':
        if end != start or record.get('tree') != git_output(worktree, 'rev-parse', f'{start}^{{tree}}'):
            raise StateError(f'group {group.id} no-change squash does not match its start HEAD')
        return
    if not isinstance(commit, str) or commit != end:
        raise StateError(f'group {group.id} squash commit record is inconsistent')
    if subprocess.run(['git', 'merge-base', '--is-ancestor', commit, 'HEAD'], cwd=worktree, capture_output=True).returncode:
        raise StateError(f'group {group.id} squash commit ancestry was rewritten')
    facts = commit_facts(worktree, commit)
    if facts.parent != start or facts.tree != record.get('tree') or facts.message != group_message(group):
        raise StateError(f'group {group.id} squash commit no longer matches its WIP tree and message')


def squash(worktree: Path, active: object, group: Group) -> str:
    """Replace the group's WIP commits by one commit with hooks enabled; resumable at every step.

    Returns the squash commit, or no-change when the WIP chain leaves the tree untouched.
    A refused commit (hook or message) restores the WIP chain and raises.
    """
    start, wip, tree = active.start_head, active.wip_head, active.tree
    message = group_message(group)
    head = git_output(worktree, 'rev-parse', 'HEAD')
    if head not in {start, wip}:
        facts = commit_facts(worktree, head)
        if facts.parent == start and facts.tree == tree and facts.message == message:
            return head  # Interrupted after the commit landed.
        raise StateError('HEAD changed during the squash; preserve journal for review')
    if head == wip:
        if not clean(worktree):
            raise StateError('squash requires a clean worktree')
        git_bytes(worktree, 'reset', '--soft', start)
    changes = inspect(worktree)
    if changes.unstaged or git_output(worktree, 'write-tree') != tree:
        raise StateError('squash index drifted from the WIP tree; preserve journal for review')
    if tree == git_output(worktree, 'rev-parse', f'{start}^{{tree}}'):
        return 'no-change'
    result = subprocess.run(['git', 'commit', '-m', message], cwd=worktree, capture_output=True, text=True)
    if result.returncode:
        # The index still holds the WIP tree, so moving HEAD back restores the WIP chain exactly.
        git_bytes(worktree, 'reset', '--soft', wip)
        detail = (result.stderr.strip() or result.stdout.strip())[-4000:]
        raise StateError('squash commit refused; WIP commits restored. Fix the cause in a fix-up child '
                         '(review any hook edits first: the next child begins from a clean worktree), '
                         f'or correct the group Commit with revise, then retry group-complete: {detail}')
    commit = git_output(worktree, 'rev-parse', 'HEAD')
    facts = commit_facts(worktree, commit)
    if facts.parent != start or facts.tree != tree or facts.message != message:
        raise StateError('commit hook changed the squash commit; inspect journal')
    if not clean(worktree):
        raise StateError('commit hook changed worktree after the squash; review changes')
    return commit


def clean(worktree: Path) -> bool:
    return not git_output(worktree, 'status', '--porcelain', '--untracked-files=all')


def runtime_in_progress(worktree: Path) -> bool:
    import workflow as runtime
    return runtime.in_progress(worktree)


def validate_integrations(worktree: Path, plan: Plan, state: object) -> None:
    """Protocol 3: groups land in integration order on one chain from the execution start to HEAD.

    Each group's child records form its lane's WIP chain, from the lane base to
    the WIP head; like squashed children they are not ancestors of HEAD.
    """
    import workflow as runtime
    assert isinstance(state, runtime.Execution)
    order = state.integration_order
    if [r.get('group_id') for r in state.group_records] != order:
        raise StateError('group integration records differ from the integration order')
    if {g.id for g in plan.groups if g.completed} != set(order):
        raise StateError('checked groups differ from the integrated groups')
    groups = [plan.group(group_id) for group_id in order]
    if [r.get('task_id') for r in state.records] != [t for g in groups if g for t in g.task_ids]:
        raise StateError('task completion records missing or out of integration order')
    if not isinstance(state.start_head, str):
        raise StateError('parallel execution lacks its start HEAD')
    tasks = {t.id: t for t in plan.tasks}
    children = iter(state.records)
    previous = state.start_head
    for group, record in zip(groups, state.group_records):
        assert group is not None
        chain = record.get('base')
        for task_id in group.task_ids:
            child, task = next(children), tasks[task_id]
            record_valid(worktree, task, child, squashed=True)
            if task.outcome != child.get('outcome') or task.evidence != child.get('evidence'):
                raise StateError('Markdown completion evidence differs from execution state')
            if child.get('start_head') != chain:
                raise StateError(f'group {group.id} lane child chain is not contiguous')
            chain = child.get('end_head')
        if chain != record.get('wip_head'):
            raise StateError(f'group {group.id} squash does not cover its WIP chain')
        if record.get('start_head') != previous:
            raise StateError(f'group {group.id} integration does not start where the previous one ended')
        squash_commit_valid(worktree, group, record)
        previous = str(record.get('end_head'))
    if previous != git_output(worktree, 'rev-parse', 'HEAD'):
        raise StateError('unrecorded commits follow the integration chain')


def lane_leftovers(path: Path, worktree: Path, state: object) -> list[str]:
    """Everything a finished parallel execution must not leave behind."""
    import workflow as runtime
    assert isinstance(state, runtime.Execution)
    problems: list[str] = []
    if state.lanes:
        problems.append(f'in-flight lanes: {", ".join(sorted(state.lanes))}')
    if state.requeued:
        problems.append(f'pending exclusive groups: {", ".join(sorted(state.requeued))}')
    lanes = plan_lanes_dir(state.common_dir, path.stem)
    if lanes.is_dir() and (names := sorted(p.name for p in lanes.iterdir())):
        problems.append(f'leftover lane directories in {lanes}: {", ".join(names)}')
    registered = sorted(str(p) for p in runtime.worktree_entries(worktree) if p.is_relative_to(lanes))
    if registered:
        problems.append(f'leftover lane registrations: {", ".join(registered)}')
    journals = lane_state_dir(path)
    if journals.is_dir() and (names := sorted(p.name for p in journals.iterdir())):
        problems.append(f'leftover lane journals in {journals}: {", ".join(names)}')
    refs = git_output(worktree, 'for-each-ref', '--format=%(refname)', f'refs/task-workflow/{path.stem}/')
    if refs:
        problems.append(f'leftover hint refs: {", ".join(refs.splitlines())}')
    return problems


def validate_prefix(worktree: Path, plan: Plan, state: object) -> None:
    import workflow as runtime
    assert isinstance(state, runtime.Execution)
    if state.group_protocol == 3:
        validate_integrations(worktree, plan, state)
        return
    completed = [t for t in plan.tasks if t.completed]
    if [r.get('task_id') for r in state.records] != [t.id for t in completed]:
        raise StateError('task completion records missing or out of order')
    if any(not t.completed for t in plan.tasks[:len(completed)]):
        raise StateError('task completion does not form an ordered prefix')
    squashed = squash_records(state)
    previous: str | None = None
    head_known = True
    for task, record in zip(completed, state.records):
        group_record = squashed.get(str(task.group_id))
        record_valid(worktree, task, record, squashed=group_record is not None)
        if task.outcome != record.get('outcome') or task.evidence != record.get('evidence'):
            raise StateError('Markdown completion evidence differs from execution state')
        if previous and record.get('start_head') != previous:
            raise StateError('task commit chain is not contiguous')
        previous = str(record['end_head'])
        group = plan.group(task.group_id)
        if group_record is not None and group is not None and group.task_ids[-1] == task.id:
            if previous != group_record.get('wip_head'):
                raise StateError(f'group {group.id} squash does not cover its WIP chain')
            if group_record.get('end_head') is None:
                head_known = False  # Squash in progress; its recovery checks HEAD itself.
                continue
            squash_commit_valid(worktree, group, group_record)
            previous = str(group_record['end_head'])
    if head_known and previous and previous != git_output(worktree, 'rev-parse', 'HEAD'):
        raise StateError('unrecorded commits follow the task chain')


def validate_groups(plan: Plan, state: object, *, recovering: str | None = None) -> None:
    import workflow as runtime
    assert isinstance(state, runtime.Execution)
    if state.group_protocol != runtime.group_protocol(plan):
        raise StateError('group grammar and execution protocol differ')
    if state.group_protocol == 3:
        validate_lane_groups(plan, state)
        return
    completed = [g for g in plan.groups if g.completed and g.id != recovering]
    if [r.get('group_id') for r in state.group_records] != [g.id for g in completed]:
        raise StateError('group checkpoint records missing or out of order')
    assignments: set[str] = set()
    for group, record in zip(completed, state.group_records):
        children = [r for r in state.records if r.get('task_id') in group.task_ids]
        if (not children or len(children) != len(group.task_ids) or record.get('task_ids') != group.task_ids
                or record.get('accepted') is not True or record.get('evidence') != group.evidence
                or not successful_evidence(group.verify, group.evidence)
                or record.get('start_head') != children[0].get('start_head')
                or record.get('wip_head' if plan.squash else 'end_head') != children[-1].get('end_head')
                or (plan.squash and record.get('commit') != group.outcome)):
            raise StateError(f'group {group.id} checkpoint differs from child/evidence boundaries')
        token = record.get('assignment')
        if not isinstance(token, str) or not token or token in assignments:
            raise StateError('invalid or reused group assignment token')
        assignments.add(token)
    active = state.active_group
    if active:
        pending = next((g for g in plan.groups if not g.completed or g.id == recovering), None)
        if pending is None or pending.id != active.group_id or active.assignment in assignments:
            raise StateError('active group assignment is stale or out of order')


def validate_lane_groups(plan: Plan, state: object) -> None:
    """Protocol 3: each integration record matches its checked group; lane tokens are never reused."""
    if state.active_group is not None:
        raise StateError('parallel execution has a sequential group assignment')
    assignments: set[str] = set()
    for record in state.group_records:
        group = plan.group(record.get('group_id'))
        if (group is None or not group.completed or record.get('task_ids') != group.task_ids
                or record.get('accepted') is not True or record.get('evidence') != group.evidence
                or not successful_evidence(group.verify, group.evidence) or record.get('commit') != group.outcome):
            raise StateError(f'group {record.get("group_id")} integration differs from its checked group')
        token = record.get('assignment')
        if not isinstance(token, str) or not token or token in assignments:
            raise StateError('invalid or reused lane assignment token')
        assignments.add(token)


def audit(slug: str) -> object:
    import workflow as runtime
    path, context = resolve_plan(slug)
    with plan_lock(path):
        plan = read_plan(path, context, runtime=True)
        state = runtime.load(path)
        worktree = runtime.check_identity(state, context)
        if state.phase != 'ready' or state.active or state.active_group or state.pending_digest:
            raise StateError('unresolved workflow transaction')
        if state.plan_digest != plan.digest:
            raise StateError('plan drift since recorded completion')
        if not runtime.clean(worktree) or runtime.in_progress(worktree):
            raise StateError('audit requires a clean worktree without Git operations')
        if any(not t.completed for t in plan.tasks):
            raise StateError('audit requires every task complete')
        if any(not g.completed for g in plan.groups):
            raise StateError('audit requires every group checkpoint complete')
        if state.group_protocol == 3 and (problems := lane_leftovers(path, worktree, state)):
            raise StateError(f'audit refuses parallel leftovers: {"; ".join(problems)}')
        validate_prefix(worktree, plan, state)
        validate_groups(plan, state)
        if not state.records:
            raise StateError('audit requires task completion records')
        return state


def report(slug: str, *, markdown: bool = False) -> str:
    import workflow as runtime
    path, context = resolve_plan(slug)
    with plan_lock(path):
        plan = read_plan(path, context)
        state = runtime.load(path)
        worktree = runtime.check_identity(state, context, require_cwd=False)
        from preview import load_intent
        intent = load_intent(path)
        facts = {'run_intent': intent['phase'] if intent else None, 'plan': str(path), 'phase': state.phase, 'identity': asdict(state.identity), 'head': git_output(worktree, 'rev-parse', 'HEAD'), 'dirty': not runtime.clean(worktree), 'pending': [t.id for t in plan.tasks if not t.completed], 'active': asdict(state.active) if state.active else None, 'records': state.records, 'pending_groups': [g.id for g in plan.groups if not g.completed], 'active_group': asdict(state.active_group) if state.active_group else None, 'group_records': state.group_records, 'plan_drift': plan.digest != state.plan_digest}
        lanes = {}
        if state.group_protocol == 3:
            # In-flight lanes without their bulky integration intents; requeued groups carry their hints.
            lanes = {g: {k: v for k, v in e.items() if k not in {'integration', 'requeue'}}
                     | {'integration_phase': (e.get('integration') or {}).get('phase')} for g, e in state.lanes.items()}
            facts.update(lanes=lanes, requeued=state.requeued, integration_order=state.integration_order,
                         lane_limit=runtime.lane_limit(plan, state))
        if markdown:
            group_summary = f'Pending groups: {len(facts["pending_groups"])}. Checkpoints: {len(state.group_records)}.\n' if plan.groups else ''
            if state.group_protocol == 3:
                group_summary += (f'Lane limit: {runtime.lane_limit(plan, state)}. Lanes in flight: {", ".join(f"{g} ({e["status"]})" for g, e in lanes.items()) or "none"}. '
                                  f'Requeued: {", ".join(state.requeued) or "none"}. '
                                  f'Integration order: {", ".join(state.integration_order) or "none"}.\n')
            commit_records = state.group_records if plan.squash else state.records
            key = 'commit' if plan.squash else 'outcome'
            commits = ', '.join(str(r[key])[:7] for r in commit_records if r.get(key) != 'no-change') or 'none'
            return f'Worktree: {worktree} (branch {state.identity.branch}).\nCommits: {commits}. Pending tasks: {len(facts["pending"])}. Dirty: {facts["dirty"]}.\n' + group_summary + (f'Run intent: {facts["run_intent"]}.\n' if intent else '')
        return json.dumps(facts, sort_keys=True)
