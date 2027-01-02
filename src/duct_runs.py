"""Move whole level runs of ducts to a free height.

Going round an obstacle costs a duct four bends and a lot of pressure.  A run of level ducts is
therefore moved up or down in one piece, whatever its shape.  The upright ducts at its ends get
longer or shorter, and flexible ducts are drawn anew, so that no bend is added.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from multiprocessing import Pool
from typing import Literal

import numpy as np

from .building_repair import Pair, Report, _neighbours, surface_clashes
from .duct_joints import between, heights_on, insulation, joint_on, loose_contacts
from .height_search import improve, lowest, retry
from .ifc_network import Straight
from .mesh_routing import inside_mesh
from .near_parts import Boxes

UPRIGHT_COSINE = 0.9998  # about one degree: a duct that leans more cannot get longer without leaving its place
OFF_PLUMB_M, SHORT_COSINE = 0.002, 0.99  # the line of a very short pipe is measured less exactly
NEVER_STOPS = ("IfcWall", "IfcCurtainWall", "IfcOpening", "IfcSpace")  # ducts cross walls, and the opening moves with them
NOT_BEYOND = ("IfcCovering", "IfcSlab", "IfcRoof")  # on the other side of these is another room
# Free ducts are divided so that every piece has room for a step this high, in metres, and so that the steps lie between
# the parts that clash now, or between all parts above and below.  Which is best differs by place.
DIVISIONS = ((0.6, "clashes"), (0.9, "clashes"), (1.2, "clashes"), (0.6, "all"))
STUB_M = 0.05  # straight duct that stays between a joint and an offset
IMPOSSIBLE = 1e6
NEW_CLASH = 1000.0  # a new clash is worse than any number of old ones
RIGID = ("IfcFlowFitting", "IfcFlowController")

EndKind = Literal["upright", "flexible", "fixed"]
Division = tuple[float, str]


@dataclass(frozen=True)
class RunEnd:
    part: str  # the part that does not belong to the run
    kind: EndKind
    at: str  # the part of the run that it is joined to
    room_m: float = np.inf  # how much shorter an upright duct can get at this end before something on its side is in the way


@dataclass(frozen=True)
class Run:
    """Ducts, fittings and dampers that keep their places to each other."""

    parts: frozenset[str]
    ends: tuple[RunEnd, ...]


@dataclass(frozen=True)
class RunPolicy:
    clearance_m: float = 0.025
    least_clearance_m: float = 0.01  # where there is no room for more
    step_m: float = 0.025
    farthest_m: float = 0.6
    shortest_upright_m: float = 0.1
    offsets: bool = True  # whether a duct may change its height on the way
    offset_price: float = 0.1  # in clashes: an offset has two bends
    close_price: float = 0.05  # in clashes: less than the full clearance


@dataclass(frozen=True)
class Stretch:
    """A length of one part that moves up in one piece, measured along the part."""

    start_m: float
    end_m: float
    height_m: float


@dataclass(frozen=True)
class Offset:
    """Two bends that take a duct from one height to another."""

    part: str
    start_m: float
    length_m: float
    from_m: float
    to_m: float
    angle: float


@dataclass(frozen=True)
class Moves:
    stretches: dict[str, tuple[Stretch, ...]]  # every part that moves at least partly
    offsets: tuple[Offset, ...]


def is_upright(report: Report, name: str) -> bool:
    line = report.straights.get(name)
    if line is None:
        return False
    along = np.subtract(line.end, line.start)
    upright = abs(along[2]) / max(float(np.linalg.norm(along)), 1e-9)
    return bool(upright > UPRIGHT_COSINE or upright > SHORT_COSINE and np.hypot(*along[:2]) < OFF_PLUMB_M)


def read_runs(report: Report) -> list[Run]:
    """All runs, in the order of their first part.

    Ducts that touch each other, and may be joined, belong to one run: they move together, so that they touch as before.
    """
    ducts = {name for name, (_, service, _) in report.services.items() if service == "air" and name in report.elements}
    kinds: dict[str, EndKind] = {}
    for name in ducts:
        kind = report.services[name][0]
        if kind == "IfcFlowSegment" and (name not in report.straights or is_upright(report, name)):
            kinds[name] = "upright" if name in report.straights else "flexible"
        elif kind != "IfcFlowSegment" and kind not in RIGID:
            kinds[name] = "fixed"
    rigid = ducts - kinds.keys()
    joined = _neighbours((link.first, link.second) for link in report.links)
    unsure = _neighbours((link.first, link.second) for link in report.uncertain)
    loose = _neighbours(loose_contacts(report))

    def end(other: str, at: str) -> RunEnd:
        """An upright duct can only follow at its ends, and only if nothing else is fixed there."""
        kind = kinds.get(other, "fixed")
        if kind != "upright":
            return RunEnd(other, kind, at)
        side, _, _ = heights_on(report, other, at)
        room, top, bottom = np.inf, report.elements[other][2][..., 2].max(), report.elements[other][2][..., 2].min()
        for more in (joined.get(other, set()) | unsure.get(other, set()) | loose.get(other, set())) & report.elements.keys() - {at}:
            there, low, high = heights_on(report, other, more)
            if side == "side" or there == side and (more not in rigid or more not in joined.get(other, ())):
                return RunEnd(other, "fixed", at)
            if there == "side":
                room = min(room, float(top - high if side == "top" else low - bottom))
        return RunEnd(other, "fixed", at) if side == "side" else RunEnd(other, kind, at, max(room, 0.0))

    runs, seen = [], set()
    for first in sorted(rigid):
        if first in seen:
            continue
        parts, todo = set(), [first]
        while todo:
            if (name := todo.pop()) not in parts:
                parts.add(name)
                todo += (joined.get(name, set()) | unsure.get(name, set()) | loose.get(name, set())) & rigid
        seen |= parts
        ends = {end(other, name) for name in parts for other in joined.get(name, set()) - rigid}
        ends |= {RunEnd(other, "fixed", name) for name in parts for other in (unsure.get(name, set()) | loose.get(name, set())) - parts}
        runs.append(Run(frozenset(parts), tuple(sorted(ends, key=lambda end: (end.part, end.at, end.kind)))))
    return runs


def _hull(points: np.ndarray) -> np.ndarray:
    """Corners of the convex hull of points in a plane, counterclockwise."""
    points = np.unique(np.round(points, 5), axis=0)
    half = []
    for ordered in (points, points[::-1]):
        chain: list[np.ndarray] = []
        for point in ordered:
            while len(chain) > 1 and (chain[-1] - chain[-2])[0] * (point - chain[-1])[1] - (chain[-1] - chain[-2])[1] * (point - chain[-1])[0] <= 1e-9:
                chain.pop()
            chain.append(point)
        half += chain[:-1]
    return np.array(half)


def _grown(corners: np.ndarray, distance: float) -> np.ndarray:
    """A convex outline with every side moved outward."""
    if len(corners) < 3:  # a flat part
        low, high = corners.min(axis=0) - 1e-4, corners.max(axis=0) + 1e-4
        corners = np.array([low, [high[0], low[1]], high, [low[0], high[1]]])
    if not distance:
        return corners
    along = np.roll(corners, -1, axis=0) - corners
    along /= np.linalg.norm(along, axis=1)[:, None]
    normals = np.stack([along[:, 1], -along[:, 0]], axis=1)
    before = np.roll(normals, 1, axis=0)
    return corners + distance * (normals + before) / (1 + (normals * before).sum(axis=1))[:, None]


def _heights_over(corners: np.ndarray, triangles: np.ndarray) -> np.ndarray:
    """The lowest and highest point of every triangle over a convex outline, for the triangles that lie over it."""
    low, high = np.full(len(triangles), np.inf), np.full(len(triangles), -np.inf)

    def take(which: np.ndarray, heights: np.ndarray) -> None:
        np.minimum.at(low, which, heights)
        np.maximum.at(high, which, heights)

    following = np.roll(corners, -1, axis=0)
    sides = following - corners
    flat, z = triangles[:, :, :2], triangles[:, :, 2]
    off = sides[:, 0] * (flat[:, :, None, 1] - corners[:, 1]) - sides[:, 1] * (flat[:, :, None, 0] - corners[:, 0])
    which, corner = np.nonzero((off > 1e-9).all(axis=2))
    take(which, z[which, corner])
    for one, two in ((0, 1), (1, 2), (2, 0)):  # triangle sides that cross the outline
        a, b = off[:, one], off[:, two]
        which, side = np.nonzero((a > 0) != (b > 0))
        share = a[which, side] / (a[which, side] - b[which, side])
        point = flat[which, one] + share[:, None] * (flat[which, two] - flat[which, one])
        along = ((point - corners[side]) * sides[side]).sum(axis=1) / (sides[side] ** 2).sum(axis=1)
        inner = (along > 0) & (along < 1)
        take(which[inner], (z[which, one] + share * (z[which, two] - z[which, one]))[inner])
    first, second = flat[:, 1] - flat[:, 0], flat[:, 2] - flat[:, 0]  # corners of the outline under a triangle
    area = first[:, 0] * second[:, 1] - first[:, 1] * second[:, 0]
    level = np.nonzero(np.abs(area) > 1e-12)[0]
    to = corners[None] - flat[level, None, 0]
    u = (to[..., 0] * second[level, None, 1] - to[..., 1] * second[level, None, 0]) / area[level, None]
    v = (first[level, None, 0] * to[..., 1] - first[level, None, 1] * to[..., 0]) / area[level, None]
    which, corner = np.nonzero((u >= 0) & (v >= 0) & (u + v <= 1))
    take(level[which], z[level[which], 0] + u[which, corner] * (z[level[which], 1] - z[level[which], 0]) + v[which, corner] * (z[level[which], 2] - z[level[which], 0]))
    over = low <= high
    return np.stack([low[over], high[over]], axis=1)


def blocked_shifts(part: np.ndarray, obstacle: np.ndarray, clearance: float, corners: np.ndarray | None = None) -> np.ndarray:
    """The stretches of upward shifts, as rows of (from, to), at which a part comes too close to an obstacle.

    The part counts as the upright prism around it, which is exact for level ducts of any section.
    ``corners`` is its outline in plan, if that is known already.
    """
    points = part.reshape(-1, 3)
    bottom, top = points[:, 2].min(), points[:, 2].max()
    outline = _grown(_hull(points[:, :2]) if corners is None else corners, clearance)
    near = ((obstacle[:, :, :2].min(axis=1) < outline.max(axis=0)) & (obstacle[:, :, :2].max(axis=1) > outline.min(axis=0))).all(axis=1)
    heights = _heights_over(outline, obstacle[near])
    if not len(heights):
        return np.empty((0, 2))
    found: list[list[float]] = []
    for start, end in sorted(zip(heights[:, 0] - top - clearance, heights[:, 1] - bottom + clearance)):
        if found and (start <= found[-1][1] or inside_mesh(np.array([[*outline.mean(axis=0), (start + found[-1][1]) / 2 + (bottom + top) / 2]]), obstacle)[0]):
            found[-1][1] = max(found[-1][1], end)
        else:
            found.append([start, end])
    return np.array(found)


def closed_beyond(kind: str, part: np.ndarray, low: float, high: float) -> tuple[float, float]:
    """A ceiling or slab blocks everything beyond it, also when the part touches it already."""
    if high <= 0 or low >= 0:
        return (-np.inf, high) if high <= 0 else (low, np.inf)
    height = float(np.ptp(part[..., 2]))
    if low < -height and high > height:  # it reaches above and below the part: a covering on a wall, or a slab around the part
        return (low, high) if kind.startswith("IfcCovering") else (-np.inf, np.inf)
    return (low, np.inf) if low + high > 0 else (-np.inf, high)


def beyond(report: Report, upright: str, on_top: bool, farthest: float, clearance: float) -> tuple[np.ndarray, np.ndarray]:
    """The box above or below an upright part into which it can get longer."""
    mesh = report.elements[upright][2]
    low, high = mesh.min(axis=(0, 1)) - clearance, mesh.max(axis=(0, 1)) + clearance
    end = float(mesh[..., 2].max() if on_top else mesh[..., 2].min())
    low[2], high[2] = sorted((end, end + (1 if on_top else -1) * (farthest + clearance)))
    return low, high


def room_beyond(report: Report, upright: str, on_top: bool, others: Iterable[str], clearance: float) -> float:
    """How much longer an upright part can get before it comes too close to another one."""
    mesh = report.elements[upright][2]
    outline = _grown(_hull(mesh.reshape(-1, 3)[:, :2]), clearance)
    end, room = float(mesh[..., 2].max() if on_top else mesh[..., 2].min()), np.inf
    for other in others:
        if other != upright:
            for bottom, top in _heights_over(outline, report.elements[other][2]):
                near, far = (bottom - end, top - end) if on_top else (end - top, end - bottom)
                if near > -0.01 and far > 0:
                    room = min(room, near - clearance)
    return float(room)


def offset_size(rise: float, depth: float) -> tuple[float, float]:
    """Length and angle of two bends that change the height of a duct.  The bends have a middle line radius of one duct height."""
    rise = abs(rise)
    if rise < 1e-9:
        return 0.0, 0.0
    angle = min(np.pi / 4, float(np.arccos(max(1 - rise / (2 * depth), -1))))
    return float(rise / np.tan(angle) + 2 * depth * np.tan(angle / 2)), float(angle)


def hose_ends(report: Report, hose: str, first: str) -> tuple[np.ndarray, np.ndarray]:
    """The middle of a flexible duct where it joins the first part, and at its other end."""
    points = np.unique(report.elements[hose][2].reshape(-1, 3), axis=0)
    found = []
    others = sorted({name for link in report.links if hose in (link.first, link.second) for name in (link.first, link.second)} - {hose, first})
    for name in (first, *(name for name in others if name in report.elements)):
        mesh = report.elements[name][2].reshape(-1, 3)
        beside = np.maximum(mesh.min(axis=0) - points, points - mesh.max(axis=0)).max(axis=1)
        found.append(points[beside <= max(0.02, float(beside.min()) + 0.01)].mean(axis=0))
    if len(found) == 1:
        away = np.linalg.norm(points - found[0], axis=1)
        found.append(points[away >= away.max() - 0.05].mean(axis=0))
    return found[0], max(found[1:], key=lambda point: float(np.linalg.norm(point - found[0])))


def at_far_end(report: Report, hose: str, first: str, other: str) -> bool:
    """Whether a part is joined to the end of a flexible duct that is away from the first part."""
    if other == first:
        return False
    near, far = hose_ends(report, hose, first)
    points = report.elements[other][2].reshape(-1, 3)
    return bool(np.linalg.norm(points - far, axis=1).min() < np.linalg.norm(points - near, axis=1).min())


def _depth(line: Straight) -> float:
    return line.width_m if line.shape == "round" else line.height_m


@dataclass(frozen=True)
class _Cell:
    """A part, or a length of one, that keeps one height."""

    part: str
    start: float
    end: float
    node: int
    mesh: np.ndarray

    @cached_property
    def outline(self) -> np.ndarray:
        """Its outline in plan."""
        return _hull(self.mesh.reshape(-1, 3)[:, :2])


@dataclass(frozen=True)
class _Zone:
    """A free length of a duct in which it may change its height, between two nodes."""

    part: str
    start: float
    end: float
    first: int
    second: int


class Heights:
    """Nodes that keep one height each, and what every height costs them, alone and by pairs."""

    def __init__(self, report: Report, runs: Sequence[Run], clashes: Collection[Pair], policy: RunPolicy, divisions: Sequence[Division] | None = None) -> None:
        self.divisions = divisions or [DIVISIONS[2]] * len(runs)
        self.report, self.runs, self.policy = report, runs, policy
        self.steps = round(policy.farthest_m / policy.step_m)
        self.shifts = np.arange(-self.steps, self.steps + 1) * policy.step_m
        self.differences = np.arange(-2 * self.steps, 2 * self.steps + 1) * policy.step_m
        index = np.arange(len(self.shifts))
        self.by_difference = index[:, None] - index[None] + 2 * self.steps
        self.known = {frozenset(pair) for pair in clashes}
        self.cut: dict[Pair, bool] = {}
        self.insulation = insulation(report)
        self.joined = _neighbours((link.first, link.second) for link in [*report.links, *report.uncertain])
        elements = self.report.elements
        self.names = np.array(sorted(name for name, item in elements.items() if not item[0].startswith(NEVER_STOPS)))
        self.low = np.array([elements[name][2].min(axis=(0, 1)) for name in self.names]).reshape(-1, 3)
        self.high = np.array([elements[name][2].max(axis=(0, 1)) for name in self.names]).reshape(-1, 3)
        self.boxes = Boxes(self.low, self.high)
        self.rigid = {name for run in runs for name in run.parts}
        self.held_at: dict[str, set[str]] = defaultdict(set)  # what touches a part and stays
        for end in (end for run in runs for end in run.ends):
            self.held_at[end.at].add(end.part)
        self.beside = _neighbours([*((link.first, link.second) for link in report.uncertain), *loose_contacts(report)])  # parts that may be joined
        self._cut()
        self.alone = np.zeros((len(self.run_of), len(self.shifts)))
        self.pairs: dict[tuple[int, int], np.ndarray] = {}
        self.still = np.full(len(self.run_of), self.steps)
        self._measure()
        self._hold()

    # -- nodes

    def _free(self, part: str, division: Division) -> list[tuple[float, float]]:
        """The lengths of a level straight duct in which nothing is joined to it, divided so that each can hold one offset."""
        line = self.report.straights.get(part)
        if line is None or not self.policy.offsets or self.report.services[part][0] != "IfcFlowSegment" or abs(line.end[2] - line.start[2]) > 0.002:
            return []
        (rise, kind), length = division, float(np.linalg.norm(np.subtract(line.end, line.start)))
        taken = sorted([(0.0, 0.0), (length, length), *(joint_on(self.report, part, other) for other in self.joined.get(part, set()) | self.beside.get(part, set()) | self.held_at[part])])
        free, reached = [], 0.0
        usual, least = offset_size(rise, _depth(line))[0], offset_size(self.policy.step_m, _depth(line))[0]
        taken = sorted([*taken, *(item for item in self._obstacles(part, line, kind) if kind == "all" or item[1] - item[0] < 0.5)])
        for low, high in taken:
            start, end = reached + STUB_M, min(low, length) - STUB_M  # an obstacle can lie beyond the end of the duct
            if end - start > least:
                bounds = np.linspace(start, end, max(1, int((end - start) / usual)) + 1)
                free += list(zip(bounds[:-1].tolist(), bounds[1:].tolist()))
            reached = max(reached, high)
        return free

    def _obstacles(self, part: str, line: Straight, kind: str) -> list[tuple[float, float]]:
        """Where along a duct something is in the way, so that a change of height had better be elsewhere."""
        start, along = np.array(line.start), np.subtract(line.end, line.start)
        along = along / np.linalg.norm(along)
        side = np.array([-along[1], along[0], 0]) / np.hypot(along[0], along[1])
        mesh, wide, gap = self.report.elements[part][2], line.width_m / 2, self.policy.clearance_m
        found = []
        for name in self._around(mesh):
            if frozenset((part, name)) not in self.known and (kind != "all" or name in self.rigid or name in self.joined.get(part, ()) or name == part):
                continue
            other = self.report.elements[name][2] - start
            across, at, z = other @ side, other @ along, other[..., 2]
            reach = _depth(line) / 2 + self.policy.farthest_m
            hit = (across.min(axis=1) < wide + gap) & (across.max(axis=1) > -wide - gap) & (z.min(axis=1) < reach) & (z.max(axis=1) > -reach)
            if hit.any():
                found.append((float(at[hit].min()) - gap + STUB_M, float(at[hit].max()) + gap - STUB_M))
        return found

    def _cut(self) -> None:
        cells, zones, holder = [], [], {}  # holder: cells of a part by where they start
        for number, run in enumerate(self.runs):
            for part in sorted(run.parts):
                free, mesh = self._free(part, self.divisions[number]), self.report.elements[part][2]
                holder[part] = []
                line = self.report.straights.get(part)
                length = float(np.linalg.norm(np.subtract(line.end, line.start))) if line else 0.0
                bounds = [0.0, *((low + high) / 2 for low, high in free), length]
                for low, high in zip(bounds, bounds[1:]):
                    piece = mesh if not free else between(mesh, line, low, high)
                    holder[part].append(len(cells))
                    cells.append((part, low, high, piece, number))
                zones += [(part, *zone, one, two) for zone, one, two in zip(free, holder[part], holder[part][1:])]
        leader = list(range(len(cells)))

        def find(cell: int) -> int:
            while leader[cell] != cell:
                leader[cell] = leader[leader[cell]]
                cell = leader[cell]
            return cell

        self.holder, self.raw = holder, cells
        for link in self.report.links:
            if link.first in holder and link.second in holder:
                leader[find(self._cell_at(link.first, link.second))] = find(self._cell_at(link.second, link.first))
        for part, others in self.beside.items():
            for other in others:
                if part < other and part in holder and other in holder:
                    leader[find(self._cell_at(part, other))] = find(self._cell_at(other, part))
        nodes: dict[int, int] = {}
        for cell in range(len(cells)):
            nodes.setdefault(find(cell), len(nodes))
        self.node = [nodes[find(cell)] for cell in range(len(cells))]
        self.run_of = [0] * len(nodes)
        self.cells = [_Cell(part, low, high, self.node[index], mesh) for index, (part, low, high, mesh, _) in enumerate(cells)]
        for index, cell in enumerate(cells):
            self.run_of[self.node[index]] = cell[4]
        self.zones = [_Zone(part, low, high, self.node[one], self.node[two]) for part, low, high, one, two in zones]

    def _cell_at(self, part: str, other: str) -> int:
        """The cell of a part that another part is joined to."""
        cells = self.holder[part]
        if len(cells) == 1:
            return cells[0]
        middle = sum(joint_on(self.report, part, other)) / 2
        return next((cell for cell in cells if middle <= self.raw[cell][2]), cells[-1])

    # -- costs

    def _pair(self, one: int, two: int, cost: np.ndarray) -> None:
        """Add the cost of two nodes as a table by both heights."""
        if one == two:
            self.alone[one] += cost.diagonal()
        elif cost.any():
            key, cost = ((one, two), cost) if one < two else ((two, one), cost.T)
            self.pairs[key] = self.pairs.get(key, 0) + cost

    def _reach(self, name: str) -> tuple[float, float]:
        heights = self.report.elements[name][2][:, :, 2]
        return float(heights.min()), float(heights.max())

    def _hold(self) -> None:
        ends: dict[str, list[tuple[int, bool]]] = defaultdict(list)  # nodes with whether they are at the upper or far end
        kinds = {}
        self.end_at: dict[str, str] = {}
        self.follower: dict[str, set[int]] = defaultdict(set)  # nodes that an upright or flexible duct follows
        for number, run in enumerate(self.runs):
            for end in run.ends:
                node = self.node[self._cell_at(end.at, end.part)]
                if end.kind == "fixed" or end.part not in self.report.elements:
                    self.alone[node, self.shifts != 0] = IMPOSSIBLE
                    continue
                kinds[end.part] = end.kind
                self.end_at.setdefault(end.part, end.at)
                self.follower[end.part].add(node)
                if end.kind == "upright":
                    on_top = heights_on(self.report, end.part, end.at)[0] == "top"
                    self.alone[node, (self.shifts if on_top else -self.shifts) < -end.room_m - 1e-6] = IMPOSSIBLE
                else:
                    on_top = at_far_end(self.report, end.part, self.end_at[end.part], end.at)
                if (node, on_top) not in ends[end.part]:
                    ends[end.part].append((node, on_top))
        for name, nodes in ends.items():
            low, high = self._reach(name)
            if kinds[name] == "flexible":
                one, two = hose_ends(self.report, name, self.end_at[name])
                limit = 0.5 * float(np.linalg.norm(two - one))
                bad = lambda change, same: change != 0 if same else np.abs(change) > limit
            else:
                bad = lambda change, same: change != 0 if same else (high - low + change < self.policy.shortest_upright_m - 1e-6) & (change < -1e-9)
                for node, on_top in nodes:
                    self.alone[node] += NEW_CLASH * self._grows_into(name, on_top)
            if len({on_top for _, on_top in nodes}) == 1:  # the other end stays
                for node, on_top in nodes:
                    self.alone[node] += IMPOSSIBLE * bad(self.shifts if on_top else -self.shifts, False)
            for index, (one, first) in enumerate(nodes):
                for two, second in nodes[index + 1:]:
                    change = self.differences if first else -self.differences
                    self._pair(one, two, (IMPOSSIBLE * bad(change, first == second))[self.by_difference])
        for zone in self.zones:
            depth = _depth(self.report.straights[zone.part])
            rise = np.abs(self.shifts[:, None] - self.shifts[None])
            sizes = np.array([offset_size(step * self.policy.step_m, depth)[0] for step in range(len(self.shifts))])
            cost = np.where(rise < 1e-9, 0, self.policy.offset_price)
            cost = cost + IMPOSSIBLE * (sizes[np.round(rise / self.policy.step_m).astype(int)] > zone.end - zone.start + 1e-9)
            slab = _Cell(zone.part, zone.start, zone.end, zone.first, between(self.report.elements[zone.part][2], self.report.straights[zone.part], zone.start, zone.end))
            meets = [self._cost(slab, name, self.report.elements[name][2], self.shifts) for name in self._near(slab) if name not in self.holder]
            new = np.cumsum([0, *(sum(meets, np.zeros(len(self.shifts))) >= 1)])  # the duct passes all heights in between here
            index = np.arange(len(self.shifts))
            low, high = np.minimum(index[:, None], index[None]), np.maximum(index[:, None], index[None])
            crossed = new[high + 1] - new[low] - (new[index + 1] - new[index])[:, None] - (new[index + 1] - new[index])[None]
            self._pair(zone.first, zone.second, cost + np.where(low < high, NEW_CLASH * (crossed > 0), 0))
        self.alone += 0.02 * np.abs(self.shifts)

    def _grows_into(self, upright: str, on_top: bool) -> np.ndarray:
        """At which shifts of the run at its end an upright duct gets longer into something."""
        others = (name for name in self._beyond(upright, on_top) if name not in self.holder and name not in self.joined.get(upright, ()))
        room = room_beyond(self.report, upright, on_top, others, self.policy.clearance_m)
        growth = self.shifts if on_top else -self.shifts
        return (growth > 1e-9) & (growth > room + 1e-9)

    def _beyond(self, upright: str, on_top: bool) -> list[str]:
        """The parts that an upright duct could meet when it gets longer."""
        low, high = beyond(self.report, upright, on_top, self.policy.farthest_m, self.policy.clearance_m)
        return list(map(str, self.names[self.boxes.touching(low, high)]))

    def _cost(self, cell: _Cell, name: str, other: np.ndarray, shifts: np.ndarray) -> np.ndarray:
        """1 for a clash that was there before, NEW_CLASH for one that was not."""
        pair = frozenset((cell.part, name))
        if pair not in self.known and self.report.services.get(name, ("", "air"))[1] != "air" and self._cuts(cell.part, name):
            return np.zeros(len(shifts))  # a pipe that already runs through the duct is no new clash at any height
        known = pair in self.known
        cost = np.zeros(len(shifts))
        for clearance, price in ((self.policy.clearance_m, self.policy.close_price), (self.policy.least_clearance_m, NEW_CLASH)):
            blocked = blocked_shifts(cell.mesh, other, clearance, cell.outline)
            if not known and any(low < 0 < high for low, high in blocked):  # it was as close as this before
                blocked = blocked_shifts(cell.mesh, other, 0.0, cell.outline)
            for low, high in blocked:
                if self.report.elements[name][0].startswith(NOT_BEYOND):
                    low, high = closed_beyond(self.report.elements[name][0], cell.mesh, low, high)
                cost[(shifts > low + 1e-6) & (shifts < high - 1e-6)] = 1 if known else price
        if not known:
            cost[np.abs(shifts) < 1e-9] = 0
        return cost

    def _cuts(self, part: str, other: str) -> bool:
        if (part, other) not in self.cut:
            one, two = self.report.elements[part][2], self.report.elements[other][2]
            self.cut[part, other] = bool(surface_clashes({part: one}, {other: two}, self.report.straights))
        return self.cut[part, other]

    def _measure(self) -> None:
        elements = self.report.elements
        for index, cell in enumerate(self.cells):
            for other in self._near(cell):
                if other not in self.holder:
                    self.alone[cell.node] += self._cost(cell, other, elements[other][2], self.shifts)
                    continue
                for second in self.holder[other]:
                    if second > index and self.cells[second].node != cell.node:
                        self._pair(cell.node, self.cells[second].node, self._cost(cell, other, self.cells[second].mesh, self.differences)[self.by_difference])

    def _around(self, mesh: np.ndarray) -> list[str]:
        """The parts that a shape could meet at any height."""
        reach, side = self.policy.farthest_m + self.policy.clearance_m, self.policy.clearance_m
        margin = np.array([side, side, 2 * reach])
        low, high = mesh.min(axis=(0, 1)) - margin, mesh.max(axis=(0, 1)) + margin
        return list(map(str, self.names[self.boxes.touching(low, high)]))

    def _near(self, cell: _Cell) -> list[str]:
        left_out = {cell.part, *self.joined.get(cell.part, ()), *(end.part for end in self.runs[self.run_of[cell.node]].ends if end.kind != "fixed")}
        return [name for name in self._around(cell.mesh) if name not in left_out and (cell.part, name) not in self.insulation]

    # -- search

    def choose(self, before: np.ndarray | None = None) -> np.ndarray:
        """Index of the height of every node: the fewest clashes, then the fewest offsets, then the least movement."""
        if before is not None:
            return improve(self.alone, self.pairs, before)
        return lowest(self.alone, self.pairs, self.run_of, self.still, impossible=IMPOSSIBLE)

    def forbid(self, part: str, chosen: np.ndarray, *, everything: bool = False) -> None:
        """Do not use the present heights of a part again, nor those next to them; or no height but the old one."""
        nodes = self.follower[part] if part in self.follower else {self.cells[index].node for index in self.holder[part]}
        for node in nodes:
            if everything:
                self.alone[[other for other, run in enumerate(self.run_of) if run == self.run_of[node]]] += NEW_CLASH * (self.shifts != 0)
            elif chosen[node] != self.steps:
                index = np.arange(len(self.shifts))
                self.alone[node] += NEW_CLASH * ((abs(index - chosen[node]) < 2) & (index != self.steps))

    def costs(self, chosen: np.ndarray) -> tuple[list[float], list[tuple[int, int]]]:
        """What every run costs, and which runs influence each other."""
        cost = np.zeros(len(self.runs))
        np.add.at(cost, self.run_of, self.alone[np.arange(len(chosen)), chosen])
        near = set()
        for (one, two), table in self.pairs.items():
            first, second = self.run_of[one], self.run_of[two]
            cost[first] += table[chosen[one], chosen[two]] / 2
            cost[second] += table[chosen[one], chosen[two]] / 2
            near.add((min(first, second), max(first, second)))
        return cost.tolist(), sorted(near)

    def reason(self, pair: Pair, chosen: np.ndarray) -> tuple[str, tuple[str, ...]]:
        """Why a clash stays, and the parts that are in the way."""
        part, other = pair if pair[0] in self.holder else pair[::-1]
        if part not in self.holder:
            part = next((name for name in pair if name in self.report.services and self.report.services[name][1] == "air"), pair[0])
            return ("UPRIGHT" if is_upright(self.report, part) else "FLEXIBLE" if self.report.services[part][0] == "IfcFlowSegment" else "HELD"), ()
        cells = [cell for cell in (self.cells[index] for index in self.holder[part]) if self._cost(cell, other, self.report.elements[other][2], self.shifts)[chosen[cell.node]]]
        node = (cells or [self.cells[self.holder[part][0]]])[0].node
        alone, move = self.alone[node], self.shifts != 0
        if (alone[move] >= IMPOSSIBLE).all():
            own = {cell.part for cell in self.cells if cell.node == node}
            return "HELD", tuple(sorted({end.part for end in self.runs[self.run_of[node]].ends if end.kind == "fixed" and end.at in own and end.part in self.report.elements}))
        if (alone[move] < 0.9).any():
            free = alone < 0.9
            for zone in self.zones:
                if node in (zone.first, zone.second):
                    one, two = sorted((zone.first, zone.second))
                    table = self.pairs[one, two] if node == one else self.pairs[one, two].T
                    if (table[free, chosen[zone.second if node == zone.first else zone.first]] >= IMPOSSIBLE).all():
                        return "NO_ROOM_FOR_BENDS", ()
            return "OTHER_DUCTS", ()
        blocked: dict[str, np.ndarray] = {}
        for cell in (cell for cell in self.cells if cell.node == node):
            for name in self._near(cell):
                if name not in self.holder:
                    blocked[name] = blocked.get(name, 0) + self._cost(cell, name, self.report.elements[name][2], self.shifts)
        ceilings = sum((cost for name, cost in blocked.items() if self.report.elements[name][0] == "IfcCovering"), np.zeros(len(self.shifts)))
        if (alone[move] - ceilings[move] < 0.9).any():
            return "NEEDS_LOWER_CEILING", ()
        in_way = sorted(blocked, key=lambda name: (-int((blocked[name] >= 1).sum()), name))
        return "NO_FREE_HEIGHT", tuple(name for name in in_way[:2] if (blocked[name] >= 1).any())

    def moves(self, chosen: np.ndarray) -> Moves:
        """The chosen heights as stretches and offsets, rounded as they are stored, so that the stored result is the one that is checked."""
        height_of = self.shifts[chosen].round(6) + 0.0
        offsets, stretches = [], {}
        for zone in self.zones:
            low, high = float(height_of[zone.first]), float(height_of[zone.second])
            if low != high:
                length, angle = offset_size(high - low, _depth(self.report.straights[zone.part]))
                offsets.append(Offset(zone.part, round((zone.start + zone.end - length) / 2, 5), round(length, 5), low, high, float(np.radians(round(float(np.degrees(angle)), 5)))))
        for part, cells in self.holder.items():
            joined: list[Stretch] = []
            for cell in (self.cells[index] for index in cells):
                height, start, end = float(height_of[cell.node]), round(cell.start, 5), round(cell.end, 5)
                if joined and joined[-1].height_m == height:
                    joined[-1] = Stretch(joined[-1].start_m, end, height)
                else:
                    joined.append(Stretch(start, end, height))
            if any(stretch.height_m for stretch in joined):
                stretches[part] = tuple(joined)
        return Moves(stretches, tuple(offsets))


def run_groups(count: int, near: Collection[tuple[int, int]]) -> list[int]:
    """The number of the group of every run.  Runs of different groups do not influence each other."""
    group = list(range(count))
    for one, two in near:
        low, high = sorted((group[one], group[two]))
        group = [low if number == high else number for number in group]
    numbers = {number: index for index, number in enumerate(dict.fromkeys(group))}
    return [numbers[number] for number in group]


def best_divisions(costs: Sequence[Sequence[float]], groups: Sequence[int], divisions: Sequence[Division]) -> list[Division]:
    """For every run the division that gives its group the lowest cost."""
    total = np.zeros((len(costs), max(groups, default=-1) + 1))
    for number, cost in enumerate(costs):
        np.add.at(total[number], list(groups), cost)
    return [divisions[int(total[:, group].argmin())] for group in groups]


def _try(report: Report, runs: Sequence[Run], clashes: Collection[Pair], policy: RunPolicy, division: Division) -> tuple[list[float], list[tuple[int, int]]]:
    heights = Heights(report, runs, clashes, policy, [division] * len(runs))
    return heights.costs(heights.choose())


def search(report: Report, runs: Sequence[Run], clashes: Collection[Pair], policy: RunPolicy, *, jobs: int = 1) -> tuple[Heights, np.ndarray]:
    """The best heights over several ways to divide the ducts."""
    tasks = [(report, runs, clashes, policy, division) for division in DIVISIONS]
    if jobs == 1 or not policy.offsets:
        tried = [_try(*task) for task in tasks] if policy.offsets else []
    else:
        with Pool(min(jobs, len(tasks))) as pool:
            tried = pool.starmap(_try, tasks, chunksize=1)
    groups = run_groups(len(runs), {pair for _, near in tried for pair in near})
    heights = Heights(report, runs, clashes, policy, best_divisions([cost for cost, _ in tried], groups, DIVISIONS) if tried else None)
    return heights, retry(heights.alone, heights.pairs, heights.choose())


def choose_heights(report: Report, runs: Sequence[Run], clashes: Collection[Pair], policy: RunPolicy = RunPolicy()) -> Moves:
    """How far every part moves up, and where ducts change their height.

    ``clashes`` are those to be removed; every other contact would be new and is avoided.
    """
    if not runs:
        return Moves({}, ())
    heights, chosen = search(report, runs, clashes, policy)
    return heights.moves(chosen)
