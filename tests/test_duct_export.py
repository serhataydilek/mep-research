import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import ifcopenshell
import ifcopenshell.util.element
import ifcopenshell.util.placement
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
    def round_trip(self, model, change=None, other=None):
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder, "in"), Path(folder, "out")
            source.mkdir()
            model.file.write(str(source / "ducts.ifc"))
            changed = "other.ifc" if other else "ducts.ifc"
            if other:
                other.file.write(str(source / changed))
            self.before = ifcopenshell.open(str(source / changed))
            settings = Settings(name="test")
            report = inspect_building(sorted(source.iterdir()), settings, cache=None, jobs=1)
            self.results = json.loads(json.dumps(repair_building(report, jobs=1)))
            self.warnings = export_building(source, self.results, target, report)
            self.after = ifcopenshell.open(str(target / changed))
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
        for shared, aside in ((False, False), (True, False), (False, True), (True, True)):  # points that another part uses too must not move
            with self.subTest(shared=shared, aside=aside):
                model = building("IFC4", beam=(4.0, 20.0) if aside else (4.0, 2.99))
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
                if aside:
                    model.add("IfcColumn", "Column", (5.3, -0.25, 0), (5.3, -0.25, 9), 0.1)
                f.by_type("IfcRelContainedInSpatialStructure")[0].RelatedElements = model.parts
                answer = self.round_trip(model)
                self.assertTrue(answer.ok, answer)
                changed = [end for slide in self.results["ducts"]["slides"] for end in slide["ends"]] if aside else self.results["ducts"]["adjusted"]
                self.assertEqual([item["kind"] for item in changed].count("flexible"), 1)
                self.assertEqual(answer.clashes + answer.duct_clashes, 0)
                self.assertLess(len(self.after.by_type("IfcCartesianPoint")), len(self.before.by_type("IfcCartesianPoint")) + (140 if aside else 40))
                self.assertTrue(ifcopenshell.util.element.get_pset(self.after.by_guid(hose.GlobalId), "MEP_Repair_Slide" if aside else "MEP_Repair")["Redrawn"])

    def test_properties_that_are_no_longer_true_are_taken_out(self) -> None:
        self.round_trip(building("IFC4"))
        level = next(part for part in self.after.by_type("IfcDuctSegment") if part.Name.endswith(":2"))
        upright = next(part for part in self.after.by_type("IfcDuctSegment") if part.Name.endswith(":0"))
        values = ifcopenshell.util.element.get_pset(level, "Mechanical")
        self.assertEqual({key: value for key, value in values.items() if key != "id"}, {"Length": 4000.0, "System Name": "Supply Air 1", "Width": 1.3})
        values = ifcopenshell.util.element.get_pset(upright, "Mechanical")
        self.assertEqual({key: value for key, value in values.items() if key != "id"}, {"System Name": "Supply Air 1", "Width": 1.3})
        self.assertLess(ifcopenshell.util.element.get_pset(level, "MEP_Repair")["Moved Up"], 0)

    def test_grille_without_ports_stays_on_its_duct(self) -> None:
        answer = self.round_trip(building("IFC4", grille=True, ports=False))
        self.assertEqual((answer.ok, self.results["ducts"]["summary"]["clashes_after"], self.results["ducts"]["summary"]["offsets"]), (True, 0, 1), answer)

    def test_check_finds_a_duct_that_left_its_grille(self) -> None:
        """Even if the repair itself had not seen that they touch."""
        with mock.patch("src.duct_runs.loose_contacts", return_value=frozenset()):
            answer = self.round_trip(building("IFC4", grille=True, ports=False))
        self.assertFalse(answer.ok)
        self.assertTrue(answer.broken)

    def insulated(self, **with_):
        model = building("IFC4", **with_)
        cover = model.add("IfcCovering", "Duct Insulation", (0.5, 0, 2.9), (7, 0, 2.9), 0.25)
        cover.PredefinedType = "INSULATION"
        model.file.createIfcRelCoversBldgElements(model.guid(), model.owner, None, None, next(part for part in model.parts if part.Name.endswith(":2")), [cover])
        model.file.by_type("IfcRelContainedInSpatialStructure")[0].RelatedElements = model.parts
        return model, cover.GlobalId

    def test_insulation_follows_its_duct(self) -> None:
        model, cover = self.insulated()
        answer = self.round_trip(model)
        self.assertEqual((self.warnings, self.results["ducts"]["summary"]["clashes_after"], answer.ok), ([], 0, True), answer)
        part = self.written.insulation[cover]
        (low, high), (around_low, around_high) = ((mesh.min(axis=(0, 1)), mesh.max(axis=(0, 1))) for mesh in (self.written.elements[part][2], self.written.elements[cover][2]))
        self.assertAlmostEqual(float(low[2] + high[2]), float(around_low[2] + around_high[2]), delta=0.002)

    def test_check_finds_insulation_that_stayed_behind(self) -> None:
        model, cover = self.insulated()

        def back(after):
            move = after.by_guid(cover).ObjectPlacement.RelativePlacement.Location
            move.Coordinates = (*move.Coordinates[:2], move.Coordinates[2] + 300.0)

        answer = self.round_trip(model, back)
        self.assertFalse(answer.ok)
        self.assertIn(cover, " ".join(answer.wrong))

    def test_duct_that_goes_around_a_column(self) -> None:
        """A beam leaves no height free here, and the duct is long enough for four bends."""
        for schema in ("IFC2X3", "IFC4"):
            for round_ in (False, True):
                with self.subTest(schema=schema, round=round_):
                    model = self.beside_a_column(building(schema, round_=round_, beam=(4.0, 20.0)))
                    answer = self.round_trip(model)
                    slide, = self.results["ducts"]["slides"]
                    self.assertEqual((answer.ok, len(slide["offsets"]), self.results["ducts"]["summary"]["clashes_after"], self.warnings), (True, 2, 0, []), answer)
                    self.assertEqual(answer.moved_ducts, 1 + 2 * 2)
                    new = [part for part in self.after.by_type("IfcElement") if "aside" in (part.Name or "")]
                    self.assertEqual(len(new), 2)
                    self.assertEqual(errors(self.after) - errors(self.before), set())

    def test_silencer_moves_with_its_duct_and_a_filter_stays(self) -> None:
        for schema in ("IFC2X3", "IFC4"):
            for silencer in (True, False):
                model = DuctModel(schema)
                up, first = model.duct((0, 0, 0), (0, 0, 2.7)), model.corner((0, 0, 2.7), (0, 0, 3.1))
                before, after = model.duct((0.2, 0, 2.9), (3.6, 0, 2.9)), model.duct((4.4, 0, 2.9), (7.8, 0, 2.9))
                old = schema == "IFC2X3"
                middle = model.add("IfcFlowTreatmentDevice" if old else "IfcDuctSilencer" if silencer else "IfcFilter", "Device", (3.6, 0, 2.9), (4.4, 0, 2.9), 0.25)
                if old:
                    f = model.file
                    kind = f.create_entity("IfcDuctSilencerType" if silencer else "IfcFilterType", model.guid(), model.owner, "Type", PredefinedType="ROUND" if silencer else "AIRPARTICLEFILTER")
                    f.createIfcRelDefinesByType(model.guid(), model.owner, None, None, [middle], kind)
                second, down = model.corner((8, 0, 3.1), (8, 0, 2.7)), model.duct((8, 0, 2.7), (8, 0, 0))
                model.joined(up, first, before, middle, after, second, down)
                model.add("IfcBeam", "Beam", (4, -2, 3.2), (4, 2, 3.2), 0.1)
                model.close()
                with self.subTest(schema=schema, silencer=silencer):
                    answer = self.round_trip(model)
                    self.assertTrue(answer.ok, answer)
                    self.assertEqual(middle.GlobalId in {item["part_id"] for item in self.results["ducts"]["moved"]}, silencer)
                    self.assertEqual([self.results["ducts"]["summary"][key] for key in ("clashes_before", "clashes_after")], [1, 0] if silencer else [0, 0])

    def test_cable_tray_makes_room_for_a_duct_that_is_held(self) -> None:
        for schema in ("IFC2X3", "IFC4"):
            for tray in (True, False):
                ducts, old = DuctModel(schema), schema == "IFC2X3"
                duct = ducts.duct((1.7, 0, 2.9), (2.3, 0, 2.9))
                fan, unit = (ducts.add("IfcFlowMovingDevice" if old else "IfcFan", "Air unit", (x, 0, 2.9), (x + 0.3, 0, 2.9), 0.2) for x in (1.4, 2.3))
                ducts.joined(fan, duct, unit)
                ducts.close()
                model = DuctModel(schema)  # the electrical file
                one, two = (model.add("IfcFlowSegment" if old else "IfcCableCarrierSegment" if tray else "IfcCableSegment", "Ladder", (2, y, 3.0), (2, y + 3, 3.0), 0.05) for y in (-3, 0))
                model.join(one, two)
                f = model.file
                kind = f.create_entity(f"IfcCable{'Carrier' if tray else ''}SegmentType", model.guid(), model.owner, "Ladder", PredefinedType="CABLELADDERSEGMENT" if tray else "CABLESEGMENT")
                f.createIfcRelDefinesByType(model.guid(), model.owner, None, None, [one, two], kind)
                model.close()
                with self.subTest(schema=schema, tray=tray):
                    answer = self.round_trip(ducts, other=model)
                    found = self.results["ducts"]
                    self.assertTrue(answer.ok, answer)
                    self.assertEqual([item["whole"] for item in found["trays"]], [sorted((one.GlobalId, two.GlobalId))] if tray else [])
                    self.assertEqual(found["summary"]["clashes_after"], answer.duct_clashes)
                    self.assertEqual(found["summary"]["clashes_solved_by_trays"], found["summary"]["clashes_before"] if tray else 0)
                    self.assertEqual(errors(self.after) - errors(self.before), set())
                    if tray:
                        notes = ifcopenshell.util.element.get_pset(self.after.by_guid(one.GlobalId), "MEP_Repair_Slide")
                        self.assertEqual(notes["Moved"], found["trays"][0]["moved"])
                        height = lambda model_: ifcopenshell.util.placement.get_local_placement(model_.by_guid(two.GlobalId).ObjectPlacement)[2, 3]
                        self.assertAlmostEqual(height(self.after) - height(self.before), 1000 * found["trays"][0]["shift_m"])

    def test_short_run_slides_with_its_neighbours(self) -> None:
        for schema in ("IFC2X3", "IFC4"):
            with self.subTest(schema):
                model = DuctModel(schema, True)
                first = model.duct((0, -3, 2.9), (0, -0.2, 2.9))
                one = model.corner((0, -0.2, 2.9), (0, 0.2, 2.9))
                short = model.duct((0.2, 0, 2.9), (0.9, 0, 2.9))
                two = model.corner((1.1, -0.2, 2.9), (1.1, 0.2, 2.9))
                second = model.duct((1.1, 0.2, 2.9), (1.1, 3, 2.9))
                model.joined(first, one, short, two, second)
                model.add("IfcColumn", "Column", (0.5, -0.25, 0), (0.5, -0.25, 9), 0.1)
                model.close()
                answer = self.round_trip(model)
                self.assertEqual((answer.ok, len(self.results["ducts"]["slides"]), self.results["ducts"]["summary"]["clashes_after"]), (True, 1, 0), answer)
                self.assertEqual({item["kind"] for item in self.results["ducts"]["slides"][0]["ends"]}, {"straight"})
                self.assertEqual(errors(self.after) - errors(self.before), set())

    def test_pieces_of_a_duct_move_again(self) -> None:
        """Around two columns on two sides, and around one after a change of height."""
        for schema in ("IFC2X3", "IFC4"):
            for beam in (False, True):
                with self.subTest(schema=schema, beam=beam):
                    model = building(schema, grille=beam, beam=(3.2, 2.99) if beam else (4.0, 8.0))
                    model.add("IfcColumn", "Column", (6, -0.2, 0), (6, -0.2, 9), 0.1)
                    if not beam:
                        model.add("IfcColumn", "Column", (2, 0.2, 0), (2, 0.2, 9), 0.1)
                    model.file.by_type("IfcRelContainedInSpatialStructure")[0].RelatedElements = model.parts
                    answer = self.round_trip(model)
                    self.assertTrue(answer.ok, answer)
                    ducts = self.results["ducts"]
                    self.assertEqual((ducts["summary"]["clashes_before"], ducts["summary"]["clashes_after"], answer.duct_clashes), (2, 0, 0))
                    self.assertTrue(any("piece" in offset["part_id"] for slide in ducts["slides"] for offset in slide["offsets"]), ducts["slides"])
                    self.assertEqual(errors(self.after) - errors(self.before), set())
                    sets = [[item.Name for relation in part.IsDefinedBy if relation.is_a("IfcRelDefinesByProperties") for item in [relation.RelatingPropertyDefinition]] for part in self.after.by_type("IfcElement")]
                    self.assertTrue(all(names.count("MEP_Repair_Slide") < 2 for names in sets))

    def test_same_duct_in_a_second_file_moves_there_too(self) -> None:
        models = [building("IFC4", beam=(4.0, 8.0)) for _ in range(2)]
        for model in models:
            model.add("IfcColumn", "Column", (6, -0.2, 0), (6, -0.2, 9), 0.1)
            model.add("IfcColumn", "Column", (2, 0.2, 0), (2, 0.2, 9), 0.1)
            model.file.by_type("IfcRelContainedInSpatialStructure")[0].RelatedElements = model.parts
        answer = self.round_trip(models[0], other=models[1])
        self.assertTrue(answer.ok, answer)
        summary = self.results["ducts"]["summary"]
        self.assertEqual((summary["clashes_before"], summary["clashes_after"], summary["slides"]), (2, 0, 2))
        copies, = filter(None, self.written.copies.values())  # every duct, also every new piece, stands at the same place in both files
        self.assertEqual({name for name in copies if name in self.written.services}, {name for name, item in self.written.services.items() if item[1] == "air"})

    def beside_a_column(self, model):
        model.add("IfcColumn", "Column", (4, -0.2, 0), (4, -0.2, 9), 0.1)
        model.file.by_type("IfcRelContainedInSpatialStructure")[0].RelatedElements = model.parts
        return model

    def test_check_finds_a_slide_that_was_not_written(self) -> None:
        def back(after):
            for part in after.by_type("IfcElement"):
                if "aside" in (part.Name or ""):
                    after.remove(part)

        self.assertFalse(self.round_trip(self.beside_a_column(building("IFC4", beam=(4.0, 20.0))), back).ok)

    def test_tap_in_the_side_of_a_riser(self) -> None:
        for ports in (True, False):
            with self.subTest(ports=ports):
                model = DuctModel("IFC4", ports)
                riser = model.duct((0, 0, 0), (0, 0, 6))
                model.join(model.add("IfcFan", "Exhaust Fan:Supply Air", (0, 0, -0.6), (0, 0, 0), 0.3), riser)
                tap = model.corner((0.2, 0, 2.7), (0.2, 0, 3.1))
                model.join(tap, model.duct((0.4, 0, 2.9), (7, 0, 2.9)))
                if ports:
                    port = model.file.create_entity("IfcDistributionPort", model.guid(), model.owner, "Port", ObjectPlacement=model.file.createIfcLocalPlacement(model.floor, model.axes((200, 0, 2900))), FlowDirection="SOURCEANDSINK")
                    riser.IsNestedBy[0].RelatedObjects = [*riser.IsNestedBy[0].RelatedObjects, port]
                    model.file.createIfcRelConnectsPorts(model.guid(), model.owner, None, None, port, model.port_of[tap.id()][0])
                model.add("IfcBeam", "Beam", (4, -2, 3.09), (4, 2, 3.09), 0.1)
                model.close()
                answer = self.round_trip(model)
                self.assertTrue(answer.ok, answer)
                self.assertEqual((self.results["ducts"]["summary"]["clashes_after"], self.results["ducts"]["adjusted"]), (0, []))

    def test_pipe_clash_that_goes_with_the_duct_is_not_counted_any_more(self) -> None:
        model = building("IFC4")
        model.pipe((2, -1, 3.06), (2, 0.35, 3.06), 0.03)
        model.pipe((1, 0.35, 3.06), (3, 0.35, 3.06), 0.03)
        model.file.by_type("IfcRelContainedInSpatialStructure")[0].RelatedElements = model.parts
        answer = self.round_trip(model)
        summary, (place,) = self.results["summary"], self.results["places"]
        self.assertEqual((summary["clashes_before"], summary["clashes_after"], summary["clashes_solved_by_ducts"]), (1, 0, 1))
        self.assertIn("duct", place["explanation"])
        self.assertTrue(answer.ok, answer)

    def test_part_that_cuts_two_pieces_of_a_duct_is_counted_once(self) -> None:
        model = DuctModel("IFC4")
        ducts = [model.duct((0, 0, 0), (0, 0, 2.7)), model.corner((0, 0, 2.7), (0, 0, 3.1)), model.duct((0.2, 0, 2.9), (11.8, 0, 2.9)), model.corner((12, 0, 3.1), (12, 0, 2.7)), model.duct((12, 0, 2.7), (12, 0, 0))]
        model.joined(*ducts)
        f = model.file
        model.add(model.grille, "Air Grille:Supply", (3, 0, 2.6), (3, 0, 2.75), 0.1)
        truss = model.add("IfcBeam", "Truss", (1.5, 0, 0), (1.5, 0, 9), 0.05)
        shape = truss.Representation.Representations[0]
        post = f.createIfcExtrudedAreaSolid(shape.Items[0].SweptArea, None, shape.Items[0].ExtrudedDirection, 9000.0)
        turn = ifcopenshell.util.placement.get_axis2placement(truss.ObjectPlacement.RelativePlacement)[:3, :3]
        post.Position = model.axes(np.linalg.inv(turn) @ np.array([9000.0, 0, 0]))
        shape.Items = [shape.Items[0], post]
        for x in (5, 6, 7, 8):
            model.add("IfcBeam", "Beam", (x, -2, 3.09), (x, 2, 3.09), 0.1)
        model.close()
        answer = self.round_trip(model)
        self.assertGreater(self.results["ducts"]["summary"]["offsets"], 0)
        self.assertEqual((answer.duct_clashes, answer.expected_duct_clashes), (1, 1))
        self.assertTrue(answer.ok, answer)

    def test_check_finds_what_is_wrong(self) -> None:
        def lift(model) -> None:
            part = next(part for part in model.by_type("IfcDuctSegment") if part.Name.endswith(":2"))
            point = part.ObjectPlacement.RelativePlacement.Location
            point.Coordinates = [*point.Coordinates[:2], point.Coordinates[2] + 30]

        def lose(model) -> None:
            model.remove(next(part for part in model.by_type("IfcDuctFitting") if part.Name.startswith("Offset")))

        def loosen(model) -> None:
            model.remove(model.by_type("IfcRelConnectsPorts")[0])

        def flip(model) -> None:
            offset = next(part for part in model.by_type("IfcDuctFitting") if part.Name.startswith("Offset"))
            points = {point.id(): point for face in offset.Representation.Representations[0].Items[0].Outer.CfsFaces for bound in face.Bounds for point in bound.Bound.Polygon}
            frame = ifcopenshell.util.placement.get_local_placement(offset.ObjectPlacement)
            world = np.array([(frame @ [*point.Coordinates, 1])[:3] for point in points.values()])
            world[:, 2] = world[:, 2].min() + world[:, 2].max() - world[:, 2]
            for point, place in zip(points.values(), world):
                point.Coordinates = [float(value) for value in (np.linalg.inv(frame) @ [*place, 1])[:3]]

        for change, grille in ((lift, False), (lose, True), (loosen, False), (flip, True)):
            with self.subTest(change.__name__):
                self.assertFalse(self.round_trip(building("IFC4", grille=grille), change).ok)


if __name__ == "__main__":
    unittest.main()
