"""Run NCR-TREE on the 4x3 synthetic benchmark and validate its layouts independently.

``python -m src.negotiated_benchmark`` rewrites ``experiments/negotiated_v1``.  The five
published methods and their archived comparison are not changed by this module.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
from multiprocessing import Pool
from pathlib import Path
from typing import Any

from .config import load_building_config
from .constructability import load_constructability_config, verify_route_result
from .coordinator import run_pcore_multi_round_benchmark
from .demand import SYSTEM_ORDER, generate_benchmark_cases, load_service_definitions
from .gravity_routing import endpoint_candidates
from .layout_validation import Bounds, LayoutReport, LayoutRoute, validate_layout
from .negotiated_routing import METHOD_ID, NegotiationConfig, SystemNet, load_negotiation_config, negotiate_nets
from .route_geometry import Segment, compress_path_cells, nominal_half_extents, swept_segment_aabb
from .routing import AStarResult, route_metrics
from .visualization_export import validate_multi_system_fixture, write_fixture
from .voxel import OccupancyGrid, build_occupancy_grids, extract_ifc_obstacles, snap_anchor_to_free_cell

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "experiments" / "negotiated_v1"
BASELINE_ID = "P-CORE-6C2B"
VIEWER_CASE, VIEWER_FIXTURE = "s03-d03", ROOT / "viewer" / "ncr_s03_d03_fixture.json"
# Benchmark anchors may be snapped to a free voxel at most two 0.1 m cells away.
SNAP_TOLERANCE_M = 0.2


@dataclass(frozen=True)
class BenchmarkInputs:
    root: Path
    cases: dict[str, dict[str, Any]]
    configs: dict[str, dict[str, Any]]
    grids: dict[tuple[str, str], OccupancyGrid]
    obstacles: dict[str, tuple[tuple[str, Bounds], ...]]
    definitions: dict[str, Any]
    constraints: dict[str, Any]
    negotiation: NegotiationConfig


def load_inputs(root: Path = ROOT) -> BenchmarkInputs:
    scenarios, demands = root / "experiments/scenarios", root / "experiments/demands"
    systems = root / "config/mep_systems.json"
    cases = {case["case_id"]: case for case in generate_benchmark_cases(scenarios, demands, systems)}
    manifest = json.loads((scenarios / "manifest.json").read_text(encoding="utf-8"))["scenarios"]
    configs = {item["scenario_id"]: load_building_config(scenarios / item["config_file"]) for item in manifest}
    obstacles = {}
    for scenario_id, config in configs.items():
        solids, shaft = extract_ifc_obstacles(config)
        obstacles[scenario_id] = (*solids, ("shaft", shaft))
    return BenchmarkInputs(
        root, cases, configs, build_occupancy_grids(scenarios, systems), obstacles, load_service_definitions(systems),
        load_constructability_config(root / "config/constructability.json"),
        load_negotiation_config(root / "config/negotiated.json"),
    )


def _terminal_and_root(request: dict[str, Any]) -> tuple[str, str]:
    """Drainage flows terminal to egress; every other system flows egress to terminal."""
    ends = request["start_anchor"], request["end_anchor"]
    return ends if request["system"] == "drainage" else ends[::-1]


def _anchors(case: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["anchor_id"]: item for item in (*case["egress_anchors"], *case["terminal_anchors"])}


def build_nets(case: dict[str, Any], grids: dict[tuple[str, str], OccupancyGrid]) -> tuple[list[SystemNet], dict[str, Any]]:
    """Give each system one root.  Drainage uses its lowest egress and highest terminal snaps."""
    anchors, endpoints, nets = _anchors(case), {}, []
    for system in SYSTEM_ORDER:
        requests = [item for item in case["connection_requests"] if item["system"] == system]
        roots = {_terminal_and_root(item)[1] for item in requests}
        if len(roots) != 1:
            raise ValueError(f"{case['case_id']} {system} must have exactly one egress.")
        grid, root = grids[case["scenario_id"], system], roots.pop()

        def snap(name: str, highest: bool) -> dict[str, Any]:
            if system != "drainage":
                return snap_anchor_to_free_cell(grid, anchors[name])
            order = sorted(endpoint_candidates(grid, anchors[name]), key=lambda item: item["grid_index"][2])
            return order[-1 if highest else 0]

        endpoints[root] = snap(root, highest=False)
        terminals = {}
        for item in requests:
            name = _terminal_and_root(item)[0]
            endpoints[name] = snap(name, highest=True)
            terminals[item["connection_id"]] = tuple(endpoints[name]["grid_index"])
        nets.append(SystemNet(system, tuple(endpoints[root]["grid_index"]), terminals, system == "drainage"))
    return nets, endpoints


def run_case(inputs: BenchmarkInputs, case_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Route one case; return it in the shared route-result format with its summary."""
    demand = inputs.cases[case_id]
    nets, endpoints = build_nets(demand, inputs.grids)
    grids = {system: inputs.grids[demand["scenario_id"], system] for system in SYSTEM_ORDER}
    result = negotiate_nets(nets, grids, inputs.definitions, inputs.negotiation,
                            clearance_m=inputs.configs[demand["scenario_id"]]["routing"]["clearance_m"])
    routes = []
    for request in demand["connection_requests"]:
        path = result.paths[request["system"], request["connection_id"]]
        if path is not None and request["system"] != "drainage":
            path = path[::-1]
        search = AStarResult(path is not None, path or (), len(path) - 1 if path else None, 0)
        metrics = route_metrics(search, grids[request["system"]].spec.voxel_size_m)
        metrics.pop("expanded_node_count")
        routes.append({
            "case_id": case_id, "scenario_id": demand["scenario_id"], "demand_profile_id": demand["demand_profile_id"],
            "connection_id": request["connection_id"], "system": request["system"], "path_found": path is not None,
            "start": endpoints[request["start_anchor"]], "end": endpoints[request["end_anchor"]],
            "path_cells": [list(cell) for cell in path or ()], **metrics,
        })
    case = {
        "case_id": case_id, "scenario_id": demand["scenario_id"], "demand_profile_id": demand["demand_profile_id"],
        "connection_count": len(routes), "connection_requests": demand["connection_requests"], "routes": routes,
    }
    return case, {**summarize_case(case, inputs), "converged": result.converged,
                  "conflict_cells_by_iteration": list(result.conflict_cells_by_iteration)}


