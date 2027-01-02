"""Repair the drains of a building whose pipes and ducts are repaired, and store the result.

The stored numbers give back exactly the shapes that were checked.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from typing import Any

import numpy as np

from .building_repair import Pair, Report, _neighbours, describe, outside_pairs
from .drain_moves import Contacts, Drop, DrainMoves, DrainPolicy, Sidestep, drain_parts, follow_drains, move_drains, moved_line
from .drain_network import LEVEL, Joints, check_fall, fall_of, inlets, least_fall, low_points, plan_length, read_branches
from .drain_sidesteps import add_sidesteps, stepped_mesh
from .duct_moves import Meshes, with_new_pipes
from .duct_repair import changed_ducts
from .duct_runs import RunPolicy
from .ifc_network import Link, Straight
from .mesh_detours import tube_mesh
from .mesh_routing import surface_distance
from .slides import Slide, Slides, run_slides, slide_meshes, slides_from, stored_slides

DRAINS = ("drain", "vent")
MET_M = 0.02  # pieces of a repaired pipe that end this close to each other are joined
SAME_SIZE_M = 0.001
SAME_FALL = 0.0001
REASONS = {
    "HELD": "The drain is joined to parts that stay, and has no pipe between that could get steeper",
    "INLET": "The opening of a drain sits in a floor or roof here and stays. It needs another place in the design",
    "NO_FREE_HEIGHT": "There is no free height within {reach} m{beside}. A smaller drain or another route is needed",
    "NEEDS_LOWER_CEILING": "The drain would only be clear below the ceiling, so it needs a lower ceiling or another route",
    "NO_ROOM_FOR_FALL": "There is a free height, but the drain does not get there: water must not climb, and the pipes from above would run into other parts",
    "RISER_ON_FOOTING": "A pipe from above comes down onto this footing, so the drain cannot go below it, and above it there is not enough room. The footing has to be lower or the pipe has to come down beside it",
    "UPRIGHT": "The drain runs upright here, and there is no room to go around",
}


def after_pipes_and_ducts(report: Report, places: Sequence[Mapping[str, Any]], ducts: Mapping[str, Any] | None) -> tuple[Report, set[str]]:
    """The building as the drains find it, and the parts that hold the end of a repaired pipe."""
    building = with_new_pipes(report, places)
    joined = _neighbours((link.first, link.second) for link in (*report.links, *report.uncertain))
    gone = report.elements.keys() - building.elements.keys()
    held = {other for name in gone for other in joined.get(name, ()) if other in building.elements}
    held |= {name for place in places for valve in place["moved_parts"] for name in valve["part_ids"] if name in building.elements}
    if ducts:
        shapes = changed_ducts(report, ducts)
        elements = building.elements | {name: (*building.elements[name][:2], np.concatenate(meshes)) for name, meshes in shapes.items()}
        building = replace(building, elements=elements, straights={name: line for name, line in building.straights.items() if name not in shapes})
    return building, held


def with_repaired_vents(building: Report, report: Report, places: Sequence[Mapping[str, Any]]) -> Report:
    """The building with every vent that the pipe repair laid anew as single straight pieces, so that its low points can be found."""
    vents = {name for name, (_, service, _) in report.services.items() if service == "vent"}
    return with_single_pieces(building, report, [place for place in places if set(place["removed_ids"]) & vents], "vent of place", ("IfcFlowSegment", "vent", ""))


def _runs_through(valve: Mapping[str, Any], start: np.ndarray, stop: np.ndarray) -> bool:
    """Whether a moved valve sits on the piece of pipe between two points."""
    middle, along = np.add(valve["start_m"], valve["end_m"]) / 2, stop - start
    nearest = start + np.clip((middle - start) @ along / (along @ along), 0, 1) * along
    return float(np.linalg.norm(middle - nearest)) < MET_M


def with_single_pieces(building: Report, report: Report, places: Sequence[Mapping[str, Any]], label: str, service: tuple[str, str, str] | None = None) -> Report:
    """The building with the pipes of repaired places as single straight pieces that are joined to each other and to what the old pipes were joined to.

    The pieces have the given service, or else the one of the old pipes.
    """
    joined = _neighbours((link.first, link.second) for link in report.links)
    elements, services, straights, file_of, links, data = dict(building.elements), dict(building.services), dict(building.straights), dict(building.file_of), list(building.links), dict(building.data)
    for place in places:
        old = [name for name in place["removed_ids"] if name in report.straights and name in report.services]
        own_service = service or (Counter(report.services[name] for name in old).most_common(1)[0][0] if old else ("IfcFlowSegment", "unknown", ""))
        lines = [(np.array(one, float), np.array(two, float), pipe["radius_m"]) for pipe in (*place["new_pipes"], *place["kept_pipes"]) for one, two in zip(pipe["points_m"], pipe["points_m"][1:])]
        ends = [end for start, stop, _ in lines for end in (start, stop)]
        pieces: list[tuple[str, np.ndarray, np.ndarray]] = []
        for start, stop, radius in lines:
            along = stop - start
            length = float(np.linalg.norm(along))
            if length < MET_M:
                continue
            on = [float((end - start) @ along / length) for end in ends if np.linalg.norm(np.cross(end - start, along)) / length < MET_M]
            cuts = [0.0, *(at for at in sorted(set(np.round(on, 3))) if MET_M < at < length - MET_M), length]  # every joint is at the end of a piece
            for low, high in zip(cuts, cuts[1:]):
                name, a, b = f"{label} {place['place_id']}, piece {len(pieces)}", start + low / length * along, start + high / length * along
                pieces.append((name, a, b))
                elements[name], services[name] = ("IfcFlowSegment", f"new {label.split()[0]}", tube_mesh([tuple(a), tuple(b)], radius)), own_service
                straights[name], file_of[name] = Straight(tuple(a.tolist()), tuple(b.tolist()), "round", 2 * radius, 2 * radius, "solid"), report.file_of[place["removed_ids"][0]]
                if like := next((report.data[part] for part in old if part in report.data and abs(report.straights[part].width_m - 2 * radius) < SAME_SIZE_M), None):
                    data[name] = replace(like, speed_ms=None, fixture_units=None)
        beside = {other for gone in place["removed_ids"] for other in joined.get(gone, ()) if other in building.elements}
        beside |= {name for name, (kind, _, _) in building.services.items() if name.startswith(f"repaired place {place['place_id']},") and kind == "IfcFlowFitting"}
        for number, (name, *own) in enumerate(pieces):
            links += [Link(name, other, "geometry") for other, *theirs in pieces[number + 1:] if any(np.linalg.norm(a - b) < MET_M for a in own for b in theirs)]
            links += [Link(name, other, "geometry") for valve in place["moved_parts"] if _runs_through(valve, *own) for other in valve["part_ids"]]
            links += [Link(name, other, "geometry") for other in sorted(beside) if surface_distance(np.array(own), building.elements[other][2], 0.1).min() < MET_M]
    return replace(building, elements=elements, services=services, straights=straights, file_of=file_of, links=links, data=data)


def after_drains(building: Report, moves: DrainMoves) -> Report:
    elements = building.elements | {name: (*building.elements[name][:2], np.concatenate(meshes)) for name, meshes in moves.meshes.items()}
    straights = building.straights | {name: moved_line(building.straights[name], ends) for name, ends in moves.heights.items() if name in building.straights}
    return replace(building, elements=elements, straights=straights)


class DrainSlides(Slides):
    """Drains keep enough fall when they go aside, also over the longer way through two bends."""

    drains = True

    def __init__(self, building: Report, policy: RunPolicy, frozen: Collection[str]) -> None:
        joints = Joints(building)
        parts, contacts = drain_parts(joints), Contacts(building, joints)
        touching = [(name, other) for name in sorted(parts) for _, other in contacts.of(name)]
        super().__init__(building, policy, parts, [*joints.meeting, *touching], {*frozen, *inlets(building, joints)}, {(part, cover) for cover, part in building.insulation.items()})
        self.pipes = joints.pipes
        self.falls = {name: flow for branch in read_branches(building, joints) for name, flow in branch.flows.items()}  # None: not known

    def accepts(self, slide: Slide) -> bool:
        after = slid(self.report, [slide]).straights
        for name in slide.parts & self.falls.keys():
            line = self.report.straights[name]
            fall = lambda line: fall_of(line, self.falls[name]) if self.falls[name] is not None else abs(fall_of(line))
            needed, before = least_fall(self.report.settings, line.width_m) - LEVEL, fall(line)
            if fall(after[name]) < min(before, needed + LEVEL) - SAME_FALL:
                return False  # no pipe gets flatter than it was, unless it still has the least fall
            longer = sum(float(np.hypot(offset.length_m, slide.shift_m)) - offset.length_m for offset in slide.offsets if offset.part == name)
            length = plan_length(after[name])
            if before >= needed and fall(after[name]) * length / (length + longer) < needed:  # the whole way, with its offsets
                return False
        return True


def slid(building: Report, slides: Sequence[Slide]) -> Report:
    """The building with its slides.  A pipe that got offsets keeps its old line, which has the fall of its pieces."""
    elements, straights = dict(building.elements), dict(building.straights)
    for slide in slides:
        way = slide.shift_m * np.array(slide.direction)
        elements |= {name: (*elements[name][:2], np.concatenate(pieces)) for name, pieces in slide_meshes(building, slide).items()}
        for name, start, end in [*((name, 1, 1) for name in slide.whole), *((name, 1 - end, end) for name, _, end in slide.ends)]:
            if line := straights.get(name):
                straights[name] = replace(line, start=tuple((np.array(line.start) + start * way).tolist()), end=tuple((np.array(line.end) + end * way).tolist()))
    return replace(building, elements=elements, straights=straights)


def explain(reason: str, blocked_by: Sequence[str], building: Report, policy: DrainPolicy) -> str:
    parts = " and ".join(sorted({describe(name, building) for name in blocked_by}))
    return REASONS[reason].format(beside=f" beside {parts}" if parts else "", reach=policy.farthest_m) + "."


def _clashes(report: Report, building: Report, ducts: Mapping[str, Any] | None, pairs: Mapping[Pair, tuple[str, Sequence[float]]]) -> dict[Pair, Sequence[float]]:
    """Clashes of drains that are left after the pipe and the duct repair, with the drain first."""
    drain = lambda name: name in building.services and building.services[name][1] in DRAINS
    found = {pair: place for pair, (service, place) in pairs.items() if service in DRAINS and drain(pair[0])}
    if ducts:
        found |= {(item["element_id"], item["part_id"]): item["position_m"] for item in ducts["clashes"] if item["reason"] and drain(item["element_id"])}
    else:
        found |= {(pair[1], pair[0]): place for pair, (service, place) in pairs.items() if service == "air" and drain(pair[1])}
    return {pair: place for pair, place in sorted(found.items()) if set(pair) <= building.elements.keys()}


def repair_drains(report: Report, places: Sequence[Mapping[str, Any]], ducts: Mapping[str, Any] | None = None, pairs: Mapping[Pair, tuple[str, Sequence[float]]] | None = None, *, jobs: int = 4) -> dict[str, Any]:
    """Move the drains and vents of a building.  ``pairs`` are all clashes that the pipe repair leaves alone, with their places."""
    pairs = outside_pairs(report, jobs=jobs) if pairs is None else pairs
    building, held = after_pipes_and_ducts(report, places, ducts)
    clashes = _clashes(report, building, ducts, pairs)
    wide, *less = report.settings.clearances_m
    policy = DrainPolicy(clearance_m=wide, least_clearance_m=min((wide, *less)))
    moves = add_sidesteps(building, move_drains(building, clashes, policy, held=held, jobs=jobs), policy)
    openings = inlets(building, Joints(building))
    moves.left.update({pair: ("INLET", ()) for pair, (reason, _) in moves.left.items() if reason == "HELD" and pair[0] in openings})
    frozen = {*held, *moves.drops, *moves.sidesteps}
    lowered = after_drains(building, moves)
    slides, _, gone = run_slides(DrainSlides(lowered, RunPolicy(clearance_m=policy.clearance_m, least_clearance_m=policy.least_clearance_m), frozen), moves.left.keys()) if moves.left else ([], {}, set())
    left = {pair: why for pair, why in moves.left.items() if pair not in gone}
    of_ducts = {(item["element_id"], item["part_id"]) for item in ducts["clashes"] if item["reason"]} if ducts else {pair for pair, (service, _) in ((pair[::-1], item) for pair, item in pairs.items()) if service == "air"}
    after, joints = slid(lowered, slides), Joints(building)
    branches = read_branches(building, joints)
    before = {piece.part: piece for piece in check_fall(building, branches)}
    falls = [replace(piece, fall=moves.drops[piece.part].fall, verdict="ok") if piece.part in moves.drops else piece for piece in check_fall(after, branches)]
    lengths = {name: plan_length(building.straights[name]) for name in before}
    good = lambda pieces: round(sum(lengths[piece.part] for piece in pieces if piece.verdict == "ok"), 2)
    dips = low_points(report), low_points(with_repaired_vents(after, report, places))
    outlets = [(branch.outlet, end) for branch in branches if branch.outlet_kind == "open" and branch.outlet in moves.heights for end in (0, 1) if (branch.outlet, end) in joints.free_ends() and moves.heights[branch.outlet][end]]
    turned: dict[str, float] = {}  # the steepest turn of the offsets in a pipe, where its fall is least
    for offset in (offset for slide in slides for offset in slide.offsets):
        turned[offset.part] = max(turned.get(offset.part, 0.0), offset.angle)
    result = {
        "summary": {
            "clashes_before": len(clashes), "clashes_after": len(left), "duct_clashes_solved": len(of_ducts & clashes.keys() - left.keys()),
            "clashes_with_ducts": len(of_ducts & clashes.keys()),  # these are among the duct clashes too
            "branches": sum(bool(branch.flows) for branch in branches), "branches_with_unknown_outlet": sum(bool(branch.flows) and branch.outlet is None for branch in branches),
            "parts_moved": len(moves.heights), "drops": len(moves.drops), "sidesteps": len(moves.sidesteps), "bends_added": 2 * (len(moves.drops) + sum(len(slide.offsets) for slide in slides)) + 4 * len(moves.sidesteps),
            "largest_move_m": max((abs(end) for ends in moves.heights.values() for end in ends), default=0.0),
            "length_m": round(sum(lengths.values()), 2), "length_with_fall_before_m": good(before.values()), "length_with_fall_after_m": good(falls),
            "pieces_by_fall_before": dict(sorted(Counter(piece.verdict for piece in before.values()).items())), "pieces_by_fall_after": dict(sorted(Counter(piece.verdict for piece in falls).items())),
            "low_points_before": len(dips[0]), "low_points_after": len(dips[1]),
            "slides": len(slides), "parts_in_slides": sum(len(slide.parts) for slide in slides), "clashes_solved_by_slides": len(gone), "largest_slide_m": max((slide.shift_m for slide in slides), default=0.0),
        },
        "policy": {"clearance_m": policy.clearance_m, "least_clearance_m": policy.least_clearance_m, "step_m": policy.step_m, "farthest_m": policy.farthest_m, "steepest_fall": policy.steepest,
                   "shortest_upright_m": policy.shortest_upright_m, "least_fall": [list(row) for row in report.settings.least_fall], "least_fall_source": report.settings.least_fall_source},
        "moved": [{"part_id": name, "start_m": start, "end_m": end} for name, (start, end) in sorted(moves.heights.items())],
        "drops": [{"part_id": name, "start_m": drop.start_m, "length_m": drop.length_m, "angle_deg": round(float(np.degrees(drop.angle)), 5), "rise_m": drop.rise_m, "slope": drop.slope} for name, drop in sorted(moves.drops.items())],
        "sidesteps": [{"part_id": name, "aside": list(step.aside), "shift_m": step.shift_m, "first_m": step.first_m, "second_m": step.second_m, "length_m": step.length_m, "angle_deg": round(float(np.degrees(step.angle)), 5)}
                      for name, step in sorted(moves.sidesteps.items())],
        "slides": stored_slides(slides),
        "clashes": [{"part_id": pair[0], "element_id": pair[1], "class": building.elements[pair[1]][0], "position_m": list(place), "reason": reason, "explanation": explain(reason, blocked, building, policy) if reason else ""}
                    for pair, place in clashes.items() for reason, blocked in [left.get(pair, ("", ()))]],
        "falls": [{"part_id": piece.part, "before": None if before[piece.part].fall is None else round(before[piece.part].fall, 5), "after": None if piece.fall is None else round(piece.fall, 5), "needed": piece.needed, "verdict": piece.verdict,
                   **({"least_in_bends": round(piece.fall * float(np.cos(turned[piece.part])), 5)} if piece.part in turned and piece.fall is not None else {})}
                  for piece in sorted(falls, key=lambda piece: piece.part)],
        "outlets": [{"part_id": name, "moved_m": moves.heights[name][end], "position_m": np.round(joints.point((name, end)), 3).tolist()} for name, end in sorted(outlets)],
        "low_points": [{"part_id": point.part, "position_m": list(point.position_m)} for point in dips[1]],
        "inferred_joints": sorted([one, two] for one, two in joints.meeting),
    }
    return result


def stored_moves(drains: Mapping[str, Any]) -> DrainMoves:
    """The movements as they are stored in the results."""
    return DrainMoves(
        {item["part_id"]: (item["start_m"], item["end_m"]) for item in drains["moved"]},
        {item["part_id"]: Drop(item["start_m"], item["length_m"], float(np.radians(item["angle_deg"])), item["rise_m"], item["slope"]) for item in drains["drops"]}, {}, {},
        {item["part_id"]: Sidestep(tuple(item["aside"]), item["shift_m"], item["first_m"], item["second_m"], item["length_m"], float(np.radians(item["angle_deg"]))) for item in drains["sidesteps"]})


def changed_drains(report: Report, drains: Mapping[str, Any]) -> Meshes:
    """The new shape of every drain and vent that the results change."""
    building, shapes = at_new_falls(report, drains)
    for slide in slides_from(drains):
        shapes |= slide_meshes(building, slide)
    return shapes


def at_new_falls(report: Report, drains: Mapping[str, Any]) -> tuple[Report, Meshes]:
    """The building with its drains at their new heights, before any goes aside, and the shapes of those that changed."""
    moves = stored_moves(drains)
    shapes = dict(follow_drains(report, {name: ends for name, ends in moves.heights.items() if name not in moves.sidesteps}, moves.drops))
    shapes |= {name: stepped_mesh(report.elements[name][2], report.straights[name], moves.heights[name], step) for name, step in moves.sidesteps.items()}
    return after_drains(report, replace(moves, meshes=shapes)), shapes
