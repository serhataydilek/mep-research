"""Route one round service between two real ports through exact triangle meshes.

Differences from the earlier real-IFC pilots:

* obstacles are their tessellated surfaces, so modelled openings stay open;
* grid lines pass exactly through both port stubs, so nothing is snapped;
* the route leaves and enters along the port axes;
* crossing a closed wall is possible but costly, must be straight, and is always
  reported as a proposed penetration that needs approval;
* a drain falls uniformly along its whole length instead of in steps.

``check_route`` measures the final centreline directly against the meshes and does not
use the search grid.  Fittings, sizing, supports and code compliance are not covered.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
from math import ceil, inf
from typing import Any, Sequence
import weakref

import numpy as np

from .grid_occupancy import closed, mark_inside, mark_near
from .grid_search import Costs, cheapest_route

Point = tuple[float, float, float]
EPSILON = 1e-6
IN_LINE_M = 2e-4  # ends that are out of line by less count as in line
FIRST_MARGINS_M = (0.3, 0.8)  # the search looks close to both ends first
_POINT_CHUNK, _TRIANGLE_CHUNK = 128, 4000


@dataclass(frozen=True)
class MeshObstacle:
    """Triangles in metres, shaped (n, 3, 3).  ``connected`` marks a host the ports join."""

    obstacle_id: str
    triangles: np.ndarray
    penetrable: bool = False
    connected: bool = False

    @cached_property
    def low(self) -> np.ndarray:
        return self.triangles.min(axis=(0, 1))

    @cached_property
    def high(self) -> np.ndarray:
        return self.triangles.max(axis=(0, 1))


@dataclass(frozen=True)
class Port:
    """A connector position and the unit direction in which the new route leaves it."""

    position: Point
    axis: Point


@dataclass(frozen=True)
class RouteRequest:
    request_id: str
    start: Port
    goal: Port
    radius_m: float
    clearance_m: float
    minimum_slope: float | None = None  # drains only; flow is from goal to start
    grid_step_m: float = 0.05
    margin_m: float = 1.5
    bend_cost_m: float = 0.25
    penetration_cost: float = 10.0
    maximum_nodes: int | None = None
    minimum_leg_m: float = 0.0  # shortest straight piece between two corners
    minimum_stubs_m: tuple[float, float] = (0.0, 0.0)  # shortest straight piece at the start and at the goal

    @property
    def stub_length_m(self) -> float:
        """Straight length at each port, long enough to clear the host's own face."""
        return 2 * (self.radius_m + self.clearance_m)


@dataclass(frozen=True)
class RouteOutcome:
    status: str
    points: tuple[Point, ...] | None
    expanded_nodes: int  # the nodes of all grids that were searched


@dataclass(frozen=True)
class RouteViolation:
    reason: str
    obstacle_id: str | None
    measured: float


@dataclass(frozen=True)
class Penetration:
    obstacle_id: str
    length_m: float
    position_m: Point


@dataclass(frozen=True)
class RouteReport:
    status: str
    violations: tuple[RouteViolation, ...]
    penetrations: tuple[Penetration, ...]
    minimum_gap_m: float | None
    length_m: float
    bend_count: int
    minimum_segment_slope: float | None


def _squared_distances(points: np.ndarray, triangles: np.ndarray) -> np.ndarray:
    """Squared distance of every point to every triangle, shape (points, triangles)."""
    a, b, c = triangles[:, 0], triangles[:, 1], triangles[:, 2]
    ab, ac = b - a, c - a

    def to_edge(origin: np.ndarray, edge: np.ndarray) -> np.ndarray:
        relative = points[:, None] - origin
        length = np.maximum((edge * edge).sum(axis=1), 1e-18)
        rest = relative - np.clip((relative * edge).sum(axis=2) / length, 0, 1)[..., None] * edge
        return (rest * rest).sum(axis=2)

    nearest = np.minimum(np.minimum(to_edge(a, ab), to_edge(a, ac)), to_edge(b, c - b))
    normal = np.cross(ab, ac)
    area = (normal * normal).sum(axis=1)
    proper = area > 1e-16
    scale = np.where(proper, 1 / np.where(proper, area, 1), 0)
    relative = points[:, None] - a
    v = (np.cross(relative, ac[None]) * normal).sum(axis=2) * scale
    w = (np.cross(ab[None], relative) * normal).sum(axis=2) * scale
    inside = proper & (v >= 0) & (w >= 0) & (v + w <= 1)
    return np.where(inside, (relative * normal).sum(axis=2) ** 2 * scale, nearest)


