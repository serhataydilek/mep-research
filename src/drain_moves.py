"""Give drain branches new heights, so that they pass everything with enough fall.

Every group of fittings gets a height.  A pipe between two groups may get steeper, but never flatter
than it was drawn or than it has to be.  A long pipe may also drop with the flow, over two bends of 45
degrees or sharper ones where these do not fit, and goes on with its fall behind them.  Heights are
counted from the line of least fall, so that a branch that moves in one piece has exactly the fall it
needs on every pipe.  Upright pipes get longer or shorter.  Where there is no room for fall, a branch may stay as flat as it was drawn.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from multiprocessing import Pool

import numpy as np

from .building_repair import Pair, Report, surface_clashes
from .drain_network import LEVEL, STUB_M, Branch, Joints, fall_of, inlets, least_fall, plan_length, read_branches
from .duct_joints import END_M, between
from .duct_moves import Meshes, _still_there, new_clashes, offset_mesh
from .duct_runs import IMPOSSIBLE, NEVER_STOPS, NEW_CLASH, NOT_BEYOND, Offset, _heights_over, _hull, beyond, blocked_shifts, closed_beyond, is_upright, room_beyond
from .height_search import improve, lowest, retry, total_cost
from .ifc_network import Straight
from .mesh_routing import surface_distance
from .near_parts import Boxes

CELL_M = 0.25  # a sloped pipe is measured in pieces this long
TOUCH_M = 0.02
FIXTURES = ("IfcFlow", "IfcEnergyConversion", "IfcDistribution", "IfcFurnishing", "IfcFurniture", "IfcSystemFurniture", "IfcBuildingElementProxy")  # a drain can end in them
STEEP = 0.2  # a pipe with more fall keeps its angle: it moves with its fittings, or drops if it is long enough
STEEP_LENGTH_M = 0.3  # in plan
FLAT_PRICE = 0.9  # a branch without its fall is a little better than one clash
MOVE_PRICE = 0.1
DROP_PRICE = 0.2  # two more bends
SHARP_PRICE = 0.1  # for every step to sharper bends
BENDS = (np.pi / 4, np.radians(67.5), np.radians(87.5))  # usual bends of drains
DROP_END_M = 0.05  # that much of the pipe stays before and behind a drop
DEAR = 0.9 * NEW_CLASH  # what an old clash costs in the first search
DROP_PLACES = (0.0, 1.0)  # next to the start or the end; places between did not solve more
RESERVE = 0.1  # a pipe gets this much more than its least fall where there is room, so that it keeps enough when it goes aside and gets longer

Heights = dict[str, tuple[float, float]]  # how far the start and the end of a pipe move up; twice the same for a fitting


@dataclass(frozen=True)
class DrainPolicy:
    clearance_m: float = 0.025
    least_clearance_m: float = 0.01
    step_m: float = 0.025
    farthest_m: float = 0.6  # besides what the fall needs
    steepest: float = 0.05
    most_turn: float = 0.05  # a straight pipe changes its fall by no more than this, because its fittings do not bend with it
    shortest_upright_m: float = 0.1


@dataclass(frozen=True)
class Drop:
    """Two bends between two pieces of one pipe.  Lengths are in plan, from the start of the pipe."""

    start_m: float
    length_m: float
    angle: float
    rise_m: float
    slope: float  # of both pieces

    @property
    def fall(self) -> float:
        return abs(self.slope)


@dataclass(frozen=True)
class Sidestep:
    """An upright pipe goes aside over two bends, and back over two more.  Lengths are along the moved pipe, from its start."""

    aside: tuple[float, float]  # the direction in plan
    shift_m: float
    first_m: float  # where the first and the second pair of bends start
    second_m: float
    length_m: float  # of each pair of bends
    angle: float


@dataclass(frozen=True)
class DrainMoves:
    heights: Heights
    drops: dict[str, Drop]
    meshes: Meshes
    left: dict[Pair, tuple[str, tuple[str, ...]]]  # clashes that stay: reason and what is in the way
    sidesteps: dict[str, Sidestep] = field(default_factory=dict)


@dataclass(frozen=True)
class _Pipe:
    """A sloped or level pipe between two nodes."""

    name: str
    start: int
    end: int
    length: float  # in plan
    flow: bool | None  # from start to end
    vent: bool


@dataclass(frozen=True)
class _Cell:
    part: str
    one: int
    two: int
    low_m: float  # in plan, from the start of the pipe
    high_m: float
    share: float  # 0: as high as the first node, 1: as the second
    mesh: np.ndarray


@dataclass
class _Way:
    """One form of a pipe between two nodes, with its cost by both heights."""

    place: float | None  # None: straight; else where it drops, from 0 at its start to 1 at its end
    slope: float  # of its pieces, if it drops
    cost: np.ndarray
    known: np.ndarray | float = 0.0  # as much of the cost as comes from the clashes to solve


def drop_size(rise: np.ndarray, width: float, most: float = BENDS[0]) -> tuple[np.ndarray, np.ndarray]:
    """Length along the pipe and angle of two bends, as for ducts."""
    rise = np.abs(rise)
    angle = np.minimum(most, np.arccos(np.maximum(1 - rise / (2 * width), -1)))
    return rise / np.tan(np.maximum(angle, 1e-9)) + 2 * width * np.tan(angle / 2), angle


def moved_line(line: Straight, heights: tuple[float, float]) -> Straight:
    (a, b, low), (c, d, high) = line.start, line.end
    return Straight((a, b, low + heights[0]), (c, d, high + heights[1]), line.shape, line.width_m, line.height_m, line.source, line.direction_known)


def moved_mesh(mesh: np.ndarray, line: Straight | None, heights: tuple[float, float]) -> np.ndarray:
    """A part whose two ends move up by different heights.  It turns and gets a little longer, and stays as round as it was."""
    if line is None or heights[0] == heights[1]:
        return mesh + np.array([0, 0, heights[0]])
    new = moved_line(line, heights)
    one, two = np.subtract(line.end, line.start), np.subtract(new.end, new.start)
    old_length, new_length = float(np.linalg.norm(one)), float(np.linalg.norm(two))
    one, two = one / old_length, two / new_length
    away = mesh - np.array(line.start)
    at = away @ one
    across, middle = away - at[..., None] * one, one + two
    turned = across - ((across @ middle) / (1 + one @ two))[..., None] * middle  # from the old direction to the new one, the short way
    return np.array(new.start) + (at * new_length / old_length)[..., None] * two + turned


def _add(alone: np.ndarray, pairs: dict[tuple[int, int], np.ndarray], one: int, two: int, cost: np.ndarray) -> None:
    """Add what the heights of two nodes cost together.  Both can be the same node."""
    if one == two:
        alone[one] += cost.diagonal()
    elif cost.any():
        key, cost = ((one, two), cost) if one < two else ((two, one), cost.T)
        pairs[key] = pairs[key] + cost if key in pairs else cost.astype(np.float32)


Blocked = list[tuple[float, float, float]]  # from, to, and what a height between them costs


def _blocked(part: np.ndarray, others: Sequence[tuple[str, np.ndarray, bool]], policy: DrainPolicy) -> list[tuple[Blocked, bool]]:
    """For every other part, the shifts at which a piece comes too close to it, and whether it overlaps it as drawn."""
    corners, found = _hull(part.reshape(-1, 3)[:, :2]), []
    for kind, other, known in others:
        blocked: Blocked = []
        overlaps = False
        for clearance, price in ((policy.clearance_m, 0.05), (policy.least_clearance_m, NEW_CLASH)):
            shifts = blocked_shifts(part, other, clearance, corners)
            if not len(shifts):
                break
            if not known and any(low < 0 < high for low, high in shifts):  # it was as close as this before
                shifts = blocked_shifts(part, other, 0.0, corners)
                overlaps |= any(low < 0 < high for low, high in shifts)
            for low, high in shifts:
                if kind.startswith(NOT_BEYOND):
                    low, high = closed_beyond(kind, part, low, high)
                blocked.append((float(low), float(high), 1.0 if known else price))
        found.append((blocked, overlaps))
    return found


def fitting_drop(rise: np.ndarray, width: float, slope: float, plan: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Length in plan and angle of a drop in a pipe, with the least sharp bends that have room, and which bends these are.  Without any room it is the number of bends."""
    longer = np.hypot(1, slope)
    sizes, angles = (np.array(item) for item in zip(*(drop_size(rise, width, most) for most in BENDS)))
    room = sizes / longer + 2 * DROP_END_M <= plan
    which = np.where(room.any(axis=0), room.argmax(axis=0), len(BENDS))
    take = lambda items: np.take_along_axis(items, np.minimum(which, len(BENDS) - 1)[None], axis=0)[0]
    return take(sizes) / longer, take(angles), which


