import json
import tempfile
import unittest
from pathlib import Path

import ifcopenshell
import ifcopenshell.util.element
import ifcopenshell.util.system
import numpy as np

from src.building_repair import Settings, inspect_building, repair_building
from src.ifc_export import export_building
from src.ifc_readback import read_back, read_written
from tests.test_ifc_export import Model, errors


class DuctModel(Model):
    """A level duct between two upright ones, with a grille that hangs on a hose and one that sits on the duct."""

    def __init__(self, schema, ports=True):
        super().__init__(schema, ports)
        old = schema == "IFC2X3"
        self.segment, self.elbow, self.grille = ("IfcFlowSegment", "IfcFlowFitting", "IfcFlowTerminal") if old else ("IfcDuctSegment", "IfcDuctFitting", "IfcAirTerminal")

    def duct(self, start, end, width=0.4, height=0.3, round_=False):
        part = self.add(self.segment, "Rectangular Duct:Supply Air", start, end, 0.15)
        f = self.file
        if not round_:
            solid = part.Representation.Representations[0].Items[0]
            up = abs(end[2] - start[2]) > 0.5
            solid.SweptArea = f.createIfcRectangleProfileDef("AREA", None, f.createIfcAxis2Placement2D(f.createIfcCartesianPoint((0.0, 0.0))), (width if up else height) * 1000, width * 1000)
        values = {"Length": 4000.0, "System Name": "Supply Air 1", "Offset": 2850.0, "Width": 1.3}
        properties = [f.createIfcPropertySingleValue(name, None, f.create_entity("IfcLabel" if isinstance(value, str) else "IfcReal", value)) for name, value in values.items()]
        f.createIfcRelDefinesByProperties(self.guid(), self.owner, None, None, [part], f.createIfcPropertySet(self.guid(), self.owner, "Mechanical", None, properties))
        self.colour(part)
        return part

    def corner(self, start, end):
        return self.add(self.elbow, "Rectangular Elbow:Supply Air", start, end, 0.2)

    def joined(self, *parts):
        for one, two in zip(parts, parts[1:]):
            self.join(one, two)


def building(schema, *, grille=False, ports=True, round_=False, beam=(4.0, 2.99)):
    model = DuctModel(schema, ports)
    up = model.duct((0, 0, 0), (0, 0, 2.7), round_=round_)
    first = model.corner((0, 0, 2.7), (0, 0, 3.1))
    level = model.duct((0.2, 0, 2.9), (7.8, 0, 2.9), round_=round_)
    second = model.corner((8, 0, 3.1), (8, 0, 2.7))
    down = model.duct((8, 0, 2.7), (8, 0, 0), round_=round_)
    model.joined(up, first, level, second, down)
    if grille:
        sits = model.add(model.grille, "Air Grille:Supply", (1.2, 0, 2.6), (1.2, 0, 2.75), 0.1)
        if ports:
            f = model.file
            port = f.create_entity("IfcDistributionPort", model.guid(), model.owner, "Port", ObjectPlacement=f.createIfcLocalPlacement(model.floor, model.axes((1200, 0, 2750))), FlowDirection="SOURCE")
            if schema == "IFC2X3":
                f.createIfcRelConnectsPortToElement(model.guid(), model.owner, None, None, port, level)
            else:
                nest = level.IsNestedBy[0]
                nest.RelatedObjects = [*nest.RelatedObjects, port]
            f.createIfcRelConnectsPorts(model.guid(), model.owner, None, None, port, model.port_of[sits.id()][1])
    x, z = beam
    model.add("IfcBeam", "Beam", (x, -2, z + 0.1), (x, 2, z + 0.1), 0.1)
    model.close()
    return model


