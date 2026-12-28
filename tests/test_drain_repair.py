import json
import unittest

import numpy as np

from src.building_viewer import ducts_after_drains, page_drains
from src.drain_repair import after_pipes_and_ducts, changed_drains, repair_drains, stored_moves
from tests.test_drain_network import Drains


def repair(drains, places=(), ducts=None):
    return json.loads(json.dumps(repair_drains(drains.report, list(places), ducts, jobs=1)))


class RepairDrainsTests(unittest.TestCase):
    def scene(self):
        """A level run in a beam, with a beam at the pipe from above."""
        drains = Drains().stack()
        drains.part("beam", "IfcBeam", (2, -1, -0.02), (2.2, 1, 0.4), file="structure.ifc")
        drains.part("upper beam", "IfcBeam", (-1, 0, 1.3), (1, 0.1, 1.7), file="structure.ifc")
        return drains

    def test_numbers(self) -> None:
        result = repair(self.scene())
        summary = result["summary"]
        self.assertEqual((summary["clashes_before"], summary["clashes_after"], summary["sidesteps"], summary["bends_added"]), (2, 0, 1, 4 + 2 * summary["drops"]))
        self.assertEqual((summary["length_m"], summary["length_with_fall_before_m"], summary["length_with_fall_after_m"]), (5.88, 0.0, 5.88))
        self.assertEqual({(item["part_id"], item["element_id"], item["reason"]) for item in result["clashes"]}, {("level", "beam", ""), ("inlet", "upper beam", "")})
        self.assertEqual([(item["part_id"], item["before"], item["needed"], item["verdict"]) for item in result["falls"]], [("level", 0.0, 0.01, "ok")])
        self.assertEqual(result["policy"]["least_fall_source"], "the usual least fall of 1 cm per metre")

    def test_shapes_come_back_from_the_stored_result(self) -> None:
        drains = self.scene()
        result = repair(drains)
        moves = stored_moves(result)
        self.assertEqual((set(moves.sidesteps), set(moves.heights)), ({"inlet"}, {item["part_id"] for item in result["moved"]}))
        shapes = changed_drains(drains.report, result)
        self.assertEqual(len(shapes["inlet"]), 5)
        self.assertEqual(shapes.keys(), moves.heights.keys())
        lowest = {item["part_id"]: item["start_m"] for item in result["moved"]}
        self.assertAlmostEqual(shapes["elbow 1"][0][..., 2].min(), -0.06 + lowest["elbow 1"], places=6)

    def test_reason_is_explained(self) -> None:
        drains = Drains().stack()
        drains.part("beam", "IfcBeam", (-1, 0, 2.5), (1, 0.1, 3), file="structure.ifc")
        (clash,) = repair(drains)["clashes"]
        self.assertEqual((clash["part_id"], clash["reason"], clash["class"]), ("inlet", "UPRIGHT", "IfcBeam"))
        self.assertIn("no room to go around", clash["explanation"])
        self.assertEqual(len(clash["position_m"]), 3)

    def test_neighbours_of_a_repaired_pipe_stay(self) -> None:
        drains = Drains().stack()
        place = {"place_id": 0, "removed_ids": ["inlet"], "new_pipes": [{"points_m": [[0, 0, 0.06], [0, 0, 3]], "radius_m": 0.05}], "kept_pipes": [], "fittings": [], "moved_parts": []}
        building, held = after_pipes_and_ducts(drains.report, [place], None)
        self.assertEqual(held, {"elbow 1"})
        self.assertNotIn("inlet", building.elements)
        self.assertNotIn("elbow 1", {item["part_id"] for item in repair(drains, [place])["moved"]})

    def test_clash_with_a_moved_duct_is_counted_where_the_duct_is_now(self) -> None:
        for height, before in ((0.5, 0), (0.05, 1)):
            drains = Drains().stack()
            drains.part("duct", "IfcFlowSegment", (2, -1, -0.02), (2.4, 1, 0.4), "air", "air.ifc")
            ducts = {"moved": [{"part_id": "duct", "stretches": [[0, 1, height]]}], "offsets": [], "adjusted": [],
                     "clashes": [{"part_id": "duct", "element_id": "level", "class": "IfcFlowSegment", "position_m": [2, 0, 0], "reason": "" if height > 0.1 else "NO_FREE_HEIGHT"}]}
            with self.subTest(height):
                summary = repair(drains, ducts=ducts)["summary"]
                self.assertEqual((summary["clashes_before"], summary["clashes_after"], summary["duct_clashes_solved"]), (before, 0, before))

    def test_lowered_open_outlet_is_named(self) -> None:
        drains = Drains()
        drains.pipe("way out", (0, 0, 0), (6, 0, 0))
        drains.fitting("elbow", (-0.06, 0, 0))
        drains.pipe("inlet", (-0.06, 0, 0.06), (-0.06, 0, 3))
        drains.link("inlet", "elbow", "way out")
        drains.part("beam", "IfcBeam", (2, -1, -0.02), (2.2, 1, 2), file="structure.ifc")
        (outlet,) = repair(drains)["outlets"]
        self.assertEqual(outlet["part_id"], "way out")
        self.assertLess(outlet["moved_m"], -0.04)
        self.assertAlmostEqual(outlet["position_m"][0], 6)

    def test_low_points_and_guessed_joints_are_listed(self) -> None:
        drains = Drains()
        drains.pipe("one", (0, 0, 0), (3, 0, 0))
        drains.pipe("two", (3.02, 0, 0), (6, 0, 0))
        result = repair(drains)
        self.assertEqual([sorted(pair) for pair in result["inferred_joints"]], [["one", "two"]])
        self.assertEqual((result["low_points"], result["summary"]["low_points_before"]), ([], 0))

    def test_clashes_with_ducts_can_be_told_from_the_others(self) -> None:
        drains = self.scene()
        drains.part("duct", "IfcFlowSegment", (4, -1, -0.02), (4.4, 1, 0.4), "air", "air.ifc")
        ducts = {"moved": [], "offsets": [], "adjusted": [], "clashes": [{"part_id": "duct", "element_id": "level", "class": "IfcFlowSegment", "position_m": [4, 0, 0], "reason": "NO_FREE_HEIGHT"}]}
        summary = repair(drains, ducts=ducts)["summary"]
        self.assertEqual((summary["clashes_before"], summary["clashes_with_ducts"]), (3, 1))

    def test_clash_with_an_air_unit_is_not_a_duct_clash(self) -> None:
        """The duct step does not list it, so it would be missing in the sum."""
        drains = Drains().stack()
        drains.part("fan", "IfcFlowMovingDevice", (2, -1, -0.02), (3, 1, 0.5), "air", "air.ifc")
        summary = repair(drains, ducts={"moved": [], "offsets": [], "adjusted": [], "clashes": []})["summary"]
        self.assertEqual([summary[key] for key in ("clashes_before", "clashes_after", "clashes_with_ducts", "duct_clashes_solved")], [1, 0, 0, 0])

    def test_floor_drain_in_a_beam_is_a_matter_of_the_design(self) -> None:
        drains = Drains().stack()
        drains.fitting("Floor Drain", (0, 0, 3.06))
        drains.link("Floor Drain", "inlet")
        drains.part("beam", "IfcBeam", (-1, 0.03, 3.04), (1, 0.2, 3.5), file="structure.ifc")
        clash, = repair(drains)["clashes"]
        self.assertEqual(clash["reason"], "INLET")
        self.assertIn("another place in the design", clash["explanation"])

    def test_building_without_drains(self) -> None:
        drains = Drains()
        drains.part("beam", "IfcBeam", (0, 0, 0), (1, 1, 1))
        result = repair(drains)
        self.assertEqual((result["summary"]["clashes_before"], result["moved"], result["falls"]), (0, [], []))


