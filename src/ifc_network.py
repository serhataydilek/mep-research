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
from itertools import combinations, product
import json
from pathlib import Path
import re
from typing import Any, Collection, Iterator, Literal, Mapping, Sequence

import ifcopenshell.util.element
import ifcopenshell.util.placement as placement
import ifcopenshell.util.system
import numpy as np

from .mesh_routing import inside_mesh, surface_distance

Point = tuple[float, float, float]
Shape = Literal["round", "rectangular"]
Kind = Literal["pressure", "heating", "vent", "drain", "gas", "sprinkler", "air", "electrical", "unknown"]
SERVICE_WORDS = Path(__file__).resolve().parents[1] / "config" / "service_words.json"
FLAT_M = 0.001  # an end face may be uneven by this much
JOINED_M = 0.02  # a linked part this close to an end of a pipe sits on that end
CLASS_SERVICES: tuple[tuple[str, Kind], ...] = (
    ("IfcDuct", "air"), ("IfcAirTerminal", "air"), ("IfcCable", "electrical"), ("IfcLightFixture", "electrical"), ("IfcLamp", "electrical"),
    ("IfcOutlet", "electrical"), ("IfcElectric", "electrical"), ("IfcSwitchingDevice", "electrical"), ("IfcAudioVisual", "electrical"),
)
PORT_M = 0.005  # a port may lie this far from the end it belongs to
SAME_SIZE = 0.02
ROUND_END = 0.9  # smallest over largest radius of a fitting's round end face
VALVE_WORDS = ("valve", "ventil", "kugelhahn", "absperrhahn", "schlagklappe", "absperrklappe", "vanne", "vana")
NOT_A_VALVE = ("faucet", "wasserhahn", "auslaufventil", "zapfventil", "damper", "ventilat")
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


@dataclass(frozen=True, order=True)
class Link:
    """Two parts that are joined, with the smaller id first."""

    first: str
    second: str
    source: Literal["ports", "geometry"]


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


def _fits(triangles: np.ndarray) -> tuple[list[Straight], str]:
    """Every direction in which the surface is a straight piece, longest first, or the reason why there is none."""
    if len(triangles) == 0:
        return [], NO_SHAPE
    normals, areas = _faces(triangles)
    _, vectors = np.linalg.eigh((normals * areas[:, None]).T @ normals)
    # A pipe as long as it is wide has no preferred direction, so its end faces are tried as well.
    results = [_along(triangles, axis, "mesh") for axis in (*vectors.T, *_main_normals(triangles, 6))]
    found: list[Straight] = []
    for piece, _ in results:
        if piece and not any(_parallel(piece, other) for other in found):
            found.append(piece)
    found.sort(key=lambda piece: -round(_length(piece), 6))
    return found, "" if found else OTHER_OUTLINE if any(reason == OTHER_OUTLINE for _, reason in results) else NOT_STRAIGHT


def _fit(triangles: np.ndarray) -> tuple[Straight | None, str]:
    found, reason = _fits(triangles)
    return (replace(found[0], direction_known=len(found) == 1) if found else None), reason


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


def port_links(model: Any) -> list[Link]:
    """Parts whose ports are connected."""
    host = {port.id(): item.RelatingObject for item in model.by_type("IfcRelNests") for port in item.RelatedObjects if port.is_a("IfcDistributionPort")}
    host |= {item.RelatingPort.id(): item.RelatedElement for item in model.by_type("IfcRelConnectsPortToElement")}
    pairs = set()
    for item in model.by_type("IfcRelConnectsPorts"):
        one, two = host.get(item.RelatingPort.id()), host.get(item.RelatedPort.id())
        if one and two and one.GlobalId != two.GlobalId:
            pairs.add(tuple(sorted((one.GlobalId, two.GlobalId))))
    return [Link(*pair, "ports") for pair in sorted(pairs)]


