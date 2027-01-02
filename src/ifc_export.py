"""Write a repaired building as IFC files.

The input is the original folder and the results file of ``src.building_repair``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import tempfile
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from math import acos, tan
from pathlib import Path
from typing import Any, Literal

import ifcopenshell
import ifcopenshell.guid
import ifcopenshell.util.element
import ifcopenshell.util.placement
import ifcopenshell.util.system
import ifcopenshell.util.unit
import numpy as np

from .building_repair import Finding, Report, default_output, ifc_files, ifc_id, load_building, named_parts
from .drain_export import DrainSlideWriter, DrainWriter
from .drain_repair import at_new_falls
from .duct_export import DuctWriter, SlideWriter
from .duct_repair import at_new_heights
from .insulation import RoomForInsulation, thickness_on
from .ifc_readback import new_parts, read_back, read_written, second_program, second_program_problem
from .mesh_routing import Point, surface_distance
from .pipe_fittings import without_kinks
from .slides import changed_ids

SHORTEST_M = 1e-4  # shorter pieces are rounding
SAME_RADIUS_M = 1e-3
ON_LINE_M = 1e-3  # results are rounded to 0.01 mm
JOINED_M = 0.02  # an old part whose surface is this close to a new end was joined to the part that the new one replaces
OWN_SET = "MEP_Repair"
# Properties of the replaced pipe that are still true for a new part.  Lengths, heights and marks are not.
SYSTEM_PROPERTIES = frozenset({"System Name", "System Type", "System Classification", "System Abbreviation", "Phase Created", "Level", "Reference Level"})
PIPE_PROPERTIES = SYSTEM_PROPERTIES | {"Reference"}
SIZE_PROPERTIES = {"Schedule/Type", "Size", "Outer Diameter", "Inner Diameter"}  # only when the new part is as wide
# Properties that change when a pipe is cut: by their unit, unless they tell its width, and numbers by their name.
CHANGED_UNITS = {"IfcLengthMeasure", "IfcPositiveLengthMeasure", "IfcNonNegativeLengthMeasure", "IfcAreaMeasure", "IfcVolumeMeasure", "IfcMassMeasure"}
WIDTH_WORDS = re.compile("diameter|durchmesser|width|breite|thickness|dicke|stärke|size|nennweite|radius|roughness|rauheit", re.IGNORECASE)
CHANGED_WORDS = re.compile("length|länge|laenge|area|fläche|flaeche|volum|weight|gewicht|offset|versatz|invert|elevation|pressure drop|druckverlust", re.IGNORECASE)
# Relations by which one part depends on another one, so that it means nothing alone.
DEPENDS = ("IfcRelCoversBldgElements", "IfcRelVoidsElement", "IfcRelFillsElement", "IfcRelAggregates", "IfcRelConnectsElements", "IfcRelProjectsElement")
SHARED = ("IfcRelContainedInSpatialStructure", "IfcRelAssignsToGroup", "IfcRelAssociatesClassification")
SHARED_BY_PIPES = (*SHARED, "IfcRelDefinesByType", "IfcRelAssociatesMaterial")
OPPOSITE = {"SOURCE": "SINK", "SINK": "SOURCE"}
FITTING_KINDS = {"elbow": "BEND", "tee": "JUNCTION", "reducer": "TRANSITION"}


@dataclass(frozen=True)
class Piece:
    """One pipe or fitting of a repaired place, in metres."""

    kind: Literal["pipe", "elbow", "tee", "reducer"]
    ends: tuple[Point, ...]
    centre: Point
    radius_m: float
    body_radius_m: float
    kept: bool = False
    guessed: bool = False


def _point(values: Sequence[float]) -> Point:
    return tuple(map(float, values))


def _stretches(start: np.ndarray, end: np.ndarray, taken: Sequence[tuple[np.ndarray, np.ndarray]]) -> list[tuple[Point, Point]]:
    """What is left of a straight line without the parts between the given pairs of points."""
    length = float(np.linalg.norm(end - start))
    along = (end - start) / length
    cuts = []
    for pair in taken:
        places = [float((point - start) @ along) for point in pair]
        if all(np.linalg.norm(start + along * place - point) < ON_LINE_M for place, point in zip(places, pair)):
            cuts.append((min(places), max(places)))
    left, at = [], 0.0
    for low, high in [*sorted(cuts), (length, length)]:
        if min(low, length) - at > SHORTEST_M:
            left.append((_point(start + along * at), _point(start + along * min(low, length))))
        at = max(at, high)
    return left


def pieces(place: Mapping[str, Any]) -> list[Piece]:
    """The parts of a repaired place: new pipes, leftover pipes, fittings."""
    taken = []
    for item in place["fittings"]:
        ends, centre = np.array(item["ends_m"], float), np.array(item["position_m"], float)
        taken += [(ends[0], ends[1])] if item["kind"] == "reducer" else [(centre, end) for end in ends]
    taken += [(np.array(item["start_m"], float), np.array(item["end_m"], float)) for item in place["moved_parts"]]
    pipe = lambda ends, radius, kept: Piece("pipe", ends, _point(np.mean(ends, axis=0)), radius, radius, kept)
    found = []
    for line in place["new_pipes"]:
        points = without_kinks(line["points_m"])
        for start, end in zip(points, points[1:]):
            found += [pipe(ends, line["radius_m"], False) for ends in _stretches(start, end, taken)]
    found += [pipe((_point(line["points_m"][0]), _point(line["points_m"][-1])), line["radius_m"], True) for line in place["kept_pipes"]]
    return found + [Piece(item["kind"], tuple(map(_point, item["ends_m"])), _point(item["position_m"]), item["radius_m"], item["body_radius_m"], guessed=item["derived_size"])
                    for item in place["fittings"]]


def joints(items: Sequence[Piece], tolerance_m: float = 0.002) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    """Pairs of ends, as (piece, end), that lie at the same place.  Every end is used once, the closest pairs first."""
    ends = [(n, k) for n, item in enumerate(items) for k in range(len(item.ends))]
    points = np.array([items[n].ends[k] for n, k in ends]).reshape(-1, 3)
    apart = np.linalg.norm(points[:, None] - points[None], axis=2)
    close = [(apart[a, b], a, b) for a, b in np.argwhere(np.triu(apart <= tolerance_m, 1)) if ends[a][0] != ends[b][0]]
    used: set[int] = set()
    pairs = []
    for _, a, b in sorted(close):
        if not used & {a, b}:
            used |= {a, b}
            pairs.append((ends[a], ends[b]))
    return sorted(pairs)


def together(places: Sequence[Mapping[str, Any]]) -> list[list[Mapping[str, Any]]]:
    """Places in groups that have replaced the same pipe.  A long pipe can be cut by several repairs."""
    groups: list[tuple[set[str], list[Mapping[str, Any]]]] = []
    for place in places:
        names, members = set(place["removed_ids"]), [place]
        for group in [group for group in groups if group[0] & names]:
            groups.remove(group)
            names, members = names | group[0], [*group[1], *members]
        groups.append((names, members))
    return [sorted(members, key=lambda place: place["place_id"]) for _, members in groups]


def _changes_with_length(item: Any) -> bool:
    """Whether a property is no longer true for a pipe that was cut."""
    value = item.NominalValue if item.is_a("IfcPropertySingleValue") else None
    if value is None:
        return False
    number = not isinstance(value.wrappedValue, str) or bool(re.match(r"\s*[-+]?\d", value.wrappedValue))
    return value.is_a() in CHANGED_UNITS and not WIDTH_WORDS.search(item.Name) or number and bool(CHANGED_WORDS.search(item.Name))


def _frame(origin: Sequence[float], along: np.ndarray, side: np.ndarray | None = None) -> np.ndarray:
    """A placement whose Z axis is ``along`` and whose X axis is ``side``."""
    along = along / np.linalg.norm(along)
    if side is None:
        side = np.eye(3)[np.argmin(np.abs(along))]
    side = side - (side @ along) * along
    side /= np.linalg.norm(side)
    matrix = np.eye(4)
    matrix[:3, 0], matrix[:3, 1], matrix[:3, 2], matrix[:3, 3] = side, np.cross(along, side), along, origin
    return matrix


def _flows(items: Sequence[Piece], pairs: Sequence[tuple[tuple[int, int], tuple[int, int]]], known: Mapping[tuple[int, int], str]) -> dict[tuple[int, int], str]:
    """The flow at the ends of new parts that follows from the flow at some of them.  Nothing if it contradicts itself."""
    found, todo = {}, list(known.items())
    while todo:
        end, flow = todo.pop()
        if found.get(end, flow) != flow:
            return {}
        if end in found:
            continue
        found[end] = flow
        todo += [(other, OPPOSITE[flow]) for pair in pairs for one, other in (pair, pair[::-1]) if one == end]
        n, ends = end[0], [(end[0], k) for k in range(len(items[end[0]].ends))]
        there = [found[one] for one in ends if one in found]
        if len(there) == len(ends) - 1 and len(set(there)) == 1:  # all but one end go the same way
            todo += [(one, OPPOSITE[flow]) for one in ends if one not in found]
    return found


def _flat(value: Any) -> Iterable[Any]:
    if isinstance(value, tuple):
        for item in value:
            yield from _flat(item)
    else:
        yield value


@dataclass
class _Old:
    """What a new part takes over from the pipe that it replaces."""

    part: Any
    parent: Any  # placement of the storey
    context: Any
    layers: list[Any]
    colours: list[Any]
    shared: list[Any]


def _without_users(model: Any, items: Iterable[Any]) -> list[int]:
    """The ids of the given entities that nothing uses, and of all that only they use."""
    todo, gone = [item.id() for item in items if item is not None], set()
    while todo:
        number = todo.pop()
        if number in gone:
            continue
        try:
            item = model.by_id(number)
        except RuntimeError:  # it was removed before
            continue
        if any(user.id() not in gone for user in model.get_inverse(item)):
            continue
        gone.add(number)
        todo += {child.id() for child in _flat(tuple(item)) if isinstance(child, ifcopenshell.entity_instance) and child.id()
                 and not any(child.is_a(kind) for kind in ("IfcRoot", "IfcOwnerHistory", "IfcRepresentationContext"))}
    return sorted(gone)


def _remove(model: Any, numbers: Iterable[int]) -> None:
    for item in [model.by_id(number) for number in numbers]:
        model.remove(item)


class _Writer:
    system_properties = SYSTEM_PROPERTIES

    def __init__(self, model: Any, report: Report, building: str, file: str, room: RoomForInsulation | None = None) -> None:
        self.model, self.report, self.building, self.file = model, report, building, file
        self.scale = ifcopenshell.util.unit.calculate_unit_scale(model)
        self.angle = ifcopenshell.util.unit.calculate_unit_scale(model, "PLANEANGLEUNIT")
        self.index = named_parts(model, file, report.file_of)
        self.old_schema = model.schema == "IFC2X3"
        self.copies = Counter(part.GlobalId for part in self.index.values())
        self.room, self.covers = room, defaultdict(list)  # the insulation on each part
        self.rides: dict[str, np.ndarray] = {}  # how parts with insulation moved
        for cover, part in sorted(report.insulation.items()):
            if cover in self.index and part in self.index:
                self.covers[part].append(cover)
        self.fitting_types: dict[tuple[str, float], Any] = {}
        self.drawn: dict[Any, list[Any]] = defaultdict(list)  # new shapes by layer
        self.unused: list[Any] = []  # placements and shapes of parts that are gone
        self.findings: list[Finding] = []
        self.owner: Any = None
        self.used_ids = {item.GlobalId for item in model.by_type("IfcRoot")}
        self.seed = ""
        self.ids = 0
        self.place = 0

    # Small helpers

    def new_id(self) -> str:
        """An id that is the same in every run, but belongs to this repair only."""
        while True:
            self.ids += 1
            made = ifcopenshell.guid.compress(uuid.uuid5(uuid.NAMESPACE_URL, f"{self.seed}/{self.ids}").hex)
            if made not in self.used_ids:
                self.used_ids.add(made)
                return made

    def root(self, kind: str, name: str | None = None, **values: Any) -> Any:
        return self.model.create_entity(kind, GlobalId=self.new_id(), OwnerHistory=self.owner, Name=name, **values)

    def axes(self, frame: np.ndarray, scale: float = 1.0) -> Any:
        make = lambda kind, values: self.model.create_entity(kind, [float(value) for value in values])
        return self.model.createIfcAxis2Placement3D(make("IfcCartesianPoint", frame[:3, 3] * scale), make("IfcDirection", frame[:3, 2]), make("IfcDirection", frame[:3, 0]))

    def world(self, placement: Any) -> np.ndarray:
        """World matrix of a placement in metres."""
        matrix = np.array(ifcopenshell.util.placement.get_local_placement(placement), float) if placement else np.eye(4)
        matrix[:3, 3] *= self.scale
        return matrix

    def placement(self, frame: np.ndarray, parent: Any) -> Any:
        return self.model.createIfcLocalPlacement(parent, self.axes(np.linalg.inv(self.world(parent)) @ frame, 1 / self.scale))

    # Shapes

    def circle(self, radius: float, wall: float | None = None) -> Any:
        middle = self.model.createIfcAxis2Placement2D(self.model.createIfcCartesianPoint((0.0, 0.0)), self.model.createIfcDirection((1.0, 0.0)))
        if wall:
            return self.model.createIfcCircleHollowProfileDef("AREA", None, middle, radius / self.scale, wall / self.scale)
        return self.model.createIfcCircleProfileDef("AREA", None, middle, radius / self.scale)

    def tube(self, radius: float, start: np.ndarray, end: np.ndarray, frame: np.ndarray, wall: float | None = None) -> Any:
        """A round solid between two world points, in the coordinates of ``frame``.  With ``wall`` it is a tube."""
        to_frame = np.linalg.inv(frame)
        a, b = ((to_frame @ [*point, 1.0])[:3] for point in (start, end))
        profile = self.circle(radius, wall)
        return self.model.createIfcExtrudedAreaSolid(profile, self.axes(_frame(a, b - a), 1 / self.scale), self.model.createIfcDirection((0.0, 0.0, 1.0)), float(np.linalg.norm(b - a) / self.scale))

    def solids(self, item: Piece, branch_radius: float, wall: float | None = None) -> tuple[np.ndarray, list[Any]]:
        """Placement and solids of a new part."""
        ends, centre = [np.array(end) for end in item.ends], np.array(item.centre)
        frame = _frame(ends[0], (centre if item.kind == "elbow" else ends[1]) - ends[0])
        if item.kind == "tee":
            body = branch_radius * item.body_radius_m / item.radius_m
            return frame, [self.tube(item.body_radius_m, ends[0], ends[1], frame, wall), self.tube(body, centre, ends[2], frame, wall)]
        if item.kind != "elbow":
            return frame, [self.tube(item.body_radius_m, ends[0], ends[1], frame, wall)]
        first, last = centre - ends[0], ends[1] - centre
        turn = acos(float(np.clip(first @ last / np.linalg.norm(first) / np.linalg.norm(last), -1, 1)))
        bend = float(np.linalg.norm(first)) / tan(turn / 2)
        body = min(item.body_radius_m, 0.98 * bend)
        if body < item.radius_m:  # too short to turn a circle: two pipes that meet
            return frame, [self.tube(item.body_radius_m, ends[0], centre, frame, wall), self.tube(item.body_radius_m, centre, ends[1], frame, wall)]
        frame = _frame(ends[0], first, last)
        axis = self.model.createIfcAxis1Placement(self.model.createIfcCartesianPoint((bend / self.scale, 0.0, 0.0)), self.model.createIfcDirection((0.0, 1.0, 0.0)))
        return frame, [self.model.createIfcRevolvedAreaSolid(self.circle(body, wall), self.axes(np.eye(4)), axis, turn / self.angle)]

    # The part that is replaced

    def body(self, part: Any) -> Any:
        shapes = part.Representation.Representations
        return next((shape for shape in shapes if shape.RepresentationIdentifier == "Body"), shapes[0])

    def same_width(self, item: Piece, name: str) -> bool:
        line = self.report.straights.get(name)
        return line is not None and abs(line.width_m / 2 - item.radius_m) <= SAME_RADIUS_M

    def nearest(self, item: Piece, names: Sequence[str]) -> str:
        """The removed pipe that a new part replaces: the same width counts first, then the distance."""
        pipes = [name for name in names if self.index[name].is_a("IfcFlowSegment")] or list(names)

        def apart(name: str) -> tuple[bool, float, str]:
            line = self.report.straights.get(name)
            if line is None:
                return True, float(np.linalg.norm(self.report.elements[name][2].mean(axis=(0, 1)) - item.centre)), name
            a, b, point = np.array(line.start), np.array(line.end), np.array(item.centre)
            share = np.clip((point - a) @ (b - a) / ((b - a) @ (b - a)), 0, 1)
            return not self.same_width(item, name), float(np.linalg.norm(a + share * (b - a) - point)), name

        return min(pipes, key=apart)

    def old(self, name: str) -> _Old:
        part = self.index[name]
        body = self.body(part)
        layers = [layer for layer in self.model.get_inverse(body) if layer.is_a("IfcPresentationLayerAssignment")]
        shared = [relation for relation in self.model.get_inverse(part) if any(relation.is_a(kind) for kind in SHARED_BY_PIPES)]
        solids = [solid for item in body.Items for solid in (item, *(item.MappingSource.MappedRepresentation.Items if item.is_a("IfcMappedItem") else ()))]
        colours = next((list(user.Styles) for solid in solids for user in self.model.get_inverse(solid) if user.is_a("IfcStyledItem")), [])
        return _Old(part, part.ObjectPlacement.PlacementRelTo, body.ContextOfItems, layers, colours, shared)

    def copied_properties(self, part: Any, names: Collection[str]) -> list[Any]:
        sets = []
        for relation in part.IsDefinedBy:
            source = relation.RelatingPropertyDefinition if relation.is_a("IfcRelDefinesByProperties") else None
            if source is None or not source.is_a("IfcPropertySet") or source.Name == OWN_SET:
                continue
            chosen = [ifcopenshell.util.element.copy(self.model, item) for item in source.HasProperties if item.is_a("IfcPropertySingleValue") and item.Name in names]
            if chosen:
                sets.append(self.root("IfcPropertySet", source.Name, HasProperties=chosen))
        return sets

    @staticmethod
    def fitting_name(item: Piece) -> str:
        return f"{item.kind.capitalize()}, outer diameter {2000 * item.radius_m:.0f} mm"

    def fitting_type(self, item: Piece) -> Any:
        key = item.kind, round(item.radius_m, 4)
        if key not in self.fitting_types:
            made = self.root("IfcPipeFittingType", self.fitting_name(item), PredefinedType=FITTING_KINDS[item.kind])
            self.fitting_types[key] = self.root("IfcRelDefinesByType", RelatedObjects=[], RelatingType=made)
        return self.fitting_types[key]

    # One group of places

    def write(self, places: Sequence[Mapping[str, Any]]) -> None:
        self.place, self.ids = places[0]["place_id"], 0
        names = sorted({name for place in places for name in place["removed_ids"]})
        if missing := [name for name in names if name not in self.index or self.report.file_of.get(name, self.file) != self.file]:
            raise ExportError(f"Place {self.place} changes {', '.join(missing)}, which is not in the file {self.file} with the other pipes of this place. Such a place cannot be written yet.")
        items = [item for place in places for item in pieces(place)]
        belongs = [place for place in places for _ in pieces(place)]
        content = [self.building, names, [asdict(item) for item in items], [part["matrix"] for place in places for part in place["moved_parts"]]]
        self.seed = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
        self.owner = self.index[names[0]].OwnerHistory
        moved = {name: np.array([*part["matrix"], [0, 0, 0, 1]], float) for place in places for part in place["moved_parts"] for name in part["part_ids"]}
        taken = [name for name in names if name not in moved]
        source = [self.nearest(item, taken or names) for item in items]
        old = {name: self.old(name) for name in sorted(set(source))}
        again = self.stay(items, source, taken)
        boundary = self.boundary(taken, moved)

        for name, matrix in moved.items():
            self.move(self.index[name], matrix)
            self.follow(name, matrix)
        pairs = joints(items)
        branch = {n: items[other].radius_m for pair in pairs for (n, k), (other, _) in (pair, pair[::-1]) if k == 2}
        made, added, defined = [], defaultdict(list), defaultdict(list)
        for n, (item, name) in enumerate(zip(items, source)):
            part = self.make(item, old[name], again.get(n), branch.get(n, item.radius_m))
            made.append(part)
            for relation in old[name].shared:
                if n not in again and (item.kind == "pipe" or any(relation.is_a(kind) for kind in SHARED)):
                    added[relation].append(part)
            if item.kind != "pipe":
                added[self.fitting_type(item)].append(part)
            if n not in again:
                defined[name, SYSTEM_PROPERTIES if item.kind != "pipe" else PIPE_PROPERTIES | SIZE_PROPERTIES if self.same_width(item, name) else PIPE_PROPERTIES].append(part)
        for (name, true), parts in defined.items():
            for item in self.copied_properties(old[name].part, true):
                added[self.root("IfcRelDefinesByProperties", RelatedObjects=[], RelatingPropertyDefinition=item)] += parts
        self.own_properties(items, belongs, made, added)
        ports = self.ports(items, made, old, source) if any(ifcopenshell.util.system.get_ports(self.index[name]) for name in names) else {}

        covered = self.insulate(items, source, taken, made, branch, {place["place_id"] for place in places}, added)
        kept = [part for _, part in sorted(again.items())]  # always in the same order, because ids are counted
        self.detach(kept, ports.values())
        for relation, parts in added.items():
            side = "RelatedElements" if relation.is_a("IfcRelContainedInSpatialStructure") else "RelatedObjects"
            setattr(relation, side, [*(getattr(relation, side) or ()), *parts])
        for part, cover in covered:
            self.root("IfcRelCoversBldgElements", RelatingBuildingElement=part, RelatedCoverings=[cover])
        self.take_out([self.index[name] for name in taken if self.index[name] not in kept])
        if ports:
            self.connect(items, pairs, ports, boundary, moved)
        for name in taken:
            self.index.pop(name)

    def insulate(self, items: Sequence[Piece], source: Sequence[str], taken: Sequence[str], made: Sequence[Any], branch: Mapping[int, float], place_ids: Collection[int], added: dict[Any, list[Any]]) -> list[tuple[Any, Any]]:
        """Put insulation on the pieces whose old pipe had some, and take the old one out.  Gives every new insulation with its part.

        On a new route it is left out where it would cut into another part.
        """
        covers = {name: self.covers.pop(name) for name in taken if name in self.covers}
        if not covers:
            return []
        thick = {name: max(((value, cover) for cover in found if (value := thickness_on(self.report, name, cover))), default=None) for name, found in covers.items()}
        looks = {name: self.old(found[1]) for name, found in thick.items() if found}
        own = self.room.own(place_ids, taken) if self.room else set()
        result, missing = [], 0.0
        for n, (item, name, part) in enumerate(zip(items, source, made)):
            if name not in looks:
                continue
            (wall, _), look = thick[name], looks[name]
            body = item.body_radius_m + wall
            lines = [item.ends] if item.kind in ("pipe", "reducer") else [(end, item.centre) for end in item.ends]
            if not item.kept and self.room and not self.room.free(lines, body, own):
                missing += sum(float(np.linalg.norm(np.subtract(*line))) for line in lines)
                continue
            widened = replace(item, radius_m=body, body_radius_m=body)
            frame, solids = self.solids(widened, branch.get(n, item.radius_m) * item.body_radius_m / item.radius_m + wall, wall)
            shape = self.model.createIfcShapeRepresentation(look.context, "Body", "SweptSolid", solids)
            for layer in look.layers:
                self.drawn[layer].append(shape)
            for solid in solids if look.colours else ():
                self.model.createIfcStyledItem(solid, look.colours, None)
            cover = self.root("IfcCovering", look.part.Name, Description=look.part.Description, ObjectType=look.part.ObjectType, PredefinedType="INSULATION",
                              ObjectPlacement=self.placement(frame, look.parent), Representation=self.model.createIfcProductDefinitionShape(None, None, [shape]))
            for relation in look.shared:
                added[relation].append(cover)
            result.append((part, cover))
        if missing > 0.05:
            self.findings.append(Finding("warning", "NO_ROOM_FOR_INSULATION", f"{missing:.1f} m of the new pipes in place {self.place} have no insulation, because it would cut into another part. The old pipe had some."))
        self.take_covers([cover for found in covers.values() for cover in found])
        return result

    def stay(self, items: Sequence[Piece], source: Sequence[str], taken: Sequence[str]) -> dict[int, Any]:
        """The longest leftover of every cut pipe, which stays the same entity."""
        length = lambda n: float(np.linalg.norm(np.subtract(*items[n].ends)))
        best: dict[str, int] = {}
        for n, item in enumerate(items):
            if item.kept and source[n] in taken and self.same_width(item, source[n]) and self.index[source[n]].is_a("IfcFlowSegment") and (source[n] not in best or length(n) > length(best[source[n]])):
                best[source[n]] = n
        return {n: self.index[name] for name, n in best.items()}

    def make(self, item: Piece, old: _Old, part: Any | None, branch_radius: float) -> Any:
        frame, solids = self.solids(item, branch_radius)
        shape = self.model.createIfcShapeRepresentation(old.context, "Body", "SweptSolid", solids)
        for layer in old.layers:
            self.drawn[layer].append(shape)
        for solid in solids if old.colours else ():
            self.model.createIfcStyledItem(solid, old.colours, None)
        values = {"ObjectPlacement": self.placement(frame, old.parent), "Representation": self.model.createIfcProductDefinitionShape(None, None, [shape])}
        if part is not None:
            self.unused += part.ObjectPlacement, part.Representation
            for name, value in values.items():
                setattr(part, name, value)
            if "#" in part.GlobalId or self.copies[part.GlobalId] > 1:
                part.GlobalId = self.new_id()
            return part
        if item.kind != "pipe":
            kind = "IfcFlowFitting" if self.old_schema else "IfcPipeFitting"
            return self.root(kind, self.fitting_name(item), **values, **({} if self.old_schema else {"PredefinedType": FITTING_KINDS[item.kind]}))
        like = old.part if old.part.is_a("IfcFlowSegment") else None
        kind = like.is_a() if like else "IfcFlowSegment" if self.old_schema else "IfcPipeSegment"
        return self.root(kind, re.sub(r":\d+$", "", like.Name or "") if like else "Pipe", ObjectType=like.ObjectType if like else None, **values)

    def own_properties(self, items: Sequence[Piece], places: Sequence[Mapping[str, Any]], made: Sequence[Any], added: dict[Any, list[Any]]) -> None:
        value = lambda name, kind, content: self.model.createIfcPropertySingleValue(name, None, self.model.create_entity(kind, content))
        groups: dict[tuple[int, bool, float], list[Any]] = defaultdict(list)
        replaced = {}
        for item, place, part in zip(items, places, made):
            groups[place["place_id"], item.guessed, item.radius_m].append(part)
            valves = {name for moved in place["moved_parts"] for name in moved["part_ids"]}
            replaced[place["place_id"]] = ", ".join(ifc_id(name) for name in place["removed_ids"] if name not in valves)
        for (number, guessed, radius), parts in groups.items():
            values = [value("Place", "IfcInteger", int(number)), value("Replaces", "IfcText", replaced[number]), value("Guessed Size", "IfcBoolean", guessed),
                      value("Outer Diameter", "IfcPositiveLengthMeasure", 2 * radius / self.scale)]
            added[self.root("IfcRelDefinesByProperties", RelatedObjects=[], RelatingPropertyDefinition=self.root("IfcPropertySet", OWN_SET, HasProperties=values))] += parts

    # Connections

    def boundary(self, taken: Sequence[str], moved: Mapping[str, np.ndarray]) -> list[tuple[Any, str, str]]:
        """Ports of parts that stay or move with a valve, whose partner is taken out: the port, its part and the partner."""
        names = {part.id(): name for name, part in self.index.items()}
        found = []
        for name in (*taken, *moved):
            for port in ifcopenshell.util.system.get_ports(self.index[name]):
                for relation in (*port.ConnectedTo, *port.ConnectedFrom):
                    other = relation.RelatedPort if relation.RelatingPort == port else relation.RelatingPort
                    owner = ifcopenshell.util.system.get_port_element(other)
                    far = names.get(owner.id()) if owner else None
                    if far is None or far in taken or name in moved and far in moved:
                        continue
                    found.append((other, far, name))
                    if name in moved:
                        found.append((port, name, far))
                        self.model.remove(relation)
        return found

    def ports(self, items: Sequence[Piece], made: Sequence[Any], old: Mapping[str, _Old], source: Sequence[str]) -> dict[tuple[int, int], Any]:
        found = {}
        for n, (item, part) in enumerate(zip(items, made)):
            for k, end in enumerate(item.ends):
                found[n, k] = self.root("IfcDistributionPort", "Port", ObjectPlacement=self.placement(_frame(end, np.subtract(end, item.centre)), old[source[n]].parent), FlowDirection="SOURCEANDSINK")
                if self.old_schema:
                    self.root("IfcRelConnectsPortToElement", RelatingPort=found[n, k], RelatedElement=part)
            if not self.old_schema:
                self.root("IfcRelNests", RelatingObject=part, RelatedObjects=[found[n, k] for k in range(len(item.ends))])
        return found

    def connect(self, items: Sequence[Piece], pairs: Sequence[Any], ports: Mapping[tuple[int, int], Any], boundary: Sequence[tuple[Any, str, str]], moved: Mapping[str, np.ndarray]) -> None:
        for one, two in pairs:
            self.root("IfcRelConnectsPorts", RelatingPort=ports[one], RelatedPort=ports[two])
        free = [end for end in ports if not any(end in pair for pair in pairs)]
        points = np.array([items[n].ends[k] for n, k in free]).reshape(-1, 3)
        choices = []
        for b, (port, far, near) in enumerate(boundary):
            if far not in self.report.elements:  # a part without a shape: only its port says where it is
                if port.ObjectPlacement:
                    apart = np.linalg.norm(points - self.world(port.ObjectPlacement)[:3, 3], axis=1)
                    choices += [(round(float(gap), 6), b, f) for f, gap in enumerate(apart) if gap < JOINED_M]
                continue
            # A valve has moved since its surface was read; seen from the valve, its old neighbour moved along.
            to_old = np.linalg.inv(moved.get(far, np.eye(4)))
            seen = points @ to_old[:3, :3].T + to_old[:3, 3]
            for f, (one, two) in enumerate(zip(*(surface_distance(seen, self.report.elements[name][2], 1.0) for name in (far, near)))) if len(free) else ():
                if one < JOINED_M:
                    choices.append((round(float(one + two), 6), b, f))
            if len(free) and not any(choice[1] == b for choice in choices) and (line := self.report.straights.get(near)):
                # Some programs draw a valve shorter than it is.  The new pipe then has to end where the old one ended.
                ends = np.array([line.start, line.end], dtype=float)
                was = ends[int(surface_distance(ends, self.report.elements[far][2], np.inf).argmin())]
                choices += [(round(float(gap), 6), b, f) for f, gap in enumerate(np.linalg.norm(seen - was, axis=1)) if gap < JOINED_M]
        used_ends, used = set(), set()
        known: dict[tuple[int, int], str] = {}
        for _, b, f in sorted(choices):
            if b not in used and f not in used_ends:
                used.add(b)
                used_ends.add(f)
                self.root("IfcRelConnectsPorts", RelatingPort=boundary[b][0], RelatedPort=ports[free[f]])
                if (flow := OPPOSITE.get(boundary[b][0].FlowDirection)):
                    known[free[f]] = flow
        for b, (_, far, _) in enumerate(boundary):
            if b not in used:
                self.findings.append(Finding("warning", "NOT_JOINED", f"No new pipe ends at {far} in place {self.place}, which was joined before."))
        for end, flow in _flows(items, pairs, known).items():
            ports[end].FlowDirection = flow

    # Moving and taking out

    def move(self, part: Any, matrix: np.ndarray) -> None:
        for item in (part, *ifcopenshell.util.system.get_ports(part)):
            if item.ObjectPlacement:
                self.unused.append(item.ObjectPlacement)
                frame = matrix @ self.world(item.ObjectPlacement)
                parent = part.ObjectPlacement.PlacementRelTo
                item.ObjectPlacement = self.placement(frame, parent)

    def follow(self, name: str, matrix: np.ndarray) -> list[Any]:
        """Remember that the insulation on a part goes with it, when the part moves as one body.  Gives that insulation."""
        self.rides[name] = matrix @ self.rides.get(name, np.eye(4))
        return [self.index[cover] for cover in self.covers.get(name, ())]

    def take_covers(self, covers: Sequence[str]) -> None:
        self.take_out([self.index.pop(cover) for cover in covers], name_dependents=False)  # nobody may ask a removed entity for anything

    def settle_insulation(self) -> None:
        """Move insulation once its part is at its last place, or take it out where it would cut into something new."""
        for name, matrix in self.rides.items():
            for cover in self.covers.pop(name, []):
                mesh = self.report.elements[cover][2] if cover in self.report.elements else None
                if mesh is not None and self.room and self.room.new_cuts(cover, mesh @ matrix[:3, :3].T + matrix[:3, 3], name):
                    self.findings.append(Finding("warning", "NO_ROOM_FOR_INSULATION", f"{self.index[name].is_a()} {ifc_id(name)} was moved and has no insulation at its new place, because it would cut into another part."))
                    self.take_covers([cover])
                else:
                    self.move(self.index[cover], matrix)

    def finish(self) -> list[int]:
        """Update the layers, once per file because they hold thousands of shapes.  Returns the entities that nothing uses any more."""
        old = {item.id(): item for item in self.unused if item is not None and item.is_a("IfcProductDefinitionShape") and not any(user.is_a("IfcProduct") for user in self.model.get_inverse(item))}
        shapes = {shape.id(): shape for item in old.values() for shape in item.Representations}
        gone = {key for key, shape in shapes.items() if all(user.id() in old for user in self.model.get_inverse(shape) if user.is_a("IfcProductRepresentation"))}
        for solid in {solid.id(): solid for key in gone for solid in shapes[key].Items}.values():
            users = self.model.get_inverse(solid)
            coloured = [user for user in users if user.is_a("IfcStyledItem")]
            if all(user.id() in gone for user in users if user not in coloured):
                self.unused += coloured
        for layer in self.model.by_type("IfcPresentationLayerAssignment"):
            before = layer.AssignedItems
            after = [*(item for item in before if item.id() not in gone), *self.drawn.get(layer, ())]
            if not after:
                self.model.remove(layer)
            elif len(after) != len(before) or layer in self.drawn:
                layer.AssignedItems = after
        return _without_users(self.model, self.unused)

    def detach(self, parts: Iterable[Any], new_ports: Iterable[Any]) -> None:
        """Take the old ports, and the properties that are not true any more, from pipes that stay with another length."""
        new = {port.id() for port in new_ports}
        for part in parts:
            for relation in self.model.get_inverse(part):
                self.name_dependents(relation, {part.id()}, f"belongs to {part.GlobalId}, which is shorter now, and was not changed.")
            self.take_out([port for port in ifcopenshell.util.system.get_ports(part) if port.id() not in new])
            for relation in [item for item in part.IsDefinedBy if item.is_a("IfcRelDefinesByProperties")]:
                self.trim(part, relation)

    def trim(self, part: Any, relation: Any, changes: Callable[[Any], bool] = _changes_with_length) -> None:
        """Take the properties that are no longer true out of one property set of a part that was cut or moved."""
        source = relation.RelatingPropertyDefinition
        properties = source.HasProperties if source.is_a("IfcPropertySet") and source.Name != OWN_SET else ()
        stale = [item for item in properties if changes(item)]
        true = [item for item in properties if item not in stale]
        if true and not stale:
            return
        if true and len(relation.RelatedObjects) == 1 and self.model.get_total_inverses(source) == 1:
            source.HasProperties = true
            self.unused += stale
            return
        if true:  # other parts have the same set, and it stays true for them
            copy = self.root("IfcPropertySet", source.Name, Description=source.Description, HasProperties=[ifcopenshell.util.element.copy(self.model, item) for item in true])
            self.root("IfcRelDefinesByProperties", RelatedObjects=[part], RelatingPropertyDefinition=copy)
        self.leave(relation, {part.id()})

    def leave(self, relation: Any, gone: set[int]) -> None:
        """Take parts out of a relation.  A relation that is left without a side is removed with what only it used."""
        dead = False
        for n, value in enumerate(relation):
            if isinstance(value, tuple) and any(isinstance(item, ifcopenshell.entity_instance) and item.id() in gone for item in value):
                left = [item for item in value if item.id() not in gone]
                dead = dead or not left
                if left:
                    relation[n] = left
            elif isinstance(value, ifcopenshell.entity_instance) and value.id() in gone:
                dead = True
        if dead:
            definition = relation.RelatingPropertyDefinition if relation.is_a("IfcRelDefinesByProperties") else None
            self.model.remove(relation)
            self.unused.append(definition)

    def name_dependents(self, relation: Any, gone: set[int], text: str) -> None:
        if any(relation.is_a(kind) for kind in DEPENDS):
            for value in relation:
                for other in _flat(value):
                    if isinstance(other, ifcopenshell.entity_instance) and other.is_a("IfcElement") and other.id() not in gone:
                        self.findings.append(Finding("warning", "PART_LEFT_BEHIND", f"{other.is_a()} {other.GlobalId} {text}"))

    def take_out(self, parts: Sequence[Any], *, name_dependents: bool = True) -> None:
        ports = [port for part in parts if not part.is_a("IfcPort") for port in ifcopenshell.util.system.get_ports(part)]
        gone = {item.id() for item in (*parts, *ports)}
        relations = {}  # each one is changed once, because some hold thousands of parts
        for part in (*parts, *ports):
            for relation in self.model.get_inverse(part):
                if not relation.is_a("IfcRelationship"):
                    continue
                relations[relation.id()] = relation
                if name_dependents:
                    self.name_dependents(relation, gone, f"belonged to the removed part {part.GlobalId} and is left where it was.")
        for relation in relations.values():
            self.leave(relation, gone)
        for part in (*parts, *ports):
            self.unused += part.ObjectPlacement, part.Representation
            self.model.remove(part)


def _change(model: Any, places: Sequence[Mapping[str, Any]], report: Report, building: str, file: str, ducts: Mapping[str, Any] | None, drains: Mapping[str, Any] | None, room: RoomForInsulation | None) -> tuple[list[Finding], list[int]]:
    writer = _Writer(model, report, building, file, room)
    for group in together(places):
        writer.write(group)
    if ducts:
        DuctWriter(writer, ducts, report).write()
        if ducts.get("slides") or ducts.get("trays"):
            SlideWriter(writer, ducts, at_new_heights(report, ducts)[0]).write()
    if drains:
        DrainWriter(writer, drains, report).write()
        if drains.get("slides"):
            DrainSlideWriter(writer, drains, at_new_falls(report, drains)[0]).write()
    writer.settle_insulation()
    unused = writer.finish()
    return sorted(set(writer.findings), key=lambda item: (item.code, item.text)), unused


def write_file(model: Any, places: Sequence[Mapping[str, Any]], report: Report, building: str, file: str = "", ducts: Mapping[str, Any] | None = None, drains: Mapping[str, Any] | None = None) -> list[Finding]:
    """Put the repairs into one opened file.  The findings name what a person has to look at."""
    room = RoomForInsulation(report, {"places": places, "ducts": ducts, "drains": drains}) if report.insulation else None
    findings, unused = _change(model, places, report, building, file, ducts, drains, room)
    _remove(model, unused)
    return findings


class ExportError(ValueError):
    """The export did not start, for a reason that the user can act on."""


def read_results(path: Path) -> dict[str, Any]:
    try:
        results = json.loads(path.read_text(encoding="utf-8"))
        if {"dataset", "building", "places", "summary"} <= results.keys():
            return results
    except FileNotFoundError:
        raise ExportError(f"The results file {path} does not exist. Run the repair first.") from None
    except (ValueError, AttributeError):
        pass
    raise ExportError(f"{path} is not a results file of the clash repair.")


def files_to_write(folder: Path, results: Mapping[str, Any], output: Path) -> dict[str, Path]:
    """The original files, after all checks that need no geometry."""
    if output.is_file():
        raise ExportError(f"{output} is a file. Choose a new or empty folder.")
    if output.exists() and any(output.iterdir()):
        raise ExportError(f"The folder {output} already holds files. Choose a new or empty folder.")
    files, expected = {path.name: path for path in ifc_files(folder)}, results["building"]["files"]
    if any(name not in files or hashlib.sha256(files[name].read_bytes()).hexdigest() != item["sha256"] for name, item in expected.items()):
        raise ExportError(f"The results do not belong to the files in {folder}. Run the repair again.")
    return {name: files[name] for name in expected}


def _files_with(names: set[str], report: Report) -> set[str]:
    """The files in which these parts are drawn.  Two files can hold the same part."""
    return {report.file_of[name] for name in names} | {file for file, copies in report.copies.items() if copies.keys() & names}


def export_building(folder: Path, results: Mapping[str, Any], output: Path, report: Report) -> list[Finding]:
    """Write all files of a building with its repairs.  Files without repairs are copied."""
    files = files_to_write(folder, results, output)
    places: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for group in together([place for place in results["places"] if place["removed_ids"]]):
        name = min(name for place in group for name in place["removed_ids"])
        if report.file_of.get(name) not in files:
            raise ExportError(f"{name}, which place {group[0]['place_id']} changes, is in none of the files.")
        places[report.file_of[name]] += group
    ducts = results.get("ducts")
    with_ducts = _files_with(changed_ids(ducts), report) if ducts else set()
    drains = results.get("drains")
    with_drains = _files_with(changed_ids(drains), report) if drains else set()
    findings = []
    room = RoomForInsulation(report, results) if report.insulation else None
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=f".{output.name}-") as unfinished:  # the output holds all files or none
        for name, path in files.items():
            if name not in places and name not in with_ducts | with_drains:
                shutil.copyfile(path, Path(unfinished) / name)
                continue
            model = ifcopenshell.open(str(path))
            found, unused = _change(model, places.get(name, []), report, results["dataset"], name, ducts if name in with_ducts else None, drains if name in with_drains else None, room)
            findings += found
            model.write(str(Path(unfinished) / name))
            model = ifcopenshell.open(str(Path(unfinished) / name))  # IfcOpenShell removes a thousand times faster from a file that was just opened
            _remove(model, unused)
            model.write(str(Path(unfinished) / name))
        output.mkdir(exist_ok=True)
        for name in files:
            (Path(unfinished) / name).replace(output / name)
    return findings


def write_and_check(folder: Path, results: Mapping[str, Any], output: Path, report: Report, *, web_ifc: Path | None = None, jobs: int = 4) -> dict[str, Any] | None:
    """Write the repaired building, read it again and compare.  The answer is stored beside the folder; without one the files cannot be read."""
    findings = export_building(folder, results, output, report)
    for item in findings:
        print(f"{item.level.upper():8}{item.text}")

    written = read_written(output, report.settings, jobs=jobs)
    if written.stopped:
        print("The written files cannot be read:", *(item.text for item in written.findings if item.level == "stop"))
        return None
    check = read_back(report, results, written, folder, output)
    second = second_program(output, web_ifc, written, new_parts(report, results, written)) if web_ifc else None
    ok = check.ok and not (second and second["differences"])
    answer = {"dataset": results["dataset"], "ok": ok, **asdict(check), "second_program": second, "warnings": [item.text for item in findings],
              "files": {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(output.iterdir())}}
    target = output.parent / f"{output.name}_readback.json"
    target.write_text(json.dumps(answer, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"{check.clashes} clashes read back, {check.expected_clashes} expected; {check.new_parts} new parts, {len(check.wrong)} of them wrong; {len(check.broken)} broken connections, "
          f"{len(check.open_ends)} open ends, {len(check.changed)} other parts changed; {check.moved_ducts} ducts changed or added, {check.duct_clashes} duct clashes read back, {check.expected_duct_clashes} expected; "
          f"{check.moved_drains} drains changed or added, {check.drain_clashes} drain clashes read back, {check.expected_drain_clashes} expected" + (f"; {len(second['files'])} files opened in {second['program']}, {len(second['differences'])} differences" if second else ""))
    print(output if ok else f"The check failed, see {target}")
    return answer


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="the original IFC files, or a single file")
    parser.add_argument("--settings", type=Path, help="JSON file, see config/buildings/")
    parser.add_argument("--results", type=Path, help="by default out/buildings/<name>/results.json")
    parser.add_argument("--output", type=Path, help="new or empty folder; by default out/buildings/<name>/ifc")
    parser.add_argument("--web-ifc", type=Path, help="folder of the npm package web-ifc, to open the files in a second program as well")
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()
    output = args.output or default_output(args.folder, args.settings).parent / "ifc"
    try:
        results = read_results(args.results or default_output(args.folder, args.settings))
        files_to_write(args.folder, results, output)
        if args.web_ifc and (problem := second_program_problem(args.web_ifc)):
            raise ExportError(problem)
        answer = write_and_check(args.folder, results, output, load_building(args.folder, args.settings, jobs=args.jobs), web_ifc=args.web_ifc, jobs=args.jobs)
    except (ExportError, FileNotFoundError) as problem:
        print(problem)
        return 2
    return 0 if answer and answer["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
