"""Read pipes and ducts from IFC files of any schema into one simple description.

The straight pieces of a network are stored in several ways: as an extruded circle or
rectangle, as a hollow profile, or as plain triangles.  ``read_straight`` tries the exact
round solid first, then the positions of the ports, then the triangles alone, and records
which of them it used.  A piece that is not understood always comes with a reason.

The solid of a rectangular duct is not used for its direction.  Revit draws many ducts from
their plan outline: in DigitalHub v1 the solid points along the duct in 16 of 434 cases.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from itertools import combinations
from typing import Any, Iterator, Literal, Sequence

import ifcopenshell.util.placement as placement
import ifcopenshell.util.system
import numpy as np

Point = tuple[float, float, float]
Shape = Literal["round", "rectangular"]
FLAT_M = 0.001  # an end face may be uneven by this much
PORT_M = 0.005  # a port may lie this far from the end it belongs to
SAME_SIZE = 0.02
NOT_STRAIGHT, NO_SHAPE, OTHER_OUTLINE = "NOT_STRAIGHT", "NO_SHAPE", "OUTLINE_NOT_ROUND_OR_RECTANGULAR"


@dataclass(frozen=True)
class Straight:
    """A straight pipe or duct in metres.

    ``width_m`` is the more level side of a rectangle, or the longer one when both are equally level.
    ``direction_known`` is false for a solid box without telling ports: it is read along its longest
    side, which is wrong for ducts shorter than they are wide.
    """

    start: Point
    end: Point
    shape: Shape
    width_m: float
    height_m: float
    source: Literal["solid", "ports", "mesh"]
    direction_known: bool = True


def _point(values: Any) -> Point:
    return tuple(float(value) for value in values)


def _rectangle(start: Any, end: Any, sides: Sequence[tuple[np.ndarray, float]], source: Any) -> Straight:
    (_, width), (_, height) = sorted(sides, key=lambda side: (round(abs(float(side[0][2])), 3), -side[1]))
    return Straight(_point(start), _point(end), "rectangular", float(width), float(height), source)


def _exact(element: Any, scale: float) -> Straight | None:
    """The piece as its author drew it, when it is one circle extruded at a right angle."""
    shapes = element.Representation.Representations if element.Representation else ()
    body = [shape for shape in shapes if shape.RepresentationIdentifier == "Body"] or shapes
    items = [item for shape in body for item in shape.Items]
    if len(items) != 1 or not items[0].is_a("IfcExtrudedAreaSolid"):
        return None
    solid = items[0]
    profile, along = solid.SweptArea, np.array(solid.ExtrudedDirection.DirectionRatios, dtype=float)
    along /= np.linalg.norm(along)
    if not profile.is_a("IfcCircleProfileDef") or abs(along[2]) < 1 - 1e-6:
        return None
    matrix = placement.get_local_placement(element.ObjectPlacement)
    if solid.Position:
        matrix = matrix @ placement.get_axis2placement(solid.Position)
    inside = placement.get_axis2placement(profile.Position) if profile.Position else np.eye(4)
    start = (matrix @ np.array([*inside[:2, 3], 0, 1]))[:3]
    end = start + matrix[:3, :3] @ along * solid.Depth
    size = float(2 * profile.Radius * scale)
    return Straight(_point(start * scale), _point(end * scale), "round", size, size, "solid")


def _faces(triangles: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Unit normals and areas of all triangles that have an area."""
    normals = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
    areas = np.linalg.norm(normals, axis=1)
    real = areas > 1e-12
    return normals[real] / areas[real, None], areas[real] / 2


def _main_normals(triangles: np.ndarray, count: int) -> Iterator[np.ndarray]:
    """The directions that most of the surface faces, largest first; opposite sides count together."""
    normals, areas = _faces(triangles)
    while len(areas) and count:
        same = np.abs(normals @ normals[np.argmax(areas)]) > 1 - 1e-6
        yield normals[np.argmax(areas)]
        normals, areas, count = normals[~same], areas[~same], count - 1


def _hull(points: np.ndarray) -> np.ndarray:
    """Corners of the convex outline of 2D points, counter-clockwise."""
    ordered = np.unique(np.round(points, 6), axis=0)

    def half(chain: np.ndarray) -> list[np.ndarray]:
        kept: list[np.ndarray] = []
        for point in chain:
            while len(kept) > 1:
                (ax, ay), (bx, by) = kept[-1] - kept[-2], point - kept[-1]
                if ax * by - ay * bx > 1e-9:
                    break
                kept.pop()
            kept.append(point)
        return kept[:-1]

    return np.array(half(ordered) + half(ordered[::-1]))


def _outline(points: np.ndarray, sides: np.ndarray) -> tuple[Shape, np.ndarray, tuple[float, float]] | None:
    """Shape, centre and size of the outer edge of 2D points.  ``sides`` are possible directions of a rectangle."""
    corners = _hull(points)
    if len(corners) < 4:
        return None
    if len(corners) >= 6:
        # Least-squares circle: x^2 + y^2 = 2ax + 2by + c.
        (a, b, c), *_ = np.linalg.lstsq(np.column_stack([2 * corners, np.ones(len(corners))]), (corners**2).sum(axis=1), rcond=None)
        distances = np.linalg.norm(corners - (a, b), axis=1)
        radius = float(distances.max())
        if distances.min() >= (1 - SAME_SIZE) * radius:
            return "round", np.array([a, b]), (2 * radius, 2 * radius)
    x, y = corners.T
    area = abs(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1))) / 2
    for side in sides:
        turned = corners @ np.column_stack([side, (-side[1], side[0])])
        size = np.ptp(turned, axis=0)
        if area >= (1 - SAME_SIZE) * size[0] * size[1]:
            middle = (turned.min(axis=0) + turned.max(axis=0)) / 2
            return "rectangular", middle[0] * side + middle[1] * np.array([-side[1], side[0]]), (float(size[0]), float(size[1]))
    return None


