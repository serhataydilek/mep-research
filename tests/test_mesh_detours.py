"""Tests for local repairs of a clashing pipe network."""

from __future__ import annotations

from dataclasses import replace
from itertools import combinations
import unittest
from unittest.mock import patch

import numpy as np

from src.mesh_detours import InlinePart, PipeNetwork, RepairPolicy, _Graph, _nodes_near, _Progress, _rebuild, _regions, _solve, _too_tight, _turned, at_its_end, mesh_gap, box_mesh, mesh_contacts, moved, repair_network, tube_mesh
from src.mesh_routing import MeshObstacle, Port, surface_distance
from src.pipe_fittings import Fitting, FittingSizes

R = 0.05


def beam(name: str = "beam", x: float = 5.0, low_y: float = -3, high_y: float = 3) -> MeshObstacle:
    return MeshObstacle(name, box_mesh((x - 0.1, low_y, -0.15), (x + 0.1, high_y, 0.15)))


def straight(name: str = "p", y: float = 0.0) -> PipeNetwork:
    return PipeNetwork({name: ((0, y, 0), (10, y, 0), R)}, {}, ())


def bodies(network: PipeNetwork) -> list[MeshObstacle]:
    pipes = [MeshObstacle(name, tube_mesh((a, b), r)) for name, (a, b, r) in network.segments.items()]
    return pipes + [MeshObstacle(name, box_mesh(np.subtract(p, 0.06), np.add(p, 0.06))) for name, p in network.fittings.items()]


def line(points) -> PipeNetwork:
    """Pipes p0, p1, ... with an elbow e1, e2, ... at every corner."""
    points = [np.array(point, float) for point in points]
    pipes, last = {}, len(points) - 2
    for n, (one, two) in enumerate(zip(points, points[1:])):
        along = (two - one) / np.linalg.norm(two - one) * R
        pipes[f"p{n}"] = (tuple(one + along * (n > 0)), tuple(two - along * (n < last)), R)
    return PipeNetwork(pipes, {f"e{n}": tuple(points[n]) for n in range(1, last + 1)}, tuple(pair for n in range(1, last + 1) for pair in ((f"p{n - 1}", f"e{n}"), (f"e{n}", f"p{n}"))))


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


class RoomTests(unittest.TestCase):
    def repair(self, room=(), other=()):
        network = replace(straight(), room={"p": room} if room else {})
        (repair,) = repair_network(network, [*bodies(network), beam(), *other], {"p": ["beam"]}, RepairPolicy(), jobs=1)
        return repair

    def gap(self, repair) -> float:
        return min(mesh_gap(tube_mesh(points, radius), beam().triangles, 0.2) for points, radius in repair.new_pipes)

    def test_repair_leaves_room_for_insulation(self) -> None:
        today, wide = self.repair(), self.repair((0.09, 0.06))
        self.assertEqual((today.clearance_m, today.narrow, wide.clearance_m), (0.025, None, 0.09))
        self.assertGreaterEqual(self.gap(wide), 0.089)
        self.assertEqual(len(wide.new_pipes[0][0]), len(today.new_pipes[0][0]))
        self.assertEqual((wide.narrow.new_pipes, wide.clashing_ids, wide.kept_pipes), (today.new_pipes, today.clashing_ids, today.kept_pipes))

    def test_room_is_not_bought_with_a_long_way_through_a_wall(self) -> None:
        edge = 0.9
        hit = MeshObstacle("beam", box_mesh((4.9, -3, -0.15), (5.1, edge, 0.15)))
        other = [MeshObstacle("above", box_mesh((0, -3, 0.32), (10, edge, 0.5))), MeshObstacle("below", box_mesh((0, -3, -0.6), (10, edge, -0.17))), MeshObstacle("wall", box_mesh((0, edge - 0.3, -3), (10, edge - 0.2, 3)), penetrable=True)]
        found = []
        for room in ((), (0.09, 0.06)):
            network = replace(straight(), room={"p": room} if room else {})
            found += repair_network(network, [*bodies(network), hit, *other], {"p": ["beam"]}, RepairPolicy(), jobs=1)
        self.assertEqual((found[0].status, found[0].penetrations), ("CLEARED", ()))
        self.assertEqual((found[1].new_pipes, found[1].penetrations), (found[0].new_pipes, ()))

    def test_fitting_keeps_a_clearance_of_more_than_ten_centimetres(self) -> None:
        elbow = Fitting("elbow", (0, 0, 0), ((-0.1, 0, 0), (0, 0.1, 0)), R, box_mesh((-0.05, -0.05, -0.05), (0.05, 0.05, 0.05)))
        far = Port((5, 5, 5), (1, 0, 0))
        for gap, tight in ((0.105, ("beam",)), (0.12, ())):
            beside = MeshObstacle("beam", box_mesh((-1, -1, 0.05 + gap), (1, 1, 1)))
            self.assertEqual(_too_tight([elbow], [beside], 0.112, (far, far), 0.1)[0], tight, gap)

    def test_tight_place_keeps_its_repair(self) -> None:
        # Slabs and walls leave a way of a few centimetres round the beam only.
        box = [MeshObstacle("above", box_mesh((0, -3, 0.32), (10, 3, 0.4))), MeshObstacle("below", box_mesh((0, -3, -0.4), (10, 3, -0.2)))]
        today, wide = self.repair(other=box), self.repair((0.09, 0.06), box)
        self.assertEqual(today.status, "CLEARED")
        self.assertEqual((wide.status, wide.new_pipes, wide.clearance_m), (today.status, today.new_pipes, today.clearance_m))


class MeshGapTests(unittest.TestCase):
    def test_gap_is_exact_where_no_corner_is_near(self) -> None:
        block = box_mesh((-0.5, -0.5, -0.5), (0.5, 0.5, 0))
        turn = np.array(((1, 0, 0), (0, 0.8, -0.6), (0, 0.6, 0.8)))
        for name, other, gap in (
            ("rod over a face", tube_mesh([(-2, 0.1, 0.051), (2, 0.1, 0.051)], 0.05 * np.cos(np.pi / 12)), 0.001),
            ("two edges", box_mesh((-0.1, -3, 0), (0.1, 3, 0.2)) @ np.array(((0.8, 0, -0.6), (0, 1, 0), (0.6, 0, 0.8))).T + (0, 0, 0.11), 0.05),
            ("corner over a face", box_mesh((0, 0, 0), (0.2, 0.2, 0.2)) @ turn.T + (0, 0, 0.02), 0.02),
        ):
            with self.subTest(name=name):
                other = other - (0, 0, other[..., 2].min() - gap)
                self.assertAlmostEqual(mesh_gap(block, other, 0.1), gap, places=6)
                self.assertAlmostEqual(mesh_gap(other, block, 0.1), gap, places=6)
        self.assertEqual(mesh_gap(block, box_mesh((-0.1, -0.1, -0.1), (0.1, 0.1, 0.1)), 0.1), 0.0)
        self.assertEqual(mesh_gap(block, box_mesh((-0.1, -0.1, -0.3), (0.1, 0.1, -0.1)), 0.1), 0.0)
        self.assertEqual(mesh_gap(block, box_mesh((3, 3, 3), (4, 4, 4)), 0.1), 0.1)