def layout_record(case: dict[str, Any], inputs: BenchmarkInputs) -> dict[str, Any]:
    """Compact publishable geometry: terminal-to-root corner points in metres."""
    routes = []
    for route in case["routes"]:
        if not route["path_found"]:
            continue
        cells = route["path_cells"] if route["system"] == "drainage" else route["path_cells"][::-1]
        segments = compress_path_cells(cells, inputs.grids[case["scenario_id"], route["system"]].spec)
        points = [[round(value, 6) for value in point] for point in (segments[0].start, *(item.end for item in segments))]
        corners = [
            point for index, point in enumerate(points)
            if index in (0, len(points) - 1) or sum(a != b for a, b in zip(points[index - 1], points[index + 1])) > 1
        ]
        routes.append({"system": route["system"], "connection_id": route["connection_id"], "points_m": corners})
    return {"case_id": case["case_id"], "scenario_id": case["scenario_id"], "routes": routes}


def validate_layout_record(record: dict[str, Any], inputs: BenchmarkInputs) -> LayoutReport:
    """Validate published points against demand anchors and raw IFC boxes, not against a grid."""
    demand, config = inputs.cases[record["case_id"]], inputs.configs[record["scenario_id"]]
    anchors = {name: (item["x_m"], item["y_m"], item["z_m"]) for name, item in _anchors(demand).items()}
    demanded = {
        (item["system"], item["connection_id"]): tuple(anchors[name] for name in _terminal_and_root(item))
        for item in demand["connection_requests"]
    }
    spec = inputs.grids[record["scenario_id"], SYSTEM_ORDER[0]].spec
    zone = (0.0, config["width_m"], 0.0, config["length_m"], spec.origin_z, spec.origin_z + spec.nz * spec.voxel_size_m)
    routes = [
        LayoutRoute(item["system"], item["connection_id"], tuple(tuple(point) for point in item["points_m"]))
        for item in record["routes"]
    ]
    return validate_layout(
        routes, demanded, inputs.obstacles[record["scenario_id"]], zone, inputs.definitions,
        clearance_m=config["routing"]["clearance_m"], endpoint_tolerance_m=SNAP_TOLERANCE_M,
        drainage_slope=inputs.constraints["drainage"]["minimum_slope_ratio"],
    )


