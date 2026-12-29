import unittest

import numpy as np

from src.engineering import load_rules
from src.repaired_building import repaired_building
from src.room_checks import check_room
from tests.test_drain_network import Drains

RULES = load_rules("us")  # hot water up to 1 1/4 inch: 25.4 mm of insulation and 10 mm of free space
NEEDED = 0.0354


class RoomTests(unittest.TestCase):
    def scene(self, word="Hot Water", length=6.0):
        building = Drains()
        building.pipe("pipe", (0, 0, 0), (length, 0, 0), 0.02, "pressure")
        building.report.services["pipe"] = "IfcFlowSegment", "pressure", word
        return building

    def beside(self, building, name, gap, low=0.0, high=6.0, kind="IfcBeam", service=None):
        """A box above the pipe, so far away from it."""
        building.part(name, kind, (low, -0.05, 0.01 + gap), (high, 0.05, 0.3 + gap), service)
        return building

    def test_exact_limit(self) -> None:
        for gap, short in ((NEEDED + 0.002, 0.0), (NEEDED - 0.002, 6.0)):
            room = check_room(self.beside(self.scene(), "beam", gap).report, RULES)
            with self.subTest(gap=gap):
                self.assertAlmostEqual(room.checked_m["hot water"], 6.0)
                self.assertAlmostEqual(room.short_m["hot water"], short)
                self.assertEqual([(item.code, item.part_id, item.other_id) for item in room.issues], [("NO_ROOM_FOR_INSULATION", "pipe", "beam")] if short else [])

    def test_issue(self) -> None:
        (issue,) = check_room(self.beside(self.scene(), "beam", 0.012, 2.0, 2.5).report, RULES).issues
        self.assertAlmostEqual(issue.value, 0.012, places=3)
        self.assertAlmostEqual(issue.limit, NEEDED)
        self.assertTrue(0.5 <= issue.length_m <= 0.65, issue.length_m)
        self.assertTrue(1.95 <= issue.position_m[0] <= 2.55)
        self.assertIn("Energy Conservation", issue.source)
        self.assertIn("this project", issue.source)

    def test_two_near_spots_are_two_issues(self) -> None:
        building = self.beside(self.beside(self.scene(), "one", 0.01, 1.0, 1.2), "two", 0.01, 4.0, 4.2)
        room = check_room(building.report, RULES)
        self.assertEqual([item.other_id for item in room.issues], ["one", "two"])
        self.assertLess(room.short_m["hot water"], 0.7)

    def test_two_insulated_pipes_need_both_thicknesses(self) -> None:
        for apart, found in ((0.0254 * 2 + 0.01 + 0.002, 0), (0.0254 * 2 + 0.01 - 0.002, 2)):
            building = self.scene()
            building.pipe("return", (0, 0.02 + apart, 0), (6, 0.02 + apart, 0), 0.02, "pressure")
            building.report.services["return"] = "IfcFlowSegment", "pressure", "Hot Water Return"
            with self.subTest(apart=apart):
                self.assertEqual(len(check_room(building.report, RULES).issues), found)

    def test_pipe_without_a_value_is_not_checked(self) -> None:
        room = check_room(self.beside(self.scene("Cold Water"), "beam", 0.0).report, RULES)
        self.assertEqual((room.checked_m, room.issues), ({}, ()))
        self.assertAlmostEqual(room.no_value_m["cold water"], 6.0)

    def test_wall_that_the_pipe_crosses_does_not_count(self) -> None:
        building = self.scene()
        building.part("wall", "IfcWallStandardCase", (3, -2, -2), (3.3, 2, 2))
        self.assertEqual(check_room(building.report, RULES).issues, ())
        building.part("beside", "IfcWallStandardCase", (0, 0.02, -2), (6, 0.2, 2))
        self.assertEqual([item.other_id for item in check_room(building.report, RULES).issues], ["beside"])

    def test_pipe_inside_a_thick_wall_does_not_count(self) -> None:
        building = self.scene(length=2.0)
        building.part("wall", "IfcWall", (-1, -0.03, -2), (3, 0.03, 2))
        self.assertEqual(check_room(building.report, RULES).issues, ())

    def test_joined_parts_do_not_count(self) -> None:
        building = self.scene()
        building.fitting("elbow", (6.02, 0, 0), 0.04, "pressure")
        building.pipe("on", (6.02, 0, 0.02), (6.02, 0, 2), 0.02, "pressure")
        building.link("pipe", "elbow", "on")
        self.assertEqual(check_room(building.report, RULES).issues, ())

    def test_repair_is_told_apart(self) -> None:
        building = self.beside(self.scene(), "beam", 0.012, 2.0, 2.5)
        self.assertEqual([item.by_repair for item in check_room(building.report, RULES).issues], [False])
        moved = {"beam": {"beam"}}
        self.assertEqual([item.by_repair for item in check_room(building.report, RULES, moved).issues], [True])
        drawn = check_room(building.report, RULES)
        self.assertEqual([item.by_repair for item in check_room(building.report, RULES, moved, drawn).issues], [False])  # it was there before
        nearer = self.beside(self.scene(), "beam", 0.002, 2.0, 2.5).report
        self.assertEqual([item.by_repair for item in check_room(nearer, RULES, moved, drawn).issues], [True])  # but not as near as now

    def test_every_pair_as_drawn_counts_not_only_the_nearest(self) -> None:
        building = self.beside(self.beside(self.scene(), "near", 0.005), "beam", 0.012)
        building.report.elements["beam"] = "IfcBeam", "beam", building.report.elements["beam"][2] * (1, 1, -1)  # below the pipe
        drawn = check_room(building.report, RULES)
        self.assertEqual({item.other_id for item in drawn.issues}, {"near"})
        del building.report.elements["near"]
        self.assertEqual([item.by_repair for item in check_room(building.report, RULES, {"beam": {"beam"}}, drawn).issues], [False])

    def test_new_piece_is_compared_with_the_old_pipe(self) -> None:
        building = self.beside(self.scene(), "beam", 0.012, 2.0, 2.5)
        drawn = check_room(building.report, RULES)
        report = building.report
        for table in (report.elements, report.straights, report.services):
            table["pipe of place 1, piece 0"] = table.pop("pipe")
        self.assertEqual([item.by_repair for item in check_room(report, RULES, {"pipe of place 1, piece 0": {"pipe"}}, drawn).issues], [False])
        self.assertEqual([item.by_repair for item in check_room(report, RULES, {"pipe of place 1, piece 0": {"other"}}, drawn).issues], [True])

    def test_piece_where_the_old_pipe_was_is_compared_with_it(self) -> None:
        """The other part moved, and it is no nearer than before."""
        building = self.beside(self.scene(), "beam", 0.012, 2.0, 2.5)
        drawn, report = check_room(building.report, RULES), building.report
        for table in (report.elements, report.straights, report.services):
            table["pipe of place 1, piece 0"] = table.pop("pipe")
        for kept, blamed in (({}, True), ({"pipe of place 1, piece 0": {"pipe"}}, False)):
            self.assertEqual([item.by_repair for item in check_room(report, RULES, {"beam": {"beam"}}, drawn, kept).issues], [blamed])

    def test_german_pipe_in_the_build_up_of_a_floor_needs_less(self) -> None:
        for low, found in ((-0.05, 1), (-0.01 - 0.017, 0), (-0.01 - 0.013, 1)):
            building = self.scene()
            building.part("floor", "IfcSlab", (0, -3, low), (6, 3, 0.2) if low > -0.05 else (6, 3, low + 0.02))
            building.part("slab", "IfcSlab", (0, -3, low - 0.2), (6, 3, low))
            with self.subTest(low=low):
                issues = check_room(building.report, load_rules("germany")).issues
                self.assertEqual(len(issues), found)
                self.assertTrue(all(("floor" in item.source) == (low > -0.05) for item in issues))


