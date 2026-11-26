"""Key-level three-way JSON merge driver, directly and as a git merge driver."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

DRIVER = Path(__file__).parents[1] / 'skills' / 'task-workflow' / 'scripts' / 'json_merge.py'


def dump(value: object, indent: int | str | None = 2, newline: bool = True) -> str:
    return json.dumps(value, indent=indent, ensure_ascii=False) + ('\n' if newline else '')


class DriverCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.env = {**os.environ, 'XDG_STATE_HOME': str(self.root / 'state')}

    def tearDown(self) -> None:
        self.temp.cleanup()

    def merge(self, base: str | bytes, ours: str, theirs: str | bytes) -> tuple[int, str, str]:
        """Run the driver on raw texts; return exit code, OURS afterwards, stderr."""
        paths = []
        for name, text in (('base', base), ('ours', ours), ('theirs', theirs)):
            path = self.root / f'{name}.json'
            path.write_bytes(text if isinstance(text, bytes) else text.encode('utf-8'))
            paths.append(str(path))
        result = subprocess.run([sys.executable, str(DRIVER), *paths], capture_output=True,
                                text=True, env=self.env, check=False)
        return result.returncode, (self.root / 'ours.json').read_bytes().decode('utf-8'), result.stderr

    def merged(self, base: object, ours: object, theirs: object) -> object:
        code, text, stderr = self.merge(dump(base), dump(ours), dump(theirs))
        self.assertEqual(code, 0, stderr)
        return json.loads(text)

    def assert_conflict(self, base: str, ours: str, theirs: str) -> str:
        code, text, stderr = self.merge(base, ours, theirs)
        self.assertEqual(code, 1, stderr)
        self.assertEqual(text, ours, 'OURS must be untouched on a conflict')
        return stderr


class MergeRuleTests(DriverCase):
    def test_disjoint_additions_on_both_sides(self) -> None:
        result = self.merged({'a': 1}, {'a': 1, 'b': 2}, {'a': 1, 'c': 3})
        self.assertEqual(result, {'a': 1, 'b': 2, 'c': 3})

    def test_nested_additions(self) -> None:
        base = {'page': {'title': 'T'}, 'x': 0}
        ours = {'page': {'title': 'T', 'save': 'S'}, 'x': 0}
        theirs = {'page': {'title': 'T', 'cancel': 'C', 'deep': {'k': 'v'}}, 'x': 0}
        self.assertEqual(self.merged(base, ours, theirs),
                         {'page': {'title': 'T', 'save': 'S', 'cancel': 'C', 'deep': {'k': 'v'}}, 'x': 0})

    def test_object_added_on_both_sides_merges_its_keys(self) -> None:
        result = self.merged({'a': 1}, {'a': 1, 'new': {'p': 1}}, {'a': 1, 'new': {'q': 2}})
        self.assertEqual(result, {'a': 1, 'new': {'p': 1, 'q': 2}})

    def test_one_sided_change(self) -> None:
        self.assertEqual(self.merged({'a': 1, 'b': 2}, {'a': 1, 'b': 2}, {'a': 9, 'b': 2}),
                         {'a': 9, 'b': 2})
        self.assertEqual(self.merged({'a': 1, 'b': [1]}, {'a': 1, 'b': [1, 2]}, {'a': 1, 'b': [1]}),
                         {'a': 1, 'b': [1, 2]})

    def test_identical_change_on_both_sides(self) -> None:
        self.assertEqual(self.merged({'a': 1}, {'a': 'x', 'n': [1]}, {'a': 'x', 'n': [1]}),
                         {'a': 'x', 'n': [1]})

    def test_delete_against_unchanged_key(self) -> None:
        self.assertEqual(self.merged({'a': 1, 'b': 2}, {'a': 1}, {'a': 1, 'b': 2}), {'a': 1})
        self.assertEqual(self.merged({'a': 1, 'b': 2}, {'a': 1, 'b': 2, 'c': 3}, {'b': 2}),
                         {'b': 2, 'c': 3})

    def test_conflicting_change_leaves_ours_untouched(self) -> None:
        stderr = self.assert_conflict(dump({'a': 'base-v'}), dump({'a': 'ours-v'}), dump({'a': 'theirs-v'}))
        self.assertIn('/a', stderr)
        for value in ('base-v', 'ours-v', 'theirs-v'):
            self.assertNotIn(value, stderr, 'logs must not contain values')

    def test_conflicting_addition_and_non_object_change(self) -> None:
        self.assert_conflict(dump({}), dump({'k': 1}), dump({'k': 2}))
        self.assert_conflict(dump({'l': [1]}), dump({'l': [1, 2]}), dump({'l': [1, 3]}))
        self.assert_conflict(dump({'t': 1}), dump({'t': 1.0}), dump({'t': True}))

    def test_delete_against_change(self) -> None:
        self.assert_conflict(dump({'a': 1, 'b': 2}), dump({'a': 1}), dump({'a': 1, 'b': 3}))
        self.assert_conflict(dump({'a': 1, 'b': {'c': 1}}), dump({'a': 1, 'b': {'c': 2}}), dump({'a': 1}))

    def test_unparsable_input_is_a_conflict(self) -> None:
        good = dump({'a': 1})
        for broken in ('{"a": 1,', '', '{"a": 1, "a": 2}'):
            with self.subTest(broken=broken):
                self.assert_conflict(broken, good, good)
                self.assert_conflict(good, broken, dump({'a': 2}))
                self.assert_conflict(good, good, broken)
        code, _, _ = self.merge(good, good, b'{"a": "\xff"}')
        self.assertEqual(code, 1)

    def test_clean_merge_equal_to_ours_keeps_ours_bytes(self) -> None:
        ours = '{ "a" : 1,\n"b": 2 }'
        code, text, stderr = self.merge(dump({'a': 1}), ours, dump({'a': 1}))
        self.assertEqual(code, 0, stderr)
        self.assertEqual(text, ours)


class FormatTests(DriverCase):
    def test_sorted_base_gives_sorted_output(self) -> None:
        base = {'a': 1, 'm': 1, 'z': 1}
        code, text, _ = self.merge(dump(base), dump({**base, 'q': 2}), dump({**base, 'b': 3, 'y': 4}))
        self.assertEqual(code, 0)
        self.assertEqual(list(json.loads(text)), ['a', 'b', 'm', 'q', 'y', 'z'])

    def test_unsorted_base_keeps_ours_order_and_places_theirs_after_predecessor(self) -> None:
        base = {'z': 1, 'a': 1, 'm': 1}
        ours = {'new_first': 0, 'z': 1, 'a': 1, 'm': 1, 'o': 2}
        theirs = {'t0': 0, 'z': 1, 'a': 1, 't1': 3, 't2': 4, 'm': 1, 't3': 5}
        code, text, _ = self.merge(dump(base), dump(ours), dump(theirs))
        self.assertEqual(code, 0)
        self.assertEqual(list(json.loads(text)),
                         ['t0', 'new_first', 'z', 'a', 't1', 't2', 'm', 't3', 'o'])

    def test_theirs_key_after_deleted_predecessor(self) -> None:
        base = {'z': 1, 'a': 1, 'm': 1}
        ours = {'z': 1, 'm': 1}
        theirs = {'z': 1, 'a': 1, 'new': 2, 'm': 1}
        code, text, _ = self.merge(dump(base), dump(ours), dump(theirs))
        self.assertEqual(code, 0)
        self.assertEqual(list(json.loads(text)), ['z', 'new', 'm'])

    def test_nested_order_follows_each_base_object(self) -> None:
        base = {'b': {'y': 1, 'x': 1}, 'a': {'k': 1, 'l': 1}}
        ours = {'b': {'y': 1, 'x': 1, 'o': 1}, 'a': {'k': 1, 'l': 1, 'z': 1}}
        theirs = {'b': {'a': 1, 'y': 1, 'x': 1}, 'a': {'b': 1, 'k': 1, 'l': 1}}
        code, text, _ = self.merge(dump(base), dump(ours), dump(theirs))
        self.assertEqual(code, 0)
        result = json.loads(text)
        self.assertEqual(list(result), ['b', 'a'])
        self.assertEqual(list(result['b']), ['a', 'y', 'x', 'o'])
        self.assertEqual(list(result['a']), ['b', 'k', 'l', 'z'])

    def test_indent_and_trailing_newline_are_preserved(self) -> None:
        base, theirs = {'a': {'b': 1}}, {'a': {'b': 1}, 'c': 2}
        ours = {'a': {'b': 1}, 'd': 3}
        expected = {'a': {'b': 1}, 'c': 2, 'd': 3}
        for indent in (2, 4, '\t'):
            for newline in (True, False):
                with self.subTest(indent=indent, newline=newline):
                    code, text, _ = self.merge(dump(base), dump(ours, indent, newline), dump(theirs))
                    self.assertEqual(code, 0)
                    self.assertEqual(text, dump(expected, indent, newline))

    def test_compact_and_crlf_styles_are_preserved(self) -> None:
        code, text, _ = self.merge('{"a":1}', '{"a":1,"b":2}', '{"a":1,"c":3}')
        self.assertEqual((code, text), (0, '{"a":1,"b":2,"c":3}'))
        ours = dump({'a': 1, 'b': 2}).replace('\n', '\r\n')
        code, text, _ = self.merge(dump({'a': 1}), ours, dump({'a': 1, 'c': 3}))
        self.assertEqual((code, text), (0, dump({'a': 1, 'b': 2, 'c': 3}).replace('\n', '\r\n')))

    def test_non_ascii_text(self) -> None:
        base = {'greeting': 'Bună ziua', 'farewell': 'La revedere'}
        ours = {**base, 'thanks': 'Mulțumesc'}
        theirs = {**base, 'emoji': '😀 日本語'}
        code, text, stderr = self.merge(dump(base), dump(ours), dump(theirs))
        self.assertEqual(code, 0, stderr)
        self.assertEqual(text, dump({'greeting': 'Bună ziua', 'farewell': 'La revedere',
                                     'emoji': '😀 日本語', 'thanks': 'Mulțumesc'}))
        self.assertIn('日本語', text)
        escaped = json.dumps({**base, 'x': 'ț'}, indent=2) + '\n'
        code, text, _ = self.merge(dump(base), escaped, dump({**base, 'y': 'ü'}))
        self.assertEqual(code, 0)
        self.assertTrue(text.isascii())
        self.assertEqual(json.loads(text), {**base, 'x': 'ț', 'y': 'ü'})


class GitDriverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.repo = root / 'repo'
        self.repo.mkdir()
        empty = root / 'gitconfig'
        empty.write_text('', encoding='utf-8')
        self.attributes = root / 'attributes'
        self.attributes.write_text('messages/*.json merge=task-workflow-json\n', encoding='utf-8')
        self.env = {**os.environ, 'XDG_STATE_HOME': str(root / 'state'), 'GIT_CONFIG_GLOBAL': str(empty),
                    'GIT_CONFIG_NOSYSTEM': '1', 'GIT_AUTHOR_NAME': 'T', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
                    'GIT_COMMITTER_NAME': 'T', 'GIT_COMMITTER_EMAIL': 't@example.invalid'}

    def tearDown(self) -> None:
        self.temp.cleanup()

    def git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(['git', *args], cwd=self.repo, env=self.env, capture_output=True,
                              text=True, check=check)

    def commit_catalog(self, catalog: dict[str, str], message: str) -> None:
        path = self.repo / 'messages' / 'en.json'
        path.parent.mkdir(exist_ok=True)
        path.write_text(dump(catalog), encoding='utf-8')
        self.git('add', 'messages/en.json')
        self.git('commit', '--quiet', '-m', message)

    def test_cherry_pick_merges_keys_from_two_branches(self) -> None:
        self.git('init', '--quiet', '--initial-branch=main')
        base = {'hello': 'Hello', 'bye': 'Bye'}
        self.commit_catalog(base, 'base catalog')
        self.git('checkout', '--quiet', '-b', 'feature')
        self.commit_catalog({'hello': 'Hello', 'feature_key': 'F', 'bye': 'Bye'}, 'feature key')
        self.git('checkout', '--quiet', 'main')
        self.commit_catalog({'hello': 'Hello', 'main_key': 'M', 'bye': 'Bye'}, 'main key')

        plain = self.git('cherry-pick', '--no-commit', 'feature', check=False)
        self.assertNotEqual(plain.returncode, 0, 'adjacent additions must conflict textually')
        self.git('cherry-pick', '--abort', check=False)
        self.git('reset', '--quiet', '--hard', 'main')

        driver = f'{sys.executable} {DRIVER} %O %A %B'
        result = self.git('-c', f'core.attributesFile={self.attributes}',
                          '-c', f'merge.task-workflow-json.driver={driver}',
                          'cherry-pick', 'feature', check=False)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        catalog = json.loads((self.repo / 'messages' / 'en.json').read_text(encoding='utf-8'))
        self.assertEqual(catalog, {'hello': 'Hello', 'main_key': 'M', 'feature_key': 'F', 'bye': 'Bye'})
        self.assertEqual(self.git('status', '--porcelain').stdout, '')
        self.assertEqual(self.git('config', '--local', '--get-regexp', 'merge\\.', check=False).stdout, '')


if __name__ == '__main__':
    unittest.main()