class FittingCase(unittest.TestCase):
    """Routes with elbows and tees of real size: 0.12 m from corner to pipe end for the 0.1 m pipe."""

    sizes = FittingSizes(elbows={R: (0.12, 0.065), 0.03: (0.08, 0.04)}, tees={(R, R): (0.15, 0.15), (R, 0.03): (0.13, 0.12)}, reducers={(0.03, R): 0.1})

    def solve(self, network: PipeNetwork, others: list[MeshObstacle], hits: dict, report=None, sizes: FittingSizes | None = None, **options):
        parts = [*network.segments, *network.fittings, *network.inline, *(name for item in network.inline.values() for name in item.members)]
        network = replace(network, sizes={name: sizes or self.sizes for name in parts})
        valves = [MeshObstacle(name, item.triangles) for name, item in network.inline.items()]
        return repair_network(network, [*bodies(network), *valves, *others], hits, RepairPolicy(**options), jobs=1, report=report)

    def check(self, repair, others) -> None:
        self.assertEqual(repair.status, "CLEARED", repair.reasons)
        for item in repair.fittings:
            for other in others:
                self.assertGreaterEqual(mesh_gap(item.triangles, other.triangles, 0.5), repair.clearance_m - 1e-9)
        for a, b, radius in repair.straights:
            self.assertGreater(np.linalg.norm(np.subtract(b, a)), 1e-4)


class FittingRouteTests(FittingCase):
    def test_every_corner_has_an_elbow(self) -> None:
        repair, = self.solve(straight(), [beam()], {"p": ["beam"]})
        self.check(repair, [beam()])
        corners = sum(len(points) - 2 for points, _ in repair.new_pipes)
        self.assertEqual([item.kind for item in repair.fittings], ["elbow"] * corners)
        self.assertEqual(len(repair.straights), corners + 1)
        for points, _ in repair.new_pipes:
            self.assertGreaterEqual(np.linalg.norm(np.diff(points, axis=0), axis=1)[1:-1].min(), 0.24 - 1e-6)

    def test_branch_has_a_tee_away_from_the_corners(self) -> None:
        network = PipeNetwork({"a": ((0, 0, 0), (4.95, 0, 0), R), "b": ((5.05, 0, 0), (10, 0, 0), R), "c": ((5, 0.05, 0), (5, 5, 0), 0.03)}, {"t": (5, 0, 0)}, (("a", "t"), ("t", "b"), ("t", "c")))
        block = MeshObstacle("block", box_mesh((4.7, -0.3, -0.2), (5.3, 0.3, 0.2)))
        repair, = self.solve(network, [block], {"t": ["block"], "a": ["block"], "b": ["block"], "c": ["block"]})
        self.check(repair, [block])
        tee, = (item for item in repair.fittings if item.kind == "tee")
        for elbow in (item for item in repair.fittings if item.kind == "elbow" and item.radius_m == R):
            self.assertGreaterEqual(np.linalg.norm(np.subtract(elbow.centre, tee.centre)), 0.25 - 1e-6)

    def test_few_bends_pass_may_use_as_many_bends_as_the_pipe_already_has(self) -> None:
        """The pipe goes up and down again through a wall.  Going round the wall takes four bends too, more than a simple route has."""
        network = line([(0, 0, 0), (4.4, 0, 0), (4.4, 0, 1), (5.6, 0, 1), (5.6, 0, 0), (10, 0, 0)])
        wall, said = MeshObstacle("wall", box_mesh((4.9, -0.4, -3), (5.1, 3, 3))), []
        repair, = self.solve(network, [wall], {"p2": ["wall"]}, said.append)
        self.check(repair, [wall])
        self.assertEqual(sum(item.kind == "elbow" for item in repair.fittings), 4)
        self.assertIn("few bends", said[-1])

    def test_thinner_end_gets_a_reducer(self) -> None:
        network = PipeNetwork({"a": ((0, 0, 0), (4.95, 0, 0), R), "b": ((5.05, 0, 0), (10, 0, 0), 0.03)}, {"r": (5, 0, 0)}, (("a", "r"), ("r", "b")))
        repair, = self.solve(network, [beam()], {"r": ["beam"], "a": ["beam"], "b": ["beam"]})
        self.check(repair, [beam()])
        self.assertEqual(sum(item.kind == "reducer" for item in repair.fittings), 1)

    def test_route_moves_away_when_only_the_elbow_is_too_close(self) -> None:
        wide = replace(self.sizes, elbows={R: (0.12, 0.11)})
        repair, = self.solve(straight(), [beam()], {"p": ["beam"]}, sizes=wide)
        self.check(repair, [beam()])
        self.assertLessEqual(repair.minimum_gap_m, min(mesh_gap(item.triangles, beam().triangles, 0.5) for item in repair.fittings) + 1e-9)

    def test_no_room_for_the_elbows(self) -> None:
        """The way round exists for a bare pipe, but its corners are too close to each other."""
        tunnel = [MeshObstacle("low", box_mesh((-20, -20, -20), (20, 20, -0.3))), MeshObstacle("high", box_mesh((-20, -20, 0.3), (20, 20, 20))),
                  MeshObstacle("left", box_mesh((-20, 0.28, -0.3), (20, 20, 0.3))), MeshObstacle("right", box_mesh((-20, -20, -0.3), (20, -0.1, 0.3)))]
        block = MeshObstacle("block", box_mesh((4.9, -0.1, -0.3), (5.1, 0.1, 0.3)))
        options = dict(windows_m=(1.0,), margins_m=(0.6,), last_searches=())
        bare, = repair_network(straight(), [*bodies(straight()), *tunnel, block], {"p": ["block"]}, RepairPolicy(**options), jobs=1)
        self.assertEqual(bare.status, "CLEARED")
        repair, = self.solve(straight(), [*tunnel, block], {"p": ["block"]}, **options)
        self.assertEqual((repair.status, repair.new_pipes, repair.fittings), ("NOT_CLEARED", (), ()))

    def test_moved_valve_keeps_off_the_elbows(self) -> None:
        footing = MeshObstacle("footing", box_mesh((3.5, -0.8, -0.15), (4.7, 0.8, 0.15)))
        repair, = self.solve(valve_line(last=True), [footing], {"valve": ["footing"]})
        self.check(repair, [footing])
        part, = repair.placed_parts
        self.assertTrue(any(all(-1e-6 <= (np.subtract(point, a) @ np.subtract(b, a)) / np.linalg.norm(np.subtract(b, a)) <= np.linalg.norm(np.subtract(b, a)) + 1e-6
                                and np.linalg.norm(np.cross(np.subtract(point, a), np.subtract(b, a))) < 1e-6 for point in (part.start, part.end)) for a, b, _ in repair.straights))


