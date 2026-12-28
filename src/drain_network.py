"""Drains as branches with one way out, the fall of every piece, and the low points of vents.

Water has to run from every fixture to the way out by its own weight.  A branch is everything
between two upright pipes: pipes that are level or have some fall, and the fittings between them.
Files often leave out fittings, so pipe ends that point at each other count as joined.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from heapq import heappop, heappush
from typing import Literal

import numpy as np

from .building_repair import Pair, Report, Settings, _neighbours
from .duct_joints import END_M, joint_on
from .duct_runs import is_upright
from .ifc_network import Straight

MEET_M = 0.45  # pipes whose fitting is missing in the file end this close to each other
OFF_LINE_M = 0.01
LEVEL = 0.0005  # less fall than this is level
SAME_HEIGHT_M = 0.005
OUTLET_M = 1.0  # a pipe that leaves the building is at least this long; a cleaning opening is shorter
SAME_SIZE = 0.98
INLET_WORDS = re.compile(r"(floor|roof|area|balcony|terrace|deck|shower|trench|overflow)[ _-]*(drain|outlet)|gull(y|ies)\b|(boden|dach|flachdach|hof|balkon|terrassen|dusch|decken)[ _-]*(ablauf|einlauf|gully)", re.IGNORECASE)
STUB_M = 0.1  # a pipe shorter than this in plan counts as part of the fittings at its ends

Verdict = Literal["ok", "too flat", "level", "against the flow", "flow unknown"]
End = tuple[str, int]  # a pipe and 0 for its start or 1 for its end; a fitting has only 0


@dataclass(frozen=True)
class Branch:
    parts: frozenset[str]
    outlet: str | None  # the pipe through which the water leaves
    outlet_kind: Literal["down", "open", "unknown"]
    flows: Mapping[str, bool | None]  # for every pipe, whether water runs from its start to its end
    more_outlets: tuple[str, ...] = ()  # other pipes going down, to which a part of the branch falls as drawn


@dataclass(frozen=True)
class Piece:
    part: str
    fall: float  # in the direction of the flow
    needed: float
    verdict: Verdict


@dataclass(frozen=True)
class LowPoint:
    part: str
    position_m: tuple[float, float, float]


def least_fall(settings: Settings, diameter_m: float) -> float:
    return next(float(fall) for largest, fall in settings.least_fall if largest is None or diameter_m <= largest + 1e-9)


def _pipes(report: Report, services: Collection[str]) -> list[str]:
    return sorted(name for name, (kind, service, _) in report.services.items()
                  if kind == "IfcFlowSegment" and service in services and name in report.straights and name in report.elements)


class Joints:
    """What is joined to what, and at which end of a pipe."""

    def __init__(self, report: Report, services: Collection[str] = ("drain", "vent")) -> None:
        self.report, self.pipes = report, set(_pipes(report, services))
        self.others = {name: set(others) for name, others in _neighbours((link.first, link.second) for link in report.links).items()}
        self.end: dict[Pair, int | None] = {}  # None: in the middle of the pipe
        self.fittings = {name: self._service(name) for name, (kind, *_) in report.services.items() if kind == "IfcFlowFitting" and name in report.elements}
        self.meeting = self._meeting()
        for one, two in self.meeting:
            self.others.setdefault(one, set()).add(two)
            self.others.setdefault(two, set()).add(one)

    def _service(self, fitting: str) -> str:
        """A fitting between a drain and a vent has two services, so that its own is unknown.  It belongs to the drain."""
        service = self.report.services[fitting][1]
        around = {self.report.services[name][1] if name in self.report.services else "" for name in self.of(fitting)} - {"unknown"}
        return "drain" if service == "unknown" and "drain" in around and around <= {"drain", "vent"} else service

    def of(self, name: str) -> set[str]:
        return self.others.get(name, set())

    def end_at(self, pipe: str, other: str) -> int | None:
        if (pipe, other) not in self.end:
            low, high = joint_on(self.report, pipe, other)
            length = float(np.linalg.norm(np.subtract(self.report.straights[pipe].end, self.report.straights[pipe].start)))
            at_start, at_end = low <= END_M, high >= length - END_M
            self.end[pipe, other] = int(low + high > length) if at_start and at_end else 0 if at_start else 1 if at_end else None
        return self.end[pipe, other]

    def point(self, end: End) -> np.ndarray:
        line = self.report.straights[end[0]]
        return np.array(line.end if end[1] else line.start)

    def free_ends(self) -> list[End]:
        return [(name, side) for name in sorted(self.pipes) for side in (0, 1) if all(self.end_at(name, other) != side for other in self.of(name))]

    def _meeting(self) -> frozenset[Pair]:
        found, ends = set(), [(end, self.point(end), self.point(end) - self.point((end[0], 1 - end[1]))) for end in self.free_ends()]
        for number, ((one, side), a, along) in enumerate(ends):
            along = along / np.linalg.norm(along)
            for (two, other_side), b, other in ends[number + 1:]:
                gap = b - a
                if one == two or np.linalg.norm(gap) > MEET_M or self.report.file_of[one] != self.report.file_of[two] or self.report.services[one][1] != self.report.services[two][1]:
                    continue
                other = other / np.linalg.norm(other)
                if abs(along @ other) > 0.999:
                    meets = along @ other < 0 and np.linalg.norm(gap - (gap @ along) * along) < OFF_LINE_M and gap @ along > -OFF_LINE_M
                else:
                    (first, second), *_ = np.linalg.lstsq(np.stack([along, -other], axis=1), gap, rcond=None)
                    meets = min(first, second) > -OFF_LINE_M and np.linalg.norm(a + first * along - b - second * other) < OFF_LINE_M
                if meets:
                    found.add((min(one, two), max(one, two)))
                    self.end[one, two], self.end[two, one] = side, other_side
        return frozenset(found)


def meeting_ends(report: Report) -> frozenset[Pair]:
    """Pipes that belong together because their free ends point at each other, though the file has no fitting there."""
    return Joints(report).meeting


def _going_down(joints: Joints, parts: Collection[str]) -> dict[str, tuple[float, float, End]]:
    """Upright pipes that leave a branch downward, with their size, and the height and the place of the joint."""
    down = {}
    for name in sorted(parts):
        for other in sorted(joints.of(name) - set(parts)):
            if other in joints.pipes and is_upright(joints.report, other) and (side := joints.end_at(other, name)) is not None:
                if joints.point((other, side))[2] > joints.point((other, 1 - side))[2]:
                    at = joints.end_at(name, other) or 0 if name in joints.pipes else 0
                    down[other] = joints.report.straights[other].width_m, float(joints.point((other, side))[2]), (name, at)
    return down


def _beyond(joints: Joints, parts: Collection[str]) -> list[float]:
    """Heights at which a branch goes on in a valve, a pump, a bent pipe or another part whose own ways are not known.  Water may leave there."""
    report, found = joints.report, []
    for name in sorted(parts):
        for other in sorted(joints.of(name) - set(parts)):
            kind, service, _ = report.services.get(other, ("", "", ""))
            if other in report.elements and kind.startswith("IfcFlow") and kind != "IfcFlowTerminal" and service != "vent" and not (other in joints.pipes and is_upright(report, other)):
                side = joints.end_at(name, other) if name in joints.pipes else None
                found.append(float(joints.point((name, side))[2] if side is not None else report.elements[name][2][..., 2].mean()))
    return found


def _outlet(joints: Joints, parts: Collection[str], down: Mapping[str, tuple[float, float, End]]) -> tuple[str | None, Literal["down", "open", "unknown"], list[End]]:
    """The way out: the pipe that goes down, or else the long open end that leaves the building, and where it joins the branch."""
    lines = joints.report.straights
    pipes = [name for name in parts if name in joints.pipes]
    if down:
        lowest = min(height for _, height, _ in down.values()) + SAME_HEIGHT_M
        largest = max(size for size, height, _ in down.values() if height <= lowest)
        chosen = [name for name, (size, height, _) in down.items() if height <= lowest and size >= SAME_SIZE * largest]
        if len(chosen) == 1:
            return chosen[0], "down", [down[chosen[0]][2]]
        return None, "unknown", []
    if not pipes:
        return None, "unknown", []
    largest = max(lines[name].width_m for name in pipes)
    length = lambda name: float(np.linalg.norm(np.subtract(lines[name].end, lines[name].start)))
    free = [(length(end[0]), end) for end in joints.free_ends() if end[0] in parts]
    beyond = min(_beyond(joints, parts), default=np.inf)
    if beyond < np.inf:  # only a drawn fall can tell that the water does not leave there
        free = [(long, end) for long, end in free if joints.point(end)[2] < beyond - SAME_HEIGHT_M]
    ends = sorted(((long, end) for long, end in free if lines[end[0]].width_m >= SAME_SIZE * largest), reverse=True)
    if len(free) == 1 and ends or ends and ends[0][0] >= max(OUTLET_M, 2 * ends[1][0] if len(ends) > 1 else 0):
        return ends[0][1][0], "open", [ends[0][1]]
    lowest = sorted((float(joints.point(end)[2]), end) for _, end in ends)
    if len(lowest) > 1 and lowest[1][0] - lowest[0][0] > SAME_HEIGHT_M:
        return lowest[0][1][0], "open", [lowest[0][1]]
    return None, "unknown", []


def _distances(joints: Joints, parts: Collection[str], starts: Sequence[End], *, falling: bool = False) -> dict[End, float]:
    """How far the water runs from every pipe end and fitting to the way out; if asked, only over pipes that fall towards it."""
    reached: dict[End, float] = {}
    todo = [(0.0, start) for start in starts]
    while todo:
        distance, (name, side) = heappop(todo)
        if (name, side) in reached:
            continue
        reached[name, side] = distance
        if name in joints.pipes and (not falling or fall_of(joints.report.straights[name], side == 1) >= LEVEL):
            heappush(todo, (distance + float(np.linalg.norm(joints.point((name, 1)) - joints.point((name, 0)))), (name, 1 - side)))
        for other in joints.of(name) & set(parts):
            if name in joints.pipes and joints.end_at(name, other) not in (side, None):
                continue
            heappush(todo, (distance, (other, (joints.end_at(other, name) or 0) if other in joints.pipes else 0)))
    return reached


def read_branches(report: Report, joints: Joints | None = None) -> list[Branch]:
    """All branches of the drains, in the order of their first part."""
    joints = joints or Joints(report)
    rigid = {name for name, service in joints.fittings.items() if service == "drain"}
    rigid |= {name for name in joints.pipes if report.services[name][1] == "drain" and not is_upright(report, name)}
    branches, seen = [], set()
    for first in sorted(rigid):
        if first in seen:
            continue
        parts, todo = set(), [first]
        while todo:
            if (name := todo.pop()) not in parts:
                parts.add(name)
                todo += joints.of(name) & rigid
        seen |= parts
        down = _going_down(joints, parts)
        outlet, kind, starts = _outlet(joints, parts, down)
        distance = _distances(joints, parts, starts)
        flows = {name: distance[name, 0] > distance[name, 1] if (name, 0) in distance and (name, 1) in distance else None for name in sorted(parts & joints.pipes)}
        more = []
        for other, (_, _, start) in sorted(down.items() if outlet else ()):
            if other != outlet:
                falls = _distances(joints, parts, [start], falling=True)
                turned = {name: falls[name, 0] > falls[name, 1] for name, flow in flows.items() if (name, 0) in falls and (name, 1) in falls and flow != (falls[name, 0] > falls[name, 1])}
                if turned:
                    flows |= turned
                    more.append(other)
        branches.append(Branch(frozenset(parts), outlet, kind, flows, tuple(more)))
    return branches


def plan_length(line: Straight) -> float:
    return float(np.hypot(line.end[0] - line.start[0], line.end[1] - line.start[1]))


def fall_of(line: Straight, flows_to_end: bool = True) -> float:
    """Drop per metre in plan, along the flow."""
    step = np.subtract(line.end, line.start) * (1 if flows_to_end else -1)
    return float(-step[2] / max(np.hypot(step[0], step[1]), 1e-9))


def check_fall(report: Report, branches: Sequence[Branch]) -> list[Piece]:
    """The fall of every drain pipe that is neither upright nor a stub."""
    pieces = []
    for branch in branches:
        for name, flow in branch.flows.items():
            line = report.straights[name]
            if plan_length(line) < STUB_M:
                continue
            needed, fall = least_fall(report.settings, line.width_m), fall_of(line, flow is not False)
            if flow is None:
                fall = abs(fall)
            verdict: Verdict = "ok" if fall >= needed - LEVEL else "flow unknown" if flow is None else "against the flow" if fall < -LEVEL else "level" if fall < LEVEL else "too flat"
            pieces.append(Piece(name, fall, needed, verdict))
    return pieces


def inlets(report: Report, joints: Joints) -> set[str]:
    """Drains that sit in a floor or a roof, though the file calls them fittings: by their name, or as the only part on top of an upright pipe."""
    found = set()
    for name, service in joints.fittings.items():
        if service in ("drain", "vent") and name in report.elements:
            around = joints.of(name)
            on_top = [other for other in around if other in joints.pipes and is_upright(report, other) and (side := joints.end_at(other, name)) is not None
                      and joints.point((other, side))[2] > joints.point((other, 1 - side))[2]]
            if INLET_WORDS.search(report.elements[name][1]) or len(around) == 1 and on_top:
                found.add(name)
    return found


def low_points(report: Report, joints: Joints | None = None) -> list[LowPoint]:
    """Vents from which water cannot run back to a drain.  A vent that goes on where the file ends is not counted."""
    joints = joints or Joints(report)
    vents = {name for name, service in joints.fittings.items() if service == "vent"} | {name for name in joints.pipes if report.services[name][1] == "vent"}
    free = set(joints.free_ends())
    steps: dict[End, set[End]] = defaultdict(set)
    leaves = set()
    for name in vents:
        for other in joints.of(name):
            side = joints.end_at(name, other) or 0 if name in joints.pipes else 0
            if other in vents:
                steps[name, side].add((other, (joints.end_at(other, name) or 0) if other in joints.pipes else 0))
            elif joints.fittings.get(other) == "drain" or other in joints.pipes or other not in report.elements:
                leaves.add((name, side))
        if name in joints.pipes:
            for side in (0, 1):
                if joints.point((name, 1 - side))[2] <= joints.point((name, side))[2] + SAME_HEIGHT_M:
                    steps[name, side].add((name, 1 - side))
    found: dict[str, LowPoint] = {}
    for name in sorted(vents & joints.pipes):
        for side in (0, 1):
            reached, todo = set(), [(name, side)]
            while todo:
                if (end := todo.pop()) not in reached:
                    reached.add(end)
                    todo += steps[end]
            if reached & (leaves | free - {(name, side)}) or (name, side) in free and joints.point((name, side))[2] <= joints.point((name, 1 - side))[2]:
                continue
            lowest = min((end for end in reached if end[0] in joints.pipes), key=lambda end: (round(joints.point(end)[2] / SAME_HEIGHT_M), end))
            ends = [joints.point((lowest[0], side)) for side in (0, 1)]
            place = sum(ends) / 2 if abs(ends[1][2] - ends[0][2]) <= SAME_HEIGHT_M else joints.point(lowest)  # a level pipe holds water over its whole length
            found.setdefault(lowest[0], LowPoint(lowest[0], tuple(place.round(3).tolist())))
    return [found[name] for name in sorted(found)]
