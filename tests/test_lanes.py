"""Protocol 3: parallel lanes in detached worktrees under an isolated state home."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_plan_file import run_git
from tests import test_workflow as fixtures
from tests.test_workflow import SCRIPTS, working_directory

sys.path.insert(0, str(SCRIPTS))
import completion
import plan_file
import state_io
import workflow
from plan_file import PlanFileError
from state_io import StateError

VERIFY = json.dumps([sys.executable, '-c', 'print(123)'])
CONTEXT = '## Context and decisions\n\nUse plain text files.\n\n'


def lane_group(name: str, paths: str, *, children: int = 2, after: str | None = None) -> str:
    text = (f'- [ ] Group {name}\n  - Group: {name}\n  - Commit: implement {name}\n'
            + (f'  - After: ["{after}"]\n' if after else '')
            + f'  - Verify: {VERIFY}\n  - Done when: the group works.\n')
    for child in range(1, children + 1):
        text += (f'  - [ ] Child {name}/{child}\n    - Task: {name}-c{child}\n'
                 f'    - Paths: ["{paths}"]\n    - Done when: the child works.\n')
    return text


def parallel_plan(*, parallel: int = 2, links: list[str] | None = None) -> str:
    """alpha and beta are disjoint; gamma overlaps alpha; delta is disjoint from all."""
    head = f'# TODO: lanes fixture\n\nParallel: {parallel}\n'
    if links is not None:
        head += f'Lane links: {json.dumps(links)}\n'
    return (head + '\n' + CONTEXT + lane_group('alpha', 'a/*') + lane_group('beta', 'b/*')
            + lane_group('gamma', 'a/*') + lane_group('delta', 'd/*'))


class LaneFixture(unittest.TestCase):
    def setUp(self) -> None:
        fixtures.WorkflowTests.setUp(self)
        self.state_home = self.root / 'state'
        environment = patch.dict(os.environ, {'XDG_STATE_HOME': str(self.state_home)})
        environment.start()
        self.addCleanup(environment.stop)

    def tearDown(self) -> None:
        fixtures.WorkflowTests.tearDown(self)

    def start(self, text: str | None = None) -> workflow.Execution:
        self.plan.write_text(parallel_plan() if text is None else text)
        return workflow.start('example', runner=['unused'])

    def head(self, path: Path | None = None) -> str:
        return workflow.git_output(path or self.repo, 'rev-parse', 'HEAD')

    def common(self) -> str:
        return str(plan_file.git_context(self.repo).common_dir)

    def manual_lane(self, group_id: str, assignment: str = 'token') -> Path:
        """A lane made by hand, as dispatch would make it, for resolution tests."""
        lane = workflow.lane_path(self.common(), 'example', group_id)
        lane.parent.mkdir(parents=True, exist_ok=True)
        run_git('worktree', 'add', '--quiet', '--detach', str(lane), 'HEAD', cwd=self.repo)
        sidecar = {'plan_path': str(self.plan), 'common_dir': self.common(), 'slug': 'example',
                   'group_id': group_id, 'assignment': assignment}
        (lane.parent / f'{group_id}.json').write_text(json.dumps(sidecar))
        return lane


class LaneJournalTests(LaneFixture):
    def test_parallel_plan_starts_protocol_three_and_round_trips_lane_state(self) -> None:
        with working_directory(self.repo):
            state = self.start()
            self.assertEqual(state.group_protocol, 3)
            saved = json.loads(workflow.state_path(self.plan).read_text())
            self.assertEqual((saved['lanes'], saved['requeued'], saved['integration_order']), ({}, {}, []))
            state.lanes['alpha'] = {'assignment': 'a' * 32, 'path': str(self.root / 'lane'), 'base': self.head(),
                                    'digest': 'd' * 64, 'status': 'dispatched', 'exclusive': False, 'attempt': 1}
            state.requeued['gamma'] = {'hint': self.head(), 'ref': 'refs/task-workflow/example/gamma/attempt-1', 'attempt': 1}
            state.integration_order.append('beta')
            workflow.save(self.plan, state)
            self.assertEqual(workflow.load(self.plan), state)
            state.lanes['alpha']['status'] = 'unknown'
            workflow.save(self.plan, state)
            with self.assertRaisesRegex(StateError, 'invalid status'):
                workflow.load(self.plan)
            state.lanes['alpha']['status'] = 'dispatched'
            state.integration_order.append('alpha')
            workflow.save(self.plan, state)
            with self.assertRaisesRegex(StateError, 'still has a lane'):
                workflow.load(self.plan)

    def test_lane_journal_round_trip_under_its_lock(self) -> None:
        with working_directory(self.repo):
            self.start()
            group = workflow.ActiveGroup('alpha', 'tok', self.head())
            lane = workflow.LaneState(1, str(self.plan), 'alpha', 'tok', str(self.root / 'lane'), self.head(),
                                      'd' * 64, active=workflow.ActiveTask('alpha-c1', self.head()),
                                      records=[{'task_id': 'alpha-c0'}], active_group=group)
            with workflow.lane_lock(self.plan, 'alpha'):
                lock = workflow.lane_state_path(self.plan, 'alpha').with_suffix('.lock')
                self.assertTrue(lock.is_file())
                with self.assertRaisesRegex(StateError, 'lane alpha is locked'):
                    with workflow.lane_lock(self.plan, 'alpha'):
                        pass
                workflow.save_lane(self.plan, lane)
            self.assertFalse(lock.exists())
            self.assertEqual(workflow.load_lane(self.plan, 'alpha'), lane)
            self.assertEqual(workflow.lane_state_path(self.plan, 'alpha'),
                             self.plan.parent / '.state' / 'example.lanes' / 'alpha.json')
            lane.active_group.phase = 'checkpointing'
            workflow.save_lane(self.plan, lane)
            with self.assertRaisesRegex(StateError, 'unknown lane group phase'):
                workflow.load_lane(self.plan, 'alpha')
            copied = workflow.lane_state_path(self.plan, 'beta')
            copied.write_text(workflow.lane_state_path(self.plan, 'alpha').read_text())
            with self.assertRaisesRegex(StateError, 'identity'):
                workflow.load_lane(self.plan, 'beta')

    def test_old_and_sequential_journals_keep_their_shape(self) -> None:
        with working_directory(self.repo):
            self.plan.write_text(parallel_plan().replace('Parallel: 2\n', ''))
            state = workflow.start('example', runner=['unused'])
            self.assertEqual(state.group_protocol, 2)
            saved = json.loads(workflow.state_path(self.plan).read_text())
            self.assertFalse(set(workflow.LANE_FIELDS) & set(saved))
            self.assertEqual(workflow.load(self.plan).lanes, {})
            saved['lanes'] = {'alpha': {}}
            workflow.state_path(self.plan).write_text(json.dumps(saved))
            with self.assertRaisesRegex(StateError, 'lane'):
                workflow.load(self.plan)

    def test_lanes_root_follows_xdg_then_home(self) -> None:
        self.assertEqual(state_io.lanes_root({'XDG_STATE_HOME': '/x/state', 'HOME': '/h'}),
                         Path('/x/state').resolve() / 'coding-skill' / 'lanes')
        self.assertEqual(state_io.lanes_root({'XDG_STATE_HOME': 'relative', 'HOME': '/h'}),
                         Path('/h/.local/state').resolve() / 'coding-skill' / 'lanes')
        digest = state_io.repo_digest(self.common())
        self.assertEqual(len(digest), 16)
        self.assertEqual(workflow.lane_path(self.common(), 'example', 'alpha'),
                         self.state_home.resolve() / 'coding-skill' / 'lanes' / digest / 'example' / 'alpha')

    def test_group_digest_ignores_other_groups(self) -> None:
        plan = plan_file.parse_plan(parallel_plan(), is_faur=False, runtime=True)
        digest = plan_file.group_digest(plan, 'alpha')
        other = plan_file.parse_plan(parallel_plan().replace('implement beta', 'implement beta well'),
                                     is_faur=False, runtime=True)
        self.assertEqual(plan_file.group_digest(other, 'alpha'), digest)
        for old, new in (('implement alpha', 'implement alpha well'), ('Use plain text', 'Use UTF-8 text')):
            changed = plan_file.parse_plan(parallel_plan().replace(old, new), is_faur=False, runtime=True)
            self.assertNotEqual(plan_file.group_digest(changed, 'alpha'), digest)


class LaneResolutionTests(LaneFixture):
    def test_plain_repository_lane_resolves_the_canonical_plan(self) -> None:
        with working_directory(self.repo):
            self.start()
        lane = self.manual_lane('beta')
        self.assertFalse((lane / '_plans').exists())
        with working_directory(lane):
            path, context = plan_file.resolve_plan('example')
            self.assertEqual(path, self.plan)
            self.assertEqual(context.lane.group_id, 'beta')
            with self.assertRaisesRegex(PlanFileError, 'belongs to plan example'):
                plan_file.resolve_plan('other')
        with working_directory(self.repo):
            self.assertIsNone(plan_file.git_context().lane)

    def test_next_from_a_lane_follows_the_lane_journal(self) -> None:
        with working_directory(self.repo):
            self.start()
        lane = self.manual_lane('beta', 'tok')
        group = workflow.ActiveGroup('beta', 'tok', self.head())
        state = workflow.LaneState(1, str(self.plan), 'beta', 'tok', str(lane), self.head(), 'd' * 64, active_group=group)
        workflow.save_lane(self.plan, state)

        def next_task() -> object:
            result = subprocess.run([sys.executable, str(SCRIPTS / 'plan_file.py'), 'next', 'example', '--runtime'],
                                    cwd=lane, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)
        self.assertEqual(next_task()['id'], 'beta-c1')
        state.records.append({'task_id': 'beta-c1'})
        workflow.save_lane(self.plan, state)
        self.assertEqual(next_task()['id'], 'beta-c2')
        state.records.append({'task_id': 'beta-c2'})
        workflow.save_lane(self.plan, state)
        self.assertIsNone(next_task())

    def test_mismatching_sidecars_are_refused(self) -> None:
        with working_directory(self.repo):
            self.start()
        lane = self.manual_lane('beta')
        sidecar = lane.parent / 'beta.json'
        data = json.loads(sidecar.read_text())
        for key, value, message in (('common_dir', str(self.root), 'another Git common directory'),
                                    ('group_id', 'alpha', 'does not match its lane directory'),
                                    ('plan_path', str(self.root / 'example.md'), 'not a canonical plan')):
            sidecar.write_text(json.dumps({**data, key: value}))
            with self.subTest(key=key), working_directory(lane):
                with self.assertRaisesRegex(PlanFileError, message):
                    plan_file.resolve_plan('example')
        sidecar.unlink()
        with working_directory(lane):
            with self.assertRaisesRegex(PlanFileError, 'sidecar is missing'):
                plan_file.resolve_plan('example')



class LaneDispatchTests(LaneFixture):
    def dispatch(self, group_id: str) -> dict[str, object]:
        return workflow.lane_dispatch('example', group_id)

    def status(self) -> dict[str, object]:
        result = subprocess.run([sys.executable, str(SCRIPTS / 'workflow.py'), 'lane-status', 'example'],
                                cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_two_disjoint_groups_dispatch_into_detached_lanes(self) -> None:
        with working_directory(self.repo):
            self.start()
            base, markdown = self.head(), self.plan.read_text()
            self.assertEqual(self.status()['ready'], ['alpha', 'beta', 'delta'])
            first, second = self.dispatch('alpha'), self.dispatch('beta')
            self.assertNotEqual(first['assignment'], second['assignment'])
            entries = workflow.worktree_entries(self.repo)
            for lane in (first, second):
                path = Path(lane['path'])
                self.assertEqual((lane['base'], lane['status'], lane['exclusive'], lane['attempt']),
                                 (base, 'dispatched', False, 1))
                self.assertIn('detached', entries[path])
                self.assertEqual(self.head(path), base)
                self.assertEqual(path.name, lane['group_id'])
                sidecar = json.loads((path.parent / f'{path.name}.json').read_text())
                self.assertEqual((sidecar['plan_path'], sidecar['assignment']), (str(self.plan), lane['assignment']))
                journal = workflow.load_lane(self.plan, lane['group_id'])
                self.assertEqual((journal.active_group.phase, journal.base), ('assigned', base))
                self.assertTrue(path.is_relative_to(self.state_home.resolve()))
            self.assertEqual(self.dispatch('alpha'), first)
            self.assertEqual((self.head(), self.plan.read_text()), (base, markdown))
            status = self.status()
            self.assertEqual((status['ready'], status['slots']), (['delta'], 0))
            self.assertEqual(status['blocked']['gamma'], ['alpha'])
            self.assertEqual(status['lanes']['beta']['phase'], 'assigned')

    def test_refusals_conflict_cap_and_unknown(self) -> None:
        with working_directory(self.repo):
            self.start()
            self.dispatch('alpha')
            with self.assertRaisesRegex(StateError, 'gamma is not ready; blocked by: alpha'):
                self.dispatch('gamma')
            self.dispatch('beta')
            with self.assertRaisesRegex(StateError, 'Parallel: 2 allows no more'):
                self.dispatch('delta')
            with self.assertRaisesRegex(StateError, 'unknown group'):
                self.dispatch('omega')
            self.assertEqual(sorted(workflow.load(self.plan).lanes), ['alpha', 'beta'])

    def test_sequential_plans_refuse_lane_commands(self) -> None:
        with working_directory(self.repo):
            self.start(parallel_plan().replace('Parallel: 2\n', ''))
            with self.assertRaisesRegex(StateError, 'group protocol 3'):
                self.dispatch('alpha')
            with self.assertRaisesRegex(StateError, 'group protocol 3'):
                workflow.lane_status('example')

    def test_exclusive_group_runs_alone(self) -> None:
        with working_directory(self.repo):
            self.start(parallel_plan(parallel=3))
            self.dispatch('alpha')
            state = workflow.load(self.plan)
            state.requeued['beta'] = {'hint': self.head(), 'ref': 'refs/task-workflow/example/beta/attempt-1', 'attempt': 1}
            workflow.save(self.plan, state)
            self.assertEqual(self.status()['blocked']['beta'], ['alpha'])
            with self.assertRaisesRegex(StateError, 'beta is not ready; blocked by: alpha'):
                self.dispatch('beta')
            with self.assertRaisesRegex(StateError, 'delta is not ready; blocked by: beta'):
                self.dispatch('delta')
            lane = workflow.load(self.plan).lanes['alpha']
            workflow.remove_lane(self.plan, self.repo, 'alpha', Path(lane['path']), [])
            state = workflow.load(self.plan)
            del state.lanes['alpha']
            workflow.save(self.plan, state)
            exclusive = self.dispatch('beta')
            self.assertEqual((exclusive['exclusive'], exclusive['attempt'], exclusive['hint']['attempt']), (True, 2, 1))
            self.assertEqual(self.status()['exclusive_pending'], [])
            for group_id in ('alpha', 'delta'):
                with self.assertRaisesRegex(StateError, f'{group_id} is not ready; blocked by: beta'):
                    self.dispatch(group_id)

    def test_lane_links_are_linked_or_refused_and_cleaned_up(self) -> None:
        (self.repo / 'deps').mkdir()
        (self.repo / 'deps' / 'module.txt').write_text('dependency\n')
        with working_directory(self.repo):
            self.plan.write_text(parallel_plan(links=['deps']))
            (self.repo / '.gitignore').write_text('_plans/\ndeps/\n')
            run_git('commit', '-qam', 'ignore deps as a directory', cwd=self.repo)
            workflow.start('example', runner=['unused'])
            lane = workflow.lane_path(self.common(), 'example', 'alpha')
            with self.assertRaisesRegex(StateError, 'deps is not Git-ignored in the lane; ignore it without a trailing slash'):
                self.dispatch('alpha')
            self.assertFalse(lane.exists() or lane.is_symlink())
            self.assertFalse((lane.parent / 'alpha.json').exists())
            self.assertNotIn(lane, workflow.worktree_entries(self.repo))
            self.assertEqual(workflow.load(self.plan).lanes, {})
            self.assertFalse(workflow.lane_state_path(self.plan, 'alpha').exists())
            self.assertTrue((self.repo / 'deps' / 'module.txt').is_file())
            (self.repo / '.gitignore').write_text('_plans/\ndeps\n')
            run_git('commit', '-qam', 'ignore deps links', cwd=self.repo)
            state = workflow.load(self.plan)
            dispatched = self.dispatch('alpha')
            linked = Path(dispatched['path']) / 'deps'
            self.assertTrue(linked.is_symlink())
            self.assertEqual((linked / 'module.txt').read_text(), 'dependency\n')
            self.assertTrue(workflow.clean(Path(dispatched['path'])))
            (self.repo / 'deps' / 'module.txt').unlink()
            (self.repo / 'deps').rmdir()
            with self.assertRaisesRegex(StateError, 'deps is missing in the task worktree'):
                self.dispatch('beta')
            self.assertNotIn('beta', workflow.load(self.plan).lanes)
            self.assertFalse(workflow.lane_path(self.common(), 'example', 'beta').exists())

    def test_interrupted_dispatch_resumes_with_the_same_token(self) -> None:
        with working_directory(self.repo):
            self.start()
            with patch('workflow.link_lane', side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    self.dispatch('alpha')
            pending = workflow.load(self.plan).lanes['alpha']
            self.assertEqual(pending['status'], 'dispatching')
            resumed = self.dispatch('alpha')
            self.assertEqual((resumed['assignment'], resumed['status']), (pending['assignment'], 'dispatched'))
            self.assertEqual(workflow.load_lane(self.plan, 'alpha').assignment, pending['assignment'])



class LaneOperationTests(LaneFixture):
    def dispatched(self, *groups: str) -> dict[str, dict[str, object]]:
        with working_directory(self.repo):
            self.start()
            return {g: workflow.lane_dispatch('example', g) for g in groups}

    def child(self, lane: dict[str, object], name: str | None = None) -> object:
        """Run one child inside its lane; name writes a file under the group's directory."""
        path, group, token = Path(lane['path']), lane['group_id'], lane['assignment']
        with working_directory(path):
            workflow.begin('example', group_id=group, assignment=token)
            if name is not None:
                target = path / str(group)[0] / name
                target.parent.mkdir(exist_ok=True)
                target.write_text(f'{group} {name}\n')
            return completion.complete('example', group_id=group, assignment=token)

    def finish(self, lane: dict[str, object]) -> workflow.LaneState:
        path, group, token = Path(lane['path']), lane['group_id'], lane['assignment']
        with working_directory(path):
            workflow.group_release('example', group, token)
            return workflow.group_complete('example', group, token, accepted=True)

    def test_two_lanes_interleave_to_verified_commits_without_touching_the_task_branch(self) -> None:
        lanes = self.dispatched('alpha', 'beta')
        base, markdown = self.head(), self.plan.read_text()
        journal = workflow.state_path(self.plan).read_bytes()
        alpha, beta = lanes['alpha'], lanes['beta']
        # Holding the plan lock proves lane operations never take it, Verify included.
        with state_io.plan_lock(self.plan):
            self.child(alpha, '1.txt')
            self.child(beta, '1.txt')
            self.child(beta, '2.txt')
            self.child(alpha, '2.txt')
            with working_directory(Path(alpha['path'])), self.assertRaisesRegex(StateError, 'group boundary'):
                workflow.begin('example', group_id='alpha', assignment=alpha['assignment'])
            verified = {name: self.finish(lane) for name, lane in lanes.items()}
            with working_directory(Path(beta['path'])):
                self.assertEqual(workflow.group_complete('example', 'beta', beta['assignment'], accepted=True),
                                 verified['beta'])
                with self.assertRaisesRegex(StateError, 'released or verified'):
                    workflow.begin('example', group_id='beta', assignment=beta['assignment'])
        for name, lane in lanes.items():
            path, state = Path(lane['path']), verified[name]
            group = state.active_group
            self.assertEqual((group.phase, group.commit, group.end_head), ('verified', self.head(path), self.head(path)))
            self.assertEqual(workflow.git_output(path, 'rev-parse', 'HEAD^'), base)
            self.assertEqual(workflow.git_output(path, 'log', '-1', '--format=%s'), f'implement {name}')
            self.assertEqual(sorted(workflow.git_output(path, 'show', '--name-only', '--format=', 'HEAD').splitlines()),
                             [f'{name[0]}/1.txt', f'{name[0]}/2.txt'])
            self.assertEqual([r['task_id'] for r in state.records], [f'{name}-c1', f'{name}-c2'])
            self.assertEqual(group.wip_head, state.records[-1]['end_head'])
            self.assertEqual(group.evidence[0]['exit_code'], 0)
        self.assertEqual((self.head(), self.plan.read_text()), (base, markdown))
        self.assertEqual(workflow.state_path(self.plan).read_bytes(), journal)
        self.assertTrue(workflow.clean(self.repo))

    def test_two_lanes_verify_in_concurrent_processes(self) -> None:
        lanes = self.dispatched('alpha', 'beta')
        for lane in lanes.values():
            self.child(lane, '1.txt')
            self.child(lane, '2.txt')

        def cli(lane: dict[str, object], *args: str) -> subprocess.Popen[str]:
            argv = [sys.executable, str(SCRIPTS / 'workflow.py'), args[0], 'example', '--group', str(lane['group_id']),
                    '--assignment', str(lane['assignment']), *args[1:]]
            return subprocess.Popen(argv, cwd=lane['path'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for operation in (('group-release',), ('group-complete', '--accepted')):
            running = [cli(lane, *operation) for lane in lanes.values()]
            for process in running:
                stdout, stderr = process.communicate(timeout=120)
                self.assertEqual(process.returncode, 0, stderr)
        phases = {name: workflow.load_lane(self.plan, name).active_group.phase for name in lanes}
        self.assertEqual(phases, {'alpha': 'verified', 'beta': 'verified'})

    def test_wrong_stale_and_misplaced_tokens_are_refused(self) -> None:
        lanes = self.dispatched('alpha', 'beta')
        alpha, beta = lanes['alpha'], lanes['beta']
        with working_directory(Path(alpha['path'])):
            for group, token in (('alpha', 'wrong'), ('alpha', beta['assignment']), ('beta', alpha['assignment'])):
                with self.subTest(group=group, token=token), self.assertRaisesRegex(StateError, 'stale|sidecar|run lane'):
                    workflow.begin('example', group_id=group, assignment=token)
            with self.assertRaisesRegex(StateError, 'requires --group and --assignment'):
                workflow.begin('example')
        with working_directory(self.repo):
            with self.assertRaisesRegex(StateError, 'run lane operations from the lane'):
                workflow.begin('example', group_id='alpha', assignment=alpha['assignment'])
            with self.assertRaisesRegex(StateError, 'run lane operations from the lane'):
                workflow.group_release('example', 'alpha', alpha['assignment'])
            with self.assertRaisesRegex(StateError, 'grouped execution journal'):
                workflow.group_begin('example', 'gamma')
        self.assertIsNone(workflow.load_lane(self.plan, 'alpha').active)

    def test_only_the_lane_group_digest_counts_as_drift(self) -> None:
        lanes = self.dispatched('alpha', 'beta')
        self.plan.write_text(self.plan.read_text().replace('implement beta', 'implement beta well'))
        self.child(lanes['alpha'], '1.txt')
        with self.assertRaisesRegex(StateError, 'plan drift'):
            self.child(lanes['beta'], '1.txt')

    def test_interrupted_lane_child_resumes(self) -> None:
        lane = self.dispatched('alpha')['alpha']
        path, token = Path(lane['path']), lane['assignment']
        real_run = subprocess.run

        def crash(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if argv[:2] == ['git', 'commit']:
                raise OSError('interrupted lane commit')
            return real_run(argv, **kwargs)
        with working_directory(path):
            workflow.begin('example', group_id='alpha', assignment=token)
            (path / 'a').mkdir()
            (path / 'a' / '1.txt').write_text('one\n')
            with patch('completion.subprocess.run', side_effect=crash), self.assertRaisesRegex(OSError, 'interrupted'):
                completion.complete('example', group_id='alpha', assignment=token)
            interrupted = workflow.load_lane(self.plan, 'alpha').active
            self.assertEqual((interrupted.phase, interrupted.error), ('committing', 'interrupted lane commit'))
            state = completion.complete('example', group_id='alpha', assignment=token)
        self.assertIsNone(state.active)
        self.assertEqual(state.records[0]['outcome'], self.head(path))
        self.child(lane, '2.txt')
        self.assertEqual(self.finish(lane).active_group.phase, 'verified')

    def test_failed_lane_verify_keeps_the_lane_released(self) -> None:
        text = parallel_plan().replace(f'  - Verify: {VERIFY}\n', '  - Verify: ["git", "diff", "--quiet", "HEAD~2"]\n', 1)
        with working_directory(self.repo):
            self.start(text)
            lane = workflow.lane_dispatch('example', 'alpha')
        self.child(lane, '1.txt')
        self.child(lane, '2.txt')
        with working_directory(Path(lane['path'])):
            workflow.group_release('example', 'alpha', lane['assignment'])
            with self.assertRaisesRegex(StateError, 'group verification failed'):
                workflow.group_complete('example', 'alpha', lane['assignment'], accepted=True)
        state = workflow.load_lane(self.plan, 'alpha')
        self.assertEqual(state.active_group.phase, 'released')
        self.assertIn('group verification failed', state.active_group.error)
        self.assertEqual(self.head(Path(lane['path'])), state.records[-1]['end_head'])

    def test_lane_handoff_reports_the_lane_as_worktree(self) -> None:
        lane = self.dispatched('alpha', 'beta')['beta']
        self.child(lane, '1.txt')
        result = subprocess.run([sys.executable, str(SCRIPTS / 'group_context.py'), 'example', '--group', 'beta',
                                 '--assignment', lane['assignment']], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual(output['worktree'], lane['path'])
        self.assertEqual(output['identity']['path'], str(self.repo))
        self.assertEqual([t['id'] for t in output['remaining_tasks']], ['beta-c2'])
        self.assertEqual(output['assignment']['assignment'], lane['assignment'])
        self.assertEqual(output['journal_path'], str(workflow.lane_state_path(self.plan, 'beta')))
        self.assertNotIn('alpha-c1', result.stdout)
        stale = subprocess.run([sys.executable, str(SCRIPTS / 'group_context.py'), 'example', '--group', 'beta',
                                '--assignment', 'wrong'], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(stale.returncode, 2)
        self.assertIn('stale', stale.stderr)


if __name__ == '__main__':
    unittest.main()
