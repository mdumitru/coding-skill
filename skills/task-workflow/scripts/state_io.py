#!/usr/bin/env python3
"""Atomic UTF-8 state replacement and exclusive, evidence-preserving locks."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from collections.abc import Iterator, Mapping


class StateError(Exception):
    """State cannot safely be read or changed."""


def atomic_write(path: Path, content: str, *, exclusive: bool = False) -> None:
    """Replace a file atomically; optionally refuse any existing destination."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise StateError(f"refusing symlink state destination: {path}")
    fd, name = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if path.exists():
            os.chmod(temporary, path.stat().st_mode & 0o777)
        if exclusive:
            os.link(temporary, path)
        else:
            os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def exclusive_lock(lock: Path, description: str, **facts: str) -> Iterator[None]:
    """Hold an O_EXCL lock file; a leftover lock is evidence, never auto-cleared."""
    if lock.is_symlink():
        raise StateError(f'refusing symlink lock: {lock}')
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise StateError(f'{description} is locked: {lock}; inspect its PID and preserve evidence before removing a stale lock') from exc
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump({'pid': os.getpid(), **facts}, stream, sort_keys=True)
        yield
    finally:
        lock.unlink()


@contextmanager
def plan_lock(plan: Path) -> Iterator[None]:
    """Refuse concurrent writers; leave stale lock evidence for manual review."""
    directory = plan.parent / '.state'
    if directory.is_symlink() or not directory.resolve().is_relative_to(plan.parent):
        raise StateError('state directory escapes the plan root')
    directory.mkdir(exist_ok=True)
    with exclusive_lock(directory / f'{plan.stem}.lock', 'plan', plan=str(plan)):
        yield


def lanes_root(environment: Mapping[str, str] | None = None) -> Path:
    """Lane worktrees live under the user's private state directory, outside every working tree."""
    env = os.environ if environment is None else environment
    raw = env.get('XDG_STATE_HOME', '')
    base = Path(raw) if raw and Path(raw).is_absolute() else Path(env.get('HOME') or Path.home()) / '.local' / 'state'
    return base.resolve() / 'coding-skill' / 'lanes'


def repo_digest(common_dir: Path | str) -> str:
    """First 16 hex characters of the sha256 of the resolved Git common directory."""
    return hashlib.sha256(str(Path(common_dir).resolve()).encode()).hexdigest()[:16]


def plan_lanes_dir(common_dir: Path | str, slug: str, environment: Mapping[str, str] | None = None) -> Path:
    """`<lanes-root>/<repo-digest>/<slug>`: one lane worktree and one sidecar per dispatched group."""
    return lanes_root(environment) / repo_digest(common_dir) / slug
