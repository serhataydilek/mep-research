import hashlib
import math
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import ifcopenshell
import ifcopenshell.guid
import ifcopenshell.util.element
import ifcopenshell.util.system
import ifcopenshell.validate
import numpy as np

from src.building_repair import Report, Settings, _meshes, _separate_ids, load_building, read_insulation
from src.ifc_export import ExportError, _Writer, export_building, joints, pieces, write_file
from src.mesh_detours import mesh_contacts
from src.ifc_network import port_links, read_straight


def fitting(kind, centre, *ends, radius=0.05):
    return {"kind": kind, "position_m": list(centre), "ends_m": [list(end) for end in ends], "radius_m": radius, "body_radius_m": radius + 0.01, "derived_size": False}


def place(new, fittings=(), kept=(), radius=0.05):
    line = lambda points: {"radius_m": radius, "points_m": [list(point) for point in points]}
    return {"place_id": 0, "status": "CLEARED", "new_pipes": [line(points) for points in new], "kept_pipes": [line(points) for points in kept], "fittings": list(fittings),
            "moved_parts": [], "removed_ids": []}


U_SHAPE = place([[(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)]],
                [fitting("elbow", (1, 0, 0), (0.9, 0, 0), (1, 0.1, 0)), fitting("elbow", (1, 1, 0), (1, 0.9, 0), (0.9, 1, 0))], [[(-1, 0, 0), (0, 0, 0)]])
TEE = place([[(0, 0, 0), (2, 0, 0)], [(1, 1, 0), (1, 0, 0)]], [fitting("tee", (1, 0, 0), (0.9, 0, 0), (1.1, 0, 0), (1, 0.1, 0))])


class PieceTests(unittest.TestCase):
    def test_straight_pieces_stop_at_the_fittings(self) -> None:
        pipes = [item for item in pieces(U_SHAPE) if item.kind == "pipe" and not item.kept]
        self.assertEqual([round(float(np.linalg.norm(np.subtract(*item.ends))), 6) for item in pipes], [0.9, 0.8, 0.9])
        self.assertEqual([item.kind for item in pieces(U_SHAPE) if item.kept], ["pipe"])

    def test_point_that_does_not_turn_the_pipe_does_not_cut_it(self) -> None:
        ends = lambda *points: [item.ends for item in pieces(place([points]))]
        self.assertEqual(ends((0, 0, 0), (0.035, 0.0001, 0), (0.3, 0.0001, 0)), [((0.0, 0.0, 0.0), (0.3, 0.0001, 0.0))])
        self.assertEqual(len(ends((0, 0, 0), (2, 0, 0), (4, 0.03, 0))), 2)  # one straight pipe would be 1.5 cm off

    def test_reducer_takes_its_length_from_the_pipe(self) -> None:
        items = pieces(place([[(0, 0, 0), (1, 0, 0)]], [fitting("reducer", (0.05, 0, 0), (0, 0, 0), (0.1, 0, 0))]))
        self.assertEqual([(item.kind, item.ends) for item in items], [("pipe", ((0.1, 0.0, 0.0), (1.0, 0.0, 0.0))), ("reducer", ((0.0, 0.0, 0.0), (0.1, 0.0, 0.0)))])

    def test_pipe_stops_at_a_moved_valve(self) -> None:
        item = place([[(0, 0, 0), (1, 0, 0)]])
        item["moved_parts"] = [{"start_m": [0.4, 0, 0], "end_m": [0.6, 0, 0]}]
        self.assertEqual([piece.ends for piece in pieces(item)], [((0.0, 0.0, 0.0), (0.4, 0.0, 0.0)), ((0.6, 0.0, 0.0), (1.0, 0.0, 0.0))])

    def test_tee_cuts_the_run_in_two(self) -> None:
        items = pieces(TEE)
        self.assertEqual([item.kind for item in items], ["pipe", "pipe", "pipe", "tee"])
        self.assertEqual({joint for pair in joints(items) for joint in pair if joint[0] == 3}, {(3, 0), (3, 1), (3, 2)})

    def test_every_inner_end_is_joined_once(self) -> None:
        for name, item, open_ends in (("u", U_SHAPE, {(-1, 0, 0), (0, 1, 0)}), ("tee", TEE, {(0, 0, 0), (2, 0, 0), (1, 1, 0)})):
            with self.subTest(name):
                items = pieces(item)
                joined = [end for pair in joints(items) for end in pair]
                self.assertEqual(len(joined), len(set(joined)))
                self.assertEqual({end for n, piece in enumerate(items) for k, end in enumerate(piece.ends) if (n, k) not in joined}, open_ends)


