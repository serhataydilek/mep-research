"""Tests for local repairs of a clashing pipe network."""

from __future__ import annotations

import unittest

import numpy as np

from src.mesh_detours import InlinePart, PipeNetwork, RepairPolicy, _Graph, _regions, box_mesh, mesh_contacts, repair_network, tube_mesh
from src.mesh_routing import MeshObstacle, surface_distance

R = 0.05


def beam(name: str = "beam", x: float = 5.0, low_y: float = -3, high_y: float = 3) -> MeshObstacle:
    return MeshObstacle(name, box_mesh((x - 0.1, low_y, -0.15), (x + 0.1, high_y, 0.15)))


def straight(name: str = "p", y: float = 0.0) -> PipeNetwork:
    return PipeNetwork({name: ((0, y, 0), (10, y, 0), R)}, {}, ())


def bodies(network: PipeNetwork) -> list[MeshObstacle]:
    pipes = [MeshObstacle(name, tube_mesh((a, b), r)) for name, (a, b, r) in network.segments.items()]
    return pipes + [MeshObstacle(name, box_mesh(np.subtract(p, 0.06), np.add(p, 0.06))) for name, p in network.fittings.items()]


def all_tubes(repair) -> np.ndarray:
    return np.concatenate([tube_mesh(points, radius) for points, radius in (*repair.new_pipes, *repair.kept_pipes)])


class GeometryTests(unittest.TestCase):
    def test_crossing_meshes_touch_and_separate_meshes_do_not(self) -> None:
        pipe = tube_mesh([(0, 0, 0), (10, 0, 0)], R)
        self.assertAlmostEqual(float(mesh_contacts(pipe, beam().triangles)[:, 0].min()), 4.9, places=6)
        self.assertEqual(len(mesh_contacts(pipe, box_mesh((4, -1, 0.2), (5, 1, 0.4)))), 0)

    def test_tube_contains_the_round_pipe_it_stands_for(self) -> None:
        tube = tube_mesh([(0, 0, 0), (1, 0, 0), (1, 1, 0)], R)
        self.assertGreaterEqual(surface_distance(np.array([(0.5, 0, 0), (1, 0.5, 0)]), tube, 1.0).min(), R - 1e-9)


def valve_line(low: float = 4.0, high: float = 4.2, *, last: bool = False) -> PipeNetwork:
    """A pipe along X with a valve between ``low`` and ``high``."""
    body = InlinePart((low, 0, 0), (high, 0, 0), R, box_mesh((low, -0.1, -0.1), (high, 0.1, 0.1)), ("valve", "reducer"))
    return PipeNetwork({"a": ((0, 0, 0), (low, 0, 0), R), "b": ((high, 0, 0), (10, 0, 0), R)}, {}, (("a", "reducer"), ("reducer", "valve"), ("valve", "b")),
                       inline={"valve": body}, last=frozenset({"valve", "reducer"}) if last else frozenset())


class RegionTests(unittest.TestCase):
    def region(self, hold: frozenset[str]):
        graph = _Graph(valve_line())
        node = min(range(*graph.span["b"]), key=lambda n: abs(graph.position[n][0] - 4.5))
        region, = _regions(graph, {"b": [node]}, [], 0.4, 0.01, set(), hold)
        return region

    def test_region_walks_through_a_valve_but_does_not_cut_it(self) -> None:
        region = self.region(frozenset())
        self.assertEqual(region.removed, {"a", "b", "valve", "reducer"})
        self.assertEqual(region.fixed, frozenset())
        first, second = sorted(end.port.position[0] for end in region.ends)
        self.assertLess(first, 4.0)
        self.assertGreater(second, 4.9)

    def test_region_ends_at_a_valve_that_is_held(self) -> None:
        region = self.region(frozenset({"valve", "reducer"}))
        self.assertEqual((region.removed, region.fixed), ({"b"}, {"valve", "reducer"}))
        self.assertAlmostEqual(min(end.port.position[0] for end in region.ends), 4.2)


