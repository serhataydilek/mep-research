"""Check written IFC files against the original building and the reported result.

The files are read like any other building.  Nothing is taken from the program that wrote them.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import ifcopenshell
import ifcopenshell.util.element
import ifcopenshell.util.system
import numpy as np

from .building_repair import CACHE, Report, Settings, _neighbours, _off_line, find_clashes, ifc_files, ifc_id, inspect_building, named_parts, outside_pairs
from .duct_joints import loose_contacts
from .drain_moves import moved_line
from .drain_network import fall_of
from .drain_repair import DRAINS, changed_drains
from .duct_repair import changed_ducts
from .ifc_network import Straight
from .insulation import near_removed
from .mesh_detours import mesh_contacts, mesh_gap
from .mesh_routing import surface_distance
from .pipe_fittings import without_kinks
from .slides import changed_ids, slides_from

MOVED_M = 0.001
JOINED_M = 0.02  # joined parts are at most this far apart
SAME_SHAPE_M = 0.002  # results are rounded to 0.01 mm, and circles are drawn with corners
SAME_FALL = 0.0005  # 0.05 %
SAME_BOX_M = 0.005  # two programs draw a circle with another number of corners
SECOND_READER = Path(__file__).resolve().parents[1] / "scripts" / "second_reader.mjs"


@dataclass(frozen=True)
class Readback:
    clashes: int
    expected_clashes: int
    new_parts: int
    broken: tuple[str, ...]  # parts that were joined through replaced pipes and are not joined any more
    open_ends: tuple[str, ...]  # new parts with an end that joins nothing, where the original had no open end
    changed: tuple[str, ...]  # parts outside the repairs that are missing or moved
    wrong: tuple[str, ...]  # new parts that differ from the reported route, and reported parts that are missing
    duct_clashes: int = 0
    expected_duct_clashes: int = 0
    moved_ducts: int = 0  # ducts that were moved, adjusted or added
    drain_clashes: int = 0
    expected_drain_clashes: int = 0
    moved_drains: int = 0

    @property
    def ok(self) -> bool:
        return self.clashes == self.expected_clashes and self.duct_clashes == self.expected_duct_clashes and self.drain_clashes == self.expected_drain_clashes and not (self.broken or self.open_ends or self.changed or self.wrong)


def read_written(folder: Path, settings: Settings, *, cache: Path | None = CACHE, jobs: int = 4) -> Report:
    """The written files.  The checksums in the settings belong to the original files and are not compared."""
    return inspect_building(ifc_files(folder), replace(settings, files={}), cache=cache, jobs=jobs)


def _links(report: Report, through: set[str], *, stored_only: bool = False) -> dict[str, set[str]]:
    """What the given parts are linked to, as far as the two parts really are at the same place."""
    found: dict[str, set[str]] = {}
    for link in report.links:
        if (link.source == "ports" or not stored_only) and {link.first, link.second} & through and {link.first, link.second} <= report.elements.keys() and mesh_gap(report.elements[link.first][2], report.elements[link.second][2], 2 * JOINED_M) < JOINED_M:
            found.setdefault(link.first, set()).add(link.second)
            found.setdefault(link.second, set()).add(link.first)
    return found


def _lost_far_links(original: Report, written: Report, replaced: set[str], new: set[str]) -> set[str]:
    """Parts with fewer stored links than before to pipes that they do not touch, as with a valve that is drawn too short."""
    def far(report: Report, through: set[str]) -> dict[str, list[float]]:
        found: dict[str, list[float]] = {}
        for link in report.links:
            for name, other in ((link.first, link.second), (link.second, link.first)):
                if link.source == "ports" and other in through and name not in through and {name, other} <= report.elements.keys():
                    found.setdefault(name, []).append(mesh_gap(report.elements[name][2], report.elements[other][2], np.inf))
        return found
    before, after = far(original, replaced), far(written, new)
    return {name for name, gaps in before.items() if max(gaps) >= JOINED_M and sum(gap <= max(gaps) + JOINED_M for gap in after.get(name, ())) < len(gaps)}


def _groups(links: Mapping[str, set[str]]) -> list[set[str]]:
    groups, seen = [], set()
    for name in links:
        if name not in seen:
            group, todo = set(), [name]
            while todo:
                if (part := todo.pop()) not in group:
                    group.add(part)
                    todo += links[part]
            seen |= group
            groups.append(group)
    return groups


def _open_ends(report: Report, names: Iterable[str], links: Mapping[str, set[str]]) -> list[tuple[str, np.ndarray]]:
    """Ends of pipes that no linked part touches."""
    found = []
    for name in sorted(names):
        if (piece := report.straights.get(name)) is None:
            continue
        ends = np.array([piece.start, piece.end])
        open_ = {0, 1}
        for other in links.get(name, ()):  # a linked part closes the end that is nearer to it
            apart = surface_distance(ends, report.elements[other][2], 1.0)
            if apart.min() < JOINED_M + (piece.width_m / 2 if other in report.straights else 0):
                open_.discard(int(apart.argmin()))
        found += [(name, ends[n]) for n in sorted(open_)]
    return found


def new_parts(original: Report, results: Mapping[str, Any], written: Report) -> set[str]:
    """Parts that the repair made, changed or moved."""
    replaced = {name for place in results["places"] for name in place["removed_ids"]}
    return {name for name in written.elements if name not in original.elements or name in replaced}


def _broken(before: Mapping[str, set[str]], after: Mapping[str, set[str]], replaced: set[str], moved: set[str]) -> set[str]:
    """Parts that stayed, were joined through replaced pipes and are not joined through the new ones."""
    group_of = {name: n for n, group in enumerate(_groups(after)) for name in group}
    broken = set()
    for group in _groups(before):
        stay = sorted((group - replaced) | (group & moved))
        numbers = [group_of.get(name) for name in stay]
        if len(stay) > 1 and (None in numbers or len(set(numbers)) > 1):
            common = max(set(numbers) - {None}, key=numbers.count, default=None)
            broken |= {name for name, number in zip(stay, numbers) if number is None or number != common}
    return broken


def _round_faces(points: np.ndarray, item: Mapping[str, Any], thinnest: float) -> bool:
    """Whether a body ends where the fitting ends, with a width between that of the pipe and that of the fitting."""
    ends, centre = np.array(item["ends_m"], float), np.array(item["position_m"], float)
    for k, end in enumerate(ends):
        out = (end - centre) / np.linalg.norm(end - centre)
        away = points - end
        face = away[np.abs(away @ out) < 1e-3]
        wide = np.linalg.norm(face, axis=1)
        wide = wide[wide < item["body_radius_m"] + 2 * SAME_SHAPE_M]
        if not len(wide) or not (thinnest if k == 2 else item["radius_m"]) - 1e-3 < wide.max() < item["body_radius_m"] + 1e-3:
            return False
    return True


def _along(points: np.ndarray, start: np.ndarray, end: np.ndarray, radius: float) -> tuple[float, float] | None:
    """The stretch of a line that a round body around it covers, or None if the body is not such a pipe."""
    length = float(np.linalg.norm(end - start))
    if length < 1e-6:
        return None
    axis = (end - start) / length
    along = (points - start) @ axis
    wide = np.linalg.norm(points - start - along[:, None] * axis, axis=1)
    fits = np.abs(wide - radius).max() < 1e-3 and along.min() > -SAME_SHAPE_M and along.max() < length + SAME_SHAPE_M
    return (float(along.min()), float(along.max())) if fits else None


def _compare_parts(results: Mapping[str, Any], written: Report, new: set[str]) -> tuple[list[str], dict[str, Mapping[str, Any]]]:
    """Hold every new body against the reported route.  Also tells the place that each of them belongs to."""
    lines, fittings = [], []
    for place in results["places"]:
        for line in place["new_pipes"]:
            points = without_kinks(line["points_m"])
            lines += [(place, a, b, line["radius_m"], []) for a, b in zip(points, points[1:])]
        lines += [(place, np.array(line["points_m"][0]), np.array(line["points_m"][-1]), line["radius_m"], []) for line in place["kept_pipes"]]
        thinnest = min((line["radius_m"] for line in (*place["new_pipes"], *place["kept_pipes"])), default=0.0)
        fittings += [(place, item, thinnest) for item in place["fittings"]]
    wrong, place_of = [], {}
    found = {name: [n for n, (_, item, thinnest) in enumerate(fittings) if _near(points, item["position_m"], 1.0) and _round_faces(points, item, thinnest)]
             for name in sorted(new) if "Fitting" in written.elements[name][0] for points in [written.elements[name][2].reshape(-1, 3)]}
    given = _pair(found)
    missing = sorted(set(range(len(fittings))) - set(given.values()))
    for name in sorted(new):
        points = written.elements[name][2].reshape(-1, 3)
        if name in found:
            if name in given:
                place_of[name] = fittings[given[name]][0]
            else:
                wrong.append(f"{name} is there twice." if found[name] else f"{name} is not part of the reported route.")
            continue
        covers = [(place, covered, taken) for place, start, end, radius, taken in lines if (covered := _along(points, start, end, radius))]
        if not covers:
            wrong.append(f"{name} is not part of the reported route.")
            continue
        place_of[name] = covers[0][0]
        if any(low < before_high - SAME_SHAPE_M and before_low < high - SAME_SHAPE_M for _, (low, high), taken in covers for before_low, before_high in taken):
            wrong.append(f"{name} lies on another new pipe.")
        for _, covered, taken in covers:
            taken.append(covered)
    wrong += [f"The {fittings[n][1]['kind']} at {fittings[n][1]['position_m']} in place {fittings[n][0]['place_id']} is missing." for n in missing]
    return wrong, place_of


def _pair(possible: Mapping[str, Sequence[int]]) -> dict[str, int]:
    """One of its possible numbers for as many names as can be, every number once.  A tee can also look like the elbow beside it."""
    owner: dict[int, str] = {}

    def give(name: str, tried: set[int]) -> bool:
        for number in possible[name]:
            if number not in tried:
                tried.add(number)
                if number not in owner or give(owner[number], tried):
                    owner[number] = name
                    return True
        return False

    for name in possible:
        give(name, set())
    return {name: number for number, name in owner.items()}


def _near(points: np.ndarray, centre: Sequence[float], reach: float) -> bool:
    return bool(np.linalg.norm(points[0] - centre) < reach)


def _relations(part: Any) -> dict[str, set[str]]:
    """Storey, type and systems of a part."""
    single = lambda item: {item.GlobalId} if item else set()
    return {"storey": single(ifcopenshell.util.element.get_container(part)), "type": single(ifcopenshell.util.element.get_type(part)),
            "system": {item.GlobalId for item in ifcopenshell.util.system.get_element_systems(part)}}


def _compare_relations(original: Report, written: Report, place_of: Mapping[str, Mapping[str, Any]], source: Path, folder: Path) -> list[str]:
    """New parts that lack the storey, the type or the system that the replaced pipes of their place had."""
    wrong = []
    for path in ifc_files(folder):
        names = sorted(name for name in place_of if written.file_of[name] == path.name)
        if not names:
            continue
        before = named_parts(ifcopenshell.open(str(next(item for item in ifc_files(source) if item.name == path.name))), path.name, original.file_of)
        after = named_parts(ifcopenshell.open(str(path)), path.name, written.file_of)
        of_place: dict[int, list[dict[str, set[str]]]] = {}
        for name in names:
            place, part = place_of[name], after[name]
            if place["place_id"] not in of_place:
                valves = {name for moved in place["moved_parts"] for name in moved["part_ids"]}
                of_place[place["place_id"]] = [_relations(before[name]) for name in place["removed_ids"] if name in before and name not in valves]
            pipe = part.is_a("IfcFlowSegment")
            for key, has in _relations(part).items():
                possible = [relations[key] for relations in of_place[place["place_id"]]]
                same = not has if not any(possible) else bool(has) if key == "type" and not pipe else has in possible
                if possible and not same:
                    wrong.append(f"{name} does not have the {key} of the pipes that it replaces.")
    return wrong


def _box_moved(one: np.ndarray, two: np.ndarray) -> bool:
    return max(np.abs(one.min(axis=(0, 1)) - two.min(axis=(0, 1))).max(), np.abs(one.max(axis=(0, 1)) - two.max(axis=(0, 1))).max()) > MOVED_M


def _same_surface(one: np.ndarray, two: np.ndarray) -> bool:
    """Whether the corners of two bodies lie on each other's surface."""
    if np.abs(np.array([one.min(axis=(0, 1)) - two.min(axis=(0, 1)), one.max(axis=(0, 1)) - two.max(axis=(0, 1))])).max() >= SAME_BOX_M:
        return False
    corners = lambda mesh: np.unique(mesh.reshape(-1, 3).round(5), axis=0)
    return bool(surface_distance(corners(one), two, 0.1).max() < SAME_BOX_M and surface_distance(corners(two), one, 0.1).max() < SAME_BOX_M)


