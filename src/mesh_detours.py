"""Repair clashing parts of a pipe network, tees included.

The network is walked outward from every clash until each branch reaches a place where the
pipe can be cut: far enough away, on a straight piece, with free space around it.  Equipment is
never moved; the walk stops there.  Valves move with their pipe, but only where leaving them in
place did not help.  A pipe that already runs inside a wall or slab may stay there.  Everything between the cuts is removed and
rebuilt as a small tree: the two largest ends are joined first, the others branch off it.

Repairs are searched in parallel and accepted one after another, so a repair that conflicts
with an accepted one is searched again around it.  What cannot be repaired stays unchanged.

Going round something costs four bends.  Where a run can shift as a whole up to its next corners
it costs none, so every repair is also tried with its ends moved on past these corners.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from hashlib import sha256
from heapq import heapify, heappop, heappush
from itertools import combinations, islice
from math import inf, sqrt
from multiprocessing import Pool
import pickle
from typing import Callable, Collection, Iterator, Mapping, Sequence

import numpy as np

from .mesh_routing import MeshObstacle, Penetration, Point, Port, RouteReport, RouteRequest, inside_mesh, _samples, check_route, route_request, stub_end, surface_distance
from .pipe_fittings import STRAIGHT_COSINE, Fitting, FittingSizes, fit, touches_itself
from .simple_routes import MOST_BENDS, simple_routes

TUBE_SIDES = 12
STEP_M = 0.05
GAP_LIMIT_M = 0.1  # larger gaps are not measured
TOUCH_M = 0.001
SHIFT_M = 10.0  # a run is followed this far to its next corner
SIMPLE_STEP_M = 0.025  # simple routes are tried this far apart
SHIFT_BACK_M = 0.8  # room for the corner to move along the pipe behind it
LONGER_FOR_ROOM_M = 0.5  # a repair may get this much longer to leave room for insulation
AROUND_M = 1.0 + SHIFT_BACK_M  # besides the margin, obstacles this far from the ends are known to a search
SAME_LINE_M = 0.005
SHORT_PIPE_M = 0.3  # a pipe up to this length may go together with the fittings on it
FEW_BENDS = 2
LOCAL_BENDS = 4  # what a repair costs that goes round something and comes back
MOST_ENDS = 4
# Simple routes that pass the quick test, that are measured exactly, and that are tried as the main line of a tree.
LISTED_ROUTES, CHECKED_ROUTES, CHECKED_TREES = 60, 12, 6
HOPELESS = ("END_BLOCKED", "FIXED_PART_AT_CLASH", "SINGLE_END", "VALVE_IN_LOOP", "VALVE_SIZE")  # another grid does not help
PipeLine = tuple[tuple[Point, ...], float]  # centreline and radius


@dataclass(frozen=True)
class InlinePart:
    """A valve with the reducers on both sides: one rigid body between the ends of two pipes."""

    start: Point
    end: Point
    radius_m: float  # of the pipes, not of the body
    triangles: np.ndarray
    members: tuple[str, ...]  # the valve and its reducers


@dataclass(frozen=True)
class PipeNetwork:
    """Movable parts only.  A link to any other id ends at something that must stay in place."""

    segments: Mapping[str, tuple[Point, Point, float]]
    fittings: Mapping[str, Point]
    links: tuple[tuple[str, str], ...]
    inline: Mapping[str, InlinePart] = field(default_factory=dict)
    # Where a fitting sits on a part that stays: a new pipe of the given radius can start there.
    faces: Mapping[tuple[str, str], tuple[Port, float]] = field(default_factory=dict)
    # Parts joined to a part that stays, seen from the network.  Pushed into each other, they may touch the pipe at its end.
    behind: Mapping[str, frozenset[str]] = field(default_factory=dict)
    connected: Mapping[str, frozenset[str]] = field(default_factory=dict)  # equipment without a link that a pipe ends in
    ground: frozenset[str] = frozenset()  # large bodies, such as the ground, that pipes may stay inside
    last: frozenset[str] = frozenset()  # parts that move only when nothing else helps
    covers: Mapping[str, frozenset[str]] = field(default_factory=dict)  # the insulation on a part and on what is joined to it, which is no obstacle for a new pipe
    sizes: Mapping[str, FittingSizes] = field(default_factory=dict)  # by part; parts without sizes get routes without fittings
    room: Mapping[str, tuple[float, ...]] = field(default_factory=dict)  # free distances for insulation, widest first, that a repair keeps if it costs no bend


@dataclass(frozen=True)
class PlacedPart:
    """A valve body at its new place.  The new pipe runs through it from ``start`` to ``end``."""

    part_id: str
    members: tuple[str, ...]
    start: Point
    end: Point
    matrix: tuple[tuple[float, ...], ...]  # three rows of rotation and shift from the old place to the new one
    triangles: np.ndarray


@dataclass(frozen=True)
class FixedEnd:
    """The flat end of a pipe at a part that stays."""

    point: Point
    axis: Point
    radius_m: float
    part_id: str


@dataclass(frozen=True)
class RepairPolicy:
    clearances_m: tuple[float, ...] = (0.025, 0.01)
    windows_m: tuple[float, ...] = (0.4, 1.0, 2.5)
    margins_m: tuple[float, ...] = (0.6, 1.0, 1.5)
    grid_step_m: float = 0.05
    steps_per_reach: float = 1.5  # thin pipes get a finer grid, at most this many times radius plus clearance
    maximum_penetration_m: float = 0.6
    longer_in_wall_m: float = 0.25  # a pipe may run this much further inside a wall that holds its end
    maximum_nodes: int = 4_000_000
    tee_positions: int = 6
    bend_cost_m: float = 0.25  # a bend counts like this much pipe
    few_bends_only: bool = False  # accept only repairs that add at most FEW_BENDS bends
    rounds: int = 5
    # Window, margin, grid step and node limit of the searches for what is left.  The coarse grid gets thin
    # pipes round something large within the limit, the fine one finds narrow gaps.
    last_searches: tuple[tuple[float, float, float, int], ...] = ((1.0, 1.5, 0.1, 4_000_000), (2.5, 1.5, 0.1, 4_000_000), (0.4, 0.4, 0.025, 4_000_000))


@dataclass(frozen=True)
class Repair:
    status: str  # CLEARED or NOT_CLEARED
    clashing_ids: frozenset[str]
    removed_ids: frozenset[str] = frozenset()
    new_pipes: tuple[PipeLine, ...] = ()
    kept_pipes: tuple[PipeLine, ...] = ()  # what is left of the pipes that were cut
    clearance_m: float | None = None
    minimum_gap_m: float | None = None
    penetrations: tuple[Penetration, ...] = ()
    reasons: tuple[str, ...] = ()
    blocked_by: tuple[str, ...] = ()  # obstacles that caused the last failed attempt
    spots: tuple[Point, ...] = ()  # points of the network that clashed here
    placed_parts: tuple[PlacedPart, ...] = ()
    straights: tuple[tuple[Point, Point, float], ...] = ()  # the new pipes cut to length between the fittings
    fittings: tuple[Fitting, ...] = ()
    fixed_ends: tuple[FixedEnd, ...] = ()  # only for unrepaired clashes
    narrow: Repair | None = None  # the repair before it was widened, for the case that the wide one clashes after all


@dataclass(frozen=True)
class _End:
    """A place where the rebuilt part joins the remaining network."""

    port: Port
    radius_m: float
    kept: tuple[Point, ...]  # remaining piece of the cut pipe, empty at a fixed part


@dataclass(frozen=True)
class _Region:
    clashing: frozenset[str]
    removed: frozenset[str]
    fixed: frozenset[str]
    covers: frozenset[str]  # insulation that goes with the removed parts
    ends: tuple[_End, ...]
    nodes: frozenset[int]
    # Every valve with the ends that lie on the side of its start; no ends are known inside a loop.
    inline: tuple[tuple[str, InlinePart, frozenset[Point] | None], ...] = ()
    fixed_ends: tuple[FixedEnd, ...] = ()
    beside: bool = False  # an accepted repair took the rest of a pipe before it could be cut
    sizes: FittingSizes | None = None
    pieces: np.ndarray = field(default_factory=lambda: np.empty((0, 5)))  # middle, length and radius of every removed piece
    bends: int = 0  # elbows among the removed parts
    others: int = 0  # further regions that this one solves as well
    shifted: tuple["_Region", ...] = ()  # the same region with some ends moved on past the next corner of their run


def box_mesh(low: Sequence[float], high: Sequence[float]) -> np.ndarray:
    corners = np.array([[(low, high)[(n >> k) & 1][k] for k in range(3)] for n in range(8)], dtype=float)
    faces = [(0, 2, 3), (0, 3, 1), (4, 5, 7), (4, 7, 6), (0, 1, 5), (0, 5, 4), (2, 6, 7), (2, 7, 3), (0, 4, 6), (0, 6, 2), (1, 3, 7), (1, 7, 5)]
    return corners[np.array(faces)]


def tube_mesh(points: Sequence[Point], radius_m: float) -> np.ndarray:
    """One closed prism per straight piece, wide enough to contain the round pipe."""
    angles = np.arange(TUBE_SIDES) * 2 * np.pi / TUBE_SIDES
    outer = radius_m / np.cos(np.pi / TUBE_SIDES)
    pieces = []
    for a, b in zip(np.asarray(points[:-1], float), np.asarray(points[1:], float)):
        along = (b - a) / np.linalg.norm(b - a)
        side = np.cross(along, np.eye(3)[np.argmin(np.abs(along))])
        side /= np.linalg.norm(side)
        ring = outer * (np.cos(angles)[:, None] * side + np.sin(angles)[:, None] * np.cross(along, side))
        first, second = a + ring, b + ring
        next_first, next_second = np.roll(first, -1, axis=0), np.roll(second, -1, axis=0)
        ends = np.broadcast_to(a, first.shape), np.broadcast_to(b, first.shape)
        for triple in ((first, next_first, next_second), (first, next_second, second), (ends[0], next_first, first), (ends[1], second, next_second)):
            pieces.append(np.stack(triple, axis=1))
    return np.concatenate(pieces)


def _edge_hits(starts: np.ndarray, ends: np.ndarray, triangles: np.ndarray) -> np.ndarray:
    a, edge1, edge2 = triangles[:, 0], triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0]
    along = (ends - starts)[:, None]
    h = np.cross(along, edge2[None])
    determinant = (edge1[None] * h).sum(axis=2)
    usable = np.abs(determinant) > 1e-14
    inverse = np.where(usable, 1 / np.where(usable, determinant, 1), 0)
    relative = starts[:, None] - a[None]
    u = (relative * h).sum(axis=2) * inverse
    q = np.cross(relative, edge1[None])
    v, w = (along * q).sum(axis=2) * inverse, (edge2[None] * q).sum(axis=2) * inverse
    tiny = 1e-6
    row, column = np.nonzero(usable & (u > tiny) & (v > tiny) & (u + v < 1 - tiny) & (w > tiny) & (w < 1 - tiny))
    return starts[row] + w[row, column][:, None] * (ends - starts)[row]


def mesh_contacts(first: np.ndarray, second: np.ndarray) -> np.ndarray:
    """Points where the surfaces cut through each other; touching faces do not count."""
    low = np.maximum(first.min(axis=(0, 1)), second.min(axis=(0, 1)))
    high = np.minimum(first.max(axis=(0, 1)), second.max(axis=(0, 1)))
    if (low > high).any():
        return np.empty((0, 3))
    first, second = (mesh[((mesh.min(axis=1) <= high) & (mesh.max(axis=1) >= low)).all(axis=1)].astype(float) for mesh in (first, second))
    found = [np.empty((0, 3))]
    for edges, faces in ((first, second), (second, first)):
        starts, ends = np.concatenate([edges[:, n] for n in range(3)]), np.concatenate([edges[:, (n + 1) % 3] for n in range(3)])
        for i in range(0, len(starts), 400):
            for j in range(0, len(faces), 2000):
                found.append(_edge_hits(starts[i:i + 400], ends[i:i + 400], faces[j:j + 2000]))
    return np.concatenate(found)


def _edges(mesh: np.ndarray, low: np.ndarray, high: np.ndarray) -> np.ndarray:
    """The edges of a mesh that reach into a box, each once, as start and end."""
    pairs = np.concatenate([mesh[:, [n, (n + 1) % 3]] for n in range(3)])
    pairs = pairs[((pairs.min(axis=1) <= high) & (pairs.max(axis=1) >= low)).all(axis=1)]
    swap = [tuple(a) > tuple(b) for a, b in pairs.round(7).tolist()]
    pairs[swap] = pairs[swap][:, ::-1]
    return pairs[np.unique(pairs.round(7).reshape(-1, 6), axis=0, return_index=True)[1]]


def _edge_distance(first: np.ndarray, second: np.ndarray) -> float:
    """Smallest distance between two sets of line pieces."""
    smallest = np.inf
    for n in range(0, len(first), 200):
        p, d = first[n:n + 200, None, 0], first[n:n + 200, None, 1] - first[n:n + 200, None, 0]
        q, e = second[None, :, 0], second[None, :, 1] - second[None, :, 0]
        r = p - q
        a, c, f = (d * d).sum(-1), (d * r).sum(-1), (e * r).sum(-1)
        b, g = (d * e).sum(-1), (e * e).sum(-1)
        a, g = np.maximum(a, 1e-18), np.maximum(g, 1e-18)
        denominator = a * g - b * b
        s = np.clip(np.where(denominator > 1e-14 * a * g, (b * f - c * g) / np.where(denominator > 0, denominator, 1), 0), 0, 1)
        t = np.clip((b * s + f) / g, 0, 1)
        s = np.clip((b * t - c) / a, 0, 1)
        smallest = min(smallest, float(np.linalg.norm(r + s[..., None] * d - t[..., None] * e, axis=-1).min()))
    return smallest


def mesh_gap(first: np.ndarray, second: np.ndarray, limit: float) -> float:
    """Distance between two bodies: 0 when they cut each other or one lies inside the other, never more than ``limit``."""
    first, second = first.astype(float), second.astype(float)
    low, high = np.maximum(first.min(axis=(0, 1)), second.min(axis=(0, 1))) - limit, np.minimum(first.max(axis=(0, 1)), second.max(axis=(0, 1))) + limit
    if (low > high).any():
        return limit
    if len(mesh_contacts(first, second)) or inside_mesh(first[0, :1], second).any() or inside_mesh(second[0, :1], first).any():
        return 0.0
    near = [mesh[((mesh.min(axis=1) <= high) & (mesh.max(axis=1) >= low)).all(axis=1)] for mesh in (first, second)]
    if not len(near[0]) or not len(near[1]):
        return limit
    smallest = limit
    for one, two in (near, near[::-1]):
        points = np.unique(one.reshape(-1, 3), axis=0)
        points = points[((points >= low) & (points <= high)).all(axis=1)]
        if len(points):
            smallest = min(smallest, float(surface_distance(points, two, limit).min()))
    edges = [_edges(mesh, low, high) for mesh in near]
    return min(smallest, _edge_distance(*edges)) if len(edges[0]) and len(edges[1]) else smallest


def _local(obstacles: Sequence[MeshObstacle], points: Sequence[Point], reach: float) -> list[MeshObstacle]:
    low, high = _boxes(obstacles)
    near = (low <= np.max(points, axis=0) + reach) & (high >= np.min(points, axis=0) - reach)
    return [obstacles[n] for n in np.flatnonzero(near.all(axis=1))]


def _boxes(obstacles: Sequence[MeshObstacle]) -> tuple[np.ndarray, np.ndarray]:
    return np.array([item.low for item in obstacles]).reshape(-1, 3), np.array([item.high for item in obstacles]).reshape(-1, 3)


def _stub_blocked(request: RouteRequest, obstacles: Sequence[MeshObstacle]) -> tuple[str, ...]:
    """Cheap test of the two stub ends, so hopeless searches never build a grid.  Names what is in the way."""
    reach = request.radius_m + request.clearance_m + 1e-6
    ends = np.array([stub_end(request.start, request, rising=True), stub_end(request.goal, request, rising=False)])
    return tuple(item.obstacle_id for item in _local(obstacles, ends, reach)
                 if (surface_distance(ends, item.triangles, 2 * reach) < reach).any() or inside_mesh(ends, item.triangles).any())


def _length_inside(pieces: np.ndarray, wall: MeshObstacle) -> tuple[float, Point]:
    """Length of the pipe pieces (middle, length, radius) that lie in a wall or cut its surface, and one point there."""
    held = inside_mesh(pieces[:, :3], wall.triangles) | (surface_distance(pieces[:, :3], wall.triangles, 1.0) < pieces[:, 4])
    chosen = pieces[held]
    return float(chosen[:, 3].sum()), tuple(round(float(v), 6) for v in chosen[len(chosen) // 2, :3]) if len(chosen) else (0.0, 0.0, 0.0)


def _pieces(tree: Sequence[PipeLine]) -> np.ndarray:
    rows = []
    for points, radius in tree:
        for a, b in zip(np.asarray(points[:-1], float), np.asarray(points[1:], float)):
            length = float(np.linalg.norm(b - a))
            count = max(1, round(length / 0.01))
            rows += [(*(a + (b - a) * (n + 0.5) / count), length / count, radius) for n in range(count)]
    return np.array(rows)


class _Graph:
    """The network as points about 5 cm apart, so that distances and cuts are simple walks."""

    def __init__(self, network: PipeNetwork) -> None:
        self.network, self.owner, self.position, self.offset = network, [], [], []
        self.neighbours: list[list[tuple[int, float]]] = []
        self.fixed: dict[int, set[str]] = {}
        self.span: dict[str, tuple[int, int]] = {}
        for name, (start, end, _) in network.segments.items():
            a, b = np.asarray(start, float), np.asarray(end, float)
            length = float(np.linalg.norm(b - a))
            count = max(1, round(length / STEP_M))
            first = len(self.owner)
            for n in range(count + 1):
                self._node(name, a + (b - a) * n / count, length * n / count)
            for n in range(first, first + count):
                self._edge(n, n + 1, length / count)
            self.span[name] = first, first + count
        for name, point in network.fittings.items():
            self.span[name] = len(self.owner), len(self.owner)
            self._node(name, np.asarray(point, float), 0.0)
        self.members = {name: item.members for name, item in network.inline.items()}
        for name, item in network.inline.items():
            first = len(self.owner)
            for point in (item.start, item.end):
                self._node(name, np.asarray(point, float), 0.0)
            self._edge(first, first + 1, float(np.linalg.norm(np.subtract(item.end, item.start))))
            self.span |= {member: (first, first + 1) for member in item.members}
        fixed_links = []
        for one, two in network.links:
            if one not in self.span:
                one, two = two, one
            if one not in self.span:
                continue
            if two in self.span:
                if self.owner[self.span[one][0]] == self.owner[self.span[two][0]]:
                    continue  # inside a valve body
                pairs = [(float(np.linalg.norm(self.position[i] - self.position[j])), i, j) for i in set(self.span[one]) for j in set(self.span[two])]
                distance, i, j = min(pairs)
                self._edge(i, j, distance)
            else:
                fixed_links.append((one, two))
        # A link to a fixed part belongs to the pipe end that no other link uses.
        self.faces: dict[int, tuple[Port, float]] = {}
        for one, two in fixed_links:
            if face := network.faces.get((one, two)):
                node, position = len(self.owner), np.asarray(face[0].position, float)
                self._node(one, position, 0.0)
                self._edge(self.span[one][0], node, float(np.linalg.norm(position - self.position[self.span[one][0]])))
                self.faces[node], self.fixed[node] = face, {two}
                continue
            ends = sorted(set(self.span[one]), key=lambda n: (len(self.neighbours[n]) + len(self.fixed.get(n, ())), n))
            self.fixed.setdefault(ends[0], set()).add(two)
        # An open pipe end stays where it is, like an end at a fixed part.
        for name in network.segments:
            for node in self.span[name]:
                if len(self.neighbours[node]) == 1 and node not in self.fixed:
                    self.fixed[node] = set()

    def _node(self, owner: str, position: np.ndarray, offset: float) -> None:
        self.owner.append(owner)
        self.position.append(position)
        self.offset.append(offset)
        self.neighbours.append([])

    def _edge(self, i: int, j: int, length: float) -> None:
        self.neighbours[i].append((j, length))
        self.neighbours[j].append((i, length))


def _nodes_near(graph: _Graph, name: str, targets: Sequence[MeshObstacle]) -> list[int]:
    """Points of one part that touch the given obstacles; at least the closest point."""
    first, last = graph.span[name]
    nodes = np.arange(first, last + 1)
    if name not in graph.network.segments:
        return sorted({first, last})
    points, limit = np.array([graph.position[n] for n in nodes]), graph.network.segments[name][2] / np.cos(np.pi / TUBE_SIDES) + 0.03
    found, closest = np.zeros(len(nodes), dtype=bool), (np.inf, 0)
    for item in targets:
        distance = surface_distance(points, item.triangles, 1.0)
        found |= (distance < limit) | inside_mesh(points, item.triangles)
        closest = min(closest, (float(distance.min()), int(distance.argmin())))
    return nodes[found].tolist() if found.any() else [int(nodes[closest[1]])]


def _regions(graph: _Graph, seeds: Mapping[str, Sequence[int]], obstacles: Sequence[MeshObstacle], window: float, clearance: float, taken: set[int],
             hold: frozenset[str] = frozenset(), *, shift: bool = True) -> list[_Region]:
    """Walk outward from the clashes and return the separate parts to rebuild.

    Parts in ``hold`` are treated as fixed.  With ``shift`` each region also lists its versions with ends moved on.
    """
    segments = graph.network.segments
    free: dict[str, np.ndarray] = {}
    low, high = _boxes(obstacles)
    ground = graph.network.ground
    earth = [item for item in obstacles if item.obstacle_id in ground]
    earth_low, earth_high = _boxes(earth) if earth else (np.empty((0, 3)), np.empty((0, 3)))

    def is_free(name: str) -> np.ndarray:
        if name not in free:
            first, last = graph.span[name]
            points, reach = np.array(graph.position[first:last + 1]), segments[name][2] + clearance
            state = np.ones(len(points), dtype=bool)
            near = ((low <= points.max(axis=0) + reach) & (high >= points.min(axis=0) - reach)).all(axis=1)
            for n in np.flatnonzero(near):
                if obstacles[n].obstacle_id != name and obstacles[n].obstacle_id not in graph.network.covers.get(name, ()):
                    if obstacles[n].obstacle_id in ground and inside_mesh(points, obstacles[n].triangles).all():
                        continue
                    state &= (surface_distance(points, obstacles[n].triangles, 2 * reach) >= reach) & ~inside_mesh(points, obstacles[n].triangles)
            free[name] = state
        return free[name]

    distance = {node: 0.0 for nodes in seeds.values() for node in nodes}
    came: dict[int, int | None] = {node: None for node in distance}
    queue = [(0.0, node) for node in distance]
    heapify(queue)
    cuts, done = [], set()
    fixed_at = {node: set(names) for node, names in graph.fixed.items()}
    while queue:
        walked, node = heappop(queue)
        if node in done:
            continue
        done.add(node)
        name, before = graph.owner[node], came[node]
        if name in segments and before is not None and graph.owner[before] == name and walked >= window:
            first = graph.span[name][0]
            stub = 2 * (segments[name][2] + clearance)
            step = 1 if node > before else -1
            count = int(np.ceil(stub / STEP_M)) + 1
            back = [node - step * n for n in range(count + 1)]
            if all(graph.span[name][0] <= n <= graph.span[name][1] and n in done for n in back) and all(is_free(name)[n - first] for n in back):
                cuts.append((node, step))
                continue
        if node in taken:
            cuts.append((node, 0))
            continue
        for following, length in graph.neighbours[node]:
            if graph.owner[following] in hold:
                fixed_at.setdefault(node, set()).update(graph.members.get(graph.owner[following], (graph.owner[following],)))
                continue
            if following not in done and walked + length < distance.get(following, np.inf):
                distance[following], came[following] = walked + length, node
                heappush(queue, (walked + length, following))
    cut_at = {node: step for node, step in cuts}
    result, left = [], set(done)

    def reached(start: int, without: tuple[int, int] = (-1, -1)) -> set[int]:
        group, stack = set(), [start]
        while stack:
            node = stack.pop()
            if node in group:
                continue
            group.add(node)
            stack += [other for other, _ in graph.neighbours[node] if other in done and other not in group and {node, other} != set(without)
                      and not (node in cut_at and other in cut_at and graph.owner[node] == graph.owner[other] and _facing_away(node, other, cut_at))]
        return group

    covers = lambda names: frozenset().union(*(graph.network.covers.get(name, ()) for name in names))
    size = lambda node: segments[graph.owner[node]][2] if graph.owner[node] in segments else 0.0

    def around(nodes: Collection[int]) -> tuple[np.ndarray, int]:
        """The removed pieces and the number of elbows among them."""
        pieces = [(*(graph.position[node] + graph.position[other]) / 2, length, max(size(node), size(other)))
                  for node in nodes for other, length in graph.neighbours[node] if other > node and other in nodes]
        return np.array(pieces).reshape(-1, 5), sum(_is_bend(graph, node) for node in nodes)

    def shifted(region: _Region, steps: Mapping[Point, tuple[int, int]]) -> Iterator[_Region]:
        """The region with every choice of ends that can move on."""
        if len(region.ends) > MOST_ENDS:
            return  # an end that moves on becomes one or more ends, so there would still be too many
        reached_by = lambda pieces: np.flatnonzero(((pieces[:, None, :3] >= earth_low) & (pieces[:, None, :3] <= earth_high)).all(axis=2).any(axis=0))
        around_it = {int(k) for k in (reached_by(region.pieces) if len(region.pieces) else range(len(earth))) if _buried(region.pieces, earth[k]).all()}
        moves = {end: move for end in region.ends if end.port.position in steps and (move := _onward(graph, *steps[end.port.position], (region.nodes | taken) - {steps[end.port.position][0]}, fixed_at, hold))}
        for chosen in sorted((choice for count in range(1, len(moves) + 1) for choice in combinations(sorted(moves, key=lambda end: end.port.position), count)),
                             key=lambda choice: sum(len(moves[end][1]) for end in choice)):
            ends = [new for end in region.ends for new in (moves[end][0] if end in chosen else (end,))]
            nodes = region.nodes.union(*(moves[end][1] for end in chosen))
            if len(ends) > MOST_ENDS or len(nodes) != len(region.nodes) + sum(len(moves[end][1] - region.nodes) for end in chosen):
                continue
            # Another region on the way is solved too if the walk takes in all of it.
            met = [other for other in result if other.nodes != region.nodes and other.nodes & nodes]
            if any(not other.nodes <= nodes for other in met) or nodes & (done - region.nodes - {node for other in met for node in other.nodes}):
                continue
            removed = region.removed | {graph.owner[node] for node in nodes}
            places = {end.port.position: [new.port.position for new in moves[end][0]] for end in chosen}
            inline = tuple((name, part, side if side is None else frozenset(new for old in side for new in places.get(old, [old]))) for name, part, side in region.inline)
            fixed = (region.fixed | {other for name in removed for other in graph.network.connected.get(name, ())}) - removed
            pieces, bends = around(nodes)
            # The new pipe gets the width of its widest end, so a wider pipe between narrow ones must stay.
            if pieces[:, 4].max() > max(end.radius_m for end in ends) * 1.02:
                continue
            # A buried pipe stays buried: the run may only take in more of it if all of it lies in the ground.
            new = np.array(sorted(set(map(tuple, pieces)) - set(map(tuple, region.pieces)))).reshape(-1, 5)
            if any(not _buried(pieces, earth[k]).all() for k in around_it | {int(k) for k in reached_by(new) if _buried(new, earth[k]).any()}):
                continue
            yield replace(region, clashing=region.clashing.union(*(other.clashing for other in met)), others=len(met), removed=removed, covers=covers(removed), fixed=fixed, ends=tuple(ends), nodes=nodes, inline=inline, pieces=pieces, bends=bends)

    cut_steps = []
    while left:
        group = reached(min(left))
        left -= group
        ends, fixed, fixed_ends = [], set(), []
        possible, beside, steps = True, False, {}
        for node in sorted(group):
            name = graph.owner[node]
            step = cut_at.get(node)
            if step and node + step in group and graph.owner[node + step] == name and not (node + step in cut_at and _facing_away(node, node + step, cut_at)):
                continue  # another search took the pipe on the other side, so nothing ends here
            if step:
                axis = (graph.position[node - step] - graph.position[node]) / np.linalg.norm(graph.position[node - step] - graph.position[node])
                tip = graph.position[graph.span[name][1 if step > 0 else 0]]
                kept = (tuple(map(float, graph.position[node])), tuple(map(float, tip))) if np.linalg.norm(tip - graph.position[node]) > 1e-6 else ()
                ends.append(_End(Port(tuple(map(float, graph.position[node])), tuple(map(float, axis))), segments[name][2], kept))
                steps[ends[-1].port.position] = node, step
            elif node in cut_at:
                possible, beside = False, True
            elif node in fixed_at:
                fixed |= fixed_at[node]
                if node in graph.faces:
                    port, radius = graph.faces[node]
                    ends.append(_End(port, radius, ()))
                    fixed_ends.append(FixedEnd(port.position, port.axis, radius, name))
                    continue
                if name in segments:
                    start, end, radius = segments[name]
                    fixed_ends.append(FixedEnd(tuple(map(float, graph.position[node])), tuple(map(float, np.subtract(end, start) / np.linalg.norm(np.subtract(end, start)))), radius, name))
                inner = [other for other, _ in graph.neighbours[node] if graph.owner[other] == name]
                if name not in segments or not inner:
                    possible = False
                    continue
                axis = graph.position[inner[0]] - graph.position[node]
                ends.append(_End(Port(tuple(map(float, graph.position[node])), tuple(map(float, axis / np.linalg.norm(axis)))), segments[name][2], ()))
        clashing = frozenset(name for name, nodes in seeds.items() if group & set(nodes))
        if clashing:
            owners = {graph.owner[node] for node in group}
            removed = frozenset(member for name in owners for member in graph.members.get(name, (name,)))
            inline = []
            for name in sorted(owners & set(graph.members)):
                first, last = graph.span[name]
                side = reached(first, (first, last))
                positions = frozenset(tuple(map(float, graph.position[node])) for node in side) & {end.port.position for end in ends}
                inline.append((name, graph.network.inline[name], None if last in side else positions))
            fixed |= {other for name in fixed for other in graph.network.behind.get(name, ())} | {other for name in removed for other in graph.network.connected.get(name, ())}
            fixed -= removed
            pieces, bends = around(group)
            cut_steps.append(steps)
            result.append(_Region(clashing, removed, frozenset(fixed), covers(removed), tuple(ends) if possible else (), frozenset(group), tuple(inline), tuple(fixed_ends), beside, graph.network.sizes.get(min(clashing)), pieces, bends))
    return [replace(region, shifted=tuple(shifted(region, steps))) if shift and region.sizes and region.ends else region for region, steps in zip(result, cut_steps)]


def _buried(pieces: np.ndarray, item: MeshObstacle) -> np.ndarray:
    """Which pieces have their middle inside a body.  Only those in its box need the slow test."""
    points = pieces[:, :3]
    result = ((points >= item.low) & (points <= item.high)).all(axis=1)
    result[result] = inside_mesh(points[result], item.triangles)
    return result


def _is_bend(graph: _Graph, node: int) -> bool:
    """Whether a point is a fitting between two pipes of different direction."""
    others = [other for other, _ in graph.neighbours[node]]
    if graph.owner[node] in graph.network.segments or graph.owner[node] in graph.members or len(others) != 2 or any(graph.owner[other] not in graph.network.segments for other in others):
        return False
    one, two = (np.subtract(*graph.network.segments[graph.owner[other]][:2]) for other in others)
    return bool(abs(one @ two) < STRAIGHT_COSINE * np.linalg.norm(one) * np.linalg.norm(two))


def _onward(graph: _Graph, node: int, step: int, used: Collection[int], fixed: Collection[int], hold: Collection[str]) -> tuple[list[_End], set[int]] | None:
    """Follow a run from its cut to the next corner, and a little way into every other pipe that leaves it.

    Fittings that sit on each other, or on a pipe too short to be cut, are taken together.
    Returns the new ends with all points on the way, or None if the run meets a valve, a fixed part or another repair.
    """
    segments = graph.network.segments
    way = graph.position[node] - graph.position[node - step]
    way /= np.linalg.norm(way)
    before, walked, ends, nodes = node - step, 0.0, [], {node}
    blocked = lambda item: item in used or item in fixed or graph.owner[item] in graph.members or graph.owner[item] in hold

    def leave(first: int) -> bool:
        """Put an end on a pipe that starts at ``first``, if it is long enough."""
        name = graph.owner[first]
        low, high = graph.span[name]
        direction, radius = 1 if first == low else -1, segments[name][2]
        pace = np.linalg.norm(np.subtract(*segments[name][:2])) / (high - low)
        count = min(int(SHIFT_BACK_M / pace), high - low - int(np.ceil((radius + 0.02) / pace)))
        path = [first + direction * n for n in range(count + 1)]
        if count < 1 or any(blocked(item) for item in path):
            return False
        port, tip = graph.position[path[-1]], graph.position[high if direction > 0 else low]
        axis = (graph.position[path[-2]] - port) / np.linalg.norm(graph.position[path[-2]] - port)
        point = lambda value: tuple(map(float, value))
        ends.append(_End(Port(point(port), point(axis)), radius, (point(port), point(tip))))
        nodes.update(path)
        return True

    while walked < SHIFT_M:
        following = [(other, length) for other, length in graph.neighbours[node] if other != before]
        if blocked(node) or not following:
            return None
        if graph.owner[node] in segments:
            if len(following) > 1:
                return None
            before, node, walked = node, following[0][0], walked + following[0][1]
            nodes.add(node)
            continue
        ahead, group = [], [(other, node) for other, _ in following]
        while group:
            other, came = group.pop()
            if blocked(other) or other in nodes:
                return None
            if graph.owner[other] in segments:
                name = graph.owner[other]
                along = np.subtract(*segments[name][:2]) / np.linalg.norm(np.subtract(*segments[name][:2]))
                aside = graph.position[other] - graph.position[node]
                if abs(along @ way) >= STRAIGHT_COSINE and np.linalg.norm(aside - (aside @ way) * way) < SAME_LINE_M and aside @ way > 0:
                    ahead.append((other, came))
                    continue
                if leave(other):
                    continue
                low, high = graph.span[name]
                if float(np.linalg.norm(np.subtract(*segments[name][:2]))) > SHORT_PIPE_M or any(blocked(item) for item in range(low, high + 1)):
                    return None
                nodes.update(range(low, high + 1))
                other = high if other == low else low
                came = other + (-1 if other == high else 1)
            nodes.add(other)
            behind = [(item, other) for item, _ in graph.neighbours[other] if item != came]
            if not behind:
                return None
            group += behind
        if not ahead:
            return ends, nodes
        if len(ahead) > 1:
            return None
        node, before = ahead[0]
        nodes.add(node)
    return None


def _facing_away(one: int, two: int, cut_at: Mapping[int, int]) -> bool:
    """Two neighbouring cuts that belong to different repairs of the same pipe."""
    return cut_at[one] == (1 if two > one else -1) and cut_at[two] == (1 if one > two else -1)


def _simple(request: RouteRequest, obstacles: Sequence[MeshObstacle], reach: float, most_bends: int) -> Iterator[tuple[Point, ...]]:
    """Simple routes that pass a quick test of their middle lines, fewest bends first."""
    low, high = _boxes(obstacles)
    limit = request.radius_m + request.clearance_m - 1e-6
    ports = np.array([request.start.position, request.goal.position])
    known: dict[tuple[Point, Point], bool] = {}

    def is_clear(a: Point, b: Point) -> bool:
        if (a, b) not in known:
            points = np.linspace(a, b, max(2, int(np.linalg.norm(np.subtract(b, a)) / 0.04) + 1))
            points = points[(np.linalg.norm(points[:, None] - ports, axis=2) > request.stub_length_m + 0.01).all(axis=1)]
            near = np.flatnonzero(((low <= points.max(axis=0) + limit) & (high >= points.min(axis=0) - limit)).all(axis=1)) if len(points) else ()
            known[a, b] = all((surface_distance(points, obstacles[n].triangles, 2 * limit) >= limit).all() and not inside_mesh(points[:1], obstacles[n].triangles).any() for n in near)
        return known[a, b]

    for points in simple_routes(request.start, request.goal, tuple(max(request.stub_length_m, stub) for stub in request.minimum_stubs_m), request.minimum_leg_m, reach, SIMPLE_STEP_M, most_bends):
        key = [tuple(round(value, 6) for value in point) for point in points]
        if all(is_clear(*sorted(pair)) for pair in zip(key, key[1:])):
            yield points


def _connect(start: Port, goal: Port, radius: float, obstacles: Sequence[MeshObstacle], policy: RepairPolicy, clearance: float, margin: float,
             sizes: FittingSizes | None = None, met: Sequence[tuple[Point, float]] = (), last_stub_m: float | None = None,
             simple: int = 0, most_bends: int = MOST_BENDS) -> tuple[list[tuple[tuple[Point, ...], RouteReport]], tuple[str, tuple[str, ...]]]:
    """One checked pipe between two ports, or none with the reason and the obstacles in the way.

    ``met`` holds the radius of the pipe at each end, ``last_stub_m`` the straight piece needed at the goal.
    With ``simple`` up to so many routes of at most ``most_bends`` bends are returned instead, fewest bends first.
    """
    reach = radius + clearance
    step = min(policy.grid_step_m, policy.steps_per_reach * reach)
    request = RouteRequest("repair", start, goal, radius_m=radius, clearance_m=clearance, grid_step_m=step, margin_m=margin, maximum_nodes=policy.maximum_nodes, bend_cost_m=policy.bend_cost_m)
    if sizes:
        takeoff = sizes.elbow(radius).takeoff_m
        room = [takeoff + next((sizes.reducer(radius, other) for place, other in met if place == port.position and abs(other - radius) > 0.02 * radius), 0.0) for port in (start, goal)]
        request = replace(request, minimum_leg_m=2 * takeoff, minimum_stubs_m=(room[0], room[1] if last_stub_m is None else last_stub_m))
    if blocking := _stub_blocked(request, obstacles):
        return [], ("END_BLOCKED", blocking)
    near = _local(obstacles, [start.position, goal.position], margin + SHIFT_BACK_M + reach + GAP_LIMIT_M)
    reason: tuple[str, tuple[str, ...]] | None = None

    def checked(points: Sequence[Point]) -> RouteReport | None:
        nonlocal reason
        report = check_route(request, points, near)
        if report.status == "INVALID" or any(item.length_m > policy.maximum_penetration_m for item in report.penetrations):
            blocking = {item.obstacle_id for item in report.violations if item.obstacle_id} or {item.obstacle_id for item in report.penetrations}
            reason = "+".join(sorted({item.reason for item in report.violations})) or "LONG_CROSSING", tuple(sorted(blocking))
            return None
        if not sizes:
            return report
        fitted = None if touches_itself(points, radius) else fit([(points, radius)], met, sizes)
        tight, gap = _too_tight(fitted[1], near, clearance, (start, goal), request.stub_length_m) if fitted else ((), GAP_LIMIT_M)
        if not fitted or tight:
            reason = "NO_ROOM_FOR_FITTING", tight
            return None
        return replace(report, minimum_gap_m=min((item for item in (report.minimum_gap_m, gap) if item is not None and item < GAP_LIMIT_M), default=None))

    if simple:
        found = []
        routes = list(islice(_simple(request, [item for item in near if not item.connected and not item.penetrable], margin + SHIFT_BACK_M, most_bends), LISTED_ROUTES))
        if simple > 1:  # for a tree take routes far from each other, because the branches need different ones
            fewest = [points for points in routes if len(points) == len(routes[0])]
            spread = [fewest[n] for n in dict.fromkeys(np.linspace(0, len(fewest) - 1, 2 * simple).round().astype(int).tolist())] if fewest else []
            routes = [*spread, *(points for points in routes if points not in spread)]
        for points in routes[:CHECKED_ROUTES]:
            if report := checked(points):
                found.append((points, report))
                if len(found) == simple:
                    break
        return found, reason or ("NO_SIMPLE_ROUTE", ())
    # Thin bars can sit between two grid nodes; the second search keeps nodes far enough away.
    # The last search also leaves room for elbows, which are wider than the pipe.
    wider = [sizes.elbow(radius).body_radius_m - radius] if sizes else []
    for search_clearance in (clearance, *(sqrt((reach + extra) ** 2 + (step / 2) ** 2) - radius for extra in (0.0, *wider))):
        outcome = route_request(replace(request, clearance_m=search_clearance), near)
        if outcome.points is None:
            return [], reason or (outcome.status, ())
        if report := checked(outcome.points):
            return [(outcome.points, report)], ("", ())
    return [], reason


def end_reach(radius: float, clearance: float) -> float:
    """How far from the end of a pipe a new part may still touch the equipment in which the pipe ends."""
    return 2 * (radius + clearance) + 0.02


def at_its_end(fitting: Fitting, tips: Sequence[Point], unit: np.ndarray, clearance: float) -> bool:
    """Whether a fitting sits right where one of the pipe ends ``tips`` enters the equipment ``unit``.  Only there it may touch it."""
    near = [tip for tip in tips if np.linalg.norm(np.subtract(tip, fitting.centre)) <= end_reach(fitting.radius_m, clearance)]
    return bool(near) and bool(((surface_distance(np.array(near, float), unit, 1.0) < fitting.radius_m + 0.01) | inside_mesh(np.array(near, float), unit)).any())


def _too_tight(fittings: Sequence[Fitting], obstacles: Sequence[MeshObstacle], clearance: float, ports: Sequence[Port], stub: float) -> tuple[tuple[str, ...], float]:
    """Obstacles too close to a fitting, and the smallest gap.

    As for pipes, the full clearance is not demanded beside a port, and what the port joins may be close.
    A reducer sits on the port itself and may touch what the port joins.
    """
    tight, smallest, limit = set(), GAP_LIMIT_M, max(GAP_LIMIT_M, clearance)
    for item in fittings:
        reach = min(np.linalg.norm(np.subtract(end, port.position)) for end in item.ends for port in ports)
        for other in _local(obstacles, item.triangles.reshape(-1, 3), limit):
            if other.connected and item.kind == "reducer":
                continue
            gap = mesh_gap(item.triangles, other.triangles, limit)
            if gap < (TOUCH_M if other.connected or other.penetrable or reach <= stub else clearance) - 1e-9:
                tight.add(other.obstacle_id)
            if not other.connected and not other.penetrable:
                smallest = min(smallest, gap)
    return tuple(sorted(tight)), smallest


def _tee_ports(tree: Sequence[PipeLine], end: _End, clearance: float, limit: int, sizes: FittingSizes | None = None) -> list[tuple[float, int, Point, Port]]:
    """Places on the tree where a branch can leave at a right angle, nearest first."""
    target = np.asarray(end.port.position) + np.asarray(end.port.axis) * 2 * (end.radius_m + clearance)
    options = []
    for index, (points, radius) in enumerate(tree):
        for a, b in zip(np.asarray(points[:-1], float), np.asarray(points[1:], float)):
            length = float(np.linalg.norm(b - a))
            along, room = (b - a) / max(length, 1e-9), radius + end.radius_m + clearance
            if sizes:
                room = max(room, sizes.tee(radius, end.radius_m)[0] + sizes.elbow(radius).takeoff_m)
            if length < 2 * room:
                continue
            places = np.linspace(room, length - room, max(1, int((length - 2 * room) / 0.2) + 1))
            beside = float((np.asarray(end.port.position) - a) @ along)  # there the branch can come in straight
            for s in [*places, beside] if sizes and room <= beside <= length - room else places:
                centre = a + along * s
                for direction in np.vstack([np.eye(3), -np.eye(3)]):
                    if abs(direction @ along) < 0.01:
                        surface = centre + direction * radius
                        tip = surface + direction * 2 * (end.radius_m + clearance)
                        options.append((float(np.abs(tip - target).sum()), index, tuple(map(float, centre)), Port(tuple(map(float, surface)), tuple(map(float, direction)))))
    options.sort(key=lambda item: (item[0], item[2], item[3].axis))
    chosen: list = []
    for option in options:
        if all(np.linalg.norm(np.subtract(option[2], other[2])) > 0.15 or option[3].axis != other[3].axis for other in chosen):
            chosen.append(option)
        if len(chosen) == limit:
            break
    return chosen


def _turned(body: InlinePart, centre: np.ndarray, along: np.ndarray, roll: float) -> np.ndarray:
    """The move that puts the valve's axis on ``along``, turned as little as possible so that a handle stays up."""
    start, end = np.asarray(body.start), np.asarray(body.end)
    old = (end - start) / np.linalg.norm(end - start)
    around = lambda axis, sine, cosine: cosine * np.eye(3) + sine * np.cross(np.eye(3), axis) + (1 - cosine) * np.outer(axis, axis)
    axis = np.cross(old, along)
    if np.linalg.norm(axis) < 1e-9:
        side = np.cross(old, np.eye(3)[np.argmin(np.abs(old))])
        axis = np.array((0.0, 0.0, 1.0)) if abs(old[2]) < 1e-9 else side / np.linalg.norm(side)
        turn = np.eye(3) if old @ along > 0 else around(axis, 0.0, -1.0)
    else:
        turn = around(axis / np.linalg.norm(axis), np.linalg.norm(axis), old @ along)
    turn = around(along, np.sin(roll), np.cos(roll)) @ turn
    return np.column_stack([turn, centre - turn @ (start + end) / 2])


