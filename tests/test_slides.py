import json
import unittest

import numpy as np

from src.building_repair import surface_clashes
from src.drain_network import fall_of, read_branches
from src.drain_repair import DrainSlides, changed_drains, repair_drains
from src.duct_joints import joint_on
from src.duct_moves import new_clashes
from src.duct_runs import RunPolicy
from src.duct_repair import changed_ducts, repair_ducts
from src.repaired_building import repaired_building
from src.slides import Slide, Slides, _Group
from tests.test_drain_network import Drains
from tests.test_duct_runs import Ducts


class SlideTests(unittest.TestCase):
    """A beam below and above leaves no new height, so that the duct has to go aside."""

    def repair(self, ducts):
        self.ducts = ducts
        result = json.loads(json.dumps(repair_ducts(ducts.report, [], jobs=1)))
        self.new = changed_ducts(ducts.report, result)
        self.assertEqual(new_clashes(ducts.report, self.new, jobs=1), set())
        left = {(item["part_id"], item["element_id"]) for item in result["clashes"] if item["reason"]}
        bodies = lambda name: {f"{name} {n}": mesh for n, mesh in enumerate(self.new.get(name, [ducts.report.elements[name][2]]))}
        for item in result["clashes"]:
            pair = item["part_id"], item["element_id"]
            self.assertEqual(bool(surface_clashes(bodies(pair[0]), bodies(pair[1]))), pair in left)
        self.assertEqual(result["summary"]["clashes_after"], len(left))
        return result

    def column(self, ducts, x=3.0, y=(-0.3, -0.1)):
        ducts.part("column", "IfcColumn", (x, y[0], 0), (x + 0.2, y[1], 9))
        return ducts

    def test_duct_goes_around_a_column(self) -> None:
        result = self.repair(self.column(Ducts().between_risers()))
        slide, = result["slides"]
        self.assertEqual((slide["direction"][1], len(slide["offsets"]), slide["whole"], slide["ends"]), (1.0, 2, [], []))
        self.assertEqual((result["summary"]["clashes_after"], result["summary"]["slides"], result["summary"]["bends_added"]), (0, 1, 4))
        self.assertEqual(len(self.new["level"]), 5)  # three straight pieces and two offsets

    def test_short_duct_moves_with_its_neighbours(self) -> None:
        """The ducts that run in the direction of the slide get longer and shorter, and no bend is added."""
        ducts = Ducts()
        ducts.duct("first", (0, -3, 3), (0, -0.15, 3))
        ducts.fitting("elbow 1", (0, 0, 3))
        ducts.duct("short", (0.15, 0, 3), (0.85, 0, 3))
        ducts.fitting("elbow 2", (1, 0, 3))
        ducts.duct("second", (1, 0.15, 3), (1, 3, 3))
        ducts.link("first", "elbow 1", "short", "elbow 2", "second")
        result = self.repair(self.column(ducts, 0.4))
        slide, = result["slides"]
        self.assertEqual((slide["whole"], [item["part_id"] for item in slide["ends"]], slide["offsets"]), (["elbow 1", "elbow 2", "short"], ["first", "second"], []))
        reach = lambda name: (float(self.new[name][0][..., 1].min()), float(self.new[name][0][..., 1].max()))
        self.assertAlmostEqual(reach("first")[1], -0.15 + slide["shift_m"])
        self.assertAlmostEqual(reach("first")[0], -3)
        self.assertAlmostEqual(reach("second")[0], 0.15 + slide["shift_m"])
        after, changed, _ = repaired_building(ducts.report, {"places": [], "ducts": result, "drains": None})
        self.assertAlmostEqual(after.straights["first"].end[1], -0.15 + slide["shift_m"])
        self.assertAlmostEqual(after.straights["second"].start[1], 0.15 + slide["shift_m"])
        self.assertEqual(changed.keys(), {"first", "elbow 1", "short", "elbow 2", "second"})

    def lines_fit(self, result):
        """Every piece has a line in the middle of its shape, and hangs together with the next ones."""
        after, _, _ = repaired_building(self.ducts.report, {"places": [], "ducts": result, "drains": None})
        pieces = [name for name in after.elements if name.startswith("level, ")]
        for name in pieces:
            if line := after.straights.get(name):
                mesh = after.elements[name][2]
                np.testing.assert_allclose((mesh.min(axis=(0, 1)) + mesh.max(axis=(0, 1))) / 2, np.add(line.start, line.end) / 2, atol=1e-4)
        joined, todo = {"elbow 1"}, True
        while todo:
            todo = {name for link in after.links if {link.first, link.second} & joined for name in (link.first, link.second)} - joined - {"up", "down"}
            joined |= todo
        self.assertEqual(joined, {"elbow 1", "elbow 2", *pieces})
        return after

    def test_duct_goes_around_two_columns_on_two_sides(self) -> None:
        """The piece behind the first offset moves as a duct of its own."""
        result = self.repair(self.two_columns())
        self.assertEqual([result["summary"][key] for key in ("clashes_before", "clashes_after", "slides")], [2, 0, 2])
        first, second = result["slides"]
        self.assertEqual({offset["part_id"] for offset in first["offsets"]}, {"level"})
        self.assertTrue(all(offset["part_id"].startswith("level, piece ") for offset in second["offsets"]))
        self.assertEqual(first["direction"][1], -second["direction"][1])
        self.lines_fit(result)

    def two_columns(self):
        ducts = self.column(Ducts().between_risers(), 1.5)
        ducts.part("column 2", "IfcColumn", (4.3, 0.1, 0), (4.5, 0.3, 9))
        return ducts

    def test_duct_that_changed_its_height_goes_aside_too(self) -> None:
        ducts = self.column(Ducts().between_risers(), 4.5)
        ducts.part("beam", "IfcBeam", (1.2, -2, 3.1), (1.4, 2, 9))
        ducts.fitting("grille", (5.6, 0, 2.8), kind="IfcFlowTerminal")  # the duct stays at its height here
        ducts.link("level", "grille")
        result = self.repair(ducts)
        self.assertEqual([result["summary"][key] for key in ("clashes_before", "clashes_after", "slides")], [2, 0, 1])
        self.assertTrue(result["offsets"])
        self.assertTrue(result["slides"][0]["offsets"][0]["part_id"].startswith("level, piece "))

    def test_duct_takes_its_neighbour_along(self) -> None:
        """A wall on one side and a second duct on the other leave no room, unless both ducts move."""
        ducts = self.column(Ducts().between_risers())
        ducts.part("wall", "IfcWall", (-1, -0.45, 0), (7, -0.35, 9))
        ducts.duct("neighbour", (0.5, 0.35, 3), (5.5, 0.35, 3))
        result = self.repair(ducts)
        slide, = result["slides"]
        self.assertEqual((result["summary"]["clashes_after"], slide["direction"][1]), (0, 1.0))
        self.assertEqual({offset["part_id"] for offset in slide["offsets"]}, {"level", "neighbour"})

    def test_neighbour_that_is_held_does_not_come_along(self) -> None:
        ducts = self.column(Ducts().between_risers())
        ducts.part("wall", "IfcWall", (-1, -0.45, 0), (7, -0.35, 9))
        ducts.duct("neighbour", (2.6, 0.35, 3), (3.6, 0.35, 3))
        for name, x in (("fan", 2.45), ("unit", 3.75)):
            ducts.fitting(name, (x, 0.35, 3), kind="IfcFlowMovingDevice")
        ducts.link("fan", "neighbour", "unit")
        result = self.repair(ducts)
        self.assertEqual((result["summary"]["clashes_after"], result["slides"]), (1, []))

    def test_no_part_gets_farther_than_allowed_in_several_slides(self) -> None:
        slides = Slides(self.two_columns().report, RunPolicy(), {"level"}, ())
        slides.way["level"] = np.array([0, 0.5, 0.3])
        group = _Group({"level"}, {}, {})
        self.assertEqual([slides.near_enough(group, np.array(way)) for way in ((0, 0.1, 0), (0, 0.2, 0), (0, -0.6, 0), (0, 0, 0.3), (0, 0, 0.4))], [True, False, True, True, False])

    def test_grille_holds_its_duct(self) -> None:
        ducts = self.column(Ducts())
        ducts.duct("level", (2.6, 0, 3), (3.6, 0, 3))
        ducts.fitting("grille", (3.1, 0, 2.8), kind="IfcFlowTerminal")
        ducts.link("level", "grille")
        self.assertEqual(self.repair(ducts)["slides"], [])

    def test_duct_does_not_go_through_a_wall_or_a_ceiling_beside_it(self) -> None:
        for name, kind, low, high in (("wall", "IfcWall", (-1, 0.2, 0), (7, 0.25, 9)), ("touching wall", "IfcWall", (-1, 0.14, 0), (7, 0.19, 9))):
            with self.subTest(name):
                ducts = Ducts().between_risers()
                ducts.part("wall", kind, low, high)
                ducts.part("column", "IfcColumn", (3, -2, 0), (3.2, -0.1, 9))
                self.assertEqual(self.repair(ducts)["slides"], [])

    def test_open_end_of_a_riser_stays(self) -> None:
        ducts = Ducts()
        ducts.duct("riser", (0, 0, 0), (0, 0, 1.0))
        ducts.part("beam", "IfcBeam", (0.1, -2, 0.4), (0.3, 2, 0.6))
        self.assertEqual(self.repair(ducts)["slides"], [])

    def test_open_end_of_a_riser_does_not_go_up_either(self) -> None:
        ducts = Ducts()
        ducts.duct("riser", (0, 0, 0), (0, 0, 2.7))
        ducts.part("beam", "IfcBeam", (0.1, -2, -0.3), (0.3, 2, 0.05))
        self.assertEqual(self.repair(ducts)["slides"], [])

    def test_hose_that_only_touches_holds_the_duct(self) -> None:
        """Nothing says which of its ends would follow."""
        for uncertain in (False, True):
            with self.subTest(uncertain=uncertain):
                ducts = Ducts()
                ducts.duct("level", (0, 0, 3), (1, 0, 3))
                ducts.duct("hose", (1, 0, 3), (2, 0, 3))
                del ducts.report.straights["hose"]
                if uncertain:
                    ducts.link("level", "hose", uncertain=True)
                self.assertEqual(self.repair(self.column(ducts, 0.4))["slides"], [])

    def test_part_without_a_shape_holds_what_is_joined_to_it(self) -> None:
        for other in ("grille", ""):
            with self.subTest(other=other):
                ducts = self.column(Ducts(), 0.4)
                ducts.duct("level", (0, 0, 3), (1, 0, 3))
                if other:
                    ducts.report.services[other] = "IfcFlowTerminal", "air", ""
                    ducts.report.file_of[other] = "ducts.ifc"
                    ducts.link("level", other)
                self.assertEqual(bool(self.repair(ducts)["slides"]), not other)

    def test_offset_starts_behind_a_tap_at_the_edge_of_the_clash(self) -> None:
        ducts = self.column(Ducts().between_risers())
        ducts.fitting("tap", (3.35, 0, 3.3))
        ducts.link("level", "tap")
        slide, = self.repair(ducts)["slides"]
        low, high = joint_on(ducts.report, "level", "tap")
        self.assertIn("tap", slide["whole"])
        self.assertFalse([item for item in slide["offsets"] if item["start_m"] < high and item["start_m"] + item["length_m"] > low])

    def test_pieces_of_a_duct_that_had_moved_before_are_at_a_new_place(self) -> None:
        ducts = self.column(Ducts().between_risers())
        height = {"part_id": "level", "stretches": [[0.0, 5.7, 0.075]]}
        offsets = [{"part_id": "level", "start_m": 2.0, "length_m": 0.5, "from_m": 0.0, "to_m": 0.275, "angle_deg": 30.0}]
        slide = {"direction": [0.0, 1.0, 0.0], "shift_m": 0.275, "whole": [], "offsets": offsets, "ends": []}
        results = {"moved": [height], "offsets": [], "adjusted": [], "slides": [slide], "clashes": []}
        _, changed, kept = repaired_building(ducts.report, {"places": [], "ducts": results, "drains": None})
        self.assertLessEqual({"level, piece 0", "level, piece 1"}, changed.keys())
        self.assertFalse([name for name in kept if name.startswith("level")])

    def test_ducts_that_may_be_joined_move_together(self) -> None:
        ducts = Ducts()
        ducts.duct("one", (0, 0, 3), (0.5, 0, 3))
        ducts.duct("two", (0.5, 0, 3), (1.0, 0, 3))
        ducts.link("one", "two", uncertain=True)
        self.column(ducts, 0.1)
        result = self.repair(ducts)
        self.assertEqual(result["summary"]["clashes_after"], 0)
        moved = {name: round(float((self.new[name][0] - ducts.report.elements[name][2]).reshape(-1, 3)[0] @ [0, 1, 0]), 4) for name in ("one", "two")}
        self.assertEqual(moved["one"], moved["two"])

    def test_cut_duct_in_the_building_after_the_repair(self) -> None:
        ducts = self.column(Ducts().between_risers())
        after, changed, kept = repaired_building(ducts.report, {"places": [], "ducts": self.repair(ducts), "drains": None})
        self.assertEqual({name for name in after.straights if name.startswith("level")}, {"level, piece 0", "level, piece 1", "level, piece 2"})
        self.assertEqual(changed.keys(), {"level, piece 1", "level, offset 0", "level, offset 1"})
        self.assertEqual(kept.keys(), {"level, piece 0", "level, piece 2"})
        line = after.straights["level, piece 1"]
        self.assertAlmostEqual(line.start[1], line.end[1])
        self.assertGreater(line.start[1], 0.05)


