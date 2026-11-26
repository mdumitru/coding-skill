"""Protocol 3: parallel lanes in detached worktrees under an isolated state home."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from collections.abc import Callable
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

    def dispatched(self, *groups: str, text: str | None = None) -> dict[str, dict[str, object]]:
        with working_directory(self.repo):
            self.start(text)
            return {g: workflow.lane_dispatch('example', g) for g in groups}

    def dispatch(self, group_id: str) -> dict[str, object]:
        with working_directory(self.repo):
            return workflow.lane_dispatch('example', group_id)

    def child(self, lane: dict[str, object], name: str | None = None,
              write: Callable[[Path], None] | None = None) -> object:
        """Run one child inside its lane; name writes a file under the group's directory."""
        path, group, token = Path(lane['path']), lane['group_id'], lane['assignment']
        with working_directory(path):
            workflow.begin('example', group_id=group, assignment=token)
            if name is not None:
                target = path / str(group)[0] / name
                target.parent.mkdir(exist_ok=True)
                target.write_text(f'{group} {name}\n')
            if write is not None:
                write(path)
            return completion.complete('example', group_id=group, assignment=token)

    def finish(self, lane: dict[str, object]) -> workflow.LaneState:
        path, group, token = Path(lane['path']), lane['group_id'], lane['assignment']
        with working_directory(path):
            workflow.group_release('example', group, token)
            return workflow.group_complete('example', group, token, accepted=True)

    def verified(self, lane: dict[str, object]) -> workflow.LaneState:
        """Both children write a file, then the lane verifies and squashes."""
        self.child(lane, '1.txt')
        self.child(lane, '2.txt')
        return self.finish(lane)

    def integrate(self, lane: dict[str, object]) -> workflow.Execution:
        with working_directory(self.repo):
            return workflow.lane_integrate('example', str(lane['group_id']), str(lane['assignment']))

    def subjects(self, since: str) -> list[str]:
        return workflow.git_output(self.repo, 'log', '--format=%s', f'{since}..HEAD').splitlines()

    def assert_lane_gone(self, lane: dict[str, object]) -> None:
        path = Path(lane['path'])
        self.assertFalse(path.exists() or path.is_symlink())
        self.assertFalse((path.parent / f'{path.name}.json').exists())
        self.assertFalse(workflow.lane_state_path(self.plan, str(lane['group_id'])).exists())
        self.assertNotIn(path, workflow.worktree_entries(self.repo))
        self.assertNotIn(lane['group_id'], workflow.load(self.plan).lanes)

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

    def test_execution_limit_overrides_the_plan(self) -> None:
        with working_directory(self.repo):
            self.plan.write_text(parallel_plan(parallel=3))
            workflow.start('example', runner=['unused'], parallel=1)
            self.assertEqual(workflow.load(self.plan).lane_limit, 1)
            self.assertEqual((self.status()['parallel'], self.status()['limit'], self.status()['slots']), (3, 1, 1))
            self.dispatch('alpha')
            with self.assertRaisesRegex(StateError, 'the execution limit of 1 allows no more'):
                self.dispatch('beta')
            # Resuming with another value replaces it; the plan's own N clears the override.
            workflow.start('example', runner=['unused'], parallel=2)
            self.dispatch('beta')
            self.assertEqual(self.status()['slots'], 0)
            workflow.start('example', runner=['unused'], parallel=3)
            self.assertIsNone(workflow.load(self.plan).lane_limit)
            self.assertEqual(json.loads(completion.report('example'))['lane_limit'], 3)
            self.dispatch('delta')
            # Resuming without --parallel keeps whatever is recorded.
            workflow.start('example', runner=['unused'])
            self.assertEqual(self.status()['limit'], 3)

    def test_execution_limit_may_exceed_the_plan(self) -> None:
        with working_directory(self.repo):
            self.plan.write_text(parallel_plan(parallel=2))
            workflow.start('example', runner=['unused'], parallel=3)
            for group in ('alpha', 'beta', 'delta'):
                self.dispatch(group)
            self.assertIn('Lane limit: 3.', completion.report('example', markdown=True))

    def test_execution_limit_refusals(self) -> None:
        with working_directory(self.repo):
            self.plan.write_text(parallel_plan().replace('Parallel: 2\n', ''))
            with self.assertRaisesRegex(StateError, 'requires a plan with Parallel'):
                workflow.start('example', runner=['unused'], parallel=2)
            self.plan.write_text(parallel_plan())
            for value in (0, 9):
                with self.subTest(value=value), self.assertRaisesRegex(StateError, 'from 1 to 8'):
                    workflow.start('example', runner=['unused'], parallel=value)
            self.assertFalse(workflow.state_path(self.plan).exists())
            workflow.start('example', runner=['unused'], parallel=1)
            data = json.loads(workflow.state_path(self.plan).read_text())
            data['lane_limit'] = 'two'
            workflow.state_path(self.plan).write_text(json.dumps(data))
            with self.assertRaisesRegex(StateError, 'lane limit must be an integer'):
                workflow.load(self.plan)
        args = workflow.build_parser().parse_args(['start', 'example', '--parallel', '2'])
        self.assertEqual(args.parallel, 2)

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