def moved(triangles: np.ndarray, matrix: np.ndarray) -> np.ndarray:
    return triangles @ matrix[:, :3].T + matrix[:, 3]


def _clear_of(mesh: np.ndarray, obstacles: Sequence[MeshObstacle], clearance: float) -> bool:
    corners = mesh.reshape(-1, 3)
    return all(mesh_gap(mesh, item.triangles, 2 * clearance) >= clearance - 1e-9 for item in _local(obstacles, corners, clearance))


def _place_valves(region: _Region, tree: Sequence[PipeLine], obstacles: Sequence[MeshObstacle], clearance: float) -> tuple[tuple[PlacedPart, ...], float, str]:
    """Put every valve on the new pipe that separates the same ends as before, as near its old place as possible.

    Returns the placed valves with their smallest gap, or the reason why one of them has no place.
    """
    lines = [np.asarray(points, float) for points, _ in tree]
    chains = [np.concatenate([[0.0], np.cumsum(np.linalg.norm(np.diff(line, axis=0), axis=1))]) for line in lines]
    tees: list[list[tuple[float, int]]] = [[] for _ in tree]  # where on each pipe a later one branches off
    for child in range(1, len(tree)):
        spots = [(float(np.linalg.norm(a + (b - a) * (t := np.clip((lines[child][-1] - a) @ (b - a) / ((b - a) @ (b - a)), 0, 1)) - lines[child][-1])), parent, start + t * np.linalg.norm(b - a))
                 for parent in range(child) for a, b, start in zip(lines[parent], lines[parent][1:], chains[parent])]
        _, parent, at = min(spots)
        tees[parent].append((at, child))

    def behind(pipe: int, until: float = np.inf) -> set[Point]:
        """The ends that hang on a pipe between its first point and ``until``."""
        return {tree[pipe][0][0]}.union(*(behind(child) for at, child in tees[pipe] if at < until))

    every = {end.port.position for end in region.ends}
    placed: list[PlacedPart] = []
    smallest = GAP_LIMIT_M
    for name, body, side in region.inline:
        if side is None:
            return (), GAP_LIMIT_M, "VALVE_IN_LOOP"
        length, old = float(np.linalg.norm(np.subtract(body.end, body.start))), np.add(body.start, body.end) / 2
        options, wrong_size = [], False
        for pipe, (points, radius) in enumerate(tree):
            for leg, (a, b, start) in enumerate(zip(lines[pipe], lines[pipe][1:], chains[pipe])):
                piece, room = float(np.linalg.norm(b - a)), length / 2 + max(2 * radius, region.sizes.elbow(radius).takeoff_m + clearance if region.sizes else 0)
                for s in np.linspace(room, piece - room, max(1, int((piece - 2 * room) / STEP_M) + 1)) if piece >= 2 * room else ():
                    if any(abs(at - start - s) < length / 2 + max(tree[child][1] + clearance, region.sizes.tee(radius, tree[child][1])[0] if region.sizes else 0) for at, child in tees[pipe]):
                        continue
                    hanging = behind(pipe, start + s)
                    if hanging not in (side, every - side):
                        continue
                    if abs(radius - body.radius_m) > 0.001:
                        wrong_size = True
                        continue
                    centre, along = a + (b - a) * s / piece, (b - a) / piece * (1 if hanging == side else -1)
                    options.append((float(np.linalg.norm(centre - old)), pipe, leg, tuple(centre), tuple(along)))
        pipes = [MeshObstacle(f"tree/{n}", tube_mesh(*item)) for n, item in enumerate(tree)]
        others = [*obstacles, *(MeshObstacle(part.part_id, part.triangles) for part in placed)]
        for _, pipe, leg, centre, along in sorted(options):
            centre, along = np.array(centre), np.array(along)
            blocking = [*others, *pipes[:pipe], *pipes[pipe + 1:]]
            # A lever may come close to the next piece of its own pipe, but not touch it.
            own = [MeshObstacle(f"leg/{n}", tube_mesh(ends, tree[pipe][1])) for n, ends in enumerate(zip(tree[pipe][0], tree[pipe][0][1:])) if n != leg]
            moves = (_turned(body, centre, along, roll) for roll in (0.0, np.pi, np.pi / 2, -np.pi / 2))
            free = ((matrix, mesh) for matrix in moves if _clear_of(mesh := moved(body.triangles, matrix), blocking, clearance) and _clear_of(mesh, own, 0.001))
            if found := next(free, None):
                matrix, mesh = found
                smallest = min([smallest, *(mesh_gap(mesh, item.triangles, GAP_LIMIT_M) for item in _local([*blocking, *own], mesh.reshape(-1, 3), GAP_LIMIT_M))])
                start, end = centre - along * length / 2, centre + along * length / 2
                placed.append(PlacedPart(name, body.members, tuple(map(float, start)), tuple(map(float, end)), tuple(tuple(map(float, row)) for row in matrix), mesh))
                break
        else:
            return (), GAP_LIMIT_M, "VALVE_SIZE" if wrong_size and not options else "NO_ROOM_FOR_VALVE"
    return tuple(placed), smallest, ""


