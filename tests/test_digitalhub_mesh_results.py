"""Checks on the published Phase 12 DigitalHub results; the IFC files are not needed."""

from __future__ import annotations

import json
from math import dist, hypot
from pathlib import Path
import unittest

DATA = Path(__file__).resolve().parents[1] / "experiments" / "digitalhub_v1"


class DigitalHubMeshResultsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.payload = json.loads((DATA / "phase12_mesh_results.json").read_text(encoding="utf-8"))
        cls.cases = {case["request_id"]: case for case in cls.payload["cases"]}

    def test_statuses_match_the_documented_outcome(self) -> None:
        self.assertEqual({name: case["status"] for name, case in self.cases.items()}, {
            "DH11B-V1": "VALID", "DH11B-H1": "VALID", "DH11B-H2": "VALID_WITH_PENETRATIONS",
            "DH11B-S1": "VALID_WITH_PENETRATIONS", "DH11B-S2": "NO_ACCEPTED_ROUTE",
        })
        crossings = {name: len(case["accepted_route"]["check"]["penetrations"]) for name, case in self.cases.items() if case["accepted_route"]}
        self.assertEqual(crossings, {"DH11B-V1": 0, "DH11B-H1": 0, "DH11B-H2": 2, "DH11B-S1": 1})

    def test_accepted_routes_join_the_ports_and_never_touch_an_obstacle(self) -> None:
        for name, case in self.cases.items():
            if case["accepted_route"] is None:
                continue
            with self.subTest(name):
                points, check = case["accepted_route"]["points_m"], case["accepted_route"]["check"]
                self.assertLess(dist(points[0], case["start"]["position"]), 1e-4)
                self.assertLess(dist(points[-1], case["goal"]["position"]), 1e-4)
                self.assertAlmostEqual(sum(dist(a, b) for a, b in zip(points, points[1:])), check["length_m"], places=4)
                self.assertEqual(check["violations"], [])
                self.assertGreater(check["minimum_gap_m"], 0.0)

    def test_accepted_drain_falls_on_every_segment(self) -> None:
        points = self.cases["DH11B-S1"]["accepted_route"]["points_m"]
        for a, b in zip(points, points[1:]):
            self.assertGreaterEqual((b[2] - a[2]) / hypot(b[0] - a[0], b[1] - a[1]), 0.01 - 1e-4)

    def test_phase11b_ventilation_endpoints_were_not_the_recorded_ports(self) -> None:
        document = json.loads((DATA / "phase11b_requests.json").read_text(encoding="utf-8"))
        requests = document["requests"] if isinstance(document, dict) else document
        old = next(item for item in requests if item["request_id"] == "DH11B-V1")
        for side, used, end, error in (("start_interface", "start_m", "start", 0.141), ("end_interface", "goal_m", "goal", 0.0615)):
            port = old[side]["retained_port"]["world_m"]
            self.assertAlmostEqual(dist(port, old[used]), error, places=3)
            self.assertLess(dist(port, self.cases["DH11B-V1"][end]["position"]), 1e-6)

    def test_dataset_is_the_pinned_revision(self) -> None:
        manifest = json.loads((DATA / "dataset_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(self.payload["ifc_sha256"], {item["file_name"]: item["sha256"] for item in manifest["files"]})


if __name__ == "__main__":
    unittest.main()
