"""Elbows, tees and reducers of real size on a new route.

The sizes are read from the fittings that the building already has.  A fitting is described by its
takeoff, the distance from the crossing of the pipe axes to the end of the pipe, and by the radius
of its body.  Sizes that the building lacks are derived from the nearest ones it has.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Mapping, Sequence

import numpy as np

if TYPE_CHECKING:
    from .building_repair import Report

Point = tuple[float, float, float]
PipeLine = tuple[tuple[Point, ...], float]
TAKEOFF_RATIO, BODY_RATIO, REDUCER_RATIO = 1.5, 1.2, 0.5  # of the diameter, radius and larger diameter, if a building has no fittings
SAME_SIZE = 0.02
STRAIGHT_COSINE, SHARPEST_COSINE = 0.9998, -0.0872  # 1 and 95 degrees
FACE_M = 0.004  # corners of a fitting this close to the pipe end belong to its collar
ARC_PIECES = 6
ON_LINE_M = 5e-4  # a point this close to a straight line does not turn it


@dataclass(frozen=True)
class Size:
    takeoff_m: float
    body_radius_m: float
    derived: bool


@dataclass(frozen=True)
class Fitting:
    kind: Literal["elbow", "tee", "reducer"]
    centre: Point
    ends: tuple[Point, ...]
    radius_m: float
    triangles: np.ndarray = field(compare=False, repr=False)
    derived: bool = False
    body_radius_m: float = 0.0


@dataclass(frozen=True)
class FittingSizes:
    """Sizes by pipe radius in metres.  Tees by run and branch, reducers by smaller and larger radius."""

    elbows: Mapping[float, tuple[float, float]] = field(default_factory=dict)  # takeoff and body radius
    tees: Mapping[tuple[float, float], tuple[float, float]] = field(default_factory=dict)  # takeoff on the run and on the branch
    reducers: Mapping[tuple[float, float], float] = field(default_factory=dict)

    def elbow(self, radius_m: float) -> Size:
        if known := _nearest(self.elbows, radius_m):
            return Size(*self.elbows[known], False)
        if not self.elbows:
            return Size(2 * radius_m * TAKEOFF_RATIO, radius_m * BODY_RATIO, True)
        return Size(_derived(self.elbows, 0, radius_m), max(radius_m, _derived(self.elbows, 1, radius_m)), True)

    def tee(self, run_radius_m: float, branch_radius_m: float) -> tuple[float, float, float]:
        """Takeoff on the run, takeoff on the branch and body radius."""
        body = self.elbow(run_radius_m).body_radius_m
        for (run, branch), size in self.tees.items():
            if _same(run, run_radius_m) and _same(branch, branch_radius_m):
                return (*size, body)
        larger = max(run_radius_m, branch_radius_m)
        equal = {run: size for (run, branch), size in self.tees.items() if _same(run, branch)}
        if equal:
            return _derived(equal, 0, larger), _derived(equal, 1, larger), body
        takeoff = self.elbow(larger).takeoff_m
        return takeoff, takeoff, body

    def tee_is_derived(self, run_radius_m: float, branch_radius_m: float) -> bool:
        return not any(_same(run, run_radius_m) and _same(branch, branch_radius_m) for run, branch in self.tees)

    def reducer(self, one_m: float, two_m: float) -> float:
        small, large = sorted((one_m, two_m))
        for (a, b), length in self.reducers.items():
            if _same(a, small) and _same(b, large):
                return length
        ratio = float(np.median([length / (2 * b) for (_, b), length in self.reducers.items()])) if self.reducers else REDUCER_RATIO
        return 2 * large * ratio

    def reducer_is_derived(self, one_m: float, two_m: float) -> bool:
        small, large = sorted((one_m, two_m))
        return not any(_same(a, small) and _same(b, large) for a, b in self.reducers)


def _same(one: float, two: float) -> bool:
    return abs(one - two) <= SAME_SIZE * max(one, two)


def _nearest(table: Mapping[float, object], radius: float) -> float | None:
    return min((known for known in table if _same(known, radius)), key=lambda known: abs(known - radius), default=None)


def _derived(table: Mapping[float, tuple[float, float]], column: int, radius: float) -> float:
    """Between two known radii in proportion, outside of them with the ratio of the nearest one."""
    known = sorted(table)
    if radius <= known[0] or radius >= known[-1]:
        nearest = known[0] if radius <= known[0] else known[-1]
        return table[nearest][column] * radius / nearest
    return float(np.interp(radius, known, [table[item][column] for item in known]))


def read_sizes(report: Report, file: str) -> FittingSizes:
    """The sizes of the elbows, tees and reducers in the pipes of one file."""
    joined: dict[str, set[str]] = defaultdict(set)
    for link in report.links:
        joined[link.first].add(link.second)
        joined[link.second].add(link.first)
    elbows, tees, reducers = defaultdict(list), defaultdict(list), defaultdict(list)
    for name, (kind, service, _) in sorted(report.services.items()):
        if kind != "IfcFlowFitting" or name not in report.elements or report.file_of[name] != file or service not in report.settings.movable_kinds:
            continue
        mesh = report.elements[name][2].reshape(-1, 3).astype(float)
        ends = []
        for pipe in sorted(joined[name]):
            if axis := report.straights.get(pipe):
                near, far = sorted((np.array(axis.start, float), np.array(axis.end, float)), key=lambda point: np.linalg.norm(point - mesh.mean(axis=0)))
                ends.append((near, (near - far) / np.linalg.norm(near - far), axis.width_m / 2))
        if len(ends) == 2:
            (p, u, one), (q, v, two) = ends
            if u @ v < -STRAIGHT_COSINE:
                if not _same(one, two):
                    reducers[tuple(sorted((round(one, 5), round(two, 5))))].append(float(np.linalg.norm(p - q)))
            elif abs(u @ v) <= -SHARPEST_COSINE and _same(one, two):
                reach = np.linalg.lstsq(np.stack([u, -v], axis=1), q - p, rcond=None)[0]
                if (reach > 0).all():
                    elbows[round(one, 5)].append((float(reach.mean()), max(_collar(mesh, p, u, one), _collar(mesh, q, v, two))))
        elif len(ends) == 3:
            for n in range(3):
                (p, u, run), (q, v, other) = (ends[k] for k in range(3) if k != n)
                tip, w, branch = ends[n]
                if u @ v < -STRAIGHT_COSINE and _same(run, other) and abs(u @ w) <= -SHARPEST_COSINE:
                    centre = p + u * ((tip - p) @ u)
                    takeoffs = (centre - p) @ u, (centre - q) @ v
                    if min(takeoffs) > 0:
                        tees[round(run, 5), round(branch, 5)].append((float(max(takeoffs)), float(np.linalg.norm(tip - centre))))
                    break
    middle = lambda values: tuple(map(float, np.median(np.array(values), axis=0)))
    return FittingSizes({key: middle(values) for key, values in elbows.items()}, {key: middle(values) for key, values in tees.items()},
                        {key: float(np.median(values)) for key, values in reducers.items()})


def _collar(mesh: np.ndarray, end: np.ndarray, axis: np.ndarray, radius: float) -> float:
    """Radius of a fitting where the pipe enters it."""
    offset = mesh - end
    along = offset @ axis
    near = np.abs(along) < FACE_M
    return max(radius, float(np.linalg.norm(offset[near] - along[near, None] * axis, axis=1).max())) if near.any() else radius * BODY_RATIO


def minimum_leg(radius_m: float, sizes: FittingSizes) -> float:
    """Shortest distance between two corners of a pipe."""
    return 2 * sizes.elbow(radius_m).takeoff_m


def clean(points: Sequence[Point]) -> tuple[Point, ...]:
    """The line without points that do not turn it."""
    kept = [points[0]]
    for n in range(1, len(points) - 1):
        before, after = np.subtract(points[n], kept[-1]), np.subtract(points[n + 1], points[n])
        size = np.linalg.norm(before) * np.linalg.norm(after)
        if size < 1e-12 or before @ after >= STRAIGHT_COSINE * size:
            continue
        kept.append(points[n])
    return (*kept, points[-1])


def _line_distance(a: np.ndarray, b: np.ndarray, c: np.ndarray, d: np.ndarray) -> float:
    """The smallest distance between the straight pieces ab and cd."""
    def to_piece(point: np.ndarray, start: np.ndarray, end: np.ndarray) -> float:
        along = end - start
        return float(np.linalg.norm(start + along * np.clip((point - start) @ along / max(along @ along, 1e-18), 0, 1) - point))

    least = min(to_piece(a, c, d), to_piece(b, c, d), to_piece(c, a, b), to_piece(d, a, b))
    across = np.cross(b - a, d - c)
    if (size := float(across @ across)) > 1e-18:  # not parallel, so the nearest points may lie between the ends
        s, t = float(np.cross(c - a, d - c) @ across) / size, float(np.cross(c - a, b - a) @ across) / size
        if 0 <= s <= 1 and 0 <= t <= 1:
            least = min(least, abs(float((c - a) @ across)) / size**0.5)
    return least


def touches_itself(points: Sequence[Point], radius: float) -> bool:
    """Whether a pipe along these points runs into itself.  A small step to the side does not count."""
    pieces = [(np.asarray(a, float), np.asarray(b, float)) for a, b in zip(points, points[1:])]
    return any(_line_distance(*one, *two) < 2 * radius - ON_LINE_M for n, one in enumerate(pieces) for m, two in enumerate(pieces[n + 2:])
               if m or (one[1] - one[0]) @ (two[1] - two[0]) < 0)


def without_kinks(points: Sequence[Point]) -> np.ndarray:
    """A route without the points that lie on the straight line between their neighbours."""
    kept = [np.array(points[0], float)]
    for here, following in zip(np.array(points[1:-1], float).reshape(-1, 3), np.array(points[2:], float).reshape(-1, 3)):
        along = (following - kept[-1]) / np.linalg.norm(following - kept[-1])
        ahead = (here - kept[-1]) @ along
        if not (0 < ahead < np.linalg.norm(following - kept[-1]) and np.linalg.norm(here - kept[-1] - ahead * along) < ON_LINE_M):
            kept.append(here)
    return np.array([*kept, points[-1]], float)


def fit(tree: Sequence[PipeLine], ends: Sequence[tuple[Point, float]], sizes: FittingSizes) -> tuple[list[tuple[Point, Point, float]], list[Fitting]] | None:
    """Straight pipes and fittings of a tree, or None when two fittings would overlap or a turn is too sharp.

    Every line after the first ends on an earlier one.  ``ends`` holds the radius of the pipe that
    each open end meets.
    """
    lines = [(np.array(clean(points), dtype=float), radius) for points, radius in tree]
    point = lambda value: tuple(map(float, value))
    fittings: list[Fitting] = []
    marks: list[list[tuple[int, float, float, float]]] = [[] for _ in lines]  # leg, place on it, room needed before and after
    for n, (points, radius) in enumerate(lines):
        steps = np.diff(points, axis=0)
        lengths = np.linalg.norm(steps, axis=1)
        along = steps / lengths[:, None]
        before, after = 0.0, 0.0
        for index, side, tip in ((0, 1, points[0]), (len(along) - 1, -1, points[-1])):
            met = next((other for place, other in ends if np.linalg.norm(np.subtract(place, tip)) < 1e-4), radius)
            if n and side < 0:
                host = _host(lines[:n], tip)
                if host is None:
                    return None
                h, leg, place = host
                run, branch, body = sizes.tee(lines[h][1], radius)
                marks[h].append((leg, place, run, run))
                after = branch
                direction = np.diff(lines[h][0], axis=0)[leg]
                direction /= np.linalg.norm(direction)
                if abs(direction @ along[-1]) > -SHARPEST_COSINE:
                    return None
                corners = tip - direction * run, tip + direction * run, tip - along[-1] * branch
                mesh = np.concatenate([_tube(corners[:2], body), _tube((tip, corners[2]), sizes.elbow(radius).body_radius_m)])
                fittings.append(Fitting("tee", point(tip), tuple(map(point, corners)), lines[h][1], mesh, sizes.tee_is_derived(lines[h][1], radius), body))
            elif not _same(met, radius):
                length = sizes.reducer(met, radius)
                other = tip + side * along[index] * length
                fittings.append(Fitting("reducer", point((tip + other) / 2), (point(tip), point(other)), max(met, radius),
                                        _tube((tip, other), sizes.elbow(max(met, radius)).body_radius_m), sizes.reducer_is_derived(met, radius), sizes.elbow(max(met, radius)).body_radius_m))
                before, after = (length, after) if side > 0 else (before, length)
        size = sizes.elbow(radius)
        marks[n] += [(0, 0.0, 0.0, before), (len(along) - 1, float(lengths[-1]), after, 0.0)]
        for corner in range(1, len(along)):
            u, v = along[corner - 1], along[corner]
            if u @ v < SHARPEST_COSINE:
                return None
            marks[n] += [(corner - 1, float(lengths[corner - 1]), size.takeoff_m, 0.0), (corner, 0.0, 0.0, size.takeoff_m)]
            first, last = points[corner] - u * size.takeoff_m, points[corner] + v * size.takeoff_m
            # A smooth curve that touches both pipes.
            t = np.linspace(0, 1, ARC_PIECES + 1)[:, None]
            curve = (1 - t) ** 2 * first + 2 * t * (1 - t) * points[corner] + t**2 * last
            fittings.append(Fitting("elbow", point(points[corner]), (point(first), point(last)), radius, _tube(curve, size.body_radius_m), size.derived, size.body_radius_m))
    pipes = []
    for (points, radius), line in zip(lines, marks):
        steps = np.diff(points, axis=0)
        for leg, step in enumerate(steps):
            along = step / np.linalg.norm(step)
            stations = sorted((place, back, ahead) for number, place, back, ahead in line if number == leg)
            for (one, _, ahead), (two, back, _) in zip(stations, stations[1:]):
                if two - one < ahead + back - 1e-6:
                    return None
                if two - one - ahead - back > 1e-4:
                    pipes.append((point(points[leg] + along * (one + ahead)), point(points[leg] + along * (two - back)), radius))
    return pipes, fittings


def _tube(points: Sequence[np.ndarray], radius: float) -> np.ndarray:
    from .mesh_detours import tube_mesh  # that module uses this one

    return tube_mesh(points, radius)


def _host(lines: Sequence[tuple[np.ndarray, float]], tip: np.ndarray) -> tuple[int, int, float] | None:
    """The line, leg and place on which a branch ends."""
    for n, (points, _) in enumerate(lines):
        for leg, (a, b) in enumerate(zip(points, points[1:])):
            along = (b - a) / np.linalg.norm(b - a)
            place = float((tip - a) @ along)
            if -1e-6 <= place <= np.linalg.norm(b - a) + 1e-6 and np.linalg.norm(a + along * place - tip) < 1e-4:
                return n, leg, place
    return None
