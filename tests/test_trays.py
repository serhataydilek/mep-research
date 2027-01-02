import json
import unittest

import numpy as np

from src.building_repair import surface_clashes
from src.duct_moves import new_clashes
from src.duct_repair import changed_ducts, repair_ducts
from src.trays import tray_lines
from tests.test_duct_runs import Ducts


class TrayTests(unittest.TestCase):
    """A short duct that two pieces of equipment hold, and a cable tray that goes through it."""

    def building(self, z=3.1, *, held=True, end=3, **settings):
        ducts = Ducts(**settings)
        ducts.duct("duct", (1.7, 0, 3), (2.3, 0, 3))
        if held:
            ducts.fitting("fan", (1.55, 0, 3), kind="IfcFlowMovingDevice")
            ducts.fitting("unit", (2.45, 0, 3), kind="IfcFlowMovingDevice")
            ducts.link("fan", "duct", "unit")
        self.tray(ducts, "tray", (1.8, -3, z), (2.2, end, z + 0.1))
        return ducts

    def tray(self, ducts, name, low, high, kind="IfcFlowSegment"):
        ducts.part(name, kind, low, high, "electrical", "electrical.ifc")
        ducts.report.trays.add(name)

    def repair(self, ducts):
        result = json.loads(json.dumps(repair_ducts(ducts.report, [], jobs=1)))
        self.new = changed_ducts(ducts.report, result)
        self.assertEqual(new_clashes(ducts.report, self.new, jobs=1), set())
        shape = lambda name: np.concatenate(self.new.get(name, [ducts.report.elements[name][2]]))
        for item in result["clashes"]:
            cut = bool(surface_clashes({"one": shape(item["part_id"])}, {"two": shape(item["element_id"])}))
            self.assertEqual(cut, bool(item["reason"]), item)
        return result

    def test_tray_moves_over_a_duct_that_is_held(self) -> None:
        result = self.repair(self.building())
        move, = result["trays"]
        self.assertEqual((move["whole"], move["direction"], move["moved"], move["file"], move["clashes_solved"]), (["tray"], [0.0, 0.0, 1.0], "75 mm up", "electrical.ifc", 1))
        self.assertEqual([result["summary"][key] for key in ("clashes_after", "tray_lines_moved", "trays_moved", "clashes_solved_by_trays", "slides")], [0, 1, 1, 1, 0])
        self.assertGreaterEqual(self.new["tray"][0][..., 2].min(), 3.15 + 0.025)

    def test_duct_moves_first(self) -> None:
        """The electrical design only changes where the ducts cannot."""
        result = self.repair(self.building(held=False))
        self.assertEqual((result["summary"]["clashes_after"], result["trays"]), (0, []))

    def test_trays_stay_if_the_settings_say_so(self) -> None:
        result = self.repair(self.building(move_trays=False))
        self.assertEqual((result["summary"]["clashes_after"], result["trays"]), (1, []))

    def test_joined_and_touching_trays_move_together(self) -> None:
        ducts = self.building()
        self.tray(ducts, "bend", (1.8, 3, 3.1), (2.2, 3.4, 3.2), "IfcFlowFitting")
        self.tray(ducts, "next", (2.21, 3, 3.1), (5, 3.4, 3.2))  # it touches, but no link says so
        self.tray(ducts, "far", (1.8, 9, 3.1), (2.2, 12, 3.2))
        ducts.link("tray", "bend")
        self.assertEqual(tray_lines(ducts.report), [("bend", "next", "tray"), ("far",)])
        move, = self.repair(ducts)["trays"]
        self.assertEqual(move["whole"], ["bend", "next", "tray"])

    def test_tray_goes_down_or_aside_if_there_is_no_room_above(self) -> None:
        for below, way in ((False, "down"), (True, "aside")):
            with self.subTest(way):
                ducts = self.building(z=3.06, end=0 if below else 3)
                ducts.part("beam", "IfcBeam", (-1, -1.2, 3.17), (5, -1, 3.6))
                if below:
                    ducts.part("low beam", "IfcBeam", (-1, -1.2, 2.0), (5, -1, 3.05))
                result = self.repair(ducts)
                self.assertEqual([move["moved"].split()[-1] for move in result["trays"]], [way])
                self.assertEqual(result["summary"]["clashes_after"], 0)

    def test_tray_stays_if_every_place_would_bring_a_new_clash(self) -> None:
        ducts = self.building()
        ducts.part("beam over", "IfcBeam", (-3, 1, 3.22), (7, 1.2, 4.5))
        ducts.part("beam under", "IfcBeam", (-3, 1, 1.5), (7, 1.2, 3.08))
        result = self.repair(ducts)
        self.assertEqual((result["summary"]["clashes_after"], result["trays"]), (1, []))

    def test_tray_stays_if_something_else_is_joined_to_it_or_lies_in_it(self) -> None:
        for name, low, high, joined in (("board", (1.5, 3.5, 2), (2.5, 3.8, 3.5), True), ("cable", (1.95, -3, 3.11), (1.97, 3, 3.13), False), ("lamp", (1.9, 1, 3.0), (2.1, 1.5, 3.09), False)):
            with self.subTest(name):
                ducts = self.building()
                ducts.part(name, "IfcFlowTerminal", low, high, "electrical", "electrical.ifc")
                if joined:
                    ducts.link("tray", name)
                self.assertEqual(tray_lines(ducts.report), [])
                self.assertEqual(self.repair(ducts)["trays"], [])

    def test_tray_does_not_go_through_a_ceiling(self) -> None:
        ducts = self.building(z=2.8)
        ducts.part("roof", "IfcSlab", (-3, -4, 3.17), (7, 4, 3.4))
        ducts.part("ceiling", "IfcCovering", (-3, -4, 2.74), (7, 4, 2.76))
        result = self.repair(ducts)
        self.assertNotIn("down", [move["moved"].split()[-1] for move in result["trays"]])

    def test_tray_makes_room_for_two_ducts(self) -> None:
        ducts = self.building()
        ducts.duct("second", (1.7, 1, 3.05), (2.3, 1, 3.05))
        for name, x in (("fan 2", 1.55), ("unit 2", 2.45)):
            ducts.fitting(name, (x, 1, 3.05), kind="IfcFlowMovingDevice")
        ducts.link("fan 2", "second", "unit 2")
        result = self.repair(ducts)
        self.assertEqual([result["summary"][key] for key in ("clashes_before", "clashes_after", "tray_lines_moved", "clashes_solved_by_trays")], [2, 0, 1, 2])


if __name__ == "__main__":
    unittest.main()