Job = tuple[_Region, list[MeshObstacle], RepairPolicy, float, float, frozenset[str]]


def _added(repair: Repair, region: _Region) -> tuple[int, float]:
    """Bends that a repair adds, less what the other regions that it solves would cost by themselves.  Then its added length."""
    length = sum(float(np.linalg.norm(np.diff(points, axis=0), axis=1).sum()) for points, _ in repair.new_pipes)
    return sum(item.kind == "elbow" for item in repair.fittings) - region.bends - LOCAL_BENDS * region.others, round(length - float(region.pieces[:, 3].sum()), 6)


def _solve(job: Job) -> tuple[_Region, Repair]:
    """The repair with the fewest added bends: simple routes with and without shifted ends, then the grid search."""
    few_only = job[2].few_bends_only
    region, *rest = job
    found, limit = [], FEW_BENDS + 1 if few_only else inf
    for choice in (region, *region.shifted) if region.sizes else ():
        repair = _rebuild((choice, *rest), simple=True, limit=limit)
        if repair.status == "CLEARED":
            found.append((choice, repair))
            limit = min(limit, _added(repair, choice)[0])
    if few_only:
        if not found and region.bends + FEW_BENDS > MOST_BENDS:  # with so many bends of its own even a longer route adds few
            repair = _rebuild(job)
            if repair.status == "CLEARED" and _added(repair, region)[0] < limit:
                found.append((region, repair))
        found = found or [(region, Repair("NOT_CLEARED", region.clashing, reasons=("NEEDS_MORE_BENDS",)))]
    elif limit > FEW_BENDS:
        found += [(choice, _rebuild((choice, *rest))) for choice in (region, *region.shifted) if choice is region or len(choice.ends) == 2]
        if all(repair.status != "CLEARED" for _, repair in found):  # the reason of a shift may belong to the place beside this one
            return next(item for item in found if item[0] is region)
    return min(found, key=lambda item: (item[1].status != "CLEARED", *_added(item[1], item[0])))


