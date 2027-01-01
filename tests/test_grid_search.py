"""The exact route search against a plain search that tries every step."""

from __future__ import annotations

from heapq import heappop, heappush
import unittest

import numpy as np

from src.grid_search import Costs, cheapest_route


def plain_search(axes, blocked, wall, start, goal, first_axis, last_axis, costs):
    """The lowest cost, found node by node with the straight length as part of the state."""
    queue, seen, count = [(0.0, 0, start, None, np.inf)], set(), 0
    while queue:
        cost, _, node, came, run = heappop(queue)
        if node == goal and came != "through":
            return cost
        if (node, came, round(run, 6)) in seen:
            continue
        seen.add((node, came, round(run, 6)))
        for axis in range(3):
            for sign in (1, -1):
                place = node[axis] + sign
                if not 0 <= place < len(axes[axis]) or came == (axis, -sign) or came is None and first_axis[axis] * sign < -0.5:
                    continue
                after = (*node[:axis], place, *node[axis + 1:])
                turning = came != (axis, sign) if came else first_axis[axis] * sign < 0.5
                if blocked[after] or turning and (wall[node] or run < costs.leg_m - 1e-6):
                    continue
                length = abs(axes[axis][place] - axes[axis][node[axis]])
                straight, total = length + (0 if turning else run), cost + length * (costs.in_wall if wall[after] else 1) + costs.bend_m * turning
                if after == goal:
                    if last_axis[axis] * sign > 0.5:
                        continue
                    if last_axis[axis] * sign > -0.5:
                        if straight < costs.leg_m - 1e-6:
                            continue
                        total += costs.bend_m
                count += 1
                heappush(queue, (total, count, after, (axis, sign), min(straight, 9.0)))
    return None


def cost_of(path, axes, wall, first_axis, last_axis, costs):
    """Measure a route and hold it against the rules."""
    total, came, run = 0.0, np.array(first_axis, float), np.inf
    for one, two in zip(path, path[1:]):
        step = np.sign(np.subtract(two, one))
        assert np.abs(step).sum() == 1 and step @ came > -0.5
        if step @ came < 0.5:
            assert not wall[one] and run > costs.leg_m - 1e-5
            total, run = total + costs.bend_m, 0.0
        axis, node = int(np.argmax(np.abs(step))), list(one)
        while tuple(node) != tuple(two):
            node[axis] += int(step[axis])
            length = abs(axes[axis][node[axis]] - axes[axis][node[axis] - int(step[axis])])
            total, run = total + length * (costs.in_wall if wall[tuple(node)] else 1), run + length
        came = step
    assert came @ last_axis < 0.5
    if came @ last_axis > -0.5:
        assert run > costs.leg_m - 1e-5
        total += costs.bend_m
    return total


class GridSearchTests(unittest.TestCase):
    def test_route_is_as_cheap_as_the_best_of_a_plain_search(self) -> None:
        random, found, none, units = np.random.default_rng(4), 0, 0, [*np.eye(3), *-np.eye(3)]
        for number in range(150):
            shape = tuple(random.integers(3, 7, 3)) if number % 5 else (*random.integers(3, 9, 2), 1)
            axes = [np.cumsum(random.choice([0.03, 0.05, 0.05, 0.1], n)) for n in shape]
            blocked, wall = random.random(shape) < random.choice([0.0, 0.2, 0.4]), random.random(shape) < random.choice([0.0, 0.2])
            start, goal = (tuple(int(random.integers(n)) for n in shape) for _ in range(2))
            if start == goal:
                continue
            for node in (start, goal):
                blocked[node] = wall[node] = False
            first, last = (units[random.integers(6)] for _ in range(2))
            costs = Costs(0.25, 10.0, float(random.choice([0.0, 0.08, 0.15])))
            with self.subTest(number):
                best = plain_search(axes, blocked, wall, start, goal, first, last, costs)
                answer = cheapest_route(axes, blocked, wall, start, goal, first, last, costs)
                self.assertEqual(answer is None, best is None)
                if answer:
                    path, cost = answer
                    self.assertAlmostEqual(cost, best, places=6)
                    self.assertFalse(any(blocked[node] for node in path))
                    self.assertAlmostEqual(cost_of(path, axes, wall, first, last, costs), best, places=6)
                found, none = found + (answer is not None), none + (answer is None)
        self.assertGreater(min(found, none), 20)

    def test_large_grid_with_a_closed_room_has_no_route(self) -> None:
        axes = [np.arange(90) * 0.05] * 3
        blocked = np.zeros((90, 90, 90), bool)
        blocked[40:60, 40:60, 40:60] = True
        blocked[42:58, 42:58, 42:58] = False
        ask = lambda: cheapest_route(axes, blocked, np.zeros_like(blocked), (5, 5, 5), (50, 50, 50), (1, 0, 0), (1, 0, 0), Costs(0.25, 10.0, 0.1))
        self.assertIsNone(ask())
        blocked[40:42, 45, 45] = False  # a hole in the wall of the room
        path, _ = ask()
        self.assertTrue(any(one[1:] == two[1:] == (45, 45) and one[0] < 40 and two[0] > 41 for one, two in zip(path, path[1:])))


if __name__ == "__main__":
    unittest.main()