class DrainSlideTests(unittest.TestCase):
    """A column leaves a drain no height, so that it has to go aside, with enough fall on every piece."""

    def repair(self, drains, **column):
        x, y = column.get("x", 3.0), column.get("y", (-1.0, 0.0))
        drains.part("column", "IfcColumn", (x, y[0], -5), (x + 0.2, y[1], 5), file="structure.ifc")
        result = json.loads(json.dumps(repair_drains(drains.report, [], jobs=1)))
        self.new = changed_drains(drains.report, result)
        self.assertEqual(new_clashes(drains.report, self.new, jobs=1), set())
        self.after, self.changed, self.kept = repaired_building(drains.report, {"places": [], "ducts": None, "drains": result})
        return result

    def test_drain_goes_around_a_column(self) -> None:
        result = self.repair(Drains().stack(0.02))
        summary, (slide,) = result["summary"], result["slides"]
        self.assertEqual((summary["clashes_before"], summary["clashes_after"], summary["slides"], summary["clashes_solved_by_slides"], summary["bends_added"]), (1, 0, 1, 1, 4))
        self.assertEqual((slide["direction"][2], len(slide["offsets"])), (0.0, 2))
        self.assertEqual([item["verdict"] for item in result["falls"]], ["ok"])
        pieces = [line for name, line in self.after.straights.items() if name.startswith("level, piece")]
        self.assertEqual(len(pieces), 3)
        for line in pieces:
            self.assertAlmostEqual(fall_of(line), 0.02 * 6 / 5.88)
        self.assertEqual(self.changed.keys(), {"level, piece 1", "level, offset 0", "level, offset 1"})

    def test_offsets_keep_the_least_fall(self) -> None:
        """The way through offsets is longer, and so the same height gives less fall."""
        for length, fall, solved in ((2.0, 0.0094, False), (2.0, 0.02, True), (9.0, 0.0101, True)):
            with self.subTest(length=length, fall=fall):
                result = self.repair(Drains().stack(fall, length), x=length / 2, y=(-1.0, 0.25))
                self.assertEqual([item["verdict"] for item in result["falls"]], ["ok"])
                self.assertEqual(bool(result["slides"]), solved)

    def short_run(self, fall):
        """Two bends close to each other, and pipes in the direction of the slide on both sides."""
        drains = Drains()
        drains.pipe("first", (0, -3, 3 * fall), (0, -0.06, 0.06 * fall))
        drains.fitting("elbow 1", (0, 0, 0))
        drains.pipe("short", (0.06, 0, 0), (0.94, 0, -0.88 * fall))
        drains.fitting("elbow 2", (1, 0, -0.88 * fall))
        drains.pipe("second", (1, 0.06, -0.88 * fall), (1, 3, -3.82 * fall))
        drains.pipe("inlet", (0, -3.06, 3 * fall + 0.06), (0, -3.06, 3))
        drains.fitting("elbow 0", (0, -3.06, 3 * fall))
        drains.pipe("outlet", (1, 3.06, -3.82 * fall - 0.06), (1, 3.06, -3))
        drains.fitting("elbow 3", (1, 3.06, -3.82 * fall))
        drains.link("inlet", "elbow 0", "first", "elbow 1", "short", "elbow 2", "second", "elbow 3", "outlet")
        return drains

    def test_short_drain_moves_with_its_neighbours(self) -> None:
        result = self.repair(self.short_run(0.02), x=0.4, y=(-1.0, 0.0))
        slide, = result["slides"]
        self.assertEqual((slide["whole"], [item["part_id"] for item in slide["ends"]]), (["elbow 1", "elbow 2", "short"], ["first", "second"]))
        falls = {item["part_id"]: item["after"] for item in result["falls"]}
        self.assertAlmostEqual(falls["short"], 0.02, places=4)
        self.assertAlmostEqual(falls["first"], 0.02 * 2.94 / (2.94 + slide["shift_m"]), places=4)
        self.assertAlmostEqual(fall_of(self.after.straights["second"]), falls["second"], places=4)

    def test_longer_pipe_keeps_the_least_fall(self) -> None:
        result = self.repair(self.short_run(0.0101), x=0.4, y=(-1.0, 0.25))
        self.assertEqual({item["verdict"] for item in result["falls"]}, {"ok"})
        self.assertEqual(result["slides"], [])

    def test_level_drains_get_enough_fall_to_go_aside(self) -> None:
        """A pipe that gets longer loses fall.  With nothing but the least fall it could not go aside any more."""
        result = self.repair(self.short_run(0.0), x=0.4, y=(-1.0, 0.1))
        self.assertEqual(result["summary"]["clashes_after"], 0)
        self.assertEqual(len(result["slides"]), 1)
        self.assertEqual({item["verdict"] for item in result["falls"]}, {"ok"})

    def test_flat_pipe_does_not_get_flatter(self) -> None:
        slides = DrainSlides(self.short_run(0.005).report, RunPolicy(), ())
        for way, accepted in ((1.0, False), (-1.0, False), (0.0, True)):  # one way the first pipe gets longer, the other way the second
            slide = Slide((0.0, way, 0.0), 0.3, ("elbow 1", "elbow 2", "short"), (), (("first", "straight", 1), ("second", "straight", 0)))
            with self.subTest(way=way):
                self.assertEqual(slides.accepts(slide), accepted)

    def test_fall_in_the_bends_is_told(self) -> None:
        item, = self.repair(Drains().stack(0.02))["falls"]
        self.assertGreater(item["after"], item["least_in_bends"])
        self.assertGreater(item["least_in_bends"], 0.01)

    def test_drain_whose_flow_is_not_known_keeps_its_fall(self) -> None:
        drains = self.short_run(0.0101)
        start, end = (1, 3.06, -3.82 * 0.0101 + 0.06), (1, 3.06, 3)
        drains.pipe("outlet", start, end)
        result = self.repair(drains, x=0.4, y=(-1.0, 0.25))
        self.assertIsNone(read_branches(drains.report)[0].outlet)
        self.assertEqual(result["slides"], [])

    def test_open_end_stays(self) -> None:
        drains = Drains()
        drains.pipe("open", (0, 0, 0), (1, 0, -0.02))
        drains.fitting("elbow", (1.06, 0, -0.02))
        drains.pipe("outlet", (1.06, 0, -0.08), (1.06, 0, -3))
        drains.link("open", "elbow", "outlet")
        self.assertEqual(self.repair(drains, x=0.1)["slides"], [])

    def test_part_of_another_file_holds_what_it_touches(self) -> None:
        drains = self.short_run(0.02)
        drains.part("basin", "IfcSanitaryTerminal", (0.55, -0.045, 0.045), (0.6, 0.045, 0.4), file="fixtures.ifc")
        drains.pipe("waste", (0.75, 0, 0.05), (0.75, 0, 0.9), size=0.05)
        drains.report.file_of["waste"] = "kitchen.ifc"
        slide = self.repair(drains, x=0.3)["slides"]
        self.assertEqual(slide, [])


if __name__ == "__main__":
    unittest.main()
