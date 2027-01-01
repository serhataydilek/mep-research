"""The cheapest pipe route on a grid, worked out exactly.

For every grid node and every direction the cost of the best way to the goal is calculated, layer by layer with
array operations.  One round adds one straight piece to all routes, so there are about as many rounds as the best
route has pieces.  After that the route is read off from the start.  The cost is metres, more for metres inside a
wall, plus a fixed cost for every bend.  A pipe may not turn inside a wall, and between two bends it needs a
minimum straight length.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

Node = tuple[int, ...]
EPSILON = 1e-6
SAME_M = 1e-4  # costs are this close together when only rounding differs


@dataclass(frozen=True)
class Costs:
    bend_m: float
    in_wall: float  # a metre inside a wall counts like so many metres
    leg_m: float  # shortest straight piece between two bends


class _Direction:
    """Steps along one axis in one direction.  Its arrays are laid out with this axis first."""

    def __init__(self, axis: int, sign: int, line: np.ndarray, weight: np.ndarray, leg_m: float) -> None:
        self.axis, self.sign, self.weight, self.count = axis, sign, weight, len(line)
        at = line if sign > 0 else -line[::-1]
        after = np.maximum(np.searchsorted(at, at + leg_m - EPSILON), np.arange(len(at)) + 1)  # the first node where the pipe may turn again
        self.after = after if sign > 0 else len(at) - 1 - after[::-1]
        self.length = np.abs(np.diff(line)).astype(np.float32)
        self.order = range(len(line) - 1, -1, -1) if sign > 0 else range(len(line))  # layers from the far end back
        self.legs: dict[int, np.ndarray] = {}
        for n in self.order:
            if 0 <= self.after[n] < len(line):
                self.legs[n] = sum((self.step(k) for k in range(n, int(self.after[n]), sign)), np.float32(0))

    def step(self, n: int) -> np.ndarray:
        """What it costs to go from layer n to the next one."""
        return self.length[min(n, n + self.sign)] * self.weight[n + self.sign]

    def straight_on(self, stop: np.ndarray, out: np.ndarray) -> np.ndarray:
        """The cheapest cost from every node when the pipe goes straight on, possibly not at all, and then pays ``stop``."""
        first, *rest = self.order
        out[first] = stop[first]
        room = np.empty(out.shape[1:], dtype=np.float32)
        for n in rest:
            np.multiply(self.weight[n + self.sign], self.length[min(n, n + self.sign)], out=room)
            np.add(room, out[n + self.sign], out=room)
            np.minimum(room, stop[n], out=out[n])
        return out

    def after_turn(self, going: np.ndarray, out: np.ndarray) -> np.ndarray:
        """The cheapest cost from every node when the pipe has just turned into this direction."""
        for n in self.order:
            if n in self.legs:
                np.add(going[self.after[n]], self.legs[n], out=out[n])
            else:
                out[n] = np.inf
        return out

    def turned(self, node: Node) -> Node:
        return (node[self.axis], *node[:self.axis], *node[self.axis + 1:])

    def ahead(self, node: Node) -> tuple[list[Node], np.ndarray]:
        """The nodes straight ahead and what it costs to get there."""
        first, *aside = self.turned(node)
        layers = range(first + self.sign, self.count if self.sign > 0 else -1, self.sign)
        nodes = [(*node[:self.axis], n, *node[self.axis + 1:]) for n in layers]
        return nodes, np.cumsum([self.length[min(n, n - self.sign)] * float(self.weight[(n, *aside)]) for n in layers])


def cheapest_route(axes: Sequence[np.ndarray], blocked: np.ndarray, wall: np.ndarray, start: Node, goal: Node, first_axis: Sequence[float], last_axis: Sequence[float], costs: Costs) -> tuple[list[Node], float] | None:
    """The corners of the cheapest route from start to goal with its cost, or None if there is no route on this grid.

    The pipe comes to the start along ``first_axis`` and leaves the goal against ``last_axis``, in both cases after a straight piece
    that is long enough.  Where it has to turn there, that is a bend as well.  It may not go back on itself.
    """
    if blocked[start] or blocked[goal] or wall[start] or wall[goal]:
        return None
    if start == goal:
        return [start], 0.0
    weight = np.where(blocked, np.inf, np.where(wall, costs.in_wall, 1.0)).astype(np.float32)
    layout = {axis: np.ascontiguousarray(np.moveaxis(weight, axis, 0)) for axis, line in enumerate(axes) if len(line) > 1}
    walls = {axis: np.moveaxis(wall, axis, 0) for axis in layout} if wall.any() else {}
    ways = []
    for axis, item in layout.items():
        for sign in (1, -1):
            if last_axis[axis] * sign > 0.5:  # the pipe may not run through the goal into what is joined there
                item = item.copy()
                item[(goal[axis], *goal[:axis], *goal[axis + 1:])] = np.inf
            ways.append(_Direction(axis, sign, axes[axis], item, costs.leg_m))
            item = layout[axis]
    numbers = range(len(ways))
    along = lambda n, axis: float(axis[ways[n].axis]) * ways[n].sign
    at_goal = [np.inf if along(n, last_axis) > 0.5 else 0.0 if along(n, last_axis) < EPSILON - 1 else costs.bend_m for n in numbers]
    short_in = {}  # without a bend at the goal the last piece may be short
    for n in numbers:
        if at_goal[n] == 0:
            way, (layer, *aside) = ways[n], ways[n].turned(goal)
            back, reached = range(layer - way.sign, -1 if way.sign > 0 else way.count, -way.sign), 0.0
            values = np.array([reached := reached + float(way.step(k)[tuple(aside)]) for k in back], dtype=np.float32)
            short_in[n] = (list(back), *aside), values
    empty = lambda n: np.full(ways[n].weight.shape, np.inf, dtype=np.float32)
    going, fresh, spare = ([empty(n) for n in numbers] for _ in range(3))
    for n in numbers:
        stop = empty(n)
        stop[ways[n].turned(goal)] = at_goal[n]
        ways[n].straight_on(stop, going[n])
    turn = {axis: np.full(item.shape, np.inf, dtype=np.float32) for axis, item in layout.items()}
    distance, rounds = sum(abs(line[a] - line[b]) for line, a, b in zip(axes, start, goal)), 0

    def first_cost(n: int) -> float:
        if along(n, first_axis) < -0.5:
            return np.inf
        if along(n, first_axis) > 1 - EPSILON:
            nodes, reached = ways[n].ahead(start)
            return float(going[n][ways[n].turned(nodes[0])] + reached[0]) if nodes else np.inf
        return costs.bend_m + float(fresh[n][ways[n].turned(start)])

    while True:
        rounds += 1
        for n in numbers:
            ways[n].after_turn(going[n], fresh[n])
            if n in short_in:
                place, values = short_in[n]
                fresh[n][place] = np.minimum(fresh[n][place], values)
        lowest = {axis: np.moveaxis(np.minimum(*(fresh[n] for n in numbers if ways[n].axis == axis)), 0, axis) for axis in layout}
        for axis, out in turn.items():
            first, *others = [np.moveaxis(item, axis, 0) for other, item in lowest.items() if other != axis] or [empty(0)[:0]]
            if first.size:
                np.add(np.minimum(first, others[0]) if others else first, costs.bend_m, out=out, casting="same_kind")
            if walls:
                out[walls[axis]] = np.inf
        changed = False
        for n in numbers:
            way, place = ways[n], ways[n].turned(goal)
            stop = turn[way.axis]
            kept, stop[place] = stop[place], min(stop[place], at_goal[n])
            way.straight_on(stop, spare[n])
            stop[place] = kept
            changed = changed or bool((spare[n] < going[n] - SAME_M / 10).any())
        going, spare = spare, going
        if not changed or min(map(first_cost, numbers)) <= distance + costs.bend_m * rounds + SAME_M:
            break  # a route with more pieces has more bends than that

    n = min(numbers, key=first_cost)
    if not np.isfinite(cost := first_cost(n)):
        return None
    path, turning = [start], along(n, first_axis) <= 1 - EPSILON
    while True:
        way, here = ways[n], path[-1]
        nodes, reached = way.ahead(here)
        least = way.sign * (int(way.after[here[way.axis]]) - here[way.axis]) if turning else 1
        stop = [at_goal[n] if node == goal and (number >= least or at_goal[n] == 0) else float(turn[way.axis][way.turned(node)]) if number >= least else np.inf for number, node in enumerate(nodes, 1)]
        total = reached + stop
        best = int(np.flatnonzero(total <= total.min() + SAME_M)[-1 if len(path) == 1 else 0])  # of equal routes the one that goes straight on first
        path.append(nodes[best])
        if nodes[best] == goal and stop[best] == at_goal[n]:
            return path, cost
        n = min((m for m in numbers if ways[m].axis != way.axis), key=lambda m: fresh[m][ways[m].turned(path[-1])])
        turning = True