def surface_distance(points: np.ndarray, triangles: np.ndarray, cap_m: float) -> np.ndarray:
    """Distance of each point to a triangle surface, never reported above ``cap_m``."""
    points = np.asarray(points, dtype=float)
    squared = np.full(len(points), cap_m * cap_m)
    low, high = triangles.min(axis=1), triangles.max(axis=1)
    for start in range(0, len(points), _POINT_CHUNK):
        part = points[start:start + _POINT_CHUNK]
        near = ((low <= part.max(axis=0) + cap_m) & (high >= part.min(axis=0) - cap_m)).all(axis=1)
        candidates = triangles[near].astype(float)
        for first in range(0, len(candidates), _TRIANGLE_CHUNK):
            found = _squared_distances(part, candidates[first:first + _TRIANGLE_CHUNK]).min(axis=1)
            squared[start:start + _POINT_CHUNK] = np.minimum(squared[start:start + _POINT_CHUNK], found)
    return np.sqrt(squared)


def inside_mesh(points: np.ndarray, triangles: np.ndarray) -> np.ndarray:
    """Parity test along a slightly tilted +x ray.  Openings of the mesh, such as the ends of a tube, are closed for it."""
    points = np.asarray(points, dtype=float)
    result = np.zeros(len(points), dtype=bool)
    near = ((points >= triangles.min(axis=(0, 1))) & (points <= triangles.max(axis=(0, 1)))).all(axis=1)
    if not near.any():
        return result
    result[near] = _odd_hits(points[near], _closed(triangles))
    return result


_CLOSED: dict[int, tuple[Any, np.ndarray | None]] = {}  # None: it has no openings


def _closed(triangles: np.ndarray) -> np.ndarray:
    """The mesh without openings, remembered as long as the mesh is in use."""
    key = id(triangles)
    if (known := _CLOSED.get(key)) is None or known[0]() is not triangles:
        without = closed(triangles)
        known = _CLOSED[key] = weakref.ref(triangles, lambda _: _CLOSED.pop(key, None)), None if without is triangles else without
    return triangles if known[1] is None else known[1]


def _odd_hits(points: np.ndarray, triangles: np.ndarray) -> np.ndarray:
    direction = np.array([1.0, 0.00131, 0.00217])
    a, edge1, edge2 = triangles[:, 0].astype(float), triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0]
    p = np.cross(direction, edge2)
    determinant = (edge1 * p).sum(axis=1)
    usable = np.abs(determinant) > 1e-14
    a, edge1, edge2, p, determinant = a[usable], edge1[usable], edge2[usable], p[usable], determinant[usable]
    result = np.zeros(len(points), dtype=bool)
    for start in range(0, len(points), _POINT_CHUNK):
        relative = points[start:start + _POINT_CHUNK, None] - a
        u = (relative * p).sum(axis=2) / determinant
        q = np.cross(relative, edge1[None])
        v = q @ direction / determinant
        distance = (q * edge2).sum(axis=2) / determinant
        hits = (u >= 0) & (v >= 0) & (u + v <= 1) & (distance > 0)
        result[start:start + _POINT_CHUNK] = hits.sum(axis=1) % 2 == 1
    return result


