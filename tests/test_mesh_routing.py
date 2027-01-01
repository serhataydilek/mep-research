"""Mesh-exact single-route search and its independent centreline check."""

from __future__ import annotations

import gc
import unittest
from unittest.mock import patch

import numpy as np

from src import mesh_routing
from src.mesh_routing import MeshObstacle, Port, RouteRequest, check_route, inside_mesh, route_request, surface_distance


def box(x0, x1, y0, y1, z0, z1) -> np.ndarray:
    """Twelve outward triangles of an axis-aligned box."""
    p = np.array([[x, y, z] for z in (z0, z1) for y in (y0, y1) for x in (x0, x1)], dtype=float)
    quads = [(0, 2, 3, 1), (4, 5, 7, 6), (0, 1, 5, 4), (2, 6, 7, 3), (0, 4, 6, 2), (1, 3, 7, 5)]
    return p[[t for a, b, c, d in quads for t in ((a, b, c), (a, c, d))]]


def solid(name, *bounds, penetrable=False, connected=False):
    return MeshObstacle(name, box(*bounds), penetrable=penetrable, connected=connected)


def request(start=(0, 0, 0), goal=(3, 0, 0), start_axis=(1, 0, 0), goal_axis=(-1, 0, 0), **options):
    return RouteRequest("r", Port(start, start_axis), Port(goal, goal_axis), radius_m=0.05, clearance_m=0.02, **options)


class ClosedMeshTests(unittest.TestCase):
    def test_closed_meshes_are_forgotten_with_their_mesh(self):
        before = len(mesh_routing._CLOSED)
        for open_ in (False, True):
            for n in range(5):
                mesh = box(0, 1 + n, 0, 1, 0, 1)[2 if open_ else 0:].copy()
                self.assertEqual(inside_mesh(np.array([[0.5, 0.5, 0.5], [0.5, 0.5, 2.0]]), mesh).tolist(), [True, False])
        del mesh
        gc.collect()
        self.assertEqual(len(mesh_routing._CLOSED), before)


class SurfaceDistanceTests(unittest.TestCase):
    def test_distance_to_face_edge_and_corner(self):
        cube = box(0, 1, 0, 1, 0, 1)
        points = np.array([[0.5, 0.5, 1.3], [1.3, 0.5, 1.4], [2, 2, 2], [0.5, 0.5, 0.9]])
        np.testing.assert_allclose(surface_distance(points, cube, 5.0), [0.3, 0.5, 3**0.5, 0.1], atol=1e-9)

    def test_distance_is_capped(self):
        self.assertEqual(surface_distance(np.array([[9.0, 0, 0]]), box(0, 1, 0, 1, 0, 1), 0.5)[0], 0.5)