def catalog_plan() -> str:
    """Two groups add different keys to one Merge json catalog; their other paths are disjoint."""
    def group(name: str) -> str:
        return (f'- [ ] Group {name}\n  - Group: {name}\n  - Commit: implement {name}\n  - Verify: {VERIFY}\n'
                f'  - Done when: the group works.\n  - [ ] Child {name}\n    - Task: {name}-c1\n'
                f'    - Paths: ["messages/en.json", "{name[0]}/*"]\n    - Done when: the child works.\n')
    return ('# TODO: catalog fixture\n\nParallel: 2\nMerge json: ["messages/*.json"]\n\n' + CONTEXT
            + group('alpha') + group('beta'))


class LaneIntegrationTests(LaneFixture):
    def test_a_lane_on_the_current_head_fast_forwards(self) -> None:
        lane = self.dispatched('alpha')['alpha']
        base = self.head()
        verified = self.verified(lane)
        state = self.integrate(lane)
        commit = verified.active_group.commit
        self.assertEqual(self.head(), commit)
        self.assertEqual(self.subjects(base), ['implement alpha'])
        self.assertEqual(state.integration_order, ['alpha'])
        record = state.group_records[-1]
        self.assertEqual((record['mode'], record['commit'], record['start_head'], record['end_head']),
                         ('fast-forward', commit, base, commit))
        self.assertEqual(record['evidence'], verified.active_group.evidence)
        self.assertEqual([r['task_id'] for r in state.records], ['alpha-c1', 'alpha-c2'])
        plan = plan_file.read_plan(self.plan, plan_file.git_context(self.repo), runtime=True)
        group = plan.group('alpha')
        self.assertTrue(group.completed)
        self.assertEqual((group.outcome, group.evidence), (commit, record['evidence']))
        children = [t for t in plan.tasks if t.group_id == 'alpha']
        self.assertEqual([(t.completed, t.outcome) for t in children],
                         [(True, r['outcome']) for r in verified.records])
        self.assertEqual(state.plan_digest, plan.digest)
        self.assertIsNone(state.pending_digest)
        self.assert_lane_gone(lane)
        self.assertTrue(workflow.clean(self.repo))

    def test_a_lane_behind_the_head_is_cherry_picked_reverified_and_committed(self) -> None:
        lanes = self.dispatched('alpha', 'beta')
        base = self.head()
        for lane in lanes.values():
            self.verified(lane)
        beta = self.integrate(lanes['beta']).group_records[-1]['commit']
        state = self.integrate(lanes['alpha'])
        self.assertEqual(self.subjects(base), ['implement alpha', 'implement beta'])
        self.assertEqual(workflow.git_output(self.repo, 'rev-parse', 'HEAD^'), beta)
        self.assertEqual(sorted(workflow.git_output(self.repo, 'show', '--name-only', '--format=', 'HEAD').splitlines()),
                         ['a/1.txt', 'a/2.txt'])
        self.assertEqual(state.integration_order, ['beta', 'alpha'])
        record = state.group_records[-1]
        self.assertEqual((record['mode'], record['start_head'], record['commit'], record['base']),
                         ('cherry-pick', beta, self.head(), base))
        self.assertNotEqual(record['lane_commit'], record['commit'])
        self.assertEqual(record['evidence'][0]['exit_code'], 0)
        self.assertEqual([r['task_id'] for r in state.records], ['beta-c1', 'beta-c2', 'alpha-c1', 'alpha-c2'])
        plan = plan_file.read_plan(self.plan, plan_file.git_context(self.repo), runtime=True)
        self.assertEqual([g.id for g in plan.groups if g.completed], ['alpha', 'beta'])
        self.assertEqual(plan.group('alpha').outcome, self.head())
        for lane in lanes.values():
            self.assert_lane_gone(lane)
        # gamma overlapped alpha; it is ready now and lands on top.
        gamma = self.dispatch('gamma')
        self.assertEqual(gamma['base'], self.head())
        for name in ('3.txt', '4.txt'):
            self.child(gamma, write=lambda path, name=name: (path / 'a' / name).write_text('gamma\n'))
        self.finish(gamma)
        self.assertEqual(self.integrate(gamma).group_records[-1]['mode'], 'fast-forward')

    def test_two_lanes_adding_catalog_keys_merge(self) -> None:
        catalog = self.repo / 'messages' / 'en.json'
        catalog.parent.mkdir()
        catalog.write_text(json.dumps({'greeting': 'Hello'}, indent=2) + '\n')
        run_git('add', '.', cwd=self.repo)
        run_git('commit', '-qm', 'add catalog', cwd=self.repo)
        lanes = self.dispatched('alpha', 'beta', text=catalog_plan())

        def add_key(name: str) -> Callable[[Path], None]:
            def write(path: Path) -> None:
                target = path / 'messages' / 'en.json'
                data = json.loads(target.read_text())
                data[f'{name}.title'] = name.title()
                target.write_text(json.dumps(data, indent=2) + '\n')
                (path / name[0]).mkdir()
                (path / name[0] / 'file.txt').write_text(name)
            return write
        for name, lane in lanes.items():
            self.child(lane, write=add_key(name))
            self.finish(lane)
        self.integrate(lanes['alpha'])
        state = self.integrate(lanes['beta'])
        self.assertEqual(state.group_records[-1]['mode'], 'cherry-pick')
        self.assertEqual(json.loads(catalog.read_text()),
                         {'greeting': 'Hello', 'alpha.title': 'Alpha', 'beta.title': 'Beta'})
        self.assertEqual(catalog.read_text().count('\n'), 5)
        # Integration never writes repository configuration or attributes.
        common = Path(self.common())
        self.assertFalse((common / 'info' / 'attributes').exists())
        self.assertNotIn('task-workflow-json', (common / 'config').read_text())
        self.assertFalse((plan_file.lane_state_dir(self.plan) / 'merge.gitattributes').exists())

    def test_hooks_run_on_the_integration_commit(self) -> None:
        log = self.root / 'hook.log'
        hook = Path(self.common()) / 'hooks' / 'pre-commit'
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f'#!/bin/sh\npwd >> "{log}"\n')
        hook.chmod(0o755)
        lanes = self.dispatched('alpha', 'beta')
        for lane in lanes.values():
            self.verified(lane)
        self.integrate(lanes['alpha'])
        self.assertEqual(sorted(log.read_text().splitlines()), sorted(lane['path'] for lane in lanes.values()))
        self.integrate(lanes['beta'])
        self.assertEqual(log.read_text().splitlines()[-1], str(self.repo.resolve()))

    def interrupted(self, crash: Callable[..., object], target: str = 'workflow.subprocess.run') -> dict[str, object]:
        """Integrate alpha onto a HEAD beta moved, crash once at a step, and return the journaled lane entry."""
        lanes = self.dispatched('alpha', 'beta')
        for lane in lanes.values():
            self.verified(lane)
        self.integrate(lanes['beta'])
        self.base = self.head()
        with patch(target, side_effect=crash), self.assertRaises(KeyboardInterrupt):
            self.integrate(lanes['alpha'])
        entry = workflow.load(self.plan).lanes['alpha']
        self.assertFalse(plan_file.lane_state_dir(self.plan).joinpath('alpha.lock').exists())
        self.assertFalse(state_io.Path(self.plan.parent / '.state' / 'example.lock').exists())
        state = self.integrate(lanes['alpha'])
        self.assertEqual(self.subjects(self.base), ['implement alpha'])
        self.assertEqual(state.integration_order, ['beta', 'alpha'])
        self.assertEqual([r['task_id'] for r in state.records], ['beta-c1', 'beta-c2', 'alpha-c1', 'alpha-c2'])
        self.assertEqual(plan_file.read_plan(self.plan, plan_file.git_context(self.repo)).group('alpha').outcome, self.head())
        self.assert_lane_gone(lanes['alpha'])
        self.assertTrue(workflow.clean(self.repo))
        return entry

    def test_interruption_before_the_commit_resumes(self) -> None:
        real_run = subprocess.run

        def crash(argv: list[str], **kwargs: object) -> object:
            if argv[:2] == ['git', 'commit'] and Path.cwd() == self.repo.resolve():
                raise KeyboardInterrupt
            return real_run(argv, **kwargs)
        entry = self.interrupted(crash)
        self.assertEqual((entry['status'], entry['integration']['phase']), ('integrating', 'verified'))

    def test_interruption_right_after_the_commit_resumes(self) -> None:
        real_run = subprocess.run

        def crash(argv: list[str], **kwargs: object) -> object:
            result = real_run(argv, **kwargs)
            if argv[:2] == ['git', 'commit'] and Path.cwd() == self.repo.resolve():
                raise KeyboardInterrupt
            return result
        entry = self.interrupted(crash)
        self.assertEqual(entry['integration']['phase'], 'verified')

    def test_interruption_during_the_checkpoint_resumes(self) -> None:
        entry = self.interrupted(KeyboardInterrupt, 'workflow.remove_lane')
        self.assertEqual(entry['integration']['phase'], 'checkpointing')

    def test_interruption_during_the_pick_resumes(self) -> None:
        entry = self.interrupted(KeyboardInterrupt, 'completion.verification')
        self.assertEqual(entry['integration']['phase'], 'picked')

    def test_integration_refuses_an_unverified_lane_and_a_wrong_token(self) -> None:
        lane = self.dispatched('alpha')['alpha']
        self.child(lane, '1.txt')
        with self.assertRaisesRegex(StateError, 'not verified'):
            self.integrate(lane)
        with working_directory(self.repo), self.assertRaisesRegex(StateError, 'stale'):
            workflow.lane_integrate('example', 'alpha', 'wrong')
        self.assertEqual(workflow.load(self.plan).lanes['alpha']['status'], 'dispatched')