class ShiftedRunTests(FittingCase):
    """A run between two corners: up at x = 0, along X, and up again at x = 10."""

    def run_between_corners(self, *, tee: bool = False, valve: bool = False, extra: tuple = ()) -> PipeNetwork:
        segments = {"left": ((0, 0, 3), (0, 0, 0.12), R), "run": ((0.12, 0, 0), (9.88, 0, 0), R), "right": ((10, 0, 0.12), (10, 0, 3), R)}
        fittings, links = {"e1": (0, 0, 0), "e2": (10, 0, 0)}, [("left", "e1"), ("e1", "run"), ("e2", "right")]
        if tee:
            segments |= {"run": ((0.12, 0, 0), (7.85, 0, 0), R), "rest": ((8.15, 0, 0), (9.88, 0, 0), R), "branch": ((8, 0.15, 0), (8, 3, 0), R)}
            fittings["t"] = (8, 0, 0)
            links += [("run", "t"), ("t", "rest"), ("t", "branch"), ("rest", "e2")]
        elif valve:
            segments |= {"run": ((0.12, 0, 0), (7.0, 0, 0), R), "rest": ((7.2, 0, 0), (9.88, 0, 0), R)}
            links += [("run", "valve"), ("valve", "rest"), ("rest", "e2")]
        else:
            links.append(("run", "e2"))
        body = InlinePart((7.0, 0, 0), (7.2, 0, 0), R, box_mesh((7.0, -0.1, -0.1), (7.2, 0.1, 0.1)), ("valve",))
        return PipeNetwork(segments, fittings, tuple(links), inline={"valve": body} if valve else {}, last=frozenset({"valve"}) if valve else frozenset())

    def added(self, repair) -> int:
        """New elbows less removed ones."""
        return sum(item.kind == "elbow" for item in repair.fittings) - len(repair.removed_ids & {"e1", "e2"})

    def test_run_between_two_corners_shifts_without_extra_bends(self) -> None:
        repair, = self.solve(self.run_between_corners(), [beam()], {"run": ["beam"]})
        self.check(repair, [beam()])
        self.assertEqual((self.added(repair), repair.removed_ids), (0, {"left", "e1", "run", "e2", "right"}))
        self.assertEqual({points[0][:2] for points, _ in repair.kept_pipes} | {points[-1][:2] for points, _ in repair.kept_pipes}, {(0, 0), (10, 0)})

    def test_side_branch_shifts_with_the_run(self) -> None:
        """The beam stands upright, so the run moves along its branch, which only gets shorter or longer."""
        post = MeshObstacle("post", box_mesh((4.9, -0.1, -3), (5.1, 0.1, 3)))
        network = self.run_between_corners(tee=True)
        turned = {name: ((a[0], a[2], 0), (b[0], b[2], 0), r) if name in ("left", "right") else (a, b, r) for name, (a, b, r) in network.segments.items()}
        repair, = self.solve(replace(network, segments=turned), [post], {"run": ["post"]})
        self.check(repair, [post])
        self.assertEqual(self.added(repair), 0)
        self.assertEqual(sum(item.kind == "tee" for item in repair.fittings), 1)

    def test_valve_or_second_clash_keeps_its_end_in_place(self) -> None:
        for name, network, others, hits in (
            ("valve", self.run_between_corners(valve=True), [beam()], {"run": ["beam"]}),
            ("second clash", self.run_between_corners(), [beam(), MeshObstacle("wide", box_mesh((9.9, -0.3, 1.0), (10.1, 0.3, 1.2)))], {"run": ["beam"], "right": ["wide"]}),
        ):
            with self.subTest(name=name):
                repair = next(item for item in self.solve(network, others, hits, rounds=1) if "run" in item.clashing_ids)
                self.check(repair, others)
                self.assertEqual((self.added(repair), "e1" in repair.removed_ids, "e2" in repair.removed_ids), (2, True, False))

    def test_shift_with_less_clearance_wins_over_four_bends(self) -> None:
        """Beside the beam there is room for a jump with 25 mm, but the whole run passes under the lids with 10 mm only."""
        lids = [MeshObstacle(f"lid{n}/{k}", box_mesh((low, -3, z0), (high, 3, z1))) for n, (low, high) in enumerate(((0.3, 3), (7, 9.7)))
                for k, (z0, z1) in enumerate(((0.15 + 2 * R + 0.035, 3), (-3, -0.06)))]
        network = self.run_between_corners()
        repair, = self.solve(network, [beam(), *lids], {"run": ["beam"]})
        self.check(repair, [beam(), *lids])
        self.assertEqual((self.added(repair), repair.clearance_m), (0, 0.01))

    def test_one_shift_solves_every_clash_of_its_run(self) -> None:
        others = [beam("one", 3.0), beam("two", 7.0)]
        repair, = self.solve(self.run_between_corners(), others, {"run": ["one", "two"]})
        self.check(repair, others)
        self.assertEqual((self.added(repair), len(repair.spots) >= 2), (0, True))

    def test_walk_passes_fittings_that_sit_on_each_other(self) -> None:
        """A thinner branch: its reducer sits directly on the tee."""
        network = self.run_between_corners(tee=True)
        segments = {**network.segments, "branch": ((8, 0.25, 0), (8, 3, 0), 0.03)}
        links = tuple(link for link in network.links if link != ("t", "branch")) + (("t", "reducer"), ("reducer", "branch"))
        repair, = self.solve(replace(network, segments=segments, fittings={**network.fittings, "reducer": (8, 0.2, 0)}, links=links), [beam()], {"run": ["beam"]})
        self.check(repair, [beam()])
        self.assertLessEqual({"t", "reducer", "e1", "e2"}, repair.removed_ids)
        self.assertLessEqual(self.added(repair), 2)  # the run shifts, only the branch has to follow

    def test_shift_that_would_clash_leaves_the_local_repair(self) -> None:
        """Solid blocks around the rest of the run leave room only next to the beam."""
        spans = enumerate(((0.2, 3.5), (6.5, 9.8)))
        blocks = [MeshObstacle(f"block{n}/{k}", box_mesh((low, y0, z0), (high, y1, z1))) for n, (low, high) in spans
                  for k, (y0, y1, z0, z1) in enumerate(((-3, 3, 0.15, 3), (-3, 3, -3, -0.15), (-3, -0.15, -0.15, 0.15), (0.15, 3, -0.15, 0.15)))]
        repair, = self.solve(self.run_between_corners(), [beam(), *blocks], {"run": ["beam"]})
        self.check(repair, [beam(), *blocks])
        self.assertEqual((self.added(repair), repair.removed_ids), (4, {"run"}))

    def test_two_runs_on_the_same_riser(self) -> None:
        """Both runs could shift along the riser between them; its points may be used only once."""
        network = PipeNetwork(
            {"riser": ((0, 0, 0.12), (0, 0, 1.38), R), "low": ((0.12, 0, 0), (9, 0, 0), R), "high": ((0.12, 0, 1.5), (9, 0, 1.5), R)},
            {"e1": (0, 0, 0), "e2": (0, 0, 1.5)}, (("riser", "e1"), ("e1", "low"), ("riser", "e2"), ("e2", "high")))
        upper = MeshObstacle("upper", beam().triangles + (0, 0, 1.5))
        repairs = self.solve(network, [beam(), upper], {"low": ["beam"], "high": ["upper"]})
        self.assertEqual([item.status for item in repairs], ["CLEARED"] * 2)
        for item in repairs:
            self.check(item, [beam(), upper])
        gap = min(mesh_gap(tube_mesh(*one), tube_mesh(*two), 1.0) for one in repairs[0].new_pipes for two in repairs[1].new_pipes)
        self.assertGreaterEqual(gap, 0.01 - 1e-9)


