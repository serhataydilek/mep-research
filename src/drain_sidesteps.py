"""Take upright drains around a beam or a duct.

An upright pipe cannot pass an obstacle by a new height.  It goes aside over two bends of up to 45
degrees, runs past the obstacle, and comes back the same way, so that both of its ends stay in place.
Water may run down through such bends.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import replace

import numpy as np

from .building_repair import Report, surface_clashes
from .drain_moves import DROP_END_M, DrainMoves, DrainPolicy, Sidestep, drop_size, moved_line, moved_mesh
from .duct_joints import between
from .duct_moves import offset_line, offset_mesh
from .duct_runs import NEVER_STOPS, Offset, _grown, _heights_over, is_upright
from .ifc_network import Straight
from .mesh_detours import tube_mesh

DIRECTIONS = 16


def offsets_of(step: Sidestep) -> tuple[Offset, Offset]:
    return Offset("", step.first_m, step.length_m, 0.0, step.shift_m, step.angle), Offset("", step.second_m, step.length_m, step.shift_m, 0.0, step.angle)


def stepped_mesh(mesh: np.ndarray, line: Straight, heights: tuple[float, float], step: Sidestep) -> list[np.ndarray]:
    """The three straight pieces of a pipe with a sidestep, and the two pairs of bends between them."""
    mesh, line = moved_mesh(mesh, line, heights), moved_line(line, heights)
    aside, length = np.array([*step.aside, 0.0]), float(np.linalg.norm(np.subtract(line.end, line.start)))
    return [between(mesh, line, 0, step.first_m),
            between(mesh, line, step.first_m + step.length_m, step.second_m) + step.shift_m * aside,
            between(mesh, line, step.second_m + step.length_m, length),
            *(offset_mesh(line, offset, aside) for offset in offsets_of(step))]


class _Room:
    """The building with all moves so far."""

    def __init__(self, report: Report, moves: DrainMoves) -> None:
        self.bodies = {name: np.concatenate(moves.meshes[name]) if name in moves.meshes else item[2] for name, item in report.elements.items() if not item[0].startswith(NEVER_STOPS)}
        self.names = np.array(sorted(self.bodies))
        self.low = np.array([self.bodies[name].min(axis=(0, 1)) for name in self.names])
        self.high = np.array([self.bodies[name].max(axis=(0, 1)) for name in self.names])

    def near(self, low: np.ndarray, high: np.ndarray) -> dict[str, np.ndarray]:
        return {str(name): self.bodies[name] for name in self.names[((self.low < high) & (self.high > low)).all(axis=1)]}

    def put(self, name: str, mesh: np.ndarray) -> None:
        index = int(np.searchsorted(self.names, name))
        self.bodies[name], self.low[index], self.high[index] = mesh, mesh.min(axis=(0, 1)), mesh.max(axis=(0, 1))


def _find(line: Straight, others: Collection[str], room: _Room, name: str, policy: DrainPolicy, clear: float) -> Sidestep | None:
    """The smallest free sidestep past the given parts.  Nothing may touch the pipe where it is aside."""
    start, along = np.array(line.start), np.subtract(line.end, line.start)
    length = float(np.linalg.norm(along))
    along = along / length
    radius = line.width_m / 2
    reach = policy.farthest_m + radius + clear
    low, high = np.minimum(line.start, line.end) - [reach, reach, 0], np.maximum(line.start, line.end) + [reach, reach, 0]
    beside = {other: mesh for other, mesh in room.near(low, high).items() if other != name}
    turn = np.arange(DIRECTIONS) * 2 * np.pi / DIRECTIONS
    ring = np.stack([np.cos(turn), np.sin(turn)], axis=1)
    for shift in np.arange(1, round(policy.farthest_m / policy.step_m) + 1) * policy.step_m:
        size, angle = (float(value) for value in drop_size(np.array(shift), line.width_m))
        heights = [_heights_over(start[:2] + _grown(ring * (radius + shift), clear), room.bodies[other]) for other in others]
        heights = [item for item in heights if len(item)]
        if not heights:
            return None
        places = (np.array([min(item[:, 0].min() for item in heights) - radius - clear, max(item[:, 1].max() for item in heights) + radius + clear]) - start[2]) * np.sign(along[2])
        first, second = float(min(places)) - size, float(max(places))
        if first < DROP_END_M or second + size + DROP_END_M > length:
            return None
        bend = line.width_m * np.tan(angle / 2)
        stops = np.array([first, first + bend, first + size - bend, second + bend, second + size - bend, second + size])
        for aside in ring:
            out = np.array([0, 0, 1, 1, 0, 0])[:, None] * shift * np.array([*aside, 0.0])
            path = start + stops[:, None] * along + out
            mesh = tube_mesh([tuple(point) for point in path], radius + clear)
            around = {other: item for other, item in beside.items() if (item.min(axis=(0, 1)) < mesh.max(axis=(0, 1))).all() and (item.max(axis=(0, 1)) > mesh.min(axis=(0, 1))).all()}
            if not surface_clashes({"pipe": mesh}, around):
                return Sidestep((round(float(aside[0]), 5), round(float(aside[1]), 5)), round(float(shift), 5), round(first, 5), round(second, 5), round(size, 5), angle)
    return None


def add_sidesteps(report: Report, moves: DrainMoves, policy: DrainPolicy = DrainPolicy()) -> DrainMoves:
    """Take the upright drains that still clash around what is in their way."""
    against: dict[str, list[str]] = {}
    for pair, (reason, _) in sorted(moves.left.items()):
        for part, other in (pair, pair[::-1]):
            if reason == "UPRIGHT" and part in report.straights and report.services[part][1] in ("drain", "vent") and is_upright(report, part):
                against.setdefault(part, []).append(other)
                break
    room, steps, heights, meshes, left = _Room(report, moves), {}, dict(moves.heights), dict(moves.meshes), dict(moves.left)
    for part, others in against.items():
        ends = heights.get(part, (0.0, 0.0))
        line, known = moved_line(report.straights[part], ends), [other for other in others if other in room.bodies]
        step = _find(line, known, room, part, policy, policy.clearance_m) or _find(line, known, room, part, policy, policy.least_clearance_m)
        if step is None:
            continue
        pieces = stepped_mesh(report.elements[part][2], report.straights[part], ends, step)
        if any(surface_clashes({str(n): piece for n, piece in enumerate(pieces)}, {other: room.bodies[other]}) for other in known):
            continue
        steps[part], heights[part], meshes[part] = step, ends, pieces
        room.put(part, np.concatenate(pieces))
        for other in others:
            left.pop((part, other), None)
            left.pop((other, part), None)
    return replace(moves, heights=heights, meshes=meshes, left=left, sidesteps=steps)