class DrainPageTests(unittest.TestCase):
    def page(self, drains, ducts=None):
        result = repair_drains(drains.report, [], ducts, jobs=1)
        return result, page_drains(result, drains.report)

    def test_page_shows_moved_drains_and_their_clashes(self) -> None:
        drains = Drains().stack()
        drains.part("beam", "IfcBeam", (2, -1, -0.02), (2.2, 1, 2), file="structure.ifc")
        drains.part("upper beam", "IfcBeam", (-1, 0, 2.5), (1, 0.1, 3), file="structure.ifc")
        result, page = self.page(drains)
        self.assertEqual(page["gone"], {item["part_id"] for item in result["moved"]})
        self.assertEqual([(item["clashes"], item["left"], item["what"]) for item in page["runs"]], [(2, 1, "a beam")])  # one branch with its pipe from above
        self.assertLess(page["runs"][0]["moved_cm"][0], 0)
        self.assertEqual(sorted(left for *_, left in page["spots"]), [False, True])

    def test_page_names_fall_outlets_and_low_points(self) -> None:
        drains = Drains()
        drains.pipe("way out", (0, 0, 0), (6, 0, 0))
        drains.pipe("vent 1", (0, 5, 3), (3, 5, 3), service="vent")
        drains.fitting("sag", (3.06, 5, 3), service="vent")
        drains.link("vent 1", "sag")
        drains.part("beam", "IfcBeam", (2, -1, -0.02), (2.2, 1, 2), file="structure.ifc")
        text = " ".join(self.page(drains)[1]["notes"])
        self.assertIn("of 6 m of drains", text)
        self.assertIn("the usual least fall", text)

    def test_clash_that_a_drain_solved_is_not_shown_as_left_for_the_duct(self) -> None:
        payload = {"ducts": {"clashes": [{"part_id": "duct", "element_id": "level", "reason": "NO_FREE_HEIGHT", "explanation": "x"}]}, "drains": {"clashes": [{"part_id": "level", "element_id": "duct", "reason": ""}]}}
        self.assertEqual(ducts_after_drains(payload)["clashes"][0]["reason"], "")
        payload["drains"]["clashes"][0]["reason"] = "UPRIGHT"
        self.assertEqual(ducts_after_drains(payload)["clashes"][0]["reason"], "NO_FREE_HEIGHT")

class RepairedVentTests(unittest.TestCase):
    def test_vent_that_the_pipe_repair_leads_below_a_beam_has_a_low_point(self) -> None:
        drains = Drains()
        drains.fitting("tee", (0, 0, 1))
        drains.pipe("vent", (0.06, 0, 1), (5.94, 0, 1.06), 0.05, "vent")
        drains.fitting("elbow", (6, 0, 1.06), 0.12, "vent")
        drains.pipe("stack", (6, 0, 1.12), (6, 0, 4), 0.05, "vent")
        drains.link("tee", "vent", "elbow", "stack")
        path = [[0.06, 0, 1], [2, 0, 1], [2, 0, 0.6], [4, 0, 0.6], [4, 0, 1.05], [5.94, 0, 1.06]]
        place = {"place_id": 0, "removed_ids": ["vent"], "new_pipes": [{"points_m": path, "radius_m": 0.025}], "kept_pipes": [], "fittings": [], "moved_parts": []}
        result = repair_drains(drains.report, [place], jobs=1)
        self.assertEqual((result["summary"]["low_points_before"], result["summary"]["low_points_after"]), (0, 1))
        self.assertAlmostEqual(result["low_points"][0]["position_m"][2], 0.6, places=2)


if __name__ == "__main__":
    unittest.main()
