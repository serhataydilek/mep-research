"""The layout validator must reject deliberately broken layouts."""

from __future__ import annotations

import unittest

from src.layout_validation import LayoutRoute, validate_layout

DEFINITIONS = {
    "water": {"envelope_type": "circular", "diameter_m": 0.1},
    "fire": {"envelope_type": "circular", "diameter_m": 0.1},
    "drainage": {"envelope_type": "circular", "diameter_m": 0.1},
}
BOUNDS = (0.0, 10.0, 0.0, 10.0, 0.0, 3.0)


def route(system, connection_id, *points):
    """Polyline from terminal to root; endpoints equal the demanded anchors."""
    return LayoutRoute(system, connection_id, tuple(points))


def check(routes, obstacles=(), anchors=None, **options):
    if anchors is None:
        anchors = {(r.system, r.connection_id): (r.points[0], r.points[-1]) for r in routes}
    return validate_layout(routes, anchors, obstacles, BOUNDS, DEFINITIONS, **options)


class LayoutValidationTests(unittest.TestCase):
    water = route("water", "w", (1, 5, 1), (9, 5, 1))

    def test_separated_routes_are_valid(self):
        report = check([self.water, route("fire", "f", (5, 1, 2), (5, 9, 2))])
        self.assertEqual((report.status, report.violations), ("VALID", ()))
        self.assertAlmostEqual(report.minimum_inter_system_gap_m, 0.9)

    def assert_reason(self, report, reason):
        self.assertEqual(report.status, "INVALID")
        self.assertEqual({item.reason for item in report.violations}, {reason})

    def test_crossing_routes_are_a_hard_clash(self):
        self.assert_reason(check([self.water, route("fire", "f", (5, 1, 1), (5, 9, 1))]), "INTER_SYSTEM_CLASH")

    def test_too_small_gap_is_a_clearance_violation(self):
        self.assert_reason(check([self.water, route("fire", "f", (5, 1, 1.12), (5, 9, 1.12))]), "INTER_SYSTEM_CLEARANCE")

    def test_exact_required_gap_is_accepted(self):
        self.assertEqual(check([self.water, route("fire", "f", (5, 1, 1.15), (5, 9, 1.15))]).status, "VALID")

    def test_missing_connection_is_reported(self):
        anchors = {("water", "w"): ((1, 5, 1), (9, 5, 1)), ("fire", "f"): ((5, 1, 2), (5, 9, 2))}
        self.assert_reason(check([self.water], anchors=anchors), "CONNECTION_MISSING")

    def test_undemanded_route_is_reported(self):
        self.assert_reason(check([self.water], anchors={}), "CONNECTION_NOT_REQUESTED")

    def test_endpoint_away_from_its_anchor_is_reported(self):
        self.assert_reason(check([self.water], anchors={("water", "w"): ((1, 5.5, 1), (9, 5, 1))}), "ENDPOINT_MISMATCH")

    def test_obstacle_hit_and_obstacle_clearance_are_reported(self):
        self.assert_reason(check([self.water], [("column", (4, 5, 4, 6, 0, 3))]), "OBSTACLE_CLASH")
        self.assert_reason(check([self.water], [("column", (4, 5, 5.07, 6, 0, 3))]), "OBSTACLE_CLEARANCE")

    def test_leaving_the_routing_zone_is_reported(self):
        self.assert_reason(check([route("water", "w", (1, 5, 1), (1, 5, 2.99))]), "OUT_OF_BOUNDS")

    def test_drainage_must_fall_and_never_rise(self):
        self.assertEqual(check([route("drainage", "d", (1, 5, 1.1), (9, 5, 1.1), (9, 5, 1.0))]).status, "VALID")
        self.assert_reason(check([route("drainage", "d", (1, 5, 1), (9, 5, 1))]), "DRAINAGE_SLOPE")
        rising = route("drainage", "d", (1, 5, 1.5), (4, 5, 1.5), (4, 5, 1.6), (9, 5, 1.6), (9, 5, 1.0))
        self.assert_reason(check([rising]), "DRAINAGE_UPHILL")

    def test_shared_trunk_is_legal_but_parallel_overlap_is_not(self):
        trunk = [
            route("water", "a", (1, 8, 1), (5, 8, 1), (5, 5, 1), (9, 5, 1)),
            route("water", "b", (1, 2, 1), (5, 2, 1), (5, 5, 1), (9, 5, 1)),
        ]
        self.assertEqual(check(trunk).status, "VALID")
        beside = [self.water, route("water", "x", (1, 5.05, 1), (8.9, 5.05, 1), (8.9, 5, 1), (9, 5, 1))]
        self.assert_reason(check(beside), "SAME_SYSTEM_OVERLAP")

    def test_loop_in_one_system_is_reported(self):
        looped = [
            route("water", "a", (1, 8, 1), (5, 8, 1), (5, 5, 1), (9, 5, 1)),
            route("water", "b", (3, 8, 1), (5, 8, 1), (9, 8, 1), (9, 5, 1)),
        ]
        self.assert_reason(check(looped), "NETWORK_LOOP")


if __name__ == "__main__":
    unittest.main()
