import unittest

import numpy as np

from src.building_repair import surface_clashes
from src.drain_moves import DrainPolicy, move_drains, moved_line, moved_mesh
from src.drain_network import check_fall, fall_of, read_branches
from src.ifc_network import Link
from src.mesh_routing import surface_distance
from tests.test_drain_network import Drains


def solve(drains, *clashes, held=(), **policy):
    return move_drains(drains.report, set(clashes), DrainPolicy(**policy), held=held, jobs=1)


def falls(drains, moves):
    """The fall of every pipe that is not upright after the move, along the flow."""
    (branch, *_) = read_branches(drains.report)
    return {name: moves.drops[name].fall if name in moves.drops else fall_of(moved_line(drains.report.straights[name], moves.heights.get(name, (0, 0))), flow)
            for name, flow in branch.flows.items()}


class MoveDrainsTests(unittest.TestCase):
    def assert_fits(self, drains, moves) -> None:
        """Joined ends still meet, and nothing that moved cuts anything new."""
        report, meshes = drains.report, moves.meshes
        joined = {frozenset((link.first, link.second)) for link in report.links}
        for link in report.links:
            one, two = (np.concatenate(meshes.get(name, [report.elements[name][2]])) for name in (link.first, link.second))
            gap = np.maximum(one.min(axis=(0, 1)) - two.max(axis=(0, 1)), two.min(axis=(0, 1)) - one.max(axis=(0, 1))).max()
            self.assertLess(gap, 0.005, link)
        for name, mesh in ((name, np.concatenate(pieces)) for name, pieces in meshes.items()):
            others = {other: np.concatenate(meshes.get(other, [item[2]])) for other, item in report.elements.items() if other != name and frozenset((name, other)) not in joined and not item[0].startswith("IfcWall")}
            before = surface_clashes({name: report.elements[name][2]}, {other: report.elements[other][2] for other in others})
            self.assertEqual(set(surface_clashes({name: mesh}, others)) - set(before), set())

    def test_tilted_pipe_stays_round(self) -> None:
        drains = Drains().stack()
        line = drains.report.straights["level"]
        ends = (0.0, -0.2)
        mesh, new = moved_mesh(drains.report.elements["level"][2], line, ends).reshape(-1, 3), moved_line(line, ends)
        along = np.subtract(new.end, new.start) / np.linalg.norm(np.subtract(new.end, new.start))
        away = mesh - np.array(new.start)
        at = away @ along
        off = np.linalg.norm(away - at[:, None] * along, axis=1)
        old = np.linalg.norm(drains.report.elements["level"][2].reshape(-1, 3)[:, 1:], axis=1)
        np.testing.assert_allclose(off, old, atol=1e-9)
        self.assertTrue(((np.abs(at) < 1e-9) | (np.abs(at - np.linalg.norm(np.subtract(new.end, new.start))) < 1e-9)).all())

    def test_run_through_a_footing_goes_below_it_with_fall(self) -> None:
        drains = Drains().stack()
        drains.part("footing", "IfcFooting", (2, -1, -0.1), (4, 1, 0.2))
        moves = solve(drains, ("level", "footing"))
        self.assertEqual(moves.left, {})
        self.assertLess(drains.report.straights["level"].start[2] + moves.heights["level"][0], -0.1)
        self.assertGreaterEqual(falls(drains, moves)["level"], 0.01 - 1e-6)
        self.assertLess(falls(drains, moves)["level"], 0.02)
        self.assertEqual({"inlet", "outlet", "elbow 1", "elbow 2"} - moves.heights.keys(), set())
        self.assert_fits(drains, moves)

    def test_level_run_without_a_clash_gets_its_fall(self) -> None:
        drains = Drains().stack()
        moves = solve(drains)
        self.assertAlmostEqual(falls(drains, moves)["level"], 0.011, places=4)  # 1 % and a tenth of it in reserve
        self.assertLess(max(abs(end) for ends in moves.heights.values() for end in ends), 0.08)
        self.assert_fits(drains, moves)

    def test_reserve_does_not_pass_the_steepest_fall(self) -> None:
        drains = Drains().stack(length=2)
        moves = solve(drains, steepest=0.0105)
        self.assertAlmostEqual(falls(drains, moves)["level"], 0.0105, places=5)

    def test_branch_with_enough_fall_and_no_clash_stays(self) -> None:
        self.assertEqual(solve(Drains().stack(0.012)).heights, {})

    def test_drawn_fall_is_kept(self) -> None:
        drains = Drains().stack(0.03)
        drains.part("beam", "IfcBeam", (2.9, -1, -0.2), (3.1, 1, -0.1))
        moves = solve(drains, ("level", "beam"))
        self.assertEqual(moves.left, {})
        self.assertNotEqual(moves.heights, {})
        self.assertAlmostEqual(falls(drains, moves)["level"], fall_of(drains.report.straights["level"]), places=6)

    def test_many_short_pieces_drop_by_length_times_fall(self) -> None:
        drains = Drains()
        drains.pipe("inlet", (0, 0, 0.06), (0, 0, 3))
        drains.fitting("joint 0", (0, 0, 0))
        drains.link("inlet", "joint 0")
        for n in range(30):
            drains.pipe(f"pipe {n}", (0.4 * n + 0.06, 0, 0), (0.4 * n + 0.34, 0, 0))
            drains.fitting(f"joint {n + 1}", (0.4 * n + 0.4, 0, 0))
            drains.link(f"joint {n}", f"pipe {n}", f"joint {n + 1}")
        drains.pipe("outlet", (12, 0, -0.06), (12, 0, -3))
        drains.link("joint 30", "outlet")
        moves = solve(drains)
        self.assertTrue(all(fall >= 0.01 - 1e-6 for fall in falls(drains, moves).values()))
        self.assertAlmostEqual(moves.heights.get("joint 0", (0, 0))[0] - moves.heights["joint 30"][0], 30 * 0.28 * 0.011, places=4)

    def test_fixture_holds_its_end_and_the_pipe_gets_steeper(self) -> None:
        drains = Drains().stack()
        drains.report.links = [link for link in drains.report.links if "inlet" not in (link.first, link.second)]
        drains.part("sink", "IfcFlowTerminal", (-0.5, -0.2, -0.2), (-0.06, 0.2, 0.2), "unknown")
        drains.link("sink", "elbow 1")
        drains.part("beam", "IfcBeam", (5.4, -1, 0), (5.6, 1, 0.3))
        moves = solve(drains, ("level", "beam"))
        self.assertEqual((moves.left, moves.heights.get("elbow 1", (0, 0))), ({}, (0, 0)))
        self.assertGreater(falls(drains, moves)["level"], 0.01)
        self.assert_fits(drains, moves)

    def test_steepest_fall_is_not_passed(self) -> None:
        drains = Drains().stack(length=1)
        drains.part("beam", "IfcBeam", (0.4, -1, -0.3), (0.6, 1, 0.3))
        moves = solve(drains, ("level", "beam"), held={"elbow 1"})
        self.assertEqual([reason for reason, _ in moves.left.values()], ["NO_ROOM_FOR_FALL"])
        self.assertLessEqual(falls(drains, moves)["level"], 0.05 + 1e-6)

    def test_short_pipe_drawn_the_wrong_way_is_not_turned_against_its_fittings(self) -> None:
        """A rigid fitting does not bend with the pipe: from 14 % up to 1 % down the pipe would turn by nine degrees."""
        for drawn, turned in ((-0.1, False), (-0.02, True)):
            drains = Drains().stack(drawn, length=0.4)
            moves = solve(drains)
            line = drains.report.straights["level"]
            slope = lambda line: (line.end[2] - line.start[2]) / 0.28
            change = abs(slope(moved_line(line, moves.heights.get("level", (0.0, 0.0)))) - slope(line))
            self.assertEqual(change > 1e-6, turned, drawn)
            self.assertLessEqual(change, 0.05 + 1e-6)

    def test_long_pipe_drops_with_two_bends(self) -> None:
        for turned in (False, True):
            drains = Drains().stack()
            if turned:  # drawn against the flow
                line = drains.report.straights["level"]
                drains.pipe("level", line.end, line.start)
            drains.part("beam", "IfcBeam", (5.2, -1, -0.3), (5.4, 1, 0.3))
            moves = solve(drains, ("level", "beam"), held={"elbow 1"})
            with self.subTest(turned):
                self.assertEqual((moves.left, moves.heights.get("elbow 1", (0, 0))), ({}, (0, 0)))
                self.assertAlmostEqual(moves.drops["level"].fall, 0.011, places=6)
                self.assertEqual(len(moves.meshes["level"]), 3)
                self.assertLess(moves.heights["elbow 2"][0], -0.35)
                self.assert_fits(drains, moves)

    def test_short_pipe_drops_with_steeper_bends(self) -> None:
        drains = Drains()
        drains.fitting("Floor Drain", (0, 0, 0))
        drains.pipe("short", (0.06, 0, 0), (0.64, 0, 0))
        drains.fitting("elbow 1", (0.7, 0, 0))
        drains.pipe("level", (0.76, 0, 0), (5.94, 0, 0))
        drains.fitting("elbow 2", (6, 0, 0))
        drains.pipe("outlet", (6, 0, -0.06), (6, 0, -3))
        drains.link("Floor Drain", "short", "elbow 1", "level", "elbow 2", "outlet")
        drains.part("footing", "IfcFooting", (0.9, -1, -0.5), (5.5, 1, 0.3), file="structure.ifc")
        moves = solve(drains, ("level", "footing"))
        self.assertEqual(moves.left, {})
        self.assertNotIn("Floor Drain", moves.heights)
        self.assertGreater(np.degrees(moves.drops["short"].angle), 46)
        self.assertLess(np.degrees(moves.drops["short"].angle), 88)
        self.assert_fits(drains, moves)

    def test_steep_pipe_gets_a_drop_when_only_the_main_goes_down(self) -> None:
        """The side branch has to stay above its own footing."""
        drains = Drains().stack()
        drains.report.links = []
        drains.pipe("level", (0.06, 0, 0), (2.94, 0, 0))
        drains.fitting("tee", (3, 0, 0))
        drains.pipe("level 2", (3.06, 0, 0), (5.94, 0, 0))
        drains.link("inlet", "elbow 1", "level", "tee", "level 2", "elbow 2", "outlet")
        drains.pipe("steep", (3, 1.44, 0.5), (3, 0.06, 0.02))
        drains.fitting("elbow 3", (3, 1.5, 0.5))
        drains.pipe("branch", (3, 4.94, 0.55), (3, 1.56, 0.5))
        drains.fitting("elbow 4", (3, 5, 0.55))
        drains.pipe("riser", (3, 5, 0.61), (3, 5, 3))
        drains.link("tee", "steep", "elbow 3", "branch", "elbow 4", "riser")
        drains.part("footing", "IfcFooting", (0.5, -0.3, -0.2), (5.5, 0.3, 0.06), file="structure.ifc")
        drains.part("beam", "IfcBeam", (0.5, -0.3, 0.1), (2.5, 0.3, 0.9), file="structure.ifc")
        drains.part("footing 2", "IfcFooting", (2, 1.6, -0.6), (4, 4.5, 0.4), file="structure.ifc")
        known = [(name, "footing") for name in ("level", "tee", "level 2", "steep")]
        moves = solve(drains, *known)
        self.assertEqual(moves.left, {})
        self.assertLess(moves.heights["tee"][0], -0.2)
        self.assertGreater(min(moves.heights.get("elbow 3", (0, 0))), -0.05)
        self.assertIn("steep", moves.drops)
        self.assert_fits(drains, moves)

    def test_pieces_of_a_drop_follow_each_other(self) -> None:
        drains = Drains().stack()
        drains.part("beam", "IfcBeam", (5.2, -1, -0.3), (5.4, 1, 0.3))
        moves = solve(drains, ("level", "beam"), held={"elbow 1"})
        first, second, offset = moves.meshes["level"]
        ring = lambda mesh, x: mesh.reshape(-1, 3)[np.abs(mesh.reshape(-1, 3)[:, 0] - x) < 0.003][:, 2].mean()
        for piece, x in ((first, first[..., 0].max()), (second, second[..., 0].min())):
            self.assertAlmostEqual(ring(piece, x), ring(offset, x), delta=0.004)
        self.assertAlmostEqual(first[..., 0].max(), offset[..., 0].min(), delta=0.002)
        self.assertAlmostEqual(second[..., 0].min(), offset[..., 0].max(), delta=0.002)

    def test_water_never_climbs(self) -> None:
        drains = Drains().stack()
        drains.part("beam", "IfcBeam", (4, -1, -2), (5, 1, 0))
        moves = solve(drains, ("level", "beam"), held={"elbow 1"})
        self.assertEqual([reason for reason, _ in moves.left.values()], ["NO_ROOM_FOR_FALL"])

    def test_inlet_stays_above_a_pipe_and_the_run_drops_behind_it(self) -> None:
        drains = Drains().stack()
        drains.part("footing", "IfcFooting", (2, -1, -0.1), (4, 1, 1))
        drains.pipe("water", (-1, 0, -0.12), (0.04, 0, -0.12), 0.02, "pressure")
        moves = solve(drains, ("level", "footing"))
        self.assertEqual(moves.left, {})
        self.assertIn("level", moves.drops)
        self.assert_fits(drains, moves)

    def test_held_part_stays(self) -> None:
        drains = Drains().stack()
        self.assertEqual(solve(drains, held={"elbow 1", "elbow 2"}).heights, {})

    def test_drain_in_a_floor_or_roof_stays(self) -> None:
        for name, centre in (("part on top", (0, 0, 3.06)), ("M_Roof Drain:100 mm", (0.1, 0, 3.0)), ("Bodenablauf DN 100", (0.1, 0, 3.0))):
            with self.subTest(name):
                drains = Drains().stack()
                drains.fitting(name, centre)
                drains.link(name, "inlet")
                drains.part("footing", "IfcFooting", (2, -1, -0.02), (3, 1, 0.5), file="structure.ifc")
                drains.part("beam", "IfcBeam", (-1, 0.03, 3.04), (1, 0.2, 3.5), file="structure.ifc")
                moves = solve(drains, ("level", "footing"), (name, "beam"))
                self.assertEqual(set(moves.left), {(name, "beam")})
                self.assertLess(moves.heights["level"][0], 0)
                self.assertFalse(any(moves.heights.get(name, (0, 0))))
                self.assertEqual(moves.heights["inlet"][1], 0)

    def test_part_that_touches_something_without_a_link_stays(self) -> None:
        drains = Drains()
        drains.pipe("alone", (0, 0, 0), (5, 0, 0))
        drains.pipe("down", (5.1, 0, -0.1), (5.1, 0, -3))
        drains.part("basin", "IfcFlowTerminal", (-0.4, -0.2, -0.2), (0, 0.2, 0.2), "unknown")
        moves = solve(drains)
        self.assertEqual(moves.heights["alone"][0], 0)
        self.assertGreaterEqual(-moves.heights["alone"][1], 0.05 - 1e-6)

    def test_upright_pipe_keeps_a_length(self) -> None:
        drains = Drains().stack()
        drains.report.straights["outlet"] = drains.report.straights["outlet"].__class__((6, 0, -0.06), (6, 0, -0.3), "round", 0.1, 0.1, "solid")
        drains.pipe("outlet", (6, 0, -0.06), (6, 0, -0.3))
        drains.fitting("trap", (6, 0, -0.36), kind="IfcFlowTerminal")
        drains.link("outlet", "trap")
        drains.part("footing", "IfcFooting", (2, -1, -0.15), (4, 1, 0.8))
        moves = solve(drains, ("level", "footing"))
        self.assertEqual(len(moves.left), 1)
        self.assertGreaterEqual(0.24 + moves.heights.get("outlet", (0, 0))[0], 0.1 - 1e-6)

    def test_ceiling_is_not_passed(self) -> None:
        drains = Drains().stack()
        drains.part("beam", "IfcBeam", (2.9, -1, -0.02), (3.1, 1, 0.8))
        drains.part("ceiling", "IfcCovering", (-0.5, -2, -0.12), (6.5, 2, -0.1))
        moves = solve(drains, ("level", "beam"))
        self.assertEqual([reason for reason, _ in moves.left.values()], ["NEEDS_LOWER_CEILING"])

    def test_unknown_way_out_moves_as_a_whole(self) -> None:
        drains = Drains()
        drains.pipe("alone", (0, 0, 0), (5, 0, 0))
        drains.part("beam", "IfcBeam", (2.9, -1, 0), (3.1, 1, 0.8))
        moves = solve(drains, ("alone", "beam"))
        self.assertEqual(moves.left, {})
        self.assertEqual(*moves.heights["alone"])

    def test_level_way_past_an_obstacle_is_better_than_a_clash(self) -> None:
        drains = Drains().stack(length=30)
        drains.part("beam", "IfcBeam", (2, -1, 0.03), (28, 1, 2))
        drains.part("lower beam", "IfcBeam", (2, -1, -2), (28, 1, -0.18))
        moves = solve(drains, ("level", "beam"))
        self.assertEqual(moves.left, {})
        self.assertLess(falls(drains, moves)["level"], 0.01)

    def test_vent_on_a_drain_follows(self) -> None:
        drains = Drains().stack()
        drains.fitting("tee", (3, 0, 0.12), service="vent")
        drains.report.straights.pop("level"), drains.report.elements.pop("level"), drains.report.services.pop("level")
        drains.pipe("left", (0.06, 0, 0), (2.94, 0, 0))
        drains.fitting("wye", (3, 0, 0))
        drains.pipe("right", (3.06, 0, 0), (5.94, 0, 0))
        drains.pipe("vent", (3, 0, 0.18), (3, 0, 4), service="vent")
        drains.report.links = [link for link in drains.report.links if "level" not in (link.first, link.second)]
        drains.link("elbow 1", "left", "wye", "right", "elbow 2")
        drains.link("wye", "tee", "vent")
        drains.part("footing", "IfcFooting", (4, -1, -0.1), (5, 1, 0.2))
        moves = solve(drains, ("right", "footing"))
        self.assertEqual(moves.left, {})
        self.assertEqual(moves.heights["tee"], moves.heights["wye"])
        self.assertEqual(moves.heights["vent"], (moves.heights["tee"][0], 0.0))
        self.assert_fits(drains, moves)

    def test_vent_between_two_points_of_a_branch_tilts(self) -> None:
        drains = Drains()
        drains.pipe("inlet", (0, 0, 0.06), (0, 0, 0.44), service="vent")
        drains.fitting("elbow 1", (0, 0, 0))
        drains.pipe("level", (0.06, 0, 0), (5.94, 0, 0))
        drains.fitting("tee", (6, 0, 0))
        drains.pipe("way on", (6.06, 0, 0), (8.94, 0, 0))
        drains.fitting("elbow 2", (9, 0, 0))
        drains.pipe("outlet", (9, 0, -0.06), (9, 0, -3))
        drains.pipe("second vent", (6, 0, 0.06), (6, 0, 0.44), service="vent")
        drains.fitting("vent 1", (0, 0, 0.5), service="vent")
        drains.fitting("vent 2", (6, 0, 0.5), service="vent")
        drains.pipe("loop", (0.06, 0, 0.5), (5.94, 0, 0.5), service="vent")
        drains.link("outlet", "elbow 2", "way on", "tee", "level", "elbow 1", "inlet", "vent 1", "loop", "vent 2", "second vent", "tee")
        moves = solve(drains)
        self.assertEqual(moves.left, {})
        self.assertGreaterEqual(min(falls(drains, moves).values()), 0.01 - 1e-6)
        self.assertLess(max(abs(end) for ends in moves.heights.values() for end in ends), 0.12)
        self.assert_fits(drains, moves)

    def test_upright_pipe_in_a_beam_is_named(self) -> None:
        drains = Drains().stack()
        drains.part("beam", "IfcBeam", (-1, -0.02, 1), (1, 0.3, 1.4))
        self.assertEqual([reason for reason, _ in solve(drains, ("inlet", "beam")).left.values()], ["UPRIGHT"])

    def test_two_branches_do_not_meet(self) -> None:
        drains = Drains().stack()
        drains.pipe("across", (3, -3, -0.2), (3, 3, -0.2))
        drains.pipe("across down", (3, 3.1, -0.3), (3, 3.1, -3))
        drains.part("beam", "IfcBeam", (1, -1, 0), (2, 1, 0.8))
        moves = solve(drains, ("level", "beam"))
        self.assertEqual(moves.left, {})
        self.assert_fits(drains, moves)

