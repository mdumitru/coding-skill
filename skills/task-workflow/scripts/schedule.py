#!/usr/bin/env python3
"""Conflict graph, ready set, and rounds of a parallel plan's pending groups."""
from __future__ import annotations

import fnmatch
import os
from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # Typing only; plan_file imports this module lazily.
    from plan_file import Group, Plan

GLOB_CHARS = '*?['
MAX_PARALLEL = 8  # Mirrors plan_file.MAX_PARALLEL; this module cannot import plan_file at load time.


def literal_prefix(pattern: str) -> str:
    """The text of a pattern before its first glob character."""
    return next((pattern[:i] for i, c in enumerate(pattern) if c in GLOB_CHARS), pattern)


def has_glob(pattern: str) -> bool:
    return any(c in pattern for c in GLOB_CHARS)


def patterns_overlap(a: str, b: str) -> bool:
    """Conservative overlap: a false positive only serializes two groups.

    Two patterns overlap when they are equal, when either matches the other's
    literal text, or when both are globs and one literal prefix starts the other.
    """
    if a == b or fnmatch.fnmatchcase(a, b) or fnmatch.fnmatchcase(b, a):
        return True
    if has_glob(a) and has_glob(b):
        pa, pb = literal_prefix(a), literal_prefix(b)
        return pa.startswith(pb) or pb.startswith(pa)
    return False


def merge_json_path(pattern: str, merge_json: Iterable[str]) -> bool:
    """A path pattern covered by a Merge json pattern is left out of the conflict graph."""
    return any(pattern == m or fnmatch.fnmatchcase(pattern, m) for m in merge_json)


def pending_groups(plan: Plan) -> list[Group]:
    return [g for g in plan.groups if not g.completed]


def group_paths(plan: Plan, group_id: str, *, merge: bool = False) -> list[str]:
    """Union of a group's child Paths in first-seen order; Merge json paths only when merge is set."""
    seen: list[str] = []
    for task in plan.tasks:
        if task.group_id != group_id:
            continue
        for pattern in task.paths:
            if pattern not in seen and merge_json_path(pattern, plan.merge_json) == merge:
                seen.append(pattern)
    return seen


def conflict_edges(plan: Plan) -> list[dict[str, object]]:
    """Every conflicting pair of pending groups, earlier group first, in plan order, with its reasons."""
    groups = pending_groups(plan)
    paths = {g.id: group_paths(plan, g.id) for g in groups}
    edges: list[dict[str, object]] = []
    for i, first in enumerate(groups):
        for second in groups[i + 1:]:
            after = first.id in second.after
            overlaps = [[a, b] for a in paths[first.id] for b in paths[second.id] if patterns_overlap(a, b)]
            if after or overlaps:
                edges.append({'groups': [first.id, second.id], 'after': after, 'paths': overlaps})
    return edges


def conflicts(plan: Plan) -> dict[str, set[str]]:
    """Symmetric conflict adjacency over pending groups; every pending group is a key."""
    graph: dict[str, set[str]] = {g.id: set() for g in pending_groups(plan)}
    for edge in conflict_edges(plan):
        first, second = edge['groups']
        graph[first].add(second)
        graph[second].add(first)
    return graph


def ready(plan: Plan, integrated: set[str], in_flight: set[str], *,
          graph: dict[str, set[str]] | None = None) -> list[str]:
    """Pending groups, in plan order, whose earlier conflicts are integrated and that no in-flight lane blocks."""
    graph = conflicts(plan) if graph is None else graph
    done = integrated | {g.id for g in plan.groups if g.completed}
    order = {g.id: i for i, g in enumerate(plan.groups)}
    result: list[str] = []
    for group in pending_groups(plan):
        if group.id in done or group.id in in_flight:
            continue
        neighbours = graph.get(group.id, set())
        if any(order[n] < order[group.id] and n not in done for n in neighbours):
            continue
        if neighbours & in_flight:
            continue
        result.append(group.id)
    return result


def rounds(plan: Plan) -> list[list[str]]:
    """Greedy layering in plan order: each round is the ready set once earlier rounds integrate."""
    graph = conflicts(plan)
    integrated: set[str] = set()
    layers: list[list[str]] = []
    while len(integrated) < len(graph):
        layer = ready(plan, integrated, set(), graph=graph)
        if not layer:  # Unreachable: the earliest pending group is always ready.
            raise RuntimeError('schedule made no progress')
        layers.append(layer)
        integrated.update(layer)
    return layers


def hot_paths(plan: Plan) -> dict[str, list[dict[str, object]]]:
    """Patterns declared by two or more pending groups, most shared first; Merge json ones listed apart."""
    def shared(merge: bool) -> list[dict[str, object]]:
        owners: dict[str, list[str]] = {}
        for group in pending_groups(plan):
            for pattern in group_paths(plan, group.id, merge=merge):
                owners.setdefault(pattern, []).append(group.id)
        hot = sorted((-len(ids), p, ids) for p, ids in owners.items() if len(ids) >= 2)
        return [{'pattern': p, 'count': -count, 'groups': ids} for count, p, ids in hot]
    return {'conflicting': shared(False), 'merge_json': shared(True)}


def cpu_count() -> int:
    """CPUs this process may run on (its affinity mask where available), at least 1."""
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        return max(1, os.cpu_count() or 1)


def suggested_parallel(layers: list[list[str]], cpus: int) -> int:
    """`Parallel:` worth setting: the widest round, capped by half the CPUs (every lane runs Verify) and 8.

    1 means the plan gains nothing from lanes and should stay sequential.
    """
    widest = max((len(layer) for layer in layers), default=0)
    return max(1, min(widest, cpus // 2, MAX_PARALLEL))


def schedule(plan: Plan, *, cpus: int | None = None) -> dict[str, object]:
    layers = rounds(plan)
    cpus = cpu_count() if cpus is None else cpus
    return {'parallel': plan.parallel, 'rounds': layers, 'edges': conflict_edges(plan), 'hot_paths': hot_paths(plan),
            'widest_round': max((len(layer) for layer in layers), default=0), 'cpu_count': cpus,
            'suggested_parallel': suggested_parallel(layers, cpus)}


def summary(plan: Plan) -> str:
    """One line for validate output."""
    layers = rounds(plan)
    pending = sum(len(layer) for layer in layers)
    widest = max((len(layer) for layer in layers), default=0)
    return (f'parallel schedule: Parallel {plan.parallel}, {pending} pending groups in {len(layers)} rounds '
            f'(widest {widest}), {len(conflict_edges(plan))} conflict edges, '
            f'suggested Parallel {suggested_parallel(layers, cpu_count())}')