def _still_touch(original: Report, written: Report, one: str, two: str, changed: Collection[str], pieces: Mapping[str, Sequence[str]]) -> bool:
    """Whether two parts still touch, at the same place as before where one of them did not move."""
    bodies = {name: [written.elements[piece][2] for piece in pieces.get(name, [name]) if piece in written.elements] for name in (one, two)}
    for stays, other in ((one, two), (two, one)):
        if stays not in changed:
            corners = np.unique(original.elements[stays][2].reshape(-1, 3), axis=0)
            corners = corners[surface_distance(corners, original.elements[other][2], 1.0) <= JOINED_M]
            if len(corners):
                return any(surface_distance(corners, body, 1.0).min() <= JOINED_M + SAME_BOX_M for body in bodies[other])
    return any(mesh_gap(first, second, 2 * JOINED_M) <= JOINED_M + SAME_BOX_M for first in bodies[one] for second in bodies[two])


def _compare_moved(original: Report, results: Mapping[str, Any], written: Report) -> tuple[set[str], dict[str, str], list[str], set[str]]:
    """Changed ducts and drains, new pieces with the part they come from, what differs from the results, and joints that are lost."""
    ducts, drains = results.get("ducts"), results.get("drains")
    expected = {**(changed_ducts(original, ducts) if ducts else {}), **(changed_drains(original, drains) if drains else {})}
    stated = (changed_ids(drains) if drains else set()) | (changed_ids(ducts) if ducts else set())
    if not expected and not stated:
        return set(), {}, [], set()
    wrong = [f"{name} should have moved, but the results do not say so." if name in expected else f"{name} is reported as moved without a new place." for name in sorted(stated ^ expected.keys())]
    fresh = {name: item for name, item in written.elements.items() if name not in original.elements and written.services.get(name, ("", ""))[1] in ("air", *DRAINS, "unknown")}
    pieces: dict[str, list[str]] = {}
    for name, meshes in expected.items():
        if name not in written.elements:
            wrong.append(f"{name} is missing.")
            continue
        pieces[name] = [name]
        left = list(meshes)
        for part in (name, *sorted(fresh)):
            if len(left) and (part == name or part in fresh) and (found := next((n for n, mesh in enumerate(left) if _same_surface(mesh, written.elements[part][2])), None)) is not None:
                left.pop(found)
                if part != name:
                    fresh.pop(part)
                    pieces[name].append(part)
            elif part == name:
                wrong.append(f"{name} is not at its new place.")
        wrong += [f"A piece of {name} is missing." for _ in left[1 if f"{name} is not at its new place." in wrong else 0:]]
    lost = set()
    whole = {name for name in pieces if len(pieces[name]) == 1}
    group_of = {part: name for name, parts in pieces.items() for part in parts}
    for stored in (False, True):
        before = _links(original, set(expected), stored_only=stored)
        after = _links(written, set(group_of), stored_only=stored)
        for one in before:
            for two in before[one]:
                if not any(other in after.get(part, ()) for part in pieces.get(one, [one]) for other in pieces.get(two, [two])):
                    lost |= {one, two} & set(expected)
        for name in pieces.keys() - whole:  # the pieces of a cut duct hang together
            if before.get(name):
                inner = {part: after.get(part, set()) & set(pieces[name]) for part in pieces[name]}
                if len(_groups(inner)) > 1:
                    lost.add(name)
    for one, two in loose_contacts(original):  # parts that touch without a stored connection
        if {one, two} & expected.keys() and not _still_touch(original, written, one, two, expected, pieces):
            lost |= {one, two}
    return set(expected), {part: name for name, parts in pieces.items() for part in parts[1:]}, wrong, lost


