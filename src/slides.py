"""Slide the ducts or drains around a clash aside where no new height helps.

Only the parts that have to come along move.  The slide ends at a duct or pipe that runs in its direction,
which gets longer or shorter, at a flexible duct, or in a straight part across it that has room for two bends.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

import numpy as np

from .building_repair import Pair, Report, _neighbours, surface_clashes
from .duct_joints import END_M, between, joint_on
from .duct_moves import hose_lift, new_clashes, offset_mesh
from .duct_runs import NEVER_STOPS, NOT_BEYOND, RIGID, STUB_M, Offset, RunPolicy, blocked_shifts, hose_ends, offset_size
from .ifc_network import Straight
from .pieces import after_slide, cut_pairs, names_of, whole_part

UP = np.array([0.0, 0.0, 1.0])
WALLS = ("IfcWall", "IfcCurtainWall")
MOST_PARTS = 60  # that move together
ROUNDS = 4  # a slide can make room for another one
NEAR_M = 2.0  # a slide this close to a clash can make room there
PUSHES = 4  # times that more ducts are taken along, because they are in the way
TRIES = 8  # distances that are drawn exactly before a way is given up
ALONG, ACROSS = 0.9998, 0.0175  # cosines: one degree
SLOPED = 0.1
OFFSET_PRICE, PART_PRICE = 0.15, 0.005  # in metres of movement


@dataclass(frozen=True)
class Slide:
    """Parts that move the same way.  Lengths are along each part, from its start."""

    direction: tuple[float, float, float]
    shift_m: float
    whole: tuple[str, ...]  # parts that move in one piece
    offsets: tuple[Offset, ...]  # in straight ducts that move on one side of it only, or between two
    ends: tuple[tuple[str, str, int], ...]  # ducts that get another length or shape: kind, and which end moves

    @property
    def parts(self) -> set[str]:
        return {*self.whole, *(offset.part for offset in self.offsets), *(name for name, _, _ in self.ends)}


@dataclass
class _Group:
    whole: set[str]
    partly: dict[str, tuple[float, float, bool, bool]]  # where a straight duct moves, and on which sides an offset follows
    ends: dict[str, tuple[str, int]]


def section(mesh: np.ndarray, line: Straight, direction: np.ndarray) -> Straight | None:
    """The same duct with the side that faces the direction as its height, or None if its sides stand askew to it."""
    if line.shape == "round":
        return line
    along = np.subtract(line.end, line.start) / np.linalg.norm(np.subtract(line.end, line.start))
    points = mesh.reshape(-1, 3)
    wide, deep = (float(np.ptp(points @ axis)) for axis in (np.cross(direction, along), direction))
    return replace(line, width_m=wide, height_m=deep) if abs(wide * deep - line.width_m * line.height_m) < 0.02 * wide * deep else None


def _depth(line: Straight) -> float:
    return line.width_m if line.shape == "round" else line.height_m


def _length(line: Straight) -> float:
    return float(np.linalg.norm(np.subtract(line.end, line.start)))


def _axis(line: Straight) -> np.ndarray:
    return np.subtract(line.end, line.start) / _length(line)


def _way(line: Straight) -> np.ndarray:
    """The direction of a straight part, in plan if it is nearly level: a drain has some fall."""
    axis = _axis(line)
    return np.array([axis[0], axis[1], 0.0]) / np.hypot(*axis[:2]) if abs(axis[2]) < SLOPED else axis


def frame_of(direction: np.ndarray) -> np.ndarray:
    """Rows: two directions across, and the given one."""
    side = np.cross(UP, direction) if abs(direction[2]) < 0.9 else np.array([1.0, 0.0, 0.0])
    return np.array([side, np.cross(direction, side), direction])


class Slides:
    """The building with all slides so far.  A part that was cut goes on as its pieces."""

    drains = False  # drains only move aside, because of their fall; their open ends stay, and a part without a line is not flexible

    def __init__(self, report: Report, policy: RunPolicy, parts: Collection[str], unsure: Collection[Pair], frozen: Collection[str] = (), covers: Collection[Pair] = ()) -> None:
        self.report, self.policy, self.parts, self.frozen = report, policy, set(parts), set(frozen)
        for link in (*report.links, *report.uncertain):  # what has no shape stays, and holds the parts that are joined to it
            self.frozen |= {one for one, two in ((link.first, link.second), (link.second, link.first)) if two not in report.elements}
        self.loose = list(unsure)
        self._join()
        self.places: dict[Pair, tuple[float, float]] = {}
        self.covers: dict[str, set[str]] = defaultdict(set)
        for part, cover in covers:
            self.covers[part].add(cover)
        skip = tuple(kind for kind in NEVER_STOPS if kind not in WALLS)
        self.bodies = {name: item[2] for name, item in report.elements.items() if not item[0].startswith(skip)}
        self.names = np.array(sorted(self.bodies), dtype=object)
        self.low = np.array([self.bodies[name].min(axis=(0, 1)) for name in self.names]).reshape(-1, 3)
        self.high = np.array([self.bodies[name].max(axis=(0, 1)) for name in self.names]).reshape(-1, 3)
        self.moved: set[str] = set()  # drains that moved stay where they are then
        self.way: dict[str, np.ndarray] = {}  # how far each part went in all its slides
        self.around: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}

    def _join(self) -> None:
        """Who is joined to whom."""
        there = lambda pairs: _neighbours(pair for pair in pairs if pair[0] in self.report.elements and pair[1] in self.report.elements)
        self.joined = there((link.first, link.second) for link in self.report.links)
        self.unsure = there([*((link.first, link.second) for link in self.report.uncertain), *self.loose])  # parts that may be joined
        self.stored: dict[str, list[Any]] = defaultdict(list)  # every link of a part
        for link in (*self.report.links, *self.report.uncertain):
            self.stored[link.first].append(link)
            self.stored[link.second].append(link)

    def put(self, slide: Slide, meshes: Mapping[str, Sequence[np.ndarray]]) -> set[str]:
        """Carry out a slide.  Gives the names of all parts and pieces that changed."""
        before = self.report
        self.report, cuts = after_slide(before, slide, meshes)
        shift, changed = slide.shift_m * np.array(slide.direction), {name for name in meshes if name not in cuts}
        for name in slide.whole:
            self.way[name] = self.way.get(name, 0.0) + shift
        for part, pieces in cuts.items():
            names, offsets = names_of(part, pieces)
            changed |= {*names, *offsets}
            far = [next(offset for offset in slide.offsets if offset.part == part).from_m, *(offset.to_m for offset in slide.offsets if offset.part == part)]
            for name, moved in [*zip(names, far), *((name, slide.shift_m) for name in offsets)]:
                self.way[name] = self.way.get(part, 0.0) + moved * np.array(slide.direction)
                self.covers[name] = self.covers.get(part, set())
            self.parts |= {*names, *offsets}
            self.parts.discard(part)
            del self.bodies[part]
        if cuts:
            self.loose = cut_pairs(before, cuts, self.loose)
            self._join()
        keep = ~np.isin(self.names, [*meshes])
        new = sorted(changed)
        self.bodies |= {name: self.report.elements[name][2] for name in new}
        self.names = np.concatenate([self.names[keep], np.array(new, dtype=object)])
        self.low = np.concatenate([self.low[keep], [self.bodies[name].min(axis=(0, 1)) for name in new]])
        self.high = np.concatenate([self.high[keep], [self.bodies[name].max(axis=(0, 1)) for name in new]])
        if self.drains:
            self.moved |= changed
        self.around.clear()
        self.places = {pair: place for pair, place in self.places.items() if not set(pair) & (changed | meshes.keys())}
        return changed

    def near_enough(self, group: _Group, shift: np.ndarray) -> bool:
        """Whether no part gets farther from its place than allowed, over all slides."""
        ways = [self.way[name] + shift for name in (*group.whole, *group.partly) if name in self.way]
        return all(max(float(np.hypot(*way[:2])), abs(float(way[2]))) <= self.policy.farthest_m + 1e-6 for way in ways)

    def near(self, low: np.ndarray, high: np.ndarray) -> list[str]:
        return list(map(str, self.names[((self.low < high) & (self.high > low)).all(axis=1)]))

    def beside(self, name: str, low: np.ndarray, high: np.ndarray) -> list[str]:
        """As ``near``, for a part that is still where it was and a box within its reach."""
        if name not in self.around:
            mesh, reach = self.bodies[name], self.policy.farthest_m + 2 * self.policy.clearance_m
            within = ((self.low < mesh.max(axis=(0, 1)) + reach) & (self.high > mesh.min(axis=(0, 1)) - reach)).all(axis=1)
            self.around[name] = self.names[within], self.low[within], self.high[within]
        names, lows, highs = self.around[name]
        return list(map(str, names[((lows < high) & (highs > low)).all(axis=1)]))

    def place(self, name: str, other: str) -> tuple[float, float]:
        if (name, other) not in self.places:
            self.places[name, other] = joint_on(self.report, name, other)
        return self.places[name, other]

    # -- which parts come along

    def directions(self, part: str) -> list[np.ndarray]:
        """Across and along the ducts at a part, and up, all both ways."""
        found: list[np.ndarray] = []
        for name in sorted({part, *self.joined.get(part, ())}):
            if (line := self.report.straights.get(name)) and name in self.parts:
                axis = _axis(line)
                if np.hypot(*axis[:2]) > 0.5:
                    flat = np.array([axis[0], axis[1], 0.0]) / np.hypot(*axis[:2])
                    found += [flat, np.array([-flat[1], flat[0], 0.0])]
        found = found or [np.array([1.0, 0, 0]), np.array([0, 1.0, 0])]
        kept: list[np.ndarray] = []
        for way in found:
            if not any(abs(way @ other) > ALONG for other in kept):
                kept.append(way)
        return [sign * way for way in (*kept, *([] if self.drains else [UP])) for sign in (1.0, -1.0)]

    def group(self, part: str, clash: tuple[float, float] | None, direction: np.ndarray, rise: float, offsets: bool, also: Mapping[str, tuple[float, float] | None] = {}) -> _Group | None:
        """What moves with a part, or None if something that stays is joined to it.  ``also`` are other parts that come along, and where."""
        report, group = self.report, _Group(set(), {}, {})
        todo: list[tuple[str, tuple[float, float] | None, str]] = [*((name, at, "") for name, at in also.items()), (part, clash, "")]
        while todo:
            name, at, by = todo.pop()
            if name in group.whole or not by and name in group.partly and name in also:
                continue
            if name in self.frozen or name in self.moved or name not in self.parts or len(group.whole) + len(group.partly) > MOST_PARTS:
                return None
            line, kind = report.straights.get(name), report.services[name][0]
            if kind != "IfcFlowSegment" and kind not in RIGID:
                return None
            others = sorted(self.joined.get(name, set()) - {by})
            if kind == "IfcFlowSegment" and line is None:  # a flexible duct
                if self.drains or not by or name == part or name in group.ends:
                    return None  # also where it only touches: nothing says which of its ends would follow
                group.ends[name] = ("flexible", 0)
                continue
            along = line is not None and kind == "IfcFlowSegment" and abs(_way(line) @ direction) > ALONG
            if along and by and name not in group.ends:
                low, high = self.place(name, by)
                end = 0 if low <= END_M else 1 if high >= _length(line) - END_M else None
                if end is not None and self._can_change(name, line, by, end, rise * float(_way(line) @ direction)):
                    group.ends[name] = ("straight", end)
                    continue
            group.ends.pop(name, None)  # it is moved from both ends
            if name in group.partly:
                return None
            if offsets and at is not None and line is not None and kind == "IfcFlowSegment" and abs(_way(line) @ direction) < ACROSS and (turned := section(report.elements[name][2], line, direction)):
                joints = sorted((self.place(name, other), other) for other in {*others, *self.unsure.get(name, ())})
                need, length = offset_size(rise, _depth(turned))[0] + 2 * STUB_M, _length(line)
                low, high, sides = *at, []
                for towards in (-1, 1):
                    edge, cut = (low if towards < 0 else high), False
                    for (start, end), other in (joints[::-1] if towards < 0 else joints):
                        gap = edge - end if towards < 0 else start - edge
                        if (end if towards < 0 else -start) > (edge if towards < 0 else -edge) + 1e-9:  # within or on the other side
                            edge = min(edge, start) if towards < 0 else max(edge, end)
                            continue
                        if gap >= need:
                            cut = True
                            break
                        edge = start if towards < 0 else end
                    if not cut and (edge if towards < 0 else length - edge) >= need:
                        cut = True
                    sides.append((edge, cut))
                (low, cut_low), (high, cut_high) = sides
                if self._hangs(name, line, direction, (not cut_low, not cut_high)):
                    return None
                if cut_low or cut_high:
                    low, high = (low if cut_low else 0.0), (high if cut_high else length)
                    group.partly[name] = low, high, cut_low, cut_high
                    for (start, end), other in joints:
                        if end >= low - 1e-9 and start <= high + 1e-9 and other != by:
                            todo.append((other, self._at(other, name), name) if other in others else (other, None, ""))
                    continue
            if line is not None and kind == "IfcFlowSegment" and self._hangs(name, line, direction, (True, True)):
                return None
            group.whole.add(name)
            todo += [(other, self._at(other, name), name) for other in others]
            todo += [(other, None, "") for other in sorted(self.unsure.get(name, set()) - {*others, by})]  # it may be joined: both move in one piece
        return group

    def accepts(self, slide: Slide) -> bool:
        """Further rules for one kind of parts."""
        return True

    def _hangs(self, name: str, line: Straight, direction: np.ndarray, moving: tuple[bool, bool]) -> bool:
        """Whether an open end would move that goes on at the same place on another floor: that of an upright part, or of any drain."""
        if not self.drains and abs(_axis(line)[2]) < ALONG:
            return False
        joints = [self.place(name, other) for other in self.joined.get(name, set()) | self.unsure.get(name, set())]
        return moving[0] and not any(low <= END_M for low, _ in joints) or moving[1] and not any(high >= _length(line) - END_M for _, high in joints)

    def _at(self, name: str, other: str) -> tuple[float, float] | None:
        return self.place(name, other) if name in self.report.straights else None

    def _can_change(self, name: str, line: Straight, by: str, end: int, growth: float) -> bool:
        """Whether a duct may get longer or shorter at one end."""
        if name in self.frozen or name in self.moved:
            return False
        room = (growth if end else -growth) + _length(line)
        others = [self.place(name, other) for other in (self.joined.get(name, set()) | self.unsure.get(name, set())) - {by}]
        taken = [(high if end else _length(line) - low) for low, high in others]
        ends = [low <= END_M if end else high >= _length(line) - END_M for low, high in others]
        return room >= max([self.policy.shortest_upright_m, *(at + STUB_M for at, far in zip(taken, ends) if not far)]) or growth * (1 if end else -1) > 0 and all(ends)

    # -- shapes

    def slide_of(self, group: _Group, direction: np.ndarray, shift: float) -> Slide:
        offsets = []
        for name, (low, high, cut_low, cut_high) in sorted(group.partly.items()):
            line = section(self.report.elements[name][2], self.report.straights[name], direction)
            size, angle = offset_size(shift, _depth(line))
            angle = float(np.radians(round(float(np.degrees(angle)), 5)))
            if cut_low:
                offsets.append(Offset(name, round(low - STUB_M - size, 5), round(size, 5), 0.0, shift, angle))
            if cut_high:
                offsets.append(Offset(name, round(high + STUB_M, 5), round(size, 5), shift, 0.0, angle))
        return Slide(tuple(np.round(direction, 9).tolist()), round(shift, 5), tuple(sorted(group.whole)), tuple(offsets), tuple((name, kind, end) for name, (kind, end) in sorted(group.ends.items())))


def end_of_hose(report: Report, hose: str, slide: Slide) -> str:
    """The part of a slide that a flexible duct follows."""
    return min(other for link in report.links if hose in (link.first, link.second) for other in {link.first, link.second} - {hose} if other in slide.parts)


def slide_meshes(report: Report, slide: Slide) -> dict[str, list[np.ndarray]]:
    """The new shape of every part: its straight pieces in their order, then its offsets."""
    way, new = np.array(slide.direction), {}
    for name in slide.whole:
        new[name] = [report.elements[name][2] + slide.shift_m * way]
    offsets: dict[str, list[Offset]] = defaultdict(list)
    for offset in slide.offsets:
        offsets[offset.part].append(offset)
    for name, own in offsets.items():
        mesh, line = report.elements[name][2], report.straights[name]
        starts, ends = [0.0, *(item.start_m + item.length_m for item in own)], [*(item.start_m for item in own), _length(line)]
        shifts = [own[0].from_m, *(item.to_m for item in own)]
        new[name] = [between(mesh, line, low, high) + shift * way for low, high, shift in zip(starts, ends, shifts)]
        new[name] += [offset_mesh(section(mesh, line, way), item, way) for item in own]
    for name, kind, end in slide.ends:
        mesh = report.elements[name][2]
        if kind == "straight":
            line = report.straights[name]
            at = (mesh - np.array(line.start)) @ _axis(line)
            new[name] = [mesh + ((at > _length(line) / 2) == bool(end))[..., None] * slide.shift_m * way]
        else:
            new[name] = [mesh + hose_lift(mesh, hose_ends(report, name, end_of_hose(report, name, slide)), slide.shift_m, 0.0)[..., None] * way]
    return new


def find_slide(slides: Slides, pair: Pair) -> tuple[Slide, dict[str, list[np.ndarray]]] | None:
    """The cheapest slide that takes a clash away and brings no new one."""
    report, policy, ways = slides.report, slides.policy, []
    steps = np.arange(1, round(policy.farthest_m / policy.step_m) + 1) * policy.step_m
    for part, other in (pair, pair[::-1]):
        if part not in slides.parts or other not in slides.bodies:
            continue
        line, clash = report.straights.get(part), None
        if line:
            at = (report.elements[other][2].reshape(-1, 3) - np.array(line.start)) @ _axis(line)
            clash = float(np.clip(at.min() - policy.clearance_m, 0, _length(line))), float(np.clip(at.max() + policy.clearance_m, 0, _length(line)))
        for direction in slides.directions(part):
            frame = frame_of(direction)
            stops = blocked_shifts(report.elements[part][2] @ frame.T, slides.bodies[other] @ frame.T, policy.least_clearance_m)
            for shift in steps:
                if ((stops[:, 0] < shift - 1e-6) & (stops[:, 1] > shift + 1e-6)).any():
                    continue
                for offsets in (False, True):
                    group = slides.group(part, clash, direction, float(shift), offsets)
                    if group is None or offsets and not group.partly or not slides.near_enough(group, float(shift) * direction):
                        continue
                    ways.append((_price(group, float(shift)), len(ways), group, direction, float(shift), part, other, clash, offsets))
    for clearance in dict.fromkeys((policy.clearance_m, policy.least_clearance_m)):
        tries: dict[tuple, int] = defaultdict(int)
        for _, _, group, direction, shift, part, other, *_ in sorted(ways, key=lambda item: item[:2]):
            key = tuple(sorted(group.whole)), tuple(sorted(group.partly)), tuple(direction)
            if tries[key] >= TRIES or not clear(slides, group, direction, shift, clearance):
                continue
            tries[key] += 1
            slide = slides.slide_of(group, direction, shift)
            if not slides.accepts(slide):
                continue
            meshes = slide_meshes(report, slide)
            if fits(slides, meshes, (part, other)):
                return slide, meshes
    return None if slides.drains else _find_push(slides, ways)


def _find_push(slides: Slides, ways: Sequence[tuple]) -> tuple[Slide, dict[str, list[np.ndarray]]] | None:
    """A slide that takes along other ducts that are in its way."""
    found = []
    for number, (_, _, _, direction, shift, part, other, clash, offsets) in enumerate(ways):
        also: dict[str, tuple[float, float] | None] = {}
        for _ in range(PUSHES):
            group = slides.group(part, clash, direction, shift, offsets, also)
            if group is None or not slides.near_enough(group, shift * direction):
                break
            blocked = in_way(slides, group, direction, shift, slides.policy.least_clearance_m, movable=slides.parts)
            if not blocked and also:
                found.append((_price(group, shift), number, group, direction, shift, (part, other)))
            if not blocked or other in blocked or not blocked.keys() <= slides.parts or blocked.keys() & also.keys():
                break
            also |= {name: _stretch(slides, name, box) for name, box in blocked.items()}
    tries: dict[tuple, int] = defaultdict(int)
    for _, _, group, direction, shift, pair in sorted(found, key=lambda item: item[:2]):
        key = tuple(sorted(group.whole)), tuple(sorted(group.partly)), tuple(direction)
        if tries[key] < TRIES:
            tries[key] += 1
            slide = slides.slide_of(group, direction, shift)
            meshes = slide_meshes(slides.report, slide)
            if fits(slides, meshes, pair):
                return slide, meshes
    return None


def _price(group: _Group, shift: float) -> float:
    return shift + OFFSET_PRICE * sum(low + high for _, _, low, high in group.partly.values()) + PART_PRICE * (len(group.whole) + len(group.partly))


def _stretch(slides: Slides, name: str, box: np.ndarray) -> tuple[float, float] | None:
    """Where along a part a box is beside it."""
    if (line := slides.report.straights.get(name)) is None:
        return None
    corners = np.array([[x, y, z] for x in box[:, 0] for y in box[:, 1] for z in box[:, 2]])
    at, gap = (corners - np.array(line.start)) @ _axis(line), slides.policy.clearance_m
    return float(np.clip(at.min() - gap, 0, _length(line))), float(np.clip(at.max() + gap, 0, _length(line)))


def clear(slides: Slides, group: _Group, direction: np.ndarray, shift: float, clearance: float) -> bool:
    """A quick look whether the parts have their clearance at the new place, and do not get there through a wall, a ceiling or a floor."""
    return not in_way(slides, group, direction, shift, clearance, movable=())


def in_way(slides: Slides, group: _Group, direction: np.ndarray, shift: float, clearance: float, *, movable: Collection[str]) -> dict[str, np.ndarray]:
    """What is in the way of parts that move, each with the box in which they pass.  The first one that is not ``movable`` ends the look."""
    found: dict[str, np.ndarray] = {}
    air, frame = group.whole | group.partly.keys() | group.ends.keys(), frame_of(direction)
    pieces = [(name, slides.bodies[name]) for name in sorted(group.whole)]
    pieces += [(name, between(slides.bodies[name], slides.report.straights[name], low, high)) for name, (low, high, _, _) in sorted(group.partly.items())]
    for name, mesh in pieces:
        ends = np.stack([mesh.min(axis=(0, 1)), mesh.max(axis=(0, 1)), mesh.min(axis=(0, 1)) + shift * direction, mesh.max(axis=(0, 1)) + shift * direction])
        skip = air | slides.joined.get(name, set()) | slides.covers.get(name, set())
        box = np.array([ends.min(axis=0), ends.max(axis=0)])
        for other in slides.beside(name, box[0] - clearance, box[1] + clearance):
            if other in skip:
                continue
            stops = blocked_shifts(mesh @ frame.T, slides.bodies[other] @ frame.T, clearance)
            closed = slides.report.elements[other][0].startswith((*WALLS, *NOT_BEYOND))
            if len(touched := stops[(stops[:, 0] < 0) & (stops[:, 1] > 0)]):  # as close as this before
                deep = float(np.ptp(mesh @ direction))
                stays = closed and any(low + high > 0 and not (low < -deep and high > deep) for low, high in touched)  # it lies against this one, and would go through it
            else:
                stays = ((stops[:, 0] < shift - 1e-6) & ((stops[:, 1] > shift + 1e-6) | closed & (stops[:, 0] >= 0))).any()
            if stays:
                before = found.get(other, box)
                found[other] = np.array([np.minimum(before[0], box[0]), np.maximum(before[1], box[1])])
                if other not in movable:
                    return found
    return found


def fits(slides: Slides, meshes: Mapping[str, list[np.ndarray]], pair: Pair) -> bool:
    """Whether the clash is gone and nothing new is cut."""
    part, other = pair
    against = meshes.get(other, [slides.bodies[other]])
    if any(surface_clashes({"one": one}, {"two": two}) for one in meshes[part] for two in against):
        return False
    points = np.concatenate([mesh for pieces in meshes.values() for mesh in pieces])
    near = set(slides.near(points.min(axis=(0, 1)), points.max(axis=(0, 1)))) | meshes.keys()
    for name, pieces in meshes.items():
        for wall in near:
            if slides.report.elements[wall][0].startswith(WALLS) and surface_clashes({str(n): piece for n, piece in enumerate(pieces)}, {wall: slides.bodies[wall]}) and not surface_clashes({name: slides.bodies[name]}, {wall: slides.bodies[wall]}):
                return False
    elements = {name: (*slides.report.elements[name][:2], slides.bodies[name]) for name in near}
    links = list({id(link): link for name in meshes for link in slides.stored[name]}.values())
    covers = {cover: on for cover, on in slides.report.insulation.items() if cover in near}
    return not new_clashes(replace(slides.report, elements=elements, links=links, uncertain=[], insulation=covers), dict(meshes), jobs=1)


def run_slides(slides: Slides, left: Collection[Pair]) -> tuple[list[Slide], set[Pair]]:
    """Take one clash after the other.  Gives the slides in their order, and the clashes that are gone.

    Every slide takes a clash away and brings no new one, so this ends.
    """
    pieces: dict[str, set[str]] = defaultdict(set)
    for name in slides.bodies:
        pieces[whole_part(name)].add(name)

    def cutting(pair: Pair) -> list[Pair]:
        """The pieces of two parts that cut each other."""
        one, two = ({name: slides.bodies[name] for name in sorted(pieces.get(part, {part})) if name in slides.bodies} for part in pair)
        return sorted(surface_clashes(one, two))

    moves: list[np.ndarray] = []  # the box of every slide
    failed: dict[Pair, int] = {}  # how many slides there were when a clash found no way out

    def search(cut: Pair) -> tuple[Slide, dict[str, list[np.ndarray]]] | None:
        if cut in failed:  # only what happened near it since then can help
            low, high = (pick([pick(slides.bodies[name], axis=(0, 1)) for name in cut], axis=0) for pick in (np.min, np.max))
            if not any((box[0] < high + NEAR_M).all() and (box[1] > low - NEAR_M).all() for box in moves[failed[cut]:]):
                return None
        failed[cut] = len(moves)
        return find_slide(slides, cut)

    found, still = [], {pair: cutting(pair) for pair in sorted(left)}
    for _ in range(ROUNDS):
        before = len(found)
        for pair in list(still):
            while answer := next((answer for cut in still.get(pair, ()) if (answer := search(cut))), None):
                slide, meshes = answer
                found.append(slide)
                points = np.concatenate([mesh.reshape(-1, 3) for shapes in meshes.values() for mesh in shapes])
                moves.append(np.array([points.min(axis=0), points.max(axis=0)]))
                changed, parts = slides.put(slide, meshes), {whole_part(name) for name in meshes}
                for part in parts:
                    pieces[part] = {name for name in pieces[part] if name in slides.bodies} | {name for name in changed if whole_part(name) == part}
                for other in [other for other in still if parts & set(other)]:
                    still[other] = cutting(other)
                    if not still[other]:
                        del still[other]
        if len(found) == before:
            break
    return found, set(left) - still.keys()


def stored_offset(offset: Offset) -> dict[str, Any]:
    return {"part_id": offset.part, "start_m": round(offset.start_m, 5), "length_m": round(offset.length_m, 5), "from_m": offset.from_m, "to_m": offset.to_m, "angle_deg": round(float(np.degrees(offset.angle)), 5)}


def stored_slides(slides: Sequence[Slide]) -> list[dict[str, Any]]:
    return [{"direction": list(slide.direction), "shift_m": slide.shift_m, "whole": list(slide.whole), "offsets": [stored_offset(item) for item in slide.offsets],
             "ends": [{"part_id": name, "kind": kind, "end": end} for name, kind, end in slide.ends]} for slide in slides]


def slides_from(results: Mapping[str, Any]) -> list[Slide]:
    """The slides as they are stored in the results for ducts or drains, and the cable trays that made room for ducts."""
    return [Slide(tuple(item["direction"]), item["shift_m"], tuple(item["whole"]),
                  tuple(Offset(at["part_id"], at["start_m"], at["length_m"], at["from_m"], at["to_m"], float(np.radians(at["angle_deg"]))) for at in item["offsets"]),
                  tuple((end["part_id"], end["kind"], end["end"]) for end in item["ends"])) for item in (*results.get("slides", ()), *results.get("trays", ()))]


def way_in_words(slide: Slide) -> str:
    return f"{1000 * slide.shift_m:.0f} mm " + ("up" if slide.direction[2] > 0.5 else "down" if slide.direction[2] < -0.5 else "aside")


def changed_ids(results: Mapping[str, Any]) -> set[str]:
    """Every part that the results for ducts or drains change."""
    return {item["part_id"] for item in (*results["moved"], *results.get("adjusted", ()))} | {whole_part(name) for slide in slides_from(results) for name in slide.parts}