class Model:
    """Pipes of a small building in millimetres, on a storey that is moved and turned."""

    def __init__(self, schema: str, ports: bool = True) -> None:
        self.file = ifcopenshell.file(schema=schema)
        f, self.ports, self.schema, self.port_of = self.file, ports, schema, {}
        person = f.createIfcPersonAndOrganization(f.createIfcPerson(None, "Doe"), f.createIfcOrganization(None, "Office"))
        self.owner = f.createIfcOwnerHistory(person, f.createIfcApplication(person.TheOrganization, "1", "Test", "Test"), None, "ADDED", None, None, None, 0)
        units = [f.createIfcSIUnit(None, "LENGTHUNIT", "MILLI", "METRE"), f.createIfcSIUnit(None, "PLANEANGLEUNIT", None, "RADIAN")]
        degree = f.createIfcConversionBasedUnit(f.createIfcDimensionalExponents(0, 0, 0, 0, 0, 0, 0), "PLANEANGLEUNIT", "DEGREE",
                                                f.createIfcMeasureWithUnit(f.create_entity("IfcPlaneAngleMeasure", math.pi / 180), units[1]))
        self.context = f.createIfcGeometricRepresentationContext(None, "Model", 3, 1e-5, self.axes((0, 0, 0)))
        self.project = f.createIfcProject(self.guid(), self.owner, "Project", RepresentationContexts=[self.context], UnitsInContext=f.createIfcUnitAssignment([units[0], degree]))
        turn = math.radians(30)
        self.world = np.array([[math.cos(turn), -math.sin(turn), 0, 10], [math.sin(turn), math.cos(turn), 0, 5], [0, 0, 1, 3], [0, 0, 0, 1]])
        self.floor = f.createIfcLocalPlacement(None, self.axes((10000, 5000, 3000), (0, 0, 1), (math.cos(turn), math.sin(turn), 0)))
        self.storey = f.create_entity("IfcBuildingStorey", self.guid(), self.owner, "Level 1", ObjectPlacement=self.floor, CompositionType="ELEMENT")
        building = f.create_entity("IfcBuilding", self.guid(), self.owner, "Building", CompositionType="ELEMENT")
        f.createIfcRelAggregates(self.guid(), self.owner, None, None, self.project, [building])
        f.createIfcRelAggregates(self.guid(), self.owner, None, None, building, [self.storey])
        self.type = f.create_entity("IfcPipeSegmentType", self.guid(), self.owner, "Cold Water", PredefinedType="RIGIDSEGMENT")
        self.system = f.create_entity("IfcSystem", self.guid(), self.owner, "Cold Water 1")
        self.pipes, self.parts = [], []

    guid = staticmethod(ifcopenshell.guid.new)

    def axes(self, point, z=(0, 0, 1), x=(1, 0, 0)):
        f = self.file
        return f.createIfcAxis2Placement3D(f.createIfcCartesianPoint([float(v) for v in point]), f.createIfcDirection([float(v) for v in z]), f.createIfcDirection([float(v) for v in x]))

    def add(self, kind, name, start, end, radius=0.05):
        """A round part between two points of the storey, in metres."""
        f, start, end = self.file, np.array(start, float), np.array(end, float)
        length = np.linalg.norm(end - start)
        along = (end - start) / length
        side = np.eye(3)[np.argmin(np.abs(along))]
        place = f.createIfcLocalPlacement(self.floor, self.axes(start * 1000, along, np.cross(along, side)))
        solid = f.createIfcExtrudedAreaSolid(f.createIfcCircleProfileDef("AREA", None, f.createIfcAxis2Placement2D(f.createIfcCartesianPoint((0.0, 0.0))), radius * 1000), self.axes((0, 0, 0)), f.createIfcDirection((0.0, 0.0, 1.0)), length * 1000)
        body = f.createIfcShapeRepresentation(self.context, "Body", "SweptSolid", [solid])
        part = f.create_entity(kind, self.guid(), self.owner, f"{name}:{len(self.parts)}", ObjectPlacement=place, Representation=f.createIfcProductDefinitionShape(None, None, [body]))
        self.parts.append(part)
        if self.ports and "Beam" not in kind and "Covering" not in kind:
            made = [f.create_entity("IfcDistributionPort", self.guid(), self.owner, "Port", ObjectPlacement=f.createIfcLocalPlacement(self.floor, self.axes(end_ * 1000)), FlowDirection="SOURCEANDSINK") for end_ in (start, end)]
            if self.schema == "IFC2X3":
                for port in made:
                    f.createIfcRelConnectsPortToElement(self.guid(), self.owner, None, None, port, part)
            else:
                f.createIfcRelNests(self.guid(), self.owner, None, None, part, made)
            self.port_of[part.id()] = made
        return part

    def pipe(self, start, end, radius=0.05):
        part = self.add("IfcFlowSegment" if self.schema == "IFC2X3" else "IfcPipeSegment", "Pipe Types:Cold Water", start, end, radius)
        values = {"Length": 4000.0, "System Name": "Cold Water 1", "Start Offset": 12.0}
        f = self.file
        properties = [f.createIfcPropertySingleValue(name, None, f.create_entity("IfcLabel" if isinstance(value, str) else "IfcReal", value)) for name, value in values.items()]
        f.createIfcRelDefinesByProperties(self.guid(), self.owner, None, None, [part], f.createIfcPropertySet(self.guid(), self.owner, "Mechanical", None, properties))
        self.pipes.append(part)
        return part

    def colour(self, part) -> None:
        f = self.file
        shade = f.createIfcSurfaceStyleRendering(f.createIfcColourRgb(None, 0.1, 0.2, 0.9), 0.0, None, None, None, None, None, None, "FLAT")
        style = f.createIfcSurfaceStyle("Blue", "BOTH", [shade])
        f.createIfcStyledItem(part.Representation.Representations[0].Items[0], [f.createIfcPresentationStyleAssignment([style])], None)

    def join(self, one, two) -> None:
        """Connect the second port of one part with the first port of the other."""
        if self.ports:
            self.file.createIfcRelConnectsPorts(self.guid(), self.owner, None, None, self.port_of[one.id()][1], self.port_of[two.id()][0])

    def close(self) -> None:
        f = self.file
        f.createIfcRelContainedInSpatialStructure(self.guid(), self.owner, None, None, self.parts, self.storey)
        if self.pipes:
            f.createIfcRelDefinesByType(self.guid(), self.owner, None, None, self.pipes, self.type)
            f.createIfcRelAssignsToGroup(self.guid(), self.owner, None, None, self.pipes, None, self.system)

    def at(self, point) -> list[float]:
        return [float(v) for v in (self.world @ [*point, 1.0])[:3]]

    def report(self) -> Report:
        _separate_ids(self.file)
        elements = _meshes(self.file, "", None)
        straights = {name: piece for name, (_, _, mesh) in elements.items() if (piece := read_straight(self.file.by_guid(name.split("#")[0]), mesh, 0.001)[0])}
        return Report(Settings(name="test"), elements=elements, straights=straights, links=port_links(self.file), insulation=read_insulation(self.file),
                      services={name: (element[0], "cold water", "") for name, element in elements.items() if self.file.by_guid(name.split("#")[0]).is_a("IfcDistributionElement")}, file_of={name: "" for name in elements})