def _rebuild(job: Job, *, simple: bool = False, limit: float = inf) -> Repair:
    """Rebuild one region.  With ``simple`` only routes of few bends are tried, and none that must add ``limit`` bends or more."""
    region, obstacles, policy, clearance, margin, ground = job
    failed = lambda reason, blocking=(): Repair("NOT_CLEARED", region.clashing, reasons=(reason,), blocked_by=tuple(blocking))
    if not region.ends:
        return failed("BESIDE_ANOTHER_REPAIR" if region.beside else "FIXED_PART_AT_CLASH")
    if len(region.ends) == 1:
        return failed("SINGLE_END")
    kept = tuple((end.kept, end.radius_m) for end in region.ends if end.kept)
    around = [item if item.connected == (item.obstacle_id in region.fixed) else replace(item, connected=not item.connected) for item in obstacles if item.obstacle_id not in region.removed and item.obstacle_id not in region.covers]
    around += [MeshObstacle(f"kept/{n}", tube_mesh(points, radius), connected=True) for n, (points, radius) in enumerate(kept)]
    # A wall that already holds an end does not block, nor does the equipment in which the pipe ends; the length inside is limited below instead.
    tips = np.array([np.asarray(end.port.position) + np.asarray(end.port.axis) * 2 * (end.radius_m + clearance) for end in region.ends])
    sizes = np.array([end.radius_m for end in region.ends])
    walls = [item for item in _local([item for item in around if item.penetrable or item.obstacle_id in region.fixed], tips, 1e-6)
             if (inside_mesh(tips, item.triangles) | (surface_distance(tips, item.triangles, 1.0) < sizes)).any()]
    # Ground around the whole region is no obstacle at all.
    enclosing = [item for item in around if item.obstacle_id in ground and inside_mesh(region.pieces[:, :3], item.triangles).all()]
    around = [item for item in around if not any(item is other for other in enclosing)]
    everything, holding = around, {item.obstacle_id for item in walls}
    around = [item for item in around if item.obstacle_id not in holding]
    ends = sorted(region.ends, key=lambda end: (-end.radius_m, end.port.position))
    sizes, met = region.sizes, [(end.port.position, end.radius_m) for end in region.ends]
    if simple:
        # Any two of the widest ends can be the main line.
        widest = [n for n, end in enumerate(ends) if end.radius_m > ends[0].radius_m - 1e-6]
        lines = list(combinations(widest, 2)) or [(0, n) for n in range(1, len(ends))]
    else:
        lines = [(0, max(range(1, len(ends)), key=lambda n: (ends[n].radius_m, np.linalg.norm(np.subtract(ends[n].port.position, ends[0].port.position)))))]
    best, reason = None, ("NO_SIMPLE_ROUTE", ())
    for one, two in lines:
        first, second, others = ends[one], ends[two], [end for n, end in enumerate(ends) if n not in (one, two)]
        fewer = min(limit, inf if best is None else _added(best, region)[0]) + region.bends + LOCAL_BENDS * region.others  # a better repair has fewer elbows than this
        if simple and fewer <= 0:
            break
        mains, why = _connect(first.port, second.port, first.radius_m, around, policy, clearance, margin, sizes, met, simple=(CHECKED_TREES if others else 1) if simple else 0, most_bends=int(min(MOST_BENDS, fewer - 1)))
        reason = why if not mains else reason
        for main in mains:
            if simple and len(main[0]) - 2 - region.bends - LOCAL_BENDS * region.others >= (limit if best is None else min(limit, _added(best, region)[0])):
                continue
            result = _finish(region, main, first, others, around, everything, walls, enclosing, kept, policy, clearance, margin, simple)
            if result.status != "CLEARED":
                reason = result.reasons[0], result.blocked_by
            elif best is None or _added(result, region) < _added(best, region):
                best = result
    return best or failed(*reason)