class SafeShiftTests(FittingCase):
    """A shift may save bends, but never at the price of a pipe size, the cover of a buried pipe or an unseen clash."""

    def test_wide_pipe_is_not_replaced_by_a_narrow_one(self) -> None:
        thin = 0.03
        risers = {"a": ((0, 0, R), (0, 0, 3), thin), "b": ((6, 0, R), (6, 0, 3), thin)}
        more = {"c": ((0, 0, -R), (0, 0, -3), thin), "d": ((6, 0, -R), (6, 0, -3), thin)}
        links = (("h", "e1"), ("e1", "a"), ("h", "e2"), ("e2", "b"))
        block = MeshObstacle("beam", box_mesh((2.9, -0.1, -0.4), (3.1, 0.1, 0.4)))
        for name, pipes, joined in (("corners", risers, links), ("tees", risers | more, (*links, ("e1", "c"), ("e2", "d")))):
            with self.subTest(ends=name):
                network = PipeNetwork({"h": ((R, 0, 0), (6 - R, 0, 0), R), **pipes}, {"e1": (0, 0, 0), "e2": (6, 0, 0)}, joined)
                repair, = self.solve(network, [block], {"h": ["beam"]})
                self.check(repair, [block])
                self.assertEqual({radius for _, radius in repair.new_pipes}, {R})

    def test_buried_pipe_stays_buried(self) -> None:
        ground = MeshObstacle("ground", box_mesh((-20, -20, -10), (20, 20, 0)))
        for depth, hits in ((0.45, ("p1",)), (0.45, ("p0", "p1", "p2")), (0.3, ("p0", "p1", "p2"))):
            with self.subTest(depth=depth, hits=hits):
                network = replace(line([(0, 0, 2 - depth), (0, 0, -depth), (6, 0, -depth), (6, 0, 2 - depth)]), ground=frozenset({"ground"}))
                block = MeshObstacle("beam", box_mesh((2.9, -0.1, -depth - 0.3), (3.1, 0.1, -depth + 0.3)))
                repairs = self.solve(network, [ground, block], {name: ["beam"] if name == "p1" else ["ground"] for name in hits})
                self.assertIn("CLEARED", [repair.status for repair in repairs if "p1" in repair.clashing_ids] if len(hits) == 1 else ["CLEARED"])
                for repair in repairs:
                    if repair.status == "CLEARED" and "p1" in repair.clashing_ids:
                        self.check(repair, [block])
                        for points, _ in repair.new_pipes:
                            along = np.concatenate([np.linspace(one, two, 50) for one, two in zip(points, points[1:])])
                            self.assertLess(along[(along[:, 0] > 1) & (along[:, 0] < 5), 2].max(), -R)

    def test_obstacle_beyond_the_usual_margin_is_seen(self) -> None:
        network = line([(-3, 0, 0), (3, 0, 0), (3, 4, 0), (-3, 4, 0)])
        block = MeshObstacle("block", box_mesh((2.0, 1, -3), (3.3, 3, 3)))
        for low, high in ((3.36, 3.5), (3.43, 3.6), (3.475, 3.6)):
            with self.subTest(post=low):
                post = MeshObstacle("post", box_mesh((low, 1.9, -3), (high, 2.1, 3)))
                repair, = self.solve(network, [block, post], {"p1": ["block"]})
                self.check(repair, [block, post])
                gap = min(mesh_gap(tube_mesh(*pipe), post.triangles, 0.5) for pipe in repair.new_pipes)
                self.assertGreaterEqual(gap, repair.clearance_m - 0.003)
                self.assertLessEqual(repair.minimum_gap_m, gap + 0.003)

    def test_failed_shift_is_not_blamed_on_the_place_beside_it(self) -> None:
        network = line([(-3, 0, 0), (0, 0, 0), (0, 8, 0), (-3, 8, 0)])
        start, end, radius = network.segments["p1"]
        pipes = {**{name: pipe for name, pipe in network.segments.items() if name != "p1"}, "q1": (start, (0, 3.95, 0), radius), "q2": ((0, 4.05, 0), end, radius)}
        network = PipeNetwork(pipes, {**network.fittings, "c": (0, 4, 0)}, (("p0", "e1"), ("e1", "q1"), ("q1", "c"), ("c", "q2"), ("q2", "e2"), ("e2", "p2")))
        network = replace(network, sizes={name: self.sizes for name in (*network.segments, *network.fittings)})
        walls = [MeshObstacle(name, box_mesh((-9, y - 0.1, -9), (9, y + 0.1, 9))) for name, y in (("near", 2.0), ("far", 6.0))]
        graph, others = _Graph(network), [*bodies(network), *walls]
        seeds = {"q1": _nodes_near(graph, "q1", walls[:1]), "q2": _nodes_near(graph, "q2", walls[1:])}
        for region in _regions(graph, seeds, others, 0.4, 0.025, set()):
            self.assertEqual(_solve((region, others, RepairPolicy(), 0.025, 0.6, frozenset()))[1].clashing_ids, region.clashing)


    def test_header_with_many_branches_does_not_try_every_choice_of_ends(self) -> None:
        """Every choice of 30 ends would fill the memory, and a region with that many ends is not shifted anyway."""
        count, pipes, tees, links = 14, {}, {}, []
        for n in range(count):
            x = 0.2 * n
            tees |= {f"t{n}": (x, 0, 0), f"e{n}": (x, 1, 0)}
            pipes |= {f"b{n}": ((x, R, 0), (x, 1 - 0.02, 0), 0.02), f"c{n}": ((x, 1, 0.02), (x, 1, 3), 0.02)}
            links += [(f"t{n}", f"b{n}"), (f"b{n}", f"e{n}"), (f"e{n}", f"c{n}")]
            if n:
                pipes[f"h{n}"] = ((x - 0.2 + R, 0, 0), (x - R, 0, 0), R)
                links += [(f"t{n - 1}", f"h{n}"), (f"h{n}", f"t{n}")]
        network = PipeNetwork(pipes, tees, tuple(links))
        network = replace(network, sizes={name: self.sizes for name in (*pipes, *tees)})
        block = MeshObstacle("beam", box_mesh((-1, -0.1, -0.1), (4, 0.1, 0.1)))
        graph, tried = _Graph(network), []

        def counted(*args):
            for choice in combinations(*args):
                tried.append(choice)
                yield choice

        with patch("src.mesh_detours.combinations", counted):
            region, = _regions(graph, {f"h{n}": _nodes_near(graph, f"h{n}", [block]) for n in range(1, count)}, [*bodies(network), block], 0.4, 0.025, set())
        self.assertEqual((len(region.ends), region.shifted), (count, ()))
        self.assertLess(len(tried), 100)


    def test_same_search_is_not_run_twice(self) -> None:
        """Away from every valve it makes no difference whether valves may move, so the second pass would only repeat the first."""
        valve, plain = valve_line(last=True), straight("p", y=5.0)
        network = PipeNetwork(valve.segments | plain.segments, {}, valve.links, inline=valve.inline, last=valve.last)
        network = replace(network, sizes={name: self.sizes for name in (*network.segments, *network.inline)})
        shaft = MeshObstacle("shaft", box_mesh((4.9, -20, -20), (5.1, 20, 20)))
        asked, real = [], _solve

        def counted(job):
            asked.append((sorted(job[0].clashing), job[0].nodes, job[2], job[3], job[4]))
            return real(job)

        with patch("src.mesh_detours._solve", counted):
            repair, = repair_network(network, [*bodies(network), shaft], {"p": ["shaft"]}, RepairPolicy(rounds=1), jobs=1)
        self.assertEqual(repair.status, "NOT_CLEARED")
        self.assertTrue(asked)
        self.assertEqual([item for n, item in enumerate(asked) if item in asked[:n]], [])


class EquipmentEndTests(FittingCase):
    unit = MeshObstacle("unit", box_mesh((-0.3, -0.09, -0.09), (0.13, 0.09, 0.09)))

    def test_fitting_may_touch_equipment_only_near_the_end_in_it(self) -> None:
        elbow = Fitting("elbow", (0.145, 0, 0), ((0.025, 0, 0), (0.145, 0.12, 0)), R, np.empty((0, 3, 3)))
        for tip, clearance, allowed in (((0, 0, 0), 0.025, True), ((0, 0, 0), 0.01, False), ((0.145, 0.165, 0), 0.025, False)):
            with self.subTest(tip=tip, clearance=clearance):  # the last end is near the elbow but not in the unit
                self.assertIs(at_its_end(elbow, [tip], self.unit.triangles, clearance), allowed)

    def test_search_uses_the_limit_of_the_final_check(self) -> None:
        """That is the largest clearance of the settings, also while a smaller one is tried.  Here every elbow touches the unit too far from the end."""
        network = line([(0, 0, 0), (1, 0, 0), (1, 3, 0)])
        network = replace(network, links=(("unit", "p0"), *network.links))
        block = MeshObstacle("block", box_mesh((0.3, -3, -3), (1.3, 1, 3)))
        with patch("src.mesh_detours.at_its_end", side_effect=at_its_end) as asked:
            repair, = self.solve(network, [self.unit, block], {"p0": ["block"], "e1": ["block"], "p1": ["block"]}, clearances_m=(0.025, 0.01))
        self.assertEqual({call.args[3] for call in asked.call_args_list}, {0.025})
        self.assertEqual((repair.status, repair.reasons, repair.blocked_by), ("NOT_CLEARED", ("NO_ROOM_FOR_FITTING",), ("unit",)))