def _drop_start(place: float, pipe: float, size: np.ndarray) -> np.ndarray:
    return DROP_END_M + place * (pipe - size - 2 * DROP_END_M)


def dropped_mesh(mesh: np.ndarray, line: Straight, heights: tuple[float, float], drop: Drop) -> list[np.ndarray]:
    """Both pieces of a pipe with a drop, and the two bends between them."""
    plan, length = plan_length(line), float(np.linalg.norm(np.subtract(line.end, line.start)))
    slope = (line.end[2] - line.start[2]) / plan
    turned = heights[0] + (drop.slope - slope) * plan
    whole = moved_line(line, (heights[0], turned))
    longer = np.hypot(1, drop.slope)
    end = drop.start_m + drop.length_m
    first = moved_mesh(between(mesh, line, 0, drop.start_m * length / plan), line, (heights[0], turned))
    second = moved_mesh(between(mesh, line, end * length / plan, length), line, (heights[0] + drop.rise_m, turned + drop.rise_m))
    return [first, second, offset_mesh(whole, Offset("", drop.start_m * longer, drop.length_m * longer, 0.0, drop.rise_m, drop.angle))]


def drain_parts(joints: Joints) -> set[str]:
    return {name for name, service in joints.fittings.items() if service in ("drain", "vent")} | joints.pipes