def _finish(region: _Region, main: tuple[tuple[Point, ...], RouteReport], first: _End, others: Sequence[_End], around: Sequence[MeshObstacle], everything: Sequence[MeshObstacle],
            walls: Sequence[MeshObstacle], enclosing: Sequence[MeshObstacle], kept: tuple[PipeLine, ...], policy: RepairPolicy, clearance: float, margin: float, simple: bool) -> Repair:
    """Add the branches, valves and fittings to a main line."""
    failed = lambda reason, blocking=(): Repair("NOT_CLEARED", region.clashing, reasons=(reason,), blocked_by=tuple(blocking))
    sizes, met = region.sizes, [(end.port.position, end.radius_m) for end in region.ends]
    tree: list[PipeLine] = [(main[0], first.radius_m)]
    reports = [main[1]]
    for end in others:
        reason, options = ("NO_ROOM_FOR_TEE", ()), []
        for _, index, centre, tee in _tee_ports(tree, end, clearance, policy.tee_positions, sizes):
            if options and simple and options[-1][0] == 2:
                break
            parts = [MeshObstacle(f"tree/{n}", tube_mesh(*item), connected=n == index) for n, item in enumerate(tree)]
            stub = sizes.tee(tree[index][1], end.radius_m)[1] + sizes.elbow(end.radius_m).takeoff_m - tree[index][1] if sizes else None
            found, why = _connect(end.port, tee, end.radius_m, [*around, *parts], policy, clearance, margin, sizes, met, stub, simple=int(simple), most_bends=options[-1][0] - 3 if options else MOST_BENDS)
            if found and sizes and not fit([*tree, ((*found[0][0], centre), end.radius_m)], met, sizes):
                found, why = [], ("NO_ROOM_FOR_FITTING", ())
            if found:
                options.append((len(found[0][0]), len(options), ((*found[0][0], centre), end.radius_m), found[0][1]))
                if not simple:
                    break
            reason = why
        if not options:
            return failed("BRANCH_" + reason[0], reason[1])
        *_, pipe, report = min(options, key=lambda item: item[:2])
        tree.append(pipe)
        reports.append(report)
    # Further out nobody has looked for obstacles.
    ends, points = [end.port.position for end in region.ends], np.array([point for item in tree for point in item[0]])
    known = margin + AROUND_M - (first.radius_m + clearance + GAP_LIMIT_M)
    if (points < np.min(ends, axis=0) - known).any() or (points > np.max(ends, axis=0) + known).any():
        return failed("NO_PATH_IN_REGION")
    crossings = []
    for wall in walls:
        length, middle = _length_inside(_pieces(tree), wall)
        if length > _length_inside(region.pieces, wall)[0] + (policy.longer_in_wall_m if wall.penetrable else STEP_M):
            return failed("LONGER_IN_WALL", (wall.obstacle_id,))
        if length and wall.penetrable:
            crossings.append(Penetration(wall.obstacle_id, length, middle))
    placed, valve_gap, reason = _place_valves(region, tree, everything, clearance)
    if reason:
        return failed(reason)
    straights, fittings, fitting_gap = [], [], GAP_LIMIT_M
    if sizes:
        fitted = fit(tree, met, sizes)
        if not fitted:
            return failed("NO_ROOM_FOR_FITTING")
        straights, fittings = fitted
        tight, fitting_gap = _too_tight(fittings, around, clearance, [end.port for end in region.ends], 2 * (first.radius_m + clearance))
        if tight:
            return failed("NO_ROOM_FOR_FITTING", tight)
        # Equipment that holds an end is no obstacle for the search; a fitting may touch it only right at that end.
        for unit in (item for item in walls if not item.penetrable):
            tips = [end.port.position for end in region.ends]
            if any(item.kind != "reducer" and mesh_gap(item.triangles, unit.triangles, TOUCH_M) < TOUCH_M and not at_its_end(item, tips, unit.triangles, max(policy.clearances_m)) for item in fittings):
                return failed("NO_ROOM_FOR_FITTING", (unit.obstacle_id,))
        if any(mesh_gap(item.triangles, part.triangles, TOUCH_M) < TOUCH_M for item in fittings for part in placed):
            return failed("NO_ROOM_FOR_VALVE")
    bodies = [*(tube_mesh(*item) for item in tree), *(part.triangles for part in (*placed, *fittings))]
    if left := [item.obstacle_id for item in enclosing if any(len(mesh_contacts(body, item.triangles)) for body in bodies)]:
        return failed("LEAVES_THE_GROUND", left)
    gaps = [report.minimum_gap_m for report in reports if report.minimum_gap_m is not None] + [gap for gap in (valve_gap, fitting_gap) if gap < GAP_LIMIT_M]
    return Repair("CLEARED", region.clashing, region.removed, tuple(tree), kept, clearance, min(gaps, default=None),
                  (*(item for report in reports for item in report.penetrations), *crossings), placed_parts=placed, straights=tuple(straights), fittings=tuple(fittings))