class InsulationTests(FittingCase):
    def test_own_insulation_is_no_obstacle(self) -> None:
        """Insulation goes with its pipe.  The one of another pipe is still in the way."""
        sleeve = lambda name, y: MeshObstacle(name, tube_mesh(((-0.0, y, 0), (10, y, 0)), R + 0.04), penetrable=True)
        network = replace(straight(), covers={"p": frozenset({"own"})})
        repair, = self.solve(network, [beam(), sleeve("own", 0.0)], {"p": ["beam"]})
        plain, = self.solve(straight(), [beam()], {"p": ["beam"]})
        self.check(repair, [beam()])
        self.assertEqual((repair.penetrations, repair.new_pipes), ((), plain.new_pipes))
        other = straight("q", 0.5)
        both = PipeNetwork(network.segments | other.segments, {}, (), covers={"p": frozenset({"own"}), "q": frozenset({"other"})})
        repair, = self.solve(both, [beam(), sleeve("own", 0.0), sleeve("other", 0.5)], {"p": ["beam"]})
        self.assertEqual(repair.status, "CLEARED")
        self.assertNotIn("own", {item.obstacle_id for item in repair.penetrations})


class NeighbourTests(FittingCase):
    """A repair that shifted along a riser holds the place where a second repair has to cut it."""

    def setUp(self) -> None:
        segments = {"riser": ((0, 0, 0.12), (0, 0, 1.08), R), "low": ((0.12, 0, 0), (9, 0, 0), R), "high": ((0.12, 0, 1.2), (9, 0, 1.2), R)}
        network = PipeNetwork(segments, {"e1": (0, 0, 0), "e2": (0, 0, 1.2)}, (("riser", "e1"), ("e1", "low"), ("riser", "e2"), ("e2", "high")))
        network = replace(network, sizes={name: self.sizes for name in (*segments, "e1", "e2")})
        self.post = MeshObstacle("post", box_mesh((-0.1, 0.03, 1.1), (0.3, 0.3, 3)))  # beside the upper corner
        self.others, self.policy = [*bodies(network), beam(), self.post], RepairPolicy()
        graph = _Graph(network)
        seeds = {"low": _nodes_near(graph, "low", [beam()]), "high": _nodes_near(graph, "high", [self.post]), "e2": _nodes_near(graph, "e2", [self.post])}
        self.progress = _Progress(graph, self.others, seeds, self.policy, None, None)
        region, = _regions(graph, {"low": seeds["low"]}, self.others, 0.4, 0.01, set())
        shifted = min(region.shifted, key=lambda item: -len(item.nodes))
        self.progress.add(shifted, _rebuild((shifted, [item for item in self.others if item is not self.post], self.policy, 0.01, 0.6, frozenset()), simple=True))
        self.searches = [(frozenset(), 0.4, 0.6, self.policy, self.policy.clearances_m)]

    def test_both_are_solved_in_another_order(self) -> None:
        self.progress.search(self.searches)
        self.assertEqual(set(self.progress.open), {"high", "e2"})
        self.progress.solve_with_neighbours(self.searches)
        self.assertEqual(self.progress.open, {})
        repairs = [repair for repair, *_ in self.progress.repairs.values()]
        self.assertEqual(frozenset().union(*(item.clashing_ids for item in repairs)), {"low", "high", "e2"})
        for item in repairs:
            self.check(item, [beam(), self.post])

    def test_clash_on_the_way_of_a_shift_counts_as_solved(self) -> None:
        """The riser had been set aside in this search, but the accepted repair replaces the clashing piece of it."""
        graph = self.progress.graph
        region, repair = self.progress.repairs[0][1], self.progress.repairs[0][0]
        seeds = {"low": self.progress.seeds["low"], "riser": [graph.span["riser"][0]]}
        progress = _Progress(graph, self.others, seeds, self.policy, None, None)
        progress.add(region, repair)
        self.assertEqual((progress.open, progress.repairs[0][0].clashing_ids, len(progress.repairs[0][0].spots)), ({}, {"low", "riser"}, sum(map(len, seeds.values()))))

    def test_order_that_leaves_more_parts_open_is_undone(self) -> None:
        """Three parts with one point each are worse than one part with many."""
        progress = self.progress
        progress.open = {"high": list(range(*progress.graph.span["high"]))[:12]}
        before = dict(progress.repairs), dict(progress.open)

        def swap(self, *_) -> None:
            self.open = {"high": [1], "e2": [2], "low": [3]}

        with patch.object(_Progress, "search", swap):
            progress.solve_with_neighbours(self.searches)
        self.assertEqual((progress.repairs, progress.open), before)

    def test_worse_order_is_undone(self) -> None:
        before = dict(self.progress.repairs), dict(self.progress.open)
        with patch.object(_Progress, "search", lambda *_: None):
            self.progress.solve_with_neighbours(self.searches)
        self.assertEqual((self.progress.repairs, self.progress.open), before)


