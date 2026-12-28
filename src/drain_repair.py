"""Repair the drains of a building whose pipes and ducts are repaired, and store the result.

The stored numbers give back exactly the shapes that were checked.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

import numpy as np

from .building_repair import Pair, Report, _neighbours, describe, outside_pairs
from .drain_moves import Drop, DrainMoves, DrainPolicy, Sidestep, follow_drains, move_drains, moved_line
from .drain_network import Joints, check_fall, inlets, low_points, plan_length, read_branches
from .drain_sidesteps import add_sidesteps, stepped_mesh
from .duct_moves import Meshes, changed_ducts, with_new_pipes

DRAINS = ("drain", "vent")
REASONS = {
    "HELD": "The drain is joined to parts that stay, and has no pipe between that could get steeper",
    "INLET": "The opening of a drain sits in a floor or roof here and stays. It needs another place in the design",
    "NO_FREE_HEIGHT": "There is no free height within {reach} m{beside}. A smaller drain or another route is needed",
    "NEEDS_LOWER_CEILING": "The drain would only be clear below the ceiling, so it needs a lower ceiling or another route",
    "NO_ROOM_FOR_FALL": "There is a free height, but the drain does not get there: water must not climb, and the pipes from above would run into other parts",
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


def after_drains(building: Report, moves: DrainMoves) -> Report:
    elements = building.elements | {name: (*building.elements[name][:2], np.concatenate(meshes)) for name, meshes in moves.meshes.items()}
    straights = building.straights | {name: moved_line(building.straights[name], ends) for name, ends in moves.heights.items() if name in building.straights}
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
    of_ducts = {(item["element_id"], item["part_id"]) for item in ducts["clashes"] if item["reason"]} if ducts else {pair for pair, (service, _) in ((pair[::-1], item) for pair, item in pairs.items()) if service == "air"}
    after, joints = after_drains(building, moves), Joints(building)
    branches = read_branches(building, joints)
    before = {piece.part: piece for piece in check_fall(building, branches)}
    falls = [replace(piece, fall=moves.drops[piece.part].fall, verdict="ok") if piece.part in moves.drops else piece for piece in check_fall(after, branches)]
    lengths = {name: plan_length(building.straights[name]) for name in before}
    good = lambda pieces: round(sum(lengths[piece.part] for piece in pieces if piece.verdict == "ok"), 2)
    dips = low_points(building, joints), low_points(after)
    outlets = [(branch.outlet, end) for branch in branches if branch.outlet_kind == "open" and branch.outlet in moves.heights for end in (0, 1) if (branch.outlet, end) in joints.free_ends() and moves.heights[branch.outlet][end]]
    result = {
        "summary": {
            "clashes_before": len(clashes), "clashes_after": len(moves.left), "duct_clashes_solved": len(of_ducts & clashes.keys() - moves.left.keys()),
            "clashes_with_ducts": len(of_ducts & clashes.keys()),  # these are among the duct clashes too
            "branches": sum(bool(branch.flows) for branch in branches), "branches_with_unknown_outlet": sum(bool(branch.flows) and branch.outlet is None for branch in branches),
            "parts_moved": len(moves.heights), "drops": len(moves.drops), "sidesteps": len(moves.sidesteps), "bends_added": 2 * len(moves.drops) + 4 * len(moves.sidesteps),
            "largest_move_m": max((abs(end) for ends in moves.heights.values() for end in ends), default=0.0),
            "length_m": round(sum(lengths.values()), 2), "length_with_fall_before_m": good(before.values()), "length_with_fall_after_m": good(falls),
            "pieces_by_fall_before": dict(sorted(Counter(piece.verdict for piece in before.values()).items())), "pieces_by_fall_after": dict(sorted(Counter(piece.verdict for piece in falls).items())),
            "low_points_before": len(dips[0]), "low_points_after": len(dips[1]),
        },
        "policy": {"clearance_m": policy.clearance_m, "least_clearance_m": policy.least_clearance_m, "step_m": policy.step_m, "farthest_m": policy.farthest_m, "steepest_fall": policy.steepest,
                   "shortest_upright_m": policy.shortest_upright_m, "least_fall": [list(row) for row in report.settings.least_fall], "least_fall_source": report.settings.least_fall_source},
        "moved": [{"part_id": name, "start_m": start, "end_m": end} for name, (start, end) in sorted(moves.heights.items())],
        "drops": [{"part_id": name, "start_m": drop.start_m, "length_m": drop.length_m, "angle_deg": round(float(np.degrees(drop.angle)), 5), "rise_m": drop.rise_m, "slope": drop.slope} for name, drop in sorted(moves.drops.items())],
        "sidesteps": [{"part_id": name, "aside": list(step.aside), "shift_m": step.shift_m, "first_m": step.first_m, "second_m": step.second_m, "length_m": step.length_m, "angle_deg": round(float(np.degrees(step.angle)), 5)}
                      for name, step in sorted(moves.sidesteps.items())],
        "clashes": [{"part_id": pair[0], "element_id": pair[1], "class": building.elements[pair[1]][0], "position_m": list(place), "reason": reason, "explanation": explain(reason, blocked, building, policy) if reason else ""}
                    for pair, place in clashes.items() for reason, blocked in [moves.left.get(pair, ("", ()))]],
        "falls": [{"part_id": piece.part, "before": None if before[piece.part].fall is None else round(before[piece.part].fall, 5), "after": None if piece.fall is None else round(piece.fall, 5), "needed": piece.needed, "verdict": piece.verdict}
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
    moves = stored_moves(drains)
    shapes = dict(follow_drains(report, {name: ends for name, ends in moves.heights.items() if name not in moves.sidesteps}, moves.drops))
    return shapes | {name: stepped_mesh(report.elements[name][2], report.straights[name], moves.heights[name], step) for name, step in moves.sidesteps.items()}