Search = tuple[frozenset[str], float, float, RepairPolicy, tuple[float, ...]]  # parts to hold, window, margin, policy and clearances


class _Progress:
    """What is repaired so far, and what still clashes."""

    def __init__(self, graph: _Graph, obstacles: Sequence[MeshObstacle], seeds: dict[str, list[int]], policy: RepairPolicy, pool, report: Callable[[str], None] | None) -> None:
        self.graph, self.obstacles, self.policy, self.pool, self.report = graph, obstacles, policy, pool, report
        self.low, self.high = _boxes(obstacles)
        self.fixed = {id(item) for item in obstacles}  # they never change, so in a question their name is enough
        self.seeds, self.open = seeds, dict(seeds)
        self.reasons: dict[str, list[tuple[tuple[str, ...], tuple[str, ...]]]] = {name: [] for name in seeds}
        self.repairs: dict[int, tuple[Repair, _Region, list[MeshObstacle]]] = {}  # with the bodies of the new parts
        self.count = 0
        self.known: dict[bytes, tuple[_Region, Repair]] = {}  # every search so far, because later passes ask most of them again

    @property
    def taken(self) -> set[int]:
        return set().union(*(region.nodes for _, region, _ in self.repairs.values()))

    def spots(self, region: _Region, seeds: Mapping[str, Sequence[int]]) -> tuple[Point, ...]:
        return tuple(tuple(map(float, self.graph.position[node])) for name in sorted(region.clashing) for node in seeds.get(name, ()) if node in region.nodes)

    def score(self) -> tuple[int, int, int]:
        """Parts that still clash, then the points where they do, then added bends."""
        return len(self.open), sum(map(len, self.open.values())), sum(sum(item.kind == "elbow" for item in repair.fittings) - region.bends for repair, region, _ in self.repairs.values())

    def add(self, region: _Region, repair: Repair) -> None:
        number, self.count = self.count, self.count + 1
        bodies = [*(tube_mesh(*item) for item in repair.new_pipes), *(item.triangles for item in (*repair.placed_parts, *repair.fittings))]
        # A shifted run may take in clashes that this search had set aside.  They are gone as well.
        region = replace(region, clashing=region.clashing | {name for name, nodes in self.open.items() if region.nodes.intersection(nodes)})
        self.repairs[number] = replace(repair, clashing_ids=region.clashing, spots=self.spots(region, self.open)), region, [MeshObstacle(f"new/{number}/{n}", mesh) for n, mesh in enumerate(bodies)]
        # A long pipe can clash again elsewhere; only the nodes in this region are solved.
        self.open = {name: rest for name, nodes in self.open.items() if (rest := [node for node in nodes if node not in region.nodes])}

    def withdraw(self, numbers: Collection[int]) -> set[str]:
        """Take repairs back.  Returns the parts that clash again."""
        nodes = set().union(*(self.repairs.pop(number)[1].nodes for number in numbers))
        back = {name: again for name, seeds in self.seeds.items() if (again := [node for node in seeds if node in nodes])}
        self.open = {name: [node for node in self.seeds[name] if node in self.open.get(name, ()) or node in back.get(name, ())] for name in self.seeds if name in self.open or name in back}
        return set(back)

    def solve(self, work: Sequence[Job]) -> list[tuple[_Region, Repair]]:
        """The answer to every job.  The same question gets the same answer, so it is worked out only once."""
        keys = [sha256(pickle.dumps((region, [(item.obstacle_id, id(item)) if id(item) in self.fixed else item for item in near], *rest))).digest() for region, near, *rest in work]
        new = {key: job for key, job in zip(keys, work) if key not in self.known}
        self.known.update(zip(new, self.pool.map(_solve, list(new.values()), chunksize=1) if self.pool else map(_solve, new.values())))
        return [self.known[key] for key in keys]

    def search(self, searches: Sequence[Search], only: Collection[str] | None = None) -> None:
        """Run the searches one after another on everything that still clashes, or on the parts in ``only``."""
        graph, policy = self.graph, self.policy
        for hold, window, margin, search, clearances in searches:
            for clearance in clearances:
                skip = set() if search is policy else {name for name, tried in self.reasons.items() if any(reason.endswith(HOPELESS) for item in tried[-1:] for reason in item[0])}
                for _ in range(policy.rounds):
                    seeds = {name: nodes for name, nodes in self.open.items() if name not in skip and name not in hold and (only is None or name in only)}
                    if not seeds:
                        break
                    regions = _regions(graph, seeds, self.obstacles, window, clearance, self.taken, hold, shift=window == policy.windows_m[0] and (search is policy or search.few_bends_only))
                    added = [body for *_, bodies in self.repairs.values() for body in bodies]
                    work = []
                    for region in regions:
                        points = [end.port.position for choice in (region, *region.shifted) for end in choice.ends] or [graph.position[min(region.nodes)]]
                        reach = margin + AROUND_M
                        near = (self.low <= np.max(points, axis=0) + reach) & (self.high >= np.min(points, axis=0) - reach)
                        work.append((region, [self.obstacles[n] for n in np.flatnonzero(near.all(axis=1))] + _local(added, points, reach), search, clearance, margin, graph.network.ground))
                    results = self.solve(work)
                    fresh: list[Repair] = []
                    for region, result in results:
                        if result.status != "CLEARED":
                            skip |= result.clashing_ids
                            for name in result.clashing_ids if search is policy else ():  # the ordinary search tells more
                                self.reasons[name].append((result.reasons, result.blocked_by))
                        elif not region.nodes & self.taken and not any(_conflict(result, other, policy.clearances_m[-1]) for other in fresh):
                            fresh.append(result)
                            self.add(region, result)
                    if self.report:
                        self.report(f"{'few bends, ' if search.few_bends_only else ''}{'without valves and fixed fittings, ' if hold else ''}window {window} m, grid {search.grid_step_m} m, clearance {clearance} m: {len(regions)} places searched, {len(self.repairs)} repaired in total, {len(self.open)} parts still clash")

    def widen(self) -> None:
        """Rebuild repaired places with room for insulation, where that costs no bend, no crossing and little pipe.

        No repair is lost: what does not fit stays as it was.
        """
        room = self.graph.network.room
        wanted = {number: max((room[name] for name in repair.removed_ids if name in room), default=()) for number, (repair, *_) in self.repairs.items()}
        for step in range(max(map(len, wanted.values()), default=0)):
            todo = [number for number in sorted(wanted) if step < len(wanted[number]) and self.repairs[number][0].clearance_m < wanted[number][step] - 1e-9]
            work = []
            for number in todo:
                _, region, _ = self.repairs[number]
                points, reach = [end.port.position for end in region.ends], max(self.policy.margins_m) + AROUND_M
                near = (self.low <= np.max(points, axis=0) + reach) & (self.high >= np.min(points, axis=0) - reach)
                others = [body for other, (*_, bodies) in self.repairs.items() if other != number for body in bodies]
                work.append((replace(region, shifted=()), [self.obstacles[n] for n in np.flatnonzero(near.all(axis=1))] + _local(others, points, reach), self.policy, wanted[number][step], max(self.policy.margins_m), self.graph.network.ground))
            results = self.solve(work)
            fresh: list[Repair] = []
            for number, (_, result) in zip(todo, results):
                old, region, _ = self.repairs[number]
                (bends, length), (old_bends, old_length) = _added(result, region), _added((first := old.narrow or old), region)
                if result.status != "CLEARED" or bends > old_bends or length > old_length + LONGER_FOR_ROOM_M or len(result.penetrations) > len(first.penetrations) or any(_conflict(result, other, self.policy.clearances_m[-1]) for other in fresh):
                    continue
                fresh.append(result)
                bodies = [*(tube_mesh(*item) for item in result.new_pipes), *(item.triangles for item in (*result.placed_parts, *result.fittings))]
                result = replace(result, clashing_ids=old.clashing_ids, spots=old.spots, narrow=first)
                self.repairs[number] = result, region, [MeshObstacle(f"wide/{number}/{n}", mesh) for n, mesh in enumerate(bodies)]
            if self.report and todo:
                self.report(f"room for insulation, step {step + 1}: {len(todo)} repairs tried again, {len(fresh)} have more room now")

    def solve_with_neighbours(self, searches: Sequence[Search]) -> None:
        """Where a repair took the pipe that another place needs, up to the widest window away, take it back and solve both in another order.

        The new solution stays only if fewer parts clash than before.
        """
        tried: set[frozenset[str]] = set()
        while True:
            regions = _regions(self.graph, self.open, self.obstacles, self.policy.windows_m[-1], self.policy.clearances_m[-1], self.taken, shift=False) if self.open else []
            region = next((item for item in regions if item.clashing not in tried), None)
            if region is None:
                return
            tried.add(region.clashing)
            near = region.nodes | {other for node in region.nodes for other, _ in self.graph.neighbours[node]}
            beside = [number for number, (_, other, _) in self.repairs.items() if other.nodes & near]
            if not beside:
                continue
            before = dict(self.repairs), dict(self.open), {name: list(items) for name, items in self.reasons.items()}
            best, best_score = before, self.score()
            for first in (True, False):  # the open place first, then all together
                self.repairs, self.open, self.reasons = dict(before[0]), dict(before[1]), {name: list(items) for name, items in before[2].items()}
                again = self.withdraw(beside)
                if first:
                    self.search(searches, region.clashing)
                self.search(searches, region.clashing | again)
                if self.score() < best_score and len(self.open) < len(before[1]):
                    best, best_score = (self.repairs, self.open, self.reasons), self.score()
                if best_score[0] <= len(before[1]) - len(region.clashing):
                    break
            self.repairs, self.open, self.reasons = best


