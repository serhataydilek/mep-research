"""The fast marking of grid nodes against exact distances, and the inside of solids and open tubes."""

from __future__ import annotations

import unittest

import numpy as np

from src.grid_occupancy import mark_inside, mark_near
from src.mesh_routing import MeshObstacle, _occupancy, inside_mesh, surface_distance


def box(low, high) -> np.ndarray:
    corners = np.array([[(low, high)[n >> k & 1][k] for k in range(3)] for n in range(8)], float)
    sides = [(0, 1, 3, 2), (4, 5, 7, 6), (0, 1, 5, 4), (2, 3, 7, 6), (0, 2, 6, 4), (1, 3, 7, 5)]
    return corners[[corner for a, b, c, d in sides for corner in ((a, b, c), (a, c, d))]]


def open_tube(start, end, radius: float, sides: int = 16) -> np.ndarray:
    """A tube without ends, as pipes and ducts are in these buildings."""
    start, end = np.array(start, float), np.array(end, float)
    along = (end - start) / np.linalg.norm(end - start)
    one = np.cross(along, np.eye(3)[np.argmin(np.abs(along))])
    one /= np.linalg.norm(one)
    turn = np.arange(sides + 1) * 2 * np.pi / sides
    ring = radius * (np.cos(turn)[:, None] * one + np.sin(turn)[:, None] * np.cross(along, one))
    return np.array([item for a, b in zip(ring, ring[1:]) for item in ((start + a, start + b, end + a), (end + a, start + b, end + b))])


def points_of(axes) -> np.ndarray:
    return np.stack(np.meshgrid(*axes, indexing="ij"), axis=-1).reshape(-1, 3)


class GridOccupancyTests(unittest.TestCase):
    def test_marks_exactly_the_nodes_within_reach(self) -> None:
        random = np.random.default_rng(1)
        for number in range(20):
            axes = [np.sort(random.random(random.integers(4, 14))) * 2 for _ in range(3)]
            triangles = random.random((25, 1, 3)) * 2 + random.normal(size=(25, 3, 3)) * random.choice([0.02, 0.3])
            triangles[0, 1] = triangles[0, 0]  # without area
            marked = np.zeros(tuple(map(len, axes)), bool)
            mark_near(axes, triangles, 0.15, marked)
            with self.subTest(number):
                np.testing.assert_array_equal(marked.reshape(-1), surface_distance(points_of(axes), triangles, 1.0) < 0.15)

    def test_inside_of_a_solid_and_of_open_tubes_in_every_direction(self) -> None:
        axes = [np.arange(-30, 31) * 0.05] * 3
        points, shape = points_of(axes), (61, 61, 61)
        solid = np.zeros(shape, bool)
        mark_inside(axes, box((-0.51, -0.72, -0.33), (0.52, 0.61, 1.04)), solid)
        np.testing.assert_array_equal(solid.reshape(-1), ((points > (-0.51, -0.72, -0.33)) & (points < (0.52, 0.61, 1.04))).all(axis=1))
        for along in ((1, 0, 0), (0, 1, 0), (0, 0, 1), (1, 1, 0), (1, 0, 0.01)):
            unit = np.array(along, float) / np.linalg.norm(along)
            marked = np.zeros(shape, bool)
            mark_inside(axes, open_tube(-unit, unit, 0.4), marked)
            forward = points @ unit
            aside = np.linalg.norm(points - forward[:, None] * unit, axis=1)
            with self.subTest(along):
                self.assertTrue(marked.reshape(-1)[(aside < 0.38) & (np.abs(forward) < 0.55)].all())
                self.assertFalse(marked.reshape(-1)[(aside > 0.41) | (np.abs(forward) > 1.01)].any())

    def test_inside_of_a_large_open_duct_is_not_free(self) -> None:
        axes = [np.arange(-30, 31) * 0.05] * 3
        duct = MeshObstacle("duct", open_tube((-1.4, 0, 0), (1.4, 0, 0), 0.5))
        blocked, wall = _occupancy(axes, [duct], 0.06)
        self.assertTrue(blocked[30, 30, 30])
        self.assertFalse(blocked[30, 30, 50] or wall.any())
        flat = MeshObstacle("flat", open_tube((0, 0, -0.05), (0, 0, 0.05), 0.5))  # shorter than the reach and much wider
        self.assertTrue(_occupancy(axes, [flat], 0.06)[0][30, 30, 30])

    def test_inside_test_of_single_points_knows_open_tubes(self) -> None:
        duct = open_tube((-1, 0, 0), (1, 0, 0), 0.5)
        points = np.array([(0, 0, 0), (0.9, 0.3, 0), (-1.5, 0, 0), (-3, 0.2, 0.1), (0, 0, 0.6), (1.2, 0, 0)])
        self.assertEqual(inside_mesh(points, duct).tolist(), [True, True, False, False, False, False])
        slanted = open_tube((-1, -1, 0), (1, 1, 0), 0.5)
        self.assertEqual(inside_mesh(np.array([(0, 0, 0), (-1.3, -1.2, 0), (0.9, 0.8, 0.1)]), slanted).tolist(), [True, False, True])


if __name__ == "__main__":
    unittest.main()
