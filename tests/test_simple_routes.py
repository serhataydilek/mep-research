"""Routes with few bends that are tried before the grid search."""

import unittest

import numpy as np

from src.mesh_routing import Port
from src.simple_routes import simple_routes


def bends(points) -> int:
    steps = np.diff(np.array(points, float), axis=0)
    return int((np.linalg.norm(np.cross(steps[:-1], steps[1:]), axis=1) > 1e-9).sum())


class SimpleRouteTests(unittest.TestCase):
    def routes(self, start, start_axis, goal, goal_axis, stubs=(0.2, 0.2), leg=0.2, reach=1.0):
        found = list(simple_routes(Port(start, start_axis), Port(goal, goal_axis), stubs, leg, reach))
        for points in found:
            steps = np.diff(np.array(points), axis=0)
            lengths = np.linalg.norm(steps, axis=1)
            along = steps / lengths[:, None]
            self.assertEqual((points[0], points[-1]), (start, goal))
            np.testing.assert_allclose(along[0], start_axis, atol=1e-9)
            np.testing.assert_allclose(along[-1], -np.array(goal_axis), atol=1e-9)
            self.assertLess(abs((along[1:] * along[:-1]).sum(axis=1)).max(initial=0), 1e-9, points)  # neither straight on nor back
            if len(lengths) > 1:
                self.assertGreaterEqual(min(lengths[0] - stubs[0], lengths[-1] - stubs[1]), -1e-9)
                self.assertGreaterEqual(lengths[1:-1].min(initial=9), leg - 1e-9)
        order = [(bends(points), round(sum(np.linalg.norm(np.diff(points, axis=0), axis=1)), 6)) for points in found]
        self.assertEqual(order, sorted(order))
        self.assertEqual(len(found), len(set(found)))
        return found

    def test_ports_on_one_line_are_joined_straight(self) -> None:
        self.assertEqual(self.routes((0, 0, 0), (1, 0, 0), (3, 0, 0), (-1, 0, 0)), [((0, 0, 0), (3, 0, 0))])

    def test_ports_a_hair_out_of_line_are_joined_straight(self) -> None:
        first = next(simple_routes(Port((0, 0, 0), (1, 0, 0)), Port((3, 1e-4, 0), (-1, 0, 0)), (0.2, 0.2), 0.2, 1.0))
        self.assertEqual(first, ((0, 0, 0), (3, 1e-4, 0)))

    def test_ports_at_a_right_angle_need_one_bend(self) -> None:
        first = self.routes((0, 0, 0), (1, 0, 0), (2, 1, 0), (0, -1, 0))[0]
        self.assertEqual(first, ((0, 0, 0), (2, 0, 0), (2, 1, 0)))

    def test_ports_on_the_same_side_need_two_bends_at_any_depth(self) -> None:
        found = self.routes((0, 0, 0), (0, 0, 1), (3, 0, 0), (0, 0, 1))
        two = [points for points in found if bends(points) == 2]
        self.assertEqual({round(points[1][2], 3) for points in two}, {round(0.2 + 0.05 * n, 3) for n in range(17)})

    def test_offset_ports_need_two_bends(self) -> None:
        first = self.routes((0, 0, 0), (1, 0, 0), (3, 1, 0), (-1, 0, 0))[0]
        self.assertEqual(bends(first), 2)
        self.assertNotIn(2, map(bends, self.routes((0, 0, 0), (1, 0, 0), (3, 0.1, 0), (-1, 0, 0))))  # the piece across would be too short

    def test_more_than_three_bends_are_left_to_the_grid(self) -> None:
        found = self.routes((0, 0, 0), (1, 0, 0), (2, 1, 0.7), (0, -1, 0))
        self.assertEqual({bends(points) for points in found}, {2, 3})

    def test_sloping_ports(self) -> None:
        turn = np.array(((0.8, -0.6, 0), (0.6, 0.8, 0), (0, 0, 1)))
        axis = tuple(turn @ (1, 0, 0)), tuple(turn @ (0, -1, 0))
        self.assertEqual(bends(self.routes((0.0, 0.0, 0.0), axis[0], tuple(turn @ (2, 1, 0)), axis[1])[0]), 1)
        self.assertEqual(self.routes((0, 0, 0), (1, 0, 0), (2, 1, 0), (0.6, -0.8, 0)), [])


if __name__ == "__main__":
    unittest.main()
