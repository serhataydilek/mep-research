"""Write moved ducts and drains into an opened IFC file, with the helpers of the pipe export.

A part that moves in one piece stays the same entity with a new placement.  One that changes its height on
the way is cut: its longest piece stays the entity, the others are new parts, and between them comes one
fitting that holds both bends.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import ifcopenshell
import ifcopenshell.util.placement
import ifcopenshell.util.system
import numpy as np

from .building_repair import Report
from .duct_joints import joint_on
from .pieces import whole_part

UP = np.array([0.0, 0.0, 1.0])
MOST_TURNED = 0.95  # cosine; a part that turns more than this gets a new surface
HEIGHT_WORDS = re.compile("offset|versatz|elevation|invert|höhe über|unterkante|oberkante", re.IGNORECASE)

Note = tuple[str, str, Any]


@dataclass(frozen=True)
class CutPiece:
    axis: tuple[np.ndarray, np.ndarray]
    until_m: float  # ports up to this place on the old part belong to the piece
    notes: tuple[Note, ...]


@dataclass(frozen=True)
class Cut:
    """A straight part that becomes several, in their order."""

    pieces: Sequence[CutPiece]
    bends: Sequence[tuple[str, np.ndarray, np.ndarray]]  # name, middle line, and a direction beside it
    lift: Callable[[int, float], np.ndarray]  # how far a place of the old part moves with a piece


def _shift(vector: np.ndarray) -> np.ndarray:
    matrix = np.eye(4)
    matrix[:3, 3] = vector
    return matrix


def _changes_with_height(item: Any) -> bool:
    value = item.NominalValue if item.is_a("IfcPropertySingleValue") else None
    return value is not None and not isinstance(value.wrappedValue, bool) and bool(HEIGHT_WORDS.search(item.Name))


class PartWriter:
    word, fitting, notes_name = "duct", "IfcDuctFitting", "MEP_Repair"
    sizes: frozenset[str] = frozenset()

    def __init__(self, writer: Any, report: Report, meshes: Mapping[str, Sequence[np.ndarray]], seed: Any) -> None:
        self.writer, self.model, self.report, self.meshes = writer, writer.model, report, meshes
        parts = {whole_part(name) for name in meshes}
        copies = {name: writer.model.by_guid(part) for name, part in report.copies.get(writer.file, {}).items() if name in parts}
        writer.index = {**copies, **writer.index}  # the same part drawn in a second file moves there too
        self.copied = copies.keys()
        self.names = self.here(meshes)
        self.added: dict[Any, list[Any]] = defaultdict(list)
        self.notes: dict[tuple[Note, ...], list[Any]] = defaultdict(list)
        self.types: dict[str, Any] = {}
        self.followed: set[int] = set()  # insulation that moved with its part
        writer.seed = hashlib.sha256(json.dumps([writer.building, f"{self.word}s", *seed, *([writer.file] if copies else [])], sort_keys=True).encode()).hexdigest()
        writer.ids = 0

    def here(self, names: Iterable[str]) -> list[str]:
        """Those parts, and pieces of parts, that are in this file."""
        return [name for name in sorted(names) if name in self.writer.index and (whole_part(name) in self.copied or self.report.file_of.get(name, self.writer.file) == self.writer.file)]

    def finish(self) -> None:
        """What is done once for all changed parts."""
        changed = {self.writer.index[name].id() for name in self.names} | self.followed
        for name in self.names:
            for relation in self.model.get_inverse(self.writer.index[name]):
                self.writer.name_dependents(relation, changed, f"belongs to a {self.word} that was moved, and stays at its old place.")
        make = {"length": "IfcLengthMeasure", "text": "IfcText", "yes": "IfcBoolean", "number": "IfcReal"}
        for values, parts in self.notes.items():
            properties = [self.model.createIfcPropertySingleValue(name, None, self.model.create_entity(make[kind], value / self.writer.scale if kind == "length" else value)) for name, kind, value in values]
            self.added[self.writer.root("IfcRelDefinesByProperties", RelatedObjects=[], RelatingPropertyDefinition=self.writer.root("IfcPropertySet", self.notes_name, HasProperties=properties))] += parts
        for relation, parts in self.added.items():
            side = "RelatedElements" if relation.is_a("IfcRelContainedInSpatialStructure") else "RelatedObjects"
            setattr(relation, side, [*(getattr(relation, side) or ()), *parts])

    # Whole parts

    def move(self, name: str, way: np.ndarray, *notes: Note) -> None:
        part = self.writer.index[name]
        self.writer.move(part, _shift(way))
        self.followed |= {cover.id() for cover in self.writer.follow(name, _shift(way))}
        if way[2]:
            self.untrue(part, _changes_with_height)
        self.note(part, *notes)

    def beside(self, name: str) -> list[str]:
        """What is joined to a part."""
        links = [{link.first, link.second} for link in (*self.report.links, *self.report.uncertain)]
        return sorted({other for pair in links if name in pair for other in pair - {name} if other in self.report.elements})

    def lift(self, part: Any, height_at: Callable[[np.ndarray], np.ndarray], way: np.ndarray = UP) -> bool:
        """Move the points of a surface that belongs to this part alone.  A new surface would mean thousands of new entities."""
        body, shapes = self.writer.body(part), part.Representation
        if len(shapes.Representations) != 1 or len(body.Items) != 1 or not body.Items[0].is_a("IfcFacetedBrep"):
            return False
        users = lambda item, kind: [user for user in self.model.get_inverse(item) if user.is_a(kind)]
        if len(users(shapes, "IfcProduct")) != 1 or len(users(body, "IfcProductRepresentation")) != 1 or users(body, "IfcRepresentationMap") or len(users(body.Items[0], "IfcRepresentation")) != 1:
            return False
        loops = {bound.Bound.id(): bound.Bound for face in body.Items[0].Outer.CfsFaces for bound in face.Bounds}
        points = {point.id(): point for loop in loops.values() for point in loop.Polygon}
        if any(user.id() not in loops for point in points.values() for user in self.model.get_inverse(point)):
            return False
        frame = self.writer.world(part.ObjectPlacement)
        local = np.array([point.Coordinates for point in points.values()], float) * self.writer.scale
        up = np.linalg.inv(frame)[:3, :3] @ way
        moved = (local + height_at(local @ frame[:3, :3].T + frame[:3, 3])[:, None] * up) / self.writer.scale
        for point, place in zip(points.values(), moved.round(6).tolist()):
            point.Coordinates = place
        return True

    def move_port(self, port: Any, lift: Callable[[np.ndarray], np.ndarray]) -> None:
        if port.ObjectPlacement:
            frame = self.writer.world(port.ObjectPlacement)
            self.writer.unused.append(port.ObjectPlacement)
            port.ObjectPlacement = self.writer.placement(_shift(lift(frame[:3, 3])) @ frame, port.ObjectPlacement.PlacementRelTo)

    # Shapes

    def shape(self, name: str, part: Any, old: Any, mesh: np.ndarray, axis: tuple[np.ndarray, np.ndarray] | None) -> None:
        """Give a part its new body: the same profile along a new axis, or the new surface."""
        placement = old.part.ObjectPlacement
        frame = self.writer.world(placement)
        solid = self.along(name, old.part, frame, axis) if axis else None
        items, kind = ([solid], "SweptSolid") if solid else ([self.surface(mesh, frame)], "Brep")
        shape = self.model.createIfcShapeRepresentation(old.context, "Body", kind, items)
        for layer in old.layers:
            self.writer.drawn[layer].append(shape)
        for item in items if old.colours else ():
            self.model.createIfcStyledItem(item, old.colours, None)
        self.writer.unused += part.Representation, part.ObjectPlacement
        part.ObjectPlacement = self.writer.placement(frame, old.parent)
        part.Representation = self.model.createIfcProductDefinitionShape(None, None, [shape])

    def along(self, name: str, part: Any, frame: np.ndarray, axis: tuple[np.ndarray, np.ndarray]) -> Any | None:
        """The profile of a straight part along another piece of its axis, if the part is one plain extrusion."""
        items = self.writer.body(part).Items
        if len(items) != 1 or not items[0].is_a("IfcExtrudedAreaSolid"):
            return None
        solid = items[0]
        local = np.array(ifcopenshell.util.placement.get_axis2placement(solid.Position), float) if solid.Position else np.eye(4)
        direction = np.array(solid.ExtrudedDirection.DirectionRatios, float)
        out = frame[:3, :3] @ local[:3, :3] @ (direction / np.linalg.norm(direction))
        base = (frame @ [*(local[:3, 3] * self.writer.scale), 1.0])[:3]
        start, end = axis if out @ (axis[1] - axis[0]) > 0 else axis[::-1]
        length = float(np.linalg.norm(end - start))
        towards = (end - start) / length
        if out @ towards < 1 - 1e-12:
            return self.turned(solid, local, frame, base - np.array(self.report.straights[name].start), out, start, towards, length) if out @ towards > MOST_TURNED else None
        # the profile may lie beside the axis: only the place along the axis and its height change
        base = base + ((start - base) @ out) * out
        away = axis[0] - np.array(self.report.straights[name].start)
        beside = away - (away @ out) * out
        local = local.copy()
        local[:3, 3] = (np.linalg.inv(frame) @ [*(base + beside), 1.0])[:3]
        return self.model.createIfcExtrudedAreaSolid(solid.SweptArea, self.writer.axes(local, 1 / self.writer.scale), solid.ExtrudedDirection, length / self.writer.scale)

    def turned(self, solid: Any, local: np.ndarray, frame: np.ndarray, away: np.ndarray, out: np.ndarray, start: np.ndarray, towards: np.ndarray, length: float) -> Any:
        """The profile along an axis with another slope.  It turns the short way, as in ``moved_mesh``."""
        middle = out + towards
        turn = np.eye(3) - np.outer(middle, middle) / (1 + out @ towards) + 2 * np.outer(towards, out)
        beside = away - (away @ out) * out
        whole = np.eye(4)
        whole[:3, :3] = turn @ frame[:3, :3] @ local[:3, :3]
        whole[:3, 3] = start + turn @ beside
        return self.model.createIfcExtrudedAreaSolid(solid.SweptArea, self.writer.axes(np.linalg.inv(frame) @ whole, 1 / self.writer.scale), solid.ExtrudedDirection, length / self.writer.scale)

    def surface(self, mesh: np.ndarray, frame: np.ndarray) -> Any:
        """A closed surface from triangles."""
        inverse = np.linalg.inv(frame)
        corners = ((mesh.reshape(-1, 3) @ inverse[:3, :3].T + inverse[:3, 3]) / self.writer.scale).round(4)
        points, index = np.unique(corners, axis=0, return_inverse=True)
        made = [self.model.createIfcCartesianPoint([float(value) for value in point]) for point in points]
        faces = [self.model.createIfcFace([self.model.createIfcFaceOuterBound(self.model.createIfcPolyLoop([made[n] for n in face]), True)])
                 for face in index.reshape(-1, 3).tolist() if len(set(face)) == 3]
        return self.model.createIfcFacetedBrep(self.model.createIfcClosedShell(faces))

    # Parts that are cut

    def cut(self, name: str, cut: Cut) -> None:
        writer, part = self.writer, self.writer.index[name]
        old, longest = writer.old(name), max(range(len(cut.pieces)), key=lambda n: float(np.linalg.norm(np.subtract(*cut.pieces[n].axis))))
        pieces: list[Any] = []
        for n, item in enumerate(cut.pieces):
            piece = part if n == longest else writer.root(part.is_a(), re.sub(r":\d+$", "", part.Name or "") or None, ObjectType=part.ObjectType, ObjectPlacement=part.ObjectPlacement, Representation=part.Representation)
            pieces.append(piece)
            if piece != part:
                self.belongs(piece, old, name, segment=True)
                self.note(piece, ("Replaces", "text", part.GlobalId), *item.notes)
        bends = []
        for label, *_ in cut.bends:
            kind = "IfcFlowFitting" if writer.old_schema else self.fitting
            bend = writer.root(kind, label, ObjectPlacement=part.ObjectPlacement, Representation=part.Representation, **({} if writer.old_schema else {"PredefinedType": "BEND"}))
            self.belongs(bend, old, name, segment=False)
            self.added[self.type_of(label)].append(bend)
            self.note(bend, ("Replaces", "text", part.GlobalId))
            bends.append(bend)
        for n, item in enumerate(cut.pieces):  # the shape of the old part is needed until the last piece is made
            if n != longest:
                self.shape(name, pieces[n], old, self.meshes[name][n], item.axis)
        for n, bend in enumerate(bends):
            self.shape(name, bend, old, self.meshes[name][len(pieces) + n], None)
        self.join(name, part, pieces, bends, cut, old)
        self.shape(name, part, old, self.meshes[name][longest], cut.pieces[longest].axis)
        self.untrue(part, None)
        self.note(part, *cut.pieces[longest].notes)
        made = {**{f"{name}, piece {n}": piece for n, piece in enumerate(pieces)}, **{f"{name}, offset {n}": bend for n, bend in enumerate(bends)}}
        writer.index |= made  # each can move again
        if hasattr(self, "owner_of"):
            self.owner_of |= {item.id(): piece for piece, item in made.items()}

    def type_of(self, name: str) -> Any:
        if name not in self.types:
            self.types[name] = self.writer.root("IfcRelDefinesByType", RelatedObjects=[], RelatingType=self.writer.root(f"{self.fitting}Type", name, PredefinedType="BEND"))
        return self.types[name]

    def belongs(self, piece: Any, old: Any, name: str, *, segment: bool) -> None:
        """A new piece takes over the storey, system and true properties of the duct that it comes from."""
        for relation in old.shared:
            if segment or not (relation.is_a("IfcRelDefinesByType")):
                self.added[relation].append(piece)
        for item in self.writer.copied_properties(old.part, self.writer.system_properties | self.sizes):
            self.added[self.writer.root("IfcRelDefinesByProperties", RelatedObjects=[], RelatingPropertyDefinition=item)].append(piece)

    def join(self, name: str, part: Any, pieces: Sequence[Any], bends: Sequence[Any], cut: Cut, old: Any) -> None:
        """Hand the old ports to the piece at their place, and connect the pieces with new ports."""
        writer, ports = self.writer, ifcopenshell.util.system.get_ports(part)
        if not ports:
            return
        owner_of = {id_: other for other, item in writer.index.items() for id_ in [item.id()]} if not hasattr(self, "owner_of") else self.owner_of
        self.owner_of = owner_of
        line = self.report.straights[name]
        start, along = np.array(line.start), np.subtract(line.end, line.start)
        length = float(np.linalg.norm(along))
        places: dict[Any, float] = {}
        for port in ports:
            far = ifcopenshell.util.system.get_connected_port(port)
            other = owner_of.get(ifcopenshell.util.system.get_port_element(far).id()) if far else None
            if port.ObjectPlacement:
                places[port] = float((writer.world(port.ObjectPlacement)[:3, 3] - start) @ along / length)
            elif other in self.report.elements:
                places[port] = sum(joint_on(self.report, name, other)) / 2
        for port in (port for port in ports if port not in places):  # an open end: the end where nothing else is
            places[port] = 0.0 if all(place > 0.05 for place in places.values()) else length
        forward = {port.FlowDirection == ("SINK" if place < length / 2 else "SOURCE") for port, place in places.items()
                   if port.FlowDirection in ("SINK", "SOURCE") and min(place, length - place) < 0.05}
        for port, place in places.items():
            n = next((n for n, item in enumerate(cut.pieces) if place <= item.until_m), len(pieces) - 1)
            self.move_port(port, lambda _: cut.lift(n, place))
            if pieces[n] != part:
                self.hand_over(port, part, pieces[n])
        for n, (bend, (_, points, side)) in enumerate(zip(bends, cut.bends)):
            for before, after, point, axis in ((pieces[n], bend, points[0], cut.pieces[n].axis), (bend, pieces[n + 1], points[-1], cut.pieces[n + 1].axis)):
                onward = (axis[1] - axis[0]) / np.linalg.norm(axis[1] - axis[0])
                pair = []
                for owner, sign, flow in ((before, 1, "SOURCE"), (after, -1, "SINK")):
                    flow = "SOURCEANDSINK" if len(forward) != 1 else flow if forward == {True} else {"SOURCE": "SINK", "SINK": "SOURCE"}[flow]
                    frame = np.eye(4)
                    frame[:3, 2], frame[:3, 0] = sign * onward, side - (side @ onward) * onward
                    frame[:3, 0] /= np.linalg.norm(frame[:3, 0])
                    frame[:3, 1], frame[:3, 3] = np.cross(frame[:3, 2], frame[:3, 0]), point
                    port = writer.root("IfcDistributionPort", "Port", ObjectPlacement=writer.placement(frame, old.parent), FlowDirection=flow)
                    self.own(port, owner)
                    pair.append(port)
                writer.root("IfcRelConnectsPorts", RelatingPort=pair[0], RelatedPort=pair[1])

    def own(self, port: Any, part: Any) -> None:
        if self.writer.old_schema:
            self.writer.root("IfcRelConnectsPortToElement", RelatingPort=port, RelatedElement=part)
        elif nests := [relation for relation in part.IsNestedBy if any(item.is_a("IfcPort") for item in relation.RelatedObjects)]:
            nests[0].RelatedObjects = [*nests[0].RelatedObjects, port]
        else:
            self.writer.root("IfcRelNests", RelatingObject=part, RelatedObjects=[port])

    def hand_over(self, port: Any, part: Any, piece: Any) -> None:
        for relation in self.model.get_inverse(port):
            if relation.is_a("IfcRelConnectsPortToElement"):
                relation.RelatedElement = piece
            elif relation.is_a("IfcRelNests") and relation.RelatingObject == part:
                if left := [item for item in relation.RelatedObjects if item != port]:
                    relation.RelatedObjects = left
                else:
                    self.model.remove(relation)
                self.own(port, piece)

    # Properties

    def untrue(self, part: Any, stale: Any) -> None:
        for relation in [item for item in part.IsDefinedBy if item.is_a("IfcRelDefinesByProperties")]:
            self.writer.trim(part, relation, *([stale] if stale else []))

    def note(self, part: Any, *values: tuple[str, str, Any]) -> None:
        if values:
            self.notes[values].append(part)
