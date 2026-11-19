"""Fake-adapter integration tests for preview orchestration from recorded plan identity."""
from __future__ import annotations

import fcntl
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_plan_file import RepositoryFixture, run_git
from tests.test_workflow import SCRIPTS, executable_plan, working_directory

import preview
import preview_protocol as pp
import workflow
from state_io import StateError

FAKE_ADAPTER = r'''
"""Disposable lifecycle adapter driven by FAKE_PREVIEW_* environment variables."""
import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path


def main(operation: str) -> None:
    parser = argparse.ArgumentParser()
    for name in ('--plan-slug', '--hostname', '--task-id', '--state-dir'):
        parser.add_argument(name, required=True)
    parser.add_argument('--json', action='store_true')
    if operation == 'logs':
        parser.add_argument('--lines', type=int, required=True)
        parser.add_argument('--follow', action='store_true')
    if operation == 'stop':
        parser.add_argument('--teardown', action='store_true')
    if operation == 'accept':
        parser.add_argument('--attempt', type=int, required=True)
        parser.add_argument('--output-dir', required=True)
    parser.add_argument('rest', nargs='*')
    args = parser.parse_args()
    state = Path(args.state_dir)
    modes = set(filter(None, os.environ.get('FAKE_PREVIEW_MODE', '').split(',')))
    with (state / 'calls.jsonl').open('a') as stream:
        stream.write(json.dumps({'operation': operation, 'argv': sys.argv[1:]}) + '\n')
    port = int(os.environ.get('FAKE_PREVIEW_PORT', '8080'))
    services = [{'name': 'web', 'url': f'http://{args.hostname}:{port}/', 'port': port}]

    def respond(*, success=True, status='running', ready=True, services=services, detail='ok', details=None, code=0):
        envelope = {'schema_version': 1, 'operation': operation, 'success': success, 'plan_slug': args.plan_slug,
                    'task_id': args.task_id, 'worktree': str(Path.cwd().resolve()), 'runtime_id': os.environ['WORKTREE_RUNTIME_ID'],
                    'status': status, 'readiness': {'ready': ready, 'detail': detail}, 'services': services, 'details': details or {}}
        if os.environ.get('FAKE_PREVIEW_PAIRING'):
            envelope['pairing'] = {'group': os.environ['FAKE_PREVIEW_PAIRING']}
        print(json.dumps(envelope))
        sys.exit(code)

    def launch() -> None:
        (state / 'resource').write_text('owned')
        if operation in modes and 'crash' in modes:
            sys.stderr.write('boom password=hunter2\n')
            sys.exit(1)
        if 'garbage' in modes:
            print('not json')
            sys.exit(1)
        if 'not-ready' in modes:
            respond(status='starting', ready=False, detail='warming up')
        if not (state / 'data').exists():
            (state / 'data').write_text('fresh')
        (state / 'running').write_text('1')
        source = Path('app.txt').read_text() if Path('app.txt').exists() else None
        respond(details={'source': source, 'start_args': args.rest, 'db_password': 'secret', 'data': (state / 'data').read_text()})

    if operation == 'start':
        launch()
    if operation == 'status':
        running = (state / 'running').exists()
        respond(status='running' if running else 'stopped', ready=running, services=services if running else [])
    if operation == 'logs':
        print('\n'.join(f'line {n}' for n in range(args.lines * 2)))
        sys.exit(0)
    if operation == 'stop':
        if 'stop-fail' in modes:
            sys.stderr.write('cannot stop\n')
            respond(success=False, status='running', detail='still busy', code=1)
        (state / 'running').unlink(missing_ok=True)
        if args.teardown:
            for name in ('resource', 'data'):
                (state / name).unlink(missing_ok=True)
        respond(status='absent' if args.teardown else 'stopped', ready=False, services=[])
    if operation == 'reset':
        for name in ('running', 'data'):
            (state / name).unlink(missing_ok=True)
        launch()
    if operation == 'accept':
        # FAKE_PREVIEW_ACCEPT: pass | fail | error | hang | crash | lie (passed with exit 1) | escape (report outside)
        mode = os.environ.get('FAKE_PREVIEW_ACCEPT', 'pass')
        out = Path(args.output_dir)
        (state / 'accept-started').write_text(str(os.getpid()))
        sys.stderr.write(f'attempt {args.attempt} token=hunter2\n')
        if mode == 'hang':
            time.sleep(600)
        if mode == 'crash':
            sys.stderr.write('suite runner died\n')
            sys.stderr.flush()
            os._exit(3)
        report = out / 'report.json'
        report.write_text(json.dumps({'mode': mode, 'running': (state / 'running').exists()}))
        status = {'fail': 'failed', 'error': 'error'}.get(mode, 'passed')
        failures = [{'title': 'checkout total password=hunter2', 'location': 'specs/checkout:12'}] if status == 'failed' else []
        envelope = {'schema_version': 1, 'operation': 'accept', 'success': status == 'passed', 'plan_slug': args.plan_slug,
                    'task_id': args.task_id, 'worktree': str(Path.cwd().resolve()), 'runtime_id': os.environ['WORKTREE_RUNTIME_ID'],
                    'status': status, 'summary': {'passed': 4, 'failed': len(failures), 'flaky': 0, 'skipped': 1},
                    'failures': failures, 'report': {'path': '/tmp/elsewhere.json' if mode == 'escape' else str(report)},
                    'details': {'attempt': args.attempt, 'source': Path('app.txt').read_text() if Path('app.txt').exists() else None,
                                'api_token': 'secret', 'error': 'browser pool unavailable' if status == 'error' else None}}
        print(json.dumps(envelope))
        sys.exit(1 if mode == 'lie' else 2 if status == 'error' else 0)
'''