def _gap(centre: Any, rim: np.ndarray, triangles: np.ndarray, limit: float) -> float:
    """Distance between an end face and a surface: from its middle to a closed part, from its whole rim to an open one."""
    if (triangles.min(axis=(0, 1)) > np.max(rim, axis=0) + limit).any() or (triangles.max(axis=(0, 1)) < np.min(rim, axis=0) - limit).any():
        return np.inf
    near = surface_distance(np.vstack([centre, rim]), triangles, 2 * limit)
    return float(min(near[0], near[1:].max()))


def _rim(centre: Any, piece: Straight) -> np.ndarray:
    """Points around the end of a pipe.  For a duct, whose turn about its axis is not stored, only the middle."""
    if piece.shape != "round":
        return np.array([centre], dtype=float)
    axis = np.subtract(piece.end, piece.start) / _length(piece)
    u = np.cross(axis, np.eye(3)[np.argmin(np.abs(axis))])
    u /= np.linalg.norm(u)
    angles = np.arange(8) * np.pi / 4
    return np.array(centre) + piece.width_m / 2 * (np.cos(angles)[:, None] * u + np.sin(angles)[:, None] * np.cross(axis, u))


def joint_face(mesh: np.ndarray, other: np.ndarray, tolerance_m: float = PORT_M) -> tuple[Point, Point, float] | None:
    """The round end face with which a fitting sits on another part: its middle, the direction into the fitting and the radius.

    Nothing is returned when no end face touches the other part, or more than one does.
    """
    normals = np.cross(mesh[:, 1] - mesh[:, 0], mesh[:, 2] - mesh[:, 0])
    areas = np.linalg.norm(normals, axis=1)
    faces, normals = mesh[areas > 1e-12], normals[areas > 1e-12] / areas[areas > 1e-12, None]
    corners, found, left = np.unique(mesh.reshape(-1, 3).round(6), axis=0), [], np.ones(len(faces), dtype=bool)
    while left.any():
        n = int(np.flatnonzero(left)[0])
        normal = normals[n]
        flat = (np.abs((faces - faces[n, 0]) @ normal) <= FLAT_M).all(axis=1) & (np.abs(normals @ normal) > 0.999)
        left &= ~flat
        left[n] = False
        points = np.unique(faces[flat].reshape(-1, 3).round(6), axis=0)
        if len(points) < 8:
            continue  # a side of the fitting, not a round end
        u = np.cross(normal, np.eye(3)[np.argmin(np.abs(normal))])
        u /= np.linalg.norm(u)
        across = np.column_stack([u, np.cross(normal, u)])
        corners_2d = _hull(points @ across)
        middle = (corners_2d.min(axis=0) + corners_2d.max(axis=0)) / 2
        sizes = np.linalg.norm(corners_2d - middle, axis=1)
        if len(corners_2d) < 8 or sizes.min() < ROUND_END * sizes.max():
            continue
        centre, radius = across @ middle + normal * (faces[n, 0] @ normal), float(sizes.max())
        inward = normal if ((corners - centre) @ normal).mean() > 0 else -normal
        angles = np.arange(8) * np.pi / 4
        rim = centre + radius * (np.cos(angles)[:, None] * u + np.sin(angles)[:, None] * np.cross(normal, u))
        if _gap(centre, rim, other, tolerance_m) <= tolerance_m or inside_mesh(centre[None], other).any():
            found.append((_point(centre), _point(inward), radius))
    return found[0] if len(found) == 1 else None


