"""Negotiated-congestion tree routing on small hand-built grids."""

from __future__ import annotations

from pathlib import Path
import unittest

from src.negotiated_routing import NegotiationConfig, SystemNet, load_negotiation_config, negotiate_nets
from src.voxel import BLOCKED_FIXED, GridSpec, OccupancyGrid

ROOT = Path(__file__).resolve().parents[1]
CONFIG = load_negotiation_config(ROOT / "config" / "negotiated.json")
PIPE = {"envelope_type": "circular", "diameter_m": 0.1}
DEFINITIONS = {name: dict(PIPE) for name in ("drainage", "water", "fire")}


def grid(system: str, size: tuple[int, int, int], blocked=()) -> OccupancyGrid:
    spec = GridSpec(0.1, 0.0, 0.0, 0.0, *size)
    cells = bytearray(spec.total_cell_count)
    for cell in blocked:
        cells[spec.linear_index(*cell)] = BLOCKED_FIXED
    return OccupancyGrid("tiny", system, spec, cells, (0, 0, 0, 0, 0, 0), {})


def negotiate(nets, size, blocked=(), config: NegotiationConfig = CONFIG):
    grids = {net.system: grid(net.system, size, blocked) for net in nets}
    return negotiate_nets(nets, grids, DEFINITIONS, config)


def gap_cells(first, second) -> int:
    """Smallest per-axis-separated distance between two cell paths."""
    return min(max(abs(a - b) for a, b in zip(u, v)) for u in first for v in second)


class NegotiatedRoutingTests(unittest.TestCase):
    def test_crossing_systems_are_separated(self):
        nets = [
            SystemNet("water", (0, 10, 3), {"w": (20, 10, 3)}),
            SystemNet("fire", (10, 0, 3), {"f": (10, 20, 3)}),
        ]
        result = negotiate(nets, (21, 21, 9))
        self.assertTrue(result.converged)
        self.assertEqual(result.conflict_cells_by_iteration[-1], 0)
        # 0.05 + 0.05 half extents + 0.05 m clearance = 0.15 m, i.e. two 0.1 m cells.
        self.assertGreaterEqual(gap_cells(result.paths["water", "w"], result.paths["fire", "f"]), 2)

    def test_impossible_corridor_is_reported_and_not_claimed_clear(self):
        nets = [
            SystemNet("water", (0, 0, 0), {"w": (10, 0, 0)}),
            SystemNet("fire", (0, 1, 0), {"f": (10, 1, 0)}),
        ]
        result = negotiate(nets, (11, 2, 1))
        self.assertFalse(result.converged)
        self.assertGreater(result.conflict_cells_by_iteration[-1], 0)
        self.assertLessEqual(len(result.conflict_cells_by_iteration), CONFIG.max_iterations)

    def test_enclosed_terminal_is_unrouted_and_others_still_route(self):
        wall = [(5, j, k) for j in range(5) for k in range(3)]
        net = SystemNet("water", (0, 2, 1), {"near": (3, 2, 1), "sealed": (9, 2, 1)})
        result = negotiate([net], (11, 5, 3), wall)
        self.assertIsNone(result.paths["water", "sealed"])
        self.assertEqual(result.paths["water", "near"][-1], (0, 2, 1))
        self.assertFalse(result.converged)

    def test_paths_never_enter_blocked_cells_or_leave_the_grid(self):
        wall = [(5, j, k) for j in range(9) for k in range(4) if (j, k) != (8, 3)]
        result = negotiate([SystemNet("water", (0, 0, 0), {"w": (10, 0, 0)})], (11, 9, 4), wall)
        path = result.paths["water", "w"]
        self.assertIn((5, 8, 3), path)
        self.assertFalse(set(path) & set(wall))
        self.assertTrue(all(0 <= c[axis] < limit for c in path for axis, limit in enumerate((11, 9, 4))))
        self.assertTrue(all(sum(abs(a - b) for a, b in zip(u, v)) == 1 for u, v in zip(path, path[1:])))

    def test_one_system_forms_a_single_tree_with_a_shared_trunk(self):
        net = SystemNet("water", (0, 10, 2), {f"t{n}": (30, 4 + 6 * n, 2) for n in range(3)})
        result = negotiate([net], (31, 21, 5))
        paths = [result.paths["water", f"t{n}"] for n in range(3)]
        edges = {frozenset(edge) for path in paths for edge in zip(path, path[1:])}
        cells = {cell for path in paths for cell in path}
        self.assertEqual(len(edges), len(cells) - 1)
        self.assertLess(len(edges), sum(len(path) - 1 for path in paths) * 0.7)

    def test_downward_only_system_never_rises_towards_its_root(self):
        block = [(5, j, k) for j in range(7) for k in range(3)]
        net = SystemNet("drainage", (10, 3, 0), {"d": (0, 3, 5)}, downward_only=True)
        path = negotiate([net], (11, 7, 7), block).paths["drainage", "d"]
        self.assertEqual((path[0], path[-1]), ((0, 3, 5), (10, 3, 0)))
        self.assertTrue(all(v[2] <= u[2] for u, v in zip(path, path[1:])))

    def test_result_is_deterministic(self):
        nets = [
            SystemNet("water", (0, 10, 3), {"a": (20, 10, 3), "b": (20, 4, 3)}),
            SystemNet("fire", (10, 0, 3), {"f": (10, 20, 3)}),
        ]
        self.assertEqual(negotiate(nets, (21, 21, 9)), negotiate(nets, (21, 21, 9)))

    def test_requested_clearance_controls_the_gap(self):
        nets = [
            SystemNet("water", (0, 10, 3), {"w": (20, 10, 3)}),
            SystemNet("fire", (10, 0, 3), {"f": (10, 20, 3)}),
        ]
        grids = {net.system: grid(net.system, (21, 21, 9)) for net in nets}
        result = negotiate_nets(nets, grids, DEFINITIONS, CONFIG, clearance_m=0.25)
        self.assertTrue(result.converged)
        self.assertGreaterEqual(gap_cells(result.paths["water", "w"], result.paths["fire", "f"]), 4)

    def test_blocked_root_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "root"):
            negotiate([SystemNet("water", (0, 0, 0), {"w": (3, 0, 0)})], (4, 1, 1), [(0, 0, 0)])


if __name__ == "__main__":
    unittest.main()