def _compare_falls(original: Report, drains: Mapping[str, Any], written: Report) -> list[str]:
    """Hold the slope of every written drain against the reported one.  A short pipe can lose it within the tolerance for surfaces."""
    ends, wrong = {item["part_id"]: (item["start_m"], item["end_m"]) for item in drains["moved"]}, []
    for item in drains["falls"]:
        name, old = item["part_id"], original.straights.get(item["part_id"])
        if item["after"] is None or old is None:
            continue
        if (line := written.straights.get(name)) is None:
            wrong.append(f"The fall of {name} cannot be read.")
            continue
        same_way = float(np.subtract(line.end, line.start) @ np.subtract(old.end, old.start)) > 0
        expected = fall_of(moved_line(old, ends.get(name, (0.0, 0.0))))
        expected = float(np.copysign(item["after"], expected if expected else 1.0))
        if abs(fall_of(line, same_way) - expected) > SAME_FALL:
            wrong.append(f"{name} has a fall of {abs(fall_of(line)):.2%} instead of {abs(expected):.2%}.")
    return wrong


def _is_kept(line: Straight | None, place: Mapping[str, Any]) -> bool:
    """Whether a pipe is a piece of an old one that stayed where it was."""
    on = lambda end, points: _off_line(np.array(end), points[0], points[-1]) < SAME_SHAPE_M
    return line is not None and any(on(line.start, kept["points_m"]) and on(line.end, kept["points_m"]) for kept in place["kept_pipes"])