def repair_network(
    network: PipeNetwork, obstacles: Sequence[MeshObstacle], clashes: Mapping[str, Sequence[str]], policy: RepairPolicy, *,
    jobs: int = 4, report: Callable[[str], None] | None = None,
) -> list[Repair]:
    """Repair every clash; ``clashes`` maps a network part to the obstacle ids it cuts into.

    ``obstacles`` holds the whole building including the network's own parts.
    """
    graph = _Graph(network)
    by_id = {item.obstacle_id: item for item in obstacles}
    seeds = {name: _nodes_near(graph, name, [by_id[other] for other in others]) for name, others in sorted(clashes.items())}
    sizes = list(zip(policy.windows_m, policy.margins_m))
    few = [(*sizes[0], replace(policy, few_bends_only=True))] if network.sizes else []  # a smaller clearance is better than two more bends
    searches = [(hold, *size, policy.clearances_m) for hold in dict.fromkeys((network.last, frozenset())) for size in (*few, *((*size, policy) for size in sizes))]
    for window, margin, step, nodes in policy.last_searches:
        last = replace(policy, grid_step_m=step, maximum_nodes=nodes, steps_per_reach=max(1.5, step / 0.01) if step > policy.grid_step_m else 1.5)
        searches.append((frozenset(), window, margin, last, policy.clearances_m[-1:]))
    again = [(*search[:-1], policy.clearances_m if search[1] == sizes[0][0] else policy.clearances_m[-1:]) for search in searches if not search[0] or search[1] == sizes[0][0]]
    pool = Pool(jobs) if jobs > 1 else None
    try:
        progress = _Progress(graph, obstacles, seeds, policy, pool, report)
        progress.search(searches)
        progress.solve_with_neighbours(again)
        progress.widen()
    finally:
        if pool:
            pool.close()
            pool.join()
    done = [(repair, region) for repair, region, _ in progress.repairs.values()]
    repairs = [replace(repair, kept_pipes=pieces, narrow=repair.narrow and replace(repair.narrow, kept_pipes=pieces)) for (repair, _), pieces in zip(done, _leftovers(graph, [region.nodes for _, region in done]))]
    if progress.open:
        for region in _regions(graph, progress.open, obstacles, policy.windows_m[0], policy.clearances_m[-1], progress.taken, shift=False):
            why, blocking = (sorted({item for name in region.clashing for attempt in progress.reasons[name][-1:] for item in attempt[n]}) for n in (0, 1))
            repairs.append(Repair("NOT_CLEARED", region.clashing, reasons=tuple(why), blocked_by=tuple(blocking), spots=progress.spots(region, progress.open), fixed_ends=region.fixed_ends))
    return repairs


