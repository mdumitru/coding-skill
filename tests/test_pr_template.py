"""PR template helper: discovery, idempotent appending, ticking, and the gh boundary."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HELPER = Path(__file__).parents[1] / 'skills/pr-workflow/scripts/pr_template.py'
spec = importlib.util.spec_from_file_location('pr_template', HELPER)
assert spec and spec.loader
pt = importlib.util.module_from_spec(spec)
sys.modules['pr_template'] = pt
spec.loader.exec_module(pt)

TEMPLATE = """## Checklist

- [ ] Planned with the agent skills
- [ ] I read and understand the whole diff
- [ ] An agent tested the change
"""
URL = 'https://github.com/acme/widgets/pull/42'


class ComposeTests(unittest.TestCase):
    def test_appends_after_existing_body(self) -> None:
        body, ticked = pt.compose_body('- first\n- second\n', TEMPLATE, [])
        self.assertTrue(body.startswith('- first\n- second\n\n' + pt.BEGIN + '\n## Checklist'))
        self.assertTrue(body.endswith(pt.END + '\n'))
        self.assertEqual(ticked, [])

    def test_empty_body_is_only_the_section(self) -> None:
        for empty in ('', None):
            with self.subTest(empty=empty):
                body, _ = pt.compose_body(empty, TEMPLATE, [])
                self.assertTrue(body.startswith(pt.BEGIN))

    def test_tick_by_unique_substring(self) -> None:
        body, ticked = pt.compose_body('', TEMPLATE, ['agent TESTED'])
        self.assertIn('- [x] An agent tested the change', body)
        self.assertIn('- [ ] I read and understand the whole diff', body)
        self.assertEqual(ticked, ['An agent tested the change'])

    def test_ambiguous_or_missing_tick_fails(self) -> None:
        for needle in ('the', 'nonexistent', '  '):
            with self.subTest(needle=needle), self.assertRaises(pt.TemplateError):
                pt.compose_body('', TEMPLATE, [needle])

    def test_rerun_is_idempotent_and_keeps_existing_ticks(self) -> None:
        first, _ = pt.compose_body('summary\n', TEMPLATE, ['agent tested'])
        human = first.replace('- [ ] I read', '- [x] I read')
        second, ticked = pt.compose_body(human, TEMPLATE, [])
        self.assertEqual(second, human)
        self.assertEqual(second.count(pt.BEGIN), 1)
        self.assertEqual(ticked, ['I read and understand the whole diff', 'An agent tested the change'])

    def test_unmarked_copy_is_ticked_in_place_not_duplicated(self) -> None:
        pasted = 'summary\n\n' + TEMPLATE
        body, ticked = pt.compose_body(pasted, TEMPLATE, ['agent tested'])
        self.assertNotIn(pt.BEGIN, body)
        self.assertEqual(body.count('## Checklist'), 1)
        self.assertIn('- [x] An agent tested the change', body)
        self.assertEqual(ticked, ['An agent tested the change'])
        self.assertEqual(pt.compose_body(body, TEMPLATE, [])[0], body)

    def test_crlf_body_is_normalized(self) -> None:
        body, _ = pt.compose_body('line one\r\nline two\r\n', TEMPLATE, [])
        self.assertNotIn('\r', body)

    def test_non_checklist_template_is_appended_verbatim(self) -> None:
        body, ticked = pt.compose_body('x', 'Describe the change.\n', [])
        self.assertEqual(body, f'x\n\n{pt.BEGIN}\nDescribe the change.\n{pt.END}\n')
        self.assertEqual(ticked, [])


class DiscoveryTests(unittest.TestCase):
    def test_github_location_wins_and_name_is_case_insensitive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(pt.find_template(root))
            (root / 'docs').mkdir()
            (root / 'docs/pull_request_template.md').write_text('docs')
            self.assertEqual(pt.find_template(root), root / 'docs/pull_request_template.md')
            (root / 'PULL_REQUEST_TEMPLATE.md').write_text('root')
            self.assertEqual(pt.find_template(root), root / 'PULL_REQUEST_TEMPLATE.md')
            (root / '.github').mkdir()
            (root / '.github/pull_request_template.md').write_text('github')
            self.assertEqual(pt.find_template(root), root / '.github/pull_request_template.md')

    def test_template_directory_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.github/PULL_REQUEST_TEMPLATE').mkdir(parents=True)
            self.assertIsNone(pt.find_template(root))

    def test_pr_url_parsing(self) -> None:
        self.assertEqual(pt.parse_pr_url(URL + '/'), pt.PullRequest('acme', 'widgets', 42))
        for bad in ('https://gitlab.com/a/b/pull/1', 'https://github.com/a/b/issues/1', '42'):
            with self.subTest(bad=bad), self.assertRaises(pt.TemplateError):
                pt.parse_pr_url(bad)


class RunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True)
        self.calls: list[tuple[list[str], dict | None]] = []
        self.remote_body = '- first\n- second'

    def fake_gh(self, args: list[str], payload: dict | None = None) -> dict:
        self.calls.append((args, payload))
        if payload is not None:
            self.remote_body = payload['body']
        return {'body': self.remote_body}

    def run_helper(self, *extra: str) -> tuple[int, dict]:
        with patch.object(pt, 'gh_api', self.fake_gh), patch('builtins.print') as printed:
            code = pt.main([URL, '--repo-dir', str(self.root), *extra])
        return code, json.loads(printed.call_args_list[-1].args[0])

    def test_no_template_is_a_noop_success(self) -> None:
        code, result = self.run_helper()
        self.assertEqual((code, result['ok'], result['template'], self.calls), (0, True, None, []))
        code, result = self.run_helper('--tick', 'tested')
        self.assertEqual((code, result['ok']), (1, False))

    def test_patches_once_then_leaves_an_unchanged_body(self) -> None:
        (self.root / '.github').mkdir()
        (self.root / '.github/pull_request_template.md').write_text(TEMPLATE)
        code, result = self.run_helper('--tick', 'agent tested')
        self.assertEqual((code, result['changed']), (0, True))
        self.assertEqual(self.calls[-1][0], ['-X', 'PATCH', 'repos/acme/widgets/pulls/42'])
        self.assertIn('- [x] An agent tested the change', self.remote_body)
        self.calls.clear()
        code, result = self.run_helper()
        self.assertEqual((code, result['changed']), (0, False))
        self.assertEqual([args for args, _ in self.calls], [['repos/acme/widgets/pulls/42']])

    def test_dry_run_never_patches(self) -> None:
        (self.root / 'pull_request_template.md').write_text(TEMPLATE)
        with patch('sys.stderr'):
            code, result = self.run_helper('--dry-run')
        self.assertEqual((code, result['changed'], result['dry_run']), (0, True, True))
        self.assertTrue(all(payload is None for _, payload in self.calls))

    def test_gh_failure_reports_error(self) -> None:
        (self.root / 'pull_request_template.md').write_text(TEMPLATE)
        failed = subprocess.CompletedProcess(['gh'], 1, '', 'HTTP 404: Not Found')
        with patch.object(pt.subprocess, 'run', side_effect=[
                subprocess.CompletedProcess(['git'], 0, f'{self.root}\n', ''), failed]), \
                patch('builtins.print') as printed:
            code = pt.main([URL, '--repo-dir', str(self.root)])
        result = json.loads(printed.call_args_list[-1].args[0])
        self.assertEqual((code, result['ok']), (1, False))
        self.assertIn('HTTP 404', result['error'])


if __name__ == '__main__':
    unittest.main()