PROTOCOL = {'schema_version': 1, 'adapter': 'fake', 'start_arguments': [{'name': '--seed', 'value': True}]}
ACCEPT_PROTOCOL = {**PROTOCOL, 'acceptance': {'timeout_seconds': 60}}


def install_tools(root: Path, protocol: dict[str, object] | None = None) -> None:
    tools = root / pp.TOOLS_DIR
    tools.mkdir(exist_ok=True)
    (tools / 'fake_adapter.py').write_text(FAKE_ADAPTER)
    (tools / pp.PROTOCOL_FILE).write_text(json.dumps(protocol or PROTOCOL))
    for operation in (*pp.LIFECYCLE, pp.ACCEPT):
        tool = tools / operation
        tool.write_text(f'#!{sys.executable}\nimport os, sys\nsys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\nimport fake_adapter\nfake_adapter.main({operation!r})\n')
        tool.chmod(0o755)


def calls(state_dir: Path, operation: str | None = None) -> list[dict[str, object]]:
    path = state_dir / 'calls.jsonl'
    entries = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return [e for e in entries if operation is None or e['operation'] == operation]


def plain_repository(root: Path, *, count: int = 1, protocol: dict[str, object] | None = None) -> Path:
    repo = RepositoryFixture(root).plain()
    run_git('config', 'user.name', 'Preview Tests', cwd=repo)
    run_git('config', 'user.email', 'test@example.invalid', cwd=repo)
    (repo / '.gitignore').write_text('_plans/\n__pycache__/\n')
    (repo / 'app.txt').write_text('committed\n')
    install_tools(repo, protocol)
    run_git('add', '.', cwd=repo)
    run_git('commit', '-qm', 'create fixture', cwd=repo)
    (repo / '_plans').mkdir()
    (repo / '_plans/example.md').write_text(executable_plan(count=count))
    return repo


class PreviewTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.environment = patch.dict(os.environ, {'XDG_STATE_HOME': str(self.root / 'state'), 'FAKE_PREVIEW_MODE': '', 'FAKE_PREVIEW_ACCEPT': 'pass'})
        self.environment.start()

    def tearDown(self) -> None:
        self.environment.stop()
        self.temporary.cleanup()

    def mode(self, value: str) -> None:
        os.environ['FAKE_PREVIEW_MODE'] = value

    def accept_mode(self, value: str) -> None:
        os.environ['FAKE_PREVIEW_ACCEPT'] = value


class PureRuleTests(unittest.TestCase):
    def test_slug_resolution(self) -> None:
        self.assertEqual(preview.resolve_run_slug('example', []), 'example')
        self.assertEqual(preview.resolve_run_slug('feature/Login', []), 'feature/Login')
        self.assertIsNone(preview.resolve_run_slug(None, []))
        self.assertEqual(preview.resolve_run_slug(None, ['example']), 'example')
        self.assertEqual(preview.resolve_run_slug('example', ['example', 'example']), 'example')
        for run_slug, execute, message in ((None, ['a', 'b'], 'multiple'), ('a', ['b'], 'conflicts'), ('-x', [], 'invalid'),
                                           ('a b', [], 'invalid'), ('x.md', [], 'invalid'), (None, ['Bad'], 'invalid'),
                                           (None, ['x.md'], 'invalid')):
            with self.subTest(run=run_slug, execute=execute), self.assertRaisesRegex(StateError, message):
                preview.resolve_run_slug(run_slug, execute)

    def test_host_label(self) -> None:
        self.assertEqual(preview.host_label('example-2'), 'example-2')
        self.assertEqual(preview.host_label('feature/Login_Page'), 'feature-login-page')
        self.assertEqual(preview.host_label('123-fix'), 'b-123-fix')
        long = preview.host_label('x' * 100)
        self.assertLessEqual(len(long), 63)
        self.assertRegex(long, pp.SLUG_RE)
        self.assertNotEqual(long, preview.host_label('x' * 101))
        with self.assertRaisesRegex(StateError, 'cannot derive'):
            preview.host_label('///')

    def test_plain_task_id_is_stable(self) -> None:
        self.assertEqual(preview.plain_task_id('/c', '/w'), preview.plain_task_id('/c', '/w'))
        self.assertNotEqual(preview.plain_task_id('/c', '/w'), preview.plain_task_id('/c', '/x'))
        self.assertRegex(preview.plain_task_id('/c', '/w'), pp.TASK_ID_RE)


