"""Plan hangers along every level pipe and duct, and name the places where nothing above can carry one."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Collection, Iterator
from dataclasses import dataclass

import numpy as np

from .building_repair import Report, _neighbours
from .duct_runs import is_upright
from .engineering import Issue, Origins, Rules, Value, origins_of, use_of

STEP_M = 0.1
ROD_ROOM_M = 0.02  # the rods of a duct hang so far beside it
STRAIGHT = 0.94  # up to about 20 degrees
MOST_PAIRS = 500_000  # points times triangles at once, for the memory
CARRIERS = ("IfcBeam", "IfcSlab", "IfcRoof")
WALLS = ("IfcWall",)
PASSED = ("IfcCovering", "IfcOpening", "IfcSpace")  # a rod goes through a ceiling
STOREY_M = 1.0  # a pipe with something so far below it hangs in a room and does not lie in the ground
HALF = "; half of it at the end of a run: value chosen for this project, not from a standard"
ON_FLOOR_M = 0.15  # a pipe so little above a floor stands on it
JOINT_GAP_M = 0.6  # the longest fitting between two pipes of a run


@dataclass(frozen=True)
class Hanger:
    part_id: str
    position_m: tuple[float, float, float]  # on the axis of the pipe or duct
    carried_by: str
    rod_m: float  # from the top of the pipe or duct up to the part that carries it


@dataclass(frozen=True)
class Hangers:
    planned: tuple[Hanger, ...]
    runs: int
    issues: tuple[Issue, ...]
    checked_m: float
    in_ground_m: float  # below the lowest floor
    on_floor_m: float  # in the build-up of a floor or just above it
    upright_m: float  # upright pipes are held at the floors and not planned here
    no_value_m: float  # the rules have no distance for this material
    unknown_material: tuple[str, ...]  # planned with the shortest distance of all materials
    short_m: float  # runs so short that what they are joined to holds them
    without: frozenset[str]  # parts along which a hanger is missing


@dataclass(frozen=True)
class _Point:
    part: str
    at_m: float  # along the run
    position: np.ndarray
    carried_by: str  # empty if nothing carries
    rod_m: float
    blocked_by: str


def _runs(report: Report, parts: Collection[str]) -> Iterator[list[tuple[str, bool]]]:
    """Level parts that follow each other in a line through fittings or directly, each with whether it is passed from its start to its end."""
    joined = _neighbours((link.first, link.second) for link in report.links)
    ends = {name: (np.array(report.straights[name].start), np.array(report.straights[name].end)) for name in parts}
    following: dict[tuple[str, int], tuple[float, str, int]] = {}
    for name in sorted(parts):
        around = {other for near in joined.get(name, ()) for other in ({near} if near in parts else joined.get(near, ()) if report.services.get(near, ("",))[0] == "IfcFlowFitting" else ())} - {name}
        for other in sorted(around & set(parts)):
            gaps = [(float(np.linalg.norm(ends[name][one] - ends[other][two])), one, two) for one in (0, 1) for two in (0, 1)]
            gap, one, two = min(gaps)
            along, onward = ends[name][one] - ends[name][1 - one], ends[other][1 - two] - ends[other][two]
            turn = float(along @ onward / (np.linalg.norm(along) * np.linalg.norm(onward)))
            if gap <= JOINT_GAP_M and turn >= STRAIGHT and (turn, other) > following.get((name, one), (0.0, "", 0))[:2]:
                following[name, one] = turn, other, two
    # Two parts belong together if each is the best one to go on with for the other.
    mates = {end: (other, side) for end, (_, other, side) in following.items() if following.get((other, side), ("", "", 0))[1:] == end}
    seen: set[str] = set()
    for loose_only in (True, False):  # rings have no loose end
        for name in sorted(parts):
            side = next((side for side in (0, 1) if (name, side) not in mates), None if loose_only else 0)
            if name in seen or side is None:
                continue
            run = []
            while name not in seen:
                seen.add(name)
                run.append((name, side == 0))
                if (name, 1 - side) in mates:
                    name, side = mates[name, 1 - side]
            yield run


class _Above:
    """What is straight above a point."""

    def __init__(self, report: Report, reach_m: float) -> None:
        self.report, self.reach = report, reach_m
        self.names = [name for name in sorted(report.elements) if not report.elements[name][0].startswith(PASSED)]
        self.low = np.array([report.elements[name][2].min(axis=(0, 1)) for name in self.names]).reshape(-1, 3)
        self.high = np.array([report.elements[name][2].max(axis=(0, 1)) for name in self.names]).reshape(-1, 3)
        self.carrier = np.array([report.elements[name][0].startswith(CARRIERS) for name in self.names], dtype=bool)
        self.slab = np.array([report.elements[name][0].startswith("IfcSlab") for name in self.names], dtype=bool)
        self.building = np.array([not report.elements[name][0].startswith("IfcFlow") for name in self.names], dtype=bool)
        self.slabs = np.flatnonzero(self.slab).tolist()
        self.flat: dict[int, tuple[np.ndarray, ...]] = {}
        self.wall = np.array([report.elements[name][0].startswith(WALLS) for name in self.names], dtype=bool)

    def _triangles(self, number: int) -> tuple[np.ndarray, ...]:
        """Triangles that are not upright, seen from above: one corner, the edges from it, their area, and the box around each."""
        if number not in self.flat:
            a, b, c = (self.report.elements[self.names[number]][2][:, corner].astype(float) for corner in range(3))
            ab, ac = b - a, c - a
            area = ab[:, 0] * ac[:, 1] - ab[:, 1] * ac[:, 0]
            proper = np.abs(area) > 1e-12
            corners = np.stack([a, b, c], axis=1)[proper, :, :2]
            self.flat[number] = a[proper], ab[proper], ac[proper], area[proper], corners.min(axis=1), corners.max(axis=1)
        return self.flat[number]

    def _heights(self, points: np.ndarray, number: int) -> list[np.ndarray]:
        """For every point the heights at which the upright line through it cuts an element, from below."""
        a, ab, ac, area, low, high = self._triangles(number)
        near = ((low <= points[:, :2].max(axis=0) + 1e-4) & (high >= points[:, :2].min(axis=0) - 1e-4)).all(axis=1)
        a, ab, ac, area = a[near], ab[near], ac[near], area[near]
        found: list[np.ndarray] = []
        for start in range(0, len(points), step := max(1, MOST_PAIRS // max(1, len(a)))):
            x, y = (points[start:start + step, None, axis] + shift - a[:, axis] for axis, shift in ((0, 1.3e-5), (1, 0.7e-5)))  # not exactly on the edge between two triangles
            v, w = (x * ac[:, 1] - y * ac[:, 0]) / area, (ab[:, 0] * y - ab[:, 1] * x) / area
            hit = (v >= 0) & (w >= 0) & (v + w <= 1)
            height = a[:, 2] + v * ab[:, 2] + w * ac[:, 2]
            found += [np.sort(row[own]) for row, own in zip(height, hit)]
        return found

    def look(self, points: np.ndarray, tops: np.ndarray, own: Collection[str]) -> list[tuple[str, float, str]]:
        """For every point what carries a rod from there, the length of the rod, and what is in its way."""
        low, high = points.min(axis=0), points.max(axis=0)
        near = (self.low[:, :2] <= high[:2]).all(axis=1) & (self.high[:, :2] >= low[:2]).all(axis=1) & (self.low[:, 2] <= tops.max() + self.reach) & (self.high[:, 2] >= low[2])
        first = [(np.inf, "", False)] * len(points)
        held = [""] * len(points)
        for number in np.flatnonzero(near):
            if (name := self.names[number]) in own:
                continue
            for index, heights in enumerate(self._heights(points, number)):
                over = heights[heights > points[index, 2]]
                if len(over) % 2 and (self.wall[number] or self.slab[number]):
                    held[index] = name  # the pipe runs in this wall or floor
                elif len(over) and over[0] < first[index][0]:
                    first[index] = float(over[0]), name, bool(self.carrier[number])
        result = []
        for index, (height, name, carries) in enumerate(first):
            rod = max(0.0, height - tops[index])
            if held[index]:
                result.append((held[index], 0.0, ""))
            elif rod > self.reach:
                result.append(("", 0.0, ""))
            else:
                result.append((name, rod, "") if carries else ("", 0.0, name))
        return result

    def _slabs_at(self, point: np.ndarray) -> list[int]:
        return [number for number in self.slabs if (self.low[number, :2] <= point[:2]).all() and (self.high[number, :2] >= point[:2]).all()]

    def in_ground(self, point: np.ndarray) -> bool:
        """Whether a point lies below the lowest floor: a slab above it, no slab below, and no room below down to another part."""
        heights = [self.low[number, 2] for number in self._slabs_at(point)]
        if not heights or min(heights) <= point[2]:
            return False
        below = self.building & (self.low[:, :2] <= point[:2]).all(axis=1) & (self.high[:, :2] >= point[:2]).all(axis=1) & (self.high[:, 2] < point[2] - STOREY_M)
        return not below.any()

    def on_floor(self, point: np.ndarray, bottom: float) -> bool:
        """Whether a pipe lies in a floor or stands on it."""
        for number in self._slabs_at(point):
            if self.low[number, 2] <= point[2] and self.high[number, 2] >= bottom - ON_FLOOR_M:
                (heights,) = self._heights(point[None], number)
                under = heights[heights <= point[2]]
                if len(under) % 2 or len(under) and under[-1] >= bottom - ON_FLOOR_M:
                    return True
        return False


def _distance(report: Report, rules: Rules, name: str) -> tuple[Value | None, bool]:
    """The largest distance between hangers, and whether the material is known."""
    line, data = report.straights[name], report.data.get(name)
    inner = data.inner_m if data else None
    if use_of(report, name) == "air":
        return rules.value("hanger", "duct", line.width_m, inner), True
    if data and data.material:
        return rules.value("hanger", data.material, line.width_m, inner), True
    return rules.shortest("hanger", line.width_m, inner, but=("duct",)), False


def check_hangers(report: Report, rules: Rules, changed: Origins = {}, drawn: Hangers | None = None, kept: Origins = {}) -> Hangers:
    """Place hangers so that no two are farther apart than allowed and none is farther than half of that from the end of a run.

    A run that is shorter than half the distance is held by what it is joined to.  ``changed`` are the parts that a repair moved
    or laid anew.  What had no hanger in ``drawn``, the plan for the building as drawn, is not caused by it.
    ``kept`` are new pieces that lie where the old part was.
    """
    above = _Above(report, rules.hanger_reach_m)
    checked = ground = on_floor = upright = no_value = short = 0.0
    distance: dict[str, Value] = {}
    unknown, planned, issues, count = [], [], [], 0
    without: set[str] = set()
    for name, line in sorted(report.straights.items()):
        if name not in report.elements or use_of(report, name) == "unknown":
            continue
        length = float(np.linalg.norm(np.subtract(line.end, line.start)))
        if is_upright(report, name):
            upright += length
        elif above.in_ground(middle := np.add(line.start, line.end) / 2):
            ground += length
        elif above.on_floor(middle, middle[2] - (line.height_m if line.shape != "round" else line.width_m) / 2):
            on_floor += length
        else:
            value, known = _distance(report, rules, name)
            if value is None:
                no_value += length
                continue
            checked += length
            distance[name] = value
            if not known:
                unknown.append(name)
    for run in _runs(report, distance.keys()):
        count += 1
        allowed = min((distance[name] for name, _ in run), key=lambda value: value.value)
        points, reached, last = [], 0.0, None
        for name, forward in run:
            line = report.straights[name]
            start, stop = (np.array(line.start), np.array(line.end))[::1 if forward else -1]
            length = float(np.linalg.norm(stop - start))
            reached += float(np.linalg.norm(start - last)) if last is not None else 0.0
            last = stop
            number = max(1, round(length / STEP_M))
            on = start + ((np.arange(number) + 0.5) / number)[:, None] * (stop - start)
            along = (stop - start) / length
            half = (line.height_m if line.shape != "round" else line.width_m) / 2
            tops = on[:, 2] + half
            if use_of(report, name) == "air":  # one rod on each side
                aside = np.array([-along[1], along[0], 0.0]) / np.hypot(along[0], along[1]) * (line.width_m / 2 + ROD_ROOM_M)
                looks = [above.look(on + side * aside, tops, {name}) for side in (1, -1)]
                seen = [one if not one[0] else other if not other[0] else max(one, other, key=lambda item: item[1]) for one, other in zip(*looks)]
            else:
                seen = above.look(on, tops, {name})
            points += [_Point(name, reached + (index + 0.5) / number * length, position, *look) for index, (position, look) in enumerate(zip(on, seen))]
            reached += length
        if reached <= allowed.value / 2:
            short += reached
            continue
        carried = [point for point in points if point.carried_by]
        at, limit, chosen = 0.0, allowed.value / 2, []  # the first hanger may be half the distance away from the end
        gaps: list[tuple[float, float]] = []
        while reached - at > (allowed.value / 2 + STEP_M if chosen else 0):  # places are looked at every step only
            fits = [point for point in carried if at < point.at_m <= at + limit + 1e-9]
            if fits:
                chosen.append(fits[-1])
            elif later := next((point for point in carried if point.at_m > at), None):
                gaps.append((at, later.at_m))
                chosen.append(later)
            else:
                gaps.append((at, reached))
                break
            at, limit = chosen[-1].at_m, allowed.value
        planned += [Hanger(point.part, tuple(np.round(point.position, 3).tolist()), point.carried_by, round(point.rod_m, 3)) for point in chosen]
        for low, high in gaps:
            within = [point for point in points if low < point.at_m < high and not point.carried_by] or points
            blocked = Counter(point.blocked_by for point in within if point.blocked_by)
            middle = within[len(within) // 2]
            most = max(sorted(blocked), key=blocked.get, default="")
            code = "BLOCKED_ABOVE" if sum(blocked.values()) > len(within) / 2 else "NOTHING_ABOVE"
            parts = {point.part for point in within}
            without |= parts
            by_repair = bool(parts & changed.keys() or most in changed) and not (drawn and any(old in drawn.without for part in parts for old in origins_of(part, {**kept, **changed})))
            at_end = (low == 0) != (high == reached) or high - low <= allowed.value
            limit = allowed.value / 2 if at_end else allowed.value
            issues.append(Issue("hangers", code, middle.part, round(high - low, 3), limit, allowed.source + (HALF if at_end else ""), tuple(np.round(middle.position, 3).tolist()), round(high - low, 3),
                                most if code == "BLOCKED_ABOVE" else "", by_repair))
    return Hangers(tuple(planned), count, tuple(issues), checked, ground, on_floor, upright, no_value, tuple(unknown), short, frozenset(without))
