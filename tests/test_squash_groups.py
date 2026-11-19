"""Squash groups: unverified WIP children, one hooked and verified commit per group."""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_plan_file import run_git
from tests.test_workflow import SCRIPTS, WorkflowTests, working_directory

sys.path.insert(0, str(SCRIPTS))
import completion
import plan_file
import workflow
from plan_file import PlanFileError
from state_io import StateError

VERIFY = json.dumps([sys.executable, '-c', 'print(123)'])


def group_block(group: int, *, children: int = 2, body: bool = False) -> str:
    text = (f'- [ ] Group {group}\n  - Group: group-{group}\n  - Commit: implement group {group}\n'
            + (f'  - Body: group {group} needs one reviewable change.\n' if body else '')
            + f'  - Verify: {VERIFY}\n  - Done when: child results work together.\n')
    for child in range(1, children + 1):
        text += (f'  - [ ] Child {group}/{child}\n    - Task: child-{group}-{child}\n'
                 '    - Paths: ["*.txt"]\n    - Done when: child acceptance holds.\n')
    return text


def squash_plan(*, groups: int = 2, children: int = 2, body: bool = False) -> str:
    text = '# TODO: squash fixture\n\n## Context and decisions\n\nUse plain text files.\n\n'
    return text + ''.join(group_block(group, children=children, body=body) for group in range(1, groups + 1))


def child(n: int) -> str:
    return (f'  - [ ] Child 1/{n}\n    - Task: child-1-{n}\n    - Paths: ["*.txt"]\n'
            '    - Done when: child acceptance holds.\n')


class SquashGrammarTests(unittest.TestCase):
    def parse(self, text: str, *, runtime: bool = True) -> plan_file.Plan:
        return plan_file.parse_plan(text, is_faur=False, runtime=runtime)

    def test_children_need_only_task_and_paths(self) -> None:
        plan = self.parse(squash_plan())
        self.assertTrue(plan.squash)
        self.assertEqual(plan.groups[0].commit, 'implement group 1')
        self.assertEqual(plan.tasks[0].verify, [])
        self.assertTrue(plan_file.commit_message(plan.tasks[0]).startswith('wip(child-1-1):'))
        self.assertIsNone(plan_file.message_error(plan.tasks[0], org=True))
        missing = squash_plan().replace('    - Paths: ["*.txt"]\n', '', 1)
        with self.assertRaisesRegex(PlanFileError, 'missing executable fields: Paths'):
            self.parse(missing)

    def test_children_refuse_commit_body_and_verify(self) -> None:
        for extra in ('    - Commit: own commit\n', f'    - Verify: {VERIFY}\n'):
            text = squash_plan().replace('    - Paths: ["*.txt"]\n', '    - Paths: ["*.txt"]\n' + extra, 1)
            with self.assertRaisesRegex(PlanFileError, 'must not carry Commit, Body, or Verify'):
                self.parse(text)

    def test_mixed_squash_and_per_child_groups_are_refused(self) -> None:
        text = squash_plan().replace('  - Commit: implement group 2\n', '', 1)
        with self.assertRaisesRegex(PlanFileError, 'every group or no group'):
            self.parse(text, runtime=False)

    def test_group_outcome_rules(self) -> None:
        text = squash_plan().replace('  - Group: group-1\n', '  - Group: group-1\n  - Outcome: no-change\n', 1)
        with self.assertRaisesRegex(PlanFileError, 'Outcome exactly when completed'):
            self.parse(text)
        done = squash_plan()
        for n in (1, 2):
            done = done.replace(f'  - [ ] Child 1/{n}\n', f'  - [x] Child 1/{n}\n    - Outcome: {"a" * 40}\n')
        plan = self.parse(done)
        evidence = [{'argv': json.loads(VERIFY), 'exit_code': 0}]
        self.assertIn('  - Outcome: no-change\n', plan_file.mark_group_complete(plan, 'group-1', evidence, outcome='no-change'))
        with self.assertRaisesRegex(PlanFileError, 'requires its Outcome'):
            plan_file.mark_group_complete(plan, 'group-1', evidence)

    def test_mostly_single_child_groups_warn(self) -> None:
        self.assertIsNone(plan_file.squash_size_warning(self.parse(squash_plan())))
        warning = plan_file.squash_size_warning(self.parse(squash_plan(groups=3, children=1)))
        self.assertIn('3 of 3 squash groups have one child', warning)

    def test_group_body_and_org_message_policy(self) -> None:
        plan = self.parse(squash_plan(body=True))
        self.assertEqual(plan_file.group_message(plan.groups[0]),
                         'implement group 1\n\ngroup 1 needs one reviewable change.')
        org = squash_plan(body=True).replace('implement group', 'fix(core): implement group')
        self.assertIsNone(plan_file.group_message_error(self.parse(org).groups[0], org=True))
        self.assertIn('faur org', plan_file.group_message_error(plan.groups[0], org=True))