def _wrong_insulation(original: Report, written: Report, new: Collection[str], place_of: Mapping[str, Mapping[str, Any]] = {}) -> list[str]:
    """Insulation that is not round its part, lies on nothing, or cuts into a part that a pipe may not cut into either.

    ``place_of`` gives the place of every new pipe and fitting.
    """
    had = {cover for cover, part in original.insulation.items() if cover in original.elements}
    wrong = [f"The insulation {cover} lies on no part." for cover in sorted(had & written.elements.keys() - written.insulation.keys())]
    soft = (*written.settings.penetrable, "IfcOpening", "IfcSpace")
    hard = [name for name, item in sorted(written.elements.items()) if name not in written.insulation and not item[0].startswith(soft)]
    low, high = (np.array([getattr(written.elements[name][2], end)(axis=(0, 1)) for name in hard]).reshape(-1, 3) for end in ("min", "max"))
    joined = defaultdict(set)
    for link in written.links:
        joined[link.first].add(link.second)
        joined[link.second].add(link.first)
    was_joined = _neighbours((link.first, link.second) for link in original.links)
    near = {place["place_id"]: near_removed(place["removed_ids"], was_joined) for place in place_of.values()}
    for cover, part in sorted(written.insulation.items()):
        if part not in written.elements or cover not in written.elements:
            continue
        mesh, body = written.elements[cover][2], written.elements[part][2]
        below, above = mesh.min(axis=(0, 1)), mesh.max(axis=(0, 1))
        cut = lambda name: bool(len(mesh_contacts(mesh, written.elements[name][2])))
        if cover in original.elements:
            if part not in new or part not in original.elements:
                continue
            was, was_body = original.elements[cover][2], original.elements[part][2]
            shift = body.min(axis=(0, 1)) - was_body.min(axis=(0, 1))
            if not np.allclose(body.max(axis=(0, 1)) - was_body.max(axis=(0, 1)), shift, atol=MOVED_M):
                continue  # not moved in one piece
            if not np.allclose(below - was.min(axis=(0, 1)), shift, atol=2 * MOVED_M):
                wrong.append(f"The insulation {cover} did not move with its part {part}.")
            elif np.linalg.norm(shift) > MOVED_M:
                wrong += [f"The insulation {cover} cuts into {hard[n]}." for n in np.flatnonzero(((low < above) & (high > below)).all(axis=1))
                          if hard[n] not in {part, *joined[part]} and cut(hard[n]) and not (hard[n] in original.elements and len(mesh_contacts(was, original.elements[hard[n]][2])))]
            continue
        if part not in new or (below > body.min(axis=(0, 1)) + 0.005).any() or (above < body.max(axis=(0, 1)) - 0.005).any():
            wrong.append(f"The insulation {cover} is not round its part {part}.")
        if part in original.elements or part in place_of and _is_kept(written.straights.get(part), place_of[part]):
            continue  # what is left of an old pipe keeps its place, and its insulation too
        beside = {part, *joined[part]}
        beside |= {other for name in joined[part] for other in joined[name]}
        beside |= near[place_of[part]["place_id"]] if part in place_of else set()
        for n in np.flatnonzero(((low < above) & (high > below)).all(axis=1)):
            if hard[n] not in beside and hard[n] not in new and cut(hard[n]):
                wrong.append(f"The insulation {cover} cuts into {hard[n]}.")
    return wrong