class ReviewedContactTests(unittest.TestCase):
    """Contacts that no link tells of must not be pulled apart."""

    def gap(self, drains, moves, one, two) -> float:
        shape = lambda name: np.concatenate(moves.meshes.get(name, [drains.report.elements[name][2]]))
        return float(surface_distance(shape(one).reshape(-1, 3), shape(two), 5.0).min())

    def test_open_end_in_a_sink_of_the_architect_stays(self) -> None:
        for kind in ("IfcFurnishingElement", "IfcBuildingElementProxy", "IfcFlowTerminal"):
            with self.subTest(kind):
                drains = Drains()
                drains.pipe("arm", (0, 0, 0), (2.94, 0, 0), 0.05)
                drains.fitting("elbow", (3, 0, 0))
                drains.pipe("down", (3, 0, -0.06), (3, 0, -3))
                drains.link("arm", "elbow", "down")
                drains.part("sink", kind, (-0.5, -0.3, -0.1), (0.02, 0.3, 0.3), file="arch.ifc")
                drains.part("beam", "IfcBeam", (1.5, -1, -0.02), (1.7, 1, 0.5), file="structure.ifc")
                moves = solve(drains, ("arm", "beam"))
                self.assertEqual(moves.heights.get("arm", (0, 0))[0], 0)

    def side_branch(self, drains, start) -> None:
        drains.pipe("side", start, (3, 3, 0), 0.05)
        drains.fitting("trap", (3, 3.06, 0))
        drains.pipe("up", (3, 3.06, 0.06), (3, 3.06, 1))
        drains.link("side", "trap", "up")
        for name in ("side", "trap", "up"):
            drains.report.file_of[name] = "other.ifc"
        drains.part("footing", "IfcFooting", (1, -1, -0.1), (2, 1, 0.3), file="structure.ifc")

    def test_collector_is_not_pulled_from_a_branch_of_another_file(self) -> None:
        drains = Drains().stack()
        self.side_branch(drains, (3, 0.05, 0))
        self.assertLess(self.gap(drains, solve(drains, ("level", "footing")), "side", "level"), 0.01)

    def test_roof_drain_above_the_end_of_a_pipe_holds_only_that_end(self) -> None:
        drains = Drains()
        drains.part("Roof Drain", "IfcFlowFitting", (-0.02, -0.02, 0.06), (0.02, 0.02, 0.9), "drain")
        drains.pipe("level", (0, 0, 0), (5.94, 0, 0))
        drains.fitting("elbow", (6, 0, 0))
        drains.pipe("outlet", (6, 0, -0.06), (6, 0, -3))
        drains.link("level", "elbow", "outlet")
        drains.part("beam", "IfcBeam", (5, -1, 0), (5.2, 1, 0.5), file="structure.ifc")
        moves = solve(drains, ("level", "beam"))
        self.assertFalse(moves.left)
        self.assertEqual(moves.heights["level"][0], 0)

    def test_tee_is_not_pulled_from_a_branch_of_another_file(self) -> None:
        drains = Drains().stack()
        drains.report.links = []
        drains.pipe("level", (0.06, 0, 0), (2.94, 0, 0))
        drains.fitting("tee", (3, 0, 0))
        drains.pipe("level 2", (3.06, 0, 0), (5.94, 0, 0))
        drains.link("inlet", "elbow 1", "level", "tee", "level 2", "elbow 2", "outlet")
        self.side_branch(drains, (3, 0.06, 0))
        self.assertLess(self.gap(drains, solve(drains, ("level", "footing")), "side", "tee"), 0.01)

    def test_drains_that_touch_without_a_link_go_down_together(self) -> None:
        for unsure in (False, True):
            with self.subTest(unsure=unsure):
                drains = Drains()
                drains.pipe("riser", (0, 0, 0.11), (0, 0, 3))
                drains.fitting("ring", (0, 0, 0.09), 0.04)
                drains.fitting("elbow 1", (0, 0, 0))
                drains.pipe("level", (0.06, 0, 0), (5.94, 0, 0))
                drains.fitting("elbow 2", (6, 0, 0))
                drains.pipe("outlet", (6, 0, -0.06), (6, 0, -3))
                drains.link("riser", "ring")
                drains.link("elbow 1", "level", "elbow 2", "outlet")
                if unsure:
                    drains.report.uncertain.append(Link("ring", "elbow 1", "geometry"))
                drains.part("footing", "IfcFooting", (2, -1, -0.1), (4, 1, 0.3), file="structure.ifc")
                before = self.gap(drains, solve(drains), "ring", "elbow 1")
                moves = solve(drains, ("level", "footing"))
                self.assertEqual(moves.left, {})
                self.assertLess(moves.heights["ring"][0], -0.1)
                self.assertEqual(moves.heights["ring"], moves.heights["elbow 1"])
                self.assertAlmostEqual(self.gap(drains, moves, "ring", "elbow 1"), before, places=6)

    def test_short_riser_below_the_floor_gets_longer(self) -> None:
        """The ring at the floor and the elbow are close to each other, but the pipe between them joins them.  Short pipes are measured a little off plumb."""
        for height, off in ((0.01, 0.0), (0.07, 0.0015)):
            with self.subTest(height=height):
                drains = Drains()
                drains.fitting("elbow 1", (0, 0, 0))
                drains.pipe("stub", (0, 0, 0.06), (off, 0, 0.06 + height))
                drains.part("ring", "IfcFlowFitting", (-0.05, -0.05, 0.06 + height), (0.05, 0.05, 0.065 + height), "drain")
                drains.pipe("level", (0.06, 0, 0), (5.94, 0, 0))
                drains.fitting("elbow 2", (6, 0, 0))
                drains.pipe("outlet", (6, 0, -0.06), (6, 0, -3))
                drains.link("ring", "stub", "elbow 1", "level", "elbow 2", "outlet")
                drains.part("footing", "IfcFooting", (0.5, -1, -0.1), (5.5, 1, 0.3), file="structure.ifc")
                moves = solve(drains, ("level", "footing"))
                self.assertEqual(moves.left, {})
                self.assertNotIn("ring", moves.heights)
                self.assertLess(moves.heights["elbow 1"][0], -0.1)
                self.assertEqual(moves.heights["stub"], (moves.heights["elbow 1"][0], 0))

    def test_riser_that_ends_in_the_floor_slab_goes_on_through_it(self) -> None:
        """Its elbow is drawn in the slab, so that the hole is there already.  A floor further down still stops it."""
        for low, solved in ((-0.03, True), (-0.32, False)):
            with self.subTest(low=low):
                drains = Drains().stack()
                drains.part("slab", "IfcSlab", (-2, -2, low), (0.15, 2, low + 0.12), file="arch.ifc")
                drains.part("footing", "IfcFooting", (0.2, -1, -0.1), (5.9, 1, 0.9), file="structure.ifc")
                moves = solve(drains, ("level", "footing"))
                self.assertEqual(not moves.left, solved)
                if solved:
                    self.assertLess(moves.heights["inlet"][0], -0.12)

    def test_riser_that_stands_on_the_footing_is_named(self) -> None:
        drains = Drains().stack()
        drains.part("footing", "IfcFooting", (-1, -1, -0.4), (7, 1, -0.01), file="structure.ifc")
        drains.part("floor", "IfcSlab", (-1, -1, 0.1), (7, 1, 0.2), file="arch.ifc")
        moves = solve(drains, ("level", "footing"), held={"elbow 2"})
        self.assertEqual(moves.left, {("level", "footing"): ("RISER_ON_FOOTING", ())})


if __name__ == "__main__":
    unittest.main()