class LaneRequeueTests(LaneFixture):
    def catalog_lanes(self) -> dict[str, dict[str, object]]:
        catalog = self.repo / 'messages' / 'en.json'
        catalog.parent.mkdir()
        catalog.write_text(json.dumps({'greeting': 'Hello'}, indent=2) + '\n')
        run_git('add', '.', cwd=self.repo)
        run_git('commit', '-qm', 'add catalog', cwd=self.repo)
        return self.dispatched('alpha', 'beta', text=catalog_plan())

    @staticmethod
    def greet(name: str) -> Callable[[Path], None]:
        """Both groups change the same catalog key: a conflict the JSON driver cannot merge."""
        def write(path: Path) -> None:
            (path / 'messages' / 'en.json').write_text(json.dumps({'greeting': f'Hello {name}'}, indent=2) + '\n')
        return write

    def assert_requeued(self, group_id: str, lane: dict[str, object], before: str, reason: str) -> dict[str, object]:
        """The task worktree is back at its HEAD and clean, the lane is gone, and the group waits exclusively."""
        self.assertEqual(self.head(), before)
        self.assertTrue(workflow.clean(self.repo))
        self.assertFalse(workflow.in_progress(self.repo))
        self.assert_lane_gone(lane)
        state = workflow.load(self.plan)
        requeued = state.requeued[group_id]
        self.assertEqual((requeued['ref'], requeued['attempt']), (f'refs/task-workflow/example/{group_id}/attempt-1', 1))
        self.assertIn(reason, requeued['reason'])
        self.assertEqual(workflow.git_output(self.repo, 'rev-parse', requeued['ref']), requeued['hint'])
        self.assertNotIn(group_id, state.integration_order)
        with working_directory(self.repo):
            status = workflow.lane_status('example')
        self.assertEqual(status['exclusive_pending'], [group_id])
        return requeued

    def test_a_textual_conflict_requeues_and_the_exclusive_rerun_fast_forwards(self) -> None:
        lanes = self.catalog_lanes()
        for name, lane in lanes.items():
            self.child(lane, write=self.greet(name))
            self.finish(lane)
        hint = workflow.load_lane(self.plan, 'beta').active_group.commit
        self.integrate(lanes['alpha'])
        before = self.head()
        with self.assertRaisesRegex(workflow.LaneRequeued, 'requeued beta as exclusive after: cherry-pick .* conflicts'):
            self.integrate(lanes['beta'])
        requeued = self.assert_requeued('beta', lanes['beta'], before, 'conflicts')
        self.assertEqual(requeued['hint'], hint)
        rerun = self.dispatch('beta')
        self.assertEqual((rerun['exclusive'], rerun['attempt'], rerun['base'], rerun['hint']['hint']),
                         (True, 2, before, hint))
        with working_directory(self.repo), self.assertRaisesRegex(StateError, 'already requeued once'):
            workflow.lane_requeue('example', 'beta', rerun['assignment'])
        self.child(rerun, write=self.greet('alpha and beta'))
        self.finish(rerun)
        state = self.integrate(rerun)
        record = state.group_records[-1]
        self.assertEqual((record['mode'], record['attempt'], record['requeued']['hint']), ('fast-forward', 2, hint))
        self.assertEqual(state.requeued, {})
        self.assertEqual(workflow.git_output(self.repo, 'for-each-ref', 'refs/task-workflow'), '')
        self.assertEqual(json.loads((self.repo / 'messages' / 'en.json').read_text()), {'greeting': 'Hello alpha and beta'})

    def test_a_failed_reverify_requeues(self) -> None:
        verify = json.dumps([sys.executable, '-c', 'import os, sys; sys.exit(os.path.exists("b"))'])
        text = parallel_plan().replace(f'  - Verify: {VERIFY}\n', f'  - Verify: {verify}\n', 1)
        lanes = self.dispatched('alpha', 'beta', text=text)
        for lane in lanes.values():
            self.verified(lane)
        self.integrate(lanes['beta'])
        before = self.head()
        with self.assertRaisesRegex(workflow.LaneRequeued, 'integration verification failed'):
            self.integrate(lanes['alpha'])
        self.assert_requeued('alpha', lanes['alpha'], before, 'verification failed')

    def test_a_refused_integration_commit_requeues_from_the_cli(self) -> None:
        hook = Path(self.common()) / 'hooks' / 'pre-commit'
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f'#!/bin/sh\n[ "$(pwd)" != "{self.repo.resolve()}" ] || {{ echo refused by hook >&2; exit 1; }}\n')
        hook.chmod(0o755)
        lanes = self.dispatched('alpha', 'beta')
        for lane in lanes.values():
            self.verified(lane)
        self.integrate(lanes['alpha'])
        before = self.head()
        result = subprocess.run([sys.executable, str(SCRIPTS / 'workflow.py'), 'lane-integrate', 'example', '--group', 'beta',
                                 '--assignment', str(lanes['beta']['assignment'])], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn('refused by hook', result.stderr)
        self.assertEqual(json.loads(result.stdout)['group_id'], 'beta')
        self.assert_requeued('beta', lanes['beta'], before, 'integration commit refused')
        rerun = self.dispatch('beta')
        self.verified(rerun)
        self.assertEqual(self.integrate(rerun).group_records[-1]['mode'], 'fast-forward')

    def test_an_abandoned_lane_is_requeued_with_its_last_commit(self) -> None:
        lanes = self.dispatched('alpha', 'beta')
        self.child(lanes['alpha'], '1.txt')
        wip = self.head(Path(lanes['alpha']['path']))
        (Path(lanes['alpha']['path']) / 'a' / 'stray.txt').write_text('unfinished\n')
        before = self.head()
        with working_directory(Path(lanes['alpha']['path'])), self.assertRaisesRegex(StateError, 'run this command from'):
            workflow.lane_requeue('example', 'alpha', lanes['alpha']['assignment'])
        result = subprocess.run([sys.executable, str(SCRIPTS / 'workflow.py'), 'lane-requeue', 'example', '--group', 'alpha',
                                 '--assignment', str(lanes['alpha']['assignment'])], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['hint'], wip)
        self.assert_requeued('alpha', lanes['alpha'], before, 'abandoned')
        with working_directory(self.repo):
            requeued = workflow.lane_requeue('example', 'beta', lanes['beta']['assignment'])
        self.assertEqual((requeued['hint'], requeued['ref']), (None, None))
        self.assertEqual(workflow.load(self.plan).lanes, {})

    def test_an_interrupted_requeue_resumes(self) -> None:
        lanes = self.dispatched('alpha')
        self.child(lanes['alpha'], '1.txt')
        with working_directory(self.repo):
            with patch('workflow.remove_lane', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                workflow.lane_requeue('example', 'alpha', lanes['alpha']['assignment'])
            self.assertEqual(workflow.load(self.plan).lanes['alpha']['status'], 'requeueing')
            with self.assertRaisesRegex(StateError, 'resume it with lane-requeue'):
                workflow.lane_dispatch('example', 'alpha')
            workflow.lane_requeue('example', 'alpha', lanes['alpha']['assignment'])
        self.assert_requeued('alpha', lanes['alpha'], self.head(), 'abandoned')


    def test_a_failed_restore_is_journaled_and_the_rerun_requeues(self) -> None:
        verify = json.dumps([sys.executable, '-c', 'import os, sys; sys.exit(os.path.exists("b"))'])
        text = parallel_plan().replace(f'  - Verify: {VERIFY}\n', f'  - Verify: {verify}\n', 1)
        lanes = self.dispatched('alpha', 'beta', text=text)
        for lane in lanes.values():
            self.verified(lane)
        self.integrate(lanes['beta'])
        before = self.head()
        real_sync = workflow.sync_git

        def stuck(path: Path, *args: str) -> str:
            if args[:1] == ('reset',):
                raise StateError('reset blocked')
            return real_sync(path, *args)
        with patch('workflow.sync_git', side_effect=stuck), \
                self.assertRaisesRegex(StateError, 'restoring the task worktree failed: reset blocked'):
            self.integrate(lanes['alpha'])
        entry = workflow.load(self.plan).lanes['alpha']
        self.assertEqual((entry['status'], entry['integration']['phase']), ('integrating', 'picked'))
        self.assertIn('integration verification failed', entry['integration']['error'])
        self.assertIn('restoring the task worktree failed: reset blocked', entry['integration']['error'])
        self.assertEqual(workflow.load(self.plan).requeued, {})
        with self.assertRaisesRegex(workflow.LaneRequeued, 'integration verification failed'):
            self.integrate(lanes['alpha'])
        self.assert_requeued('alpha', lanes['alpha'], before, 'verification failed')

class LaneExclusivityTests(LaneFixture):
    def lanes(self) -> dict[str, dict[str, object]]:
        """alpha, beta and delta verified in three lanes; epsilon waits for a slot."""
        text = parallel_plan(parallel=4) + lane_group('epsilon', 'e/*')
        lanes = self.dispatched('alpha', 'beta', 'delta', text=text)
        for lane in lanes.values():
            self.verified(lane)
        return lanes

    def status(self) -> tuple[dict[str, object], str]:
        result = subprocess.run([sys.executable, str(SCRIPTS / 'workflow.py'), 'lane-status', 'example'],
                                cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout), result.stdout

    def test_an_interrupted_integration_blocks_other_integrations_and_dispatch(self) -> None:
        lanes = self.lanes()
        self.integrate(lanes['beta'])
        with patch('workflow.remove_lane', side_effect=StateError('disk on fire')), \
                self.assertRaisesRegex(StateError, 'disk on fire'):
            self.integrate(lanes['alpha'])
        before, journal = self.head(), self.plan.with_name('.state').joinpath('example.json').read_text()
        with self.assertRaisesRegex(StateError, 'cannot integrate delta while lane alpha is integrating; '
                                                'resume it first with lane-integrate --group alpha'):
            self.integrate(lanes['delta'])
        with self.assertRaisesRegex(StateError, 'cannot dispatch epsilon while lane alpha is integrating; '
                                                'resume it first with lane-integrate --group alpha'):
            self.dispatch('epsilon')
        result = subprocess.run([sys.executable, str(SCRIPTS / 'workflow.py'), 'lane-dispatch', 'example', '--group', 'delta'],
                                cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn('while lane alpha is integrating', result.stderr)
        self.assertEqual((self.head(), self.plan.with_name('.state').joinpath('example.json').read_text()), (before, journal))
        status, raw = self.status()
        self.assertEqual(status['lanes']['alpha']['integration'],
                         {'phase': 'checkpointing', 'mode': 'cherry-pick', 'error': 'disk on fire'})
        self.assertEqual(status['lanes']['alpha']['status'], 'integrating')
        self.assertNotIn('# TODO: lanes fixture', raw)
        self.assertNotIn('records', status['lanes']['alpha']['integration'])
        self.assertNotIn('integration', status['lanes']['delta'])
        self.assertEqual(self.integrate(lanes['alpha']).integration_order, ['beta', 'alpha'])
        self.assertEqual(self.integrate(lanes['delta']).integration_order, ['beta', 'alpha', 'delta'])
        self.assertEqual(self.dispatch('epsilon')['status'], 'dispatched')

    def test_an_interrupted_requeue_blocks_other_integrations_and_dispatch(self) -> None:
        lanes = self.lanes()
        with working_directory(self.repo):
            with patch('workflow.remove_lane', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                workflow.lane_requeue('example', 'alpha', lanes['alpha']['assignment'])
        message = 'while lane alpha is requeueing; resume it first with lane-requeue --group alpha'
        with self.assertRaisesRegex(StateError, f'cannot integrate beta {message}'):
            self.integrate(lanes['beta'])
        with self.assertRaisesRegex(StateError, f'cannot dispatch epsilon {message}'):
            self.dispatch('epsilon')
        self.assertEqual(workflow.load(self.plan).lanes['beta']['status'], 'dispatched')
        with working_directory(self.repo):
            workflow.lane_requeue('example', 'alpha', lanes['alpha']['assignment'])
        self.assertEqual(self.integrate(lanes['beta']).integration_order, ['beta'])


def three_groups() -> str:
    return '# TODO: three lanes\n\nParallel: 2\n\n' + CONTEXT + lane_group('alpha', 'a/*') + lane_group('beta', 'b/*') + lane_group('delta', 'd/*')


class ProtocolThreeAuditTests(LaneFixture):
    def run_all(self) -> workflow.Execution:
        """alpha and beta run together; beta integrates first, then alpha, then delta."""
        lanes = self.dispatched('alpha', 'beta', text=three_groups())
        for lane in lanes.values():
            self.verified(lane)
        self.integrate(lanes['beta'])
        self.integrate(lanes['alpha'])
        delta = self.dispatch('delta')
        self.verified(delta)
        return self.integrate(delta)

    def audit(self) -> object:
        with working_directory(self.repo):
            return completion.audit('example')

    def revise(self, text: str) -> workflow.Execution:
        draft = self.root / 'revision.md'
        draft.write_text(text)
        with working_directory(self.repo):
            return workflow.revise('example', draft)

    def test_out_of_plan_order_integration_audits_clean_and_reports(self) -> None:
        state = self.run_all()
        self.assertEqual(state.integration_order, ['beta', 'alpha', 'delta'])
        self.assertEqual(self.audit().integration_order, ['beta', 'alpha', 'delta'])
        self.assertFalse(workflow.lane_path(self.common(), 'example', 'alpha').parent.exists())
        with working_directory(self.repo):
            facts = json.loads(completion.report('example'))
            summary = completion.report('example', markdown=True)
        self.assertEqual((facts['lanes'], facts['requeued'], facts['integration_order']), ({}, {}, ['beta', 'alpha', 'delta']))
        self.assertIn('Integration order: beta, alpha, delta.', summary)
        # Tampering with the integration record breaks the chain.
        saved = json.loads(workflow.state_path(self.plan).read_text())
        saved['group_records'][1]['start_head'] = saved['start_head']
        workflow.state_path(self.plan).write_text(json.dumps(saved))
        with self.assertRaisesRegex(StateError, 'does not start where the previous one ended'):
            self.audit()

    def test_report_lists_in_flight_lanes_and_requeued_groups(self) -> None:
        lanes = self.dispatched('alpha', 'beta', text=three_groups())
        self.child(lanes['alpha'], '1.txt')
        with working_directory(self.repo):
            workflow.lane_requeue('example', 'alpha', lanes['alpha']['assignment'])
            facts = json.loads(completion.report('example'))
            summary = completion.report('example', markdown=True)
        self.assertEqual(list(facts['lanes']), ['beta'])
        self.assertEqual(facts['lanes']['beta']['status'], 'dispatched')
        self.assertEqual(list(facts['requeued']), ['alpha'])
        self.assertIn('Lanes in flight: beta (dispatched). Requeued: alpha. Integration order: none.', summary)

    def test_audit_refuses_a_leftover_lane_and_hint_ref(self) -> None:
        self.run_all()
        lane = self.manual_lane('alpha')
        with self.assertRaisesRegex(StateError, 'leftover lane directories.*alpha.*leftover lane registrations'):
            self.audit()
        workflow.remove_lane(self.plan, self.repo, 'alpha', lane, [])
        self.audit()
        run_git('update-ref', 'refs/task-workflow/example/beta/attempt-1', 'HEAD', cwd=self.repo)
        with self.assertRaisesRegex(StateError, 'leftover hint refs: refs/task-workflow/example/beta/attempt-1'):
            self.audit()

    def test_a_fix_up_child_reopens_a_verified_lane(self) -> None:
        lanes = self.dispatched('alpha', 'beta', text=three_groups())
        alpha, beta = lanes['alpha'], lanes['beta']
        verified = self.verified(alpha)
        self.child(beta, '1.txt')
        fix = ('  - [ ] Fix alpha\n    - Task: alpha-c3\n    - Paths: ["a/*"]\n    - Done when: the fix works.\n'
               '- [ ] Group beta\n')
        text = self.plan.read_text().replace('- [ ] Group beta\n', fix, 1)
        text = text.replace('Use plain text files.', 'Use plain text files.\n\n### Execution decisions\n\n- alpha: fix. Reason: test.')
        self.revise(text)
        lane = workflow.load_lane(self.plan, 'alpha')
        self.assertEqual((lane.active_group.phase, lane.active_group.assignment), ('assigned', alpha['assignment']))
        self.assertEqual(self.head(Path(alpha['path'])), verified.active_group.wip_head)
        self.assertTrue(workflow.clean(Path(alpha['path'])))
        self.child(alpha, '3.txt')
        self.finish(alpha)
        # The Context change re-recorded beta's digest, so its worker carries on.
        self.child(beta, '2.txt')
        self.finish(beta)
        self.integrate(alpha)
        self.integrate(beta)
        delta = self.dispatch('delta')
        self.verified(delta)
        self.integrate(delta)
        state = self.audit()
        self.assertEqual([r['task_id'] for r in state.records][:3], ['alpha-c1', 'alpha-c2', 'alpha-c3'])

    def test_revisions_that_change_a_laned_group_or_the_lane_fields_are_refused(self) -> None:
        lanes = self.dispatched('alpha', 'delta', text=three_groups())
        text = self.plan.read_text()
        before = self.plan.read_text()
        cases = [
            (text.replace('["a/*"]', '["a/**"]', 1), 'group alpha has a lane'),
            (text.replace('Commit: implement alpha', 'Commit: implement alpha well'), 'group alpha has a lane'),
            (text.replace('Parallel: 2', 'Parallel: 3'), 'cannot change while lanes are in flight'),
            (text.replace('Parallel: 2\n', ''), 'cannot switch between Parallel lanes'),
            (text.replace('- [ ] Group beta\n', '  - [ ] Fix alpha\n    - Task: alpha-c3\n    - Paths: ["d/x"]\n'
                          '    - Done when: it works.\n- [ ] Group beta\n'), 'in-flight lane alpha conflict with delta'),
            (text.replace('- [ ] Group beta\n', '  - [ ] Fix alpha\n    - Task: alpha-c3\n    - Paths: ["a/*"]\n'
                          '    - Done when: it works.\n- [ ] Group beta\n').replace(
                '  - [ ] Child alpha/2\n', '  - [ ] Early\n    - Task: alpha-c0\n    - Paths: ["a/*"]\n'
                '    - Done when: it works.\n  - [ ] Child alpha/2\n'), 'follow the existing children'),
        ]
        for revision, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(StateError, message):
                self.revise(revision)
        self.assertEqual(self.plan.read_text(), before)
        # A pending group without a lane may still change its Paths.
        self.revise(text.replace('["b/*"]', '["b/**"]', 1))
        self.verified(lanes['alpha'])
        self.integrate(lanes['alpha'])


if __name__ == '__main__':
    unittest.main()