def read_back(original: Report, results: Mapping[str, Any], written: Report, source: Path, folder: Path) -> Readback:
    """Compare the written files in ``folder`` with the original ones in ``source`` and with the results."""
    replaced = {name for place in results["places"] for name in place["removed_ids"]}
    moved = {name for place in results["places"] for part in place["moved_parts"] for name in part["part_ids"]}
    moved_parts, pieces_of, wrong_moved, lost = _compare_moved(original, results, written)
    covers = {cover for cover in written.insulation if cover not in original.elements}
    new = new_parts(original, results, written) - pieces_of.keys() - covers
    before, after = _links(original, replaced), _links(written, new)
    broken = _broken(before, after, replaced, moved)
    broken |= _broken(_links(original, replaced, stored_only=True), _links(written, new, stored_only=True), replaced, moved)
    broken |= _lost_far_links(original, written, replaced - moved, new - moved)
    were_open = np.array([end for _, end in _open_ends(original, replaced, before)]).reshape(-1, 3)
    opened = {name for name, end in _open_ends(written, new, after) if not (np.linalg.norm(were_open - end, axis=1) < JOINED_M).any()}
    on_changed = {cover for cover, part in original.insulation.items() if part in replaced or part in moved_parts}
    changed = {name for name, item in original.elements.items() if name not in replaced and name not in moved_parts and name not in on_changed and (name not in written.elements or _box_moved(item[2], written.elements[name][2]))}
    wrong, place_of = _compare_parts(results, written, new - moved)
    if results.get("drains"):
        wrong += _compare_falls(original, results["drains"], written)
    wrong += _compare_relations(original, written, place_of, source, folder)
    wrong += _wrong_insulation(original, written, new | moved_parts | pieces_of.keys() | moved, place_of)
    for place in results["places"]:
        for part in place["moved_parts"]:
            turn = np.array(part["matrix"], float)
            wrong += [f"{name} was not moved to its new place." for name in part["part_ids"] if name in original.elements
                      and (name not in written.elements or _box_moved(original.elements[name][2] @ turn[:, :3].T + turn[:, 3], written.elements[name][2]))]
    found = find_clashes(written)
    whole = lambda pairs: len({frozenset(pieces_of.get(name, name) for name in pair) for pair in pairs})  # the pieces of a cut part count as one
    ducts, drains = (results.get(kind, {}).get("summary", {}) for kind in ("ducts", "drains"))
    outside = outside_pairs(written, jobs=1, found=found) if ducts or drains else {}
    service = lambda name: written.services.get(name, ("", ""))[1]
    air = whole(pair for pair, (kind, _) in outside.items() if kind == "air") if ducts else 0
    wet = whole(pair for pair, (kind, _) in outside.items() if kind in DRAINS or kind == "air" and service(pair[1]) in DRAINS) if drains else 0
    drained = changed_ids(results["drains"]) if results.get("drains") else set()  # some of them have no service of their own
    counts = Counter(pieces_of.get(name, name) in drained for name in (*moved_parts, *pieces_of))
    return Readback(whole(found.clashes), results["summary"]["clashes_after"], len(new - moved), tuple(sorted(broken | lost)), tuple(sorted(opened)), tuple(sorted(changed)), tuple(wrong + wrong_moved),
                    air, ducts.get("clashes_after", 0) - drains.get("duct_clashes_solved", 0), counts[False], wet, drains.get("clashes_after", 0), counts[True])