class RepairedBuildingTests(unittest.TestCase):
    def test_new_pieces_are_pipes_with_service_and_size(self) -> None:
        building = Drains()
        building.pipe("pipe", (0, 0, 0), (6, 0, 0), 0.02, "pressure")
        building.report.services["pipe"] = "IfcFlowSegment", "pressure", "Hot Water"
        building.fitting("elbow", (6.05, 0, 0), 0.1, "pressure")
        building.link("pipe", "elbow")
        building.part("beam", "IfcBeam", (2.5, -1, -0.1), (3, 1, 0.1))
        path = [[0, 0, 0], [2, 0, 0], [2, 0, 0.13], [4, 0, 0.13], [4, 0, 0], [6, 0, 0]]
        place = {"place_id": 3, "removed_ids": ["pipe"], "new_pipes": [{"points_m": path, "radius_m": 0.01}], "kept_pipes": [], "moved_parts": [],
                 "fittings": [{"kind": "elbow", "position_m": [2, 0, 0], "ends_m": [[1.97, 0, 0], [2, 0, 0.03]], "radius_m": 0.01, "body_radius_m": 0.013}]}
        after, changed, kept = repaired_building(building.report, {"places": [place], "ducts": None, "drains": None})
        pieces = sorted(name for name in changed if name in after.straights)
        self.assertEqual(pieces, [f"pipe of place 3, piece {number}" for number in (1, 2, 3)])  # the first and the last lie where the pipe was
        self.assertEqual({after.services[name] for name in pieces}, {("IfcFlowSegment", "pressure", "Hot Water")})
        self.assertNotIn("pipe", after.elements)
        # The pipe as one long body would stand in the way of its own pieces.
        self.assertEqual([name for name, item in after.elements.items() if name in changed and name not in pieces], ["repaired place 3, piece 1"])
        room = check_room(after, RULES, changed)
        self.assertEqual({frozenset(changed[name]) for name in pieces}, {frozenset({"pipe"})})
        self.assertEqual(kept, {f"pipe of place 3, piece {number}": {"pipe"} for number in (0, 4)})
        self.assertEqual({(item.other_id, item.by_repair) for item in room.issues}, {("beam", True)})
        self.assertAlmostEqual(min(item.value for item in room.issues), 0.02, places=3)

    def test_moved_valve_is_joined_to_its_new_pipe(self) -> None:
        building = Drains()
        building.pipe("pipe", (0, 0, 0), (6, 0, 0), 0.02, "pressure")
        building.report.services["pipe"] = "IfcFlowSegment", "pressure", "Hot Water"
        building.part("valve", "IfcFlowController", (4.9, -0.03, -0.03), (5.1, 0.03, 0.1), "pressure")
        matrix = [[1, 0, 0, -2], [0, 1, 0, 0], [0, 0, 1, 0.3]]
        place = {"place_id": 0, "removed_ids": ["pipe"], "new_pipes": [{"points_m": [[0, 0, 0.3], [6, 0, 0.3]], "radius_m": 0.01}], "kept_pipes": [], "fittings": [],
                 "moved_parts": [{"part_id": "valve", "part_ids": ["valve"], "start_m": [2.9, 0, 0.3], "end_m": [3.1, 0, 0.3], "matrix": matrix}]}
        after, changed, _ = repaired_building(building.report, {"places": [place]})
        self.assertIn("valve", changed)
        self.assertEqual(check_room(after, RULES, changed).issues, ())

    def test_duct_with_an_offset_becomes_pieces(self) -> None:
        building = Drains()
        building.pipe("duct", (0, 0, 0), (6, 0, 0), 0.3, "air")
        building.fitting("bend", (6.2, 0, 0), 0.4, "air")
        building.link("duct", "bend")
        ducts = {"moved": [{"part_id": "duct", "stretches": [[0, 3, 0.0], [3, 6, -0.2]]}], "offsets": [{"part_id": "duct", "start_m": 2, "length_m": 0.5, "from_m": 0.0, "to_m": -0.2, "angle_deg": 45}], "adjusted": []}
        after, changed, kept = repaired_building(building.report, {"places": [], "ducts": ducts, "drains": None})
        self.assertNotIn("duct", after.elements)
        lines = {name: (line.start, line.end) for name, line in after.straights.items()}
        self.assertEqual({name: tuple(np.round(end, 3).tolist() for end in ends) for name, ends in lines.items()},
                         {"duct, piece 0": ([0, 0, 0], [2, 0, 0]), "duct, piece 1": ([2.5, 0, -0.2], [6, 0, -0.2])})
        self.assertEqual({name for name in after.elements if name.startswith("duct")}, {*lines, "duct, offset 0"})
        self.assertEqual({after.services[name][1] for name in after.elements if name.startswith("duct")}, {"air"})
        self.assertEqual({name: set(old) for name, old in changed.items()}, {"duct, piece 1": {"duct"}, "duct, offset 0": {"duct"}})
        self.assertEqual(kept, {"duct, piece 0": {"duct"}})
        self.assertIn(("bend", "duct, piece 1"), {(link.first, link.second) for link in after.links})

    def test_results_without_repairs_change_nothing(self) -> None:
        building = Drains().stack()
        after, changed, kept = repaired_building(building.report, {"places": []})
        self.assertEqual((after.elements.keys(), changed, kept), (building.report.elements.keys(), {}, {}))
        self.assertTrue(np.array_equal(after.elements["level"][2], building.report.elements["level"][2]))


if __name__ == "__main__":
    unittest.main()