class Contacts:
    """What the drains touch without being joined to it."""

    def __init__(self, report: Report, joints: Joints) -> None:
        self.report, self.joints, self.moving, self.free_ends = report, joints, drain_parts(joints), set(joints.free_ends())
        self.names = np.array(sorted(name for name, item in report.elements.items() if not item[0].startswith(NEVER_STOPS)))
        self.low = np.array([report.elements[name][2].min(axis=(0, 1)) for name in self.names]).reshape(-1, 3)
        self.high = np.array([report.elements[name][2].max(axis=(0, 1)) for name in self.names]).reshape(-1, 3)
        self.boxes = Boxes(self.low, self.high)

    def of(self, name: str) -> list[tuple[tuple[str, int], str]]:
        """Ends of a part that touch a fixture or another part of the building services without being joined to it, and that part.

        Within one file such pairs are among the uncertain joints, so that a fitting in a row is only compared with other files.
        """
        report, joints = self.report, self.joints
        if name in joints.pipes:
            open_ends = [(end, joints.point(end)[None]) for end in ((name, 0), (name, 1)) if end in self.free_ends]
        else:
            open_ends = [((name, 0), np.unique(report.elements[name][2].reshape(-1, 3), axis=0))]
        in_row = name not in joints.pipes and len(joints.of(name)) > 1
        found = []
        for end, points in open_ends:
            reach = TOUCH_M + (report.straights[name].width_m / 2 if name in joints.pipes else 0)
            near = self.names[self.boxes.touching(points.min(axis=0) - reach, points.max(axis=0) + reach)]
            for other in map(str, near):
                if other == name or other in joints.of(name) or not (other in report.services or report.elements[other][0].startswith(FIXTURES)):
                    continue
                if joints.of(name) & joints.of(other):
                    continue  # the part between them joins them
                if in_row and (report.file_of.get(other) == report.file_of.get(name) or other not in self.moving):
                    continue
                if surface_distance(points, report.elements[other][2], reach).min() < reach - 1e-9:
                    found.append((end, other))
        return found