def geometry_links(straights: Mapping[str, Straight], fittings: Mapping[str, np.ndarray], tolerance_m: float = PORT_M) -> list[Link]:
    """Links read from positions: an end on the fitting that fits it best, or two ends that meet in one line.

    Some programs draw a coupling as two thin discs, one on each pipe.  Then the discs are linked and not the pipes.
    """
    pairs, disc = set(), {}
    ends = [(name, piece, np.array(centre)) for name, piece in sorted(straights.items()) for centre in (piece.start, piece.end)]
    names = sorted(name for name, mesh in fittings.items() if len(mesh))
    if names and ends:
        low = np.array([fittings[name].min(axis=(0, 1)) for name in names])
        high = np.array([fittings[name].max(axis=(0, 1)) for name in names])
        for name, piece, centre in ends:
            rim = _rim(centre, piece)
            close = np.flatnonzero(((low <= centre + tolerance_m) & (high >= centre - tolerance_m)).all(axis=1))
            gap, other = min(((_gap(centre, rim, fittings[names[k]], tolerance_m), names[k]) for k in close), default=(np.inf, ""))
            if gap <= tolerance_m:
                pairs.add(tuple(sorted((name, other))))
                if np.ptp((fittings[other] - centre) @ np.subtract(piece.end, piece.start)) < FLAT_M * _length(piece):
                    disc[name, tuple(centre)] = other
    if ends:
        places = np.array([centre for _, _, centre in ends])
        for n, (name, piece, centre) in enumerate(ends):
            for k in np.flatnonzero(np.linalg.norm(places[n + 1:] - centre, axis=1) <= tolerance_m) + n + 1:
                other, second, there = ends[k]
                if other != name and _parallel(piece, second):
                    one, two = disc.get((name, tuple(centre))), disc.get((other, tuple(there)))
                    pairs.add(tuple(sorted((one, two) if one and two and one != two else (name, other))))
    return [Link(*pair, "geometry") for pair in sorted(pairs)]


def contact_links(fittings: Mapping[str, np.ndarray], others: Mapping[str, np.ndarray], tolerance_m: float = FLAT_M) -> list[Link]:
    """Fittings joined to each other, to a valve or to equipment without a pipe between them.

    They count as joined when a good part of a face, six corners or more, lies on the other surface.
    """
    parts = {name: mesh for name, mesh in {**others, **fittings}.items() if len(mesh)}
    names = sorted(parts)
    low, high = (np.array([edge(parts[name], axis=(0, 1)) for name in names]) for edge in (np.min, np.max))

    def corners_on(one: str, two: str) -> int:
        points, k = np.unique(parts[one].reshape(-1, 3).round(5), axis=0), names.index(two)
        points = points[((points >= low[k] - tolerance_m) & (points <= high[k] + tolerance_m)).all(axis=1)]
        return int((surface_distance(points, parts[two], 2 * tolerance_m) <= tolerance_m).sum()) if len(points) >= 6 else 0

    pairs = set()
    for name in sorted(name for name in fittings if name in parts):
        n = names.index(name)
        for k in np.flatnonzero(((low <= high[n] + tolerance_m) & (high >= low[n] - tolerance_m)).all(axis=1)):
            pair = tuple(sorted((name, names[k])))
            if names[k] != name and pair not in pairs and max(corners_on(name, names[k]), corners_on(names[k], name)) >= 6:
                pairs.add(pair)
    return [Link(*pair, "geometry") for pair in sorted(pairs)]


def all_links(ports: Collection[Link], geometry: Collection[Link]) -> list[Link]:
    """Port links, and geometry links of the parts that have no port link."""
    linked = {name for link in ports for name in (link.first, link.second)}
    return [*ports, *(link for link in geometry if link.first not in linked or link.second not in linked)]


