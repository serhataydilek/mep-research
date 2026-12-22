"""NCR-TREE: negotiated-congestion routing of trunk-and-branch system networks.

Every system is one net: a tree joining all its terminals to a single root.  Nets
may overlap at first.  Cells wanted by several systems then become steadily more
expensive (PathFinder-style present and history costs) and each conflicting net is
ripped up as a whole and rerouted, until no system occupies another's clearance
envelope or the iteration limit is reached.

The search works on voxel centrelines with one nominal size per system.  It does not
size shared trunks, model fittings, or certify its own output; use
``src.layout_validation`` for an independent check.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from heapq import heappop, heappush
import json
from math import ceil, floor
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

from .clearance_policy import LEGACY_INTER_SYSTEM_CLEARANCE_M
from .route_geometry import nominal_half_extents
from .voxel import FREE, GridSpec, OccupancyGrid

Cell = tuple[int, int, int]
METHOD_ID = "NCR-TREE"
TOLERANCE = 1e-9
_NO_DIRECTION = 6
_STATES = 7  # six incoming directions plus "no direction yet"


@dataclass(frozen=True)
class NegotiationConfig:
    max_iterations: int
    bend_cost: float
    trunk_reuse_cost: float
    parallel_run_cost: float
    initial_pressure: float
    pressure_growth: float

    def __post_init__(self) -> None:
        if isinstance(self.max_iterations, bool) or not isinstance(self.max_iterations, int) or self.max_iterations < 1:
            raise ValueError("max_iterations must be a positive integer.")
        if min(self.bend_cost, self.parallel_run_cost) < 0 or self.initial_pressure <= 0:
            raise ValueError("Negotiation costs must be non-negative and initial_pressure positive.")
        if not 0 <= self.trunk_reuse_cost <= 1 or self.pressure_growth <= 1:
            raise ValueError("trunk_reuse_cost must be in [0, 1] and pressure_growth above 1.")


@dataclass(frozen=True)
class SystemNet:
    """One system's demand.  Paths run from each terminal to ``root``."""

    system: str
    root: Cell
    terminals: Mapping[str, Cell]
    downward_only: bool = False


@dataclass(frozen=True)
class NegotiationResult:
    """The layout of the iteration with the fewest unrouted terminals, then conflicts."""

    paths: dict[tuple[str, str], tuple[Cell, ...] | None]
    converged: bool
    conflict_cells: int
    conflict_cells_by_iteration: tuple[int, ...]


def load_negotiation_config(path: Path) -> NegotiationConfig:
    data = json.loads(path.read_text(encoding="utf-8"))
    names = {item.name for item in fields(NegotiationConfig)}
    if not isinstance(data, dict) or data.pop("method_id", None) != METHOD_ID or set(data) != names:
        raise ValueError(f"Negotiation config must define {METHOD_ID} and exactly: {sorted(names)}.")
    return NegotiationConfig(**data)


def _box(cells: tuple[Cell, Cell], planar: int, vertical: int) -> tuple[slice, slice, slice]:
    """(z, y, x) slices covering two cells and everything between, grown by a radius."""
    first, last = cells
    radius = (planar, planar, vertical)
    low = [max(0, min(first[axis], last[axis]) - radius[axis]) for axis in range(3)]
    high = [max(first[axis], last[axis]) + radius[axis] + 1 for axis in range(3)]
    return tuple(slice(low[axis], high[axis]) for axis in (2, 1, 0))


def _straight_runs(path: Sequence[Cell]) -> Iterable[tuple[Cell, Cell]]:
    start = 0
    for index in range(1, len(path)):
        last = index == len(path) - 1
        if last or any(path[index + 1][a] - path[index][a] != path[index][a] - path[index - 1][a] for a in range(3)):
            yield path[start], path[index]
            start = index
    if len(path) == 1:
        yield path[0], path[0]


def _tree_distance(tree: Mapping[Cell, float], shape: tuple[int, int, int]) -> np.ndarray:
    """Obstacle-free cost to join the tree and follow it to its root (exact L1 transform)."""
    distance = np.full(shape, np.inf)
    for (i, j, k), cost in tree.items():
        distance[k, j, i] = cost
    for axis in range(3):
        view = np.moveaxis(distance, axis, 0)
        for index in range(1, len(view)):
            np.minimum(view[index], view[index - 1] + 1, out=view[index])
        for index in range(len(view) - 2, -1, -1):
            np.minimum(view[index], view[index + 1] + 1, out=view[index])
    return distance


