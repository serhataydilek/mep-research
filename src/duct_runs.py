"""Move whole level runs of ducts to a free height.

Going round an obstacle costs a duct four bends and a lot of pressure.  A run of level ducts is
therefore moved up or down in one piece, whatever its shape.  The upright ducts at its ends get
longer or shorter, and flexible ducts are drawn anew, so that no bend is added.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

import numpy as np

from .building_repair import Pair, Report, _neighbours
from .ifc_network import Straight
from .mesh_routing import inside_mesh

UPRIGHT_COSINE = 0.9998  # about one degree: a duct that leans more cannot get longer without leaving its place
NEVER_STOPS = ("IfcWall", "IfcCurtainWall", "IfcOpening", "IfcSpace")  # ducts cross walls, and the opening moves with them
NOT_BEYOND = ("IfcCovering", "IfcSlab", "IfcRoof")  # on the other side of these is another room
STUB_M = 0.05  # straight duct that stays between a joint and an offset
IMPOSSIBLE = 1e6
NEW_CLASH = 1000.0  # a new clash is worse than any number of old ones
RIGID = ("IfcFlowFitting", "IfcFlowController")

EndKind = Literal["upright", "flexible", "fixed"]


@dataclass(frozen=True)
class RunEnd:
    part: str  # the part that does not belong to the run
    kind: EndKind
    at: str  # the part of the run that it is joined to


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
    return bool(abs(along[2]) > UPRIGHT_COSINE * np.linalg.norm(along))


def read_runs(report: Report) -> list[Run]:
    """All runs, in the order of their first part."""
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
    runs, seen = [], set()
    for first in sorted(rigid):
        if first in seen:
            continue
        parts, todo = set(), [first]
        while todo:
            if (name := todo.pop()) not in parts:
                parts.add(name)
                todo += joined.get(name, set()) & rigid
        seen |= parts
        ends = {RunEnd(other, kinds.get(other, "fixed"), name) for name in parts for other in joined.get(name, set()) - rigid}
        ends |= {RunEnd(other, "fixed", name) for name in parts for other in unsure.get(name, set()) - parts}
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


def blocked_shifts(part: np.ndarray, obstacle: np.ndarray, clearance: float) -> np.ndarray:
    """The stretches of upward shifts, as rows of (from, to), at which a part comes too close to an obstacle.

    The part counts as the upright prism around it, which is exact for level ducts of any section.
    """
    points = part.reshape(-1, 3)
    bottom, top = points[:, 2].min(), points[:, 2].max()
    outline = _grown(_hull(points[:, :2]), clearance)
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


def offset_size(rise: float, depth: float) -> tuple[float, float]:
    """Length and angle of two bends that change the height of a duct.  The bends have a middle line radius of one duct height."""
    rise = abs(rise)
    if rise < 1e-9:
        return 0.0, 0.0
    angle = min(np.pi / 4, float(np.arccos(max(1 - rise / (2 * depth), -1))))
    return float(rise / np.tan(angle) + 2 * depth * np.tan(angle / 2)), float(angle)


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

    def __init__(self, report: Report, runs: Sequence[Run], clashes: Collection[Pair], policy: RunPolicy) -> None:
        self.report, self.runs, self.policy = report, runs, policy
        self.steps = round(policy.farthest_m / policy.step_m)
        self.shifts = np.arange(-self.steps, self.steps + 1) * policy.step_m
        self.differences = np.arange(-2 * self.steps, 2 * self.steps + 1) * policy.step_m
        index = np.arange(len(self.shifts))
        self.by_difference = index[:, None] - index[None] + 2 * self.steps
        self.known = {frozenset(pair) for pair in clashes}
        self.joined = _neighbours((link.first, link.second) for link in [*report.links, *report.uncertain])
        self._cut()
        self.alone = np.zeros((len(self.run_of), len(self.shifts)))
        self.pairs: dict[tuple[int, int], np.ndarray] = {}
        self._measure()
        self._hold()

    # -- nodes

    def _free(self, part: str) -> list[tuple[float, float]]:
        """The lengths of a level straight duct in which nothing is joined to it, divided so that each can hold one offset."""
        line = self.report.straights.get(part)
        if line is None or not self.policy.offsets or self.report.services[part][0] != "IfcFlowSegment" or abs(line.end[2] - line.start[2]) > 0.002:
            return []
        length = float(np.linalg.norm(np.subtract(line.end, line.start)))
        taken = sorted([(0.0, 0.0), (length, length), *(joint_on(self.report, part, other) for other in self.joined.get(part, ()))])
        free, reached = [], 0.0
        usual, least = offset_size(0.4, _depth(line))[0], offset_size(self.policy.step_m, _depth(line))[0]
        for low, high in taken:
            start, end = reached + STUB_M, low - STUB_M
            if end - start > least:
                bounds = np.linspace(start, end, max(1, int((end - start) / usual)) + 1)
                free += list(zip(bounds[:-1].tolist(), bounds[1:].tolist()))
            reached = max(reached, high)
        return free

    def _cut(self) -> None:
        cells, zones, holder = [], [], {}  # holder: cells of a part by where they start
        for number, run in enumerate(self.runs):
            for part in sorted(run.parts):
                free, mesh = self._free(part), self.report.elements[part][2]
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
        ends: dict[str, list[tuple[int, bool]]] = defaultdict(list)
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
                on_top = sum(self._reach(end.at)) > sum(self._reach(end.part))
                if (node, on_top) not in ends[end.part]:
                    ends[end.part].append((node, on_top))
        for name, nodes in ends.items():
            low, high = self._reach(name)
            if kinds[name] == "flexible":
                one, two = hose_ends(self.report, name, self.end_at[name])
                limit = 0.5 * float(np.linalg.norm(two - one))
                bad = lambda change, same: np.abs(change) > limit
            else:
                bad = lambda change, same: change != 0 if same else (high - low + change < self.policy.shortest_upright_m - 1e-6) & (change < -1e-9)
                for node, on_top in nodes:
                    self.alone[node] += NEW_CLASH * self._grows_into(name, on_top)
            if len(nodes) == 1:
                node, on_top = nodes[0]
                self.alone[node] += IMPOSSIBLE * bad(self.shifts if on_top else -self.shifts, False)
            for index, (one, first) in enumerate(nodes):
                for two, second in nodes[index + 1:]:
                    change = self.differences if first else -self.differences
                    self._pair(one, two, (IMPOSSIBLE * bad(change, first == second and kinds[name] == "upright"))[self.by_difference])
        for zone in self.zones:
            depth = _depth(self.report.straights[zone.part])
            rise = np.abs(self.shifts[:, None] - self.shifts[None])
            sizes = np.array([offset_size(step * self.policy.step_m, depth)[0] for step in range(len(self.shifts))])
            cost = np.where(rise < 1e-9, 0, self.policy.offset_price)
            cost = cost + IMPOSSIBLE * (sizes[np.round(rise / self.policy.step_m).astype(int)] > zone.end - zone.start + 1e-9)
            new = np.cumsum([0, *((self.alone[zone.first] >= NEW_CLASH) | (self.alone[zone.second] >= NEW_CLASH))])
            index = np.arange(len(self.shifts))
            low, high = np.minimum(index[:, None], index[None]), np.maximum(index[:, None], index[None])
            crossed = new[high + 1] - new[low] - (new[index + 1] - new[index])[:, None] - (new[index + 1] - new[index])[None]
            self._pair(zone.first, zone.second, cost + np.where(low < high, NEW_CLASH * (crossed > 0), 0))
        self.alone += 0.02 * np.abs(self.shifts)

    def _grows_into(self, upright: str, on_top: bool) -> np.ndarray:
        """At which shifts of the run at its end an upright duct gets longer into something."""
        mesh = self.report.elements[upright][2]
        low, high = self._reach(upright)
        outline = _grown(_hull(mesh.reshape(-1, 3)[:, :2]), self.policy.clearance_m)
        end = high if on_top else low
        reach = sorted((end, end + (1 if on_top else -1) * (self.policy.farthest_m + self.policy.clearance_m)))
        box = np.array([[*outline.min(axis=0), reach[0]], [*outline.max(axis=0), reach[1]]])
        room = np.inf
        for other in map(str, self.names[((self.low < box[1]) & (self.high > box[0])).all(axis=1)]):
            if other != upright and other not in self.holder and other not in self.joined.get(upright, ()):
                for bottom, top in _heights_over(outline, self.report.elements[other][2]):
                    near, far = (bottom - end, top - end) if on_top else (end - top, end - bottom)
                    if near > -0.01 and far > 0:
                        room = min(room, near - self.policy.clearance_m)
        growth = self.shifts if on_top else -self.shifts
        return (growth > 1e-9) & (growth > room + 1e-9)

    def _cost(self, cell: _Cell, name: str, other: np.ndarray, shifts: np.ndarray) -> np.ndarray:
        """1 for a clash that was there before, NEW_CLASH for one that was not."""
        known = frozenset((cell.part, name)) in self.known
        cost = np.zeros(len(shifts))
        for clearance, price in ((self.policy.clearance_m, self.policy.close_price), (self.policy.least_clearance_m, NEW_CLASH)):
            blocked = blocked_shifts(cell.mesh, other, clearance)
            if not known and any(low < 0 < high for low, high in blocked):  # it was as close as this before
                blocked = blocked_shifts(cell.mesh, other, 0.0)
            for low, high in blocked:
                if self.report.elements[name][0].startswith(NOT_BEYOND):
                    low, high = -np.inf if high <= 0 else low, np.inf if low >= 0 else high
                cost[(shifts > low + 1e-6) & (shifts < high - 1e-6)] = 1 if known else price
        if not known:
            cost[np.abs(shifts) < 1e-9] = 0
        return cost

    def _measure(self) -> None:
        elements = self.report.elements
        self.names = np.array(sorted(name for name, item in elements.items() if not item[0].startswith(NEVER_STOPS)))
        self.low = np.array([elements[name][2].min(axis=(0, 1)) for name in self.names]).reshape(-1, 3)
        self.high = np.array([elements[name][2].max(axis=(0, 1)) for name in self.names]).reshape(-1, 3)
        reach, side = self.policy.farthest_m + self.policy.clearance_m, self.policy.clearance_m
        margin = np.array([side, side, 2 * reach])
        follows = {number: {end.part for end in run.ends if end.kind != "fixed"} for number, run in enumerate(self.runs)}
        for index, cell in enumerate(self.cells):
            low, high = cell.mesh.min(axis=(0, 1)) - margin, cell.mesh.max(axis=(0, 1)) + margin
            for other in map(str, self.names[((self.low < high) & (self.high > low)).all(axis=1)]):
                if other == cell.part or other in self.joined.get(cell.part, ()) or other in follows[self.run_of[cell.node]]:
                    continue
                if other not in self.holder:
                    self.alone[cell.node] += self._cost(cell, other, elements[other][2], self.shifts)
                    continue
                for second in self.holder[other]:
                    if second > index and self.cells[second].node != cell.node:
                        self._pair(cell.node, self.cells[second].node, self._cost(cell, other, self.cells[second].mesh, self.differences)[self.by_difference])

    # -- search

    def choose(self, before: np.ndarray | None = None) -> np.ndarray:
        """Index of the height of every node: the fewest clashes, then the fewest offsets, then the least movement."""
        still = np.full(len(self.run_of), self.steps)
        whole = _improve(*_merged(self.alone, self.pairs, self.run_of), np.full(len(self.runs), self.steps))
        starts = (whole[self.run_of], still) if before is None else (before,)
        return min((_improve(self.alone, self.pairs, start) for start in starts), key=lambda chosen: _total(self.alone, self.pairs, chosen))

    def forbid(self, part: str, chosen: np.ndarray, *, everything: bool = False) -> None:
        """Do not use the present heights of a part again, nor those next to them; or no height but the old one."""
        nodes = self.follower[part] if part in self.follower else {self.cells[index].node for index in self.holder[part]}
        for node in nodes:
            if everything:
                self.alone[[other for other, run in enumerate(self.run_of) if run == self.run_of[node]]] += NEW_CLASH * (self.shifts != 0)
            elif chosen[node] != self.steps:
                index = np.arange(len(self.shifts))
                self.alone[node] += NEW_CLASH * ((abs(index - chosen[node]) < 2) & (index != self.steps))

    def moves(self, chosen: np.ndarray) -> Moves:
        """The chosen heights as stretches and offsets."""
        height_of = self.shifts[chosen].round(6) + 0.0
        offsets, stretches = [], {}
        for zone in self.zones:
            low, high = float(height_of[zone.first]), float(height_of[zone.second])
            if low != high:
                length, angle = offset_size(high - low, _depth(self.report.straights[zone.part]))
                offsets.append(Offset(zone.part, (zone.start + zone.end - length) / 2, length, low, high, angle))
        for part, cells in self.holder.items():
            joined: list[Stretch] = []
            for cell in (self.cells[index] for index in cells):
                height = float(height_of[cell.node])
                if joined and joined[-1].height_m == height:
                    joined[-1] = Stretch(joined[-1].start_m, cell.end, height)
                else:
                    joined.append(Stretch(cell.start, cell.end, height))
            if any(stretch.height_m for stretch in joined):
                stretches[part] = tuple(joined)
        return Moves(stretches, tuple(offsets))


def between(mesh: np.ndarray, line: Straight, start: float, end: float) -> np.ndarray:
    """The part of a straight duct between two places on its line."""
    along = np.subtract(line.end, line.start)
    along = along / np.linalg.norm(along)
    at = (mesh - np.array(line.start)) @ along
    return mesh + (np.clip(at, start, end) - at)[..., None] * along


def _merged(alone: np.ndarray, pairs: Mapping[tuple[int, int], np.ndarray], group: Sequence[int]) -> tuple[np.ndarray, dict[tuple[int, int], np.ndarray]]:
    """The same costs when all nodes of a group have one height."""
    total, between_groups = np.zeros((max(group, default=-1) + 1, alone.shape[1])), {}
    np.add.at(total, np.array(group, dtype=int), alone)
    for (one, two), cost in pairs.items():
        first, second = group[one], group[two]
        if first == second:
            total[first] += cost.diagonal()
        else:
            key, cost = ((first, second), cost) if first < second else ((second, first), cost.T)
            between_groups[key] = between_groups.get(key, 0) + cost
    return total, between_groups


def _total(alone: np.ndarray, pairs: Mapping[tuple[int, int], np.ndarray], chosen: np.ndarray) -> float:
    return float(alone[np.arange(len(chosen)), chosen].sum() + sum(cost[chosen[one], chosen[two]] for (one, two), cost in pairs.items()))


def _improve(alone: np.ndarray, pairs: Mapping[tuple[int, int], np.ndarray], start: np.ndarray, rounds: int = 60, patience: int = 15) -> np.ndarray:
    """Choose many nodes at once, again and again, until nothing gets better.

    Every round takes a set of nodes without a loop between them.  Their best heights together can be
    found exactly while all other nodes stay, so a round never makes the result worse.
    """
    near: dict[int, list[tuple[int, np.ndarray]]] = defaultdict(list)
    for (one, two), cost in pairs.items():
        near[one].append((two, cost))
        near[two].append((one, cost.T))
    chosen, random, quiet = start.copy(), np.random.default_rng(0), 0
    best = _total(alone, pairs, chosen)
    for _ in range(rounds):
        order, parent, taken, group = [], {}, set(), {}

        def find(node: int) -> int:
            while group[node] != node:
                node = group[node]
            return node

        for root in random.permutation(len(alone)).tolist():
            todo = [root]
            while todo:  # grow a tree along the pairs
                node = todo.pop(int(random.integers(len(todo))))
                if node in taken:
                    continue
                beside = [other for other, _ in near[node] if other in taken]
                roots = {find(other) for other in beside}
                if len(roots) < len(beside):  # it would close a loop
                    continue
                taken.add(node)
                group[node] = node
                for other in roots:
                    group[other] = node
                todo += [other for other, _ in near[node] if other not in taken]
        seen: set[int] = set()
        for root in sorted(taken):
            if root in seen:
                continue
            seen.add(root)
            parent[root], todo = -1, [root]
            while todo:
                node = todo.pop()
                order.append(node)
                for other, _ in near[node]:
                    if other in taken and other not in seen:
                        seen.add(other)
                        parent[other] = node
                        todo.append(other)
        cost = {node: alone[node].copy() for node in order}
        back: dict[int, np.ndarray] = {}
        for node in reversed(order):
            up = None
            for other, table in near[node]:
                if other not in taken:
                    cost[node] += table[:, chosen[other]]
                elif other == parent[node]:
                    up = table
            if up is not None:
                together = cost[node][:, None] + up
                back[node] = together.argmin(axis=0)
                cost[parent[node]] += together.min(axis=0)
        for node in order:
            chosen[node] = back[node][chosen[parent[node]]] if node in back else int(cost[node].argmin())
        now = _total(alone, pairs, chosen)
        quiet = 0 if now < best - 1e-9 else quiet + 1
        best = min(best, now)
        if quiet >= patience:
            break
    return chosen


def choose_heights(report: Report, runs: Sequence[Run], clashes: Collection[Pair], policy: RunPolicy = RunPolicy()) -> Moves:
    """How far every part moves up, and where ducts change their height.

    ``clashes`` are those to be removed; every other contact would be new and is avoided.
    """
    if not runs:
        return Moves({}, ())
    heights = Heights(report, runs, clashes, policy)
    return heights.moves(heights.choose())
