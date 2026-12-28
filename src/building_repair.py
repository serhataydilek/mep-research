"""Check any folder of IFC files for pipe clashes and repair them.

    python -m src.building_repair <folder> [--settings file] [--check-only]

Every ``*.ifc`` file of the folder is read into one network of parts, links and services
(``src.ifc_network``).  The folder is inspected first: unreadable files, or files that do not
lie on top of each other, stop the run with a message instead of giving "0 clashes".

A pipe is compared with beams, columns, footings and piles, with ducts, and with the pipes,
equipment and fixtures of the *other* files.  Pipes of one file are not compared with each other.
Only round pipes of the movable services are rerouted; everything else stays.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, field, fields
from functools import partial
import hashlib
import json
from multiprocessing import Pool
from pathlib import Path
import pickle
import time
from typing import Any, Iterable, Literal, Mapping, Sequence

import ifcopenshell
import ifcopenshell.geom
import ifcopenshell.util.unit
import numpy as np

from .ifc_network import (
    Kind, Link, Straight, all_links, contact_links, element_service, geometry_links, port_links, read_straight, service_words, settle_directions,
)
from .mesh_detours import PipeNetwork, Repair, RepairPolicy, mesh_contacts, repair_network, tube_mesh
from .mesh_routing import MeshObstacle, inside_mesh

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "out" / "ifc_meshes"
RESULTS = ROOT / "experiments" / "buildings"
SERVICE_CLASSES = (
    "IfcFlowSegment", "IfcFlowFitting", "IfcFlowController", "IfcFlowTerminal", "IfcFlowMovingDevice", "IfcFlowStorageDevice", "IfcFlowTreatmentDevice",
    "IfcEnergyConversionDevice", "IfcDistributionElement",
)
SAME_PLACE_M = 0.005
VERSION_SHARE, VERSION_PIPES = 0.25, 10  # so many pipes at the same place make two files versions of one network

Element = tuple[str, str, np.ndarray]  # class, name, triangles in metres
Pair = tuple[str, str]


@dataclass(frozen=True)
class Settings:
    """What a building needs beyond its files.  Every field has a default that suits an unknown building."""

    name: str = ""
    credit: str = ""
    files: Mapping[str, str | None] = field(default_factory=dict)  # file name to SHA-256; empty means every file
    movable_kinds: tuple[Kind, ...] = ("pressure", "heating", "vent")
    structure: tuple[str, ...] = ("IfcBeam", "IfcColumn", "IfcFooting", "IfcPile")
    clash_files: tuple[str, ...] | None = None  # files whose parts count as clashes; by default all other files
    penetrable: tuple[str, ...] = ("IfcWall", "IfcSlab", "IfcCovering")
    inside_allowed: tuple[str, ...] = ()  # words in the names of walls that pipes may run inside
    clearances_m: tuple[float, ...] = (0.025, 0.01)


@dataclass(frozen=True)
class Finding:
    level: Literal["stop", "warning", "info"]
    code: str
    text: str


@dataclass
class Report:
    """One building, read and ready to be checked."""

    settings: Settings
    findings: list[Finding] = field(default_factory=list)
    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    elements: dict[str, Element] = field(default_factory=dict)
    file_of: dict[str, str] = field(default_factory=dict)
    straights: dict[str, Straight] = field(default_factory=dict)
    services: dict[str, tuple[str, Kind, str]] = field(default_factory=dict)  # class, kind and matching word of every service part
    links: list[Link] = field(default_factory=list)

    @property
    def stopped(self) -> bool:
        return any(item.level == "stop" for item in self.findings)


@dataclass(frozen=True)
class Clashes:
    network: PipeNetwork
    stuck: frozenset[str]  # parts of the movable services that have to stay
    clashes: dict[Pair, list[float]]
    unknown_service: dict[Pair, list[float]]  # clashes of pipes that are never moved because their service is unknown
    connections: frozenset[Pair]


def load_settings(path: Path | None) -> Settings:
    if path is None:
        return Settings()
    data = json.loads(path.read_text(encoding="utf-8"))
    unknown = set(data) - {item.name for item in fields(Settings)}
    if unknown:
        raise ValueError(f"{path.name}: unknown settings {', '.join(sorted(unknown))}")
    return Settings(**{key: tuple(value) if isinstance(value, list) else value for key, value in data.items()})


# Reading


def _meshes(model: Any, digest: str, cache: Path | None) -> dict[str, Element]:
    """World-coordinate triangles of every physical element, cached because large files take minutes."""
    path = cache / f"{digest}.pkl" if cache else None
    if path and path.exists():
        return pickle.loads(path.read_bytes())
    settings = ifcopenshell.geom.settings()
    settings.set("use-world-coords", True)
    skipped = [item for name in ("IfcSpace", "IfcOpeningElement", "IfcFurnishingElement") for item in model.by_type(name)]
    iterator = ifcopenshell.geom.iterator(settings, model, 1, exclude=skipped) if skipped else ifcopenshell.geom.iterator(settings, model, 1)
    meshes: dict[str, Element] = {}
    running = iterator.initialize()
    while running:
        shape = iterator.get()
        faces = np.array(shape.geometry.faces, dtype=int).reshape(-1, 3)
        if len(faces):
            element = model.by_id(shape.id)
            meshes[element.GlobalId] = element.is_a(), element.Name or "", np.array(shape.geometry.verts).reshape(-1, 3)[faces]
        running = iterator.next()
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(pickle.dumps(meshes))
    return meshes


def _service_class(element: Any) -> str:
    """IFC4 has many classes for pipes, valves and so on; the class they share with IFC2X3 is used."""
    return next(name for name in SERVICE_CLASSES if element.is_a(name))


def _read_file(settings: Settings, cache: Path | None, path: Path) -> Finding | dict[str, Any]:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if settings.files.get(path.name) not in (None, digest):
        return Finding("stop", "FILE_CHANGED", f"{path.name} is not the file named in the settings: its checksum differs.")
    try:
        model = ifcopenshell.open(str(path))
        scale = ifcopenshell.util.unit.calculate_unit_scale(model)
        meshes = _meshes(model, digest, cache)
    except Exception as error:  # ifcopenshell raises many types for damaged files
        return Finding("stop", "FILE_NOT_READABLE", f"{path.name} cannot be read as an IFC file ({type(error).__name__}).")
    parts, words, empty = {item.GlobalId: item for item in model.by_type("IfcDistributionElement")}, service_words(), np.empty((0, 3, 3))
    shapes = {name: item[2] for name, item in meshes.items()}
    classes = {name: _service_class(part) for name, part in parts.items()}
    segments = [name for name, kind in classes.items() if kind == "IfcFlowSegment"]
    straights, reasons = {}, Counter()
    for name in segments:
        piece, reason = read_straight(parts[name], shapes.get(name, empty), scale)
        if piece:
            straights[name] = piece
        else:
            reasons[reason] += 1
    links = port_links(model)
    linked = {name for link in links for name in (link.first, link.second)}
    if set(parts) - linked:
        others = {name: shapes[name] for name in parts if name in shapes and name not in straights}
        fittings = {name: mesh for name, mesh in others.items() if classes[name] == "IfcFlowFitting"}
        rest = {name: mesh for name, mesh in others.items() if name not in fittings}
        links = all_links(links, [*geometry_links(straights, others), *contact_links(fittings, rest)])
    straights = settle_directions(straights, shapes, links)
    services = {name: (classes[name], *element_service(part, words)) for name, part in parts.items()}
    _spread_services(services, links)
    programs = [item.ApplicationFullName if item.Version in item.ApplicationFullName else f"{item.ApplicationFullName} {item.Version}" for item in model.by_type("IfcApplication")]
    return {
        "elements": {name: (classes.get(name, item[0]), item[1], item[2]) for name, item in meshes.items()},
        "straights": straights, "services": services, "links": links,
        "info": {
            "sha256": digest, "schema": model.schema, "program": programs[0] if programs else "", "parts": len(meshes),
            "segments": len(segments), "segments_read": len(straights), "segments_not_read": dict(sorted(reasons.items())),
            "ducts_of_unknown_direction": sum(not piece.direction_known for piece in straights.values()),
            "links": dict(sorted(Counter(link.source for link in links).items())),
            "services": dict(sorted(Counter(services[name][1] for name in segments).items())),
        },
    }


def _box(mesh: np.ndarray) -> np.ndarray:
    return np.concatenate([mesh.min(axis=(0, 1)), mesh.max(axis=(0, 1))])


def _apart(boxes: Mapping[str, np.ndarray]) -> list[str]:
    """Files that do not lie on top of the largest group of overlapping files.

    The outermost 2 % of the parts are ignored: a survey point far away is common.
    """
    extent = {name: (np.percentile(box[:, :3], 2, axis=0) - 1, np.percentile(box[:, 3:], 98, axis=0) + 1) for name, box in boxes.items() if len(box)}
    groups: list[set[str]] = []
    for name, (low, high) in extent.items():
        touching = [group for group in groups if any((low <= extent[other][1]).all() and (high >= extent[other][0]).all() for other in group)]
        groups = [group for group in groups if group not in touching] + [set().union({name}, *touching)]
    largest = max(groups, key=lambda group: sum(len(boxes[name]) for name in group), default=set())
    return sorted(set(extent) - largest)


def _copies(files: Mapping[str, dict[str, Any]]) -> dict[str, dict[str, Pair]]:
    """Service parts that stand at the same place in two files: for each file, part id to (file, id) of the copy that stays.

    The copy in the file with more port links stays, because its connections are certain.
    """
    order = sorted(files, key=lambda name: (-files[name]["info"]["links"].get("ports", 0), name))
    boxes = {name: {part: _box(item[2]) for part, item in files[name]["elements"].items() if part in files[name]["services"]} for name in order}
    copies: dict[str, dict[str, Pair]] = {name: {} for name in files}
    for n, second in enumerate(order):
        for first in order[:n]:
            ids = [part for part in boxes[first] if part not in copies[first]]
            if not ids:
                continue
            known = np.array([boxes[first][part] for part in ids])
            for part, box in boxes[second].items():
                if part in copies[second]:
                    continue
                for k in np.flatnonzero(np.abs(known - box).max(axis=1) <= SAME_PLACE_M):
                    one, two = files[first]["straights"].get(ids[k]), files[second]["straights"].get(part)
                    sizes_match = not (one and two) or np.allclose((one.width_m, one.height_m), (two.width_m, two.height_m), rtol=0.02)
                    if files[first]["services"][ids[k]][0] == files[second]["services"][part][0] and sizes_match:
                        copies[second][part] = first, ids[k]
                        break
    return copies


def _older_versions(files: Mapping[str, dict[str, Any]], copies: Mapping[str, Mapping[str, Pair]]) -> dict[Pair, set[str]]:
    """Parts to set aside because the other file holds another version of the same pipes.

    Two versions cut their pipes at different places, so only some of them match one by one.  When many
    do, all parts of the services that both files contain are taken from the file whose copies stay.
    """
    result = {}
    for file, found in copies.items():
        services = files[file]["services"]
        kinds = lambda name: {kind for part, kind, _ in files[name]["services"].values() if part == "IfcFlowSegment"} - {"unknown"}
        for first in sorted({home for home, _ in found.values()}):
            shared = kinds(file) & kinds(first)
            pipes = [part for part, (part_class, kind, _) in services.items() if part_class == "IfcFlowSegment" and kind in shared]
            same = sum(found.get(part, ("",))[0] == first for part in pipes)
            if same >= VERSION_PIPES and same >= VERSION_SHARE * len(pipes):
                result[file, first] = {part for part, (_, kind, _) in services.items() if kind in shared and part not in found}
    return result


def _spread_services(services: dict[str, tuple[str, Kind, str]], links: Sequence[Link]) -> None:
    """Give fittings and valves without a service of their own the one that all their linked pipes share."""
    joined: dict[str, set[str]] = defaultdict(set)
    for link in links:
        joined[link.first].add(link.second)
        joined[link.second].add(link.first)
    for _ in range(3):  # a few steps, for fittings that sit on each other
        found = {}
        for name, (kind_of_part, kind, _) in services.items():
            near = {services[other][1] for other in joined[name] if other in services} - {"unknown"}
            if kind == "unknown" and kind_of_part != "IfcFlowSegment" and len(near) == 1:
                found[name] = kind_of_part, near.pop(), "linked parts"
        services.update(found)


def inspect_building(paths: Sequence[Path], settings: Settings, *, cache: Path | None = CACHE, jobs: int = 4) -> Report:
    """Read all files and say what is missing before anything is computed from them."""
    report, note = Report(settings), lambda *item: report.findings.append(Finding(*item))
    paths = sorted((path for path in paths if not settings.files or path.name in settings.files), key=lambda path: path.name)
    for name in sorted(set(settings.files) - {path.name for path in paths}):
        note("stop", "FILE_MISSING", f"{name} is named in the settings but is not in the folder.")
    read = partial(_read_file, settings, cache)
    if jobs > 1 and len(paths) > 1:
        largest = sorted(paths, key=lambda path: -path.stat().st_size)
        with Pool(min(jobs, 3, len(paths))) as pool:
            by_path = dict(zip(largest, pool.map(read, largest, chunksize=1)))
    else:
        by_path = {path: read(path) for path in paths}
    files = {path.name: by_path[path] for path in paths if not isinstance(by_path[path], Finding)}
    report.findings += [by_path[path] for path in paths if isinstance(by_path[path], Finding)]
    for name, item in files.items():
        if not item["elements"]:
            note("warning", "NO_SHAPES", f"{name} has no 3D shapes and is ignored.")
    apart = _apart({name: np.array([_box(item[2]) for item in data["elements"].values()]) for name, data in files.items() if data["elements"]})
    if apart:
        note("stop", "MODELS_DO_NOT_OVERLAP", f"{', '.join(apart)}: does not lie at the same place as the other files. The files probably use different origins.")

    copies = _copies(files)
    versions = _older_versions(files, copies)
    set_aside = {file: set().union(*(parts for (second, _), parts in versions.items() if second == file)) for file in files}
    names: dict[Pair, str] = {}  # (file, IFC id) to the id used here
    for file, data in files.items():
        for part in {**data["elements"], **data["services"]}:
            if part not in copies[file]:
                names[file, part] = part if part not in report.file_of else f"{part}@{file}"
                report.file_of[names[file, part]] = file
    for file, found in copies.items():
        for first, count in sorted(Counter(first for first, _ in found.values()).items()):
            note("warning", "DUPLICATE_PARTS", f"{count} parts of {file} stand at the same place as parts of {first}. The copies in {file} are ignored.")
        names |= {(file, part): names[home] for part, home in found.items()}
    for (file, first), parts in versions.items():
        note("warning", "TWO_VERSIONS", f"{file} and {first} contain two versions of the same pipes. {len(parts)} more parts of these services in {file} are ignored.")
    links = set()
    for file, data in files.items():
        own = {part: names[file, part] for part in {**data["elements"], **data["services"]} if part not in copies[file]}
        report.files[file] = {**data["info"], "parts_ignored": len(copies[file]) + len(set_aside[file])}
        for target, key in ((report.elements, "elements"), (report.straights, "straights"), (report.services, "services")):
            # A part that was set aside keeps its service, so that what is linked to it stays in place.
            target.update({own[part]: item for part, item in data[key].items() if part in own and (key == "services" or part not in set_aside[file])})
        for link in data["links"]:
            pair = sorted((names[file, link.first], names[file, link.second]))
            if pair[0] != pair[1]:
                links.add(Link(*pair, link.source))
    report.links = sorted({(link.first, link.second): link for link in sorted(links, key=lambda link: link.source == "ports")}.values())

    segments = [name for name, item in report.services.items() if item[0] == "IfcFlowSegment" and name in report.elements]
    if not any(report.services[name][1] != "electrical" for name in segments):
        note("stop", "NO_PIPES_OR_DUCTS", "None of the files contains pipes or ducts as single parts.")
    elif not any(item[0].startswith(settings.structure) for item in report.elements.values()):
        note("warning", "NO_STRUCTURE", "No beams, columns, footings or piles were found, so clashes with the structure cannot be seen.")
    unknown = Counter(":".join(report.elements[name][1].split(":")[:2]) or "no name" for name in segments if report.services[name][1] == "unknown")
    if unknown:
        listed = ", ".join(f"{name} ({count})" for name, count in unknown.most_common(5))
        note("info", "UNKNOWN_SERVICE", f"{sum(unknown.values())} pipes or ducts have no known service. They are checked but never moved: {listed}.")
    if missing := len(segments) - sum(name in report.straights for name in segments):
        note("info", "NOT_STRAIGHT", f"{missing} pipes or ducts are bent, flexible or not understood. They stay in place.")
    if turned := sum(not piece.direction_known for piece in report.straights.values()):
        note("info", "DIRECTION_UNKNOWN", f"{turned} rectangular ducts do not show in which direction they run.")
    if inferred := sum(link.source == "geometry" for link in report.links):
        note("info", "LINKS_FROM_GEOMETRY", f"{inferred} of {len(report.links)} links between parts are not stored in the files and were read from positions.")
    return report


# Checking


def movable_network(
    kinds: Mapping[str, tuple[str, str]], links: Sequence[Pair], axes: Mapping[str, Any], centres: Mapping[str, Any], services: Sequence[str],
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


def surface_clashes(pieces: Mapping[str, np.ndarray], hard: Mapping[str, np.ndarray]) -> dict[Pair, list[float]]:
    """Every (piece, hard element) pair whose surfaces cut each other, with a location."""
    if not hard:
        return {}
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
    """A pipe end inside a chiller or boiler is a connection, not a clash: two files cannot be linked by ports."""
    return element[0] == "IfcEnergyConversionDevice" and bool(inside_mesh(np.array(ends, dtype=float), element[2]).any())


def hard_parts(report: Report, file: str) -> dict[str, np.ndarray]:
    """What a pipe of this file must not touch: the structure, all ducts, and the service parts of other files."""
    settings = report.settings
    allowed = lambda other: other != file and (settings.clash_files is None or other in settings.clash_files)
    return {
        name: item[2] for name, item in report.elements.items()
        if item[0].startswith(settings.structure)
        or name in report.services and (allowed(report.file_of[name]) or report.file_of[name] == file and report.services[name][1] == "air")
    }


def find_clashes(report: Report) -> Clashes:
    axes = {name: (item.start, item.end, item.width_m / 2) for name, item in report.straights.items() if item.shape == "round"}
    centres = {name: ((item[2].min(axis=(0, 1)) + item[2].max(axis=(0, 1))) / 2).tolist() for name, item in report.elements.items() if name in report.services}
    kinds = {name: (item[0], item[1]) for name, item in report.services.items()}
    network, stuck = movable_network(kinds, [(link.first, link.second) for link in report.links], axes, centres, report.settings.movable_kinds)
    movable = set(network.segments) | set(network.fittings)
    unknown = {name for name, (kind, service) in kinds.items() if kind == "IfcFlowSegment" and service == "unknown"}
    by_file: dict[str, list[str]] = defaultdict(list)
    for name in sorted(movable | stuck | unknown):
        if name in report.elements:
            by_file[report.file_of[name]].append(name)
    found: dict[Pair, list[float]] = {}
    for file, pieces in by_file.items():
        found |= surface_clashes({name: report.elements[name][2] for name in pieces}, hard_parts(report, file))
    # Two pipes of different files that touch are found from both sides: keep the side that can move.
    for one, two in sorted(found):
        if (two, one) in found and (one, two) in found:
            del found[(two, one) if one in movable or two not in movable else (one, two)]
    connections = {(piece, name) for piece, name in found if piece in axes and ends_in_equipment(axes[piece][:2], report.elements[name])}
    split = lambda chosen: {pair: point for pair, point in found.items() if pair not in connections and (pair[0] in unknown) == chosen}
    return Clashes(network, frozenset(stuck), split(False), split(True), frozenset(connections))


# Repairing


def group_places(repairs: Sequence[Repair], clashes: Mapping[Pair, Sequence[float]]) -> list[tuple[list[Repair], list[Pair]]]:
    """One place per group of clashes: each clash goes to the nearest repair of its part.

    A repair without a clash of its own handles another stretch of an already listed clash and
    joins that place, so no clash or place is counted twice.
    """
    def gap(repair: Repair, pair: Pair) -> float:
        return min((float(np.linalg.norm(np.subtract(spot, clashes[pair]))) for spot in repair.spots), default=0.0)

    pairs: list[list[Pair]] = [[] for _ in repairs]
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


def _place(group: Sequence[Repair], pairs: Sequence[Pair], report: Report, found: Clashes) -> dict[str, Any]:
    done = [item for item in group if item.status == "CLEARED"]
    clashing, taken = {name for item in group for name in item.clashing_ids}, {name for item in done for name in item.removed_ids}
    touched, segments = clashing | taken, found.network.segments
    services = {report.services[name][2] for name in touched if name in segments} or {
        report.services[other][2] for link in report.links if {link.first, link.second} & touched for other in (link.first, link.second) if other in segments}
    gaps = [item.minimum_gap_m for item in done if item.minimum_gap_m is not None]
    pipes = lambda key: [{"radius_m": round(radius, 5), "points_m": _rounded(points)} for item in done for points, radius in getattr(item, key)]
    return {
        "services": sorted(services), "status": "CLEARED" if len(done) == len(group) else "PARTLY_CLEARED" if done else "NOT_CLEARED",
        "reasons": sorted({reason for item in group if item not in done for reason in item.reasons}),
        "clashing_ids": sorted(clashing), "removed_ids": sorted(taken),
        "original_clashes": [{"part_id": piece, "element_id": name, "class": report.elements[name][0], "position_m": found.clashes[piece, name]} for piece, name in pairs],
        "new_pipes": pipes("new_pipes"), "kept_pipes": pipes("kept_pipes"),
        "clearance_m": min((item.clearance_m for item in done), default=None), "minimum_gap_m": round(min(gaps), 5) if gaps else None,
        "penetrations": [{"element_id": p.obstacle_id, "class": report.elements[p.obstacle_id][0], "length_m": round(p.length_m, 4)} for item in done for p in item.penetrations],
    }


def _clashing(job: tuple[Mapping[str, np.ndarray], Mapping[str, np.ndarray]]) -> set[frozenset[str]]:
    return {frozenset(pair) for pair in surface_clashes(*job)}


def clashes_outside(report: Report, found: Clashes, jobs: int) -> int:
    """Clashes of drains, ducts and everything else that this program checks but does not repair.

    Only files with repairable pipes count.  Pipes of unknown service are counted on their own.
    """
    known = set(found.network.segments) | set(found.network.fittings) | found.stuck | {piece for piece, _ in found.unknown_service}
    tasks = []
    for file in sorted({report.file_of[name] for name in found.network.segments}):
        names = [name for name, item in report.services.items() if report.file_of[name] == file and name in report.elements and name not in known
                 and item[0] in ("IfcFlowSegment", "IfcFlowFitting", "IfcFlowController") and item[1] != "electrical"]
        hard = hard_parts(report, file)
        tasks += [({name: report.elements[name][2] for name in names[n::4 * jobs]}, hard) for n in range(4 * jobs)]
    if jobs == 1:
        return len(set().union(*map(_clashing, tasks)))
    with Pool(jobs) as pool:
        return len(set().union(*pool.map(_clashing, tasks, chunksize=1)))


def repair_building(report: Report, *, jobs: int = 4) -> dict[str, Any]:
    """Repair every clash that can be repaired and measure the whole result again."""
    if report.stopped:
        raise ValueError("; ".join(item.text for item in report.findings if item.level == "stop"))
    settings, elements, found = report.settings, report.elements, find_clashes(report)
    original, links = found.clashes, [(link.first, link.second) for link in report.links]
    movable = set(found.network.segments) | set(found.network.fittings)
    clashes: dict[str, list[str]] = defaultdict(list)
    for piece, name in original:
        clashes[piece].append(name)
    penetrable = lambda item: item[0].startswith(settings.penetrable)
    inside = lambda item: item[0].startswith("IfcWall") and any(word in item[1] for word in settings.inside_allowed)
    obstacles = [MeshObstacle(name, item[2], penetrable=penetrable(item)) for name, item in elements.items() if not inside(item)]
    policy = RepairPolicy(clearances_m=settings.clearances_m)
    repairs = repair_network(found.network, obstacles, {name: others for name, others in clashes.items() if name in movable}, policy,
                             jobs=jobs, report=lambda text: print(text, flush=True))
    repairs += [Repair("NOT_CLEARED", frozenset({name}), reasons=("FITTING_ON_A_FIXED_PART",)) for name in sorted(set(clashes) & found.stuck)]

    # Everything is measured again as closed tubes with the same surface test as the original parts.
    new = {f"{n}/new/{k}": tube_mesh(*pipe) for n, item in enumerate(repairs) for k, pipe in enumerate(item.new_pipes)}
    leftovers = {f"{n}/kept/{k}": pipe for n, item in enumerate(repairs) for k, pipe in enumerate(item.kept_pipes)}
    removed = {name for item in repairs for name in item.removed_ids}
    neighbours = {name for pair in links if set(pair) & removed for name in pair}
    others = {name: item[2] for name, item in elements.items() if name not in removed and name not in neighbours and not penetrable(item)}
    new_clashes = surface_clashes(new, others)
    ids = sorted(new)
    crossing = [(a, b) for n, a in enumerate(ids) for b in ids[n + 1:] if a.split("/")[0] != b.split("/")[0] and len(mesh_contacts(new[a], new[b]))]
    by_file: dict[str, dict[str, np.ndarray]] = defaultdict(dict)
    for name, pipe in {**new, **leftovers}.items():
        by_file[report.file_of[min(repairs[int(name.split("/")[0])].removed_ids)]][name] = new[name] if name in new else tube_mesh(*pipe)
    after = {pair for pair in original if not set(pair) & removed}
    for file, pieces in by_file.items():
        hard = {name: mesh for name, mesh in hard_parts(report, file).items() if name not in removed}
        after |= {(piece, name) for piece, name in surface_clashes(pieces, hard)
                  if piece in new or not ends_in_equipment(leftovers[piece][0], elements[name])}

    places = [_place(group, pairs, report, found) for group, pairs in group_places(repairs, original)]
    places.sort(key=lambda place: (place["status"], place["clashing_ids"]))
    outside = clashes_outside(report, found, jobs)
    return {
        "schema_version": 2, "dataset": settings.name,
        "building": {"name": settings.name, "credit": settings.credit, "files": report.files},
        "findings": [{"level": item.level, "code": item.code, "text": item.text} for item in report.findings],
        "policy": {"clearances_tried_m": policy.clearances_m, "windows_m": policy.windows_m, "penetrable_classes": settings.penetrable,
                   "maximum_penetration_m": policy.maximum_penetration_m, "inside_allowed": settings.inside_allowed, "movable_kinds": settings.movable_kinds,
                   "structure_classes": settings.structure, "clash_files": settings.clash_files},
        "summary": {
            "movable_parts": len(movable), "places": len(places), "places_repaired": sum(place["status"] == "CLEARED" for place in places),
            "places_partly_repaired": sum(place["status"] == "PARTLY_CLEARED" for place in places),
            "clashes_before": len(original), "clashes_after": len(after), "new_pipe_clashes": len(new_clashes), "equipment_connections": len(found.connections),
            "new_pipe_to_new_pipe_clashes": len(crossing), "clashes_of_unknown_service": len(found.unknown_service),
            "clashes_out_of_scope": outside,
        },
        "places": [{"place_id": n, **place} for n, place in enumerate(places)],
    }


def ifc_files(folder: Path) -> list[Path]:
    return sorted(path for path in folder.iterdir() if path.suffix.lower() == ".ifc")


def load_building(folder: Path, settings_path: Path | None, *, cache: Path | None = CACHE, jobs: int = 4) -> Report:
    settings = load_settings(settings_path)
    if not settings.name:
        settings = Settings(**{**{item.name: getattr(settings, item.name) for item in fields(Settings)}, "name": folder.resolve().name})
    return inspect_building(ifc_files(folder), settings, cache=cache, jobs=jobs)


def _against(pairs: Iterable[Pair], report: Report) -> str:
    counted = Counter(f"{report.elements[name][0]} in {report.file_of[name]}" for _, name in pairs)
    return "".join(f"\n  {count:5} with {what}" for what, count in counted.most_common())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path)
    parser.add_argument("--settings", type=Path, help="JSON file, see config/buildings/")
    parser.add_argument("--check-only", action="store_true", help="find clashes but repair nothing")
    parser.add_argument("--output", type=Path, help="results file; by default experiments/buildings/<name>/results.json")
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()
    started = time.perf_counter()
    report = load_building(args.folder, args.settings, jobs=args.jobs)
    for item in report.findings:
        print(f"{item.level.upper():8}{item.text}")
    if report.stopped:
        return 2
    if args.check_only:
        found = find_clashes(report)
        print(f"{len(found.clashes)} clashes of pipes that may move{_against(found.clashes, report)}")
        print(f"{len(found.unknown_service)} clashes of pipes without a known service{_against(found.unknown_service, report)}")
        return 0
    payload = repair_building(report, jobs=args.jobs)
    output = args.output or RESULTS / args.folder.resolve().name / "results.json"
    if args.settings and not args.output:
        output = RESULTS / args.settings.stem / "results.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(payload["summary"], indent=1), f"{time.perf_counter() - started:.0f} s", output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
