"""Independent geometric validation of a complete multi-system layout.

The validator sees only demanded endpoints, route polylines, raw obstacle boxes and
service sizes.  It never reads a routing grid, occupancy state or router result, so a
rasterisation or bookkeeping error in a router cannot certify itself.

Services are axis-aligned swept boxes.  Fittings, supports, access and code compliance
are outside its scope.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import combinations
from math import ceil, dist
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

Point = tuple[float, float, float]
Bounds = tuple[float, float, float, float, float, float]  # min/max x, min/max y, min/max z
Key = tuple[str, str]
EPSILON = 1e-6


@dataclass(frozen=True)
class LayoutRoute:
    """An axis-aligned polyline from a terminal to its system root."""

    system: str
    connection_id: str
    points: tuple[Point, ...]


@dataclass(frozen=True)
class Violation:
    reason: str
    subjects: tuple[str, ...]
    measured_m: float | None = None


@dataclass(frozen=True)
class LayoutReport:
    status: str
    violations: tuple[Violation, ...]
    minimum_inter_system_gap_m: float | None
    network_length_m: float
    connection_count: int

    def reason_counts(self) -> dict[str, int]:
        counts: dict[str, int] = defaultdict(int)
        for item in self.violations:
            counts[item.reason] += 1
        return dict(sorted(counts.items()))


def _half_extents(definition: Mapping[str, Any]) -> tuple[float, float]:
    if definition["envelope_type"] == "circular":
        return (float(definition["diameter_m"]) / 2,) * 2
    width, height = float(definition["width_m"]), float(definition["height_m"])
    return max(width, height) / 2, height / 2


def _swept_boxes(points: Sequence[Point], planar: float, vertical: float) -> np.ndarray:
    corners = np.asarray(points, dtype=float)
    starts, ends = (corners[:-1], corners[1:]) if len(corners) > 1 else (corners, corners)
    half = np.array([planar, planar, vertical])
    return np.stack([np.minimum(starts, ends) - half, np.maximum(starts, ends) + half], axis=1)


def _smallest_gap(first: np.ndarray, second: np.ndarray) -> float:
    """Largest per-axis separation of the closest box pair; negative means overlap."""
    a, b = first[:, None], second[None]
    return float(np.maximum(a[:, :, 0] - b[:, :, 1], b[:, :, 0] - a[:, :, 1]).max(axis=-1).min())


def _key(point: Iterable[float]) -> Point:
    return tuple(round(float(value), 6) + 0.0 for value in point)


def _network(routes: Sequence[LayoutRoute], step_m: float) -> dict[Point, dict[Point, float]]:
    """Merge one system's polylines into a graph of short pieces; coincident runs merge."""
    segments = {tuple(sorted((_key(a), _key(b)))) for r in routes for a, b in zip(r.points, r.points[1:]) if _key(a) != _key(b)}
    graph: dict[Point, dict[Point, float]] = defaultdict(dict)
    for low, high in segments:
        axis = next(n for n in range(3) if low[n] != high[n])
        others = [n for n in range(3) if n != axis]
        cuts = {low[axis], high[axis]}
        for a, b in segments:
            # Where the closed segment (a, b) meets this one: its ends, or a crossing point.
            if all(a[n] - EPSILON <= low[n] <= b[n] + EPSILON for n in others):
                cuts.update(value for value in (a[axis], b[axis]) if low[axis] < value < high[axis])
        ordered = sorted(cuts)
        for left, right in zip(ordered, ordered[1:]):
            pieces = max(1, ceil((right - left) / step_m - EPSILON))
            values = [left + (right - left) * n / pieces for n in range(pieces + 1)]
            nodes = [_key(value if n == axis else low[n] for n in range(3)) for value in values]
            for u, v in zip(nodes, nodes[1:]):
                graph[u][v] = graph[v][u] = dist(u, v)
    return graph


def _component_count(graph: Mapping[Point, Mapping[Point, float]]) -> int:
    seen: set[Point] = set()
    count = 0
    for node in graph:
        if node in seen:
            continue
        count += 1
        stack = [node]
        seen.add(node)
        while stack:
            for following in graph[stack.pop()]:
                if following not in seen:
                    seen.add(following)
                    stack.append(following)
    return count


def _within(graph: Mapping[Point, Mapping[Point, float]], start: Point, limit: float) -> set[Point]:
    best, queue = {start: 0.0}, [(0.0, start)]
    while queue:
        cost, node = heappop(queue)
        if cost > best[node]:
            continue
        for following, length in graph[node].items():
            reached = cost + length
            if reached <= limit and reached < best.get(following, limit + 1):
                best[following] = reached
                heappush(queue, (reached, following))
    return set(best)


