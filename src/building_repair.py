"""Check any folder of IFC files for pipe clashes and repair them.

    python -m src.building_repair <folder> [--settings file] [--check-only]

Every ``*.ifc`` file of the folder is read into one network of parts, links and services
(``src.ifc_network``).  The folder is inspected first: unreadable files, or files that do not
lie on top of each other, stop the run with a message instead of giving "0 clashes".

A pipe is compared with beams, columns, footings and piles, with ducts, and with the pipes,
equipment and fixtures of the *other* files.  Pipes of one file are not compared with each other.
Only round pipes of the movable services are rerouted; clashes of drains, ducts and pipes of unknown
service are counted but not repaired.  Results go to ``out/buildings/`` unless ``--output`` is given.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, field, fields, replace
from functools import partial
import hashlib
import json
from multiprocessing import Pool
import os
from pathlib import Path
import pickle
import time
from typing import Any, Callable, Collection, Iterable, Literal, Mapping, Sequence, get_args

import ifcopenshell
import ifcopenshell.geom
import ifcopenshell.util.element
import ifcopenshell.util.unit
import numpy as np

from .ifc_network import (
    Kind, Link, Straight, all_links, contact_links, element_service, end_to_end, geometry_links, joint_face, port_links, read_straight, service_words, settle_directions,
    is_valve, uncertain_joints,
)
from .duct_joints import loose_contacts
from .engineering import room_of, rules_for
from .floor_plates import split_plate
from .mesh_detours import InlinePart, PipeLine, PipeNetwork, Repair, RepairPolicy, at_its_end, end_reach, mesh_contacts, repair_network, tube_mesh
from .mesh_routing import MeshObstacle, Port, inside_mesh, surface_distance
from .pipe_data import PipeData, read_pipe_data
from .pipe_fittings import STRAIGHT_COSINE, read_sizes

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "out" / "ifc_meshes"
CACHE_FORMAT = f"1-{ifcopenshell.version}"  # part of the file names, so that other versions do not reuse old meshes
OUTPUT = ROOT / "out" / "buildings"
RESULTS = ROOT / "experiments" / "buildings"  # published evidence, only written on request
WITHOUT_SHAPE = ("IfcOpeningElement", "IfcFurnishingElement")  # not read, they never block a pipe
SERVICE_CLASSES = (
    "IfcFlowSegment", "IfcFlowFitting", "IfcFlowController", "IfcFlowTerminal", "IfcFlowMovingDevice", "IfcFlowStorageDevice", "IfcFlowTreatmentDevice",
    "IfcEnergyConversionDevice", "IfcDistributionElement",
)
SAME_PLACE_M = 0.005
ON_THE_FACE_M = 0.003  # a pipe that ends this close to the surface of equipment ends at it
VERSION_SHARE, VERSION_PIPES = 0.25, 10  # so many pipes at the same place make two files versions of one network
VERSION_GAP_M = 0.06  # parts this close to the other version are taken for the same part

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
    move_ducts: bool = True
    move_trays: bool = True  # cable trays in the way of ducts, if the ducts themselves find no place
    move_drains: bool = True
    least_fall: tuple[tuple[float | None, float], ...] = ((None, 0.01),)  # largest outer diameter of a drain in metres, and drop per metre
    least_fall_source: str = "the usual least fall of 1 cm per metre"
    engineering: str = ""  # rules for insulation, hangers and sizes, see config/engineering/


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
    data: dict[str, PipeData] = field(default_factory=dict)  # size, material and flow of every straight round pipe, as far as the file has them
    links: list[Link] = field(default_factory=list)
    uncertain: list[Link] = field(default_factory=list)  # parts that look joined, but no link says so
    insulation: dict[str, str] = field(default_factory=dict)  # each insulation with the part that it is on
    trays: set[str] = field(default_factory=set)  # cable trays, ladders and conduits, with their fittings
    copies: dict[str, dict[str, str]] = field(default_factory=dict)  # for each file, parts of other files with the IFC id of their copy in it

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
    path = cache / f"{digest}-{CACHE_FORMAT}.pkl" if cache else None
    if path and path.exists():
        try:
            return pickle.loads(path.read_bytes())
        except Exception:  # a run was interrupted while it wrote this file
            path.unlink()
    settings = ifcopenshell.geom.settings()
    settings.set("use-world-coords", True)
    skipped = [item for name in ("IfcSpace", *WITHOUT_SHAPE) for item in model.by_type(name)]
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
        unfinished = path.with_suffix(f".{os.getpid()}.tmp")
        unfinished.write_bytes(pickle.dumps(meshes))
        os.replace(unfinished, path)
    return meshes


def read_insulation(model: Any) -> dict[str, str]:
    """Every insulation with the pipe, duct or fitting that it is on, as the file says it."""
    return {cover.GlobalId: link.RelatingBuildingElement.GlobalId for link in model.by_type("IfcRelCoversBldgElements") for cover in link.RelatedCoverings
            if link.RelatingBuildingElement and link.RelatingBuildingElement.is_a("IfcDistributionElement") and ifcopenshell.util.element.get_predefined_type(cover) in ("INSULATION", "SLEEVING", "WRAPPING")}


def _service_class(element: Any) -> str:
    """IFC4 has many classes for pipes, valves and so on; the class they share with IFC2X3 is used."""
    if element.is_a("IfcValve") and ifcopenshell.util.element.get_predefined_type(element) in ("FAUCET", "FLUSHING", "DRAWOFFCOCK"):
        return "IfcFlowTerminal"  # it belongs to a fixture and stays there
    if element.is_a("IfcDuctSilencer") or element.is_a("IfcFlowTreatmentDevice") and (kind := ifcopenshell.util.element.get_type(element)) and kind.is_a("IfcDuctSilencerType"):
        return "IfcFlowController"  # it sits in the duct like a damper and moves with it
    return next(name for name in SERVICE_CLASSES if element.is_a(name))


def _is_tray(element: Any) -> bool:
    """Whether a part carries cables.  In IFC2X3 only its type object says so."""
    return any(part.is_a().startswith("IfcCableCarrier") for part in (element, ifcopenshell.util.element.get_type(element)) if part)


def _separate_ids(model: Any) -> int:
    """Give parts that share a GlobalId ids of their own, so that none replaces another."""
    seen, repeated = set(), 0
    for element in model.by_type("IfcElement"):
        if element.GlobalId in seen:
            repeated += 1
            element.GlobalId = f"{element.GlobalId}#{element.id()}"
        seen.add(element.GlobalId)
    return repeated


def named_parts(model: Any, file: str = "", file_of: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Every part of an opened file by the id that it has in a report.

    A GlobalId that comes again in the file is followed by the entity number, one that another file has as well by the file name.
    """
    found: dict[str, Any] = {}
    for part in model.by_type("IfcElement"):
        name = part.GlobalId if part.GlobalId not in found else f"{part.GlobalId}#{part.id()}"
        found[name] = part
    return {f"{name}@{file}" if f"{name}@{file}" in (file_of or {}) else name: part for name, part in found.items()}


def ifc_id(name: str) -> str:
    """The GlobalId in the file of a part that is named in a report."""
    return name.split("#")[0].split("@")[0]


def _without_mesh(model: Any, meshes: Mapping[str, Element]) -> Counter[str]:
    """Classes of the parts that have a body in the file but no usable shape."""
    return Counter(
        item.is_a() for item in model.by_type("IfcElement")
        if item.GlobalId not in meshes and item.Representation and not any(item.is_a(name) for name in WITHOUT_SHAPE)
        and any(shape.RepresentationIdentifier == "Body" for shape in item.Representation.Representations)
    )