def bounds(mesh):
    return mesh.min(axis=(0, 1)), mesh.max(axis=(0, 1))


def errors(model) -> set[str]:
    log = ifcopenshell.validate.json_logger()
    ifcopenshell.validate.validate(model, log, express_rules=True)
    return {str(item.get("message", item))[:200] for item in log.statements if item.get("level", "error") == "error"}


class WriteTests(unittest.TestCase):
    """A straight pipe between two others is led around an obstacle: up, over and down."""

    schemas = ("IFC2X3", "IFC4")

    def building(self, schema="IFC4", ports=True):
        model = Model(schema, ports)
        parts = [model.pipe((0, 0, 0), (1, 0, 0)), model.pipe((1, 0, 0), (5, 0, 0)), model.pipe((5, 0, 0), (6, 0, 0))]
        model.join(parts[0], parts[1])
        model.join(parts[1], parts[2])
        at, line = model.at, [(2, 0, 0), (2, 0, 1), (4, 0, 1), (4, 0, 0)]
        corners = [((1.9, 0, 0), (2, 0, 0), (2, 0, 0.1)), ((2, 0, 0.9), (2, 0, 1), (2.1, 0, 1)), ((3.9, 0, 1), (4, 0, 1), (4, 0, 0.9)), ((4, 0, 0.1), (4, 0, 0), (4.1, 0, 0))]
        item = place([[at(p) for p in ((1.5, 0, 0), *line, (4.3, 0, 0))]], [fitting("elbow", at(c), at(a), at(b)) for a, c, b in corners], [[at((1, 0, 0)), at((1.5, 0, 0))], [at((4.3, 0, 0)), at((5, 0, 0))]])
        item["removed_ids"] = [parts[1].GlobalId]
        return model, parts, item

    def write(self, model, item):
        model.close()
        report = model.report()
        self.findings = write_file(model.file, [item], report, "test")
        return _meshes(model.file, "", None)

    def test_new_parts_are_where_the_result_says(self) -> None:
        for schema in self.schemas:
            with self.subTest(schema):
                model, _, item = self.building(schema)
                meshes = self.write(model, item)
                self.assertEqual(len(meshes), 2 + 5 + 4 + 2)
                turned = {name: np.round((mesh.reshape(-1, 3) - model.world[:3, 3]) @ model.world[:3, :3], 4) for name, (_, _, mesh) in meshes.items()}
                over = [mesh for mesh in turned.values() if np.allclose(mesh.min(axis=0), (2.1, -0.05, 0.95), atol=1e-3) and np.allclose(mesh.max(axis=0), (3.9, 0.05, 1.05), atol=1e-3)]
                self.assertEqual(len(over), 1)

    def test_fittings_have_the_checked_width(self) -> None:
        model, _, item = self.building()
        item["fittings"].append(fitting("tee", model.at((3, 0, 1)), model.at((2.9, 0, 1)), model.at((3.1, 0, 1)), model.at((3, 0, 1.1))))
        meshes = self.write(model, item)
        shapes = {name: (mesh.reshape(-1, 3) - model.world[:3, 3]) @ model.world[:3, :3] for name, (kind, _, mesh) in meshes.items() if kind == "IfcPipeFitting"}
        self.assertEqual(len(shapes), 5)
        self.assertTrue(all(abs(np.ptp(mesh[:, 1]) - 0.12) < 0.002 for mesh in shapes.values()))
        elbow = next(mesh for mesh in shapes.values() if np.allclose(mesh.min(axis=0), (1.9, -0.06, -0.06), atol=2e-3))
        self.assertTrue(np.allclose(elbow.max(axis=0), (2.06, 0.06, 0.1), atol=2e-3))

    def test_new_part_keeps_type_storey_and_system(self) -> None:
        for schema in self.schemas:
            with self.subTest(schema):
                model, parts, item = self.building(schema)
                self.write(model, item)
                old = {part.id() for part in parts}
                new = [part for part in model.file.by_type("IfcDistributionFlowElement") if part.id() not in old]
                self.assertEqual(len(new), 10)
                for part in new:
                    self.assertEqual(ifcopenshell.util.element.get_container(part), model.storey)
                    self.assertEqual(ifcopenshell.util.system.get_element_systems(part), [model.system])
                    self.assertEqual(part.OwnerHistory, model.owner)
                    if "Segment" in part.is_a():
                        self.assertEqual(ifcopenshell.util.element.get_type(part), model.type)

    def test_longest_kept_piece_keeps_its_global_id(self) -> None:
        model, parts, item = self.building()
        name = parts[1].GlobalId
        _, _, mesh = self.write(model, item)[name]
        x = (mesh.reshape(-1, 3) - model.world[:3, 3]) @ model.world[:3, 0]
        self.assertTrue(np.allclose((x.min(), x.max()), (4.3, 5.0), atol=1e-3))

    def test_ports_join_new_and_old_parts(self) -> None:
        for schema in self.schemas:
            for placed in (True, False):
                with self.subTest(schema, placed=placed):
                    model, parts, item = self.building(schema)
                    if not placed:
                        for port in model.file.by_type("IfcDistributionPort"):
                            port.ObjectPlacement = None
                    self.write(model, item)
                    links = {frozenset((link.first, link.second)) for link in port_links(model.file)}
                    self.assertEqual(len(links), 12)
                    ends = [parts[0].GlobalId, parts[2].GlobalId]
                    self.assertEqual([sum(end in link for link in links) for end in ends], [1, 1])
                    reached, todo = set(), [ends[0]]
                    while todo:
                        name = todo.pop()
                        reached.add(name)
                        todo += [other for link in links if name in link for other in link - reached]
                    self.assertIn(ends[1], reached)
                    self.assertFalse([port for port in model.file.by_type("IfcDistributionPort") if not ifcopenshell.util.system.get_port_element(port)])

    def test_pipe_cut_by_two_repairs_stays_in_one_line(self) -> None:
        """The piece between the two repairs belongs to one place, but both have replaced the pipe."""
        model = Model("IFC4")
        parts = [model.pipe((0, 0, 0), (1, 0, 0)), model.pipe((1, 0, 0), (9, 0, 0)), model.pipe((9, 0, 0), (10, 0, 0))]
        model.join(parts[0], parts[1])
        model.join(parts[1], parts[2])
        at = model.at
        one = place([[at((2, 0, 0)), at((4, 0, 0))]], kept=[[at((1, 0, 0)), at((2, 0, 0))]])
        two = place([[at((6, 0, 0)), at((7, 0, 0))]], kept=[[at((4, 0, 0)), at((6, 0, 0))], [at((7, 0, 0)), at((9, 0, 0))]])
        two["place_id"] = 1
        one["removed_ids"] = two["removed_ids"] = [parts[1].GlobalId]
        model.close()
        report = model.report()
        self.assertEqual(write_file(model.file, [one, two], report, "test"), [])
        links = [{link.first, link.second} for link in port_links(model.file)]
        self.assertEqual((len(model.file.by_type("IfcPipeSegment")), len(links)), (7, 6))
        marks = [ifcopenshell.util.element.get_psets(part).get("MEP_Repair", {}).get("Place") for part in model.file.by_type("IfcPipeSegment")]
        self.assertEqual(sorted(mark for mark in marks if mark is not None), [0, 0, 1, 1, 1])

    def test_neighbour_without_a_shape_stays_joined(self) -> None:
        for placed in (True, False):
            with self.subTest(placed=placed):
                model, parts, item = self.building()
                parts[0].Representation = None
                if not placed:
                    model.port_of[parts[0].id()][1].ObjectPlacement = None
                self.write(model, item)
                self.assertEqual([finding.code for finding in self.findings], [] if placed else ["NOT_JOINED"])
                self.assertEqual(sum(parts[0].GlobalId in (link.first, link.second) for link in port_links(model.file)), placed)

    def test_valve_that_is_drawn_too_short_stays_joined(self) -> None:
        """Some programs draw a valve as a symbol that does not reach the pipes it is connected to."""
        for gap in (0.0, 0.035):
            with self.subTest(gap=gap):
                model = Model("IFC4")
                valve = model.add("IfcValve", "Valve", (0.9, 0, 0), (1 - gap, 0, 0))
                parts = [valve, model.pipe((1, 0, 0), (5, 0, 0)), model.pipe((5, 0, 0), (6, 0, 0))]
                model.join(parts[0], parts[1])
                model.join(parts[1], parts[2])
                at = model.at
                item = place([[at((2, 0, 0)), at((4, 0, 0))]], kept=[[at((1, 0, 0)), at((2, 0, 0))], [at((4, 0, 0)), at((5, 0, 0))]])
                item["removed_ids"] = [parts[1].GlobalId]
                model.close()
                self.assertEqual(write_file(model.file, [item], model.report(), "test"), [])
                self.assertEqual(sum(valve.GlobalId in (link.first, link.second) for link in port_links(model.file)), 1)

    def test_file_without_ports_gets_none(self) -> None:
        model, _, item = self.building(ports=False)
        self.write(model, item)
        self.assertEqual(model.file.by_type("IfcDistributionPort"), [])

    def test_cut_pipe_keeps_what_is_still_true(self) -> None:
        """Only lengths and heights change when a pipe gets shorter.  Its own property sets stay."""
        model, parts, item = self.building()
        f = model.file
        single = lambda name, kind, value: f.createIfcPropertySingleValue(name, None, f.create_entity(kind, value))
        own = f.createIfcPropertySet(model.guid(), model.owner, "Client", None, [single("Raumnummer", "IfcLabel", "12"), single("Rohrlänge", "IfcReal", 4.0), single("Höhe", "IfcLengthMeasure", 9.0), single("Outside Diameter", "IfcLengthMeasure", 100.0)])
        f.createIfcRelDefinesByProperties(model.guid(), model.owner, None, None, [parts[1]], own)
        shared = f.createIfcPropertySet(model.guid(), model.owner, "Shared", None, [single("Colour", "IfcLabel", "red"), single("Length", "IfcLengthMeasure", 4.0)])
        f.createIfcRelDefinesByProperties(model.guid(), model.owner, None, None, [parts[0], parts[1]], shared)
        amount = f.createIfcElementQuantity(model.guid(), model.owner, "Quantities", None, None, [f.createIfcQuantityLength("Length", None, None, 4000.0)])
        f.createIfcRelDefinesByProperties(model.guid(), model.owner, None, None, [parts[1]], amount)
        self.write(model, item)
        names = lambda part: {name: set(values) - {"id"} for name, values in ifcopenshell.util.element.get_psets(part).items()}
        found = names(parts[1])
        self.assertEqual(found.pop("MEP_Repair") & {"Place", "Replaces"}, {"Place", "Replaces"})
        self.assertEqual(found, {"Mechanical": {"System Name"}, "Client": {"Raumnummer", "Outside Diameter"}, "Shared": {"Colour"}})
        self.assertEqual(names(parts[0])["Shared"], {"Colour", "Length"})

    def test_size_of_another_width_is_not_copied(self) -> None:
        model, parts, item = self.building()
        f = model.file
        size = f.createIfcPropertySet(model.guid(), model.owner, "Dimensions", None, [f.createIfcPropertySingleValue("Size", None, f.create_entity("IfcLabel", "100 mm")), f.createIfcPropertySingleValue("System Name", None, f.create_entity("IfcLabel", "Cold"))])
        f.createIfcRelDefinesByProperties(model.guid(), model.owner, None, None, [parts[1]], size)
        item["new_pipes"][0]["radius_m"] = 0.06
        self.write(model, item)
        new = [ifcopenshell.util.element.get_psets(part) for part in f.by_type("IfcPipeSegment") if part not in parts]
        wide = [sets for sets in new if abs(sets["MEP_Repair"]["Outer Diameter"] - 120) < 1e-6]
        self.assertEqual((len(wide), len(new)), (5, 6))
        self.assertTrue(all("Size" not in sets["Dimensions"] for sets in wide))
        self.assertTrue(all("Size" in sets["Dimensions"] for sets in new if sets not in wide))

    def test_new_parts_have_the_colour_of_the_old_one(self) -> None:
        for schema in ("IFC2X3",):
            model, parts, item = self.building(schema)
            for part in parts:
                model.colour(part)
            solids = len(model.file.by_type("IfcSolidModel"))
            self.assertEqual(solids, 3)
            self.write(model, item)
            items = [solid for part in model.file.by_type("IfcElement") for solid in part.Representation.Representations[0].Items]
            self.assertTrue(all(any(user.is_a("IfcStyledItem") for user in model.file.get_inverse(solid)) for solid in items))
            self.assertEqual(len(model.file.by_type("IfcSolidModel")), len(items))
            self.assertEqual(len(model.file.by_type("IfcSurfaceStyle")), 3)

    def test_second_round_makes_no_id_twice(self) -> None:
        model, parts, item = self.building()
        self.write(model, item)
        again = place([[model.at((5, 0, 0)), model.at((6, 0, 0))]])
        again["removed_ids"] = [parts[2].GlobalId]
        self.assertEqual(write_file(model.file, [again], model.report(), "test"), [])
        names = [part.GlobalId for part in model.file.by_type("IfcRoot")]
        self.assertEqual(len(names), len(set(names)))

    def test_other_result_gives_other_ids(self) -> None:
        names = []
        model, _, item = self.building()
        model.close()
        report, text = model.report(), model.file.to_string()
        for height in (0.0, 0.0, 0.2):
            copy = ifcopenshell.file.from_string(text)
            item["new_pipes"][0]["points_m"][2][2] += height
            item["new_pipes"][0]["points_m"][3][2] += height
            write_file(copy, [item], report, "test")
            names.append({part.GlobalId for part in copy.by_type("IfcRoot")} - {part.GlobalId for part in model.file.by_type("IfcRoot")})
        self.assertEqual(names[0], names[1])
        self.assertFalse(names[0] & names[2])

    def test_flow_goes_on_through_the_new_parts(self) -> None:
        model, parts, item = self.building()
        for part in parts:
            model.port_of[part.id()][0].FlowDirection, model.port_of[part.id()][1].FlowDirection = "SINK", "SOURCE"
        self.write(model, item)
        for part in model.file.by_type("IfcDistributionFlowElement"):
            self.assertEqual(sorted(port.FlowDirection for port in ifcopenshell.util.system.get_ports(part)), ["SINK", "SOURCE"])
        for link in model.file.by_type("IfcRelConnectsPorts"):
            self.assertNotEqual(link.RelatingPort.FlowDirection, link.RelatedPort.FlowDirection)

    def test_part_that_is_not_in_the_file_stops_the_export(self) -> None:
        model, _, item = self.building()
        item["removed_ids"].append(model.guid())
        with self.assertRaisesRegex(ExportError, "not in the file"):
            self.write(model, item)

    def test_only_properties_that_stay_true_are_copied(self) -> None:
        model, parts, item = self.building()
        self.write(model, item)
        for part in model.file.by_type("IfcPipeSegment"):
            if part not in parts:
                sets = ifcopenshell.util.element.get_psets(part)
                self.assertEqual({key for key in sets["Mechanical"] if key != "id"}, {"System Name"})
                self.assertEqual((sets["MEP_Repair"]["Place"], sets["MEP_Repair"]["Replaces"]), (0, item["removed_ids"][0]))

    def test_new_parts_are_on_the_layer_of_the_old_one(self) -> None:
        model, parts, item = self.building()
        shapes = [part.Representation.Representations[0] for part in parts]
        layer = model.file.createIfcPresentationLayerAssignment("P-PIPE", None, shapes, None)
        old = model.file.createIfcPresentationLayerAssignment("P-OLD", None, [shapes[1]], None)
        gone = old.id()
        self.write(model, item)
        self.assertEqual(set(layer.AssignedItems), {part.Representation.Representations[0] for part in model.file.by_type("IfcElement")})
        self.assertEqual(len(model.file.by_id(gone).AssignedItems), 11)
        self.assertEqual(len(model.file.by_type("IfcShapeRepresentation")), 13)

    def test_valve_moves_and_keeps_its_shape(self) -> None:
        model = Model("IFC4")
        parts = [model.pipe((0, 0, 0), (1, 0, 0)), model.add("IfcValve", "Valve", (1, 0, 0), (1.2, 0, 0), 0.08), model.pipe((1.2, 0, 0), (3, 0, 0))]
        model.join(parts[0], parts[1])
        model.join(parts[1], parts[2])
        shift = np.eye(4)
        shift[:3, 3] = model.world[:3, :3] @ (0.5, 0, 0)
        item = place([[model.at((0, 0, 0)), model.at((3, 0, 0))]])
        item["removed_ids"] = [part.GlobalId for part in parts]
        item["moved_parts"] = [{"part_id": parts[1].GlobalId, "part_ids": [parts[1].GlobalId], "start_m": model.at((1.5, 0, 0)), "end_m": model.at((1.7, 0, 0)), "matrix": shift[:3].tolist()}]
        name = parts[1].GlobalId
        before = _meshes(model.file, "", None)[name][2]
        after = self.write(model, item)
        self.assertTrue(np.allclose(after[name][2], before + shift[:3, 3], atol=1e-5))
        self.assertEqual(sorted(name in (link.first, link.second) for link in port_links(model.file)), [True, True])
        self.assertEqual(len(after), 3)

    def test_part_with_a_repeated_global_id_is_the_right_one(self) -> None:
        model, parts, item = self.building()
        parts[1].GlobalId = parts[0].GlobalId
        item["removed_ids"] = [f"{parts[0].GlobalId}#{parts[1].id()}"]
        kept = parts[0].id()
        self.write(model, item)
        self.assertEqual(model.file.by_id(kept).Name, "Pipe Types:Cold Water:0")
        self.assertFalse([part.GlobalId for part in model.file.by_type("IfcElement") if "#" in part.GlobalId])
        names = [part.GlobalId for part in model.file.by_type("IfcRoot")]
        self.assertEqual(len(names), len(set(names)))

    def insulated(self, schema="IFC4", stays=True, blocked=False):
        """The pipe that is repaired has 20 mm of insulation."""
        model, parts, item = self.building(schema)
        cover = model.add("IfcCovering", "Insulation", (1, 0, 0), (5, 0, 0), 0.07)
        cover.PredefinedType = "INSULATION"
        model.colour(cover)
        model.file.createIfcRelCoversBldgElements(model.guid(), model.owner, None, None, parts[1], [cover])
        if not stays:
            item["kept_pipes"] = []
            item["new_pipes"][0]["points_m"][0], item["new_pipes"][0]["points_m"][-1] = model.at((1, 0, 0)), model.at((5, 0, 0))
        if blocked:
            model.add("IfcBeam", "Beam", (3, 0.16, 0), (3, 0.16, 2), 0.1)  # 10 mm beside the new pipe
        return model, parts, item, cover.GlobalId

    def test_insulation_follows_its_pipe(self) -> None:
        for schema, stays in (("IFC4", False), ("IFC4", True), ("IFC2X3", True)):
            with self.subTest(schema=schema, pipe_stays=stays):
                model, parts, item, old = self.insulated(schema, stays)
                before = errors(model.file)
                meshes = self.write(model, item)
                self.assertEqual(self.findings, [])
                self.assertNotIn(old, meshes)
                links = {link.RelatingBuildingElement.GlobalId: cover for link in model.file.by_type("IfcRelCoversBldgElements") for cover in link.RelatedCoverings}
                untouched = {parts[0].GlobalId, parts[2].GlobalId}
                self.assertEqual(links.keys(), {name for name, (kind, _, _) in meshes.items() if kind != "IfcCovering"} - untouched)
                for part, cover in links.items():
                    (low, high), (around_low, around_high) = bounds(meshes[part][2]), bounds(meshes[cover.GlobalId][2])
                    self.assertTrue((around_low < low + 1e-3).all() and (around_high > high - 1e-3).all())
                    self.assertAlmostEqual(float(((around_high - around_low) - (high - low)).max()), 0.04, delta=0.01)
                    self.assertEqual((cover.Name, cover.PredefinedType), ("Insulation:3", "INSULATION"))
                    self.assertIs(ifcopenshell.util.element.get_container(cover).is_a("IfcBuildingStorey"), True)
                    self.assertTrue(all(model.file.get_inverse(solid) for solid in cover.Representation.Representations[0].Items))
                self.assertEqual(errors(model.file) - before, set())

    def test_removed_insulation_is_forgotten(self) -> None:
        """To ask a removed entity for its number can stop the whole program."""
        model, _, item, old = self.insulated()
        writers, finish = [], _Writer.finish
        with mock.patch.object(_Writer, "finish", lambda writer: writers.append(writer) or finish(writer)):
            meshes = self.write(model, item)
        self.assertNotIn(old, writers[0].index)
        self.assertLessEqual(writers[0].index.keys(), meshes.keys())

    def test_insulation_does_not_cut_into_a_beam(self) -> None:
        model, _, item, _ = self.insulated(blocked=True)
        meshes = self.write(model, item)
        self.assertEqual([finding.code for finding in self.findings], ["NO_ROOM_FOR_INSULATION"])
        self.assertIn("1.8 m", self.findings[0].text)
        beam = next(mesh for kind, _, mesh in meshes.values() if kind == "IfcBeam")
        covers = [mesh for kind, _, mesh in meshes.values() if kind == "IfcCovering"]
        self.assertEqual((len(covers), [len(mesh_contacts(mesh, beam)) for mesh in covers]), (10, [0] * 10))  # all but the piece beside the beam

    def test_same_input_gives_the_same_ids(self) -> None:
        model, _, item = self.building()
        names = []
        model.close()
        report, text = model.report(), model.file.to_string()
        for _ in range(2):
            copy = ifcopenshell.file.from_string(text)
            write_file(copy, [item], report, "test")
            names.append(sorted(part.GlobalId for part in copy.by_type("IfcRoot")))
        self.assertEqual(names[0], names[1])

    def test_same_input_gives_the_same_file(self) -> None:
        """Many cut pipes that share one property set, so that each of them gets a copy of its own."""
        model = Model("IFC4")
        pipes = [model.pipe((0, n, 0), (4, n, 0)) for n in range(12)]
        f = model.file
        shared = f.createIfcPropertySet(model.guid(), model.owner, "Shared", None, [f.createIfcPropertySingleValue(name, None, f.create_entity("IfcReal", 4.0)) for name in ("Length", "Roughness")])
        f.createIfcRelDefinesByProperties(model.guid(), model.owner, None, None, pipes, shared)
        item = place([[model.at((0, n, 0)), model.at((1, n, 0))] for n in range(12)], kept=[[model.at((1, n, 0)), model.at((4, n, 0))] for n in range(12)])
        item["removed_ids"] = [pipe.GlobalId for pipe in pipes]
        model.close()
        report, text, written = model.report(), f.to_string(), set()
        for _ in range(4):
            copy = ifcopenshell.file.from_string(text)
            write_file(copy, [item], report, "test")
            written.add(copy.to_string().split("DATA;")[1])
        self.assertEqual(len(written), 1)

    def test_written_file_is_valid(self) -> None:
        for schema in self.schemas:
            with self.subTest(schema), tempfile.TemporaryDirectory() as folder:
                model, _, item = self.building(schema)
                before = errors(model.file)
                self.write(model, item)
                path = Path(folder) / "out.ifc"
                model.file.write(str(path))
                self.assertEqual(errors(ifcopenshell.open(str(path))) - before, set())


class FolderTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.source, self.output = Path(folder.name) / "in", Path(folder.name) / "out"
        self.source.mkdir()
        model, _, item = WriteTests().building()
        model.close()
        model.file.write(str(self.source / "pipes.ifc"))
        beams = Model("IFC4")
        beams.add("IfcBeam", "Beam", (3, -1, 0), (3, 1, 0), 0.1)
        beams.close()
        beams.file.write(str(self.source / "beams.ifc"))
        self.before = self.hashes(self.source)
        self.report = load_building(self.source, None, cache=None, jobs=1)
        self.results = {"dataset": "test", "building": {"files": {name: {"sha256": value} for name, value in self.before.items()}}, "places": [item]}

    @staticmethod
    def hashes(folder: Path) -> dict[str, str]:
        return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in folder.iterdir()}

    def test_untouched_files_are_copied_and_originals_stay(self) -> None:
        self.assertEqual(export_building(self.source, self.results, self.output, self.report), [])
        after = self.hashes(self.output)
        self.assertEqual(after["beams.ifc"], self.before["beams.ifc"])
        self.assertNotEqual(after["pipes.ifc"], self.before["pipes.ifc"])
        self.assertEqual(self.hashes(self.source), self.before)
        self.assertEqual(ifcopenshell.open(str(self.output / "pipes.ifc")).schema, "IFC4")

    def test_other_files_than_those_of_the_result_are_refused(self) -> None:
        self.results["building"]["files"]["pipes.ifc"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(ExportError, "do not belong to the files"):
            export_building(self.source, self.results, self.output, self.report)
        self.assertFalse(self.output.exists())

    def test_single_file_is_exported(self) -> None:
        self.results["building"]["files"].pop("beams.ifc")
        report = load_building(self.source / "pipes.ifc", None, cache=None, jobs=1)
        self.assertEqual(export_building(self.source / "pipes.ifc", self.results, self.output, report), [])
        self.assertEqual([path.name for path in self.output.iterdir()], ["pipes.ifc"])

    def test_failed_export_leaves_nothing_behind(self) -> None:
        with mock.patch("src.ifc_export._change", side_effect=RuntimeError("full disk")), self.assertRaises(RuntimeError):
            export_building(self.source, self.results, self.output, self.report)
        self.assertEqual([path.name for path in self.output.parent.iterdir()], ["in"])

    def test_output_that_is_a_file_is_refused(self) -> None:
        self.output.write_text("mine")
        with self.assertRaisesRegex(ExportError, "is a file"):
            export_building(self.source, self.results, self.output, self.report)
        self.assertEqual(self.output.read_text(), "mine")

    def test_output_folder_must_be_new_or_empty(self) -> None:
        with self.assertRaisesRegex(ExportError, "already holds files"):
            export_building(self.source, self.results, self.source, self.report)
        self.output.mkdir()
        self.assertEqual(export_building(self.source, self.results, self.output, self.report), [])
        with self.assertRaisesRegex(ExportError, "already holds files"):
            export_building(self.source, self.results, self.output, self.report)


if __name__ == "__main__":
    unittest.main()