class MeshRoutingTests(unittest.TestCase):
    def test_ends_a_hair_out_of_line_are_joined_straight(self) -> None:
        for off in (5e-6, 1e-4):  # models hold such differences; a piece across would be too short, so the pipe went round in a loop
            outcome = route_request(request(goal=(3, off, 0), minimum_leg_m=0.1, minimum_stubs_m=(0.1, 0.1)), [])
            self.assertEqual(len(outcome.points), 2, outcome.points)
            self.assertEqual(outcome.points[-1], (3, off, 0))

    def assert_valid(self, req, obstacles, status="VALID"):
        route = route_request(req, obstacles)
        self.assertIsNotNone(route.points, route.status)
        report = check_route(req, route.points, obstacles)
        self.assertEqual((report.status, report.violations), (status, ()))
        return route, report

    def test_gap_leaves_out_what_the_route_passes_through(self) -> None:
        """Insulation at the end of a pipe: the last point before it is almost on its face."""
        sleeve = solid("sleeve", 0.03 + request().radius_m + 0.0004, 0.1, -0.1, 0.1, -0.1, 0.1, penetrable=True)
        report = check_route(request(), [(0, 0, 0), (3, 0, 0)], [sleeve])
        self.assertEqual((report.status, [item.obstacle_id for item in report.penetrations]), ("VALID_WITH_PENETRATIONS", ["sleeve"]))
        self.assertGreater(report.minimum_gap_m, 0.015)
        beside = solid("beside", 1, 2, 0.06, 0.1, -0.1, 0.1, penetrable=True)
        self.assertEqual({item.reason for item in check_route(request(), [(0, 0, 0), (3, 0, 0)], [sleeve, beside]).violations}, {"CLEARANCE"})

    def test_open_space_is_a_straight_line_between_exact_ports(self):
        route, report = self.assert_valid(request(), [])
        self.assertEqual((route.points[0], route.points[-1]), ((0, 0, 0), (3, 0, 0)))
        self.assertAlmostEqual(report.length_m, 3.0)
        self.assertEqual(report.bend_count, 0)

    def test_solid_obstacle_is_avoided_with_clearance(self):
        _, report = self.assert_valid(request(), [solid("tank", 1, 2, -0.4, 0.4, -0.4, 0.4)])
        self.assertGreaterEqual(report.minimum_gap_m, 0.02)
        self.assertGreater(report.length_m, 3.5)

    def test_existing_opening_is_used_without_a_penetration(self):
        wall = np.concatenate([
            box(1, 1.2, -5, 0.3, -5, 5), box(1, 1.2, 0.7, 5, -5, 5),
            box(1, 1.2, 0.3, 0.7, -5, -0.2), box(1, 1.2, 0.3, 0.7, 0.2, 5),
        ])
        route, report = self.assert_valid(request(), [MeshObstacle("wall", wall, penetrable=True)])
        self.assertEqual(report.penetrations, ())
        self.assertTrue(any(abs(point[1] - 0.5) < 0.15 for point in route.points))

    def test_closed_wall_is_crossed_straight_and_reported(self):
        _, report = self.assert_valid(
            request(), [solid("wall", 1, 1.3, -5, 5, -5, 5, penetrable=True)], "VALID_WITH_PENETRATIONS"
        )
        self.assertEqual([item.obstacle_id for item in report.penetrations], ["wall"])
        self.assertAlmostEqual(report.penetrations[0].length_m, 0.3, delta=0.02)

    def test_closed_structural_barrier_has_no_path(self):
        route = route_request(request(margin_m=0.5), [solid("core", 1, 1.3, -5, 5, -5, 5)])
        self.assertEqual((route.status, route.points), ("NO_PATH_IN_REGION", None))

    def test_connected_host_may_touch_only_at_its_port(self):
        host = solid("host", -0.5, 0, -0.2, 0.2, -0.2, 0.2, connected=True)
        self.assert_valid(request(), [host])
        back = ((0, 0, 0), (0.2, 0, 0), (0.2, 0.3, 0), (-0.3, 0.3, 0), (-0.3, 0, 0), (3, 0, 0))
        self.assertIn("host", [item.obstacle_id for item in check_route(request(), back, [host]).violations])

    def test_route_leaves_and_enters_along_the_port_axes(self):
        req = request(start_axis=(0, 1, 0), goal=(2, 0, 1), goal_axis=(0, 0, 1))
        route, _ = self.assert_valid(req, [])
        first, last = np.subtract(route.points[1], route.points[0]), np.subtract(route.points[-2], route.points[-1])
        self.assertGreater(first[1], 0)
        self.assertEqual((first[0], first[2]), (0, 0))
        self.assertGreater(last[2], 0)
        wrong = ((0, 0, 0), (2, 0, 0), (2, 0, 1))
        self.assertIn("PORT_AXIS", {item.reason for item in check_route(req, wrong, []).violations})
        self.assertEqual(check_route(req, wrong, [], check_port_axes=False).status, "VALID")

    def test_drain_falls_uniformly_from_goal_to_start(self):
        req = request(goal=(3, 1, 0.1), minimum_slope=0.01)
        route, report = self.assert_valid(req, [solid("tank", 1, 2, -0.4, 0.4, -1, 1)])
        self.assertTrue(all(b[2] >= a[2] - 1e-9 for a, b in zip(route.points, route.points[1:])))
        self.assertGreaterEqual(report.minimum_segment_slope, 0.01 - 1e-9)

    def test_drain_without_enough_fall_is_rejected(self):
        self.assertEqual(route_request(request(goal=(3, 1, 0.01), minimum_slope=0.01), []).status, "INSUFFICIENT_FALL")

    def test_check_rejects_a_route_through_a_solid_or_with_wrong_ends(self):
        straight = ((0, 0, 0), (3, 0, 0))
        tank = solid("tank", 1, 2, -0.4, 0.4, -0.4, 0.4)
        self.assertEqual({v.reason for v in check_route(request(), straight, [tank]).violations}, {"CLASH"})
        near = solid("near", 1, 2, 0.06, 0.4, -0.4, 0.4)
        self.assertEqual({v.reason for v in check_route(request(), straight, [near]).violations}, {"CLEARANCE"})
        short = check_route(request(), ((0, 0, 0), (2.9, 0, 0)), [])
        self.assertEqual({v.reason for v in short.violations}, {"PORT_POSITION"})

    def test_check_rejects_running_inside_a_wall(self):
        wall = solid("wall", 0.5, 2.5, -0.1, 0.1, -5, 5, penetrable=True)
        route = ((0, 0, 0), (0.4, 0, 0), (1, 0, 0), (1, 0, 1), (2, 0, 1), (2, 0, 0), (3, 0, 0))
        self.assertIn("BEND_INSIDE_WALL", {v.reason for v in check_route(request(), route, [wall]).violations})

    def test_corners_keep_their_distance(self) -> None:
        block = solid("block", 1.4, 1.6, -0.12, 0.12, -5, 5)
        shortest = {}
        for leg in (0.0, 0.3, 0.7):
            req = request(minimum_leg_m=leg)
            points = np.array(route_request(req, [block]).points)
            self.assertNotEqual(check_route(req, points, [block]).status, "INVALID")
            shortest[leg] = np.linalg.norm(np.diff(points, axis=0), axis=1)[1:-1].min()
            self.assertGreaterEqual(shortest[leg], leg - 1e-6)
        self.assertLess(shortest[0.0], 0.3)

    def test_stubs_can_be_longer(self) -> None:
        points = np.array(route_request(request(goal=(3, 1, 0), minimum_stubs_m=(0.8, 0.6)), []).points)
        lengths = np.linalg.norm(np.diff(points, axis=0), axis=1)
        self.assertGreaterEqual(lengths[0], 0.8 - 1e-9)
        self.assertGreaterEqual(lengths[-1], 0.6 - 1e-9)

    def test_search_stops_at_the_node_limit(self) -> None:
        outcome = route_request(request(maximum_nodes=5), [])
        self.assertEqual((outcome.status, outcome.points), ("SEARCH_LIMIT", None))

    def test_small_boxes_first_give_as_short_a_route_as_the_whole_space(self) -> None:
        random, routes, nodes = np.random.default_rng(3), [], [0, 0]
        for _ in range(12):
            middle = random.uniform((0.6, -0.6, -0.6), (2.4, 0.6, 0.6), (6, 3))
            size = random.uniform(0.05, 0.8, (6, 3))
            obstacles = [solid(str(n), *np.stack([m - s / 2, m + s / 2], axis=1).reshape(-1), penetrable=n == 0) for n, (m, s) in enumerate(zip(middle, size))]
            ask = request(goal=(3, 0.2, 0.1), minimum_leg_m=0.15)
            stepwise = route_request(ask, obstacles)
            with patch("src.mesh_routing.FIRST_MARGINS_M", ()):
                at_once = route_request(ask, obstacles)
            self.assertEqual(stepwise.status, at_once.status)
            if at_once.points:
                routes.append([round(float(np.abs(np.diff(item.points, axis=0)).sum()) + 0.25 * len(item.points), 6) for item in (stepwise, at_once)])
                nodes = [total + item.expanded_nodes for total, item in zip(nodes, (stepwise, at_once))]
        self.assertGreater(len(routes), 5)
        self.assertEqual([one for one, _ in routes], [two for _, two in routes])
        self.assertLess(nodes[0], 0.7 * nodes[1])


if __name__ == "__main__":
    unittest.main()