class _Search:
    """Nodes with the heights they can take, and what every height costs them, alone and by pairs."""

    def __init__(self, report: Report, clashes: Collection[Pair], policy: DrainPolicy, held: Collection[str], jobs: int = 1) -> None:
        self.report, self.policy, self.jobs = report, policy, jobs
        self.known = {frozenset(pair) for pair in clashes}
        self.joints = Joints(report)
        self.branches = read_branches(report, self.joints)
        self.contacts = Contacts(report, self.joints)
        self.names, self.low, self.high = self.contacts.names, self.contacts.low, self.contacts.high
        self.unsure: dict[str, set[str]] = defaultdict(set)
        for link in report.uncertain:
            self.unsure[link.first].add(link.second)
            self.unsure[link.second].add(link.first)
        self._read_nodes(set(held) | inlets(report, self.joints))
        self._set_values()
        self.alone = np.zeros(self.values.shape)
        self.pairs: dict[tuple[int, int], np.ndarray] = {}
        self.known_alone, self.known_pairs = np.zeros(self.values.shape), {}  # as much of both as comes from the clashes to solve
        self._rules()
        self.ways = {pipe.name: self._ways(pipe) for pipe in self.pipes}
        self._measure()
        for pipe in self.pipes:
            self._pair(pipe.start, pipe.end, self._best(pipe.name))

    # -- nodes

    def _read_nodes(self, held: set[str]) -> None:
        report, joints = self.report, self.joints
        flows = {name: flow for branch in self.branches for name, flow in branch.flows.items()}
        moving = self.contacts.moving
        self.uprights = sorted(name for name in joints.pipes if is_upright(report, name))
        free = {name for name in joints.pipes - set(self.uprights) if plan_length(report.straights[name]) >= (STUB_M if abs(fall_of(report.straights[name])) < STEEP else STEEP_LENGTH_M)
                and all(joints.end_at(name, other) is not None for other in joints.of(name))}
        leader: dict[tuple[str, int], tuple[str, int]] = {}

        def find(end: tuple[str, int]) -> tuple[str, int]:
            leader.setdefault(end, end)
            while leader[end] != end:
                leader[end] = leader[leader[end]]
                end = leader[end]
            return end

        ends = lambda name: [(name, 0), (name, 1)] if name in joints.pipes else [(name, 0)]
        self.moving, stays, met = moving, set(), set()
        self.touching: set[frozenset[str]] = set()  # joined without a link: the end stays, and its rim may turn into the other part
        for name in sorted(moving):
            if name in joints.pipes and name not in free and name not in self.uprights:
                leader[find((name, 0))] = find((name, 1))
            for other in sorted(joints.of(name) | self.unsure[name]):
                side = joints.end_at(name, other) if name in joints.pipes else 0
                own = ends(name) if side is None else [(name, side)]
                if other in moving and side is not None and (back := joints.end_at(other, name) if other in joints.pipes else 0) is not None:
                    leader[find(own[0])] = find((other, back))
                else:
                    stays |= set(own)
            if name in held:
                stays |= set(ends(name))
        for name in moving:
            for end, other in self.contacts.of(name):
                self.touching.add(frozenset((name, other)))
                near = [0] if other not in joints.pipes else []
                if other in joints.pipes:  # a pipe that is touched near one end can still turn about it
                    own = joints.point(end)[None, None].repeat(3, axis=1) if name in joints.pipes else report.elements[name][2]
                    near = [side for side in (0, 1) if surface_distance(joints.point((other, side))[None], own, 1.0)[0] <= END_M + report.straights[other].width_m / 2]
                if other in moving and near:  # both go together, which keeps them as close as they are
                    leader[find(end)] = find((other, near[0]))
                    met.add(end)
                else:
                    stays |= {end, *(ends(other) if other in moving else ())}
        for name in self.uprights:  # its open end goes on where the file ends
            stays |= {end for end in ends(name) if end in self.contacts.free_ends and end not in met}
        roots = sorted({find(end) for name in moving for end in ends(name)})
        number = {root: index for index, root in enumerate(roots)}
        self.node = {end: number[find(end)] for name in moving for end in ends(name)}
        self.fixed = {self.node[end] for end in stays}
        self.pipes = [_Pipe(name, self.node[name, 0], self.node[name, 1], plan_length(report.straights[name]), flows.get(name), name not in flows) for name in sorted(free)]
        self.free = free
        run = list(range(len(roots)))
        for pipe in self.pipes:
            one, two = run[pipe.start], run[pipe.end]
            run = [min(one, two) if item in (one, two) else item for item in run]
        order = {item: index for index, item in enumerate(sorted(set(run)))}
        self.run_of = [order[item] for item in run]

    # -- heights

    def _extra(self, pipe: _Pipe) -> float:
        """By how much the pipe has to drop more than it was drawn, to have its least fall."""
        if pipe.vent or pipe.flow is None:
            return 0.0
        return max(0.0, (self._needed(pipe) - fall_of(self.report.straights[pipe.name], pipe.flow)) * pipe.length)

    def _needed(self, pipe: _Pipe, reserve: float = RESERVE) -> float:
        """The least fall with its reserve, or the drawn one where that is enough: it was chosen for a reason."""
        line = self.report.straights[pipe.name]
        needed, drawn = least_fall(self.report.settings, line.width_m), fall_of(line, pipe.flow is not False)
        return drawn if drawn >= needed - LEVEL else max(needed, min((1 + reserve) * needed, self.policy.steepest))

    def _set_values(self) -> None:
        """Every node can take the steps from its line of least fall, and the same steps from where it was drawn."""
        steps = np.arange(-round(self.policy.farthest_m / self.policy.step_m), round(self.policy.farthest_m / self.policy.step_m) + 1) * self.policy.step_m
        count = len(self.run_of)
        above, branch = [0.0] * count, list(range(count))
        edges = [(pipe.end if pipe.flow is not False else pipe.start, pipe.start if pipe.flow is not False else pipe.end, self._extra(pipe), pipe.flow is None) for pipe in self.pipes if not pipe.vent]
        for low, high, *_ in edges:
            one, two = branch[low], branch[high]
            branch = [one if item == two else item for item in branch]
        for _ in range(count):  # the longest way to the outlet counts
            changed = False
            for low, high, extra, both in edges:
                if above[high] < above[low] + extra - 1e-9:
                    above[high], changed = above[low] + extra, True
                if both and above[low] < above[high] - 1e-9:
                    above[low], changed = above[high], True
            if not changed:
                break
        top = np.zeros(count)
        np.maximum.at(top, branch, above)
        shift = {node: above[node] - top[branch[node]] for edge in edges for node in edge[:2]}
        waiting = [(pipe.start, pipe.end) for pipe in self.pipes if pipe.vent]
        while following := {to: shift[near] for one, two in waiting for near, to in ((one, two), (two, one)) if near in shift and to not in shift}:
            shift |= following  # vents go along with the drain that they start from
        self.values = np.stack([np.concatenate([steps + shift.get(node, 0.0), steps]) for node in range(count)]) if count else np.zeros((0, 2 * len(steps)))
        self.still = np.full(count, len(steps) + len(steps) // 2)

    # -- costs

    def _pair(self, one: int, two: int, cost: np.ndarray, *, known: bool = False) -> None:
        for alone, pairs in ((self.alone, self.pairs), *([(self.known_alone, self.known_pairs)] if known else [])):
            _add(alone, pairs, one, two, cost)

    def _rules(self) -> None:
        for node in self.fixed:
            self.alone[node, np.abs(self.values[node]) > 1e-9] = IMPOSSIBLE
        sizes = np.bincount(self.run_of)
        self.standing: dict[str, set[int]] = defaultdict(set)  # footings below upright pipes, with the runs of these pipes
        self.alone += MOVE_PRICE * np.abs(self.values) / sizes[self.run_of][:, None]
        self.lengths = np.zeros(len(sizes))  # of the drains that have to have a fall
        for pipe in self.pipes:
            self.lengths[self.run_of[pipe.start]] += pipe.length * (not pipe.vent)
        for name in self.uprights:
            (bottom, _), (top, _) = sorted((((name, side), float(self.joints.point((name, side))[2])) for side in (0, 1)), key=lambda item: item[1])
            low, high = self.node[bottom], self.node[top]
            change = self.values[high][:, None] - self.values[low][None]
            length = float(abs(np.subtract(self.report.straights[name].end, self.report.straights[name].start)[2]))
            self._pair(high, low, IMPOSSIBLE * ((change < -1e-9) & (length + change < self.policy.shortest_upright_m - 1e-9)))
            for node, on_top in ((high, True), (low, False)):
                box = beyond(self.report, name, on_top, 2 * self.policy.farthest_m, self.policy.clearance_m)
                others = [other for other in self._in_box(*box) if other not in self.moving and other not in self.joints.of(name)]
                through = {other for other in others if self._reaches_into(name, on_top, other)}
                self.touching |= {frozenset((name, other)) for other in through}
                others = [other for other in others if other not in through]
                if not on_top:
                    for other in others:
                        if self.report.elements[other][0] == "IfcFooting" and np.isfinite(room_beyond(self.report, name, False, [other], self.policy.clearance_m)):
                            self.standing[other].add(self.run_of[node])
                growth = self.values[node] if on_top else -self.values[node]
                self.alone[node] += NEW_CLASH * ((growth > 1e-9) & (growth > room_beyond(self.report, name, on_top, others, self.policy.clearance_m) + 1e-9))

    def _reaches_into(self, upright: str, on_top: bool, slab: str) -> bool:
        """Whether an upright pipe, or what is joined to this end of it, ends in the slab as drawn, so that it can go on through it."""
        if not self.report.elements[slab][0].startswith("IfcSlab"):
            return False
        end = max((0, 1), key=lambda side: (self.joints.point((upright, side))[2] > self.joints.point((upright, 1 - side))[2]) == on_top)
        mesh = self.report.elements[upright][2]
        layers = np.array(_heights_over(_hull(mesh.reshape(-1, 3)[:, :2]), self.report.elements[slab][2])).reshape(-1, 2)
        if not len(layers):
            return False
        ends = [self.report.elements[name][2][..., 2] for name in (upright, *(other for other in self.joints.of(upright) if self.joints.end_at(upright, other) == end))]
        return bool(max(item.max() for item in ends) > layers.min() + 1e-6 if on_top else min(item.min() for item in ends) < layers.max() - 1e-6)

    def _ways(self, pipe: _Pipe) -> list[_Way]:
        """What the forms of a pipe cost by the heights of its start and its end, without anything in the way."""
        line, start, end = self.report.straights[pipe.name], self.values[pipe.start][:, None], self.values[pipe.end][None]
        down = -1 if pipe.flow is not False else 1  # the sign of a slope that falls with the flow
        drawn = (line.end[2] - line.start[2]) / pipe.length
        slope = drawn + (end - start) / pipe.length
        steepest = max(self.policy.steepest, abs(drawn)) + 1e-9
        too_far = np.abs(slope - drawn) > self.policy.most_turn + 1e-9
        if pipe.flow is None and not pipe.vent:
            return [_Way(None, drawn, IMPOSSIBLE * (np.abs(slope - drawn) > 1e-9))]
        if pipe.vent:
            keep = drawn
            cost = IMPOSSIBLE * (np.abs(slope) > steepest) + 0.01 * (np.abs(slope - drawn) > 1e-9)
        else:
            keep, fall = down * self._needed(pipe), down * slope
            price = FLAT_PRICE * pipe.length / self.lengths[self.run_of[pipe.start]]
            cost = np.where(fall >= down * drawn - 1e-9, price, IMPOSSIBLE)
            cost = np.where(fall >= self._needed(pipe, 0.0) - 1e-9, 0.1 * price, cost)  # enough, without the reserve
            cost = np.where(fall >= abs(keep) - 1e-9, 0.1 * price * np.clip(fall - abs(keep), 0, None) / self.policy.steepest, cost)
            cost = np.where(fall > steepest, IMPOSSIBLE, cost)
        rise = end - start - (keep - drawn) * pipe.length
        cost = np.where(too_far, IMPOSSIBLE, cost)
        sharp = fitting_drop(rise, line.width_m, keep, pipe.length)[2]
        fits = (abs(keep - drawn) <= self.policy.most_turn + 1e-9) & (np.abs(rise) > 1e-6 if pipe.vent else down * rise > 1e-6) & (sharp < len(BENDS))
        ways = [_Way(None, keep, cost)]
        if fits.any():
            ways += [_Way(place, keep, np.where(fits, DROP_PRICE + SHARP_PRICE * sharp + MOVE_PRICE * np.abs(rise), IMPOSSIBLE)) for place in DROP_PLACES]
        return ways

    def _best(self, name: str) -> np.ndarray:
        return np.min([way.cost for way in self.ways[name]], axis=0)

    def _reach_of(self, cell: _Cell, way: _Way | None) -> tuple[np.ndarray, np.ndarray]:
        """The lowest and the highest shift within a cell, by the heights of the nodes."""
        if way is None:
            return self.values[cell.one], self.values[cell.one]
        start, end = self.values[cell.one][:, None], self.values[cell.two][None]
        if way.place is None:
            shifts = (1 - cell.share) * start + cell.share * end
            return shifts, shifts
        line = self.report.straights[cell.part]
        length, middle = plan_length(line), (cell.low_m + cell.high_m) / 2
        turn = way.slope - (line.end[2] - line.start[2]) / length
        before, behind = start + turn * middle, end - turn * (length - middle)
        size = fitting_drop(end - start - turn * length, line.width_m, way.slope, length)[0]
        first = _drop_start(way.place, length, size)
        low = np.where(cell.high_m <= first, before, behind)
        high = np.where(cell.low_m >= first + size, behind, before)
        return np.minimum(low, high), np.maximum(low, high)

    def _in_box(self, low: np.ndarray, high: np.ndarray) -> list[str]:
        return list(map(str, self.names[self.contacts.boxes.touching(low, high)]))

    def _cells(self) -> list[_Cell]:
        cells = []
        for name in sorted(self.moving - set(self.uprights)):
            mesh = self.report.elements[name][2]
            if name not in self.free:
                cells.append(_Cell(name, self.node[name, 0], self.node[name, 0], 0.0, 0.0, 0.0, mesh))
                continue
            line = self.report.straights[name]
            length = float(np.linalg.norm(np.subtract(line.end, line.start)))
            bounds, plan = np.linspace(0, length, max(1, round(length / CELL_M)) + 1), plan_length(line) / length
            cells += [_Cell(name, self.node[name, 0], self.node[name, 1], plan * low, plan * high, (low + high) / 2 / length, between(mesh, line, low, high)) for low, high in zip(bounds, bounds[1:])]
        return cells

    def _table(self, blocked: Blocked, low: np.ndarray, high: np.ndarray, known: bool) -> np.ndarray:
        """What it costs when a cell lies between two shifts."""
        cost = np.zeros(np.broadcast(low, high).shape)
        for start, end, price in blocked:
            cost = np.maximum(cost, price * ((high > start + 1e-6) & (low < end - 1e-6)))
        return cost if known else np.where((np.abs(low) < 1e-9) & (np.abs(high) < 1e-9), 0, cost)

    def _measure(self) -> None:
        self.cells = self._cells()
        self.reach = float(np.abs(self.values).max(initial=0)) + self.policy.clearance_m
        by_part: dict[str, list[_Cell]] = defaultdict(list)
        for cell in self.cells:
            by_part[cell.part].append(cell)
        tasks: list[tuple[_Cell, list[tuple[str, _Cell | None]]]] = []
        for cell in self.cells:
            low, high = cell.mesh.min(axis=(0, 1)) - self.policy.clearance_m, cell.mesh.max(axis=(0, 1)) + self.policy.clearance_m
            others: list[tuple[str, _Cell | None]] = []
            low[2], high[2] = low[2] - self.reach, high[2] + self.reach
            for other in self._in_box(low, high):
                if other == cell.part or other in self.joints.of(cell.part) or other in self.unsure[cell.part]:
                    continue
                if other not in by_part:
                    others.append((other, None))
                elif other > cell.part:
                    others += [(other, item) for item in by_part[other] if (item.mesh.min(axis=(0, 1)) < high).all() and (item.mesh.max(axis=(0, 1)) > low).all()]
            if others:
                tasks.append((cell, others))
        known = lambda cell, other: frozenset((cell.part, other)) in self.known
        work = [(cell.mesh, [(self.report.elements[other][0], self.report.elements[other][2] if item is None else item.mesh, known(cell, other)) for other, item in others], self.policy) for cell, others in tasks]
        if self.jobs == 1 or len(work) < 50:
            results = [_blocked(*item) for item in work]
        else:
            with Pool(self.jobs) as pool:
                results = pool.starmap(_blocked, work, chunksize=8)
        against: dict[Pair, list[tuple[_Cell, Blocked]]] = defaultdict(list)
        overlapping: set[Pair] = set()
        for (cell, others), found in zip(tasks, results):
            for (other, item), (blocked, overlaps) in zip(others, found):
                if blocked and item is None:
                    against[cell.part, other].append((cell, blocked))
                    if overlaps:
                        overlapping.add((cell.part, other))
                elif blocked and item is not None:
                    self._meet(cell, item, blocked)
        self.static: dict[str, list[tuple[str, list[tuple[_Cell, Blocked]]]]] = defaultdict(list)
        for (part, other), items in against.items():
            clash = frozenset((part, other)) in self.known
            if not clash and (part, other) in overlapping and self._cuts(part, other):
                continue  # it goes through this already, which is no clash
            self.static[part].append((other, items))
            cost_of = lambda way: np.max([self._table(blocked, *self._reach_of(cell, way), clash) for cell, blocked in items], axis=0)
            for way in self.ways.get(part, ()):
                cost = cost_of(way)
                way.cost += cost
                way.known = way.known + clash * cost
            if part not in self.ways:
                cost, node = cost_of(None), items[0][0].one
                self.alone[node] += cost
                self.known_alone[node] += clash * cost

    def _cuts(self, one: str, two: str) -> bool:
        return bool(surface_clashes({one: self.report.elements[one][2]}, {two: self.report.elements[two][2]}, self.report.straights))

    def _meet(self, cell: _Cell, other: _Cell, blocked: Blocked) -> None:
        """Two pipes that can both move: what counts is how far they move towards each other."""
        own, node = (item.one if item.share < 0.5 else item.two for item in (cell, other))
        if own != node:
            apart = self.values[own][:, None] - self.values[node][None]
            known = frozenset((cell.part, other.part)) in self.known
            self._pair(own, node, self._table(blocked, apart, apart, known), known=known)

    def _with_dear_clashes(self, price: float) -> tuple[np.ndarray, dict[tuple[int, int], np.ndarray]]:
        """All costs, if each of the clashes to solve cost this much."""
        alone, pairs = self.alone + (price - 1) * self.known_alone, dict(self.pairs)
        for key, cost in self.known_pairs.items():
            pairs[key] = pairs[key] + (price - 1) * cost
        for pipe in self.pipes:
            ways = self.ways[pipe.name]
            if any(np.any(way.known) for way in ways):
                _add(alone, pairs, pipe.start, pipe.end, np.min([way.cost + (price - 1) * way.known for way in ways], axis=0) - self._best(pipe.name))
        return alone, pairs

    # -- search

    def choose(self, before: np.ndarray | None = None) -> np.ndarray:
        if before is not None:
            return improve(self.alone, self.pairs, before)
        chosen = lowest(self.alone, self.pairs, self.run_of, self.still, impossible=IMPOSSIBLE)
        if self.known_alone.any() or any(np.any(way.known) for ways in self.ways.values() for way in ways):
            # A large branch gets clear only as a whole.  With dear clashes the search goes all the way, and then it takes back what was not worth it.
            clear = improve(self.alone, self.pairs, lowest(*self._with_dear_clashes(DEAR), self.run_of, self.still, impossible=IMPOSSIBLE))
            chosen = self._better_runs(chosen, clear)
        return retry(self.alone, self.pairs, chosen)

    def _better_runs(self, chosen: np.ndarray, other: np.ndarray) -> np.ndarray:
        """Take over every run that costs less in the other choice."""
        cost, run_of = total_cost(self.alone, self.pairs, chosen), np.array(self.run_of)
        for run in np.unique(run_of[chosen != other]):
            mixed = np.where(run_of == run, other, chosen)
            if (now := total_cost(self.alone, self.pairs, mixed)) < cost - 1e-9:
                chosen, cost = mixed, now
        return chosen

    def height(self, node: int, chosen: np.ndarray) -> float:
        return round(float(self.values[node, chosen[node]]), 5) + 0.0

    def heights(self, chosen: np.ndarray) -> tuple[Heights, dict[str, Drop]]:
        ends = {name: tuple(self.height(self.node[end], chosen) for end in ((name, 0), (name, 1) if name in self.joints.pipes else (name, 0))) for name in sorted(self.moving)}
        drops = {}
        for pipe in self.pipes:
            way = min(self.ways[pipe.name], key=lambda way: way.cost[chosen[pipe.start], chosen[pipe.end]])
            if way.place is not None:
                line, (start, end) = self.report.straights[pipe.name], ends[pipe.name]
                rise = end - start - (way.slope * pipe.length - (line.end[2] - line.start[2]))
                length, angle, _ = fitting_drop(np.array(rise), line.width_m, way.slope, pipe.length)
                drops[pipe.name] = Drop(round(float(_drop_start(way.place, pipe.length, length)), 6), round(float(length), 6), float(angle), round(rise, 6), round(way.slope, 7))
        return {name: item for name, item in ends.items() if any(item) or name in drops}, drops

    def forbid(self, part: str, chosen: np.ndarray, *, everything: bool = False) -> None:
        """Do not use the present heights of a part again, nor those next to them; or none but the drawn ones for its whole run."""
        nodes = [self.node[end] for end in ((part, 0), (part, 1)) if end in self.node]
        near = {node: np.abs(self.values[node] - self.values[node, chosen[node]]) < 0.6 * self.policy.step_m for node in nodes}
        still = {node: np.abs(self.values[node]) < 1e-9 for node in nodes}
        if everything:
            for node, run in enumerate(self.run_of):
                if run in {self.run_of[item] for item in nodes}:
                    self.alone[node] += NEW_CLASH * (np.abs(self.values[node]) > 1e-9)
        elif part in self.ways:
            one, two = nodes
            before = self._best(part)
            way = min(self.ways[part], key=lambda way: way.cost[chosen[one], chosen[two]])
            way.cost += NEW_CLASH * (near[one][:, None] & near[two][None] & ~(still[one][:, None] & still[two][None]))
            self._pair(one, two, self._best(part) - before)
        else:
            one, two = nodes[0], nodes[-1]
            self._pair(one, two, NEW_CLASH * (near[one][:, None] & near[two][None] & ~(still[one][:, None] & still[two][None])))

    def reason(self, pair: Pair) -> tuple[str, tuple[str, ...]]:
        part, other = pair if pair[0] in self.static else pair[::-1]
        if part not in self.static:
            part = next((name for name in pair if name in self.moving), pair[0])
            return "UPRIGHT" if part in self.uprights else "HELD", ()
        cells = [cell for name, items in self.static[part] if name == other for cell, _ in items]
        if all(node in self.fixed for cell in cells for node in (cell.one, cell.two)):
            return "HELD", ()
        shifts = np.unique(np.concatenate([self.values[node] for cell in cells for node in (cell.one, cell.two)] or [np.zeros(1)]))
        costs = {name: sum((self._table(blocked, shifts, shifts, frozenset((part, name)) in self.known) for _, blocked in items), np.zeros(len(shifts))) for name, items in self.static[part]}
        total = sum(costs.values())
        if (total < 0.9).any():
            return "RISER_ON_FOOTING" if self.run_of[cells[0].one] in self.standing.get(other, ()) else "NO_ROOM_FOR_FALL", ()
        if (total - sum((cost for name, cost in costs.items() if self.report.elements[name][0] == "IfcCovering"), np.zeros(len(shifts))) < 0.9).any():
            return "NEEDS_LOWER_CEILING", ()
        in_way = sorted(costs, key=lambda name: (-int((costs[name] >= 1).sum()), name))
        return "NO_FREE_HEIGHT", tuple(name for name in in_way[:2] if (costs[name] >= 1).any())


def follow_drains(report: Report, heights: Mapping[str, tuple[float, float]], drops: Mapping[str, Drop]) -> Meshes:
    """The new shape of every part that moves.  A pipe with a drop has two pieces and the bends between them."""
    return {name: dropped_mesh(report.elements[name][2], report.straights[name], ends, drops[name]) if name in drops else
            [moved_mesh(report.elements[name][2], report.straights.get(name), ends)] for name, ends in heights.items()}


def move_drains(report: Report, clashes: Collection[Pair], policy: DrainPolicy = DrainPolicy(), *, held: Collection[str] = (), jobs: int = 4, rounds: int = 25) -> DrainMoves:
    """Move drains so that the given clashes go, every pipe gets its fall where there is room, and no new clash comes."""
    search = _Search(report, clashes, policy, held, jobs)
    if not len(search.values):
        return DrainMoves({}, {}, {}, {pair: search.reason(pair) for pair in clashes})
    chosen = search.choose()
    for number in range(rounds + 1):
        heights, drops = search.heights(chosen)
        meshes = follow_drains(report, heights, drops)
        wrong = {pair for pair in new_clashes(report, meshes, jobs=jobs) if frozenset(pair) not in search.touching}
        if not wrong:
            break
        for name in sorted({name for pair in wrong for name in pair if name in meshes}):
            search.forbid(name, chosen, everything=number >= rounds - 5)
        chosen = search.choose(chosen)
    else:
        heights, drops, meshes = {}, {}, {}
    return DrainMoves(heights, drops, meshes, {pair: search.reason(pair) for pair in sorted(_still_there(report, clashes, meshes))})
