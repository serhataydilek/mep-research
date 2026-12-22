"""Phase 12: reroute the five DigitalHub requests on true ports and exact meshes.

The replaced elements, disciplines and storeys are those of the frozen Phase 11B requests.
Endpoints are read again from the IFC ports, because the Phase 11B ventilation endpoints
were duct and pipe edge points up to 0.14 m away from the actual connectors.  Each as-built
route is measured with the same check as a control.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, replace
import hashlib
import json
from multiprocessing import Pool
from pathlib import Path
from typing import Any

import ifcopenshell
import ifcopenshell.geom
import ifcopenshell.util.placement
import numpy as np

from .external_ifc_probe import port_host_map, project_length_scale
from .mesh_routing import MeshObstacle, Port, RouteReport, RouteRequest, check_route, route_request

ROOT = Path(__file__).resolve().parents[1]
REQUESTS = ROOT / "experiments" / "digitalhub_v1" / "phase11b_requests.json"
MANIFEST = ROOT / "experiments" / "digitalhub_v1" / "dataset_manifest.json"
OUTPUT = ROOT / "experiments" / "digitalhub_v1" / "phase12_mesh_results.json"
PENETRABLE_CLASSES = ("IfcWall",)
# Tried in order; the first clearance with an accepted route is reported.
CLEARANCES_M = (0.05, 0.025, 0.01)
DRAIN_SLOPE = 0.01
PORT_AGREEMENT_M = 0.002


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_meshes(path: Path, bounds: tuple[np.ndarray, np.ndarray]) -> dict[str, tuple[str, np.ndarray]]:
    """Tessellate all physical products; keep those whose box touches ``bounds``."""
    model = ifcopenshell.open(str(path))
    settings = ifcopenshell.geom.settings()
    settings.set("use-world-coords", True)
    ignored = [*model.by_type("IfcSpace"), *model.by_type("IfcOpeningElement")]
    iterator = ifcopenshell.geom.iterator(settings, model, 1, exclude=ignored)
    meshes = {}
    running = iterator.initialize()
    while running:
        shape = iterator.get()
        vertices = np.array(shape.geometry.verts).reshape(-1, 3)
        faces = np.array(shape.geometry.faces, dtype=int).reshape(-1, 3)
        if len(faces) and (vertices.min(axis=0) <= bounds[1]).all() and (vertices.max(axis=0) >= bounds[0]).all():
            element = model.by_id(shape.id)
            meshes[element.GlobalId] = element.is_a(), vertices[faces]
        running = iterator.next()
    return meshes


def _port_facts(model: Any, scale: float, global_id: str) -> tuple[np.ndarray, np.ndarray]:
    matrix = ifcopenshell.util.placement.get_local_placement(model.by_guid(global_id).ObjectPlacement)
    return matrix[:3, 3] * scale, matrix[:3, 2]


def request_ports(model: Any, scale: float, request: dict[str, Any], meshes: dict[str, tuple[str, np.ndarray]]) -> tuple[Port, Port]:
    """Exact retained-host ports, pointing from the retained host into the replaced element."""
    ports = []
    for side in ("start_interface", "end_interface"):
        interface = request[side]
        position, axis = _port_facts(model, scale, interface["retained_port"]["global_id"])
        other, _ = _port_facts(model, scale, interface["replaced_port"]["global_id"])
        if np.linalg.norm(position - other) > PORT_AGREEMENT_M:
            raise ValueError(f"{request['request_id']} {side} ports disagree.")
        body = meshes[interface["replaced_host_global_id"]][1].reshape(-1, 3)
        middle = (body.min(axis=0) + body.max(axis=0)) / 2
        if np.dot(middle - position, axis) < 0:
            axis = -axis
        ports.append(Port(tuple(map(float, position)), tuple(map(float, axis))))
    return ports[0], ports[1]


def as_built_centreline(model: Any, scale: float, request: dict[str, Any], ports: tuple[Port, Port]) -> list[tuple[float, float, float]]:
    """Port-to-port chain through the replaced elements; elbows become chords."""
    replaced = request["replaced_host_global_ids"]
    positions: dict[str, list[np.ndarray]] = {name: [] for name in replaced}
    for port_id, host in port_host_map(model).items():
        if host.GlobalId in positions:
            matrix = ifcopenshell.util.placement.get_local_placement(model.by_id(port_id).ObjectPlacement)
            positions[host.GlobalId].append(matrix[:3, 3] * scale)
    chain = [np.array(ports[0].position)]
    for name in replaced:
        for position in sorted(positions[name], key=lambda item: float(np.linalg.norm(item - chain[-1]))):
            if np.linalg.norm(position - chain[-1]) > PORT_AGREEMENT_M:
                chain.append(position)
    if np.linalg.norm(chain[-1] - ports[1].position) > PORT_AGREEMENT_M:
        chain.append(np.array(ports[1].position))
    chain[-1] = np.array(ports[1].position)
    return [tuple(map(float, point)) for point in chain]


def body_radius(request: dict[str, Any]) -> float:
    """Largest radius among the replaced straight segments."""
    return max(
        max((profile["radius_m"] for profile in body["profiles"]), default=body["half_extent_m"])
        for body in request["bodies"] if "Segment" in body["ifc_class"]
    )


def _report(report: RouteReport) -> dict[str, Any]:
    def tidy(value: Any) -> Any:
        if isinstance(value, float):
            return round(value, 6)
        if isinstance(value, dict):
            return {key: tidy(item) for key, item in value.items()}
        return [tidy(item) for item in value] if isinstance(value, (list, tuple)) else value

    return tidy(asdict(report))


def solve(problem: tuple[str, RouteRequest, list[MeshObstacle], list[tuple[float, float, float]]]) -> dict[str, Any]:
    """Check the as-built route for contact, then search at decreasing clearances."""
    request_id, base, obstacles, chain = problem
    control = check_route(replace(base, clearance_m=0.0), chain, obstacles, check_port_axes=False)
    attempts, accepted = [], None
    for clearance in CLEARANCES_M:
        request = replace(base, clearance_m=clearance)
        outcome = route_request(request, obstacles)
        attempt: dict[str, Any] = {"clearance_m": clearance, "search_status": outcome.status, "expanded_nodes": outcome.expanded_nodes}
        attempts.append(attempt)
        if outcome.points is None:
            continue
        report = check_route(request, outcome.points, obstacles)
        attempt["check"] = _report(report)
        if report.status != "INVALID":
            accepted = {"clearance_m": clearance, "points_m": [[round(v, 6) for v in p] for p in outcome.points], "check": attempt["check"]}
            break
    return {
        "request_id": request_id, "radius_m": round(base.radius_m, 6), "minimum_slope": base.minimum_slope,
        "start": asdict(base.start), "goal": asdict(base.goal), "obstacle_count": len(obstacles),
        "as_built": {"points_m": [[round(v, 6) for v in p] for p in chain], "check": _report(control)},
        "attempts": attempts, "accepted_route": accepted,
        "status": accepted["check"]["status"] if accepted else "NO_ACCEPTED_ROUTE",
    }


def load_problems(data_dir: Path, *, jobs: int = 4) -> tuple[list, dict[str, str]]:
    documents = json.loads(REQUESTS.read_text(encoding="utf-8"))
    documents = documents["requests"] if isinstance(documents, dict) else documents
    files = {item["role"]: item for item in json.loads(MANIFEST.read_text(encoding="utf-8"))["files"]}
    hashes = {}
    for role, item in sorted(files.items()):
        hashes[item["file_name"]] = _sha256(data_dir / item["file_name"])
        if hashes[item["file_name"]] != item["sha256"]:
            raise ValueError(f"{item['file_name']} does not match the pinned dataset revision.")
    spans = np.array([[item["start_m"], item["goal_m"]] for item in documents])
    bounds = spans.min(axis=(0, 1)) - 2.0, spans.max(axis=(0, 1)) + 2.0
    # Heaviest models first keeps the pool evenly loaded.
    order = sorted(files, key=lambda role: -files[role]["size_bytes"])
    with Pool(jobs) as pool:
        meshes = dict(zip(order, pool.starmap(load_meshes, [(data_dir / files[role]["file_name"], bounds) for role in order], chunksize=1)))
    problems, models = [], {}
    for item in documents:
        role = item["discipline"]
        if role not in models:
            model = ifcopenshell.open(str(data_dir / files[role]["file_name"]))
            models[role] = model, project_length_scale(model)
        model, scale = models[role]
        ports = request_ports(model, scale, item, meshes[role])
        request = RouteRequest(item["request_id"], *ports, radius_m=body_radius(item), clearance_m=CLEARANCES_M[0],
                               minimum_slope=DRAIN_SLOPE if role == "sanitary" else None)
        chain = as_built_centreline(model, scale, item, ports)
        reach = request.margin_m + 0.5
        low, high = np.min(chain, axis=0) - reach, np.max(chain, axis=0) + reach
        replaced, hosts = set(item["replaced_host_global_ids"]), set(item["boundary_host_global_ids"])
        obstacles = [
            MeshObstacle(name, triangles, penetrable=kind.startswith(PENETRABLE_CLASSES), connected=name in hosts)
            for group in sorted(meshes) for name, (kind, triangles) in sorted(meshes[group].items())
            if name not in replaced and (triangles.min(axis=(0, 1)) <= high).all() and (triangles.max(axis=(0, 1)) >= low).all()
        ]
        problems.append((item["request_id"], request, obstacles, chain))
    return problems, hashes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("data_dir", type=Path, help="DigitalHub Version_1 directory at the pinned revision")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()
    problems, hashes = load_problems(args.data_dir, jobs=args.jobs)
    with Pool(args.jobs) as pool:
        cases = pool.map(solve, problems, chunksize=1)
    payload = {
        "schema_version": 1, "dataset_id": "rwth-digitalhub-v1", "ifc_sha256": hashes,
        "policy": {
            "clearances_tried_m": CLEARANCES_M, "penetrable_classes": PENETRABLE_CLASSES, "drain_minimum_slope": DRAIN_SLOPE,
            "note": "Penetrations are proposals and need architectural and structural approval.",
        },
        "cases": cases,
    }
    args.output.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    for case in cases:
        print(case["request_id"], case["status"], "| as-built", case["as_built"]["check"]["status"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