def box_differences(boxes: Mapping[str, Sequence[Sequence[float]]], written: Report, names: Collection[str]) -> list[str]:
    """New parts that another program does not show, or shows at another place or with another size."""
    found = []
    for name in sorted(names):
        mesh = written.elements[name][2]
        if name not in boxes:
            found.append(f"{name} is not shown.")
        elif (apart := float(np.abs(np.array([mesh.min(axis=(0, 1)), mesh.max(axis=(0, 1))]) - boxes[name]).max())) > SAME_BOX_M:
            found.append(f"{name} differs by {apart * 1000:.0f} mm.")
    return found


def second_program_problem(web_ifc: Path) -> str | None:
    """Why web-ifc cannot be used, so that it is known before the long part of the work."""
    if not (web_ifc / "web-ifc-api-node.js").is_file() or not (web_ifc / "package.json").is_file():
        return f"{web_ifc} is not the folder of the npm package web-ifc."
    return None if shutil.which("node") else "Node.js is needed for web-ifc and was not found."


def second_program(folder: Path, web_ifc: Path, written: Report, names: Collection[str]) -> dict[str, Any]:
    """Open every written file in web-ifc, which shares no code with IfcOpenShell, and compare the new parts."""
    boxes: dict[str, Any] = {}
    opened, failed = [], []
    for path in ifc_files(folder):
        try:
            answer = subprocess.run(["node", str(SECOND_READER), str(web_ifc), str(path)], capture_output=True, text=True, check=True)
        except subprocess.CalledProcessError as problem:
            failed.append(f"{path.name} cannot be opened: {(problem.stderr or '').strip()[-300:]}")
            continue
        opened.append(path.name)
        shown = json.loads(answer.stdout)["boxes"]
        boxes |= {name: shown[ifc_id(name)] for name in names if written.file_of[name] == path.name and ifc_id(name) in shown}
    version = json.loads((web_ifc / "package.json").read_text(encoding="utf-8"))["version"]
    return {"program": f"web-ifc {version}", "files": opened, "parts_compared": len(names), "differences": failed + box_differences(boxes, written, names)}
