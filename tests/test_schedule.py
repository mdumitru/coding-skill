"""Parallel plan grammar (Parallel, Lane links, Merge json, After) and the group conflict schedule."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from tests.test_plan_file import HELPER, run_git
from tests.test_squash_groups import squash_plan

sys.path.insert(0, str(HELPER.parent))
import plan_file
import schedule
from plan_file import PlanFileError

VERIFY = '["true"]'


def group(name: str, paths: list[str], *, after: list[str] | None = None, children: int = 1) -> str:
    text = (f'- [ ] Group {name}\n  - Group: {name}\n  - Commit: implement {name}\n'
            + (f'  - After: {json.dumps(after)}\n' if after is not None else '')
            + f'  - Verify: {VERIFY}\n  - Done when: {name} works.\n')
    for n in range(1, children + 1):
        text += (f'  - [ ] Child {name}/{n}\n    - Task: {name}-child-{n}\n'
                 f'    - Paths: {json.dumps(paths)}\n    - Done when: child holds.\n')
    return text


def parallel_plan(*groups: str, header: str = 'Parallel: 2\n') -> str:
    return '# TODO: parallel fixture\n\n' + header + '\n## Context and decisions\n\nShared.\n\n' + ''.join(groups)


SIMPLE = (group('alpha', ['a/*.py']), group('beta', ['b/*.py']))


def parse(text: str, *, runtime: bool = True, is_faur: bool = False) -> plan_file.Plan:
    return plan_file.parse_plan(text, is_faur=is_faur, runtime=runtime)


class ParallelGrammarTests(unittest.TestCase):
    def refused(self, text: str, message: str) -> None:
        for runtime in (False, True):
            with self.subTest(runtime=runtime, message=message), self.assertRaisesRegex(PlanFileError, message):
                parse(text, runtime=runtime)

    def test_sequential_plans_parse_identically(self) -> None:
        plain = squash_plan()
        plan = parse(plain)
        self.assertEqual((plan.parallel, plan.lane_links, plan.merge_json), (1, [], []))
        self.assertTrue(all(g.after == [] for g in plan.groups))
        # An explicit Parallel: 1 on a blank line keeps every source position and model value.
        explicit = plain.replace('\n\n', '\nParallel: 1\n', 1)
        self.assertEqual(explicit.count('\n'), plain.count('\n'))
        same = parse(explicit)
        self.assertEqual([asdict(t) for t in same.tasks], [asdict(t) for t in plan.tasks])
        self.assertEqual([asdict(g) for g in same.groups], [asdict(g) for g in plan.groups])
        self.assertEqual(same.parallel, 1)

    def test_parallel_fields_parse_into_the_model(self) -> None:
        header = ('Parallel: `3`\nLane links: ["node_modules", ".venv"]\n'
                  'Merge json: ["messages/*.json"]\n')
        text = parallel_plan(*SIMPLE, group('gamma', ['c.py'], after=['alpha', 'beta']), header=header)
        plan = parse(text)
        self.assertEqual(plan.parallel, 3)
        self.assertEqual(plan.lane_links, ['node_modules', '.venv'])
        self.assertEqual(plan.merge_json, ['messages/*.json'])
        self.assertEqual([g.after for g in plan.groups], [[], [], ['alpha', 'beta']])
        self.assertTrue(plan.squash)

    def test_parallel_fields_are_allowed_in_faur_plans(self) -> None:
        text = parallel_plan(*SIMPLE, header='Worktree: `fixture`\nParallel: 2\n')
        plan = parse(text, is_faur=True)
        self.assertEqual((plan.worktree, plan.parallel), ('fixture', 2))
        identity = plan_file.set_identity(plan, 'fixture', '/tmp/main', 'main')
        self.assertEqual(parse(identity, is_faur=True).parallel, 2)

    def test_parallel_value_rules(self) -> None:
        for value in ('0', '9', '02', 'two', '2.0', '-1', ''):
            self.refused(parallel_plan(*SIMPLE, header=f'Parallel: {value}\n'), 'Parallel: requires an integer')
        self.refused(parallel_plan(*SIMPLE, header='Parallel: 2\nParallel: 3\n'), 'duplicate or misplaced Parallel')
        self.refused(parallel_plan(*SIMPLE) + 'Parallel: 2\n', 'duplicate or misplaced Parallel')
        self.refused(parallel_plan(*SIMPLE, header='parallel: 2\n'), 'malformed or misplaced metadata')
        indented = parallel_plan(*SIMPLE).replace('  - Group: beta\n', '  - Group: beta\n  - Parallel: 2\n')
        self.refused(indented, 'malformed or misplaced metadata')

    def test_parallel_requires_a_squash_plan(self) -> None:
        per_child = ('- [ ] Group\n  - Group: alpha\n  - Verify: ["true"]\n  - Done when: works.\n'
                     '  - [ ] Child\n    - Task: alpha-child\n    - Commit: add child\n'
                     '    - Paths: ["a.py"]\n    - Verify: ["true"]\n    - Done when: holds.\n')
        flat = '- [ ] Flat\n  - Task: flat\n  - Commit: add flat\n  - Paths: ["a.py"]\n  - Verify: ["true"]\n  - Done when: holds.\n'
        for body in (per_child, flat):
            self.refused(parallel_plan(body), 'requires a squash plan')
            self.assertEqual(parse(parallel_plan(body, header='Parallel: 1\n')).parallel, 1)

    def test_lane_links_rules(self) -> None:
        bad = {
            '["/abs/node_modules"]': 'without parent traversal',
            '["../outside"]': 'without parent traversal',
            '["a/../../b"]': 'without parent traversal',
            '["node_*"]': 'not a glob',
            '["deps/[ab]"]': 'not a glob',
            '["."]': 'inside the repository',
            '[".venv", ".venv"]': 'must not repeat',
            '[]': 'nonempty JSON array',
            '"node_modules"': 'nonempty JSON array',
            'node_modules': 'JSON argument',
        }
        for raw, message in bad.items():
            self.refused(parallel_plan(*SIMPLE, header=f'Parallel: 2\nLane links: {raw}\n'), message)

    def test_merge_json_rules(self) -> None:
        for raw in ('["/messages/*.json"]', '["../messages/*.json"]', '["messages\\\\*.json"]'):
            self.refused(parallel_plan(*SIMPLE, header=f'Parallel: 2\nMerge json: {raw}\n'), 'without parent traversal')
        self.refused(parallel_plan(*SIMPLE, header='Parallel: 2\nMerge json: []\n'), 'nonempty JSON array')

    def test_dependent_fields_require_parallel_two_or_more(self) -> None:
        for header in ('', 'Parallel: 1\n'):
            for name, raw in (('Lane links', '[".venv"]'), ('Merge json', '["messages/*.json"]')):
                self.refused(parallel_plan(*SIMPLE, header=f'{header}{name}: {raw}\n'), f'{name}: requires Parallel')
            self.refused(parallel_plan(group('alpha', ['a.py']), group('beta', ['b.py'], after=['alpha']), header=header),
                         'After requires Parallel')

    def test_after_rules(self) -> None:
        alpha = group('alpha', ['a.py'])
        self.refused(parallel_plan(alpha, group('beta', ['b.py'], after=['missing'])), 'unknown group: missing')
        self.refused(parallel_plan(group('alpha', ['a.py'], after=['beta']), group('beta', ['b.py'])),
                     'later or the same group: beta')
        self.refused(parallel_plan(alpha, group('beta', ['b.py'], after=['beta'])), 'later or the same group: beta')
        self.refused(parallel_plan(alpha, group('beta', ['b.py'], after=['alpha-child-1'])), 'unknown group')
        self.refused(parallel_plan(alpha, group('beta', ['b.py'], after=['alpha', 'alpha'])), 'must not repeat')
        self.refused(parallel_plan(alpha, group('beta', ['b.py'], after=['Alpha'])), 'is not a group ID')
        self.refused(parallel_plan(alpha, group('beta', ['b.py'], after=[])), 'nonempty JSON array')
        twice = parallel_plan(alpha, group('beta', ['b.py'], after=['alpha'])).replace(
            '  - After: ["alpha"]\n', '  - After: ["alpha"]\n  - After: ["alpha"]\n')
        self.refused(twice, 'duplicate After')
        on_child = parallel_plan(alpha, group('beta', ['b.py'])).replace(
            '    - Task: beta-child-1\n', '    - Task: beta-child-1\n    - After: ["alpha"]\n')
        self.refused(on_child, 'is group metadata')
        misplaced = parallel_plan(alpha, group('beta', ['b.py'])).replace(
            '  - [ ] Child beta/1\n', '  - [ ] Child beta/1\n  - After: ["alpha"]\n')
        self.refused(misplaced, 'malformed or misplaced metadata')


# Hand-computed: a-c share src/app, b-d by After, b-f share src/lib, c-d share CHANGELOG.md,
# e-f share tests/; a-b share only the Merge json catalog messages/en.json.
SCHEDULE_GROUPS = (
    group('a', ['src/app/*.ts', 'messages/en.json']),
    group('b', ['src/lib/util.ts', 'messages/en.json', 'messages/fr.json']),
    group('c', ['src/app/main.ts', 'CHANGELOG.md']),
    group('d', ['docs/*.md', 'CHANGELOG.md'], after=['b']),
    group('e', ['tests/**/*.py']),
    group('f', ['tests/unit/*.py', 'src/lib/*']),
)
SCHEDULE_PLAN = parallel_plan(*SCHEDULE_GROUPS, header='Parallel: 2\nMerge json: ["messages/*.json"]\n')
EDGES = [
    {'groups': ['a', 'c'], 'after': False, 'paths': [['src/app/*.ts', 'src/app/main.ts']]},
    {'groups': ['b', 'd'], 'after': True, 'paths': []},
    {'groups': ['b', 'f'], 'after': False, 'paths': [['src/lib/util.ts', 'src/lib/*']]},
    {'groups': ['c', 'd'], 'after': False, 'paths': [['CHANGELOG.md', 'CHANGELOG.md']]},
    {'groups': ['e', 'f'], 'after': False, 'paths': [['tests/**/*.py', 'tests/unit/*.py']]},
]
ROUNDS = [['a', 'b', 'e'], ['c', 'f'], ['d']]


class OverlapTests(unittest.TestCase):
    def test_overlap_rule(self) -> None:
        cases = [
            ('src/app.py', 'src/app.py', True),          # equal
            ('src/*.py', 'src/app.py', True),            # glob matches the literal
            ('src/app.py', 'src/*.py', True),            # symmetric
            ('a/[bc].py', 'a/b.py', True),               # character class
            ('src/**', 'src/lib/*.py', True),            # nested globs share a prefix
            ('tests/unit/*.py', 'tests/**/*.py', True),  # nested globs share a prefix
            ('src/a*', 'src/ab/*.py', True),             # prefix inside a name is still conservative
            ('*.json', 'src/*.py', True),                # an empty literal prefix overlaps every glob
            ('src/*.py', 'docs/*.md', False),            # disjoint directories
            ('src/app/*.ts', 'src/lib/*', False),        # disjoint sibling directories
            ('src/app.py', 'src/lib.py', False),         # distinct literals
            ('src/*.py', 'docs/a.py', False),            # glob and literal in different directories
        ]
        for a, b, expected in cases:
            with self.subTest(a=a, b=b):
                self.assertIs(schedule.patterns_overlap(a, b), expected)
                self.assertIs(schedule.patterns_overlap(b, a), expected)


class ScheduleTests(unittest.TestCase):
    def test_edges_and_conflict_graph(self) -> None:
        plan = parse(SCHEDULE_PLAN)
        self.assertEqual(schedule.conflict_edges(plan), EDGES)
        self.assertEqual(schedule.conflicts(plan), {
            'a': {'c'}, 'b': {'d', 'f'}, 'c': {'a', 'd'}, 'd': {'b', 'c'}, 'e': {'f'}, 'f': {'b', 'e'}})

    def test_merge_json_paths_leave_the_graph(self) -> None:
        without = parse(SCHEDULE_PLAN.replace('Merge json: ["messages/*.json"]\n', ''))
        edges = schedule.conflict_edges(without)
        self.assertEqual(edges[0], {'groups': ['a', 'b'], 'after': False, 'paths': [['messages/en.json', 'messages/en.json']]})
        self.assertEqual(edges[1:], EDGES)
        self.assertEqual(schedule.rounds(without), [['a', 'e'], ['b', 'c'], ['d', 'f']])

    def test_after_edges_alone_serialize_disjoint_groups(self) -> None:
        text = parallel_plan(group('x', ['x.py']), group('y', ['y.py']), group('z', ['z.py'], after=['x']))
        plan = parse(text)
        self.assertEqual(schedule.conflicts(plan), {'x': {'z'}, 'y': set(), 'z': {'x'}})
        self.assertEqual(schedule.rounds(plan), [['x', 'y'], ['z']])

    def test_ready_and_rounds(self) -> None:
        plan = parse(SCHEDULE_PLAN)
        self.assertEqual(schedule.rounds(plan), ROUNDS)
        self.assertEqual(schedule.ready(plan, set(), set()), ['a', 'b', 'e'])
        self.assertEqual(schedule.ready(plan, {'a'}, {'b'}), ['c', 'e'])
        self.assertEqual(schedule.ready(plan, {'a', 'b'}, {'e'}), ['c'])
        self.assertEqual(schedule.ready(plan, {'a', 'b', 'c', 'e'}, set()), ['d', 'f'])
        self.assertEqual(schedule.ready(plan, set(ROUNDS[0] + ROUNDS[1] + ROUNDS[2]), set()), [])

    def test_completed_groups_leave_the_schedule(self) -> None:
        done = SCHEDULE_PLAN.replace('- [ ] Group a\n', '- [x] Group a\n  - Outcome: ' + 'a' * 40
                                     + '\n  - Evidence: {"argv": ["true"], "exit_code": 0}\n')
        done = done.replace('  - [ ] Child a/1\n', '  - [x] Child a/1\n    - Outcome: no-change\n')
        plan = parse(done)
        self.assertTrue(plan.groups[0].completed)
        self.assertNotIn('a', schedule.conflicts(plan))
        self.assertEqual(schedule.rounds(plan), [['b', 'c', 'e'], ['d', 'f']])

    def test_suggested_parallel(self) -> None:
        cases = [
            ([['a', 'b', 'c']], 16, 3),   # the widest round bounds it
            ([['a', 'b', 'c']], 4, 2),    # half the CPUs bound it
            ([['a', 'b', 'c']], 1, 1),    # one CPU still allows one lane
            ([['a'], ['b']], 16, 1),      # one group per round: stay sequential
            ([], 16, 1),                  # nothing pending
            ([[str(i) for i in range(12)]], 64, 8),  # the grammar's maximum
        ]
        for layers, cpus, expected in cases:
            with self.subTest(layers=layers, cpus=cpus):
                self.assertEqual(schedule.suggested_parallel(layers, cpus), expected)
        report = schedule.schedule(parse(SCHEDULE_PLAN), cpus=4)
        self.assertEqual((report['widest_round'], report['cpu_count'], report['suggested_parallel']), (3, 4, 2))
        self.assertGreaterEqual(schedule.cpu_count(), 1)

    def test_hot_paths(self) -> None:
        self.assertEqual(schedule.hot_paths(parse(SCHEDULE_PLAN)), {
            'conflicting': [{'pattern': 'CHANGELOG.md', 'count': 2, 'groups': ['c', 'd']}],
            'merge_json': [{'pattern': 'messages/en.json', 'count': 2, 'groups': ['a', 'b']}],
        })


class ParallelValidateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.environment = patch.dict(os.environ, {'XDG_STATE_HOME': str(self.root / 'state')})
        self.environment.start()
        self.repository = self.root / 'repo'
        self.repository.mkdir()
        run_git('init', '--quiet', cwd=self.repository)

    def tearDown(self) -> None:
        self.environment.stop()
        self.temp_dir.cleanup()

    def validate(self, text: str) -> subprocess.CompletedProcess[str]:
        path = self.repository / '_plans' / 'example.md'
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding='utf-8')
        return subprocess.run([sys.executable, str(HELPER), 'validate', 'example', '--runtime'],
                              cwd=self.repository, capture_output=True, text=True)

    def test_validate_runtime_accepts_and_refuses_parallel_plans(self) -> None:
        accepted = self.validate(parallel_plan(*SIMPLE, header='Parallel: 2\nMerge json: ["m/*.json"]\n'))
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(json.loads(accepted.stdout.splitlines()[-1])['groups']['pending'], 2)
        refusals = {
            parallel_plan(group('alpha', ['a.py'], after=['beta']), group('beta', ['b.py'])): 'later or the same group',
            parallel_plan(*SIMPLE, header='Lane links: [".venv"]\n'): 'requires Parallel',
            parallel_plan('- [ ] Flat\n  - Task: flat\n  - Commit: add flat\n  - Paths: ["a.py"]\n'
                          '  - Verify: ["true"]\n  - Done when: holds.\n'): 'requires a squash plan',
        }
        for text, message in refusals.items():
            with self.subTest(message=message):
                result = self.validate(text)
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, result.stderr)


    def test_schedule_command_and_validate_summary(self) -> None:
        result = self.validate(SCHEDULE_PLAN)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('parallel schedule: Parallel 2, 6 pending groups in 3 rounds (widest 3), 5 conflict edges',
                      result.stderr)
        output = subprocess.run([sys.executable, str(HELPER), 'schedule', 'example'],
                                cwd=self.repository, capture_output=True, text=True)
        self.assertEqual(output.returncode, 0, output.stderr)
        report = json.loads(output.stdout)
        self.assertEqual(report['parallel'], 2)
        self.assertEqual(report['rounds'], ROUNDS)
        self.assertEqual(report['edges'], EDGES)
        self.assertEqual(report['hot_paths']['merge_json'][0]['pattern'], 'messages/en.json')
        self.assertEqual(report['widest_round'], 3)
        self.assertIn(report['suggested_parallel'], range(1, 4))
        self.assertIn(f"suggested Parallel {report['suggested_parallel']}", result.stderr)

    def test_sequential_validate_prints_no_schedule(self) -> None:
        result = self.validate(squash_plan())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('parallel schedule', result.stderr)


if __name__ == '__main__':
    unittest.main()
