"""Where ducts meet other parts, whether the files say so or not."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Literal

import numpy as np

from .mesh_detours import mesh_gap
from .mesh_routing import inside_mesh

if TYPE_CHECKING:
    from .building_repair import Pair, Report
    from .ifc_network import Straight

TOUCH_M = 0.02  # joined parts are at most this far apart
BESIDE_M = 0.005  # a part that is joined to something already must be this close to count as joined here too
END_M = 0.06  # a joint this close to the end of a duct is at its end
WRAP_M = 0.15  # insulation is at most this thick
DUCTS = ("IfcFlowSegment", "IfcFlowFitting", "IfcFlowController")
EQUIPMENT = ("IfcEnergyConversionDevice", "IfcFlowMovingDevice", "IfcFlowTreatmentDevice", "IfcFlowStorageDevice")

Side = Literal["bottom", "top", "side"]


def between(mesh: np.ndarray, line: Straight, start: float, end: float) -> np.ndarray:
    """The part of a straight duct between two places on its line."""
    along = np.subtract(line.end, line.start)
    along = along / np.linalg.norm(along)
    at = (mesh - np.array(line.start)) @ along
    return mesh + (np.clip(at, start, end) - at)[..., None] * along


def joint_on(report: Report, part: str, other: str) -> tuple[float, float]:
    """Where along a straight part another one is joined to it."""
    line = report.straights[part]
    start, along = np.array(line.start), np.subtract(line.end, line.start)
    length = float(np.linalg.norm(along))
    points = np.unique(report.elements[other][2].reshape(-1, 3), axis=0) if other in report.elements else start[None]
    mesh = report.elements[part][2].reshape(-1, 3)
    beside = np.maximum(mesh.min(axis=0) - points, points - mesh.max(axis=0)).max(axis=1)
    at = (points[beside <= max(0.05, float(beside.min()) + 0.01)] - start) @ along / length
    return float(np.clip(at.min(), 0, length)), float(np.clip(at.max(), 0, length))


def heights_on(report: Report, upright: str, other: str) -> tuple[Side, float, float]:
    """At which end of an upright duct another part is joined to it, or on its side, and the heights of the joint."""
    line = report.straights[upright]
    length, joint = abs(line.end[2] - line.start[2]), joint_on(report, upright, other)
    low, high = joint if line.end[2] > line.start[2] else (length - joint[1], length - joint[0])
    bottom, on_top = min(line.start[2], line.end[2]), low + high > length
    side: Side = "top" if on_top and high >= length - END_M else "bottom" if not on_top and low <= END_M else "side"
    return side, bottom + low, bottom + high


def insulation(report: Report) -> set[Pair]:
    """Ducts with the coverings that are insulation on them or on a part that is joined to them.

    Insulation goes round a duct and is not much larger.  It is no obstacle for the duct inside it.
    """
    ducts = np.array(sorted(name for name, (kind, service, _) in report.services.items() if service == "air" and kind in DUCTS and name in report.elements))
    covers = [name for name, item in report.elements.items() if item[0] == "IfcCovering"]
    if not len(ducts) or not covers:
        return set()
    low, high = np.array([report.elements[name][2].min(axis=(0, 1)) for name in ducts]), np.array([report.elements[name][2].max(axis=(0, 1)) for name in ducts])
    stays = set(map(str, ducts))
    found = {(part, cover) for cover, part in report.insulation.items() if part in stays and cover in report.elements}  # as the file says it
    for cover in covers:
        mesh = report.elements[cover][2]
        below, above = low - mesh.min(axis=(0, 1)), mesh.max(axis=(0, 1)) - high
        inside = (np.minimum(below[:, 2], above[:, 2]) > 0) & (np.maximum(below, above).max(axis=1) < WRAP_M)
        found |= {(str(duct), cover) for duct in ducts[inside]}
    inner = {}
    for duct, cover in found:
        inner.setdefault(duct, set()).add(cover)
    for link in report.links if inner else ():
        for one, two in ((link.first, link.second), (link.second, link.first)):
            found |= {(two, cover) for cover in inner.get(one, ())}
    return found


def _runs_through(line: Straight, mesh: np.ndarray) -> bool:
    """Whether a straight duct enters a part and comes out again."""
    points = np.linspace(line.start, line.end, max(3, round(float(np.linalg.norm(np.subtract(line.end, line.start))) / 0.02)))
    inside = inside_mesh(points, mesh)
    return bool(inside.any() and not inside[0] and not inside[-1])


def loose_contacts(report: Report) -> frozenset[Pair]:
    """Ducts that touch another duct, a grille or equipment although no file says that they are joined.

    Only a part with an end that joins nothing yet can be joined like this: a duct with an open end, a grille
    without any joint, or a fitting or hose with one joint at most.
    """
    kinds = {name: item[0] for name, item in report.elements.items()}
    service = lambda name: report.services[name][1] if name in report.services else "unknown"
    ducts = {name for name, kind in kinds.items() if kind in DUCTS and service(name) == "air"}
    grilles = {name for name, kind in kinds.items() if kind == "IfcFlowTerminal" and service(name) == "air"}
    units = {name for name, kind in kinds.items() if kind in EQUIPMENT and service(name) != "electrical"}
    names = np.array(sorted(ducts | grilles | units))
    if not ducts:
        return frozenset()
    joined: dict[str, set[str]] = defaultdict(set)
    for link in (*report.links, *report.uncertain):
        joined[link.first].add(link.second)
        joined[link.second].add(link.first)
    bodies = {name: report.elements[name][2] for name in names}
    low, high = np.array([bodies[name].min(axis=(0, 1)) for name in names]), np.array([bodies[name].max(axis=(0, 1)) for name in names])

    def beside(mesh: np.ndarray, reach: float) -> list[str]:
        return list(map(str, names[((low <= mesh.max(axis=(0, 1)) + reach) & (high >= mesh.min(axis=(0, 1)) - reach)).all(axis=1)]))

    found = set()
    for name in names:
        mesh, line = bodies[name], report.straights.get(name)
        if name in ducts and line is not None:
            length = float(np.linalg.norm(np.subtract(line.end, line.start)))
            taken = [joint_on(report, name, other) for other in joined[name] if other in kinds]
            for at, point in ((0.0, line.start), (length, line.end)):
                if any(first - END_M <= at <= last + END_M for first, last in taken):
                    continue
                face, centre = between(mesh, line, max(0.0, at - 0.01), min(length, at + 0.01)), np.array(point)
                for other in beside(face, TOUCH_M):
                    index = np.searchsorted(names, other)
                    if other != name and other not in joined[name] and (centre >= low[index] - TOUCH_M).all() and (centre <= high[index] + TOUCH_M).all() and mesh_gap(face, bodies[other], 2 * TOUCH_M) <= TOUCH_M:
                        found.add((name, other))
        elif name not in units and len(joined[name]) < (1 if name in grilles else 2):
            reach = BESIDE_M if joined[name] else TOUCH_M
            for other in beside(mesh, reach):
                if other != name and other not in joined[name] and (other in ducts or name in ducts) and mesh_gap(mesh, bodies[other], 2 * TOUCH_M) <= reach:
                    found.add((name, other))
    through = lambda one, two: one in ducts and one in report.straights and _runs_through(report.straights[one], bodies[two])
    return frozenset(tuple(sorted(map(str, pair))) for pair in found if not through(*pair) and not through(*pair[::-1]))