def summarize_case(case: dict[str, Any], inputs: BenchmarkInputs) -> dict[str, Any]:
    checked = verify_route_result({"cases": [case]}, inputs.grids, inputs.constraints, inputs.definitions)["cases"][0]
    report = validate_layout_record(layout_record(case, inputs), inputs)
    routed = [route for route in case["routes"] if route["path_found"]]
    return {
        "case_id": case["case_id"],
        "requested": len(case["routes"]),
        "routed": len(routed),
        "hard_conflicts": checked["inter_system_hard_conflict_count"],
        "clearance_violations": checked["inter_system_clearance_violation_count"],
        "benchmark_hard_feasible_C0": checked["benchmark_hard_feasible_C0"],
        "validation_status": report.status,
        "validation_reason_counts": report.reason_counts(),
        "minimum_inter_system_gap_m": round(report.minimum_inter_system_gap_m, 6),
        "connection_length_m": round(sum(route["grid_route_length_m"] for route in routed), 6),
        "network_length_m": round(report.network_length_m, 6),
        "connection_bends": sum(route["bend_count"] for route in routed),
        "vertical_travel_m": round(sum(route["vertical_travel_m"] for route in routed), 6),
    }


def _totals(cases: list[dict[str, Any]]) -> dict[str, Any]:
    summed = ("requested", "routed", "hard_conflicts", "clearance_violations", "connection_length_m",
              "network_length_m", "connection_bends", "vertical_travel_m")
    return {
        **{key: round(sum(case[key] for case in cases), 6) for key in summed},
        "feasible_cases": sum(case["benchmark_hard_feasible_C0"] for case in cases),
        "valid_layouts": sum(case["validation_status"] == "VALID" for case in cases),
        "minimum_inter_system_gap_m": min(case["minimum_inter_system_gap_m"] for case in cases),
        "cases": cases,
    }


def viewer_fixture(record: dict[str, Any], inputs: BenchmarkInputs) -> dict[str, Any]:
    """Describe a validated layout in the existing multi-system viewer schema."""
    report = validate_layout_record(record, inputs)
    if report.status != "VALID":
        raise ValueError(f"{record['case_id']} is not a valid layout.")
    demand = inputs.cases[record["case_id"]]
    keys = ("min_x_m", "max_x_m", "min_y_m", "max_y_m", "min_z_m", "max_z_m")
    half_gap = inputs.configs[record["scenario_id"]]["routing"]["clearance_m"] / 2
    edges, connections = [], []
    for route in record["routes"]:
        name, system, points = route["connection_id"], route["system"], [tuple(point) for point in route["points_m"]]
        half = nominal_half_extents(inputs.definitions[system])
        length = sum(sum(abs(a - b) for a, b in zip(u, v)) for u, v in zip(points, points[1:]))
        edges.append({
            "physical_edge_id": f"{METHOD_ID}#{name}", "system": system, "role": "BRANCH", "status": "ROUTED", "reason": None,
            "candidate_id": METHOD_ID, "connection_ids": [name], "world_polyline_m": route["points_m"],
            "grid_path_length_m": round(length, 6),
            "clearance_envelopes": [
                dict(zip(keys, (round(value, 6) for value in swept_segment_aabb(Segment(u, v), *half, half_gap))))
                for u, v in zip(points, points[1:])
            ],
        })
        connections.append({
            "connection_id": name, "system": system, "status": "ROUTED", "strategy": METHOD_ID, "group_id": system,
            "candidate_id": METHOD_ID, "physical_edge_ids": [f"{METHOD_ID}#{name}"], "reason": None,
            "unvalidated_requirements": ["FITTINGS_AND_TRUNK_SIZING"],
        })
    count = len(connections)
    return validate_multi_system_fixture({
        "schema_version": 2, "kind": "MULTI_SYSTEM", "units": "m", "scenario_id": record["scenario_id"],
        "coordinate_frame": f"{record['case_id']} world", "endpoint_cell_mode": METHOD_ID,
        "geometric_clash_certified": False, "collision_free_claimed": False,
        "certification_warning": "Synthetic benchmark layout. Service boxes passed independent validation; fittings, "
                                 "trunk sizing, supports and code compliance are not checked.",
        "systems": list(SYSTEM_ORDER), "junctions": [], "conflicts": [], "edges": edges, "connections": connections,
        "obstacles": [
            {"global_id": f"{kind}/{index}", "ifc_class": kind, "bounds": dict(zip(keys, (round(value, 6) for value in bounds)))}
            for index, (kind, bounds) in enumerate(inputs.obstacles[record["scenario_id"]])
        ],
        "endpoints": [
            {"endpoint_id": name, "system": item["system"], "world_m": [item["x_m"], item["y_m"], item["z_m"]], "snap": None}
            for name, item in sorted(_anchors(demand).items())
        ],
        "required_connection_ids": [item["connection_id"] for item in connections],
        "summary": {"required_connection_count": count, "routed_connection_count": count, "failed_connection_count": 0,
                    "unresolved_connection_count": 0, "unsupported_connection_count": 0},
        "diagnostics_summary": {"grid_level_verdict": "INDEPENDENT_BOX_VALIDATION_PASSED", "inter_system_conflicting_pair_count": 0,
                                "inter_system_shared_cell_pair_count": 0, "same_system_unexplained_overlap_pair_count": 0},
    })