class DuctExportTests(unittest.TestCase):
    def round_trip(self, model, change=None):
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder, "in"), Path(folder, "out")
            source.mkdir()
            model.file.write(str(source / "ducts.ifc"))
            self.before = ifcopenshell.open(str(source / "ducts.ifc"))
            settings = Settings(name="test")
            report = inspect_building([source / "ducts.ifc"], settings, cache=None, jobs=1)
            self.results = json.loads(json.dumps(repair_building(report, jobs=1)))
            self.warnings = export_building(source, self.results, target, report)
            self.after = ifcopenshell.open(str(target / "ducts.ifc"))
            if change:
                change(self.after)
                self.after.write(str(target / "ducts.ifc"))
            self.written = read_written(target, settings, cache=None, jobs=1)
            return read_back(report, self.results, self.written, source, target)

    def test_whole_run_moves_down(self) -> None:
        for schema in ("IFC2X3", "IFC4"):
            for round_ in (False, True):
                for ports in (True, False):
                    with self.subTest(schema=schema, round=round_, ports=ports):
                        model = building(schema, round_=round_, ports=ports)
                        ids = {part.GlobalId for part in model.file.by_type("IfcElement")}
                        answer = self.round_trip(model)
                        self.assertEqual(self.results["ducts"]["summary"]["clashes_after"], 0)
                        self.assertTrue(answer.ok, answer)
                        self.assertEqual((answer.duct_clashes, answer.expected_duct_clashes, answer.moved_ducts), (0, 0, 5))
                        self.assertEqual({part.GlobalId for part in self.after.by_type("IfcElement")}, ids)
                        if ports and not round_:  # checking all rules takes seconds
                            self.assertEqual(errors(self.after), errors(self.before))

    def test_duct_with_an_offset(self) -> None:
        for schema in ("IFC2X3", "IFC4"):
            for round_ in (False, True):
                with self.subTest(schema=schema, round=round_):
                    model = building(schema, grille=True, round_=round_)
                    answer = self.round_trip(model)
                    self.assertEqual((self.results["ducts"]["summary"]["clashes_after"], self.results["ducts"]["summary"]["offsets"]), (0, 1))
                    self.assertTrue(answer.ok, answer)
                    if not round_:
                        self.assertEqual(errors(self.after), errors(self.before))
                    old = {part.GlobalId for part in self.before.by_type("IfcElement")}
                    new = [part for part in self.after.by_type("IfcElement") if part.GlobalId not in old]
                    self.assertEqual(sorted(part.is_a("IfcFlowFitting") for part in new), [False, True])
                    for part in new:
                        self.assertEqual(ifcopenshell.util.element.get_container(part).Name, "Level 1")
                        self.assertEqual(len(ifcopenshell.util.system.get_ports(part)), 2 if part.is_a("IfcFlowFitting") else 3)  # the short piece carries the grille
                        self.assertTrue(all(ifcopenshell.util.system.get_connected_port(port) for port in ifcopenshell.util.system.get_ports(part)))
                        self.assertEqual(ifcopenshell.util.element.get_pset(part, "Mechanical")["System Name"], "Supply Air 1")
                        self.assertTrue(ifcopenshell.util.element.get_pset(part, "MEP_Repair")["Replaces"])
                    self.assertEqual(len(self.after.by_type("IfcStyledItem")), len(self.before.by_type("IfcStyledItem")) + 2)

    def test_hose_follows_and_keeps_its_far_end(self) -> None:
        for shared in (False, True):  # points that another part uses too must not move
            with self.subTest(shared=shared):
                model = building("IFC4")
                f = model.file
                hose = model.duct((5.5, 0.2, 2.9), (5.5, 1.7, 2.9))
                solid = hose.Representation.Representations[0].Items[0]
                corners = [(x, y + aside, z) for z, aside in ((0.0, 0.0), (500.0, 250.0), (1000.0, 250.0), (1500.0, 0.0)) for x, y in ((-60.0, -60.0), (60.0, -60.0), (60.0, 60.0), (-60.0, 60.0))]
                points = [f.createIfcCartesianPoint(corner) for corner in corners]
                faces = [(3, 2, 1, 0), (12, 13, 14, 15)] + [(4 * k + n, 4 * k + (n + 1) % 4, 4 * k + 4 + (n + 1) % 4, 4 * k + 4 + n) for k in range(3) for n in range(4)]
                brep = f.createIfcFacetedBrep(f.createIfcClosedShell([f.createIfcFace([f.createIfcFaceOuterBound(f.createIfcPolyLoop([points[n] for n in face]), True)]) for face in faces]))
                hose.Representation.Representations[0].Items = [brep]
                hose.Representation.Representations[0].RepresentationType = "Brep"
                if shared:
                    f.createIfcPolyline([points[0], points[12]])
                grille = model.add(model.grille, "Air Grille:Supply", (5.5, 1.75, 2.8), (5.5, 1.75, 3.0), 0.05)
                level = next(part for part in model.parts if part.Name.endswith(":2"))
                for one, two in ((level, hose), (hose, grille)):
                    port = f.create_entity("IfcDistributionPort", model.guid(), model.owner, "Port", ObjectPlacement=model.port_of[two.id()][0].ObjectPlacement, FlowDirection="SOURCEANDSINK")
                    one.IsNestedBy[0].RelatedObjects = [*one.IsNestedBy[0].RelatedObjects, port]
                    f.createIfcRelConnectsPorts(model.guid(), model.owner, None, None, port, model.port_of[two.id()][0])
                f.by_type("IfcRelContainedInSpatialStructure")[0].RelatedElements = model.parts
                answer = self.round_trip(model)
                self.assertTrue(answer.ok, answer)
                self.assertEqual([item["kind"] for item in self.results["ducts"]["adjusted"]].count("flexible"), 1)
                self.assertLess(len(self.after.by_type("IfcCartesianPoint")), len(self.before.by_type("IfcCartesianPoint")) + 40)
                self.assertTrue(ifcopenshell.util.element.get_pset(self.after.by_guid(hose.GlobalId), "MEP_Repair")["Redrawn"])

    def test_properties_that_are_no_longer_true_are_taken_out(self) -> None:
        self.round_trip(building("IFC4"))
        level = next(part for part in self.after.by_type("IfcDuctSegment") if part.Name.endswith(":2"))
        upright = next(part for part in self.after.by_type("IfcDuctSegment") if part.Name.endswith(":0"))
        values = ifcopenshell.util.element.get_pset(level, "Mechanical")
        self.assertEqual({key: value for key, value in values.items() if key != "id"}, {"Length": 4000.0, "System Name": "Supply Air 1", "Width": 1.3})
        values = ifcopenshell.util.element.get_pset(upright, "Mechanical")
        self.assertEqual({key: value for key, value in values.items() if key != "id"}, {"System Name": "Supply Air 1", "Width": 1.3})
        self.assertLess(ifcopenshell.util.element.get_pset(level, "MEP_Repair")["Moved Up"], 0)

    def test_check_finds_what_is_wrong(self) -> None:
        def lift(model) -> None:
            part = next(part for part in model.by_type("IfcDuctSegment") if part.Name.endswith(":2"))
            point = part.ObjectPlacement.RelativePlacement.Location
            point.Coordinates = [*point.Coordinates[:2], point.Coordinates[2] + 30]

        def lose(model) -> None:
            model.remove(next(part for part in model.by_type("IfcDuctFitting") if part.Name.startswith("Offset")))

        def loosen(model) -> None:
            model.remove(model.by_type("IfcRelConnectsPorts")[0])

        for change, grille in ((lift, False), (lose, True), (loosen, False)):
            with self.subTest(change.__name__):
                self.assertFalse(self.round_trip(building("IFC4", grille=grille), change).ok)


if __name__ == "__main__":
    unittest.main()
