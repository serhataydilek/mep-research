"""Find and clear pipe clashes in the public Medical-Dental Clinic model.

    python -m src.clinic_coordination path/to/medical_dental

Scope: hot water, cold water, vent and hydronic pipes of the plumbing model, with their
fittings, where they cut into ducts, equipment, beams, columns or footings.  Waste and storm
pipes are left out because the source model draws them level, so a local repair cannot give
them a fall.

IFC2X3 ports in this model state which parts are joined but carry no position.  Pipe ends
are therefore read from the exact swept solids of the pipe segments.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from functools import partial
import hashlib
import json
from multiprocessing import Pool
from pathlib import Path
import pickle
import time
from typing import Any, Mapping, Sequence

import ifcopenshell
import ifcopenshell.geom
import ifcopenshell.util.placement as placement
import ifcopenshell.util.unit
import numpy as np

from .mesh_detours import PipeNetwork, Repair, RepairPolicy, mesh_contacts, repair_network, tube_mesh
from .mesh_routing import MeshObstacle, inside_mesh

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "experiments" / "medical_dental_v1" / "coordination_results.json"
CACHE = ROOT / "out" / "medical_dental_meshes"
SHA256 = {
    "Architectural": "2ac970ce065ecac4e0c9e5f453a257169e90d0067f419b7e33533a64ef837880",
    "Structural": "325287b375f154dc79504c4bbf67b40c501f458f23a8c4ba13b27171e00533d8",
    "HVAC": "39c88a79f48fbe56da86afb0fb3ebd188f8930df3df7dbfbd9ecaa535aaeab9b",
    "Plumbing": "e662a8d0273694b745a313fc18ee8d4916db03453caa8f9d00d4d80b62bb6e23",
    "Electrical": "70c436de1f1e8a860acfba61b68da1c9243d18dcbbddb98b88b550a642d95d32",
}
PENETRABLE = ("IfcWall", "IfcSlab", "IfcCovering")
HARD_STRUCTURE = ("IfcBeam", "IfcColumn", "IfcFooting")
SERVICES = ("Hot Water", "Cold Water", "Vent", "Mechanical Pipe")

Element = tuple[str, str, np.ndarray]  # class, name, triangles in metres


def model_path(data_dir: Path, role: str) -> Path:
    path = data_dir / f"Clinic_{role}.ifc"
    if hashlib.sha256(path.read_bytes()).hexdigest() != SHA256[role]:
        raise ValueError(f"{path.name} is not the pinned revision.")
    return path


def load_meshes(data_dir: Path, role: str) -> dict[str, Element]:
    """World-coordinate triangles of every physical element, cached because plumbing takes minutes."""
    path, cache = model_path(data_dir, role), CACHE / f"{role}.pkl"
    if cache.exists():
        return pickle.loads(cache.read_bytes())
    model = ifcopenshell.open(str(path))
    settings = ifcopenshell.geom.settings()
    settings.set("use-world-coords", True)
    skipped = [item for name in ("IfcSpace", "IfcOpeningElement", "IfcFurnishingElement") for item in model.by_type(name)]
    iterator = ifcopenshell.geom.iterator(settings, model, 1, exclude=skipped)
    meshes: dict[str, Element] = {}
    running = iterator.initialize()
    while running:
        shape = iterator.get()
        faces = np.array(shape.geometry.faces, dtype=int).reshape(-1, 3)
        if len(faces):
            element = model.by_id(shape.id)
            meshes[element.GlobalId] = element.is_a(), element.Name or "", np.array(shape.geometry.verts).reshape(-1, 3)[faces]
        running = iterator.next()
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(pickle.dumps(meshes))
    return meshes


def pipe_axes(model: Any) -> dict[str, tuple[tuple[float, ...], tuple[float, ...], float]]:
    """Exact end points and radius of every segment that is one extruded circle."""
    scale, axes = ifcopenshell.util.unit.calculate_unit_scale(model), {}
    for element in model.by_type("IfcFlowSegment"):
        items = [item for shape in element.Representation.Representations for item in shape.Items]
        if len(items) != 1 or not items[0].is_a("IfcExtrudedAreaSolid") or not items[0].SweptArea.is_a("IfcCircleProfileDef"):
            continue
        solid = items[0]
        matrix = placement.get_local_placement(element.ObjectPlacement) @ placement.get_axis2placement(solid.Position)
        centre = np.array([*solid.SweptArea.Position.Location.Coordinates[:2], 0, 1], dtype=float)
        start = (matrix @ centre)[:3]
        direction = matrix[:3, :3] @ np.array(solid.ExtrudedDirection.DirectionRatios, dtype=float)
        end = start + direction / np.linalg.norm(direction) * solid.Depth
        axes[element.GlobalId] = tuple(map(float, start * scale)), tuple(map(float, end * scale)), float(solid.SweptArea.Radius * scale)
    return axes


def part_links(model: Any) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    """All parts with ports, and the pairs of parts whose ports are connected."""
    host = {item.RelatingPort.id(): item.RelatedElement for item in model.by_type("IfcRelConnectsPortToElement")}
    links = set()
    for item in model.by_type("IfcRelConnectsPorts"):
        one, two = host.get(item.RelatingPort.id()), host.get(item.RelatedPort.id())
        if one and two and one.GlobalId != two.GlobalId:
            links.add(tuple(sorted((one.GlobalId, two.GlobalId))))
    return {element.GlobalId: element for element in host.values()}, sorted(links)


def movable_network(
    kinds: Mapping[str, tuple[str, str]], links: Sequence[tuple[str, str]], axes: Mapping[str, Any], centres: Mapping[str, Any], services: Sequence[str],
) -> tuple[PipeNetwork, set[str]]:
    """Pipes of the chosen services and the fittings between them.

    ``kinds`` gives the IFC class and service of each part.  Also returns the parts of these
    services that must stay: fittings that sit directly on a fixture or valve, end caps, and
    pipes without an exact axis.
    """
    joined: dict[str, set[str]] = defaultdict(set)
    for one, two in links:
        joined[one].add(two)
        joined[two].add(one)
    in_service = {name for name, (kind, service) in kinds.items() if kind == "IfcFlowSegment" and service in services}
    segments = {name for name in in_service if name in axes}
    movable = segments | {name for name, (kind, _) in kinds.items() if kind == "IfcFlowFitting" and len(joined[name]) > 1 and name in centres}
    while loose := {name for name in movable - segments if joined[name] - movable}:
        movable -= loose
    network = PipeNetwork(
        {name: axes[name] for name in sorted(segments)}, {name: tuple(centres[name]) for name in sorted(movable - segments)},
        tuple(pair for pair in links if pair[0] in movable or pair[1] in movable),
    )
    near = {name for name, (kind, _) in kinds.items() if kind == "IfcFlowFitting" and joined[name] & in_service
            and not any(kinds[other][0] == "IfcFlowSegment" and other not in in_service for other in joined[name])}
    return network, (in_service | near) - movable


def is_stud_wall(element: Element) -> bool:
    return element[0].startswith("IfcWall") and "Stud" in element[1]


def surface_clashes(pieces: Mapping[str, np.ndarray], hard: Mapping[str, np.ndarray]) -> dict[tuple[str, str], list[float]]:
    """Every (piece, hard element) pair whose surfaces cut each other, with a location."""
    names = np.array(sorted(hard))
    low, high = np.array([hard[name].min(axis=(0, 1)) for name in names]), np.array([hard[name].max(axis=(0, 1)) for name in names])
    found = {}
    for piece, mesh in pieces.items():
        for name in names[((low <= mesh.max(axis=(0, 1))) & (high >= mesh.min(axis=(0, 1)))).all(axis=1)]:
            points = mesh_contacts(mesh, hard[name])
            if len(points):
                found[piece, str(name)] = [round(float(v), 3) for v in (points.min(axis=0) + points.max(axis=0)) / 2]
    return found


def ends_in_equipment(ends: Sequence[Sequence[float]], element: Element) -> bool:
    """A pipe end inside the chiller is a connection, not a clash: the two files cannot be linked by ports."""
    return element[0] == "IfcEnergyConversionDevice" and bool(inside_mesh(np.array(ends, dtype=float), element[2]).any())


def group_places(repairs: Sequence[Repair], clashes: Mapping[tuple[str, str], Sequence[float]]) -> list[tuple[list[Repair], list[tuple[str, str]]]]:
    """One place per group of clashes: each clash goes to the nearest repair of its part.

    A repair without a clash of its own handles another stretch of an already listed clash and
    joins that place, so no clash or place is counted twice.
    """
    def gap(repair: Repair, pair: tuple[str, str]) -> float:
        return min((float(np.linalg.norm(np.subtract(spot, clashes[pair]))) for spot in repair.spots), default=0.0)

    pairs: list[list[tuple[str, str]]] = [[] for _ in repairs]
    for pair in clashes:
        candidates = [n for n, repair in enumerate(repairs) if pair[0] in repair.clashing_ids]
        pairs[min(candidates, key=lambda n: gap(repairs[n], pair))].append(pair)
    groups = {n: [repairs[n]] for n, own in enumerate(pairs) if own}
    for n, own in enumerate(pairs):
        if not own:
            _, home = min((gap(repairs[n], pair), m) for m in groups for pair in pairs[m] if pair[0] in repairs[n].clashing_ids)
            groups[home].append(repairs[n])
    return [(groups[n], pairs[n]) for n in groups]


def _rounded(points: Any) -> list[list[float]]:
    return [[round(float(v), 5) for v in point] for point in points]


def coordinate(data_dir: Path, *, jobs: int = 4) -> dict[str, Any]:
    with Pool(min(jobs, 3)) as pool:
        roles = sorted(SHA256, key=lambda role: -(data_dir / f"Clinic_{role}.ifc").stat().st_size)
        meshes = dict(zip(roles, pool.map(partial(load_meshes, data_dir), roles, chunksize=1)))
    model = ifcopenshell.open(str(model_path(data_dir, "Plumbing")))
    axes, (parts, links) = pipe_axes(model), part_links(model)
    elements = {name: item for role in sorted(meshes) for name, item in meshes[role].items()}
    plumbing = meshes["Plumbing"]
    kinds = {name: (part.is_a(), part.Name.split(":")[1] if part.Name and ":" in part.Name else "") for name, part in parts.items()}
    centres = {name: ((item[2].min(axis=(0, 1)) + item[2].max(axis=(0, 1))) / 2).tolist() for name, item in plumbing.items()}
    network, stuck = movable_network(kinds, links, axes, centres, SERVICES)
    hard = {name: item[2] for role in ("Structural", "HVAC") for name, item in meshes[role].items() if role == "HVAC" or item[0].startswith(HARD_STRUCTURE)}
    movable = set(network.segments) | set(network.fittings)
    original = surface_clashes({name: plumbing[name][2] for name in sorted(movable | stuck) if name in plumbing}, hard)
    connections = {(piece, name) for piece, name in original if piece in axes and ends_in_equipment(axes[piece][:2], elements[name])}
    original = {pair: point for pair, point in original.items() if pair not in connections}
    clashes: dict[str, list[str]] = defaultdict(list)
    for piece, name in original:
        clashes[piece].append(name)
    # Pipes may run inside stud walls; concrete walls, floors and ceilings may only be crossed straight.
    obstacles = [MeshObstacle(name, item[2], penetrable=item[0].startswith(PENETRABLE)) for name, item in elements.items() if not is_stud_wall(item)]
    policy = RepairPolicy()
    repairs = repair_network(network, obstacles, {name: found for name, found in clashes.items() if name in movable}, policy,
                             jobs=jobs, report=lambda text: print(text, flush=True))
    repairs += [Repair("NOT_CLEARED", frozenset({name}), reasons=("FITTING_ON_A_FIXED_PART",)) for name in sorted(set(clashes) & stuck)]
    # Everything is measured again as closed tubes with the same surface test as the original parts.
    new = {f"{n}/new/{k}": tube_mesh(*pipe) for n, item in enumerate(repairs) for k, pipe in enumerate(item.new_pipes)}
    leftovers = {f"{n}/kept/{k}": pipe for n, item in enumerate(repairs) for k, pipe in enumerate(item.kept_pipes)}
    kept = {name: tube_mesh(*pipe) for name, pipe in leftovers.items()}
    removed = {name for item in repairs for name in item.removed_ids}
    neighbours = {name for pair in links if set(pair) & removed for name in pair}
    others = {name: item[2] for name, item in elements.items() if name not in removed and name not in neighbours and not item[0].startswith(PENETRABLE)}
    new_clashes = surface_clashes(new, others)
    ids = sorted(new)
    crossing = [(a, b) for n, a in enumerate(ids) for b in ids[n + 1:] if a.split("/")[0] != b.split("/")[0] and len(mesh_contacts(new[a], new[b]))]
    after = {pair for pair in new_clashes if pair[1] in hard} | {pair for pair in original if pair[0] not in removed}
    after |= {(piece, name) for piece, name in surface_clashes(kept, hard) if not ends_in_equipment(leftovers[piece][0], elements[name])}

    places = []
    for group, pairs in group_places(repairs, original):
        done = [item for item in group if item.status == "CLEARED"]
        status = "CLEARED" if len(done) == len(group) else "PARTLY_CLEARED" if done else "NOT_CLEARED"
        clashing, taken = {name for item in group for name in item.clashing_ids}, {name for item in done for name in item.removed_ids}
        touched = clashing | taken
        services = {kinds[name][1] for name in touched if name in network.segments} or {
            kinds[other][1] for pair in links if set(pair) & touched for other in pair if other in network.segments}
        gaps = [item.minimum_gap_m for item in done if item.minimum_gap_m is not None]
        pipes = lambda key: [{"radius_m": round(radius, 5), "points_m": _rounded(points)} for item in done for points, radius in getattr(item, key)]
        places.append({
            "services": sorted(services), "status": status, "reasons": sorted({reason for item in group if item not in done for reason in item.reasons}),
            "clashing_ids": sorted(clashing), "removed_ids": sorted(taken),
            "original_clashes": [{"part_id": piece, "element_id": name, "class": elements[name][0], "position_m": original[piece, name]} for piece, name in pairs],
            "new_pipes": pipes("new_pipes"), "kept_pipes": pipes("kept_pipes"),
            "clearance_m": min((item.clearance_m for item in done), default=None), "minimum_gap_m": round(min(gaps), 5) if gaps else None,
            "penetrations": [{"element_id": p.obstacle_id, "class": elements[p.obstacle_id][0], "length_m": round(p.length_m, 4)} for item in done for p in item.penetrations],
        })
    places.sort(key=lambda place: (place["status"], place["clashing_ids"]))
    places = [{"place_id": n, **place} for n, place in enumerate(places)]
    outside = {name for name in plumbing if name not in movable | stuck}
    return {
        "schema_version": 1, "dataset": "Medical-Dental Clinic", "ifc_sha256": SHA256,
        "policy": {"clearances_tried_m": policy.clearances_m, "windows_m": policy.windows_m, "penetrable_classes": PENETRABLE,
                   "maximum_penetration_m": policy.maximum_penetration_m, "pipes_may_run_inside": "walls whose type name contains Stud", "services": SERVICES},
        "building": {role: len(meshes[role]) for role in sorted(meshes)},
        "summary": {
            "movable_parts": len(movable), "places": len(places), "places_repaired": sum(place["status"] == "CLEARED" for place in places),
            "places_partly_repaired": sum(place["status"] == "PARTLY_CLEARED" for place in places),
            "clashes_before": len(original), "clashes_after": len(after), "new_pipe_clashes": len(new_clashes), "equipment_connections": len(connections),
            "new_pipe_to_new_pipe_clashes": len(crossing),
            "clashes_out_of_scope": len(surface_clashes({name: plumbing[name][2] for name in sorted(outside)}, hard)),
        },
        "places": places,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("data_dir", type=Path)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()
    started = time.perf_counter()
    payload = coordinate(args.data_dir, jobs=args.jobs)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(payload["summary"], indent=1), f"{time.perf_counter() - started:.0f} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