class SquashExecutionTests(unittest.TestCase):
    setUp = WorkflowTests.setUp
    tearDown = WorkflowTests.tearDown

    def assign(self, text: str | None = None, group: str = 'group-1') -> str:
        if text is not None:
            self.plan.write_text(text)
            workflow.start('example', runner=['unused'])
        return workflow.group_begin('example', group).active_group.assignment

    def children(self, group: str, token: str, *, changed: bool = True, count: int = 2) -> None:
        for n in range(1, count + 1):
            workflow.begin('example', group_id=group, assignment=token)
            if changed:
                (self.repo / f'{group}-{n}.txt').write_text(f'{group}/{n}\n')
            completion.complete('example', group_id=group, assignment=token)

    def checkpoint(self, group: str, token: str) -> workflow.Execution:
        workflow.group_release('example', group, token)
        return workflow.group_complete('example', group, token, accepted=True)

    def head(self) -> str:
        return workflow.git_output(self.repo, 'rev-parse', 'HEAD')

    def subjects(self) -> list[str]:
        return workflow.git_output(self.repo, 'log', '--format=%s').splitlines()

    def hook(self, script: str) -> None:
        hooks = Path(workflow.git_output(self.repo, 'rev-parse', '--git-path', 'hooks'))
        hook = (self.repo / hooks / 'pre-commit') if not hooks.is_absolute() else hooks / 'pre-commit'
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text('#!/bin/sh\n' + script)
        hook.chmod(0o755)

    def test_each_group_becomes_one_commit_and_audits(self) -> None:
        with working_directory(self.repo):
            base = self.head()
            token = self.assign(squash_plan())
            self.children('group-1', token)
            self.assertEqual(self.subjects()[:2], ['wip(child-1-2): squashed at group completion',
                                                   'wip(child-1-1): squashed at group completion'])
            state = self.checkpoint('group-1', token)
            record = state.group_records[0]
            self.assertEqual(self.subjects()[0], 'implement group 1')
            self.assertEqual(workflow.git_output(self.repo, 'rev-parse', 'HEAD^'), base)
            self.assertEqual(record['commit'], self.head())
            self.assertEqual(record['tree'], workflow.git_output(self.repo, 'rev-parse', 'HEAD^{tree}'))
            plan = workflow.read_plan(self.plan, workflow.git_context())
            self.assertEqual(plan.groups[0].outcome, self.head())
            self.assertEqual(plan.tasks[0].evidence, [])
            second = self.assign(group='group-2')
            self.children('group-2', second)
            self.checkpoint('group-2', second)
            self.assertEqual(self.subjects(), ['implement group 2', 'implement group 1', 'create fixture'])
            audited = completion.audit('example')
            self.assertEqual(audited.group_protocol, 2)
            self.assertIn(self.head()[:7], completion.report('example', markdown=True))
            run_git('commit', '-q', '--amend', '-m', 'implement group two', cwd=self.repo)
            with self.assertRaisesRegex(StateError, 'rewritten|unrecorded|no longer matches'):
                completion.audit('example')

    def test_hooks_run_only_on_the_squash_commit(self) -> None:
        log = self.root / 'hook.log'
        self.hook(f'echo run >> "{log}"\n[ -e "{self.root / "block"}" ] && exit 1\nexit 0\n')
        (self.root / 'block').write_text('')
        with working_directory(self.repo):
            token = self.assign(squash_plan())
            self.children('group-1', token)
            self.assertFalse(log.exists())
            wip = self.head()
            workflow.group_release('example', 'group-1', token)
            with self.assertRaisesRegex(StateError, 'squash commit refused; WIP commits restored'):
                workflow.group_complete('example', 'group-1', token, accepted=True)
            state = workflow.load(self.plan)
            self.assertEqual((state.active_group.phase, self.head()), ('released', wip))
            self.assertTrue(workflow.clean(self.repo))
            (self.root / 'block').unlink()
            workflow.group_complete('example', 'group-1', token, accepted=True)
            self.assertEqual(log.read_text().count('run'), 2)
            self.assertEqual(self.subjects()[0], 'implement group 1')

    def test_failed_squash_takes_a_fix_up_child(self) -> None:
        self.hook(f'[ -e "{self.root / "block"}" ] && exit 1\nexit 0\n')
        (self.root / 'block').write_text('')
        with working_directory(self.repo):
            token = self.assign(squash_plan())
            self.children('group-1', token)
            workflow.group_release('example', 'group-1', token)
            with self.assertRaisesRegex(StateError, 'refused'):
                workflow.group_complete('example', 'group-1', token, accepted=True)
            revision = self.root / 'revision.md'
            revision.write_text(self.plan.read_text().replace('- [ ] Group 2', child(3) + '- [ ] Group 2'))
            self.assertEqual(workflow.revise('example', revision).active_group.phase, 'assigned')
            (self.root / 'block').unlink()
            workflow.begin('example', group_id='group-1', assignment=token)
            (self.repo / 'fix.txt').write_text('fix\n')
            completion.complete('example', group_id='group-1', assignment=token)
            state = self.checkpoint('group-1', token)
            self.assertEqual(state.group_records[0]['task_ids'], ['child-1-1', 'child-1-2', 'child-1-3'])
            files = workflow.git_output(self.repo, 'show', '--name-only', '--format=', 'HEAD').splitlines()
            self.assertEqual(sorted(files), ['fix.txt', 'group-1-1.txt', 'group-1-2.txt'])

    def test_released_group_commit_can_be_revised(self) -> None:
        with working_directory(self.repo):
            token = self.assign(squash_plan())
            self.children('group-1', token)
            workflow.group_release('example', 'group-1', token)
            revision = self.root / 'revision.md'
            revision.write_text(self.plan.read_text().replace('Use plain text files.', 'Use UTF-8 files.'))
            with self.assertRaisesRegex(StateError, 'fix-up child'):
                workflow.revise('example', revision)
            revision.write_text(self.plan.read_text().replace('implement group 1', 'add both group one results'))
            self.assertEqual(workflow.revise('example', revision).active_group.phase, 'released')
            workflow.group_complete('example', 'group-1', token, accepted=True)
            self.assertEqual(self.subjects()[0], 'add both group one results')
            revision.write_text(self.plan.read_text().replace('  - Commit: implement group 2\n', ''))
            with self.assertRaisesRegex(PlanFileError, 'every group or no group'):
                workflow.revise('example', revision)

    def test_interrupted_squash_resumes_from_the_soft_reset(self) -> None:
        with working_directory(self.repo):
            base = self.head()
            token = self.assign(squash_plan())
            self.children('group-1', token)
            workflow.group_release('example', 'group-1', token)
            real_run = subprocess.run

            def crash(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                if argv[:2] == ['git', 'commit']:
                    raise OSError('interrupted squash commit')
                return real_run(argv, **kwargs)
            with patch('completion.subprocess.run', side_effect=crash):
                with self.assertRaisesRegex(OSError, 'interrupted'):
                    workflow.group_complete('example', 'group-1', token, accepted=True)
            self.assertEqual(workflow.load(self.plan).active_group.phase, 'squashing')
            self.assertEqual(self.head(), base)
            with self.assertRaisesRegex(StateError, 'transaction|drift|clean'):
                workflow.group_next('example')
            with patch('completion.verification', side_effect=AssertionError('must reuse journaled evidence')):
                state = workflow.group_complete('example', 'group-1', token, accepted=True)
            self.assertEqual(state.group_records[0]['commit'], self.head())
            self.assertEqual(workflow.git_output(self.repo, 'rev-parse', 'HEAD^'), base)

    def test_interruption_after_the_squash_commit_adopts_it(self) -> None:
        with working_directory(self.repo):
            token = self.assign(squash_plan())
            self.children('group-1', token)
            workflow.group_release('example', 'group-1', token)
            real_save = workflow.save

            def crash(path: Path, state: workflow.Execution) -> None:
                if state.active_group is not None and state.active_group.phase == 'checkpointing':
                    raise OSError('journal write interrupted')
                real_save(path, state)
            with patch('workflow.save', side_effect=crash):
                with self.assertRaisesRegex(OSError, 'interrupted'):
                    workflow.group_complete('example', 'group-1', token, accepted=True)
            squashed = self.head()
            self.assertEqual(workflow.load(self.plan).active_group.phase, 'squashing')
            state = workflow.group_complete('example', 'group-1', token, accepted=True)
            self.assertEqual((state.group_records[0]['commit'], self.head()), (squashed, squashed))

    def test_unchanged_group_records_no_change(self) -> None:
        with working_directory(self.repo):
            base = self.head()
            token = self.assign(squash_plan())
            self.children('group-1', token, changed=False)
            state = self.checkpoint('group-1', token)
            self.assertEqual(state.group_records[0]['commit'], 'no-change')
            self.assertEqual(self.head(), base)
            plan = workflow.read_plan(self.plan, workflow.git_context())
            self.assertEqual(plan.groups[0].outcome, 'no-change')
            second = self.assign(group='group-2')
            self.children('group-2', second)
            self.checkpoint('group-2', second)
            completion.audit('example')

    def test_revise_appends_a_trailing_group_after_the_last(self) -> None:
        revision = self.root / 'revision.md'

        def refused(text: str, message: str) -> None:
            revision.write_text(text)
            with self.assertRaisesRegex((StateError, PlanFileError), message):
                workflow.revise('example', revision)

        with working_directory(self.repo):
            token = self.assign(squash_plan())
            self.children('group-1', token)
            self.checkpoint('group-1', token)
            refused(self.plan.read_text().replace('- [ ] Group 2', group_block(3, children=1) + '- [ ] Group 2'),
                    'append groups after the last group')
            second = self.assign(group='group-2')
            self.children('group-2', second)
            self.checkpoint('group-2', second)
            completion.audit('example')
            text = self.plan.read_text()
            first, last = text.index('- [x] Group 1'), text.index('- [x] Group 2')
            fixup = group_block(3, children=1)
            refused(text[:first] + text[last:] + text[first:last] + fixup, 'stable task IDs and order')
            refused(text.replace('Group: group-2', 'Group: renamed') + fixup, 'append groups after the last group')
            refused(text[:last] + fixup, 'stable task IDs')
            refused(text + fixup.replace('  - Commit: implement group 3\n', ''), 'every group or no group')
            refused(text + fixup.replace('Group: group-3', 'Group: child-1-1'), 'duplicate')
            self.assertEqual(workflow.load(self.plan).plan_digest, workflow.read_plan(self.plan, workflow.git_context()).digest)
            revision.write_text(text + fixup)
            workflow.revise('example', revision)
            self.assertEqual(workflow.group_next('example')['group']['id'], 'group-3')
            with self.assertRaisesRegex(StateError, 'every task complete|every group checkpoint'):
                completion.audit('example')
            third = self.assign(group='group-3')
            self.children('group-3', third, count=1)
            self.checkpoint('group-3', third)
            self.assertEqual(self.subjects()[:3], ['implement group 3', 'implement group 2', 'implement group 1'])
            self.assertEqual([r['group_id'] for r in completion.audit('example').group_records],
                             ['group-1', 'group-2', 'group-3'])

    def test_org_repository_requires_group_body_before_begin(self) -> None:
        run_git('config', 'faur.org', 'true', cwd=self.repo)
        with working_directory(self.repo):
            self.plan.write_text(squash_plan().replace('implement group', 'fix(core): implement group'))
            workflow.start('example', runner=['unused'])
            with self.assertRaisesRegex(StateError, 'body explaining why'):
                workflow.group_begin('example', 'group-1')

    def test_completed_squash_children_are_not_adopted(self) -> None:
        with working_directory(self.repo):
            text = squash_plan().replace('  - [ ] Child 1/1\n', f'  - [x] Child 1/1\n    - Outcome: {self.head()}\n', 1)
            self.plan.write_text(text)
            with self.assertRaisesRegex(StateError, 'cannot be adopted'):
                workflow.start('example', runner=['unused'])


if __name__ == '__main__':
    unittest.main()