_worker_inputs: BenchmarkInputs


def _start_worker(root: Path) -> None:
    global _worker_inputs
    _worker_inputs = load_inputs(root)


def _run_worker(case_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    case, summary = run_case(_worker_inputs, case_id)
    return layout_record(case, _worker_inputs), summary


def _baseline(root: Path) -> list[dict[str, Any]]:
    inputs = load_inputs(root)
    result = run_pcore_multi_round_benchmark(
        root / "experiments/scenarios", root / "experiments/demands", root / "config/mep_systems.json",
        root / "config/constructability.json", root / "config/coordinator.json",
    )
    return [summarize_case({**case, "connection_requests": inputs.cases[case["case_id"]]["connection_requests"]}, inputs)
            for case in result["cases"]]


def run_benchmark(root: Path = ROOT, *, jobs: int = 4) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (results, layouts) for all cases, with P-CORE measured by the same checks."""
    inputs = load_inputs(root)
    # Densest cases first keeps the worker pool evenly loaded; output order is fixed below.
    order = sorted(inputs.cases, key=lambda name: (-len(inputs.cases[name]["connection_requests"]), name))
    with Pool(jobs, _start_worker, (root,)) as pool:
        baseline = pool.apply_async(_baseline, (root,))
        rows = sorted(pool.map(_run_worker, order, chunksize=1), key=lambda row: row[1]["case_id"])
        methods = {METHOD_ID: _totals([row[1] for row in rows]), BASELINE_ID: _totals(baseline.get())}
    files = sorted([*(root / "experiments/scenarios").glob("*.json"), *(root / "experiments/demands").glob("*.json"),
                    *(root / "config" / name for name in ("mep_systems.json", "constructability.json", "coordinator.json", "negotiated.json"))])
    return (
        {"schema_version": 1, "methods": methods,
         "input_sha256": {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}},
        {"schema_version": 1, "method_id": METHOD_ID, "units": "m", "point_order": "TERMINAL_TO_ROOT", "cases": [row[0] for row in rows]},
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()
    results, layouts = run_benchmark(jobs=args.jobs)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "results.json").write_text(json.dumps(results, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (args.output / "layouts.json").write_text(json.dumps(layouts, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")
    record = next(case for case in layouts["cases"] if case["case_id"] == VIEWER_CASE)
    write_fixture(viewer_fixture(record, load_inputs()), VIEWER_FIXTURE)
    for name, row in results["methods"].items():
        print(name, {key: value for key, value in row.items() if key != "cases"})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