def stub_end(port: Port, request: RouteRequest, *, rising: bool) -> Point:
    """End of the straight piece at a port.

    A drain's stub is tilted to the minimum slope when its port axis is flatter; at 1 %
    that is 0.6 degrees, within the angular tolerance of ``check_route``.
    """
    axis = np.asarray(port.axis, dtype=float)
    end = np.asarray(port.position, dtype=float) + axis / np.linalg.norm(axis) * max(request.stub_length_m, request.minimum_stubs_m[0 if rising else 1])
    if request.minimum_slope is not None:
        needed = request.minimum_slope * float(np.hypot(*(end[:2] - np.asarray(port.position)[:2])))
        end[2] = max(end[2], port.position[2] + needed) if rising else min(end[2], port.position[2] - needed)
    return tuple(float(value) for value in end)


def _axis_lines(low: float, high: float, fixed: Sequence[float], step: float) -> np.ndarray:
    """Grid lines at most ``step`` apart that contain every fixed coordinate exactly."""
    stops = sorted({low, high, *fixed})
    lines = [stops[0]]
    for left, right in zip(stops, stops[1:]):
        pieces = max(1, ceil((right - left) / step - EPSILON))
        lines += [left + (right - left) * n / pieces for n in range(1, pieces)] + [right]
    return np.array(lines)


def _occupancy(axes: Sequence[np.ndarray], obstacles: Sequence[MeshObstacle], reach: float) -> tuple[np.ndarray, np.ndarray]:
    """Return (blocked, wall) node masks for nodes closer than ``reach`` to, or inside, a mesh."""
    shape = tuple(map(len, axes))
    blocked, wall = np.zeros(shape, dtype=bool), np.zeros(shape, dtype=bool)
    low, high = (np.array([line[end] for line in axes]) for end in (0, -1))
    for target, penetrable in ((blocked, False), (wall, True)):
        near = [item for item in obstacles if item.penetrable == penetrable and (item.low - reach <= high).all() and (item.high + reach >= low).all()]
        if near:
            mark_near(axes, np.concatenate([item.triangles for item in near]), reach, target)
        # Thick solids: nodes deeper than ``reach`` are inside without being near the surface.
        for item in near:
            if len(item.triangles) <= 2000:
                window = tuple(slice(np.searchsorted(line, item.low[n]), np.searchsorted(line, item.high[n], "right")) for n, line in enumerate(axes))
                if target[window].size and not target[window].all():
                    mark_inside([line[part] for line, part in zip(axes, window)], item.triangles, target[window])
    return blocked, wall


def _merge_collinear(points: Sequence[Point]) -> tuple[Point, ...]:
    kept = [points[0]]
    for index in range(1, len(points) - 1):
        before, after = np.subtract(points[index], kept[-1]), np.subtract(points[index + 1], points[index])
        size, whole = np.linalg.norm(before) * np.linalg.norm(after), np.subtract(points[index + 1], kept[-1])
        if size < EPSILON**2 or np.dot(before, after) >= size * (1 - 1e-9):
            continue
        if np.dot(before, after) > 0 and np.linalg.norm(np.cross(before, whole)) < IN_LINE_M * np.linalg.norm(whole):
            continue
        kept.append(points[index])
    return (*kept, points[-1])


