import json
import unittest

from src.building_repair import Settings
from src.building_viewer import engineering_view
from src.engineering_report import CODES, check_engineering
from src.pipe_data import PipeData
from tests.test_drain_network import Drains


class ReportTests(unittest.TestCase):
    def setUp(self) -> None:
        building = Drains(engineering="us")
        building.pipe("pipe", (0, 0, 0), (6, 0, 0), 0.02, "pressure")
        building.report.services["pipe"] = "IfcFlowSegment", "pressure", "Hot Water"
        building.report.data["pipe"] = PipeData("copper", 0.018, 3.0, None)
        building.part("lower floor", "IfcSlab", (-5, -5, -3.2), (30, 5, -3))
        building.part("beam", "IfcBeam", (2.5, -1, 0.02), (3, 1, 0.3))
        self.report = building.report
        self.result = check_engineering(self.report, {"places": [], "drains": {"low_points": [{"part_id": "pipe", "position_m": [1, 0, 0]}], "summary": {"low_points_before": 0}, "moved": []}})

    def test_every_issue_has_a_sentence_a_value_a_limit_and_a_source(self) -> None:
        self.assertEqual({item["code"] for item in self.result["issues"]}, {"TOO_FAST", "NO_ROOM_FOR_INSULATION", "NOTHING_ABOVE", "LOW_POINT"})
        for item in self.result["issues"]:
            with self.subTest(code=item["code"]):
                self.assertIn(item["code"], CODES)
                self.assertTrue(item["text"].endswith("."))
                self.assertNotIn("{", item["text"])
                self.assertEqual(len(item["position_m"]), 3)
                self.assertTrue(self.result["sources"][item["source"]])
                self.assertEqual({type(item["value"]), type(item["limit"])}, {float})
        json.dumps(self.result)

    def test_sentences(self) -> None:
        text = {item["code"]: item["text"] for item in self.result["issues"]}
        self.assertEqual(text["TOO_FAST"], "The water runs at 3.0 m/s. At most 1.5 m/s are allowed.")
        self.assertEqual(text["NO_ROOM_FOR_INSULATION"], "Only 10 mm are free beside a beam. Insulation and free space need 35 mm.")

    def test_summary_fits_the_list(self) -> None:
        summary, issues = self.result["summary"], self.result["issues"]
        self.assertEqual(summary["issues"], {code: sum(item["code"] == code for item in issues) for code in CODES if any(item["code"] == code for item in issues)})
        self.assertEqual((summary["speed"]["checked"], summary["speed"]["of"]), (1, 1))
        self.assertAlmostEqual(summary["insulation"]["short_after_m"], sum(item["length_m"] for item in issues if item["code"] == "NO_ROOM_FOR_INSULATION"), places=1)
        self.assertEqual(summary["insulation"]["short_after_m"], summary["insulation"]["short_before_m"])
        self.assertEqual(summary["hangers"]["planned"], len(self.result["hangers"]))
        self.assertEqual(summary["low_points"], {"before": 0, "after": 1})
        self.assertEqual(self.result["country"], "United States")

    def test_what_was_not_checked_is_said(self) -> None:
        self.report.services["pipe"] = "IfcFlowSegment", "pressure", "Cold Water"
        self.report.data["pipe"] = PipeData()
        result = check_engineering(self.report, {"places": []})
        self.assertIn("no thickness of insulation for cold water", " ".join(result["not_checked"]))
        self.assertIn("speed", " ".join(result["not_checked"]))
        self.assertIn("material", " ".join(result["not_checked"]))

    def test_view_lists_every_kind_once_with_its_places(self) -> None:
        view = engineering_view(self.result)
        self.assertEqual([item["title"] for item in view["kinds"]], [CODES[code][0] for code in self.result["summary"]["issues"]])
        self.assertEqual(sum(len(item["spots"]) for item in view["kinds"]), len(self.result["issues"]))
        for item in view["kinds"]:
            for x, y, z, text, source in item["spots"]:
                self.assertIsInstance(text, str)
                self.assertTrue(view["sources"][source])
        self.assertTrue(any("not approved" in line for line in view["lines"]))

    def test_no_country(self) -> None:
        self.report.settings = Settings(name="test")
        self.assertEqual(check_engineering(self.report, {"places": []})["rules"], "us")


if __name__ == "__main__":
    unittest.main()