def _read_file(settings: Settings, cache: Path | None, path: Path) -> Finding | dict[str, Any]:
    content = path.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    if settings.files.get(path.name) not in (None, digest):
        return Finding("stop", "FILE_CHANGED", f"{path.name} is not the file named in the settings: its checksum differs.")
    if content.lstrip().startswith(b"ISO-10303-21") and not content.rstrip().endswith(b"END-ISO-10303-21;"):
        return Finding("stop", "FILE_INCOMPLETE", f"{path.name} is cut off: its last line is missing. Copy or export it again.")
    try:
        model = ifcopenshell.open(str(path))
        scale = ifcopenshell.util.unit.calculate_unit_scale(model)
        repeated = _separate_ids(model)
        meshes = _meshes(model, digest, cache)
    except ifcopenshell.SchemaError as error:
        version = str(error).rpartition(" ")[2]
        return Finding("stop", "OLD_IFC_VERSION", f"{path.name} is written in {version}, which cannot be read. Export it again as IFC2X3 or IFC4.")
    except Exception as error:  # ifcopenshell raises many types for damaged files
        return Finding("stop", "FILE_NOT_READABLE", f"{path.name} cannot be read as an IFC file ({type(error).__name__}).")
    parts, words, empty = {item.GlobalId: item for item in model.by_type("IfcDistributionElement")}, service_words(), np.empty((0, 3, 3))
    shapes = {name: item[2] for name, item in meshes.items()}
    classes = {name: _service_class(part) for name, part in parts.items()}
    notes = []
    if repeated:
        notes.append(Finding("warning", "REPEATED_IDS", f"{repeated} parts of {path.name} repeat the id of another part. They are read as separate parts."))
    if missing := _without_mesh(model, meshes):
        listed = ", ".join(f"{count} {name}" for name, count in missing.most_common())
        notes.append(Finding("warning", "SHAPES_MISSING", f"The shapes of some parts of {path.name} cannot be built, so these parts are not checked: {listed}."))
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
    others = {name: shapes[name] for name in parts if name in shapes and name not in straights}
    fittings = {name: mesh for name, mesh in others.items() if classes[name] == "IfcFlowFitting"}
    rest = {name: mesh for name, mesh in others.items() if name not in fittings}
    geometry = [*geometry_links(straights, others), *contact_links(fittings, rest)]
    links = all_links(links, geometry)
    links += end_to_end(straights, geometry, links, shapes)
    straights = settle_directions(straights, shapes, links)
    services = {name: (classes[name], *element_service(part, words)) for name, part in parts.items()}
    # Something that is not a service part, such as a sink drawn as furniture, holds the pipe that is joined to it.
    services |= {name: (model.by_guid(name).is_a(), "unknown", "") for name in linked - set(parts)}
    _spread_services(services, links)
    data = {name: read_pipe_data(parts[name], line.width_m) for name, line in straights.items() if line.shape == "round" and services[name][1] != "air"}
    programs = [(item.ApplicationFullName or "", item.Version or "") for item in model.by_type("IfcApplication")]
    programs = [name if version in name else f"{name} {version}" for name, version in programs]
    return {
        "elements": {name: (classes.get(name, item[0]), item[1], item[2]) for name, item in meshes.items()},
        "straights": straights, "services": services, "data": data, "links": links, "insulation": read_insulation(model), "trays": {name for name, part in parts.items() if services[name][1] == "electrical" and _is_tray(part)}, "uncertain": uncertain_joints(straights, geometry, links, meshes=shapes), "notes": notes,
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


def _copies(files: Mapping[str, dict[str, Any]], structure: tuple[str, ...]) -> dict[str, dict[str, Pair]]:
    """Service parts and structure that stand at the same place in two files: for each file, part id to (file, id) of the copy that stays.

    The copy in the file with more port links stays, because its connections are certain.
    """
    order = sorted(files, key=lambda name: (-files[name]["info"]["links"].get("ports", 0), name))
    boxes = {name: {part: _box(item[2]) for part, item in files[name]["elements"].items() if part in files[name]["services"] or item[0].startswith(structure)} for name in order}
    copies: dict[str, dict[str, Pair]] = {name: {} for name in files}
    for n, second in enumerate(order):
        for first in order[:n]:
            ids = [part for part in boxes[first] if part not in copies[first]]
            if not ids:
                continue
            known = np.array([boxes[first][part] for part in ids])
            by_x = np.argsort(known[:, 0], kind="stable")
            sorted_x = known[by_x, 0]
            for part, box in boxes[second].items():
                if part in copies[second]:
                    continue
                # Only parts that begin at the same X are compared.  The window is wider than needed, so rounding cannot lose one.
                near = np.sort(by_x[slice(*np.searchsorted(sorted_x, (box[0] - 2 * SAME_PLACE_M, box[0] + 2 * SAME_PLACE_M)))])
                for k in near[np.abs(known[near] - box).max(axis=1) <= SAME_PLACE_M]:
                    one, two = files[first]["straights"].get(ids[k]), files[second]["straights"].get(part)
                    sizes_match = not (one and two) or np.allclose((one.width_m, one.height_m), (two.width_m, two.height_m), rtol=0.02)
                    if files[first]["elements"][ids[k]][0] == files[second]["elements"][part][0] and sizes_match:
                        copies[second][part] = first, ids[k]
                        break
    return copies


def _older_versions(files: Mapping[str, dict[str, Any]], copies: Mapping[str, Mapping[str, Pair]]) -> dict[Pair, set[str]]:
    """Parts to set aside because the other file holds another version of the same pipes.

    Two versions cut their pipes at different places, so only some of them match one by one.  When many
    do, the parts that lie along a part of the same service in the other file are set aside as well.
    Parts that only one version has are kept.
    """
    result = {}
    for file, found in copies.items():
        services = files[file]["services"]
        kinds = lambda name: {kind for part, kind, _ in files[name]["services"].values() if part == "IfcFlowSegment"} - {"unknown"}
        for first in sorted({home for home, _ in found.values()}):
            shared = kinds(file) & kinds(first)
            pipes = [part for part, (part_class, kind, _) in services.items() if part_class == "IfcFlowSegment" and kind in shared]
            same = Counter(found[part][0] for part in pipes if part in found)
            # A merged file holds the pipes of several files, so the share counts for all of them together.
            if same[first] >= VERSION_PIPES and sum(same.values()) >= VERSION_SHARE * len(pipes):
                near = {}
                for shared_kind in shared:
                    names = [name for name, (_, kind, _) in files[first]["services"].items() if kind == shared_kind and name in files[first]["elements"]]
                    meshes = [files[first]["elements"][name][2] for name in names]
                    near[shared_kind] = meshes, np.array([_box(mesh) for mesh in meshes])
                result[file, first] = {
                    part for part, (_, kind, _) in services.items()
                    if kind in shared and part not in found and part in files[file]["elements"] and _lies_along(files[file], part, *near[kind])
                }
    return result


def _lies_along(own: Mapping[str, Any], part: str, others: Sequence[np.ndarray], boxes: np.ndarray) -> bool:
    """Whether at least half of a part lies on the other shapes, whose boxes are given."""
    mesh, piece = own["elements"][part][2], own["straights"].get(part)
    points = np.linspace(piece.start, piece.end, 9) if piece else np.unique(mesh.reshape(-1, 3).round(4), axis=0)
    points = points[::max(1, len(points) // 60)]
    on = np.zeros(len(points), dtype=bool)
    low, high = points.min(axis=0) - VERSION_GAP_M, points.max(axis=0) + VERSION_GAP_M
    for k in np.flatnonzero((boxes[:, :3] <= high).all(axis=1) & (boxes[:, 3:] >= low).all(axis=1)):
        on |= (surface_distance(points, others[k], 2 * VERSION_GAP_M) <= VERSION_GAP_M) | inside_mesh(points, others[k])
    return on.mean() >= 0.5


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
    names_given = {path.name for path in paths}
    if unused := sorted(names_given - set(settings.files)) if settings.files else []:
        note("warning", "FILE_NOT_USED", f"Not named in the settings and therefore not read: {', '.join(unused)}.")
    if wrong := sorted(set(settings.clash_files or ()) - names_given):
        note("stop", "WRONG_SETTINGS", f"The setting clash_files names files that are not there: {', '.join(wrong)}.")
    if wrong := sorted(set(settings.movable_kinds) - set(get_args(Kind))):
        note("stop", "WRONG_SETTINGS", f"The setting movable_kinds has unknown values: {', '.join(wrong)}. Possible are {', '.join(get_args(Kind))}.")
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
        report.findings += item["notes"]
        if not item["elements"]:
            note("warning", "NO_SHAPES", f"{name} has no 3D shapes and is ignored.")
    apart = _apart({name: np.array([_box(item[2]) for item in data["elements"].values()]) for name, data in files.items() if data["elements"]})
    if apart:
        note("stop", "MODELS_DO_NOT_OVERLAP", f"{', '.join(apart)}: does not lie at the same place as the other files. The files probably use different origins.")

    copies = _copies(files, settings.structure)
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
        report.copies[file] = {names[home]: part for part, home in found.items()}
    for (file, first), parts in versions.items():
        note("warning", "TWO_VERSIONS", f"{file} and {first} contain two versions of the same pipes. {len(parts)} more parts of {file} lie along parts of {first} and are ignored. Parts that only {file} has are kept.")
    for file in files:
        if len(others := sorted(first for second, first in versions if second == file)) > 1:
            note("warning", "MERGED_COPY", f"{file} holds another version of the pipes of {', '.join(others[:-1])} and {others[-1]}. Where the versions differ, both are checked, "
                 f"and that gives clashes that are not real. If {file} is an older export of the same building, leave it out and run again.")
    links, uncertain = set(), set()
    for file, data in files.items():
        own = {part: names[file, part] for part in {**data["elements"], **data["services"]} if part not in copies[file]}
        report.files[file] = {**data["info"], "parts_ignored": len(copies[file]) + len(set_aside[file])}
        for target, key in ((report.elements, "elements"), (report.straights, "straights"), (report.services, "services"), (report.data, "data")):
            # A part that was set aside keeps its service, so that what is linked to it stays in place.
            target.update({own[part]: item for part, item in data[key].items() if part in own and (key == "services" or part not in set_aside[file])})
        report.insulation |= {own[cover]: names[file, part] for cover, part in data["insulation"].items() if cover in own and (file, part) in names}
        report.trays |= {own[part] for part in data["trays"] if part in own and part not in set_aside[file]}
        for key, target in (("links", links), ("uncertain", uncertain)):
            for link in data[key]:
                pair = sorted((names[file, link.first], names[file, link.second]))
                if pair[0] != pair[1]:
                    target.add(Link(*pair, link.source))
    plates = {name: parts for name, item in report.elements.items() if item[0].startswith("IfcBeam") and item[0].startswith(settings.structure) and (parts := split_plate(item[2]))}
    for name, (ribs, floor) in plates.items():
        kind, title, _ = report.elements[name]
        report.elements |= {name: (kind, title, ribs), f"{name}#floor": ("IfcSlab", title, floor)}
        report.file_of[f"{name}#floor"] = report.file_of[name]
    if plates:
        note("info", "RIBBED_FLOORS", f"{len(plates)} beams are floor plates with ribs. Pipes may pass the floor between the ribs, as they may pass any other floor.")
    report.links = sorted({(link.first, link.second): link for link in sorted(links, key=lambda link: link.source == "ports")}.values())
    known = {(link.first, link.second) for link in report.links}
    report.uncertain = sorted(link for link in uncertain if (link.first, link.second) not in known and link.first in report.elements and link.second in report.elements)

    segments = [name for name, item in report.services.items() if item[0] == "IfcFlowSegment" and name in report.elements]
    if not any(report.services[name][1] != "electrical" for name in segments):
        note("stop", "NO_PIPES_OR_DUCTS", "None of the files contains pipes or ducts as single parts.")
    elif not any(item[0].startswith(settings.structure) for item in report.elements.values()):
        note("warning", "NO_STRUCTURE", "No beams, columns, footings or piles were found, so clashes with the structure cannot be seen.")
    if len({report.file_of[name] for name in segments}) == 1:
        note("warning", "ONE_FILE", "All pipes and ducts are in one file. Pipes, fixtures and equipment of the same file are not compared with each other.")
    unknown = Counter(":".join(report.elements[name][1].split(":")[:2]) or "no name" for name in segments if report.services[name][1] == "unknown")
    if unknown:
        listed = ", ".join(f"{name} ({count})" for name, count in unknown.most_common(5))
        note("info", "UNKNOWN_SERVICE", f"{sum(unknown.values())} pipes or ducts have no known service. They are checked but never moved: {listed}.")
    if missing := len(segments) - sum(name in report.straights for name in segments):
        note("info", "NOT_STRAIGHT", f"{missing} pipes or ducts are bent, flexible or not understood. They stay in place.")
    if turned := sum(not piece.direction_known for piece in report.straights.values()):
        note("info", "DIRECTION_UNKNOWN", f"{turned} rectangular ducts do not show in which direction they run.")
    if report.uncertain:
        note("info", "UNCERTAIN_JOINTS", f"At {len(report.uncertain)} places parts look joined, but the files do not say so. These parts stay in place.")
    if inferred := sum(link.source == "geometry" for link in report.links):
        note("info", "LINKS_FROM_GEOMETRY", f"{inferred} of {len(report.links)} links between parts are not stored in the files and were read from positions.")
    return report


# Checking


def _neighbours(links: Iterable[Pair]) -> dict[str, set[str]]:
    joined: dict[str, set[str]] = defaultdict(set)
    for one, two in links:
        joined[one].add(two)
        joined[two].add(one)
    return joined


def inline_parts(
    kinds: Mapping[str, tuple[str, str]], names: Mapping[str, str], links: Iterable[Pair], axes: Mapping[str, Any], meshes: Mapping[str, np.ndarray],
) -> dict[str, InlinePart]:
    """Valves that can move along with their pipe, each with the reducers on its two sides.

    Both pipes must have the same radius and lie on one line with the valve.
    """
    joined, result = _neighbours(links), {}
    for valve, (kind, _) in kinds.items():
        if kind != "IfcFlowController" or valve not in meshes or len(joined[valve]) != 2 or not is_valve(names.get(valve, "")):
            continue
        members, tips = [valve], []
        for part in sorted(joined[valve]):
            if kinds[part][0] == "IfcFlowFitting" and part in meshes and len(joined[part]) == 2:
                members.append(part)
                part, = joined[part] - {valve}
            if part in axes:
                middle = (meshes[valve].min(axis=(0, 1)) + meshes[valve].max(axis=(0, 1))) / 2
                near, far = sorted((np.asarray(point, float) for point in axes[part][:2]), key=lambda point: float(np.linalg.norm(point - middle)))
                tips.append((near, (far - near) / np.linalg.norm(far - near), axes[part][2]))
        if len(tips) != 2:
            continue
        (start, back, radius), (end, onward, other) = tips
        length = float((end - start) @ onward)
        straight = back @ onward < -0.9999 and length > 0.01 and np.linalg.norm(end - start - length * onward) < 0.002
        if straight and abs(radius - other) < 0.001:
            result[valve] = InlinePart(tuple(map(float, start)), tuple(map(float, end)), radius, np.concatenate([meshes[name] for name in members]), tuple(members))
    return result


def joint_faces(
    kinds: Mapping[str, tuple[str, str]], links: Iterable[Pair], axes: Mapping[str, Any], meshes: Mapping[str, np.ndarray],
) -> dict[Pair, tuple[Port, float]]:
    """Where fittings meet parts other than pipes with a known axis, by fitting and other part."""
    joined, result = _neighbours(links), {}
    for name, (kind, _) in kinds.items():
        pipes = [axes[other][2] for other in joined[name] if other in axes]
        if kind != "IfcFlowFitting" or name not in meshes or not pipes:
            continue
        for other in sorted(other for other in joined[name] if other in meshes and other not in axes):
            if face := joint_face(meshes[name], meshes[other]):
                centre, direction, radius = face
                nearest = min(pipes, key=lambda size: abs(size - radius))
                result[name, other] = Port(centre, direction), nearest if abs(nearest - radius) <= max(0.003, 0.1 * radius) else radius
    return result


def movable_network(
    kinds: Mapping[str, tuple[str, str]], links: Sequence[Pair], axes: Mapping[str, Any], centres: Mapping[str, Any], services: Sequence[str],
    inline: Mapping[str, InlinePart] = {}, faces: Mapping[Pair, tuple[Port, float]] = {},
) -> tuple[PipeNetwork, set[str]]:
    """Pipes of the chosen services, the fittings between them and the valves in ``inline``.

    A fitting on a part that stays can only move when ``faces`` tells where the two meet, and when that
    part is not a pipe of another service.
    ``kinds`` gives the IFC class and service of each part.  Also returns the parts of these
    services that must stay: fittings that sit directly on a fixture, end caps, and pipes
    without an exact axis.
    """
    joined = _neighbours(links)
    in_service = {name for name, (kind, service) in kinds.items() if kind == "IfcFlowSegment" and service in services}
    segments = {name for name in in_service if name in axes}
    fittings = {name for name, (kind, _) in kinds.items() if kind == "IfcFlowFitting" and len(joined[name]) > 1 and name in centres}
    faces = {pair: face for pair, face in faces.items() if pair[0] in fittings and (kinds[pair[1]][0] != "IfcFlowSegment" or pair[1] in in_service)}

    def settle(chosen: set[str], faces: Collection[Pair] = ()) -> set[str]:
        while loose := {name for name in chosen - segments if any(other not in chosen and (name, other) not in faces for other in joined[name])}:
            chosen = chosen - loose
        return chosen

    inline = {name: item for name, item in inline.items() if len({other for part in item.members for other in joined[part]} & segments) == 2}
    bodies = {part for item in inline.values() for part in item.members}
    movable = settle(segments | fittings | bodies, faces)
    inline = {name: item for name, item in inline.items() if set(item.members) <= movable}
    bodies = {part for item in inline.values() for part in item.members}
    network = PipeNetwork(
        {name: axes[name] for name in sorted(segments)}, {name: tuple(centres[name]) for name in sorted(movable - segments - bodies)},
        tuple(pair for pair in links if pair[0] in movable or pair[1] in movable), inline,
        {pair: face for pair, face in faces.items() if pair[0] in movable and pair[1] not in movable},
        {name: frozenset(joined[name] - movable) for name in {other for part in movable for other in joined[part]} - movable}, last=frozenset(movable - settle(segments | fittings)),
    )
    near = {name for name, (kind, _) in kinds.items() if kind == "IfcFlowFitting" and joined[name] & in_service
            and not any(kinds[other][0] == "IfcFlowSegment" and other not in in_service for other in joined[name])}
    return network, (in_service | near) - movable


def without_inside(mesh: np.ndarray) -> np.ndarray:
    """An open sheet, such as ground without a bottom, with every triangle twice: then no point counts as inside it."""
    edges = np.sort(np.unique(mesh.reshape(-1, 3).round(5), axis=0, return_inverse=True)[1].reshape(-1, 3)[:, [[0, 1], [1, 2], [2, 0]]].reshape(-1, 2), axis=1)
    counts = np.unique(edges[edges[:, 0] != edges[:, 1]], axis=0, return_counts=True)[1]
    return np.concatenate([mesh, mesh]) if (counts % 2).any() else mesh


def _movable(network: PipeNetwork) -> set[str]:
    return {*network.segments, *network.fittings, *(part for item in network.inline.values() for part in item.members)}


def _within(points: np.ndarray, mesh: np.ndarray, piece: Straight | None) -> np.ndarray:
    """Which points lie inside a part.  A pipe or duct counts as solid, also where its mesh is hollow."""
    result = np.zeros(len(points), dtype=bool)
    if piece:
        axis = np.subtract(piece.end, piece.start)
        length = np.linalg.norm(axis)
        along = (points - piece.start) @ axis / length
        aside = np.linalg.norm(points - piece.start - along[:, None] * axis / length, axis=1)
        result = (aside < min(piece.width_m, piece.height_m) / 2 - 0.001) & (along > SAME_PLACE_M) & (along < length - SAME_PLACE_M)
    close = np.flatnonzero(((points > mesh.min(axis=(0, 1))) & (points < mesh.max(axis=(0, 1)))).all(axis=1) & ~result)
    if len(close):  # a mesh with gaps can fool one direction, so three have to agree
        result[close] = np.logical_and.reduce([inside_mesh(np.roll(points[close], n, axis=1), np.roll(mesh, n, axis=2)) for n in range(3)])
    return result


def _swallowed(first: np.ndarray, second: np.ndarray, one: Straight | None, two: Straight | None) -> np.ndarray:
    """Points where one part lies inside the other although their surfaces do not cut each other."""
    for mesh, piece, other, around in ((first, one, second, two), (second, two, first, one)):
        points = np.linspace(piece.start, piece.end, 33) if piece else mesh[0, :1]
        inside = points[_within(points, other, around)]
        if len(inside):
            return inside
    return np.empty((0, 3))


def surface_clashes(
    pieces: Mapping[str, np.ndarray], hard: Mapping[str, np.ndarray], straights: Mapping[str, Straight] = {}, joined: Collection[frozenset[str]] = frozenset(),
) -> dict[Pair, list[float]]:
    """Every (piece, hard element) pair that cuts into each other, with a location.  Joined parts are left out."""
    if not hard:
        return {}
    names = np.array(sorted(hard))
    low, high = np.array([hard[name].min(axis=(0, 1)) for name in names]), np.array([hard[name].max(axis=(0, 1)) for name in names])
    found = {}
    for piece, mesh in pieces.items():
        for name in map(str, names[((low <= mesh.max(axis=(0, 1))) & (high >= mesh.min(axis=(0, 1)))).all(axis=1)]):
            if name == piece or frozenset((piece, name)) in joined:
                continue
            points = mesh_contacts(mesh, hard[name])
            if not len(points):
                points = _swallowed(mesh, hard[name], straights.get(piece), straights.get(name))
            if len(points):
                found[piece, name] = [round(float(v), 3) for v in (points.min(axis=0) + points.max(axis=0)) / 2]
    return found


def _at_equipment(ends: Any, mesh: np.ndarray) -> np.ndarray:
    """Which of the pipe ends are inside a piece of equipment or on its face."""
    ends = np.array(ends, dtype=float)
    return inside_mesh(ends, mesh) | (surface_distance(ends, mesh, 2 * ON_THE_FACE_M) <= ON_THE_FACE_M)


def ends_in_equipment(ends: Sequence[Sequence[float]], element: Element) -> bool:
    """A pipe end inside a chiller, radiator or basin is a connection, not a clash: two files cannot be linked by ports."""
    return element[0] in ("IfcEnergyConversionDevice", "IfcFlowTerminal") and bool(_at_equipment(ends, element[2]).any())


def _connections(report: Report, found: Iterable[Pair], joined: Mapping[str, set[str]]) -> set[Pair]:
    """Pipes and fittings of a line that ends in equipment or a fixture.

    A pipe for heating or cooling can also end in an air terminal, because a chilled beam is one.
    A pipe that cuts into the equipment with both ends outside is a clash of its own.
    The other joined parts of a line that touch the same equipment are taken together.  One of them must end
    inside it or on its face, and the line may come out at one place only; else it runs through and is a clash.
    """
    touching: dict[str, set[str]] = defaultdict(set)
    for piece, name in found:
        kind = report.elements[name][0]
        never = ("electrical",) if report.services[piece][1] == "heating" else ("air", "electrical")
        if kind == "IfcEnergyConversionDevice" or kind == "IfcFlowTerminal" and report.services[name][1] not in never:
            touching[name].add(piece)
    result: set[Pair] = set()
    for name, left in touching.items():
        mesh = report.elements[name][2]
        left = {piece for piece in left if not (axis := report.straights.get(piece)) or _at_equipment([axis.start, axis.end], mesh).any()}
        while left:
            line, stack = set(), [min(left)]
            while stack:
                piece = stack.pop()
                if piece not in line:
                    line.add(piece)
                    stack += (joined[piece] & left) - line
            left = left - line
            ends, ways_out = False, 0
            for piece in line:
                if axis := report.straights.get(piece):
                    inside = _at_equipment([axis.start, axis.end], mesh)
                    ends, ways_out = ends or bool(inside.any()), ways_out + int((~inside).sum())
                else:
                    body = report.elements[piece][2]
                    ends = ends or bool(inside_mesh(body[0, :1], mesh).any()) and not len(mesh_contacts(body, mesh))
                    ways_out += sum(report.services[other][0] in ("IfcFlowSegment", "IfcFlowFitting") for other in joined[piece] - line)
            if ends and ways_out <= 1:
                result |= {(piece, name) for piece in line}
    return result


def _compared(settings: Settings, file: str, other: str) -> bool:
    return other != file and (settings.clash_files is None or other in settings.clash_files)


def hard_parts(report: Report, file: str, *, own_ducts: bool = True) -> dict[str, np.ndarray]:
    """What a pipe of this file must not touch: the structure, all ducts, and the service parts of other files."""
    return {
        name: item[2] for name, item in report.elements.items()
        if item[0].startswith(report.settings.structure)
        or name in report.services and (_compared(report.settings, file, report.file_of[name])
                                        or own_ducts and report.file_of[name] == file and report.services[name][1] == "air")
    }


def _joined(report: Report) -> set[frozenset[str]]:
    return {frozenset((link.first, link.second)) for link in [*report.links, *report.uncertain]}


def find_clashes(report: Report) -> Clashes:
    axes = {name: (item.start, item.end, item.width_m / 2) for name, item in report.straights.items() if item.shape == "round"}
    centres = {name: ((item[2].min(axis=(0, 1)) + item[2].max(axis=(0, 1))) / 2).tolist() for name, item in report.elements.items() if name in report.services}
    kinds = {name: (item[0], item[1]) for name, item in report.services.items()}
    unsure = {end for link in report.uncertain for end in (link.first, link.second)}
    certain = lambda parts: {name: item for name, item in parts.items() if name not in unsure}
    links = [(link.first, link.second) for link in report.links]
    valves = inline_parts(kinds, {name: item[1] for name, item in report.elements.items()}, links, certain(axes), certain({name: report.elements[name][2] for name in centres}))
    faces = joint_faces(kinds, links, certain(axes), {name: report.elements[name][2] for name in centres})
    network, stuck = movable_network(kinds, links, certain(axes), certain(centres), report.settings.movable_kinds, valves, faces)
    movable = _movable(network)
    unknown = {name for name, (kind, service) in kinds.items() if kind == "IfcFlowSegment" and service == "unknown"}
    by_file: dict[str, list[str]] = defaultdict(list)
    for name in sorted(movable | stuck | unknown):
        if name in report.elements:
            by_file[report.file_of[name]].append(name)
    found: dict[Pair, list[float]] = {}
    for file, pieces in by_file.items():
        found |= surface_clashes({name: report.elements[name][2] for name in pieces}, hard_parts(report, file), report.straights, _joined(report))
    # Two pipes of different files that touch are found from both sides: keep the side that can move.
    for one, two in sorted(found):
        if (two, one) in found and (one, two) in found:
            del found[(two, one) if one in movable or two not in movable else (one, two)]
    connections = _connections(report, found, _neighbours(links))
    sizes = {file: read_sizes(report, file) for file in {report.file_of[name] for name in movable}}
    network = replace(network, sizes={name: sizes[report.file_of[name]] for name in sorted(movable)}, connected={piece: frozenset(name for other, name in connections if other == piece) for piece, _ in connections},
                      ground=frozenset(name for name, item in report.elements.items() if item[0] == "IfcBuildingElementProxy"))
    on, joined = defaultdict(set), _neighbours(links)
    for cover, part in report.insulation.items():
        on[part].add(cover)
    if on:
        network = replace(network, covers={name: covers for name in sorted(movable) if (covers := frozenset().union(*(on.get(part, ()) for part in (name, *joined[name]))))})
    split = lambda chosen: {pair: point for pair, point in found.items() if pair not in connections and (pair[0] in unknown) == chosen}
    return Clashes(network, frozenset(stuck), split(False), split(True), frozenset(connections))


WORDS = {
    "IfcBeam": "a beam", "IfcColumn": "a column", "IfcFooting": "a footing", "IfcPile": "a pile", "IfcFlowController": "a valve, damper or silencer",
    "IfcFlowMovingDevice": "a fan or pump", "IfcFlowTerminal": "a fixture or air grille", "IfcEnergyConversionDevice": "heating or cooling equipment",
    "IfcFlowStorageDevice": "a tank", "IfcFlowTreatmentDevice": "a filter", "IfcWall": "a wall", "IfcSlab": "a floor slab", "IfcCovering": "a ceiling or cladding",
    "IfcFlowSegment": "another pipe or duct", "IfcFlowFitting": "another pipe or duct",
}
NO_WAY = "No way round was found near the pipe"
REASONS = {
    "END_BLOCKED": "The pipe ends at a part that stays, and there is no room to leave it{by}", "PORT_STUB_BLOCKED": "There is no room at the end of the pipe{by}",
    "SEARCH_LIMIT": NO_WAY + " within the limits of the search", "NO_PATH_IN_REGION": NO_WAY, "CLASH": NO_WAY + " that stays clear{of}", "CLEARANCE": NO_WAY + " that stays clear{of}",
    "NO_ROOM_FOR_TEE": "The new route has no room for the branch", "NO_ROOM_FOR_VALVE": "The new route has no straight piece with room for the valve",
    "NO_ROOM_FOR_FITTING": "Real elbows and tees do not fit into the free space",
    "VALVE_SIZE": "The valve does not fit the size of the new pipe", "VALVE_IN_LOOP": "The valve sits in a loop of pipes, which cannot be rebuilt",
    "UNCERTAIN_JOINT": "It is not certain what the pipe is joined to, so it was not moved", "FITTING_ON_A_FIXED_PART": "The fitting is held by a part that stays",
    "FIXED_PART_AT_CLASH": "The clash lies at a part that stays",
    "BESIDE_ANOTHER_REPAIR": "A repair close by already changed the same pipe and left no room for a second one. The two have to be solved together by hand", "SINGLE_END": "The other end of the pipe is open, so its place is not known",
    "LONGER_IN_WALL": "The only way found runs too far inside a wall, a slab or the part the pipe belongs to", "LONG_CROSSING": "The only way found runs too far inside a wall or slab",
    "BEND_INSIDE_WALL": "The only way found has a bend inside a wall",
    "LEAVES_THE_GROUND": "The only way found comes out of the ground or body that the pipe runs in", "NEW_CLASH": "The only repair found made a new clash{by}, so it was withdrawn",
    "PORT_AXIS": "The pipe cannot leave its joint in a straight line",
}


def describe(name: str, report: Report) -> str:
    """A part in plain words."""
    kind = report.elements[name][0]
    if name in report.insulation:
        return "the insulation of another part"
    if kind in ("IfcFlowSegment", "IfcFlowFitting"):
        return "a duct" if report.services[name][1] == "air" else "another pipe"
    own = report.elements[name][1].split(":")[0].strip()
    return next((word for prefix, word in WORDS.items() if kind.startswith(prefix)), f"“{own}”" if own else "another part")


def explain(reasons: Iterable[str], blocked_by: Iterable[str], fault: str | None) -> str:
    """Why a place was not repaired, in plain words.  ``blocked_by`` holds descriptions of parts."""
    if fault:
        held = next((word for prefix, word in WORDS.items() if fault.removeprefix("FIXED_END_IN_").startswith(prefix.removeprefix("Ifc").upper())), "another part")
        return f"The pipe is fixed inside {held}, so no route can clear it. The design has to change."
    parts = " and ".join(sorted(set(blocked_by)))
    sentences = dict.fromkeys(REASONS.get(word, NO_WAY).format(by=f" beside {parts}" if parts else "", of=f" of {parts}" if parts else "")
                              for reason in reasons for word in reason.removeprefix("BRANCH_").split("+"))
    return " ".join(f"{sentence}." for sentence in sentences)


def design_fault(
    repair: Repair, elements: Mapping[str, Element], penetrable: tuple[str, ...], belongs: Callable[[str, str], bool] = lambda part, name: False,
) -> str | None:
    """Name the part in which a pipe is fixed.  No route can clear such a clash: the design itself has to change.

    ``belongs`` tells whether a pipe is joined to an element, which is then no fault.
    """
    turns = np.arange(12) * np.pi / 6
    for end in repair.fixed_ends:
        # The flat end of the pipe: its middle and two rings.
        u = np.cross(end.axis, np.eye(3)[np.argmin(np.abs(end.axis))])
        u /= np.linalg.norm(u)
        ring = np.cos(turns)[:, None] * u + np.sin(turns)[:, None] * np.cross(end.axis, u)
        points = np.vstack([end.point, *(np.asarray(end.point) + share * end.radius_m * ring for share in (0.5, 0.98))])
        for name, (kind, _, mesh) in elements.items():
            if kind.startswith(penetrable) or (points.min(axis=0) > mesh.max(axis=(0, 1))).any() or (points.max(axis=0) < mesh.min(axis=(0, 1))).any():
                continue
            if inside_mesh(points, mesh).any() and not belongs(end.part_id, name):
                return f"FIXED_END_IN_{kind.removeprefix('Ifc').upper()}"
    return None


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
    """Points to 0.01 mm.  Neighbours that then fall together are listed once."""
    rounded = [[round(float(v), 5) for v in point] for point in points]
    return [point for n, point in enumerate(rounded) if n == 0 or point != rounded[n - 1]]


def _bends(report: Report) -> set[str]:
    """Fittings between two pipes of different direction."""
    joined = _neighbours((link.first, link.second) for link in report.links)
    result = set()
    for name, (kind, _, _) in report.services.items():
        pipes = [report.straights[other] for other in joined[name] if other in report.straights] if kind == "IfcFlowFitting" else []
        if len(pipes) == 2:
            one, two = (np.subtract(pipe.end, pipe.start) for pipe in pipes)
            if abs(one @ two) < STRAIGHT_COSINE * np.linalg.norm(one) * np.linalg.norm(two):
                result.add(name)
    return result


def _place(group: Sequence[Repair], pairs: Sequence[Pair], report: Report, found: Clashes, hard: Mapping[str, Mapping[str, Element]], bends: Collection[str]) -> dict[str, Any]:
    done = [item for item in group if item.status == "CLEARED"]
    failed = [item for item in group if item.status != "CLEARED" or item.reasons]
    clashing, taken = {name for item in group for name in item.clashing_ids}, {name for item in done for name in item.removed_ids}
    touched, segments = clashing | taken, found.network.segments
    services = {report.services[name][2] for name in touched if name in segments} or {
        report.services[other][2] for link in report.links if {link.first, link.second} & touched for other in (link.first, link.second) if other in segments}
    gaps = [item.minimum_gap_m for item in done if item.minimum_gap_m is not None]
    joined = _neighbours((link.first, link.second) for link in report.links)
    belongs = lambda part, name: (part, name) in found.connections or name in joined[part] or any(name in joined[other] for other in joined[part])
    fault = next((fault for item in failed if (fault := design_fault(item, hard[report.file_of[min(item.clashing_ids)]], report.settings.penetrable, belongs))), None)
    blocked_by = sorted({name for item in failed for name in item.blocked_by if name in report.elements})
    reasons = sorted({reason for item in failed for reason in item.reasons})
    pipes = lambda key: [{"radius_m": round(radius, 5), "points_m": _rounded(points)} for item in done for points, radius in getattr(item, key)]
    return {
        "services": sorted(services), "status": "CLEARED" if not failed else "PARTLY_CLEARED" if done else "NOT_CLEARED",
        "reasons": reasons, "blocked_by": blocked_by, "design_fault": fault,
        "explanation": explain(reasons, [describe(name, report) for name in blocked_by], fault) if failed else "",
        "clashing_ids": sorted(clashing), "removed_ids": sorted(taken),
        "original_clashes": [{"part_id": piece, "element_id": name, "class": report.elements[name][0], "position_m": found.clashes[piece, name]} for piece, name in pairs],
        "new_pipes": pipes("new_pipes"), "kept_pipes": pipes("kept_pipes"),
        "moved_parts": [{"part_id": part.part_id, "part_ids": sorted(part.members), "start_m": _rounded([part.start])[0], "end_m": _rounded([part.end])[0],
                         "matrix": [[round(value, 7) for value in row] for row in part.matrix]} for item in done for part in item.placed_parts],
        "fittings": [{"kind": part.kind, "radius_m": round(part.radius_m, 5), "body_radius_m": round(part.body_radius_m, 5), "position_m": [round(v, 5) for v in part.centre], "ends_m": [[round(v, 5) for v in end] for end in part.ends],
                      "derived_size": part.derived} for item in done for part in item.fittings],
        "bends_removed": len(taken & bends),
        "clearance_m": min((item.clearance_m for item in done), default=None), "minimum_gap_m": round(min(gaps), 5) if gaps else None,
        "penetrations": [{"element_id": p.obstacle_id, "class": report.elements[p.obstacle_id][0], "length_m": round(p.length_m, 4)} for item in done for p in item.penetrations],
    }


def outside_clashes(report: Report, *, jobs: int = 4, found: Clashes | None = None) -> dict[str, int]:
    """How many clashes the parts have that the pipe repair does not move, by service."""
    return dict(sorted(Counter(service for service, _ in outside_pairs(report, jobs=jobs, found=found).values()).items()))


def outside_pairs(report: Report, *, jobs: int = 4, found: Clashes | None = None) -> dict[Pair, tuple[str, list[float]]]:
    """Clashes of drains, ducts and everything else that the pipe repair does not move, with service and place.

    Ducts of one file are not compared with each other, like the pipes of one file.
    """
    found = found or find_clashes(report)
    counted = {frozenset(pair) for pairs in (found.clashes, found.unknown_service, found.connections) for pair in pairs}
    known = set(found.network.segments) | set(found.network.fittings) | found.stuck
    known |= {name for name, (kind, service, _) in report.services.items() if kind == "IfcFlowSegment" and service == "unknown"}
    pieces: dict[tuple[str, bool], dict[str, np.ndarray]] = defaultdict(dict)
    for name, (kind, service, _) in sorted(report.services.items()):
        if name in report.elements and name not in known and kind in ("IfcFlowSegment", "IfcFlowFitting", "IfcFlowController") and service != "electrical":
            pieces[report.file_of[name], service == "air"][name] = report.elements[name][2]
    joined, tasks = _joined(report), []
    for (file, air), meshes in pieces.items():
        hard, names = hard_parts(report, file, own_ducts=not air), list(meshes)
        tasks += [({name: meshes[name] for name in names[n::jobs]}, hard, report.straights, joined) for n in range(jobs) if names[n:]]
    if jobs == 1:
        results = [surface_clashes(*task) for task in tasks]
    else:
        with Pool(jobs) as pool:
            results = pool.starmap(surface_clashes, tasks, chunksize=1)
    outside = {pair: place for result in results for pair, place in result.items()}
    connections = _connections(report, outside, _neighbours((link.first, link.second) for link in report.links))
    counted |= {frozenset(pair) for pair in loose_contacts(report)}
    air = lambda name: report.services.get(name, ("", ""))[1] == "air" and report.services[name][0] in ("IfcFlowSegment", "IfcFlowFitting", "IfcFlowController")
    services: dict[Pair, tuple[str, list[float]]] = {}
    for piece, name in sorted(outside.keys() - connections):
        # Nothing else moves a drain or a meter, so a clash with a duct is always one of the duct.
        first, second = (name, piece) if air(name) and not air(piece) else (piece, name)
        if frozenset((piece, name)) not in counted and (second, first) not in services:
            services.setdefault((first, second), (report.services[first][1], outside[piece, name]))
    return services


def _solved_by_moving(clashes: Iterable[frozenset[str]], changed: Mapping[str, Sequence[np.ndarray]], bodies: Mapping[str, Any]) -> set[frozenset[str]]:
    """Clashes of pipes that are gone after the changed parts were moved."""
    solved = set()
    for pair in clashes:
        if pair & changed.keys():
            one, two = ([body] if isinstance(body := changed.get(name, bodies[name]), np.ndarray) else body for name in sorted(pair))
            if not any(surface_clashes({"one": first}, {"two": second}) for first in one for second in two):
                solved.add(pair)
    return solved


def _solved_beside(clashes: Iterable[Pair], replaced: Mapping[str, Collection[str]], after: Collection[frozenset[str]]) -> set[frozenset[str]]:
    """Clashes of a place that is not repaired which are gone because another repair replaced one of the two parts.  ``replaced`` gives its new pieces."""
    pieces = lambda name: replaced.get(name, (name,))
    return {frozenset(pair) for pair in clashes if set(pair) & replaced.keys() and not any(frozenset((one, two)) in after for one in pieces(pair[0]) for two in pieces(pair[1]))}


def _joined_parts(parts: Collection[str], joined: Mapping[str, set[str]], found: Clashes) -> set[str]:
    """What the given parts are joined to: linked parts, what lies directly behind these, and equipment of other files."""
    near = {other for part in parts for other in joined[part]} - set(parts)
    behind = {other for name in near for other in found.network.behind.get(name, ())}
    return near | behind | {name for part in parts for name in found.network.connected.get(part, ())}


def _off_line(point: np.ndarray, start: Sequence[float], end: Sequence[float]) -> float:
    a, along = np.asarray(start, float), np.subtract(end, start)
    return float(np.linalg.norm(a + along * np.clip((point - a) @ along / (along @ along), 0, 1) - point))


def _old_parts(kept: PipeLine, removed: Collection[str], report: Report) -> list[str]:
    """The removed parts that lay where a piece of pipe is kept."""
    line = np.linspace(kept[0][0], kept[0][-1], max(3, int(np.linalg.norm(np.subtract(kept[0][-1], kept[0][0])) / 0.01) + 1))[1:-1]
    result = []
    for name in sorted(removed):
        if axis := report.straights.get(name):
            one, two = np.subtract(axis.end, axis.start), np.subtract(kept[0][-1], kept[0][0])
            lay = abs(one @ two) >= STRAIGHT_COSINE * np.linalg.norm(one) * np.linalg.norm(two) and min(_off_line(point, axis.start, axis.end) for point in line) < ON_THE_FACE_M
        else:
            lay = bool((surface_distance(line, report.elements[name][2], kept[1]) < kept[1]).any() or inside_mesh(line, report.elements[name][2]).any())
        if lay:
            result.append(name)
    return result


def _length_at(pipe: PipeLine, mesh: np.ndarray) -> tuple[float, bool]:
    """How much of a pipe touches or lies in a part, and whether that is only at its ends."""
    points = np.concatenate([np.linspace(a, b, max(2, round(float(np.linalg.norm(np.subtract(b, a))) / 0.01) + 1)) for a, b in zip(pipe[0], pipe[0][1:])])
    touching = (surface_distance(points, mesh, pipe[1] + 0.01) < pipe[1] + 1e-6) | inside_mesh(points, mesh)
    free = np.flatnonzero(~touching)
    return float(touching.sum()) * 0.01, len(free) > 0 and not touching[free[0]:free[-1] + 1].any()


@dataclass(frozen=True)
class _Measured:
    """The repaired building, measured again."""

    new: dict[str, np.ndarray]  # bodies of the new parts, named "number of the repair/new/..."
    removed: set[str]
    others: dict[str, np.ndarray]
    allowed: Callable[[str, str], bool]
    wrong: dict[int, set[str]]  # repairs that clash, with what they cut into
    clashes: int  # new parts that cut into the building
    crossing: int  # new parts of different repairs that cut into each other
    touching: frozenset[tuple[int, int]]  # the repairs that these parts belong to


def _repair_number(piece: str) -> int:
    return int(piece.split("/")[0])


def _measure(repairs: Sequence[Repair], report: Report, found: Clashes, elements: Mapping[str, Element], links: Sequence[Pair]) -> _Measured:
    settings = report.settings
    penetrable = lambda item: item[0].startswith(settings.penetrable)
    new = {f"{n}/new/{k}": tube_mesh(*pipe) for n, item in enumerate(repairs) for k, pipe in enumerate(item.new_pipes)}
    new |= {f"{n}/new/{part.part_id}": part.triangles for n, item in enumerate(repairs) for part in item.placed_parts}
    fittings = {f"{n}/new/fitting/{k}": part for n, item in enumerate(repairs) for k, part in enumerate(item.fittings)}
    new |= {name: part.triangles for name, part in fittings.items()}
    removed = {name for item in repairs for name in item.removed_ids}
    others = {name: item[2] for name, item in elements.items() if name not in removed and not penetrable(item)}
    joined_to = _neighbours(links)
    own = [_joined_parts(item.removed_ids, joined_to, found) for item in repairs]
    # A pipe that ran inside the ground and still does, without cutting its surface, does not clash with it.
    boxes = {name: (mesh.min(axis=(0, 1)), mesh.max(axis=(0, 1))) for name in sorted(found.network.ground & set(others)) if len(mesh := others[name])}
    ran_in: dict[int, list[str]] = {}
    for n, item in enumerate(repairs):
        old = np.array([point for part in item.removed_ids if (line := report.straights.get(part)) for point in (line.start, line.end)]).reshape(-1, 3)
        ran_in[n] = [name for name, (low, high) in boxes.items() if len(old) and (old >= low).all() and (old <= high).all() and inside_mesh(old, others[name]).all()]
    in_ground = {(piece, name) for piece in new for name in ran_in[_repair_number(piece)] if not len(mesh_contacts(new[piece], others[name]))}
    lines = {f"{n}/new/{k}": pipe for n, item in enumerate(repairs) for k, pipe in enumerate(item.new_pipes)}

    def allowed(piece: str, name: str) -> bool:
        """A new pipe or fitting may touch what it is joined to, but only at the end of the pipe."""
        if (piece, name) in in_ground:
            return True
        if piece in fittings and fittings[piece].kind == "reducer":  # it sits between the pipe and the joined part
            return name in own[_repair_number(piece)]
        if piece in fittings and name in own[_repair_number(piece)]:
            tips = [tip for points, _ in repairs[_repair_number(piece)].new_pipes for tip in (points[0], points[-1])]
            return at_its_end(fittings[piece], tips, others[name], max(settings.clearances_m))
        if piece not in lines or name not in own[_repair_number(piece)]:
            return False
        before = max((_length_at(((axis.start, axis.end), axis.width_m / 2), others[name])[0] for part in repairs[_repair_number(piece)].removed_ids if (axis := report.straights.get(part))), default=0.0)
        length, at_ends = _length_at(lines[piece], others[name])
        return at_ends and length <= max(before + 0.05, end_reach(lines[piece][1], max(settings.clearances_m)))

    new_clashes = {pair: point for pair, point in surface_clashes(new, others).items() if not allowed(*pair)}
    for n, item in enumerate(repairs):
        # A valve must also keep off the pipes of its own repair, except the straight piece that runs through it.
        for part in item.placed_parts:
            middle = np.add(part.start, part.end) / 2
            for k, (points, radius) in enumerate((*item.new_pipes, *item.kept_pipes)):
                for ends in zip(points, points[1:]):
                    if _off_line(middle, *ends) > 0.001 and len(cut := mesh_contacts(part.triangles, tube_mesh(ends, radius))):
                        new_clashes[f"{n}/new/{part.part_id}", f"{n}/own/{k}"] = cut[0].tolist()
    ids = sorted(new)
    low, high = (np.array([getattr(new[name], side)(axis=(0, 1)) for name in ids]).reshape(-1, 3) for side in ("min", "max"))
    crossing = [(a, ids[k]) for n, a in enumerate(ids) for k in np.flatnonzero(((low[n + 1:] <= high[n]) & (high[n + 1:] >= low[n])).all(axis=1)) + n + 1
                if a.split("/")[0] != ids[k].split("/")[0] and len(mesh_contacts(new[a], new[ids[k]]))]
    wrong: dict[int, set[str]] = {_repair_number(piece): set() for piece, _ in new_clashes}
    for piece, name in new_clashes:
        wrong[_repair_number(piece)].add(name)
    for one, two in crossing:  # of two repairs that touch, the first stays
        wrong.setdefault(max(_repair_number(one), _repair_number(two)), set())
    return _Measured(new, removed, others, allowed, wrong, len(new_clashes), len(crossing), frozenset((_repair_number(one), _repair_number(two)) for one, two in crossing))


def repair_building(report: Report, *, jobs: int = 4) -> dict[str, Any]:
    """Repair every clash that can be repaired and measure the whole result again."""
    if report.stopped:
        raise ValueError("; ".join(item.text for item in report.findings if item.level == "stop"))
    settings, elements, found = report.settings, report.elements, find_clashes(report)
    original, links = found.clashes, [(link.first, link.second) for link in report.links]
    movable = _movable(found.network)
    clashes: dict[str, list[str]] = defaultdict(list)
    for piece, name in original:
        clashes[piece].append(name)
    penetrable = lambda item: item[0].startswith(settings.penetrable)
    inside = lambda item: item[0].startswith("IfcWall") and any(word in item[1] for word in settings.inside_allowed)
    elements = {name: (*item[:2], without_inside(item[2])) if item[0] == "IfcBuildingElementProxy" else item for name, item in elements.items()}
    obstacles = [MeshObstacle(name, item[2], penetrable=penetrable(item)) for name, item in elements.items() if not inside(item)]
    policy = RepairPolicy(clearances_m=settings.clearances_m)
    rules, _ = rules_for(settings)
    network = replace(found.network, room={name: room for name in found.network.segments if (room := room_of(report, rules, name))})
    repairs = repair_network(network, obstacles, {name: others for name, others in clashes.items() if name in movable}, policy,
                             jobs=jobs, report=lambda text: print(text, flush=True))
    unsure = {name for link in report.uncertain for name in (link.first, link.second)}
    repairs += [Repair("NOT_CLEARED", frozenset({name}), reasons=("UNCERTAIN_JOINT" if name in unsure else "FITTING_ON_A_FIXED_PART",)) for name in sorted(set(clashes) & found.stuck)]

    # Everything is measured again as closed tubes with the same surface test as the original parts.
    # A repair that clashes here is withdrawn, with all others that cut the same pipes, and the rest is measured again.
    while wrong := (measured := _measure(repairs, report, found, elements, links)).wrong:
        # Repairs that were widened go back first, also the neighbour that one of them touches.
        back = {n for n in {*wrong, *(n for pair in measured.touching if set(pair) & wrong.keys() for n in pair)} if repairs[n].narrow}
        if back:
            repairs = [item.narrow if n in back else item for n, item in enumerate(repairs)]
            continue
        lost = {name for n in wrong for name in repairs[n].removed_ids}
        repairs = [Repair("NOT_CLEARED", item.clashing_ids, reasons=("NEW_CLASH",), blocked_by=tuple(sorted(wrong.get(n, set()) & set(elements))), spots=item.spots)
                   if n in wrong or item.removed_ids & lost else item for n, item in enumerate(repairs)]
    new, removed, others, allowed, of = measured.new, measured.removed, measured.others, measured.allowed, _repair_number
    had = lambda piece, name: any((part, name) in original or (name, part) in original for part in _old_parts(leftovers[piece], repairs[of(piece)].removed_ids, report))
    leftovers = {f"{n}/kept/{k}": pipe for n, item in enumerate(repairs) for k, pipe in enumerate(item.kept_pipes)}
    by_file: dict[str, dict[str, np.ndarray]] = defaultdict(dict)
    for name, mesh in {**new, **{name: tube_mesh(*pipe) for name, pipe in leftovers.items()}}.items():
        by_file[report.file_of[min(repairs[int(name.split("/")[0])].removed_ids)]][name] = mesh
    axes = {**report.straights, **{name: Straight(*points, "round", 2 * radius, 2 * radius, "solid") for name, (points, radius) in leftovers.items()}}
    joined = _joined(report)
    joined |= {frozenset((piece, name)) for pieces in by_file.values() for piece in pieces for own in repairs[int(piece.split("/")[0])].removed_ids
               for pair in links if own in pair for name in pair if (own, name) not in original}
    after = {frozenset(pair) for pair in original if not set(pair) & removed}
    for file, pieces in by_file.items():
        hard = {name: mesh for name, mesh in hard_parts(report, file).items() if name not in removed}
        hard |= {name: mesh for other, meshes in by_file.items() if _compared(settings, file, other) for name, mesh in meshes.items()}
        after |= {frozenset((piece, name)) for piece, name in surface_clashes(pieces, hard, axes, joined)
                  if (not allowed(piece, name) if piece in new and name in others else piece in new or name not in elements or had(piece, name) and not (
                      set(repairs[of(piece)].removed_ids) & found.network.connected.keys() and ends_in_equipment(leftovers[piece][0], elements[name])))}

    hard = {file: {name: elements[name] for name in hard_parts(report, file)} for file in {report.file_of[piece] for piece in clashes}}
    bends = _bends(report)
    places = [_place(group, pairs, report, found, hard, bends) for group, pairs in group_places(repairs, original)]
    places.sort(key=lambda place: (place["status"], place["clashing_ids"]))
    fittings = [part for place in places for part in place["fittings"]]
    pairs = outside_pairs(report, jobs=jobs, found=found)
    outside = Counter(service for service, _ in pairs.values())
    places = [{"place_id": n, **place} for n, place in enumerate(places)]
    bodies = {**{name: item[2] for name, item in report.elements.items()}, **new, **{name: tube_mesh(*pipe) for name, pipe in leftovers.items()}}
    replaced: dict[str, list[str]] = defaultdict(list)
    for piece in (*new, *leftovers):
        for name in repairs[of(piece)].removed_ids:
            replaced[name].append(piece)
    ducts, drains = None, None
    solved = {"another pipe": _solved_beside([(clash["part_id"], clash["element_id"]) for place in places if place["status"] != "CLEARED" for clash in place["original_clashes"]], replaced, after)}
    if settings.move_ducts:
        from .duct_repair import changed_ducts, repair_ducts  # they are built on this module

        ducts = repair_ducts(report, places, {pair: place for pair, (service, place) in pairs.items() if service == "air"}, jobs=jobs)
        outside.pop("air", None)
        solved["the duct"] = _solved_by_moving(after, changed_ducts(report, ducts), bodies)
        after -= solved["the duct"]
    if settings.move_drains:
        from .drain_repair import changed_drains, repair_drains

        drains = repair_drains(report, places, ducts, pairs, jobs=jobs)
        for item in drains["clashes"]:  # these are counted with the drains now
            pair = item["part_id"], item["element_id"]
            outside[pairs[pair if pair in pairs else pair[::-1]][0]] -= 1
        outside = +outside
        solved["the drain"] = _solved_by_moving(after, changed_drains(report, drains), bodies)
        after -= solved["the drain"]
    for place in places:
        for kind, clashes_gone in solved.items():
            if gone := [clash for clash in place["original_clashes"] if frozenset((clash["part_id"], clash["element_id"])) in clashes_gone]:
                place["explanation"] = f"{place['explanation']} {len(gone)} of these clashes went away because {kind} was moved.".strip()
        for clash in place["original_clashes"]:
            ones, others = (replaced.get(name, [name]) for name in (clash["part_id"], clash["element_id"]))
            clash["open"] = any(frozenset((one, other)) in after for one in ones for other in others)
    from .engineering_report import check_engineering

    engineering = check_engineering(report, {"places": places, "ducts": ducts, "drains": drains})
    outside = dict(sorted(outside.items()))
    guessed = sum(part["derived_size"] for part in fittings)
    notes = [Finding("info", "SIZES_GUESSED", f"{guessed} of {len(fittings)} new fittings have a guessed size, because the building has no fitting of that size.")] if guessed else []
    return {
        "schema_version": 2, "dataset": settings.name,
        "building": {"name": settings.name, "credit": settings.credit, "files": report.files},
        "findings": [{"level": item.level, "code": item.code, "text": item.text} for item in (*report.findings, *notes, *rules_for(settings)[1])],
        "policy": {"clearances_tried_m": policy.clearances_m, "windows_m": policy.windows_m, "penetrable_classes": settings.penetrable,
                   "maximum_penetration_m": policy.maximum_penetration_m, "inside_allowed": settings.inside_allowed, "movable_kinds": settings.movable_kinds,
                   "structure_classes": settings.structure, "clash_files": settings.clash_files},
        "summary": {
            "movable_parts": len(movable), "places": len(places), "places_repaired": sum(place["status"] == "CLEARED" for place in places),
            "places_with_design_fault": sum(place["design_fault"] is not None for place in places),
            "bends": (new_bends := sum(part["kind"] == "elbow" for part in fittings)), "bends_removed": (old_bends := sum(place["bends_removed"] for place in places)),
            "bends_added": new_bends - old_bends, "fittings": len(fittings), "fittings_with_derived_size": guessed,
            "new_pipe_length_m": round(sum(float(np.linalg.norm(np.diff(pipe["points_m"], axis=0), axis=1).sum()) for place in places for pipe in place["new_pipes"]), 2),
            "valves_moved": sum(len(place["moved_parts"]) for place in places),
            "places_partly_repaired": sum(place["status"] == "PARTLY_CLEARED" for place in places),
            "clashes_before": len(original), "clashes_after": len(after), "clashes_solved_by_ducts": len(solved.get("the duct", ())), "clashes_solved_by_drains": len(solved.get("the drain", ())), "new_pipe_clashes": measured.clashes, "equipment_connections": len(found.connections),
            "new_pipe_to_new_pipe_clashes": measured.crossing, "repairs_withdrawn": sum(item.reasons == ("NEW_CLASH",) for item in repairs), "clashes_of_unknown_service": len(found.unknown_service),
            "clashes_out_of_scope": sum(outside.values()), "clashes_out_of_scope_by_service": outside,
        },
        "places": places, "engineering": engineering, **({"ducts": ducts} if settings.move_ducts else {}), **({"drains": drains} if settings.move_drains else {}),
    }


def ifc_files(folder: Path) -> list[Path]:
    if folder.is_file():
        return [folder]
    return sorted(path for path in folder.iterdir() if path.is_file() and path.suffix.lower() == ".ifc") if folder.is_dir() else []


def load_building(folder: Path, settings_path: Path | None, *, cache: Path | None = CACHE, jobs: int = 4) -> Report:
    """Inspect all IFC files of a folder, or a single file."""
    settings, paths = load_settings(settings_path), ifc_files(folder)
    settings = settings if settings.name else replace(settings, name=folder.resolve().stem)
    skipped = sorted(path.name for path in folder.rglob("*") if path.suffix.lower() in (".ifc", ".ifczip", ".ifcxml") and path not in paths) if folder.is_dir() else []
    text = f" Not read, because they are packed or in a subfolder: {', '.join(skipped)}." if skipped else ""
    if not paths:
        return Report(settings, [Finding("stop", "NO_IFC_FILES", f"There are no .ifc files in {folder}.{text}")])
    report = inspect_building(paths, settings, cache=cache, jobs=jobs)
    if skipped:
        report.findings.append(Finding("warning", "FILE_NOT_USED", text.strip()))
    return report


def default_output(folder: Path, settings_path: Path | None) -> Path:
    return OUTPUT / (settings_path or folder.resolve()).stem / "results.json"


def _against(pairs: Iterable[Pair], report: Report) -> str:
    counted = Counter(f"{report.elements[name][0]} in {report.file_of[name]}" for _, name in pairs)
    return "".join(f"\n  {count:5} with {what}" for what, count in counted.most_common())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path)
    parser.add_argument("--settings", type=Path, help="JSON file, see config/buildings/")
    parser.add_argument("--check-only", action="store_true", help="find clashes but repair nothing")
    parser.add_argument("--output", type=Path, help="results file; by default out/buildings/<name>/results.json")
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
        outside = outside_clashes(report, jobs=args.jobs, found=found)
        print(f"{sum(outside.values())} other clashes, which are counted but not repaired" + "".join(f"\n  {count:5} of service {name}" for name, count in outside.items()))
        print(f"{len(found.connections)} pipe ends inside equipment, taken for connections")
        return 0
    payload = repair_building(report, jobs=args.jobs)
    output = args.output or default_output(args.folder, args.settings)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(payload["summary"], indent=1), f"{time.perf_counter() - started:.0f} s", output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