def end_to_end(straights: Mapping[str, Straight], geometry: Collection[Link], links: Collection[Link], meshes: Mapping[str, np.ndarray]) -> list[Link]:
    """Joints between two pipes that meet exactly, although each has a stored link elsewhere, such as a riser with one pipe per storey.

    Both are round, equally wide and on one line, and no linked part sits on the ends that meet.
    """
    joined: dict[str, set[str]] = {}
    for link in links:
        joined.setdefault(link.first, set()).add(link.second)
        joined.setdefault(link.second, set()).add(link.first)
    result = []
    for link in geometry:
        pieces = [(name, straights.get(name)) for name in (link.first, link.second)]
        if link.second in joined.get(link.first, ()) or not all(piece and piece.shape == "round" for _, piece in pieces) or abs(pieces[0][1].width_m - pieces[1][1].width_m) > FLAT_M:
            continue
        ends = [((piece.start, piece.end), (piece.end, piece.start)) for _, piece in pieces]
        (one, far_one), (two, far_two) = min(product(*ends), key=lambda pair: float(np.linalg.norm(np.subtract(pair[0][0], pair[1][0]))))
        inward = [np.subtract(far, near) / np.linalg.norm(np.subtract(far, near)) for near, far in ((one, far_one), (two, far_two))]
        free = all(_gap(end, _rim(end, piece), meshes[other], JOINED_M) > JOINED_M and not inside_mesh(np.array([end], dtype=float), meshes[other]).any()
                   for (name, piece), end in zip(pieces, (one, two)) for other in joined.get(name, ()) if other in meshes)
        if np.linalg.norm(np.subtract(one, two)) <= FLAT_M and inward[0] @ inward[1] < -0.9999 and free:
            result.append(link)
    return result


def uncertain_joints(straights: Mapping[str, Straight], geometry: Collection[Link], links: Collection[Link], tolerance_m: float = PORT_M,
                     meshes: Mapping[str, np.ndarray] = {}) -> list[Link]:
    """Parts that look joined although no link says so.  They must not be moved apart.

    These are contacts that ``all_links`` left out, and pipes that end on the side of another pipe
    without a fitting between them.  An end on which a linked part sits is joined already.
    """
    joined: dict[str, set[str]] = {}
    for link in links:
        joined.setdefault(link.first, set()).add(link.second)
        joined.setdefault(link.second, set()).add(link.first)
    pairs = {(link.first, link.second) for link in geometry if link.second not in joined.get(link.first, ())}
    names = sorted(straights)
    if names:
        starts = np.array([straights[name].start for name in names], dtype=float)
        axes = np.array([straights[name].end for name in names]) - starts
        lengths = np.linalg.norm(axes, axis=1)
        axes /= lengths[:, None]
        reach = np.array([min(straights[name].width_m, straights[name].height_m) / 2 for name in names]) + tolerance_m
        for name in names:
            for end in (straights[name].start, straights[name].end):
                rim = _rim(end, straights[name])
                if any(_gap(end, rim, meshes[other], JOINED_M) <= JOINED_M for other in joined.get(name, ()) if other in meshes):
                    continue
                along = ((end - starts) * axes).sum(axis=1)
                aside = np.linalg.norm(end - starts - along[:, None] * axes, axis=1)
                for k in np.flatnonzero((aside <= reach) & (along > tolerance_m) & (along < lengths - tolerance_m)):
                    near = joined.get(name, set())
                    if names[k] != name and names[k] not in near and not near & joined.get(names[k], set()):
                        pairs.add(tuple(sorted((name, names[k]))))
    return [Link(*pair, "geometry") for pair in sorted(pairs)]


def settle_directions(straights: Mapping[str, Straight], meshes: Mapping[str, np.ndarray], links: Collection[Link], tolerance_m: float = PORT_M) -> dict[str, Straight]:
    """Turn ducts of unknown direction so that their ends are the faces that the linked parts touch.

    The direction with the most touched ends counts.  With a tie, or with no contact, it stays unknown.
    """
    joined: dict[str, set[str]] = {name: set() for name, piece in straights.items() if not piece.direction_known}
    for link in links:
        for name, other in ((link.first, link.second), (link.second, link.first)):
            if name in joined and other in meshes:
                joined[name].add(other)
    result = dict(straights)
    for name, others in joined.items():
        points = meshes[name].reshape(-1, 3)
        scored = []
        for piece in _fits(meshes[name])[0]:
            axis = np.subtract(piece.end, piece.start) / _length(piece)
            faces = [(centre, points[np.abs((points - centre) @ axis) <= FLAT_M]) for centre in (piece.start, piece.end)]
            scored.append((sum(any(_gap(centre, rim, meshes[other], tolerance_m) <= tolerance_m for other in others) for centre, rim in faces), piece))
        best = max((score for score, _ in scored), default=0)
        chosen = [piece for score, piece in scored if score == best]
        if best and len(chosen) == 1:
            result[name] = replace(chosen[0], direction_known=True)
    return result