@dataclass
class _Workspace:
    """Per-system search arrays with a blocked border, so moves need no bounds check."""

    spec: GridSpec
    grid: OccupancyGrid
    blocked: bytes = field(init=False)
    best: list[float] = field(init=False)

    def __post_init__(self) -> None:
        cells = np.frombuffer(bytes(self.grid.cells), dtype=np.uint8).reshape(self.shape) != FREE
        self.blocked = np.pad(cells, 1, constant_values=True).tobytes()
        self.best = [np.inf] * (len(self.blocked) * _STATES)

    @property
    def shape(self) -> tuple[int, int, int]:
        return self.spec.nz, self.spec.ny, self.spec.nx

    def index(self, cell: Cell) -> int:
        return ((cell[2] + 1) * (self.spec.ny + 2) + cell[1] + 1) * (self.spec.nx + 2) + cell[0] + 1

    def cell(self, index: int) -> Cell:
        rest, i = divmod(index, self.spec.nx + 2)
        k, j = divmod(rest, self.spec.ny + 2)
        return i - 1, j - 1, k - 1

    def search(
        self, start: Cell, tree: Mapping[Cell, float], penalty: np.ndarray, bend_cost: float, downward_only: bool
    ) -> list[Cell] | None:
        """Cheapest path from ``start`` to any tree cell; every step costs 1 + penalty."""
        row, layer = self.spec.nx + 2, (self.spec.nx + 2) * (self.spec.ny + 2)
        moves = [(1, 0), (-1, 1), (row, 2), (-row, 3), (-layer, 4)] + ([] if downward_only else [(layer, 5)])
        # Memoryviews return plain floats without copying the whole grid into a list.
        heuristic = memoryview(np.pad(_tree_distance(tree, self.shape), 1, constant_values=np.inf).ravel())
        extra = memoryview(np.pad(penalty, 1).ravel())
        goals = {self.index(cell): cost for cell, cost in tree.items()}
        blocked, best = self.blocked, self.best
        origin = self.index(start) * _STATES + _NO_DIRECTION
        if blocked[origin // _STATES]:
            return None
        parent: dict[int, int] = {}
        best[origin] = 0.0
        queue = [(heuristic[origin // _STATES], 0.0, origin)]
        found, found_cost = None, np.inf
        while queue:
            estimate, negative_cost, state = heappop(queue)
            if estimate >= found_cost:
                break
            cost = -negative_cost
            if best[state] < cost - TOLERANCE:
                continue
            index, direction = divmod(state, _STATES)
            if index in goals:
                if cost + goals[index] < found_cost:
                    found, found_cost = state, cost + goals[index]
                continue
            for offset, move in moves:
                target = index + offset
                if blocked[target]:
                    continue
                reached = cost + 1 + extra[target]
                if direction != move and direction != _NO_DIRECTION:
                    reached += bend_cost
                state_after = target * _STATES + move
                if reached < best[state_after] - TOLERANCE:
                    best[state_after] = reached
                    parent[state_after] = state
                    heappush(queue, (reached + heuristic[target], -reached, state_after))
        path = None
        if found is not None:
            states = [found]
            while states[-1] in parent:
                states.append(parent[states[-1]])
            path = [self.cell(state // _STATES) for state in reversed(states)]
        best[origin] = np.inf
        for state in parent:
            best[state] = np.inf
        return path


class _Negotiation:
    def __init__(
        self, nets: Sequence[SystemNet], grids: Mapping[str, OccupancyGrid],
        definitions: Mapping[str, dict[str, Any]], config: NegotiationConfig, clearance_m: float,
    ) -> None:
        systems = [net.system for net in nets]
        if not nets or len(set(systems)) != len(systems):
            raise ValueError("Each system must have exactly one net.")
        self.nets, self.config = list(nets), config
        self.spec = grids[systems[0]].spec
        if any(grids[system].spec != self.spec for system in systems):
            raise ValueError("All systems must share one grid specification.")
        self.workspaces = {system: _Workspace(self.spec, grids[system]) for system in systems}
        for net in nets:
            if self.workspaces[net.system].blocked[self.workspaces[net.system].index(net.root)]:
                raise ValueError(f"The {net.system} root cell is not free.")
        size = self.spec.voxel_size_m
        extents = {system: nominal_half_extents(definitions[system]) for system in systems}
        # A neighbour centreline within these index radii breaks the required clearance.
        self.reach = {
            (source, target): tuple(floor((a + b + clearance_m) / size + TOLERANCE) for a, b in zip(extents[source], extents[target]))
            for source in systems for target in systems if source != target
        }
        # Two runs of one system closer than this occupy the same space.
        self.self_reach = {system: tuple(max(0, ceil(2 * e / size - TOLERANCE) - 1) for e in extents[system]) for system in systems}
        shape = self.workspaces[systems[0]].shape
        self.claimed = {pair: np.zeros(shape, dtype=bool) for pair in self.reach}
        self.history = {system: np.zeros(shape) for system in systems}
        self.paths: dict[str, dict[str, tuple[Cell, ...] | None]] = {system: {} for system in systems}

    def _foreign_claims(self, system: str) -> np.ndarray:
        return sum((claim.astype(np.int64) for (_, target), claim in self.claimed.items() if target == system),
                   np.zeros(self.history[system].shape, dtype=np.int64))

    def _conflicts(self, system: str) -> list[Cell]:
        claims = self._foreign_claims(system)
        used = {cell for path in self.paths[system].values() if path for cell in path}
        return sorted(cell for cell in used if claims[cell[2], cell[1], cell[0]])

    def _route_net(self, net: SystemNet, pressure: float) -> None:
        claims = self._foreign_claims(net.system)
        penalty = claims * pressure + self.history[net.system] * (claims > 0)
        near = np.zeros(claims.shape, dtype=bool)
        towards_root: dict[Cell, Cell | None] = {net.root: None}
        tree = {net.root: 0.0}
        paths: dict[str, tuple[Cell, ...] | None] = {}
        farthest_first = sorted(
            net.terminals, key=lambda name: (-sum(abs(a - b) for a, b in zip(net.root, net.terminals[name])), name)
        )
        for name in farthest_first:
            branch = self.workspaces[net.system].search(
                net.terminals[name], tree, penalty + self.config.parallel_run_cost * near,
                self.config.bend_cost, net.downward_only,
            )
            if branch is None:
                paths[name] = None
                continue
            towards_root.update(zip(branch, branch[1:]))
            path = [branch[0]]
            while (following := towards_root[path[-1]]) is not None:
                path.append(following)
            paths[name] = tuple(path)
            for steps, cell in enumerate(reversed(path)):
                tree[cell] = self.config.trunk_reuse_cost * steps
            for run in _straight_runs(path):
                near[_box(run, *self.self_reach[net.system])] = True
        self.paths[net.system] = {name: paths[name] for name in net.terminals}

    def _claim(self, system: str) -> None:
        for (source, target), claim in self.claimed.items():
            if source == system:
                claim[:] = False
                for path in self.paths[system].values():
                    for run in _straight_runs(path or ()):
                        claim[_box(run, *self.reach[source, target])] = True

    def run(self) -> NegotiationResult:
        pressure, trace, best = 0.0, [], None
        for iteration in range(self.config.max_iterations):
            for net in self.nets:
                if iteration == 0 or self._conflicts(net.system):
                    self._route_net(net, pressure)
                    self._claim(net.system)
            conflicts = {net.system: self._conflicts(net.system) for net in self.nets}
            count = sum(map(len, conflicts.values()))
            trace.append(count)
            layout = {(net.system, name): path for net in self.nets for name, path in self.paths[net.system].items()}
            score = (sum(path is None for path in layout.values()), count)
            if best is None or score < best[0]:
                best = score, layout
            if count == 0:
                break
            for system, cells in conflicts.items():
                for i, j, k in cells:
                    self.history[system][k, j, i] += 1
            pressure = max(self.config.initial_pressure, pressure * self.config.pressure_growth)
        (unrouted, count), layout = best
        return NegotiationResult(layout, unrouted == 0 and count == 0, count, tuple(trace))


def negotiate_nets(
    nets: Sequence[SystemNet], grids: Mapping[str, OccupancyGrid], definitions: Mapping[str, dict[str, Any]],
    config: NegotiationConfig, *, clearance_m: float = LEGACY_INTER_SYSTEM_CLEARANCE_M,
) -> NegotiationResult:
    """Route all nets together; ``converged`` means routed with no claimed-cell conflict."""
    return _Negotiation(nets, grids, definitions, config, clearance_m).run()
