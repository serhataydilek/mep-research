import unittest

from src.engineering import load_rules
from src.pipe_data import PipeData
from src.size_checks import check_sizes
from tests.test_drain_network import Drains


class SizeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.us, self.germany = load_rules("us"), load_rules("germany")

    def water(self, word="Hot Water", **data):
        building = Drains()
        building.pipe("pipe", (0, 0, 0), (4, 0, 0), 0.0222, "pressure")
        building.report.services["pipe"] = "IfcFlowSegment", "pressure", word
        building.report.data["pipe"] = PipeData("copper", 0.0199, **data)
        return building.report

    def codes(self, report, rules=None, places=()):
        return [(item.code, item.part_id) for item in check_sizes(report, rules or self.us, places).issues]

    def test_speed(self) -> None:
        for word, speed, found in (("Hot Water", 1.52, []), ("Hot Water", 1.53, [("TOO_FAST", "pipe")]), ("Cold Water", 2.43, []), ("Cold Water", 2.45, [("TOO_FAST", "pipe")]), ("Hot Water", None, []), ("Mechanical Pipe", 9.0, [])):
            with self.subTest(word=word, speed=speed):
                self.assertEqual(self.codes(self.water(word, speed_ms=speed)), found)
        self.assertEqual(self.codes(self.water(speed_ms=9.0), self.germany), [])

    def test_issue_names_value_limit_source_and_place(self) -> None:
        (issue,) = check_sizes(self.water(speed_ms=3.0), self.us, ()).issues
        self.assertEqual((issue.check, issue.value, round(issue.limit, 3), issue.position_m, issue.by_repair), ("sizes", 3.0, 1.524, (2.0, 0.0, 0.0), False))
        self.assertIn("Copper Development", issue.source)

    def test_what_could_be_checked_is_counted(self) -> None:
        report = self.water(speed_ms=1.0)
        report.straights["other"], report.elements["other"], report.services["other"] = report.straights["pipe"], report.elements["pipe"], report.services["pipe"]
        report.data["other"] = PipeData()
        checked = check_sizes(report, self.us, ()).checked
        self.assertEqual((checked["speed"], checked["drain_units"]), ((1, 2, 0), (0, 0, 0)))
        checked = check_sizes(report, self.germany, ()).checked
        self.assertEqual(checked["speed"], (0, 2, 2))  # the rules have no value
        stack = Drains().stack().report
        stack.data["level"] = PipeData("plastic", 0.1282, fixture_units=5.0)
        self.assertEqual(check_sizes(stack, self.us, ()).checked["drain_units"], (0, 1, 1))  # no row for 5 inch

    def test_fixture_units(self) -> None:
        for units, found in ((160.0, []), (161.0, ["level"])):
            building = Drains().stack()
            building.report.data |= {name: PipeData("plastic", 0.1023, fixture_units=units) for name in ("inlet", "level", "outlet")}
            with self.subTest(units=units):
                self.assertEqual([part for code, part in self.codes(building.report) if code == "TOO_MANY_UNITS"], found)  # the table is for level pipes

    def test_pipe_gets_smaller_in_the_flow(self) -> None:
        def scene(inlet, level, outlet):
            building = Drains()
            building.pipe("inlet", (0, 0, 0.06), (0, 0, 3), inlet)
            building.fitting("elbow 1", (0, 0, 0))
            building.pipe("level", (0.06, 0, 0), (5.94, 0, 0), level)
            building.fitting("elbow 2", (6, 0, 0))
            building.pipe("outlet", (6, 0, -0.06), (6, 0, -3), outlet)
            building.link("inlet", "elbow 1", "level", "elbow 2", "outlet")
            return building.report
        for sizes, found in (((0.1, 0.1, 0.1), []), ((0.05, 0.1, 0.15), []), ((0.1, 0.099, 0.1), []), ((0.042, 0.04, 0.042), []), ((0.1, 0.075, 0.1), ["level"]), ((0.1, 0.1, 0.075), ["outlet"])):
            with self.subTest(sizes=sizes):
                self.assertEqual(self.codes(scene(*sizes)), [("SMALLER_DOWNSTREAM", name) for name in found])
        (issue,) = check_sizes(scene(0.1, 0.075, 0.1), self.germany, ()).issues
        self.assertEqual((issue.value, issue.limit, issue.other_id), (0.075, 0.1, "inlet"))

    def test_connection_of_a_water_closet_is_no_reduction(self) -> None:
        for wide, found in ((0.1143, []), (0.15, ["outlet"])):
            building = Drains()
            building.part("closet", "IfcFlowTerminal", (-0.3, -0.3, 0.36), (0.3, 0.3, 0.8), "drain")
            building.pipe("inlet", (0, 0, 0.06), (0, 0, 0.36), wide)
            building.fitting("elbow", (0, 0, 0))
            building.pipe("outlet", (0.06, 0, 0), (3, 0, -0.1), 0.0889)
            building.pipe("stack", (3.06, 0, -0.16), (3.06, 0, -3), 0.0889)
            building.fitting("elbow 2", (3.06, 0, -0.1))
            building.link("closet", "inlet", "elbow", "outlet", "elbow 2", "stack")
            with self.subTest(wide=wide):
                self.assertEqual([part for _, part in self.codes(building.report)], found)

    def test_smaller_side_branch_is_no_reduction(self) -> None:
        building = Drains().stack()
        building.pipe("side", (0, -3, 0), (0, -0.06, 0), 0.05)
        building.link("side", "elbow 1")
        self.assertEqual(self.codes(building.report), [])

    def test_unknown_flow_gives_no_reduction(self) -> None:
        building = Drains()
        building.pipe("one", (0, 0, 0), (3, 0, 0), 0.1)
        building.fitting("reducer", (3, 0, 0))
        building.pipe("two", (3.06, 0, 0), (6, 0, 0), 0.05)
        building.pipe("three", (-6, 0, 0), (-0.06, 0, 0), 0.1)
        building.fitting("joint", (0, 0, 0))
        building.link("three", "joint", "one", "reducer", "two")
        self.assertEqual(self.codes(building.report), [])

    def test_repair_keeps_the_size(self) -> None:
        report = self.water()
        place = lambda radius: {"place_id": 7, "removed_ids": ["pipe"], "new_pipes": [{"radius_m": radius, "points_m": [[0, 0, 0], [0, 0, 1], [4, 0, 1]]}]}
        self.assertEqual(self.codes(report, places=[place(0.0111)]), [])
        (issue,) = check_sizes(report, self.us, [place(0.008)]).issues
        self.assertEqual((issue.code, issue.by_repair, issue.value, issue.limit), ("REPAIR_CHANGED_SIZE", True, 0.016, 0.0222))


if __name__ == "__main__":
    unittest.main()