def _self_overlap_points(graph: Mapping[Point, Mapping[Point, float]], planar: float, vertical: float) -> int:
    """Count points sharing space with a part of the network that is not their own bend or branch.

    Around a legal corner, two overlapping points are never further apart along the
    network than their summed per-axis offsets, hence the ``limit``.
    """
    nodes = sorted(graph)
    if not nodes:
        return 0
    points = np.array(nodes)
    size = np.array([2 * planar, 2 * planar, 2 * vertical])
    limit = float(size.sum())
    count = 0
    for index, node in enumerate(nodes):
        overlapping = np.flatnonzero((np.abs(points - points[index]) < size - EPSILON).all(axis=1))
        connected = _within(graph, node, limit)
        count += any(nodes[other] not in connected for other in overlapping)
    return count


def _drainage_violations(route: LayoutRoute, slope: float) -> list[Violation]:
    subjects = (f"{route.system}:{route.connection_id}",)
    points = route.points
    rise = max((b[2] - a[2] for a, b in zip(points, points[1:])), default=0.0)
    if rise > EPSILON:
        return [Violation("DRAINAGE_UPHILL", subjects, rise)]
    run = sum(abs(b[0] - a[0]) + abs(b[1] - a[1]) for a, b in zip(points, points[1:]))
    drop = points[0][2] - points[-1][2]
    return [Violation("DRAINAGE_SLOPE", subjects, drop - slope * run)] if drop < slope * run - EPSILON else []


def validate_layout(
    routes: Sequence[LayoutRoute], demanded: Mapping[Key, tuple[Point, Point]],
    obstacles: Sequence[tuple[str, Bounds]], zone: Bounds, definitions: Mapping[str, Mapping[str, Any]], *,
    clearance_m: float = 0.05, endpoint_tolerance_m: float = EPSILON, drainage_slope: float = 0.01,
    network_step_m: float = 0.1,
) -> LayoutReport:
    """Check a layout against ``demanded`` (terminal, root) positions; INVALID on any violation."""
    violations: list[Violation] = []
    names = [(route.system, route.connection_id) for route in routes]
    if len(set(names)) != len(names):
        raise ValueError("A connection may be routed only once.")
    label = {name: ":".join(name) for name in {*names, *demanded}}
    violations += [Violation("CONNECTION_MISSING", (label[n],)) for n in sorted(set(demanded) - set(names))]
    violations += [Violation("CONNECTION_NOT_REQUESTED", (label[n],)) for n in sorted(set(names) - set(demanded))]

    boxes = {name: _swept_boxes(route.points, *_half_extents(definitions[route.system])) for name, route in zip(names, routes)}
    zone_low, zone_high = np.array(zone[::2]), np.array(zone[1::2])
    solids = [(kind, np.array([[bounds[::2], bounds[1::2]]], dtype=float)) for kind, bounds in obstacles]
    for name, route in zip(names, routes):
        if any(sum(abs(a - b) > EPSILON for a, b in zip(u, v)) > 1 for u, v in zip(route.points, route.points[1:])):
            raise ValueError(f"{label[name]} has a segment that is not axis-aligned.")
        if name in demanded:
            miss = max(dist(point, anchor) for point, anchor in zip((route.points[0], route.points[-1]), demanded[name]))
            if miss > endpoint_tolerance_m + EPSILON:
                violations.append(Violation("ENDPOINT_MISMATCH", (label[name],), miss))
        outside = max(float((zone_low - boxes[name][:, 0]).max()), float((boxes[name][:, 1] - zone_high).max()))
        if outside > EPSILON:
            violations.append(Violation("OUT_OF_BOUNDS", (label[name],), outside))
        for kind, solid in solids:
            gap = _smallest_gap(boxes[name], solid)
            if gap < clearance_m - EPSILON:
                reason = "OBSTACLE_CLASH" if gap < -EPSILON else "OBSTACLE_CLEARANCE"
                violations.append(Violation(reason, (label[name], kind), gap))
        if route.system == "drainage":
            violations += _drainage_violations(route, drainage_slope)

    smallest = None
    for first, second in combinations(sorted(names), 2):
        if first[0] == second[0]:
            continue
        gap = _smallest_gap(boxes[first], boxes[second])
        smallest = gap if smallest is None else min(smallest, gap)
        if gap < clearance_m - EPSILON:
            reason = "INTER_SYSTEM_CLASH" if gap < -EPSILON else "INTER_SYSTEM_CLEARANCE"
            violations.append(Violation(reason, (label[first], label[second]), gap))

    length = 0.0
    for system in sorted({route.system for route in routes}):
        graph = _network([route for route in routes if route.system == system], network_step_m)
        edges = sum(map(len, graph.values())) // 2
        length += sum(sum(following.values()) for following in graph.values()) / 2
        if edges - len(graph) + _component_count(graph) > 0:
            violations.append(Violation("NETWORK_LOOP", (system,)))
        if _self_overlap_points(graph, *_half_extents(definitions[system])):
            violations.append(Violation("SAME_SYSTEM_OVERLAP", (system,)))
    return LayoutReport("INVALID" if violations else "VALID", tuple(violations), smallest, length, len(routes))
