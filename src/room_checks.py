"""Check that there is room for insulation around the pipes."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass

import numpy as np

from .building_repair import Pair, Report, _neighbours
from .engineering import Issue, Rules, Value, use_of
from .mesh_routing import inside_mesh, surface_distance

STEP_M = 0.05
EXACT_M = 0.001  # the shapes of round pipes are polygons, so smaller differences mean nothing
JOINED_STEPS = 3  # a pipe, its fitting, the next pipe and the fitting there meet each other anyway
CROSSED = ("IfcWall", "IfcSlab", "IfcRoof", "IfcCovering", "IfcCurtainWall", "IfcPlate", "IfcMember", "IfcOpening")


@dataclass(frozen=True)
class Room:
    checked_m: Mapping[str, float]  # length of the pipes by use
    short_m: Mapping[str, float]
    no_value_m: Mapping[str, float]  # length of the pipes for which the rules have no thickness
    issues: tuple[Issue, ...]


def insulation_of(report: Report, rules: Rules, name: str, table: str = "insulation") -> Value | None:
    if name not in report.data and name not in report.straights:
        return None
    line = report.straights[name]
    if line.shape != "round":
        return None
    data = report.data.get(name)
    return rules.value(table, use_of(report, name), line.width_m, data.inner_m if data else None)


def _reached(joined: Mapping[str, set[str]], name: str) -> set[str]:
    seen, edge = {name}, {name}
    for _ in range(JOINED_STEPS):
        edge = {other for part in edge for other in joined.get(part, ())} - seen
        seen |= edge
    return seen


def check_room(report: Report, rules: Rules, changed: Collection[str] = (), before: Collection[Pair] = ()) -> Room:
    """Measure along every pipe with insulation how far the next part is.

    ``changed`` are the parts that a repair moved or laid anew, ``before`` the pairs of parts that were too close as drawn.
    """
    names = sorted(report.elements)
    low = np.array([report.elements[name][2].min(axis=(0, 1)) for name in names]).reshape(-1, 3)
    high = np.array([report.elements[name][2].max(axis=(0, 1)) for name in names]).reshape(-1, 3)
    joined = _neighbours((link.first, link.second) for link in report.links)
    pipes = {name: line for name, line in sorted(report.straights.items()) if name in report.elements and line.shape == "round" and use_of(report, name) not in ("unknown", "air")}
    thickness = {name: value for name in pipes if (value := insulation_of(report, rules, name))}
    in_floor = {name: value for name in thickness if (value := insulation_of(report, rules, name, "insulation_in_floor"))}
    slabs = [number for number, name in enumerate(names) if in_floor and report.elements[name][0] == "IfcSlab"]
    thickest = max((value.value for value in thickness.values()), default=0.0)
    checked: dict[str, float] = defaultdict(float)
    short, no_value, issues = defaultdict(float), defaultdict(float), []
    for name, line in pipes.items():
        use, start, stop = use_of(report, name), np.array(line.start), np.array(line.end)
        length = float(np.linalg.norm(stop - start))
        if name not in thickness:
            no_value[use] += length
            continue
        checked[use] += length
        free = rules.value("gap", use, line.width_m)
        count = max(1, int(np.ceil(length / STEP_M)))
        points = start + (np.arange(count)[:, None] + 0.5) / count * (stop - start)
        room = free.value if free else 0.0
        radius, cap = line.width_m / 2, line.width_m / 2 + thickness[name].value + room + thickest
        near = ((low <= points.max(axis=0) + cap) & (high >= points.min(axis=0) - cap)).all(axis=1)
        beside = _reached(joined, name)
        sunk = np.zeros(count, dtype=bool)  # points in the build-up of a floor
        if name in in_floor:
            for number in slabs:
                if near[number]:
                    sunk |= inside_mesh(points, report.elements[names[number]][2])
        around = lambda part: np.where(sunk & (part in in_floor), in_floor[part].value if part in in_floor else 0.0, thickness[part].value)
        needed = around(name) + room
        lack, limit, gap, by = np.zeros(count), np.zeros(count), np.zeros(count), [""] * count  # at every point the part that lacks most room
        for number in np.flatnonzero(near):
            if (other := names[number]) in beside:
                continue
            mesh = report.elements[other][2]
            both = needed + (around(other) if other in thickness else 0.0)
            distance = surface_distance(points, mesh, radius + float(both.max())) - radius
            if report.elements[other][0].startswith(CROSSED) and (distance.min() < 0 or inside_mesh(points, mesh).any()):
                continue
            for at in np.flatnonzero(both - distance > np.maximum(lack, EXACT_M)):
                lack[at], limit[at], gap[at], by[at] = both[at] - distance[at], both[at], max(0.0, distance[at]), other
        short[use] += length * float(np.count_nonzero(lack)) / count
        edges = np.flatnonzero(np.diff(np.concatenate([[0], lack > 0, [0]]).astype(int)))
        for first, last in zip(edges[::2], edges[1::2]):
            worst = first + int(np.argmax(lack[first:last]))
            own = in_floor[name] if sunk[worst] and name in in_floor else thickness[name]
            source = own.source + (f"; free space of {round(1000 * room)} mm: {free.source}" if free else "")
            by_repair = (name in changed or by[worst] in changed) and (name, by[worst]) not in before
            issues.append(Issue("room", "NO_ROOM_FOR_INSULATION", name, round(float(gap[worst]), 4), round(float(limit[worst]), 4), source, tuple(np.round(points[worst], 3).tolist()),
                                round(length * (last - first) / count, 3), by[worst], by_repair=by_repair))
    return Room(dict(checked), dict(short), dict(no_value), tuple(issues))
