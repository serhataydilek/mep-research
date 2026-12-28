"""Write moved ducts into an opened IFC file, with the helpers of the pipe export.

A duct that moves in one piece stays the same entity with a new placement.  An upright or flexible one gets
a new shape.  A duct that changes its height is cut: its longest stretch stays the entity, the others are new
ducts, and between them comes one fitting that holds both bends.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import ifcopenshell
import ifcopenshell.util.placement
import ifcopenshell.util.system
import numpy as np

from .building_repair import Report, ifc_id
from .duct_moves import follow, followers, hose_lift, moves_from, offset_line
from .duct_joints import heights_on, joint_on
from .duct_runs import Moves, Stretch, hose_ends, read_runs
from .ifc_network import Straight

UP = np.array([0.0, 0.0, 1.0])
HEIGHT_WORDS = re.compile("offset|versatz|elevation|invert|höhe über|unterkante|oberkante", re.IGNORECASE)
DUCT_SIZES = frozenset({"Reference", "Size", "Overall Size", "Free Size", "Width", "Height", "Diameter", "Hydraulic Diameter", "Equivalent Diameter", "Roughness"})


def _shift(vector: np.ndarray) -> np.ndarray:
    matrix = np.eye(4)
    matrix[:3, 3] = vector
    return matrix


def _changes_with_height(item: Any) -> bool:
    value = item.NominalValue if item.is_a("IfcPropertySingleValue") else None
    return value is not None and not isinstance(value.wrappedValue, bool) and bool(HEIGHT_WORDS.search(item.Name))


class DuctWriter:
    def __init__(self, writer: Any, ducts: Mapping[str, Any], report: Report) -> None:
        self.writer, self.model, self.report = writer, writer.model, report
        self.moves: Moves = moves_from(ducts)
        runs = read_runs(report)
        self.meshes, self.followers = follow(report, runs, self.moves), followers(report, runs, self.moves)
        self.first_of_hose = {name: min(end.at for run in runs for end in run.ends if end.part == name) for name, (kind, *_) in self.followers.items() if kind == "flexible"}
        self.names = [name for name in sorted(self.meshes) if report.file_of.get(name, writer.file) == writer.file]
        self.added: dict[Any, list[Any]] = defaultdict(list)
        self.notes: dict[tuple[tuple[str, str, Any], ...], list[Any]] = defaultdict(list)
        self.types: dict[str, Any] = {}
        writer.seed = hashlib.sha256(json.dumps([writer.building, "ducts", ducts["moved"], ducts["offsets"]], sort_keys=True).encode()).hexdigest()
        writer.ids = 0

    def write(self) -> None:
        for name in self.names:
            self.writer.owner = self.writer.index[name].OwnerHistory
            if name in self.followers:
                self.adjust(name, *self.followers[name])
            elif len(self.moves.stretches[name]) == 1:
                self.move(name, self.moves.stretches[name][0].height_m)
            else:
                self.cut(name)
        changed = {self.writer.index[name].id() for name in self.names}
        for name in self.names:
            for relation in self.model.get_inverse(self.writer.index[name]):
                self.writer.name_dependents(relation, changed, "belongs to a duct that was moved, and stays at its old place.")
        make = {"length": "IfcLengthMeasure", "text": "IfcText", "yes": "IfcBoolean"}
        for values, parts in self.notes.items():
            properties = [self.model.createIfcPropertySingleValue(name, None, self.model.create_entity(make[kind], value / self.writer.scale if kind == "length" else value)) for name, kind, value in values]
            self.added[self.writer.root("IfcRelDefinesByProperties", RelatedObjects=[], RelatingPropertyDefinition=self.writer.root("IfcPropertySet", "MEP_Repair", HasProperties=properties))] += parts
        for relation, parts in self.added.items():
            side = "RelatedElements" if relation.is_a("IfcRelContainedInSpatialStructure") else "RelatedObjects"
            setattr(relation, side, [*(getattr(relation, side) or ()), *parts])

    # Whole parts

    def move(self, name: str, height: float) -> None:
        part = self.writer.index[name]
        self.writer.move(part, _shift(height * UP))
        self.untrue(part, _changes_with_height)
        self.note(part, ("Moved Up", "length", height))

    def adjust(self, name: str, kind: str, first: float, second: float) -> None:
        """An upright duct with new ends, or a flexible one with a new shape."""
        part, mesh = self.writer.index[name], self.report.elements[name][2]
        old = self.writer.old(name)
        if kind == "upright":
            joints = [heights_on(self.report, name, other) for other in self.beside(name)]
            bottom, top = float(mesh[..., 2].min()), float(mesh[..., 2].max())

            def height_at(point: np.ndarray) -> float:
                """A port on the side of the duct stays where it is."""
                side = min(joints, key=lambda joint: max(joint[1] - point[2], point[2] - joint[2]), default=("top" if top - point[2] < point[2] - bottom else "bottom", 0, 0))[0]
                return {"top": second, "bottom": first, "side": 0.0}[side]

            line = self.report.straights[name]
            low, high = sorted((np.array(line.start), np.array(line.end)), key=lambda point: point[2])
            axis = low + first * UP, high + second * UP
            self.note(part, ("Lower End Moved Up", "length", first), ("Upper End Moved Up", "length", second))
        else:
            one, two = hose_ends(self.report, name, self.first_of_hose[name])
            height_at = lambda point: first if np.linalg.norm(point - one) < np.linalg.norm(point - two) else second
            axis = None
            self.note(part, ("Redrawn", "yes", True))
        for port in ifcopenshell.util.system.get_ports(part):
            self.move_port(port, height_at)
        if kind == "upright" or not self.lift(part, lambda points: hose_lift(points, (one, two), first, second)):
            self.shape(name, part, old, self.meshes[name][0], axis)
        self.untrue(part, None)

    def beside(self, name: str) -> list[str]:
        """What is joined to a part."""
        links = [{link.first, link.second} for link in (*self.report.links, *self.report.uncertain)]
        return sorted({other for pair in links if name in pair for other in pair - {name} if other in self.report.elements})

    def lift(self, part: Any, height_at: Callable[[np.ndarray], np.ndarray]) -> bool:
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
        up = np.linalg.inv(frame)[:3, :3] @ UP
        moved = (local + height_at(local @ frame[:3, :3].T + frame[:3, 3])[:, None] * up) / self.writer.scale
        for point, place in zip(points.values(), moved.round(6).tolist()):
            point.Coordinates = place
        return True

    def move_port(self, port: Any, height_at: Any) -> None:
        if port.ObjectPlacement:
            frame = self.writer.world(port.ObjectPlacement)
            self.writer.unused.append(port.ObjectPlacement)
            port.ObjectPlacement = self.writer.placement(_shift(height_at(frame[:3, 3]) * UP) @ frame, port.ObjectPlacement.PlacementRelTo)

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
        if out @ (end - start) < (1 - 1e-6) * length:
            return None
        # the profile may lie beside the axis: only the place along the axis and its height change
        base = base + ((start - base) @ out) * out
        away = axis[0] - np.array(self.report.straights[name].start)
        beside = away - (away @ out) * out
        local = local.copy()
        local[:3, 3] = (np.linalg.inv(frame) @ [*(base + beside), 1.0])[:3]
        return self.model.createIfcExtrudedAreaSolid(solid.SweptArea, self.writer.axes(local, 1 / self.writer.scale), solid.ExtrudedDirection, length / self.writer.scale)

    def surface(self, mesh: np.ndarray, frame: np.ndarray) -> Any:
        """A closed surface from triangles."""
        inverse = np.linalg.inv(frame)
        corners = ((mesh.reshape(-1, 3) @ inverse[:3, :3].T + inverse[:3, 3]) / self.writer.scale).round(4)
        points, index = np.unique(corners, axis=0, return_inverse=True)
        made = [self.model.createIfcCartesianPoint([float(value) for value in point]) for point in points]
        faces = [self.model.createIfcFace([self.model.createIfcFaceOuterBound(self.model.createIfcPolyLoop([made[n] for n in face]), True)])
                 for face in index.reshape(-1, 3).tolist() if len(set(face)) == 3]
        return self.model.createIfcFacetedBrep(self.model.createIfcClosedShell(faces))

    # Ducts that are cut

    def cut(self, name: str) -> None:
        writer, part, line = self.writer, self.writer.index[name], self.report.straights[name]
        stretches = self.moves.stretches[name]
        offsets = sorted((offset for offset in self.moves.offsets if offset.part == name), key=lambda offset: offset.start_m)
        old, along = writer.old(name), np.subtract(line.end, line.start) / np.linalg.norm(np.subtract(line.end, line.start))
        starts = [stretches[0].start_m, *(offset.start_m + offset.length_m for offset in offsets)]
        ends = [*(offset.start_m for offset in offsets), stretches[-1].end_m]
        longest = max(range(len(stretches)), key=lambda n: ends[n] - starts[n])
        pieces: list[Any] = []
        for n, stretch in enumerate(stretches):
            piece = part if n == longest else writer.root(part.is_a(), re.sub(r":\d+$", "", part.Name or "") or None, ObjectType=part.ObjectType, ObjectPlacement=part.ObjectPlacement, Representation=part.Representation)
            pieces.append(piece)
            if piece != part:
                self.belongs(piece, old, name, segment=True)
                self.note(piece, ("Replaces", "text", ifc_id(name)), ("Moved Up", "length", stretch.height_m))
        bends = []
        for offset in offsets:
            kind = "IfcFlowFitting" if writer.old_schema else "IfcDuctFitting"
            bend = writer.root(kind, self.offset_name(line, offset), ObjectPlacement=part.ObjectPlacement, Representation=part.Representation, **({} if writer.old_schema else {"PredefinedType": "BEND"}))
            self.belongs(bend, old, name, segment=False)
            self.added[self.type_of(self.offset_name(line, offset))].append(bend)
            self.note(bend, ("Replaces", "text", ifc_id(name)))
            bends.append(bend)
        for n, stretch in enumerate(stretches):  # the shape of the old part is needed until the last piece is made
            axis = tuple(np.array(line.start) + place * along + stretch.height_m * UP for place in (starts[n], ends[n]))
            if n != longest:
                self.shape(name, pieces[n], old, self.meshes[name][n], axis)
        for n, bend in enumerate(bends):
            self.shape(name, bend, old, self.meshes[name][len(stretches) + n], None)
        self.join(name, part, pieces, bends, stretches, [offset_line(line, offset) for offset in offsets], old)
        stretch = stretches[longest]
        self.shape(name, part, old, self.meshes[name][longest], tuple(np.array(line.start) + place * along + stretch.height_m * UP for place in (starts[longest], ends[longest])))
        self.untrue(part, None)
        self.note(part, ("Moved Up", "length", stretch.height_m))

    @staticmethod
    def offset_name(line: Straight, offset: Any) -> str:
        size = f"{1000 * line.width_m:.0f} mm" if line.shape == "round" else f"{1000 * line.width_m:.0f} x {1000 * line.height_m:.0f} mm"
        return f"Offset with two bends, {size}, {1000 * abs(offset.to_m - offset.from_m):.0f} mm high"

    def type_of(self, name: str) -> Any:
        if name not in self.types:
            self.types[name] = self.writer.root("IfcRelDefinesByType", RelatedObjects=[], RelatingType=self.writer.root("IfcDuctFittingType", name, PredefinedType="BEND"))
        return self.types[name]

    def belongs(self, piece: Any, old: Any, name: str, *, segment: bool) -> None:
        """A new piece takes over the storey, system and true properties of the duct that it comes from."""
        for relation in old.shared:
            if segment or not (relation.is_a("IfcRelDefinesByType")):
                self.added[relation].append(piece)
        for item in self.writer.copied_properties(old.part, self.writer.system_properties | DUCT_SIZES):
            self.added[self.writer.root("IfcRelDefinesByProperties", RelatedObjects=[], RelatingPropertyDefinition=item)].append(piece)

    def join(self, name: str, part: Any, pieces: Sequence[Any], bends: Sequence[Any], stretches: Sequence[Stretch], lines: Sequence[np.ndarray], old: Any) -> None:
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
            n = next((n for n, stretch in enumerate(stretches) if place <= stretch.end_m), len(stretches) - 1)
            self.move_port(port, lambda _: stretches[n].height_m)
            if pieces[n] != part:
                self.hand_over(port, part, pieces[n])
        for n, (bend, points) in enumerate(zip(bends, lines)):
            for before, after, point in ((pieces[n], bend, points[0]), (bend, pieces[n + 1], points[-1])):
                pair = []
                for owner, sign, flow in ((before, 1, "SOURCE"), (after, -1, "SINK")):
                    flow = "SOURCEANDSINK" if len(forward) != 1 else flow if forward == {True} else {"SOURCE": "SINK", "SINK": "SOURCE"}[flow]
                    frame = np.eye(4)
                    frame[:3, 2], frame[:3, 0] = sign * along / length, UP
                    frame[:3, 1], frame[:3, 3] = np.cross(frame[:3, 2], UP), point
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
        self.notes[values].append(part)