def route_request(request: RouteRequest, obstacles: Sequence[MeshObstacle]) -> RouteOutcome:
    """Search for a route; validate the result with ``check_route`` before accepting it."""
    stubs = [stub_end(request.start, request, rising=True), stub_end(request.goal, request, rising=False)]
    ends = np.array([request.start.position, request.goal.position, *stubs])
    low, high = ends.min(axis=0) - request.margin_m, ends.max(axis=0) + request.margin_m
    axes = [_axis_lines(low[n], high[n], (stubs[0][n], stubs[1][n]), request.grid_step_m) for n in range(3)]
    for n in range(3 if request.minimum_slope is None else 2):
        if abs(stubs[0][n] - stubs[1][n]) < IN_LINE_M:  # two lines this close would force the route into a loop
            axes[n] = _axis_lines(low[n], high[n], (stubs[0][n],), request.grid_step_m)
    fall = stubs[1][2] - stubs[0][2]
    if request.minimum_slope is not None:
        shortest = sum(abs(stubs[0][n] - stubs[1][n]) for n in range(2))
        if fall < request.minimum_slope * shortest - EPSILON:
            return RouteOutcome("INSUFFICIENT_FALL", None, 0)
        # Plan in plan view; every node must be free over the drain's full height range.
        axes[2] = _axis_lines(stubs[0][2], stubs[1][2], (), 0.02)
    unit = [tuple(np.asarray(port.axis) / np.linalg.norm(port.axis)) for port in (request.start, request.goal)]
    costs = Costs(request.bend_cost_m, request.penetration_cost, request.minimum_leg_m)
    sides = np.min(stubs, axis=0), np.max(stubs, axis=0)
    distance, full, size, best = float((sides[1] - sides[0]).sum()), axes, 0, None
    for margin in (*(item for item in FIRST_MARGINS_M if item < 0.7 * request.margin_m), None):
        flat = request.minimum_slope is not None
        axes = full if margin is None else [line if n == 2 and flat else line[(line >= sides[0][n] - margin - EPSILON) & (line <= sides[1][n] + margin + EPSILON)] for n, line in enumerate(full)]
        nodes = int(np.prod([len(line) for line in axes]))
        if request.maximum_nodes is not None and nodes > request.maximum_nodes:
            break
        blocked, wall = _occupancy(axes, obstacles, request.radius_m + request.clearance_m + EPSILON)
        if flat:
            blocked, wall = blocked.any(axis=2, keepdims=True), wall.any(axis=2, keepdims=True)
            axes = [*axes[:2], axes[2][:1]]
        start, goal = (tuple(int(np.argmin(np.abs(axes[n] - stub[n]))) for n in range(3)) for stub in stubs)
        size += blocked.size
        if any(mask[node] for mask in (blocked, wall) for node in (start, goal)):
            return RouteOutcome("PORT_STUB_BLOCKED", None, size)
        if answer := cheapest_route(axes, blocked, wall, start, goal, *unit, costs):
            best = axes, answer[0]
            if margin is not None and answer[1] <= distance + 2 * margin + 2 * request.bend_cost_m:
                break  # a route that leaves this box and comes back has two bends and is longer
    else:
        if best is None:
            return RouteOutcome("NO_PATH_IN_REGION", None, size)
    if best is None:
        return RouteOutcome("SEARCH_LIMIT", None, size)
    axes, nodes = best
    path = [tuple(float(axes[n][node[n]]) for n in range(3)) for node in nodes]
    if request.minimum_slope is not None:
        lengths = np.concatenate([[0.0], np.cumsum([np.linalg.norm(np.subtract(b, a)) for a, b in zip(path, path[1:])])])
        if fall < request.minimum_slope * lengths[-1] - EPSILON:
            return RouteOutcome("INSUFFICIENT_FALL", None, size)
        path = [(x, y, float(stubs[0][2] + fall * along / lengths[-1])) for (x, y, _), along in zip(path, lengths)]
    points = _merge_collinear([
        tuple(map(float, request.start.position)), *path, tuple(map(float, request.goal.position)),
    ])
    return RouteOutcome("PATH_FOUND", points, size)


