from dataclasses import replace
import unittest

import numpy as np

from src.engineering import load_rules
from src.hanger_checks import check_hangers
from src.pipe_data import PipeData
from tests.test_drain_network import Drains

RULES = load_rules("us")  # copper up to 1 1/4 inch: 1.8288 m


class HangerTests(unittest.TestCase):
    def scene(self, length=10.0, above=0.5, material="copper", start=0.0):
        building = Drains()
        building.pipe("pipe", (start, 0, 0), (start + length, 0, 0), 0.02, "pressure")
        building.report.data["pipe"] = PipeData(material, 0.018)
        building.part("lower floor", "IfcSlab", (-5, -5, -3.2), (30, 5, -3))
        if above is not None:
            building.part("slab", "IfcSlab", (-5, -5, above), (30, 5, above + 0.2))
        return building

    def places(self, building, rules=RULES):
        return [round(item.position_m[0], 2) for item in check_hangers(building.report, rules).planned]

    def test_spacing_and_ends(self) -> None:
        for length, number in ((10.0, 6), (1.8, 1), (0.9, 0), (1.9, 2)):
            at = self.places(self.scene(length))
            with self.subTest(length=length):
                self.assertEqual(len(at), number)
                if at:
                    self.assertLessEqual(max(np.diff(at), default=0), 1.83)
                    self.assertLessEqual(max(at[0], length - at[-1]), 1.8288 / 2 + 0.11)

    def test_planned_hanger(self) -> None:
        hanger = check_hangers(self.scene().report, RULES).planned[0]
        self.assertEqual((hanger.part_id, hanger.carried_by), ("pipe", "slab"))
        self.assertAlmostEqual(hanger.rod_m, 0.49, places=3)  # from the top of the pipe

    def test_run_of_short_pieces_counts_as_one(self) -> None:
        building = self.scene(0.5)
        names = ["pipe"]
        for number in range(1, 12):
            joint, piece = f"joint {number}", f"piece {number:02}"
            building.fitting(joint, (0.5 * number, 0, 0), 0.03, "pressure")
            building.pipe(piece, (0.5 * number, 0, 0), (0.5 * number + 0.5, 0, 0), 0.02, "pressure")
            building.report.data[piece] = PipeData("copper", 0.018)
            names += [joint, piece]
        building.link(*names)
        result = check_hangers(building.report, RULES)
        self.assertEqual((result.runs, len(result.planned)), (1, 4))
        self.assertAlmostEqual(result.checked_m, 6.0, places=2)

    def test_nothing_above(self) -> None:
        for above in (None, 2.2):
            result = check_hangers(self.scene(above=above).report, RULES)
            with self.subTest(above=above):
                self.assertEqual((result.planned, {item.code for item in result.issues}), ((), {"NOTHING_ABOVE"}))
                self.assertAlmostEqual(sum(item.length_m for item in result.issues), 10.0, delta=0.2)
                self.assertEqual({item.part_id for item in result.issues}, {"pipe"})

    def test_gap_at_an_end_is_measured_against_half_the_distance(self) -> None:
        building = self.scene(3.0, above=None)
        building.part("beam", "IfcBeam", (1.4, -1, 0.3), (1.6, 1, 0.6))
        first, second = check_hangers(building.report, RULES).issues
        for issue in (first, second):
            self.assertAlmostEqual(issue.value, 1.5, delta=0.1)
            self.assertAlmostEqual(issue.limit, 1.8288 / 2)
            self.assertGreater(issue.value, issue.limit)
            self.assertIn("half of it at the end", issue.source)

    def test_storey_without_a_floor_slab_is_not_the_ground(self) -> None:
        building = self.scene(10.0)
        del building.report.elements["lower floor"]
        building.part("mat", "IfcFooting", (-5, -5, -3.4), (30, 5, -3))
        result = check_hangers(building.report, RULES)
        self.assertEqual((len(result.planned), result.in_ground_m), (6, 0.0))

    def test_short_runs_are_counted(self) -> None:
        result = check_hangers(self.scene(0.8).report, RULES)
        self.assertEqual((result.runs, result.planned), (1, ()))
        self.assertAlmostEqual(result.short_m, 0.8)

    def test_beam_carries(self) -> None:
        building = self.scene(3.0, above=None)
        for number, x in enumerate((0.8, 2.3)):
            building.part(f"beam {number}", "IfcBeam", (x - 0.1, -1, 0.3), (x + 0.1, 1, 0.6))
        result = check_hangers(building.report, RULES)
        self.assertEqual(([item.carried_by for item in result.planned], result.issues), (["beam 0", "beam 1"], ()))

    def test_duct_in_between_moves_the_hanger_along(self) -> None:
        building = self.scene(4.0)
        building.part("duct", "IfcFlowSegment", (0.7, -0.3, 0.1), (1.2, 0.3, 0.4), "air")
        result = check_hangers(building.report, RULES)
        self.assertEqual(result.issues, ())
        self.assertTrue(all(not 0.7 <= item.position_m[0] <= 1.2 for item in result.planned))

    def test_long_duct_in_between_blocks(self) -> None:
        building = self.scene(10.0)
        building.part("duct", "IfcFlowSegment", (2, -0.3, 0.1), (7, 0.3, 0.4), "air")
        (issue,) = check_hangers(building.report, RULES).issues
        self.assertNotIn("end", issue.source)
        self.assertEqual((issue.code, issue.other_id, issue.limit), ("BLOCKED_ABOVE", "duct", 1.8288))
        self.assertAlmostEqual(issue.value, 5.0, delta=0.25)  # distance between the hangers on both sides

    def test_ceiling_does_not_block(self) -> None:
        building = self.scene(4.0)
        building.part("ceiling", "IfcCovering", (0, -1, 0.1), (4, 1, 0.12))
        self.assertEqual(check_hangers(building.report, RULES).issues, ())

    def test_pipe_in_a_wall_is_held_there(self) -> None:
        building = self.scene(4.0, above=None)
        building.part("wall", "IfcWall", (-1, -0.1, -3), (5, 0.1, 3))
        result = check_hangers(building.report, RULES)
        self.assertEqual((result.issues, {item.carried_by for item in result.planned}), ((), {"wall"}))

    def test_upright_pipes_and_pipes_in_the_ground_need_none(self) -> None:
        building = Drains()
        building.part("ground floor", "IfcSlab", (-5, -5, 0.5), (30, 5, 0.7))
        building.pipe("sewer", (0, 0, 0), (10, 0, 0), 0.1)
        building.pipe("riser", (0, 0, 1), (0, 0, 4), 0.1)
        result = check_hangers(building.report, RULES)
        self.assertEqual((result.planned, result.issues), ((), ()))
        self.assertAlmostEqual(result.in_ground_m, 10.0, delta=0.01)
        self.assertAlmostEqual(result.upright_m, 3.0)

    def test_pipe_on_or_in_a_floor_needs_none(self) -> None:
        for name, low, high, on_floor in (("on", -0.3, -0.1, True), ("in", -0.1, 0.1, True), ("over", -0.6, -0.4, False)):
            building = self.scene(above=None)
            building.part("floor", "IfcSlab", (-5, -5, low), (30, 5, high))
            result = check_hangers(building.report, RULES)
            with self.subTest(name=name):
                self.assertAlmostEqual(result.on_floor_m, 10.0 if on_floor else 0.0)
                self.assertEqual(bool(result.issues), not on_floor)

    def test_unknown_material_uses_the_shortest_distance(self) -> None:
        building = self.scene(material="")
        result = check_hangers(building.report, RULES)
        self.assertEqual((len(result.planned), result.unknown_material), (13, ("pipe",)))
        self.assertLessEqual(max(np.diff([item.position_m[0] for item in result.planned])), 1.2193)

    def test_material_without_a_value_is_not_planned(self) -> None:
        result = check_hangers(self.scene(material="concrete").report, RULES)
        self.assertEqual((result.planned, result.checked_m), ((), 0))
        self.assertAlmostEqual(result.no_value_m, 10.0)

    def test_duct_needs_free_way_on_both_sides(self) -> None:
        building = self.scene(0.5)
        building.pipe("duct", (0, 3, 0), (6, 3, 0), 0.4, "air")
        self.assertEqual(len([item for item in check_hangers(building.report, RULES).planned if item.part_id == "duct"]), 2)
        building.part("tray", "IfcFlowSegment", (0, 3.15, 0.25), (6, 3.3, 0.4), "electrical")
        self.assertEqual({(item.code, item.other_id) for item in check_hangers(building.report, RULES).issues}, {("BLOCKED_ABOVE", "tray")})

    def test_repair_is_told_apart(self) -> None:
        for changed, by_repair in (({}, False), ({"pipe": {"pipe"}}, True)):
            issues = check_hangers(self.scene(above=None).report, RULES, changed).issues
            self.assertEqual({item.by_repair for item in issues}, {by_repair})
        drawn = check_hangers(self.scene(above=None).report, RULES)
        self.assertEqual(drawn.without, {"pipe"})
        self.assertFalse(check_hangers(self.scene(above=None).report, RULES, {"pipe": {"pipe"}}, drawn).issues[0].by_repair)
        building = self.scene(above=None)
        building.report = replace(building.report, **{key: {("pipe of place 3, piece 0" if name == "pipe" else name): item for name, item in getattr(building.report, key).items()} for key in ("elements", "straights", "services", "file_of", "data")})
        self.assertFalse(check_hangers(building.report, RULES, {"pipe of place 3, piece 0": {"pipe"}}, drawn).issues[0].by_repair)
        self.assertTrue(check_hangers(building.report, RULES, {"pipe of place 3, piece 0": {"another"}}, drawn).issues[0].by_repair)


if __name__ == "__main__":
    unittest.main()
