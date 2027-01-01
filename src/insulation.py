"""Insulation follows its pipe: how thick it is, and where there is room for it on a new route."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

import numpy as np

from .building_repair import Report, _neighbours
from .mesh_detours import mesh_contacts
from .mesh_routing import Point, inside_mesh, surface_distance
from .repaired_building import repaired_building

STEP_M = 0.005
THINNEST_M, THICKEST_M = 0.003, 0.2


def thickness_on(report: Report, part: str, cover: str) -> float | None:
    """How thick the insulation on a straight round pipe is, or None if it does not lie round it."""
    line = report.straights.get(part)
    if line is None or line.shape != "round" or cover not in report.elements:
        return None
    start, along = np.array(line.start), np.subtract(line.end, line.start)
    points = report.elements[cover][2].reshape(-1, 3).astype(float) - start
    aside = points - np.outer(points @ along / (along @ along), along)
    thick = float(np.linalg.norm(aside, axis=1).max()) - line.width_m / 2
    return round(thick, 4) if THINNEST_M <= thick <= THICKEST_M else None


def cut_by(mesh: np.ndarray, radius: float, points: np.ndarray) -> bool:
    """Whether a part reaches into a round body with its middle line on the points.  A body that all of it lies in, such as the ground, does not."""
    if (surface_distance(points, mesh, 2 * radius) < radius - 1e-4).any():
        return True
    inside = inside_mesh(points, mesh)
    return bool(inside.any() and not inside.all())


def middle_points(lines: Sequence[tuple[Point, Point]]) -> np.ndarray:
    return np.concatenate([np.linspace(a, b, max(2, int(np.ceil(np.linalg.norm(np.subtract(b, a)) / STEP_M)) + 1)) for a, b in lines])


def near_removed(removed: Collection[str], joined: Mapping[str, set[str]]) -> set[str]:
    """What the removed parts of a place were joined to, with the fitting or the pipe behind it.  New insulation may reach into these, as into a valve at the end of the line."""
    near = {other for name in removed for other in joined[name]}
    return near | {other for name in near for other in joined[name]}


class RoomForInsulation:
    """The building after all repairs, to ask whether insulation on a new piece would cut into another part.

    Insulation may pass through what a pipe may pass through as well, and may touch other insulation.
    """

    def __init__(self, report: Report, results: Mapping[str, Any]) -> None:
        after, _, _ = repaired_building(report, results)
        self.report = report
        soft = (*report.settings.penetrable, "IfcOpening", "IfcSpace")
        self.names = np.array([name for name, item in sorted(after.elements.items()) if name not in report.insulation and not item[0].startswith(soft)], dtype=object)
        self.meshes = [after.elements[name][2] for name in self.names]
        self.low = np.array([mesh.min(axis=(0, 1)) for mesh in self.meshes]).reshape(-1, 3)
        self.high = np.array([mesh.max(axis=(0, 1)) for mesh in self.meshes]).reshape(-1, 3)
        self.joined = _neighbours((link.first, link.second) for link in report.links)

    def own(self, place_ids: Collection[int], removed: Collection[str]) -> set[str]:
        """The pieces of these places and what they are joined to, with the fitting or the pipe behind it."""
        return near_removed(removed, self.joined) | {name for name in self.names if name.startswith(("pipe of place ", "repaired place ")) and int(name.split(",")[0].rsplit(" ", 1)[1]) in place_ids}

    def free(self, lines: Sequence[tuple[Point, Point]], radius: float, own: Collection[str]) -> bool:
        points = middle_points(lines)
        near = ((self.low <= points.max(axis=0) + radius) & (self.high >= points.min(axis=0) - radius)).all(axis=1)
        return not any(self.names[n] not in own and cut_by(self.meshes[n], radius, points) for n in np.flatnonzero(near))

    def new_cuts(self, cover: str, mesh: np.ndarray, part: str) -> list[str]:
        """What insulation cuts into at its new place, where it moved with its part, and did not cut into before."""
        own = {part, *self.joined[part]}
        near = ((self.low <= mesh.max(axis=(0, 1))) & (self.high >= mesh.min(axis=(0, 1)))).all(axis=1)
        found = [self.names[n] for n in np.flatnonzero(near) if self.names[n].split(", ")[0] not in own and len(mesh_contacts(mesh, self.meshes[n]))]
        before = self.report.elements
        return [name for name in found if name not in before or not len(mesh_contacts(before[cover][2], before[name][2]))]