def _samples(points: Sequence[Point], step: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Points along the polyline with their chainage and segment index."""
    positions, chainage, segments, travelled = [], [], [], 0.0
    for index, (a, b) in enumerate(zip(np.asarray(points[:-1], float), np.asarray(points[1:], float))):
        length = float(np.linalg.norm(b - a))
        count = max(1, ceil(length / step))
        for n in range(count + (index == len(points) - 2)):
            positions.append(a + (b - a) * n / count)
            chainage.append(travelled + length * n / count)
            segments.append(index)
        travelled += length
    return np.array(positions), np.array(chainage), np.array(segments)


def _contacts(near: np.ndarray) -> list[slice]:
    edges = np.flatnonzero(np.diff(np.concatenate([[0], near.astype(int), [0]])))
    return [slice(first, last) for first, last in zip(edges[::2], edges[1::2])]


def check_route(
    request: RouteRequest, points: Sequence[Point], obstacles: Sequence[MeshObstacle], *, sample_step_m: float = 0.005,
    check_port_axes: bool = True,
) -> RouteReport:
    """Measure a centreline against the meshes.

    Distances are reduced by half the sample spacing, so every reported gap is a lower
    bound for the continuous centreline.  A connected host may be touched only within a
    stub length of the ports.  There, other obstacles must not be hit, but the full
    clearance is not demanded because the port position itself is fixed.  Skip
    ``check_port_axes`` for centrelines whose elbows are simplified to chords.
    """
    violations: list[RouteViolation] = []
    penetrations: list[Penetration] = []
    for port, end, neighbour in ((request.start, points[0], points[1]), (request.goal, points[-1], points[-2])):
        miss = float(np.linalg.norm(np.subtract(port.position, end)))
        if miss > 1e-4:
            violations.append(RouteViolation("PORT_POSITION", None, miss))
        elif check_port_axes:
            leaving = np.subtract(neighbour, end)
            cosine = float(np.dot(leaving, port.axis) / np.linalg.norm(leaving) / np.linalg.norm(port.axis))
            if cosine < 0.999:
                violations.append(RouteViolation("PORT_AXIS", None, cosine))
    positions, chainage, segments = _samples(points, sample_step_m)
    total = float(chainage[-1])
    at_port = np.minimum(chainage, total - chainage) <= request.stub_length_m + EPSILON
    slack = sample_step_m / 2
    required = np.where(at_port, 0.0, request.clearance_m)
    cap = request.radius_m + max(request.clearance_m, 0.1) + slack
    smallest = None
    first, last = positions.min(axis=0) - cap, positions.max(axis=0) + cap
    for obstacle in obstacles:
        if (obstacle.low > last).any() or (obstacle.high < first).any():
            continue
        distance = surface_distance(positions, obstacle.triangles, cap)
        if obstacle.connected:
            distance = np.where(at_port, cap, distance)
        gap = distance - request.radius_m
        near = distance < cap
        inside = np.zeros(len(positions), dtype=bool)
        within = ((positions > obstacle.low) & (positions < obstacle.high)).all(axis=1)
        if obstacle.connected:
            within &= ~at_port
        if within.any():
            inside[within] = inside_mesh(positions[within], obstacle.triangles)
        # A sample on the required distance is accepted; the reported gap still subtracts slack.
        for contact in _contacts((gap < required - EPSILON) | inside):
            if obstacle.penetrable and inside[contact].any():
                if len(set(segments[contact])) > 1:
                    violations.append(RouteViolation("BEND_INSIDE_WALL", obstacle.obstacle_id, float(gap[contact].min())))
                    continue
                crossing = np.flatnonzero(inside[contact]) + contact.start
                middle = tuple(round(float(v), 6) for v in positions[crossing[len(crossing) // 2]])
                penetrations.append(Penetration(obstacle.obstacle_id, float(chainage[crossing[-1]] - chainage[crossing[0]]), middle))
                # Nor does the route have a gap to it just before and behind, where less than the clearance is demanded.
                close = gap < request.clearance_m
                first_near, last_near = contact.start, contact.stop
                while first_near and close[first_near - 1]:
                    first_near -= 1
                while last_near < len(close) and close[last_near]:
                    last_near += 1
                near[first_near:last_near] = False
                continue
            worst = float(gap[contact].min())
            clash = worst < -EPSILON or inside[contact].any()
            violations.append(RouteViolation("CLASH" if clash else "CLEARANCE", obstacle.obstacle_id, worst))
        if near.any():
            smallest = min(inf if smallest is None else smallest, float(gap[near].min()) - slack)
    slope = None
    if request.minimum_slope is not None:
        slopes = [(b[2] - a[2]) / float(np.hypot(b[0] - a[0], b[1] - a[1])) if a[:2] != b[:2] else inf
                  for a, b in zip(points, points[1:])]
        slope = min(slopes)
        if slope < request.minimum_slope - EPSILON:
            violations.append(RouteViolation("DRAIN_SLOPE", None, slope))
    status = "INVALID" if violations else "VALID_WITH_PENETRATIONS" if penetrations else "VALID"
    return RouteReport(status, tuple(violations), tuple(penetrations), smallest, total, len(points) - 2, slope)
