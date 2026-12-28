"""Routes with at most three bends between two ports, fewest bends first.

They leave the first port, make up to three straight moves and arrive at the second port.
All pieces are parallel to the axes of the ports, so the ports must be parallel or at a right angle.
"""

from __future__ import annotations

from itertools import permutations
from typing import Iterator, TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from .mesh_routing import Port

Point = tuple[float, float, float]
SQUARE = 1e-5  # axes that are off by less count as parallel or square
SAME_M = 1e-6
MOST_BENDS = 3


def _frame(u: np.ndarray, v: np.ndarray) -> np.ndarray | None:
    """Three axes with ``u`` first, so that ``v`` is along one of them."""
    if abs(u @ v) > 1 - SQUARE**2:
        second = np.eye(3)[np.argmin(np.abs(u))]
        # A level or upright second axis keeps the pipe parallel to the building.
        if abs(u[2]) < 1 - SQUARE:
            second = np.array((0.0, 0.0, 1.0))
        second = second - (second @ u) * u
        second /= np.linalg.norm(second)
    elif abs(u @ v) < SQUARE:
        second = v
    else:
        return None
    return np.array((u, second, np.cross(u, second)))


def simple_routes(start: Port, goal: Port, stubs_m: tuple[float, float], leg_m: float, reach_m: float, step_m: float = 0.05) -> Iterator[tuple[Point, ...]]:
    """Every route on a raster of ``step_m`` whose first and last pieces are at most ``reach_m`` long, or as long as a bend less needs."""
    a, b = np.array(start.position, float), np.array(goal.position, float)
    frame = _frame(np.array(start.axis, float), np.array(goal.axis, float))
    if frame is None:
        return
    end = [0.0 if abs(value) < SAME_M else float(value) for value in frame @ (b - a)]
    arrival = frame @ np.array(goal.axis, float)
    k = int(np.argmax(np.abs(arrival)))
    sign = 1.0 if arrival[k] > 0 else -1.0
    raster = lambda first: [round(first + step_m * n, 9) for n in range(int((reach_m - first) / step_m + 1e-6) + 1)]
    firsts = sorted({*raster(stubs_m[0]), end[0]})
    found: dict[tuple[tuple[float, ...], ...], tuple[int, float]] = {}
    for s in firsts:
        for t in sorted({*raster(stubs_m[1]), (0.0 - end[k]) * sign if k else (s - end[0]) * sign}):
            if s < stubs_m[0] - SAME_M or t < stubs_m[1] - SAME_M:
                continue
            turn = [s, 0.0, 0.0]
            last = list(end)
            last[k] += sign * t
            moves = [axis for axis in range(3) if abs(last[axis] - turn[axis]) > SAME_M]
            for order in permutations(moves):
                if 1 + len(order) - (order[:1] == (0,)) - (order[-1:] == (k,)) > MOST_BENDS:
                    continue
                points = [(0.0, 0.0, 0.0), tuple(turn)]
                for axis in order:
                    point = list(points[-1])
                    point[axis] = last[axis]
                    points.append(tuple(point))
                points.append(tuple(end))
                if (route := _joined(points, leg_m)) and len(route) <= MOST_BENDS + 2:
                    found.setdefault(route, (len(route) - 2, sum(abs(x - y) for one, two in zip(route, route[1:]) for x, y in zip(one, two))))
    for route in sorted(found, key=lambda item: (found[item][0], round(found[item][1], 6), item)):
        yield (start.position, *(tuple(map(float, a + np.array(point) @ frame)) for point in route[1:-1]), goal.position)


def _joined(points: list[tuple[float, ...]], leg_m: float) -> tuple[tuple[float, ...], ...] | None:
    """The route without points on a straight line, or None if it turns back or has a piece that is too short."""
    route: list[tuple[float, ...]] = [points[0]]
    before = None
    for point in points[1:]:
        move = [y - x for x, y in zip(route[-1], point)]
        axis = max(range(3), key=lambda n: abs(move[n]))
        if abs(move[axis]) <= SAME_M:
            continue
        way = axis, move[axis] > 0
        if before and way[0] == before[0]:
            if way != before:
                return None
            route.pop()
        route.append(point)
        before = way
    lengths = [max(abs(x - y) for x, y in zip(one, two)) for one, two in zip(route, route[1:])]
    return None if any(length < leg_m - SAME_M for length in lengths[1:-1]) else tuple(route)