class TurnedValveTests(unittest.TestCase):
    def test_valve_follows_the_pipe_and_keeps_its_handle_up(self) -> None:
        # A body along X with a mark at its start and a handle on top.
        mark, handle = box_mesh((3.9, -0.01, -0.01), (4.0, 0.01, 0.01)), box_mesh((4.09, -0.01, 0.1), (4.11, 0.01, 0.2))
        body = InlinePart((3.9, 0, 0), (4.3, 0, 0), R, np.concatenate([mark, handle]), ("valve",))
        for along in ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1), (0.6, 0.8, 0)):
            with self.subTest(along=along):
                along, centre = np.array(along, float), np.array((1.0, 2.0, 3.0))
                turned = moved(body.triangles, _turned(body, centre, along, 0.0))
                np.testing.assert_allclose(turned[:12].mean(axis=(0, 1)), centre - 0.15 * along, atol=1e-9)
                if along[2] == 0:
                    np.testing.assert_allclose(turned[12:].mean(axis=(0, 1)), centre + (0, 0, 0.15), atol=1e-9)
        rolled = moved(body.triangles, _turned(body, np.zeros(3), np.array((1.0, 0, 0)), np.pi / 2))
        np.testing.assert_allclose(np.abs(rolled[12:].mean(axis=(0, 1))), (0, 0.15, 0), atol=1e-9)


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

    def test_place_where_two_searches_meet_is_not_an_end(self) -> None:
        """Otherwise the repair gets a branch that leads to nothing."""
        for apart in np.arange(0.9, 1.5, 0.05):
            with self.subTest(apart=round(float(apart), 2)):
                network, beams = straight(), [beam("one", 4.0), beam("two", 4.0 + apart)]
                graph = _Graph(network)
                for region in _regions(graph, {"p": _nodes_near(graph, "p", beams)}, [*bodies(network), *beams], 0.4, 0.025, set()):
                    along = [graph.position[node][0] for node in region.nodes]
                    self.assertEqual(sorted(end.port.position[0] for end in region.ends), [min(along), max(along)])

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

    def assert_on_a_pipe(self, part, pipe) -> None:
        points = [np.asarray(point) for point in pipe[0]]
        for tip in (part.start, part.end):
            self.assertLess(min(np.linalg.norm(np.cross(b - a, tip - a)) / np.linalg.norm(b - a) + max(0, -(tip - a) @ (b - a), (tip - b) @ (b - a))
                                for a, b in zip(points, points[1:])), 0.001)

    def test_valve_moves_with_its_pipe(self) -> None:
        network, footing = valve_line(last=True), MeshObstacle("footing", box_mesh((3.5, -0.8, -0.15), (4.7, 0.8, 0.15)))
        valve = MeshObstacle("valve", network.inline["valve"].triangles)
        repair, = self.solve(network, [footing, valve], {"a": ["footing"], "b": ["footing"], "valve": ["footing"]})
        self.assertEqual(repair.status, "CLEARED", repair.reasons)
        self.assertEqual(repair.removed_ids, {"a", "b", "valve", "reducer"})
        part, = repair.placed_parts
        self.assertEqual((part.part_id, part.members), ("valve", ("valve", "reducer")))
        np.testing.assert_allclose(moved(network.inline["valve"].triangles, np.array(part.matrix)), part.triangles, atol=1e-6)
        self.assertAlmostEqual(np.linalg.norm(np.subtract(part.end, part.start)), 0.2, places=6)
        self.assert_on_a_pipe(part, repair.new_pipes[0])
        self.assertEqual(len(mesh_contacts(part.triangles, footing.triangles)), 0)
        self.assertGreaterEqual(surface_distance(part.triangles.reshape(-1, 3), footing.triangles, 1.0).min(), 0.01)
        self.assertLess(np.linalg.norm(part.triangles.mean(axis=(0, 1)) - np.add(part.start, part.end) / 2), 0.001)
        # The side of the valve that faced the start of the line still does.
        along = lambda point: min(np.linalg.norm(np.subtract(point, other)) for other in repair.new_pipes[0][0][:1])
        first = (0, 0, 0) if repair.new_pipes[0][0][0][0] < 4 else (10, 0, 0)
        near = part.start if along(part.start) < along(part.end) else part.end
        self.assertEqual(near == part.start, first == (0, 0, 0))

    def test_gap_of_a_moved_valve_is_reported_and_kept(self) -> None:
        """A rod passes the flat side of the valve body, away from its corners."""
        network, footing = valve_line(last=True), MeshObstacle("footing", box_mesh((3.5, -0.8, -0.15), (4.7, 0.8, 0.15)))
        valve = MeshObstacle("valve", network.inline["valve"].triangles)
        free, = self.solve(network, [footing, valve], {"valve": ["footing"]})
        part, = free.placed_parts
        top = part.triangles[..., 2].max()
        middle = np.add(part.start, part.end) / 2
        rod = MeshObstacle("rod", tube_mesh([(middle[0] - 0.01, -20, top + 0.021), (middle[0] - 0.01, 20, top + 0.021)], 0.02 * np.cos(np.pi / 12)))
        repair, = self.solve(network, [footing, valve, rod], {"valve": ["footing"]})
        self.assertEqual(repair.status, "CLEARED")
        gaps = [mesh_gap(part.triangles, item.triangles, 0.5) for part in repair.placed_parts for item in (rod, footing)]
        self.assertGreaterEqual(min(gaps), repair.clearance_m - 1e-9)
        self.assertLessEqual(repair.minimum_gap_m, min(gaps) + 1e-9)

    def test_lever_of_a_moved_valve_does_not_cut_its_own_pipe(self) -> None:
        for lever in (0.3, 0.45, 0.6):
            for side in (1, -1):
                with self.subTest(lever=lever, side=side):
                    network = valve_line(last=True)
                    handle = box_mesh((4.09, min(0, side * lever), -0.01), (4.11, max(0, side * lever), 0.01))
                    body = replace(network.inline["valve"], triangles=np.concatenate([network.inline["valve"].triangles, handle]))
                    footing = MeshObstacle("footing", box_mesh((3.6, -0.3, -0.15), (4.6, 0.3, 0.15)))
                    repair, = self.solve(replace(network, inline={"valve": body}), [footing, MeshObstacle("valve", body.triangles)], {"valve": ["footing"]}, last_searches=())
                    for part in repair.placed_parts:
                        for points, radius in (*repair.new_pipes, *repair.kept_pipes):
                            for a, b in zip(points, points[1:]):
                                carries = np.linalg.norm(np.cross(np.subtract(b, a), np.subtract(part.start, a))) < 1e-6 * np.linalg.norm(np.subtract(b, a)) and \
                                    0 <= np.dot(np.subtract(part.start, a), np.subtract(b, a)) <= np.dot(np.subtract(b, a), np.subtract(b, a))
                                if not carries:
                                    self.assertEqual(len(mesh_contacts(part.triangles, tube_mesh((a, b), radius))), 0)

    def test_valve_stays_when_the_pipe_can_be_repaired_without_it(self) -> None:
        network = valve_line(last=True)
        repair, = self.solve(network, [beam(), MeshObstacle("valve", network.inline["valve"].triangles)], {"b": ["beam"]})
        self.assertEqual((repair.status, repair.removed_ids, repair.placed_parts), ("CLEARED", {"b"}, ()))

    def branch_with_valve(self) -> PipeNetwork:
        body = InlinePart((5, 0.5, 0), (5, 0.7, 0), 0.03, box_mesh((4.93, 0.5, -0.07), (5.07, 0.7, 0.07)), ("valve",))
        return PipeNetwork(
            {"a": ((0, 0, 0), (4.95, 0, 0), R), "b": ((5.05, 0, 0), (10, 0, 0), R), "c": ((5, 0.05, 0), (5, 0.5, 0), 0.03), "d": ((5, 0.7, 0), (5, 6, 0), 0.03)},
            {"tee": (5, 0, 0)}, (("a", "tee"), ("tee", "b"), ("tee", "c"), ("c", "valve"), ("valve", "d")), inline={"valve": body}, last=frozenset({"valve"}))

    def test_valve_returns_to_its_branch(self) -> None:
        network, footing = self.branch_with_valve(), MeshObstacle("footing", box_mesh((4.2, -0.8, -0.15), (5.8, 0.9, 0.15)))
        valve = MeshObstacle("valve", network.inline["valve"].triangles)
        repair, = self.solve(network, [footing, valve], {name: ["footing"] for name in ("a", "b", "c", "d", "tee", "valve")})
        self.assertEqual(repair.status, "CLEARED", repair.reasons)
        part, = repair.placed_parts
        self.assert_on_a_pipe(part, repair.new_pipes[1])
        self.assertEqual(len(mesh_contacts(part.triangles, tube_mesh(*repair.new_pipes[0]))), 0)

    def test_valve_of_the_main_line_does_not_go_on_a_piece_behind_the_tee(self) -> None:
        """All three pipes have one radius: only the split of the ends tells where the valve belongs."""
        body = InlinePart((5.4, 0, 0), (5.6, 0, 0), R, box_mesh((5.4, -0.1, -0.1), (5.6, 0.1, 0.1)), ("valve",))
        network = PipeNetwork(
            {"a": ((0, 0, 0), (4.95, 0, 0), R), "b": ((5.05, 0, 0), (5.4, 0, 0), R), "c": ((5, 0.05, 0), (5, 6, 0), R), "d": ((5.6, 0, 0), (10, 0, 0), R)},
            {"tee": (5, 0, 0)}, (("a", "tee"), ("tee", "b"), ("tee", "c"), ("b", "valve"), ("valve", "d")), inline={"valve": body}, last=frozenset({"valve"}))
        footing = MeshObstacle("footing", box_mesh((4.2, -0.8, -0.15), (5.8, 0.8, 0.15)))
        repair, = self.solve(network, [footing, MeshObstacle("valve", body.triangles)], {name: ["footing"] for name in ("a", "b", "c", "d", "tee", "valve")})
        self.assertEqual(repair.status, "CLEARED", repair.reasons)
        part, = repair.placed_parts
        tee = np.asarray(repair.new_pipes[1][0][-1])
        others = [np.asarray(point) for points, _ in repair.new_pipes for point in (points[0], points[-1]) if point != tuple(tee)]
        far = max(others, key=lambda point: point[0])  # the end towards x = 10
        middle = np.add(part.start, part.end) / 2
        line = next(points for points, _ in repair.new_pipes if tuple(far) in (points[0], points[-1]))
        self.assert_on_a_pipe(part, (line, R))
        chain = np.asarray(line if tuple(far) == line[-1] else line[::-1])
        def along(point):
            total, best = 0.0, (np.inf, 0.0)
            for a, b in zip(chain, chain[1:]):
                length = np.linalg.norm(b - a)
                s = np.clip((point - a) @ (b - a) / length, 0, length)
                best = min(best, (np.linalg.norm(a + (b - a) * s / length - point), total + s))
                total += length
            return best
        if along(tee)[0] < 0.001:
            self.assertGreater(along(middle)[1], along(tee)[1] + 0.1)

    def test_no_straight_piece_for_the_valve(self) -> None:
        network = valve_line(3.5, 6.5, last=True)
        cage = [MeshObstacle(f"wall{n}", box_mesh(*box)) for n, box in enumerate((((2.6, -2, -2), (2.7, 2, -0.3)), ((2.6, -2, 0.3), (2.7, 2, 2)), ((7.3, -2, -2), (7.4, 2, -0.3)), ((7.3, -2, 0.3), (7.4, 2, 2))))]
        block = MeshObstacle("block", box_mesh((4.8, -0.4, -0.4), (5.2, 0.4, 0.4)))
        repair, = self.solve(network, [block, *cage], {"valve": ["block"]}, windows_m=(0.4,), margins_m=(0.6,), last_searches=())
        self.assertEqual((repair.status, repair.reasons, repair.placed_parts), ("NOT_CLEARED", ("NO_ROOM_FOR_VALVE",), ()))

    def test_valve_between_pipes_of_another_size_is_rejected(self) -> None:
        network = valve_line(last=True)
        thick = replace(network, segments={**network.segments, "a": ((0, 0, 0), (4, 0, 0), 0.08)})
        repair, = self.solve(thick, [beam(x=4.1), MeshObstacle("valve", network.inline["valve"].triangles)], {"valve": ["beam"]})
        self.assertEqual((repair.status, repair.reasons), ("NOT_CLEARED", ("VALVE_SIZE",)))

    def test_second_repair_keeps_clear_of_a_placed_valve(self) -> None:
        one = valve_line(last=True)
        second = PipeNetwork({**one.segments, "q": ((0, 0.25, 0), (10, 0.25, 0), R)}, {}, one.links, one.inline, one.last)
        footing = MeshObstacle("footing", box_mesh((3.5, -0.8, -0.15), (4.7, 0.8, 0.15)))
        repairs = self.solve(second, [footing, MeshObstacle("valve", one.inline["valve"].triangles)], {name: ["footing"] for name in ("a", "b", "valve", "q")})
        self.assertEqual([item.status for item in repairs], ["CLEARED"] * 2)
        part, = [part for item in repairs for part in item.placed_parts]
        other, = [item for item in repairs if not item.placed_parts]
        self.assertEqual(len(mesh_contacts(part.triangles, all_tubes(other))), 0)

    def test_fitting_on_a_fixed_part_is_rebuilt_from_the_face(self) -> None:
        """An elbow stands on a pump below it; the pipe leaves it along X, straight into a footing."""
        network = PipeNetwork({"p": ((5.1, 0, 0), (10, 0, 0), R)}, {"elbow": (5, 0, 0)}, (("p", "elbow"), ("elbow", "pump")),
                              faces={("elbow", "pump"): (Port((5, 0, -0.1), (0, 0, 1)), R)}, last=frozenset({"elbow"}))
        pump, footing = MeshObstacle("pump", box_mesh((4.8, -0.2, -0.6), (5.2, 0.2, -0.1))), MeshObstacle("footing", box_mesh((5.0, -0.5, -0.02), (5.6, 0.5, 0.6)))
        self.assertEqual(self.solve(replace(network, faces={}, last=frozenset(), fittings={}), [pump, footing], {"p": ["footing"]})[0].status, "NOT_CLEARED")
        footing = MeshObstacle("footing", box_mesh((5.15, -0.5, -0.3), (5.6, 0.5, 0.4)))
        repair, = self.solve(network, [pump, footing], {"p": ["footing"]})
        self.assertEqual((repair.status, repair.removed_ids), ("CLEARED", {"p", "elbow"}), repair.reasons)
        points = repair.new_pipes[0][0]
        points = points if points[0] == (5, 0, -0.1) else points[::-1]
        np.testing.assert_allclose(np.subtract(points[1], points[0]) / np.linalg.norm(np.subtract(points[1], points[0])), (0, 0, 1), atol=1e-9)
        self.assertEqual(points[0], (5, 0, -0.1))
        for item in (pump, footing):
            self.assertEqual(len(mesh_contacts(all_tubes(repair), item.triangles)), 0)

    def test_part_behind_the_joint_does_not_block_the_pipe(self) -> None:
        """The pipe starts at a reducer that is pushed so far into a tee that the pipe itself touches the tee."""
        links = (("p", "reducer"),)
        tee = MeshObstacle("tee", box_mesh((-0.3, -0.1, -0.1), (0.02, 0.1, 0.1)))
        network = PipeNetwork({"p": ((0, 0, 0), (10, 0, 0), R)}, {}, links)
        options = dict(windows_m=(1.0,), margins_m=(1.0,), last_searches=())
        self.assertEqual(self.solve(network, [tee, beam(x=1.0)], {"p": ["beam"]}, **options)[0].status, "NOT_CLEARED")
        repair, = self.solve(replace(network, behind={"reducer": frozenset({"tee"})}), [tee, beam(x=1.0)], {"p": ["beam"]}, **options)
        self.assertEqual(repair.status, "CLEARED", repair.reasons)

    def test_equipment_that_a_pipe_ends_in_does_not_block_it(self) -> None:
        """The same radiator stands in a second file, without a link."""
        radiator = MeshObstacle("radiator", box_mesh((-0.5, -0.5, -0.5), (0.05, 0.5, 0.5)))
        network = PipeNetwork({"p": ((0, 0, 0), (10, 0, 0), R)}, {}, (("p", "own radiator"),))
        options = dict(windows_m=(1.0,), margins_m=(1.0,), last_searches=())
        self.assertEqual(self.solve(network, [radiator, beam(x=1.0)], {"p": ["beam"]}, **options)[0].status, "NOT_CLEARED")
        repair, = self.solve(replace(network, connected={"p": frozenset({"radiator"})}), [radiator, beam(x=1.0)], {"p": ["beam"]}, **options)
        self.assertEqual(repair.status, "CLEARED", repair.reasons)

    def test_pipe_may_leave_the_radiator_it_runs_in(self) -> None:
        """The pipe ends deep inside its own radiator: only 0.3 m further on is it outside."""
        radiator = MeshObstacle("radiator", box_mesh((-0.5, -0.5, -0.5), (0.3, 0.5, 0.5)))
        network = PipeNetwork({"p": ((0, 0, 0), (10, 0, 0), R)}, {}, (("p", "radiator"),))
        options = dict(windows_m=(1.0,), margins_m=(1.0,), last_searches=())
        repair, = self.solve(network, [radiator, beam(x=1.0)], {"p": ["beam"]}, **options)
        self.assertEqual((repair.status, repair.penetrations), ("CLEARED", ()), repair.reasons)
        inside = [tuple(point) for points, _ in repair.new_pipes for point in points if point[0] < 0.3 and max(abs(point[1]), abs(point[2])) < 0.5]
        self.assertEqual(inside, [(0.0, 0.0, 0.0)])
        through = MeshObstacle("plate", box_mesh((0.35, -0.4, -0.4), (0.4, 0.4, 0.4)))  # the only way is a long run inside the radiator
        repair, = self.solve(network, [radiator, through], {"p": ["plate"]}, **options)
        self.assertEqual((repair.status, repair.reasons), ("NOT_CLEARED", ("LONGER_IN_WALL",)))

    def test_pipe_in_the_ground_may_be_rerouted_in_the_ground(self) -> None:
        ground = MeshObstacle("ground", box_mesh((-20, -20, -20), (20, 20, 20)))
        options = dict(windows_m=(1.0,), margins_m=(1.0,), last_searches=())
        self.assertEqual(self.solve(straight(), [ground, beam()], {"p": ["beam"]}, **options)[0].status, "NOT_CLEARED")
        repair, = self.solve(replace(straight(), ground=frozenset({"ground"})), [ground, beam()], {"p": ["beam"]}, **options)
        self.assertEqual((repair.status, repair.penetrations), ("CLEARED", ()))
        self.assertEqual(len(mesh_contacts(all_tubes(repair), beam().triangles)), 0)

    def test_pipe_does_not_leave_the_ground_through_its_surface(self) -> None:
        ground = MeshObstacle("ground", box_mesh((-20, -20, -20), (20, 20, 0.12)))
        network = replace(straight(), ground=frozenset({"ground"}))
        deep = MeshObstacle("beam", box_mesh((4.9, -20, -20), (5.1, 20, 0.1)))  # the only way is over the beam, out of the ground
        repair, = self.solve(network, [ground, deep], {"p": ["beam"]}, windows_m=(1.0,), margins_m=(1.0,))
        self.assertEqual((repair.status, repair.reasons, repair.blocked_by), ("NOT_CLEARED", ("LEAVES_THE_GROUND",), ("ground",)))

    def test_ground_still_blocks_a_pipe_outside_it(self) -> None:
        ground = MeshObstacle("ground", box_mesh((-20, -20, -20), (20, 20, -0.2)))
        repair, = self.solve(replace(straight(), ground=frozenset({"ground"})), [ground, beam()], {"p": ["beam"]})
        self.assertEqual(repair.status, "CLEARED")
        self.assertEqual(len(mesh_contacts(all_tubes(repair), ground.triangles)), 0)

    def pipe_in_a_wall(self) -> tuple[PipeNetwork, MeshObstacle]:
        """The pipe starts at an elbow inside a wall and leaves the wall at x = 0.25."""
        network = PipeNetwork({"p": ((0, 0, 0), (10, 0, 0), R)}, {}, (("p", "elbow"),))
        return network, MeshObstacle("wall", box_mesh((-0.1, -5, -5), (0.25, 5, 5)), penetrable=True)

    def test_pipe_may_stay_in_its_wall(self) -> None:
        network, wall = self.pipe_in_a_wall()
        repair, = self.solve(network, [wall, beam(x=1.0)], {"p": ["beam"]}, windows_m=(1.0,), margins_m=(1.0,))
        self.assertEqual((repair.status, repair.reasons), ("CLEARED", ()))
        self.assertIn((0.0, 0.0, 0.0), {point for points, _ in repair.new_pipes for point in (points[0], points[-1])})
        crossing, = repair.penetrations
        self.assertEqual(crossing.obstacle_id, "wall")
        self.assertTrue(0.25 <= crossing.length_m <= 0.55, crossing)

    def test_pipe_may_not_run_further_in_the_wall(self) -> None:
        network, wall = self.pipe_in_a_wall()
        plate = MeshObstacle("plate", box_mesh((0.3, -1, -1), (0.32, 1, 1)))
        repair, = self.solve(network, [wall, plate], {"p": ["plate"]}, windows_m=(1.0,), margins_m=(1.5,), clearances_m=(0.01,))
        self.assertEqual((repair.status, repair.reasons), ("NOT_CLEARED", ("LONGER_IN_WALL",)))

    def test_what_blocks_an_end_is_named(self) -> None:
        block = MeshObstacle("block", box_mesh((-0.1, -0.3, -0.3), (0.3, 0.3, 0.3)))
        network = PipeNetwork({"p": ((0, 0, 0), (10, 0, 0), R)}, {}, (("p", "elbow"),))
        repair, = self.solve(network, [block, beam(x=1.0)], {"p": ["beam"]}, windows_m=(1.0,), margins_m=(1.0,))
        self.assertEqual((repair.reasons, repair.blocked_by), (("END_BLOCKED",), ("block",)))

    def test_fine_search_finds_a_narrow_gap(self) -> None:
        """A core closes the whole space except for a slot of 13 cm; a grid of 5 cm misses its middle."""
        low, high = 0.21, 0.34
        core = [MeshObstacle(f"core{n}", box_mesh(*box)) for n, box in enumerate((
            ((4.9, -20, -20), (5.1, low, 20)), ((4.9, high, -20), (5.1, 20, 20))))]
        options = dict(windows_m=(1.0,), margins_m=(1.0,), clearances_m=(0.01,))
        repair, = self.solve(straight(), core, {"p": ["core0"]}, last_searches=(), **options)
        self.assertEqual(repair.status, "NOT_CLEARED")
        repair, = self.solve(straight(), core, {"p": ["core0"]}, **options)
        self.assertEqual(repair.status, "CLEARED", repair.reasons)
        for item in core:
            self.assertEqual(len(mesh_contacts(all_tubes(repair), item.triangles)), 0)

    def test_clash_blocked_by_a_neighbouring_repair_says_so(self) -> None:
        """The wide block needs more room on the pipe than the first repair left."""
        block = MeshObstacle("block", box_mesh((5.55, -0.6, -0.6), (6.6, 0.6, 0.6)))
        graph = _Graph(straight())
        near = lambda x: min(range(len(graph.position)), key=lambda n: abs(graph.position[n][0] - x))
        taken = set(range(near(4.5), near(5.5) + 1))
        region, = _regions(graph, {"p": [near(6.0)]}, [*bodies(straight()), block], 0.4, 0.025, taken)
        self.assertTrue(region.beside)
        self.assertEqual(_rebuild((region, [], RepairPolicy(), 0.025, 0.5, frozenset())).reasons, ("BESIDE_ANOTHER_REPAIR",))

    def test_coarse_search_helps_a_thin_pipe_with_a_long_way_round(self) -> None:
        network = PipeNetwork({"p": ((0, 0, 0), (10, 0, 0), 0.006)}, {}, ())
        slab = MeshObstacle("slab", box_mesh((4.4, -1.2, -1.2), (5.6, 1.2, 1.2)))
        options = dict(windows_m=(1.0,), margins_m=(1.4,), clearances_m=(0.01,), maximum_nodes=100_000)
        repair, = self.solve(network, [slab], {"p": ["slab"]}, last_searches=(), **options)
        self.assertEqual((repair.status, repair.reasons), ("NOT_CLEARED", ("SEARCH_LIMIT",)))
        repair, = self.solve(network, [slab], {"p": ["slab"]}, last_searches=((1.0, 1.5, 0.1, 100_000),), **options)
        self.assertEqual(repair.status, "CLEARED", repair.reasons)
        self.assertGreaterEqual(repair.minimum_gap_m, 0.007)
        self.assertEqual(len(mesh_contacts(all_tubes(repair), slab.triangles)), 0)

    def test_coarse_search_also_helps_beside_another_repair(self) -> None:
        """With the wide window the pipe is cut by the repair at the far beam; that says nothing about the narrow one."""
        network = PipeNetwork({"p": ((0, 0, 0), (12, 0, 0), 0.006)}, {}, ())
        slab, far = MeshObstacle("slab", box_mesh((4.4, -1.2, -1.2), (5.6, 1.2, 1.2))), beam("far", 7.6)
        with patch.object(_Progress, "solve_with_neighbours"):  # it would find the way as well, with much more work
            repairs = self.solve(network, [slab, far], {"p": ["slab", "far"]}, windows_m=(0.4, 2.5), margins_m=(1.4, 1.4), clearances_m=(0.01,), maximum_nodes=2_400_000,
                                 last_searches=((1.0, 1.5, 0.1, 100_000),))
        self.assertEqual([(item.status, item.reasons) for item in repairs], [("CLEARED", ())] * 2)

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