class RepairTests(unittest.TestCase):
    def solve(self, network: PipeNetwork, others: list[MeshObstacle], hits: dict, **options):
        return repair_network(network, [*bodies(network), *others], hits, RepairPolicy(**options), jobs=1)

    def test_straight_pipe_goes_around_a_beam_with_little_extra_length(self) -> None:
        repair, = self.solve(straight(), [beam()], {"p": ["beam"]})
        self.assertEqual(repair.status, "CLEARED")
        self.assertEqual(len(mesh_contacts(all_tubes(repair), beam().triangles)), 0)
        lengths = [np.linalg.norm(np.diff(points, axis=0), axis=1).sum() for points, _ in (*repair.new_pipes, *repair.kept_pipes)]
        self.assertLess(sum(lengths), 11.5)
        ends = {tuple(p[0]) for p, _ in repair.kept_pipes} | {tuple(p[-1]) for p, _ in repair.kept_pipes}
        self.assertTrue({(0.0, 0.0, 0.0), (10.0, 0.0, 0.0)} <= ends)

    def test_tee_inside_a_footing_is_moved_and_all_three_ends_stay_joined(self) -> None:
        network = PipeNetwork(
            {"a": ((0, 0, 0), (4.95, 0, 0), R), "b": ((5.05, 0, 0), (10, 0, 0), R), "c": ((5, 0.05, 0), (5, 6, 0), 0.03)},
            {"tee": (5, 0, 0)}, (("a", "tee"), ("tee", "b"), ("tee", "c")),
        )
        footing = MeshObstacle("footing", box_mesh((4.2, -0.8, -0.15), (5.8, 0.8, 0.15)))
        repair, = self.solve(network, [footing], {"a": ["footing"], "b": ["footing"], "c": ["footing"], "tee": ["footing"]})
        self.assertEqual(repair.status, "CLEARED")
        self.assertIn("tee", repair.removed_ids)
        self.assertEqual((len(repair.new_pipes), len(repair.kept_pipes)), (2, 3))
        self.assertEqual(len(mesh_contacts(all_tubes(repair), footing.triangles)), 0)
        trunk, branch = repair.new_pipes
        self.assertAlmostEqual(branch[1], 0.03)
        gap = surface_distance(np.array([branch[0][-1]]), tube_mesh(trunk[0], 0.001), 1.0)[0]
        self.assertLess(gap, 0.002)

    def test_cut_moves_past_a_neighbour_that_is_too_close(self) -> None:
        neighbour = MeshObstacle("neighbour", box_mesh((3.5, 0.055, -0.05), (4.7, 0.15, 0.05)))
        repair, = self.solve(straight(), [beam(), neighbour], {"p": ["beam"]}, windows_m=(0.4,), margins_m=(0.6,))
        self.assertEqual(repair.status, "CLEARED")
        self.assertLess(min(point[0] for points, _ in repair.new_pipes for point in points), 3.5)

    def test_two_repairs_do_not_use_the_same_space(self) -> None:
        network = PipeNetwork({**straight("p", 0.0).segments, **straight("q", 0.13).segments}, {}, ())
        first, second = self.solve(network, [beam()], {"p": ["beam"], "q": ["beam"]})
        self.assertEqual({first.status, second.status}, {"CLEARED"})
        self.assertEqual(len(mesh_contacts(all_tubes(first), all_tubes(second))), 0)

    def test_valve_is_kept_in_place(self) -> None:
        network = PipeNetwork({"a": ((0, 0, 0), (4, 0, 0), R), "b": ((4.2, 0, 0), (10, 0, 0), R)}, {}, (("a", "valve"), ("valve", "b")))
        valve = MeshObstacle("valve", box_mesh((4, -0.1, -0.1), (4.2, 0.1, 0.1)))
        repair, = self.solve(network, [beam(), valve], {"b": ["beam"]}, windows_m=(2.0,), margins_m=(1.0,))
        self.assertEqual(repair.status, "CLEARED")
        self.assertEqual(repair.removed_ids, frozenset({"b"}))

    def test_two_repairs_on_one_pipe_leave_only_the_untouched_pieces(self) -> None:
        near, far = beam("near", 2.5), beam("far", 7.5)
        repairs = self.solve(straight(), [near, far], {"p": ["near", "far"]})
        self.assertEqual([item.status for item in repairs], ["CLEARED", "CLEARED"])
        kept = sorted(sorted((points[0][0], points[-1][0])) for item in repairs for points, _ in item.kept_pipes)
        self.assertEqual(len(kept), 3)
        self.assertEqual((kept[0][0], kept[-1][1]), (0.0, 10.0))
        self.assertTrue(all(one[1] < two[0] for one, two in zip(kept, kept[1:])))
        for item in repairs:
            for obstacle in (near, far):
                self.assertEqual(len(mesh_contacts(all_tubes(item), obstacle.triangles)), 0)

    def test_open_pipe_end_near_the_clash_keeps_its_place(self) -> None:
        repair, = self.solve(straight(), [beam(x=9.3)], {"p": ["beam"]}, windows_m=(1.0,), margins_m=(1.0,))
        self.assertEqual(repair.status, "CLEARED")
        tips = {point for points, _ in (*repair.new_pipes, *repair.kept_pipes) for point in (points[0], points[-1])}
        self.assertIn((10.0, 0.0, 0.0), tips)

    def test_pipe_without_a_way_round_is_reported_unchanged(self) -> None:
        core = MeshObstacle("core", box_mesh((4.9, -20, -20), (5.1, 20, 20)))
        repair, = self.solve(straight(), [core], {"p": ["core"]}, windows_m=(0.5,), margins_m=(0.6,))
        self.assertEqual((repair.status, repair.new_pipes), ("NOT_CLEARED", ()))


if __name__ == "__main__":
    unittest.main()
