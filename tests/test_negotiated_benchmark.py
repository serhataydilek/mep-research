"""NCR-TREE on the 4x3 benchmark: reproduce small cases, re-validate every published layout."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import unittest

from src.negotiated_benchmark import BenchmarkInputs, layout_record, load_inputs, run_case, validate_layout_record, viewer_fixture

ROOT = Path(__file__).resolve().parents[1]
PUBLISHED = ROOT / "experiments" / "negotiated_v1"


class NegotiatedBenchmarkTests(unittest.TestCase):
    inputs: BenchmarkInputs

    @classmethod
    def setUpClass(cls) -> None:
        cls.inputs = load_inputs(ROOT)
        cls.layouts = json.loads((PUBLISHED / "layouts.json").read_text(encoding="utf-8"))["cases"]
        cls.results = json.loads((PUBLISHED / "results.json").read_text(encoding="utf-8"))

    def test_low_demand_cases_reproduce_the_published_layouts(self) -> None:
        published = {case["case_id"]: case for case in self.layouts}
        for case_id in ("s02-d01", "s04-d01"):
            case, summary = run_case(self.inputs, case_id)
            self.assertEqual(layout_record(case, self.inputs), published[case_id])
            self.assertTrue(summary["benchmark_hard_feasible_C0"])
            self.assertEqual(summary["validation_status"], "VALID")

    def test_every_published_layout_passes_independent_validation(self) -> None:
        self.assertEqual(sorted(case["case_id"] for case in self.layouts), sorted(self.inputs.cases))
        self.assertEqual(sum(len(case["routes"]) for case in self.layouts), 292)
        for case in self.layouts:
            report = validate_layout_record(case, self.inputs)
            self.assertEqual((case["case_id"], report.status, report.violations), (case["case_id"], "VALID", ()))
            self.assertGreaterEqual(report.minimum_inter_system_gap_m, 0.05)

    def test_validation_catches_a_removed_and_a_moved_route(self) -> None:
        case = deepcopy(self.layouts[0])
        removed = case["routes"].pop()
        self.assertEqual(validate_layout_record(case, self.inputs).reason_counts(), {"CONNECTION_MISSING": 1})
        moved = deepcopy(removed)
        moved["points_m"] = [[x, y + 1.0, z] for x, y, z in moved["points_m"]]
        case["routes"].append(moved)
        self.assertIn("ENDPOINT_MISMATCH", validate_layout_record(case, self.inputs).reason_counts())

    def test_published_totals_match_their_layouts_and_inputs(self) -> None:
        totals = self.results["methods"]["NCR-TREE"]
        self.assertEqual(
            (totals["routed"], totals["hard_conflicts"], totals["clearance_violations"], totals["feasible_cases"]),
            (292, 0, 0, 12),
        )
        self.assertEqual(totals["valid_layouts"], 12)
        for name, digest in self.results["input_sha256"].items():
            self.assertEqual(hashlib.sha256((ROOT / name).read_bytes()).hexdigest(), digest, name)

    def test_published_viewer_fixture_matches_its_layout(self) -> None:
        layout = next(case for case in self.layouts if case["case_id"] == "s03-d03")
        published = json.loads((ROOT / "viewer" / "ncr_s03_d03_fixture.json").read_text(encoding="utf-8"))
        self.assertEqual(json.loads(json.dumps(viewer_fixture(layout, self.inputs))), published)


if __name__ == "__main__":
    unittest.main()
