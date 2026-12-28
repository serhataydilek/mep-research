import unittest

import numpy as np

from src.building_repair import surface_clashes
from src.drain_moves import DrainPolicy, move_drains
from src.duct_moves import new_clashes
from src.drain_sidesteps import add_sidesteps
from tests.test_drain_network import Drains


def solve(drains, *clashes):
    policy = DrainPolicy()
    return add_sidesteps(drains.report, move_drains(drains.report, set(clashes), policy, jobs=1), policy)


class SidestepTests(unittest.TestCase):
    def scene(self):
        drains = Drains().stack(0.012)
        drains.part("beam", "IfcBeam", (-1, 0, 1.3), (1, 0.1, 1.7))
        return drains

    def test_upright_pipe_goes_around_a_beam(self) -> None:
        drains = self.scene()
        moves = solve(drains, ("inlet", "beam"))
        self.assertEqual((moves.left, set(moves.sidesteps)), ({}, {"inlet"}))
        first, middle, last, low_bend, high_bend = moves.meshes["inlet"]
        self.assertEqual(surface_clashes({name: mesh for name, mesh in zip("abcde", moves.meshes["inlet"])}, {"beam": drains.report.elements["beam"][2]}), {})
        self.assertLess(moves.sidesteps["inlet"].shift_m, 0.12)
        self.assertLess(middle[..., 1].max(), -0.01 + 1e-6)

    def test_both_ends_stay(self) -> None:
        drains = self.scene()
        pieces = np.concatenate(solve(drains, ("inlet", "beam")).meshes["inlet"]).reshape(-1, 3)
        old = drains.report.elements["inlet"][2].reshape(-1, 3)
        for end in (old[:, 2].min(), old[:, 2].max()):
            near = lambda points: points[np.abs(points[:, 2] - end) < 1e-6]
            np.testing.assert_allclose(near(pieces).min(axis=0), near(old).min(axis=0), atol=1e-3)
            np.testing.assert_allclose(near(pieces).max(axis=0), near(old).max(axis=0), atol=1e-3)

    def test_pieces_follow_each_other(self) -> None:
        drains = self.scene()
        first, middle, last, low_bend, high_bend = solve(drains, ("inlet", "beam")).meshes["inlet"]
        for one, two in ((first, low_bend), (low_bend, middle), (middle, high_bend), (high_bend, last)):
            gap = np.maximum(one.min(axis=(0, 1)) - two.max(axis=(0, 1)), two.min(axis=(0, 1)) - one.max(axis=(0, 1))).max()
            self.assertLess(abs(gap), 0.002)

    def test_other_side_when_one_is_taken(self) -> None:
        drains = self.scene()
        drains.part("column", "IfcColumn", (-1, -0.6, 0), (1, -0.07, 3))
        moves = solve(drains, ("inlet", "beam"))
        self.assertEqual(moves.left, {})
        self.assertGreater(moves.sidesteps["inlet"].aside[1], 0)

    def test_no_room_above_the_beam(self) -> None:
        drains = Drains().stack(0.012)
        drains.part("beam", "IfcBeam", (-1, 0, 2.5), (1, 0.1, 3))
        moves = solve(drains, ("inlet", "beam"))
        self.assertEqual(([reason for reason, _ in moves.left.values()], moves.sidesteps), (["UPRIGHT"], {}))

    def test_sidestep_does_not_enter_what_the_pipe_passes_already(self) -> None:
        drains = self.scene()
        drains.part("slab", "IfcSlab", (-2, -2, 1.0), (2, 2, 1.25))
        moves = solve(drains, ("inlet", "beam"))
        self.assertEqual(moves.sidesteps, {})

    def test_two_pipes_side_by_side_do_not_meet(self) -> None:
        drains = self.scene()
        drains.pipe("second", (0, -0.16, 0.06), (0, -0.16, 3))
        drains.part("second end", "IfcFlowTerminal", (-0.05, -0.2, 0), (0.05, -0.12, 0.06), "drain")
        drains.link("second", "second end")
        moves = solve(drains, ("inlet", "beam"))
        self.assertEqual(moves.left, {})
        self.assertEqual(surface_clashes({str(n): mesh for n, mesh in enumerate(moves.meshes["inlet"])}, {"second": drains.report.elements["second"][2]}), {})

    def test_moved_end_and_sidestep_together(self) -> None:
        drains = Drains().stack()
        drains.part("beam", "IfcBeam", (-1, 0, 1.3), (1, 0.1, 1.7))
        drains.part("footing", "IfcFooting", (2, -1, -0.1), (4, 1, 1))
        moves = solve(drains, ("inlet", "beam"), ("level", "footing"))
        self.assertEqual(moves.left, {})
        low = min(mesh[..., 2].min() for mesh in moves.meshes["inlet"])
        self.assertAlmostEqual(low, 0.06 + moves.heights["elbow 1"][0], places=3)

class ExactCheckTests(unittest.TestCase):
    def test_sidestep_makes_no_new_clash_where_there_is_hardly_room(self) -> None:
        """The bends are a little wider than the tube that is used for the search, and only its least clearance fits here."""
        for beside in (0.011, 0.013, 0.05):
            with self.subTest(beside=beside):
                drains, radius = Drains(), 0.15
                drains.pipe("inlet", (0, 0, 0.2), (0, 0, 4), 2 * radius)
                drains.fitting("elbow", (0, 0, 0), 0.6)
                drains.pipe("level", (0.3, 0, 0), (6, 0, -0.072), 2 * radius)
                drains.link("inlet", "elbow", "level")
                drains.part("beam", "IfcBeam", (-1, radius - 0.03, 2), (1, radius + 0.3, 2.3))
                drains.part("wall a", "IfcColumn", (radius + 0.03, -1, 0.5), (radius + 0.1, 1, 3.8))
                drains.part("wall b", "IfcColumn", (-radius - 0.1, -1, 0.5), (-radius - 0.03, 1, 3.8))
                drains.part("block", "IfcFlowSegment", (-0.05, -radius - beside - 0.04, 1.7502), (0.05, -radius - beside, 1.7902), "air")
                moves = add_sidesteps(drains.report, move_drains(drains.report, {("inlet", "beam")}, DrainPolicy(), jobs=1))
                self.assertFalse(new_clashes(drains.report, moves.meshes, jobs=1))
                self.assertEqual("inlet" in moves.sidesteps, ("inlet", "beam") not in moves.left)
        self.assertIn("inlet", moves.sidesteps)


if __name__ == "__main__":
    unittest.main()
