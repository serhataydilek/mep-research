"""Routing and scoring must not silently use a clearance other than the configured one."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import unittest

from src.clash import evaluate_route_result_conflicts
from src.clearance_policy import benchmark_v1_policy
from src.demand import SYSTEM_ORDER, load_service_definitions
from src.sequential import block_prior_routes
from src.voxel import build_occupancy_grid

ROOT = Path(__file__).resolve().parents[1]
DEFINITIONS = load_service_definitions(ROOT / "config" / "mep_systems.json")
CONFIG = json.loads((ROOT / "experiments" / "scenarios" / "s01_low.json").read_text(encoding="utf-8"))


def grid(clearance_m: float):
    config = deepcopy(CONFIG)
    config["routing"]["clearance_m"] = clearance_m
    return build_occupancy_grid("s01", config, "water", DEFINITIONS["water"])


def evaluate(clearance_m: float, **options):
    return evaluate_route_result_conflicts(
        {"cases": [{"case_id": "s01-d01", "scenario_id": "s01", "demand_profile_id": "d01", "routes": []}]},
        {("s01", SYSTEM_ORDER[0]): grid(clearance_m)}, DEFINITIONS, "x", "x", "x", {}, **options,
    )


class ClearanceConsistencyTests(unittest.TestCase):
    def test_configured_clearance_other_than_the_scored_one_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "0.1.*0.05"):
            evaluate(0.1)
        with self.assertRaisesRegex(ValueError, "0.1.*0.05"):
            block_prior_routes(grid(0.1), [], DEFINITIONS["water"], DEFINITIONS, target_system="water")

    def test_matching_clearance_or_explicit_policy_is_accepted(self) -> None:
        self.assertEqual(len(evaluate(0.05)["cases"]), 1)
        policy = benchmark_v1_policy(CONFIG, DEFINITIONS)
        self.assertEqual(len(evaluate(0.1, clearance_policy=policy)["cases"]), 1)


if __name__ == "__main__":
    unittest.main()