class PlainPreviewTests(PreviewTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = plain_repository(self.root)
        self.plan = self.repo / '_plans/example.md'

    def start_execution(self) -> None:
        with working_directory(self.repo):
            workflow.start('example', runner=['unused'])

    @property
    def state_dir(self) -> Path:
        return self.repo / '.worktree-runs/example/state'

    def test_unexecuted_plan_without_worktree_is_refused(self) -> None:
        with working_directory(self.repo), self.assertRaisesRegex(StateError, 'execute: example first'):
            preview.run('example', [], [])
        self.assertFalse((self.repo / '.worktree-runs').exists())
        self.assertEqual(len(preview.listed_worktrees(self.repo)), 1)

    def test_impromptu_worktree_branch_and_current_worktree(self) -> None:
        impromptu = self.root / 'impromptu'
        run_git('worktree', 'add', '-qb', 'feature/Quick', str(impromptu), cwd=self.repo)
        (impromptu / 'app.txt').write_text('impromptu edit\n')
        with working_directory(self.repo):
            result = preview.run('feature/Quick', [], [])
            self.assertEqual((result['source'], result['hostname'], result['worktree']), ('worktree', 'feature-quick.localhost', str(impromptu)))
            self.assertEqual(result['details']['source'], 'impromptu edit\n')
            self.assertTrue(result['task_id'].startswith('plain-'))
            self.assertEqual(preview.status_runtime(preview.resolve_target('feature/Quick'), timeout=30)['status'], 'running')
        self.assertTrue((impromptu / '.worktree-runs/feature-quick/runtime.json').is_file())
        self.assertEqual(workflow.git_output(impromptu, 'status', '--porcelain'), 'M app.txt')
        with working_directory(impromptu / pp.TOOLS_DIR):
            again = preview.run(None, [], [])
        self.assertEqual((again['note'], again['runtime_id']), ('reused running preview', result['runtime_id']))
        branch = workflow.git_output(self.repo, 'symbolic-ref', '--short', 'HEAD')
        with working_directory(self.repo):
            current = preview.run(None, [], [])
        self.assertEqual((current['worktree'], current['plan_slug']), (str(self.repo), preview.host_label(branch)))

    def test_unexecuted_plan_previews_matching_worktree(self) -> None:
        run_git('worktree', 'add', '-qb', 'example', str(self.root / 'example-wt'), cwd=self.repo)
        with working_directory(self.repo):
            result = preview.run('example', [], [])
        self.assertEqual((result['source'], result['worktree']), ('worktree', str(self.root / 'example-wt')))

    def test_plain_branch_without_worktree_is_not_created(self) -> None:
        run_git('branch', 'lonely', cwd=self.repo)
        with working_directory(self.repo):
            with self.assertRaisesRegex(StateError, 'git worktree add <path> lonely'):
                preview.run('lonely', [], [])
            with self.assertRaisesRegex(StateError, 'no executed plan, worktree, or local/origin branch'):
                preview.run('missing', [], [])
        self.assertEqual(len(preview.listed_worktrees(self.repo)), 1)

    def test_standalone_run_preserves_dirty_source_and_plan(self) -> None:
        self.start_execution()
        (self.repo / 'app.txt').write_text('uncommitted edit\n')
        head = workflow.git_output(self.repo, 'rev-parse', 'HEAD')
        plan = self.plan.read_text()
        with working_directory(self.repo):
            result = preview.run('example', [], [])
        self.assertEqual(result['hostname'], 'example.localhost')
        self.assertEqual(result['services'], [{'name': 'web', 'url': 'http://example.localhost:8080/', 'port': 8080}])
        self.assertEqual(result['details']['source'], 'uncommitted edit\n')
        self.assertEqual(result['details']['db_password'], '<redacted>')
        self.assertEqual((self.repo / 'app.txt').read_text(), 'uncommitted edit\n')
        self.assertEqual(workflow.git_output(self.repo, 'rev-parse', 'HEAD'), head)
        self.assertEqual(self.plan.read_text(), plan)
        self.assertEqual(workflow.git_output(self.repo, 'status', '--porcelain'), 'M app.txt')
        argv = calls(self.state_dir, 'start')[0]['argv']
        self.assertEqual(argv[:8], ['--plan-slug', 'example', '--hostname', 'example.localhost', '--task-id', result['task_id'], '--state-dir', str(self.state_dir)])

    def test_restart_reuse_stop_reset_and_teardown(self) -> None:
        self.start_execution()
        registry = self.root / 'state/coding-skill/preview-hostnames'
        with working_directory(self.repo):
            first = preview.run('example', [], [])
            again = preview.run('example', [], [])
            self.assertEqual(again['note'], 'reused running preview')
            self.assertEqual(len(calls(self.state_dir, 'start')), 1)
            (self.state_dir / 'data').write_text('user data')
            stopped = preview.stop_runtime(preview.resolve_target('example'), teardown=False, timeout=30)
            self.assertEqual((stopped['phase'], stopped['status']), ('stopped', 'stopped'))
            self.assertEqual(preview.status_runtime(preview.resolve_target('example'), timeout=30)['status'], 'stopped')
            restarted = preview.run('example', [], [])
            self.assertEqual(restarted['details']['data'], 'user data')
            self.assertEqual(restarted['runtime_id'], first['runtime_id'])
            reset = preview.reset_runtime(preview.resolve_target('example'), None, timeout=30)
            self.assertEqual((reset['phase'], reset['details']['data']), ('running', 'fresh'))
            self.assertTrue((registry / 'example.localhost.json').exists())
            torn = preview.stop_runtime(preview.resolve_target('example'), teardown=True, timeout=30)
            self.assertEqual(torn['phase'], 'torn-down')
            self.assertFalse((self.state_dir / 'resource').exists())
            self.assertFalse((registry / 'example.localhost.json').exists())
            count = len(calls(self.state_dir))
            noop = preview.stop_runtime(preview.resolve_target('example'), teardown=True, timeout=30)
            self.assertEqual(noop['note'], 'no owned preview resources')
            self.assertEqual(len(calls(self.state_dir)), count)
            self.assertEqual(preview.run('example', [], [])['phase'], 'running')
        self.assertEqual(workflow.git_output(self.repo, 'status', '--porcelain'), '')

    def test_argument_forwarding_and_validation(self) -> None:
        self.start_execution()
        with working_directory(self.repo):
            with self.assertRaisesRegex(StateError, 'unsupported start argument'):
                preview.run('example', [], ['--bogus'])
            self.assertEqual(calls(self.state_dir), [])
            result = preview.run('example', [], ['--seed', 'a b; echo pwned'])
            self.assertEqual(result['details']['start_args'], ['--seed', 'a b; echo pwned'])
            with self.assertRaisesRegex(StateError, 'already running with start options'):
                preview.run('example', [], [])

    def test_readiness_failure_and_interrupted_startup_retain_records(self) -> None:
        self.start_execution()
        with working_directory(self.repo):
            self.mode('not-ready')
            with self.assertRaisesRegex(StateError, 'not ready'):
                preview.run('example', [], [])
            record = json.loads((self.repo / '.worktree-runs/example/runtime.json').read_text())
            self.assertEqual(record['phase'], 'failed')
            self.assertTrue((self.state_dir / 'resource').exists())
            self.mode('start,crash')
            with self.assertRaisesRegex(StateError, 'without a valid JSON envelope') as caught:
                preview.run('example', [], [])
            self.assertNotIn('hunter2', str(caught.exception))
            self.mode('')
            real_invoke = preview.invoke
            def interrupted(target: preview.Target, operation: str, *extra: str, **kwargs: object) -> preview.Invocation:
                raise KeyboardInterrupt
            with patch('preview.invoke', side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
                preview.run('example', [], [])
            self.assertEqual(json.loads((self.repo / '.worktree-runs/example/runtime.json').read_text())['phase'], 'starting')
            self.assertFalse((self.repo / '.worktree-runs/example/runtime.lock').exists())
            self.assertIs(preview.invoke, real_invoke)
            self.assertEqual(preview.run('example', [], [])['phase'], 'running')

    def test_failed_stop_blocks_start_until_recovered(self) -> None:
        self.start_execution()
        with working_directory(self.repo):
            preview.run('example', [], [])
            self.mode('stop-fail')
            with self.assertRaisesRegex(StateError, 'teardown failed'):
                preview.stop_runtime(preview.resolve_target('example'), teardown=True, timeout=30)
            self.mode('')
            with self.assertRaisesRegex(StateError, 'interrupted tearing-down'):
                preview.run('example', [], [])
            with self.assertRaisesRegex(StateError, 'interrupted teardown'):
                preview.stop_runtime(preview.resolve_target('example'), teardown=False, timeout=30)
            self.assertEqual(preview.stop_runtime(preview.resolve_target('example'), teardown=True, timeout=30)['phase'], 'torn-down')

    def test_missing_tools_and_unsupported_repository(self) -> None:
        self.start_execution()
        with working_directory(self.repo):
            (self.repo / pp.TOOLS_DIR / 'logs').unlink()
            with self.assertRaisesRegex(StateError, 'worktree-tools/logs'):
                preview.run('example', [], [])
            run_git('checkout', '--', '.', cwd=self.repo)
            (self.repo / pp.TOOLS_DIR / pp.PROTOCOL_FILE).write_text(json.dumps({**PROTOCOL, 'schema_version': 2}))
            with self.assertRaisesRegex(StateError, 'incompatible'):
                preview.run('example', [], [])

    def test_independent_repository_cannot_share_hostname(self) -> None:
        self.start_execution()
        (self.root / 'second').mkdir()
        other = plain_repository(self.root / 'second')
        with working_directory(other):
            workflow.start('example', runner=['unused'])
        with working_directory(self.repo):
            preview.run('example', [], [])
        with working_directory(other), self.assertRaisesRegex(StateError, 'independent runtime'):
            preview.run('example', [], [])
        self.assertEqual(calls(other / '.worktree-runs/example/state'), [])

    def test_combined_execute_run_waits_for_audit_and_discharges_once(self) -> None:
        from completion import complete, report
        with working_directory(self.repo):
            intent = preview.record_intent(preview.resolve_run_slug(None, ['example']), ['--seed', 'x'])
            self.assertEqual(intent['phase'], 'pending')
            self.assertEqual(preview.record_intent('example', [])['start_args'], ['--seed', 'x'])
            with self.assertRaisesRegex(StateError, 'different start options'):
                preview.record_intent('example', ['--seed', 'y'])
            workflow.start('example', runner=['unused'])
            workflow.begin('example')
            with self.assertRaises(StateError):
                preview.run(None, ['example'], [])
            self.assertEqual(calls(self.state_dir), [])
            (self.repo / 'change.txt').write_text('task\n')
            complete('example')
            self.assertEqual(json.loads(report('example'))['run_intent'], 'pending')
            result = preview.run(None, ['example'], [])
            self.assertEqual((result['intent'], result['details']['start_args']), ('discharged', ['--seed', 'x']))
            retried = preview.run(None, ['example'], [])
            self.assertEqual(retried['note'], 'reused running preview')
            self.assertEqual(len(calls(self.state_dir, 'start')), 1)
            self.assertIn('Run intent: discharged', report('example', markdown=True))
            from completion import audit
            audit('example')

    def test_cli_forwards_arguments_and_bounds_logs(self) -> None:
        self.start_execution()
        script = [sys.executable, str(SCRIPTS / 'preview.py')]
        env = {**os.environ, 'PYTHONPATH': ''}
        result = subprocess.run([*script, 'run', 'example', '--', '--seed', 'cli value'], cwd=self.repo, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['details']['start_args'], ['--seed', 'cli value'])
        logs = subprocess.run([*script, 'logs', 'example', '--lines', '3'], cwd=self.repo, env=env, capture_output=True, text=True)
        self.assertEqual(logs.returncode, 0, logs.stderr)
        self.assertEqual(logs.stdout.splitlines(), ['line 3', 'line 4', 'line 5'])
        bad = subprocess.run([*script, 'status', 'example', '--', '--seed', 'x'], cwd=self.repo, env=env, capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2)
        self.assertIn('does not accept start options', bad.stderr)
        status = subprocess.run([*script, 'status', 'example'], cwd=self.repo, env=env, capture_output=True, text=True)
        self.assertEqual(json.loads(status.stdout)['status'], 'running')


class AcceptanceTests(PreviewTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = plain_repository(self.root, protocol=ACCEPT_PROTOCOL)
        self.runs = self.repo / '.worktree-runs/example'
        self.state_dir = self.runs / 'state'

    def execute(self, start_args: list[str] | None = None) -> None:
        """A completed, auditable execution whose combined run: intent is still pending."""
        from completion import complete
        with working_directory(self.repo):
            if start_args is not None:
                preview.record_intent('example', start_args)
            workflow.start('example', runner=['unused'])
            workflow.begin('example')
            (self.repo / 'change.txt').write_text('task\n')
            complete('example')

    def journal(self) -> dict[str, object]:
        return json.loads((self.runs / 'acceptance.json').read_text())

    def accept(self, *execute: str, name: str | None = 'example', **kwargs: object) -> tuple[dict[str, object], int]:
        with working_directory(self.repo):
            return preview.accept(None if execute else name, list(execute), **kwargs)  # type: ignore[arg-type]

    def test_not_declared_starts_nothing(self) -> None:
        for protocol in (PROTOCOL, None):
            with self.subTest(protocol=protocol):
                if protocol is None:
                    (self.repo / pp.TOOLS_DIR / pp.PROTOCOL_FILE).unlink()
                else:
                    (self.repo / pp.TOOLS_DIR / pp.PROTOCOL_FILE).write_text(json.dumps(protocol))
                with working_directory(self.repo):
                    result, code = preview.accept(None, [])
                self.assertEqual((result['acceptance'], code, result['attempt']), ('not-declared', 0, None))
                self.assertEqual(calls(self.state_dir), [])
                self.assertFalse((self.runs / 'acceptance.json').exists())

    def test_execute_mode_outcomes_cap_and_intent_discharge(self) -> None:
        self.execute(['--seed', 'x'])
        self.accept_mode('fail')
        failed, code = self.accept('example')
        self.assertEqual((failed['acceptance'], code, failed['attempt'], failed['preview_restarted']), ('failed', 1, 1, True))
        self.assertEqual(failed['failures'], [{'title': 'checkout total password=<redacted>', 'location': 'specs/checkout:12'}])
        self.assertEqual(failed['summary'], {'passed': 4, 'failed': 1, 'flaky': 0, 'skipped': 1})
        self.assertEqual(failed['details']['start_args'], ['--seed', 'x'])
        self.assertEqual(failed['services'], [{'name': 'web', 'url': 'http://example.localhost:8080/', 'port': 8080}])
        self.assertEqual(failed['adapter_details']['api_token'], '<redacted>')
        self.assertNotIn('intent', failed)
        output = Path(failed['output_dir'])
        self.assertEqual(output, self.runs / 'acceptance/attempt-1')
        self.assertEqual(failed['report'], str(output / 'report.json'))
        self.assertEqual(json.loads((output / 'report.json').read_text()), {'mode': 'fail', 'running': True})
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.runs / 'acceptance.json').stat().st_mode), 0o600)
        self.assertIn('attempt 1', (output / preview.STDERR_LOG).read_text())
        self.assertEqual(stat.S_IMODE((output / preview.STDERR_LOG).stat().st_mode), 0o600)
        argv = calls(self.state_dir, 'accept')[0]['argv']
        self.assertEqual(argv[-5:], ['--json', '--attempt', '1', '--output-dir', str(output)])
        self.assertEqual(json.loads((self.repo / '_plans/.state/example.run.json').read_text())['phase'], 'pending')
        self.accept_mode('error')
        errored, code = self.accept('example')
        self.assertEqual((errored['acceptance'], code, errored['attempt'], errored['preview_restarted']), ('error', 2, 2, False))
        self.assertIn('browser pool unavailable', errored['error'])
        self.assertEqual((len(calls(self.state_dir, 'start')), len(calls(self.state_dir, 'stop'))), (1, 0))
        self.accept_mode('pass')
        with self.assertRaisesRegex(StateError, 'only an explicit user request'):
            self.accept('example')
        self.assertEqual(len(calls(self.state_dir, 'accept')), 2)
        passed, code = self.accept('example', rerun=True)
        self.assertEqual((passed['acceptance'], code, passed['attempt'], passed['intent']), ('passed', 0, 3, 'discharged'))
        self.assertEqual(json.loads((self.repo / '_plans/.state/example.run.json').read_text())['phase'], 'discharged')
        self.assertEqual([(a['n'], a['status']) for a in self.journal()['attempts']], [(1, 'failed'), (2, 'error'), (3, 'passed')])
        standalone, code = self.accept()
        self.assertEqual((standalone['attempt'], code), (4, 0))
        with working_directory(self.repo):
            from completion import audit
            audit('example')
        self.assertEqual(workflow.git_output(self.repo, 'status', '--porcelain'), '')

    def test_moved_head_restarts_preview_and_dirty_tree_is_noted(self) -> None:
        self.execute()
        first, _ = self.accept()
        self.assertTrue(first['preview_restarted'])
        self.assertIsNone(first['note'])
        again, _ = self.accept()
        self.assertFalse(again['preview_restarted'])
        self.assertEqual(len(calls(self.state_dir, 'start')), 1)
        (self.repo / 'app.txt').write_text('fixed\n')
        run_git('commit', '-qam', 'fix app', cwd=self.repo)
        (self.state_dir / 'data').write_text('kept data')
        moved, _ = self.accept()
        self.assertTrue(moved['preview_restarted'])
        self.assertEqual(moved['adapter_details']['source'], 'fixed\n')
        self.assertEqual(moved['details']['data'], 'kept data')
        self.assertEqual([c['operation'] for c in calls(self.state_dir) if c['operation'] in {'start', 'stop'}], ['start', 'stop', 'start'])
        self.assertNotIn('--teardown', calls(self.state_dir, 'stop')[0]['argv'])
        self.assertEqual(self.journal()['preview_head'], workflow.git_output(self.repo, 'rev-parse', 'HEAD'))
        with working_directory(self.repo):
            preview.stop_runtime(preview.resolve_target('example'), teardown=False, timeout=30)
        stopped, _ = self.accept()
        self.assertFalse(stopped['preview_restarted'])
        self.assertEqual(stopped['status'], 'running')
        (self.repo / 'app.txt').write_text('dirty\n')
        dirty, _ = self.accept()
        self.assertIn('uncommitted changes', dirty['note'])
        self.assertEqual(dirty['adapter_details']['source'], 'dirty\n')

    def test_error_outcomes_are_journaled(self) -> None:
        self.execute()
        for mode, message in (('crash', 'without a valid envelope'), ('lie', 'exited 1 but reported passed'), ('escape', 'inside the output directory')):
            with self.subTest(mode=mode):
                self.accept_mode(mode)
                result, code = self.accept()
                self.assertEqual((result['acceptance'], code), ('error', 2))
                self.assertIn(message, result['error'])
                self.assertNotIn('hunter2', json.dumps(result))
        self.assertIn('suite runner died', self.journal()['attempts'][0]['error'])
        self.assertEqual([a['status'] for a in self.journal()['attempts']], ['error'] * 3)

    def test_hang_times_out_and_kills_the_adapter(self) -> None:
        self.execute()
        self.accept_mode('hang')
        started = time.monotonic()
        result, code = self.accept(timeout=1)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual((result['acceptance'], code, result['timeout_seconds']), ('error', 2, 1.0))
        self.assertIn('timed out after 1s', result['error'])
        pid = int((self.state_dir / 'accept-started').read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertEqual(self.journal()['attempts'][0]['status'], 'error')
        with self.assertRaisesRegex(StateError, 'positive'):
            self.accept(timeout=0)

    def test_runner_death_mid_run_is_recovered_as_interrupted(self) -> None:
        self.execute()
        script = [sys.executable, str(SCRIPTS / 'preview.py'), 'accept', 'example', '--timeout', '30']
        env = {**os.environ, 'PYTHONPATH': '', 'FAKE_PREVIEW_ACCEPT': 'hang'}
        runner = subprocess.Popen(script, cwd=self.repo, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        marker = self.state_dir / 'accept-started'
        deadline = time.monotonic() + 20
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(marker.exists(), 'fake accept never started')
        runner.kill()
        runner.wait()
        os.kill(int(marker.read_text()), signal.SIGKILL)
        self.assertEqual(self.journal()['attempts'][0]['status'], 'running')
        self.assertTrue((self.runs / 'acceptance.lock').exists())
        result, code = self.accept()
        self.assertEqual((result['acceptance'], code, result['attempt']), ('passed', 0, 1))
        self.assertIn('recovered interrupted attempt 1', result['note'])
        self.assertIn('attempt-1.interrupted-1', result['note'])
        self.assertTrue((self.runs / 'acceptance/attempt-1.interrupted-1' / preview.STDERR_LOG).exists())
        self.assertEqual([(a['n'], a['status']) for a in self.journal()['attempts']], [(1, 'interrupted'), (1, 'passed')])
        with working_directory(self.repo):
            result, code = preview.accept(None, ['example'])
        self.assertEqual((result['attempt'], code), (2, 0))

    def test_held_lock_and_corrupt_journal_are_refused(self) -> None:
        self.execute()
        self.accept()
        with (self.runs / 'acceptance.lock').open('a') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.assertRaisesRegex(StateError, 'in progress'):
                self.accept()
        journal = self.runs / 'acceptance.json'
        journal.write_text('{"corrupt": true}')
        with self.assertRaisesRegex(StateError, 'corrupt acceptance journal'):
            self.accept()
        self.assertEqual(journal.read_text(), '{"corrupt": true}')
        journal.unlink()
        journal.symlink_to(self.root / 'elsewhere.json')
        with self.assertRaisesRegex(StateError, 'symlinked acceptance journal'):
            self.accept()
        self.assertEqual(len(calls(self.state_dir, 'accept')), 1)

    def test_cli_exit_codes(self) -> None:
        self.execute()
        script = [sys.executable, str(SCRIPTS / 'preview.py'), 'accept']
        env = {**os.environ, 'PYTHONPATH': ''}
        for mode, code, outcome in (('fail', 1, 'failed'), ('error', 2, 'error'), ('pass', 0, 'passed')):
            with self.subTest(mode=mode):
                done = subprocess.run([*script, '--execute-slug', 'example', '--rerun'], cwd=self.repo, env={**env, 'FAKE_PREVIEW_ACCEPT': mode}, capture_output=True, text=True)
                self.assertEqual(done.returncode, code, done.stderr)
                self.assertEqual(json.loads(done.stdout)['acceptance'], outcome)
        refused = subprocess.run([*script, '--execute-slug', 'example'], cwd=self.repo, env=env, capture_output=True, text=True)
        self.assertEqual((refused.returncode, refused.stdout), (2, ''))
        self.assertIn('--rerun', refused.stderr)
        bad = subprocess.run([*script, 'example', '--', '--seed', 'x'], cwd=self.repo, env=env, capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2)


class FaurPreviewTests(PreviewTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.workspace, self.launch = RepositoryFixture(self.root).faur()
        run_git('config', 'user.name', 'Preview Tests', cwd=self.launch)
        run_git('config', 'user.email', 'test@example.invalid', cwd=self.launch)
        (self.launch / 'app.txt').write_text('committed\n')
        (self.launch / '.gitignore').write_text('__pycache__/\n')
        install_tools(self.launch)
        run_git('add', '.', cwd=self.launch)
        run_git('commit', '-qm', 'add preview tools', cwd=self.launch)
        (self.workspace / '_plans').mkdir()
        (self.workspace / '_plans/example.md').write_text(executable_plan(faur=True))
        self.task = self.workspace / 'example-2'
        run_git('worktree', 'add', '-qb', 'example-2', str(self.task), cwd=self.launch)
        common = str(self.workspace / '.bare')
        head = workflow.git_output(self.launch, 'rev-parse', 'HEAD')
        launch_tree = {'path': str(self.launch), 'branch': 'main', 'name': 'main', 'head': head}
        self.context = {'schema_version': 1, 'command': 'context', 'ok': True, 'workspace': {'common_dir': common}, 'worktree': launch_tree, 'task': {'status': 'none', 'record': None}}
        record = {'schema_version': 1, 'task_id': 'immutable-preview-id', 'workspace': {'common_dir': common}, 'requested_slug': 'example', 'phase': 'ready', 'launch': launch_tree, 'task': {'name': 'example-2', 'path': str(self.task), 'branch': 'example-2'}}
        worktree = {'name': 'example-2', 'path': str(self.task), 'branch': 'example-2', 'head': head}
        self.created = {'schema_version': 1, 'command': 'add', 'ok': True, 'dry_run': False, 'worktree': worktree, 'task_id': record['task_id'], 'task': record, 'launch': launch_tree}
        self.faur = patch('workflow.run_faur', side_effect=self.fake_faur)
        self.faur.start()
        with working_directory(self.launch):
            workflow.start('example', runner=['fixture'])

    def tearDown(self) -> None:
        self.faur.stop()
        super().tearDown()

    def fake_faur(self, runner: list[str], cwd: Path, *args: str) -> dict[str, object]:
        if args[0] == 'add':
            return {**self.created, 'dry_run': '--dry-run' in args}
        if cwd == self.launch and len(args) == 2:
            return self.context
        return {**self.context, 'worktree': self.created['worktree'], 'task': {'status': 'valid', 'record': self.created['task']}}

    def test_suffixed_worktree_keeps_plan_hostname_and_runs_from_main(self) -> None:
        with working_directory(self.launch):
            result = preview.run('example', [], [])
        self.assertEqual(result['hostname'], 'example.localhost')
        self.assertEqual(result['worktree'], str(self.task))
        self.assertEqual(result['task_id'], 'immutable-preview-id')
        self.assertTrue((self.workspace / '_runs/example/runtime.json').is_file())
        self.assertEqual(workflow.git_output(self.task, 'status', '--porcelain'), '')
        self.assertEqual(workflow.git_output(self.launch, 'status', '--porcelain'), '')
        with working_directory(self.task):
            self.assertEqual(preview.run('example', [], [])['note'], 'reused running preview')

    def test_changed_faur_identity_is_refused(self) -> None:
        self.created['task'] = {**self.created['task'], 'task_id': 'someone-else'}
        with working_directory(self.launch), self.assertRaisesRegex(StateError, 'identity changed'):
            preview.run('example', [], [])
        self.assertFalse((self.workspace / '_runs').exists())



class FaurAdHocPreviewTests(PreviewTestCase):
    """Worktrees and branches without plans, validated through a fake faur."""

    def setUp(self) -> None:
        super().setUp()
        self.workspace, self.launch = RepositoryFixture(self.root).faur()
        run_git('config', 'user.name', 'Preview Tests', cwd=self.launch)
        run_git('config', 'user.email', 'test@example.invalid', cwd=self.launch)
        (self.launch / '.gitignore').write_text('__pycache__/\n')
        install_tools(self.launch)
        run_git('add', '.', cwd=self.launch)
        run_git('commit', '-qm', 'add preview tools', cwd=self.launch)
        run_git('remote', 'remove', 'origin', cwd=self.launch)
        self.common = str(self.workspace / '.bare')
        self.tasks: dict[str, str] = {}
        self.calls: list[tuple[str, ...]] = []
        self.faur = patch('workflow.run_faur', side_effect=self.fake_faur)
        self.faur.start()

    def tearDown(self) -> None:
        self.faur.stop()
        super().tearDown()

    def fake_faur(self, runner: list[str], cwd: Path, *args: str) -> dict[str, object]:
        self.calls.append(args)
        if args[0] == 'add':
            path = self.workspace / args[1]
            run_git('worktree', 'add', '-q', str(path), args[1], cwd=self.launch)
            return {'schema_version': 1, 'command': 'add', 'ok': True, 'dry_run': False, 'task_id': None, 'task': None,
                    'worktree': {'name': args[1], 'path': str(path), 'branch': args[1], 'head': None}}
        root = Path(workflow.git_output(cwd, 'rev-parse', '--show-toplevel')).resolve()
        name = root.relative_to(self.workspace).as_posix()
        task_id = self.tasks.get(name)
        task = {'status': 'valid', 'record': {'task_id': task_id}} if task_id else {'status': 'none', 'record': None}
        return {'schema_version': 1, 'command': 'context', 'ok': True, 'workspace': {'common_dir': self.common},
                'worktree': {'name': name, 'path': str(root), 'branch': workflow.git_output(root, 'symbolic-ref', '--short', 'HEAD')}, 'task': task}

    def test_impromptu_task_worktree_uses_faur_task_id(self) -> None:
        run_git('worktree', 'add', '-qb', 'quick-fix', str(self.workspace / 'quick-fix'), cwd=self.launch)
        self.tasks['quick-fix'] = 'impromptu-task-id'
        with working_directory(self.launch):
            result = preview.run('quick-fix', [], [])
        self.assertEqual((result['source'], result['task_id'], result['hostname']), ('worktree', 'impromptu-task-id', 'quick-fix.localhost'))
        self.assertTrue((self.workspace / '_runs/quick-fix/runtime.json').is_file())
        self.assertNotIn('add', [c[0] for c in self.calls])

    def test_branch_without_worktree_gets_one_from_faur(self) -> None:
        run_git('branch', 'feature/Login', cwd=self.launch)
        with working_directory(self.launch):
            with self.assertRaisesRegex(StateError, 'run creates one'):
                preview.status_runtime(preview.resolve_target('feature/Login'), timeout=30)
            self.assertEqual(self.calls, [])
            result = preview.run('feature/Login', [], [])
            created = self.workspace / 'feature/Login'
            self.assertEqual((result['source'], result['worktree'], result['hostname']), ('created-worktree', str(created), 'feature-login.localhost'))
            self.assertTrue(result['task_id'].startswith('worktree-'))
            self.assertEqual(self.calls[0], ('add', 'feature/Login', '--json'))
            again = preview.run('feature/Login', [], [])
            self.assertEqual((again['source'], again['note']), ('worktree', 'reused running preview'))
            self.assertEqual(len([c for c in self.calls if c[0] == 'add']), 1)
            torn = preview.stop_runtime(preview.resolve_target('feature/Login'), teardown=True, timeout=30)
            self.assertEqual(torn['phase'], 'torn-down')

    def test_unknown_name_creates_nothing(self) -> None:
        with working_directory(self.launch), self.assertRaisesRegex(StateError, 'no executed plan, worktree, or local/origin branch'):
            preview.run('nothing-here', [], [])
        self.assertEqual(self.calls, [])
        self.assertFalse((self.workspace / '_runs').exists())


if __name__ == '__main__':
    unittest.main()
