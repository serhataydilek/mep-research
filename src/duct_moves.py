"""New shapes for ducts that were moved, and the exact check of the result.

The search in ``duct_runs`` works with upright prisms around the parts.  Here every changed part gets
its real new shape, and all of them are compared with everything in the building.  What makes a new
clash is taken back and searched again without that height.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from multiprocessing import Pool
from typing import Any

import numpy as np

from .building_repair import Pair, Report, _neighbours, describe, outside_pairs, surface_clashes
from .duct_joints import between, heights_on, insulation, joint_on
from .duct_runs import NEVER_STOPS, Heights, Moves, Offset, Run, RunPolicy, Stretch, at_far_end, hose_ends, read_runs, search
from .ifc_network import Straight
from .mesh_detours import moved, tube_mesh

Meshes = Mapping[str, Sequence[np.ndarray]]
BEND_STEPS = 6
ROUND_SIDES = 24
REASONS = {
    "HELD": "The duct is joined to {by} and has no straight piece between, where it could change its height",
    "NO_FREE_HEIGHT": "There is no free height within {reach} m{beside}. A smaller duct or another route is needed",
    "NEEDS_LOWER_CEILING": "The duct would only be clear below the ceiling, so it needs a lower ceiling or a smaller duct",
    "NO_ROOM_FOR_BENDS": "There is a free height, but the straight ducts beside it are too short for the bends that lead there",
    "OTHER_DUCTS": "There is a free height, but the ducts around it leave no room to get there",
    "UPRIGHT": "The duct runs upright here, so it would have to move sideways",
    "FLEXIBLE": "A flexible duct touches it and has to be pulled aside",
}


@dataclass(frozen=True)
class DuctMoves:
    runs: tuple[Run, ...]
    moves: Moves
    meshes: dict[str, list[np.ndarray]]  # the new pieces of every changed part
    left: dict[Pair, tuple[str, tuple[str, ...]]]  # clashes that stay, why, and the parts that are in the way


UP = np.array([0.0, 0.0, 1.0])


def offset_line(line: Straight, offset: Offset, aside: np.ndarray = UP) -> np.ndarray:
    """The middle line of an offset, with its bends as short straight steps.  It goes up, or in the given direction."""
    along = np.subtract(line.end, line.start)
    along = along / np.linalg.norm(along)
    rise = abs(offset.to_m - offset.from_m)
    depth = line.width_m if line.shape == "round" else line.height_m
    turn = np.linspace(0, offset.angle, BEND_STEPS + 1)
    bend = depth * np.stack([np.sin(turn), 1 - np.cos(turn)], axis=1)
    points = np.concatenate([bend, np.array([offset.length_m, rise]) - bend[::-1]])
    if np.linalg.norm(points[BEND_STEPS] - points[BEND_STEPS + 1]) < 1e-4:  # nothing straight between the bends, up to rounding
        points = np.delete(points, BEND_STEPS, axis=0)
    points[:, 1] = offset.from_m + np.sign(offset.to_m - offset.from_m) * points[:, 1]
    return np.array(line.start) + (offset.start_m + points[:, :1]) * along + points[:, 1:] * aside


def offset_mesh(line: Straight, offset: Offset, aside: np.ndarray = UP) -> np.ndarray:
    """A closed duct along an offset."""
    points = offset_line(line, offset, aside)
    along = np.subtract(line.end, line.start)
    along = along / np.linalg.norm(along)
    side = np.cross(aside, along)
    side /= np.linalg.norm(side)
    tangents = np.gradient(points, axis=0)
    tangents[0], tangents[-1] = along, along
    steps = np.diff(points, axis=0)
    steps /= np.linalg.norm(steps, axis=1)[:, None]
    stretch = np.ones(len(points))
    for index in range(1, len(points) - 1):  # mitred: the section stands in the middle between two steps
        middle = steps[index - 1] + steps[index]
        tangents[index] = middle / np.linalg.norm(middle)
        stretch[index] = 1 / float(tangents[index] @ steps[index])
    if line.shape == "round":
        turn = np.arange(ROUND_SIDES) * 2 * np.pi / ROUND_SIDES
        section = np.stack([np.cos(turn), np.sin(turn)], axis=1) * line.width_m / 2
    else:
        section = np.array([[-1, -1], [1, -1], [1, 1], [-1, 1]]) * [line.width_m / 2, line.height_m / 2]
    rings = np.array([point + section[:, :1] * side + section[:, 1:] * wide * np.cross(tangent, side)
                      for point, tangent, wide in zip(points, tangents, stretch)])
    faces = []
    for one, two in zip(rings, rings[1:]):
        for index in range(len(section)):
            after = (index + 1) % len(section)
            faces += [[one[index], two[after], one[after]], [one[index], two[index], two[after]]]
    for ring, sign in ((rings[0], 1), (rings[-1], -1)):
        faces += [[ring[0], *(ring[n], ring[n + 1])[::sign]] for n in range(1, len(section) - 1)]
    mesh = np.array(faces)
    volume = np.einsum("ij,ij->", mesh[:, 0] - points[0], np.cross(mesh[:, 1] - points[0], mesh[:, 2] - points[0]))
    return mesh if volume > 0 else mesh[:, ::-1]


def _height_at(report: Report, moves: Moves, part: str, other: str) -> float:
    """How far a part moves where another one is joined to it."""
    stretches = moves.stretches.get(part, ())
    if len(stretches) < 2:
        return stretches[0].height_m if stretches else 0.0
    place = sum(joint_on(report, part, other)) / 2
    return next((item.height_m for item in stretches if place <= item.end_m), stretches[-1].height_m)


def follow(report: Report, runs: Sequence[Run], moves: Moves) -> dict[str, list[np.ndarray]]:
    """The new shape of every part that changes: its stretches in their order, then its offsets."""
    up, new = np.array([0, 0, 1.0]), {}
    offsets: dict[str, list[Offset]] = defaultdict(list)
    for offset in moves.offsets:
        offsets[offset.part].append(offset)
    for part, stretches in moves.stretches.items():
        mesh = report.elements[part][2]
        if len(stretches) == 1:
            if stretches[0].height_m:
                new[part] = [mesh + stretches[0].height_m * up]
            continue
        line, own = report.straights[part], sorted(offsets[part], key=lambda offset: offset.start_m)
        starts = [stretches[0].start_m, *(offset.start_m + offset.length_m for offset in own)]
        ends = [*(offset.start_m for offset in own), stretches[-1].end_m]
        new[part] = [between(mesh, line, low, high) + item.height_m * up for item, low, high in zip(stretches, starts, ends)]
        new[part] += [offset_mesh(line, offset) for offset in own]
    for part, (kind, bottom, top) in followers(report, runs, moves).items():
        mesh = report.elements[part][2]
        if kind == "upright":
            z = mesh[..., 2]
            new[part] = [mesh + np.where(z > (z.min() + z.max()) / 2, top, bottom)[..., None] * up]
        else:
            ends = hose_ends(report, part, min(end.at for run in runs for end in run.ends if end.part == part))
            new[part] = [mesh + hose_lift(mesh, ends, bottom, top)[..., None] * up]
    return new


def hose_lift(points: np.ndarray, ends: tuple[np.ndarray, np.ndarray], first: float, second: float) -> np.ndarray:
    """How far points of a flexible duct move up when its two ends do.  It stays level where it starts and ends."""
    along = ends[1] - ends[0]
    share = np.clip((points - ends[0]) @ along / max(float(along @ along), 1e-9), 0, 1)
    share = share * share * (3 - 2 * share)
    return first * (1 - share) + second * share


def followers(report: Report, runs: Sequence[Run], moves: Moves) -> dict[str, tuple[str, float, float]]:
    """Upright ducts with the movement of their lower and upper end, flexible ones with that of their first and other end."""
    ends_of: dict[str, list[tuple[str, float]]] = defaultdict(list)
    kinds = {}
    for run in runs:
        for end in run.ends:
            if end.kind != "fixed" and end.part in report.elements:
                kinds[end.part] = end.kind
                ends_of[end.part].append((end.at, _height_at(report, moves, end.at, end.part)))
    found = {}
    for part, ends in ends_of.items():
        ends.sort()
        if kinds[part] == "upright":
            on_top = lambda at: heights_on(report, part, at)[0] == "top"
        else:
            on_top = lambda at: at_far_end(report, part, ends[0][0], at)
        top = next((height for at, height in ends if on_top(at)), 0.0)
        bottom = next((height for at, height in ends if not on_top(at)), 0.0)
        if bottom or top:
            found[part] = kinds[part], bottom, top
    return found


def _contacts(report: Report, pieces: Mapping[str, np.ndarray], everything: Mapping[str, np.ndarray], jobs: int) -> set[Pair]:
    """Pairs of parts whose pieces cut each other.  Pieces are named part/number; joined parts are left out."""
    of = lambda piece: piece.rsplit("/", 1)[0]
    joined = _neighbours((link.first, link.second) for link in [*report.links, *report.uncertain])
    names = np.array(sorted(everything))
    low, high = np.array([everything[name].min(axis=(0, 1)) for name in names]), np.array([everything[name].max(axis=(0, 1)) for name in names])
    tasks = []
    for piece, mesh in pieces.items():
        near = names[((low <= mesh.max(axis=(0, 1))) & (high >= mesh.min(axis=(0, 1)))).all(axis=1)]
        near = [name for name in map(str, near) if of(name) != of(piece) and of(name) not in joined.get(of(piece), ())]
        if near:
            tasks.append(({piece: mesh}, {name: everything[name] for name in near}))
    if jobs == 1 or len(tasks) < 50:
        found = [surface_clashes(*task) for task in tasks]
    else:
        with Pool(jobs) as pool:
            found = pool.starmap(surface_clashes, tasks, chunksize=16)
    return {(of(piece), of(name)) for result in found for piece, name in result}


def new_clashes(report: Report, meshes: Meshes, *, jobs: int = 4) -> set[Pair]:
    """Clashes of the changed parts, with each other and with everything else, that were not there before."""
    pieces = {f"{name}/{number}": mesh for name, items in meshes.items() for number, mesh in enumerate(items)}
    if not pieces:
        return set()
    others = {f"{name}/": item[2] for name, item in report.elements.items() if name not in meshes and not item[0].startswith(NEVER_STOPS)}
    after = {tuple(sorted(pair)) if set(pair) <= set(meshes) else pair for pair in _contacts(report, pieces, {**others, **pieces}, jobs)}
    before = lambda one, two: surface_clashes({one: report.elements[one][2]}, {two: report.elements[two][2]}, report.straights)
    own = insulation(report)
    return {pair for pair in after if pair not in own and not before(*pair)}


def _still_there(report: Report, clashes: Collection[Pair], meshes: Meshes) -> set[Pair]:
    left = set()
    for pair in clashes:
        one, two = (meshes.get(name, [report.elements[name][2]]) for name in pair)
        if not set(pair) & set(meshes) or any(surface_clashes({"one": first}, {"two": second}) for first in one for second in two):
            left.add(pair)
    return left


def move_ducts(report: Report, clashes: Collection[Pair], policy: RunPolicy = RunPolicy(), *, jobs: int = 4, rounds: int = 25) -> DuctMoves:
    """Move ducts so that the given clashes go and no new one comes."""
    runs = read_runs(report)
    if not runs or not clashes:
        heights = Heights(report, runs, clashes, policy)
        return DuctMoves(tuple(runs), Moves({}, ()), {}, {pair: heights.reason(pair, heights.still) for pair in clashes})
    heights, chosen = search(report, runs, clashes, policy, jobs=jobs)
    for number in range(rounds + 1):
        moves = heights.moves(chosen)
        meshes = follow(report, runs, moves)
        wrong = new_clashes(report, meshes, jobs=jobs)
        if not wrong:
            break
        for name in {name for pair in wrong for name in pair if name in meshes}:
            heights.forbid(name, chosen, everything=number >= rounds - 5)
        chosen = heights.choose(chosen)
    else:
        chosen, moves, meshes = heights.still, Moves({}, ()), {}
    return DuctMoves(tuple(runs), moves, meshes, {pair: heights.reason(pair, chosen) for pair in sorted(_still_there(report, clashes, meshes))})


def with_new_pipes(report: Report, places: Sequence[Mapping[str, Any]]) -> Report:
    """The building after the pipe repair: every repaired pipe at its new place."""
    elements, services, file_of = dict(report.elements), dict(report.services), dict(report.file_of)
    gone = {name for place in places for name in place["removed_ids"]}
    for place in places:
        file = file_of[place["removed_ids"][0]] if place["removed_ids"] else ""
        shapes = [("IfcFlowSegment", tube_mesh(line["points_m"], line["radius_m"])) for line in (*place["new_pipes"], *place["kept_pipes"])]
        for item in place["fittings"]:  # a reducer can be 1 mm long
            legs = [tube_mesh([item["position_m"], end], item["body_radius_m"]) for end in item["ends_m"] if end != item["position_m"]]
            shapes += [("IfcFlowFitting", np.concatenate(legs))] if legs else []
        for number, (kind, mesh) in enumerate(shapes):
            name = f"repaired place {place['place_id']}, piece {number}"
            elements[name], services[name], file_of[name] = (kind, "new pipe", mesh), (kind, "pressure", ""), file
        for valve in place["moved_parts"]:
            for name in valve["part_ids"]:
                elements[name] = *report.elements[name][:2], moved(report.elements[name][2], np.array(valve["matrix"]))
                gone.discard(name)
    keep = lambda links: [link for link in links if not {link.first, link.second} & gone]
    elements = {name: item for name, item in elements.items() if name not in gone}
    return replace(report, elements=elements, services={name: item for name, item in services.items() if name not in gone}, file_of=file_of,
                   straights={name: line for name, line in report.straights.items() if name not in gone}, links=keep(report.links), uncertain=keep(report.uncertain))


def explain(reason: str, blocked_by: Sequence[str], report: Report, policy: RunPolicy) -> str:
    parts = " and ".join(sorted({describe(name, report) for name in blocked_by}))
    return REASONS[reason].format(by=parts or "a part that stays", beside=f" beside {parts}" if parts else "", reach=policy.farthest_m) + "."


def repair_ducts(report: Report, places: Sequence[Mapping[str, Any]], clashes: Mapping[Pair, Sequence[float]] | None = None, *, jobs: int = 4) -> dict[str, Any]:
    """Move the ducts of a building whose pipes are repaired.  ``clashes`` are those of the ducts, with their places."""
    if clashes is None:
        clashes = {pair: place for pair, (service, place) in outside_pairs(report, jobs=jobs).items() if service == "air"}
    wide, *less = report.settings.clearances_m
    policy = RunPolicy(clearance_m=wide, least_clearance_m=min((wide, *less)))
    after = with_new_pipes(report, places)
    result = move_ducts(after, {pair for pair in clashes if set(pair) <= set(after.elements)}, policy, jobs=jobs)
    adjusted = followers(after, result.runs, result.moves)
    heights = [abs(stretch.height_m) for stretches in result.moves.stretches.values() for stretch in stretches]
    return {
        "summary": {
            "clashes_before": len(clashes), "clashes_after": len(result.left), "parts_moved": len(result.moves.stretches),
            "uprights_adjusted": sum(kind == "upright" for kind, *_ in adjusted.values()), "hoses_adjusted": sum(kind == "flexible" for kind, *_ in adjusted.values()),
            "offsets": len(result.moves.offsets), "bends_added": 2 * len(result.moves.offsets), "largest_move_m": max(heights, default=0.0), "runs": len(result.runs),
        },
        "policy": {"clearance_m": policy.clearance_m, "least_clearance_m": policy.least_clearance_m, "step_m": policy.step_m, "farthest_m": policy.farthest_m, "shortest_upright_m": policy.shortest_upright_m},
        "moved": [{"part_id": part, "stretches": [[round(item.start_m, 5), round(item.end_m, 5), item.height_m] for item in stretches]} for part, stretches in sorted(result.moves.stretches.items())],
        "offsets": [{"part_id": item.part, "start_m": round(item.start_m, 5), "length_m": round(item.length_m, 5), "from_m": item.from_m, "to_m": item.to_m, "angle_deg": round(float(np.degrees(item.angle)), 5)}
                    for item in result.moves.offsets],
        "adjusted": [{"part_id": part, "kind": kind, "first_m": first, "second_m": second} for part, (kind, first, second) in sorted(adjusted.items())],
        "clashes": [{"part_id": pair[0], "element_id": pair[1], "class": report.elements[pair[1]][0], "position_m": list(place), "reason": reason, "explanation": explain(reason, blocked, after, policy) if reason else ""}
                    for pair, place in sorted(clashes.items()) for reason, blocked in [result.left.get(pair, ("", ()))]],
    }


def changed_ducts(report: Report, ducts: Mapping[str, Any]) -> dict[str, list[np.ndarray]]:
    """The new shape of every duct that the results change."""
    return follow(report, read_runs(report), moves_from(ducts)) if ducts["moved"] else {}


def moves_from(ducts: Mapping[str, Any]) -> Moves:
    """The movements as they are stored in the results."""
    return Moves({item["part_id"]: tuple(Stretch(*stretch) for stretch in item["stretches"]) for item in ducts["moved"]},
                 tuple(Offset(item["part_id"], item["start_m"], item["length_m"], item["from_m"], item["to_m"], float(np.radians(item["angle_deg"]))) for item in ducts["offsets"]))