def service_words(path: Path = SERVICE_WORDS) -> dict[str, list[str]]:
    return json.loads(path.read_text(encoding="utf-8"))


def is_valve(name: str) -> bool:
    """Whether a flow controller sits in the pipe like a valve.  Faucets, dampers and meters do not count."""
    lowered = name.lower()
    return any(word in lowered for word in VALVE_WORDS) and not any(word in lowered for word in NOT_A_VALVE)


def _tokens(text: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[^\W_]+", text.casefold()))


def service_kind(system_names: Sequence[str], type_name: str, words: Mapping[str, Sequence[str]]) -> tuple[Kind, str]:
    """What a part carries, and the word that says so.

    The names of its systems count before its type name.  Whole words are compared, and a word
    that is part of a longer matching one is ignored.  Names that point to several kinds give
    "unknown", because a drain must not be treated like a water pipe.
    """
    for names in (system_names, [type_name]):
        found: dict[str, str] = {}
        for tokens in map(_tokens, names):
            hits = []
            for kind, listed in words.items():
                for word in listed:
                    wanted = _tokens(word)
                    hits += [(n, n + len(wanted), kind, word) for n in range(len(tokens) - len(wanted) + 1) if tokens[n:n + len(wanted)] == wanted]
            for first, last, kind, word in sorted(hits):
                if not any(a <= first and last <= b and b - a > last - first for a, b, _, _ in hits):
                    found.setdefault(kind, word)
        if len(found) == 1:
            return next(iter(found.items()))
        if found:
            return "unknown", ", ".join(found.values())
    return "unknown", ""


def _layers(element: Any) -> list[str]:
    """The names of the drawing layers of a part."""
    shapes = list(element.Representation.Representations) if getattr(element, "Representation", None) else []
    items = [item for shape in shapes for item in shape.Items]
    shapes += [item.MappingSource.MappedRepresentation for item in items if item.is_a("IfcMappedItem")]
    layers = [layer for shape in shapes for layer in shape.LayerAssignments or ()]
    for item in items:
        layers += getattr(item, "LayerAssignment", None) or getattr(item, "LayerAssignments", None) or ()  # IFC4, IFC2X3
    return sorted({layer.Name for layer in layers if layer.Name})


def element_service(element: Any, words: Mapping[str, Sequence[str]]) -> tuple[Kind, str]:
    """The service of a part from its IFC systems, else from its name, its property Medium, its IFC class, or its layer."""
    names = []
    for system in ifcopenshell.util.system.get_element_systems(element):
        names += [text for text in (system.Name, system.ObjectType, getattr(system, "LongName", None), getattr(system, "PredefinedType", None)) if text]
    kind, word = service_kind(names, element.Name or "", words)
    if not word:
        for values in ifcopenshell.util.element.get_psets(element, psets_only=True).values():
            # The word goes with its property, because KV is cold water there and a voltage elsewhere.
            if values.get("Medium"):
                kind, word = service_kind([f"Medium {values['Medium']}"], "", words)
    if not word:
        # In IFC2X3 only the type object says that a terminal is, for example, a lamp.
        for part in filter(None, (element, ifcopenshell.util.element.get_type(element))):
            for prefix, service in CLASS_SERVICES:
                if part.is_a().startswith(prefix):
                    return service, part.is_a()
        return service_kind(_layers(element), "", words)
    return kind, word
