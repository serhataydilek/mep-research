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
IN_LINE_M = 2e-4  # ends that are out of line by less count as in line, as on the grid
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


def simple_routes(start: Port, goal: Port, stubs_m: tuple[float, float], leg_m: float, reach_m: float, step_m: float = 0.05,
                  most_bends: int = MOST_BENDS) -> Iterator[tuple[Point, ...]]:
    """Every route on a raster of ``step_m`` whose first and last pieces are at most ``reach_m`` long, or as long as a bend less needs."""
    a, b = np.array(start.position, float), np.array(goal.position, float)
    frame = _frame(np.array(start.axis, float), np.array(goal.axis, float))
    if frame is None:
        return
    end = [0.0 if abs(value) < IN_LINE_M else float(value) for value in frame @ (b - a)]
    arrival = frame @ np.array(goal.axis, float)
    k = int(np.argmax(np.abs(arrival)))
    sign = 1.0 if arrival[k] > 0 else -1.0
    raster = lambda first: [round(first + step_m * n, 9) for n in range(int((reach_m - first) / step_m + 1e-6) + 1)]
    firsts = sorted({*raster(stubs_m[0]), end[0]})
    found: dict[tuple[tuple[int, float], ...], float] = {}
    for s in firsts:
        for t in sorted({*raster(stubs_m[1]), (0.0 - end[k]) * sign if k else (s - end[0]) * sign}):
            if s < stubs_m[0] - SAME_M or t < stubs_m[1] - SAME_M:
                continue
            across = [end[0] - s, end[1], end[2]]
            across[k] += sign * t
            moves = [axis for axis in range(3) if abs(across[axis]) > SAME_M]
            for order in permutations(moves):
                if 1 + len(order) - (order[:1] == (0,)) - (order[-1:] == (k,)) <= most_bends:
                    route = _joined([(0, s), *((axis, across[axis]) for axis in order), (k, -sign * t)], leg_m)
                    if route and len(route) <= most_bends + 1:
                        found.setdefault(tuple((axis, round(length, 6)) for axis, length in route), sum(abs(length) for _, length in route))
    for route in sorted(found, key=lambda item: (len(item), round(found[item], 6), item)):
        points, point = [], np.zeros(3)
        for axis, length in route[:-1]:
            point[axis] += length
            points.append(tuple(map(float, a + point @ frame)))
        yield (start.position, *points, goal.position)


def _joined(moves: list[tuple[int, float]], leg_m: float) -> list[tuple[int, float]] | None:
    """The moves (axis and length) with those along one line put together, or None if the route turns back or has a piece that is too short."""
    route = moves[:1]
    for axis, length in moves[1:]:
        if axis != route[-1][0]:
            route.append((axis, length))
        elif (length > 0) != (route[-1][1] > 0):
            return None
        else:
            route[-1] = axis, route[-1][1] + length
    return None if any(abs(length) < leg_m - SAME_M for _, length in route[1:-1]) else route
