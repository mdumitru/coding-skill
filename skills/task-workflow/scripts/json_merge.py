#!/usr/bin/env python3
"""Key-level three-way JSON merge driver: ``json_merge.py BASE OURS THEIRS``.

Follows the git merge-driver contract: the merged result replaces OURS, the
exit status is 0 on a clean merge and 1 on a conflict (OURS left untouched).
Logging is metadata only (file and key names), never values.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from state_io import StateError, atomic_write

LOGGER = logging.getLogger('json-merge')
EXIT_CLEAN, EXIT_CONFLICT, EXIT_ERROR = 0, 1, 2
BOM = '﻿'


class MISSING:
    """Sentinel for a key absent from one side."""


class JsonMergeError(Exception):
    """An input cannot be merged; treated as a conflict."""


@dataclass(frozen=True)
class Format:
    indent: str | None
    separators: tuple[str, str]
    ensure_ascii: bool
    newline: str
    final_newline: bool
    bom: bool


@dataclass
class Report:
    added: dict[str, list[str]] = field(default_factory=lambda: {'ours': [], 'theirs': []})
    deleted: dict[str, list[str]] = field(default_factory=lambda: {'ours': [], 'theirs': []})
    conflicts: list[str] = field(default_factory=list)


def pointer(path: tuple[str, ...]) -> str:
    """Render a key path as a JSON pointer."""
    return ''.join('/' + key.replace('~', '~0').replace('/', '~1') for key in path) or '/'


def canonical(value: Any) -> str:
    """Type-strict, order-insensitive identity (``1``, ``1.0`` and ``true`` differ)."""
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=True)


def same(left: Any, right: Any) -> bool:
    if left is MISSING or right is MISSING:
        return left is right
    return canonical(left) == canonical(right)


def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise JsonMergeError(f'duplicate key {key!r}')
        result[key] = value
    return result


def read_text(path: Path) -> tuple[str, bool]:
    try:
        text = path.read_bytes().decode('utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        raise JsonMergeError(f'cannot read {path.name}: {exc}') from exc
    if text.startswith(BOM):
        return text[1:], True
    return text, False


def parse(path: Path, role: str) -> tuple[Any, str, bool]:
    text, bom = read_text(path)
    try:
        value = json.loads(text, object_pairs_hook=unique_pairs)
    except (json.JSONDecodeError, JsonMergeError) as exc:
        raise JsonMergeError(f'{role} does not parse as JSON: {exc}') from exc
    return value, text, bom


def detect_format(text: str, value: Any, bom: bool) -> Format:
    """Infer the serialization of OURS so the merged file keeps its style."""
    newline = '\r\n' if '\r\n' in text else '\n'
    final_newline = text.endswith('\n')
    ascii_escaped = text.isascii() and re.search(r'\\u(?!00[0-7][0-9a-fA-F])[0-9a-fA-F]{4}', text) is not None
    body = text.strip()
    match = re.search(r'\n([ \t]+)\S', body)
    if match:
        return Format(match[1], (',', ': '), ascii_escaped, newline, final_newline, bom)
    compact = json.dumps(value, separators=(',', ':'), ensure_ascii=ascii_escaped)
    separators = (',', ':') if body == compact else (', ', ': ')
    return Format(None, separators, ascii_escaped, newline, final_newline, bom)


def render(value: Any, style: Format) -> str:
    text = json.dumps(value, indent=style.indent, separators=style.separators,
                      ensure_ascii=style.ensure_ascii, allow_nan=True)
    if style.final_newline:
        text += '\n'
    if style.newline != '\n':
        text = text.replace('\n', style.newline)
    return (BOM if style.bom else '') + text


def is_sorted(keys: list[str]) -> bool:
    return keys == sorted(keys)


def order_keys(base: dict[str, Any], ours: dict[str, Any], theirs: dict[str, Any],
               merged: dict[str, Any]) -> list[str]:
    """Sorted when the base is sorted; otherwise OURS' order plus THEIRS' new keys."""
    base_keys = list(base)
    sort = is_sorted(base_keys) if len(base_keys) >= 2 else is_sorted(list(ours))
    if sort:
        return sorted(merged)
    order = [key for key in ours if key in merged]
    placed = set(order)
    theirs_keys = list(theirs)
    for index, key in enumerate(theirs_keys):
        if key not in merged or key in placed:
            continue
        position = 0
        for previous in reversed(theirs_keys[:index]):
            if previous in placed:
                position = order.index(previous) + 1
                break
        order.insert(position, key)
        placed.add(key)
    return order


def merge_objects(base: dict[str, Any], ours: dict[str, Any], theirs: dict[str, Any],
                  path: tuple[str, ...], report: Report) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for key in dict.fromkeys([*base, *ours, *theirs]):
        here = path + (key,)
        b, o, t = base.get(key, MISSING), ours.get(key, MISSING), theirs.get(key, MISSING)
        for side, value in (('ours', o), ('theirs', t)):
            if b is MISSING and value is not MISSING:
                report.added[side].append(pointer(here))
            elif b is not MISSING and value is MISSING:
                report.deleted[side].append(pointer(here))
        value = merge_values(b, o, t, here, report)
        if value is not MISSING:
            merged[key] = value
    return {key: merged[key] for key in order_keys(base, ours, theirs, merged)}


def merge_values(base: Any, ours: Any, theirs: Any, path: tuple[str, ...],
                 report: Report) -> Any:
    """Recursive three-way merge; conflicts are recorded and return OURS."""
    if isinstance(ours, dict) and isinstance(theirs, dict) and (base is MISSING or isinstance(base, dict)):
        return merge_objects({} if base is MISSING else base, ours, theirs, path, report)
    if same(ours, theirs):
        return ours
    if same(ours, base):
        return theirs
    if same(theirs, base):
        return ours
    report.conflicts.append(pointer(path))
    return ours


def merge_files(base_path: Path, ours_path: Path, theirs_path: Path, name: str) -> int:
    try:
        base, _, _ = parse(base_path, 'BASE')
        ours, ours_text, bom = parse(ours_path, 'OURS')
        theirs, _, _ = parse(theirs_path, 'THEIRS')
    except JsonMergeError as exc:
        LOGGER.info('%s: conflict: %s', name, exc)
        return EXIT_CONFLICT
    report = Report()
    merged = merge_values(base, ours, theirs, (), report)
    if report.conflicts:
        LOGGER.info('%s: conflict at %d key(s): %s', name, len(report.conflicts),
                    ', '.join(report.conflicts))
        return EXIT_CONFLICT
    for side in ('ours', 'theirs'):
        LOGGER.info('%s: %s added %d key(s)%s; deleted %d key(s)%s', name, side,
                    len(report.added[side]), _listing(report.added[side]),
                    len(report.deleted[side]), _listing(report.deleted[side]))
    if same(merged, ours) and list(_key_paths(merged)) == list(_key_paths(ours)):
        LOGGER.info('%s: merged result equals OURS; left unchanged', name)
        return EXIT_CLEAN
    atomic_write(ours_path, render(merged, detect_format(ours_text, ours, bom)))
    LOGGER.info('%s: merged', name)
    return EXIT_CLEAN


def _listing(paths: list[str]) -> str:
    return f": {', '.join(paths)}" if paths else ''


def _key_paths(value: Any, path: tuple[str, ...] = ()):
    """Yield key paths in document order, to detect order-only differences."""
    if isinstance(value, dict):
        for key, child in value.items():
            yield path + (key,)
            yield from _key_paths(child, path + (key,))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _key_paths(child, path + (str(index),))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='Key-level three-way JSON merge driver (git %O %A %B); '
                    'writes the result to OURS, exits 0 when clean and 1 on a conflict.')
    parser.add_argument('base', type=Path, help='common ancestor (%%O)')
    parser.add_argument('ours', type=Path, help='current version, replaced by the result (%%A)')
    parser.add_argument('theirs', type=Path, help='other version (%%B)')
    parser.add_argument('--name', help='path name for log messages (git %%P); defaults to OURS')
    parser.add_argument('-v', '--verbose', action='store_true', help='debug logging')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format='json-merge: %(message)s', stream=sys.stderr)
    name = args.name or str(args.ours)
    try:
        return merge_files(args.base, args.ours, args.theirs, name)
    except (StateError, OSError) as exc:
        LOGGER.error('%s: cannot write the merge result: %s', name, exc)
        return EXIT_ERROR
    except Exception:  # noqa: BLE001 - a driver must never crash silently
        LOGGER.exception('%s: unexpected merge driver failure', name)
        return EXIT_ERROR


if __name__ == '__main__':
    sys.exit(main())