def _along(triangles: np.ndarray, axis: np.ndarray, source: Any) -> tuple[Straight | None, str]:
    """The piece when it runs in the given direction: two flat ends with the same outline."""
    axis = axis / np.linalg.norm(axis)
    points = np.unique(triangles.reshape(-1, 3).round(7), axis=0)
    heights = points @ axis
    low, high = heights.min(), heights.max()
    first, second = heights - low <= FLAT_M, high - heights <= FLAT_M
    if high - low <= 2 * FLAT_M or not (first | second).all():
        return None, NOT_STRAIGHT
    u = np.cross(axis, np.eye(3)[np.argmin(np.abs(axis))])
    u /= np.linalg.norm(u)
    across = np.column_stack([u, np.cross(axis, u)])
    normals = np.array([normal @ across for normal in _main_normals(triangles, 6) if abs(normal @ axis) < 0.01])
    sides = normals / np.linalg.norm(normals, axis=1)[:, None] if len(normals) else np.empty((0, 2))
    ends = [_outline(points[chosen] @ across, sides) for chosen in (first, second)]
    if None in ends:
        return None, OTHER_OUTLINE
    (shape, centre, size), (other_shape, other_centre, other_size) = ends
    if shape != other_shape or np.linalg.norm(centre - other_centre) > 2 * FLAT_M or np.abs(np.subtract(size, other_size)).max() > max(FLAT_M, SAME_SIZE * max(size)):
        return None, NOT_STRAIGHT
    middle = across @ ((centre + other_centre) / 2)
    start, end = middle + low * axis, middle + high * axis
    if shape == "round":
        return Straight(_point(start), _point(end), "round", *size, source), ""
    side = next(side for side in sides if (found := _outline(points[first] @ across, np.array([side]))) and found[2] == size)
    return _rectangle(start, end, [(across @ side, size[0]), (across @ np.array([-side[1], side[0]]), size[1])], source), ""


def _length(piece: Straight) -> float:
    return float(np.linalg.norm(np.subtract(piece.end, piece.start)))


def _parallel(one: Straight, two: Straight) -> bool:
    return abs(np.dot(np.subtract(one.end, one.start), np.subtract(two.end, two.start))) > (1 - 1e-6) * _length(one) * _length(two)


def _fit(triangles: np.ndarray) -> tuple[Straight | None, str]:
    if len(triangles) == 0:
        return None, NO_SHAPE
    normals, areas = _faces(triangles)
    _, vectors = np.linalg.eigh((normals * areas[:, None]).T @ normals)
    # A pipe as long as it is wide has no preferred direction, so its end faces are tried as well.
    results = [_along(triangles, axis, "mesh") for axis in (*vectors.T, *_main_normals(triangles, 6))]
    found = [piece for piece, _ in results if piece]
    if found:
        longest = max(found, key=lambda piece: round(_length(piece), 6))
        return replace(longest, direction_known=all(_parallel(piece, longest) for piece in found)), ""
    return None, OTHER_OUTLINE if any(reason == OTHER_OUTLINE for _, reason in results) else NOT_STRAIGHT


def fit_straight(triangles: np.ndarray) -> Straight | None:
    """The straight pipe or duct with this surface, from the triangles alone.

    A solid box fits in three directions and is taken along its longest side.
    """
    return _fit(triangles)[0]


def _port_positions(element: Any, scale: float) -> list[np.ndarray]:
    ports = ifcopenshell.util.system.get_ports(element)
    return [placement.get_local_placement(port.ObjectPlacement)[:3, 3] * scale for port in ports if port.ObjectPlacement]


def _between_ports(element: Any, triangles: np.ndarray, scale: float) -> Straight | None:
    """The piece along the line between two ports that lie at the middle of its ends.

    A duct can have more ports for its branches.  Nothing is returned when they allow several directions.
    """
    found = []
    for one, two in combinations(_port_positions(element, scale) if len(triangles) else [], 2):
        if np.linalg.norm(two - one) > 2 * FLAT_M and (piece := _along(triangles, two - one, "ports")[0]):
            if max(np.linalg.norm(one - piece.start), np.linalg.norm(two - piece.end)) <= PORT_M:
                found.append(piece)
    return found[0] if found and all(_parallel(piece, found[0]) for piece in found) else None


def read_straight(element: Any, triangles: np.ndarray, scale: float) -> tuple[Straight | None, str]:
    """The straight piece, or the reason why there is none.

    ``triangles`` are in world coordinates and metres; ``scale`` turns file units into metres.
    """
    if found := _exact(element, scale) or _between_ports(element, triangles, scale):
        return found, ""
    return _fit(triangles)