def _leftovers(graph: _Graph, solved: Sequence[frozenset[int]]) -> list[tuple[PipeLine, ...]]:
    """What stays of every cut pipe once all repairs are known, listed once, with the first repair that cut it."""
    result: list[list[PipeLine]] = [[] for _ in solved]
    for name, (_, _, radius) in graph.network.segments.items():
        first, last = graph.span[name]
        spans = sorted((min(own), max(own), n) for n, nodes in enumerate(solved) if (own := [node for node in range(first, last + 1) if node in nodes]))
        start = first
        for low, high, n in [*spans, (last, last, spans[0][2])] if spans else []:
            if low > start:
                result[n].append(((tuple(map(float, graph.position[start])), tuple(map(float, graph.position[low]))), radius))
            start = max(start, high)
    return [tuple(pieces) for pieces in result]


def _conflict(one: Repair, two: Repair, clearance: float) -> bool:
    """Whether two repairs found at the same time come too close to each other."""
    for first, second in ((one, two), (two, one)):
        bodies = [tube_mesh(*item) for item in second.new_pipes] + [part.triangles for part in (*second.placed_parts, *second.fittings)]
        for points, radius in first.new_pipes:
            samples, limit = _samples(points, 0.01)[0], radius + clearance
            if any(surface_distance(samples, mesh, limit).min() < limit - 1e-9 for mesh in bodies):
                return True
    parts = [MeshObstacle(str(n), part.triangles) for n, part in enumerate((*two.placed_parts, *two.fittings))]
    return not all(_clear_of(part.triangles, parts, clearance) for part in (*one.placed_parts, *one.fittings))
