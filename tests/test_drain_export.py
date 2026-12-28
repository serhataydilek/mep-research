import json
import tempfile
import unittest
from pathlib import Path

import ifcopenshell
import ifcopenshell.util.element
import ifcopenshell.util.placement
import ifcopenshell.util.system
import numpy as np

from src.building_repair import Settings, inspect_building, repair_building
from src.ifc_export import export_building
from src.ifc_readback import read_back, read_written
from tests.test_ifc_export import Model, errors


class DrainModel(Model):
    """Water comes down on the left, runs to the right and goes down there."""

    def __init__(self, schema, ports=True, *, run=None, turned=False):
        super().__init__(schema, ports)
        old = schema == "IFC2X3"
        self.segment, self.elbow = ("IfcFlowSegment", "IfcFlowFitting") if old else ("IfcPipeSegment", "IfcPipeFitting")
        ends = (0.06, 0, 0), (5.94, 0, 0)
        inlet = self.drain((0, 0, 3), (0, 0, 0.06))
        first = self.corner((0, 0, 0))
        level = self.drain(*(ends[::-1] if turned else ends))
        second = self.corner((6, 0, 0))
        outlet = self.drain((6, 0, -0.06), (6, 0, -3))
        for one, two in ((inlet, first), (first, level), (level, second), (second, outlet)):
            self.join(one, two)

    def drain(self, start, end, radius=0.05):
        part = self.add(self.segment, "Pipe Types:PVC - Sanitary", start, end, radius)
        f = self.file
        values = {"Length": 4000.0, "System Name": "Sanitary 1", "Offset": 0.0, "Slope": 0.0}
        properties = [f.createIfcPropertySingleValue(name, None, f.create_entity("IfcLabel" if isinstance(value, str) else "IfcReal", value)) for name, value in values.items()]
        f.createIfcRelDefinesByProperties(self.guid(), self.owner, None, None, [part], f.createIfcPropertySet(self.guid(), self.owner, "Mechanical", None, properties))
        self.colour(part)
        return part

    def corner(self, centre):
        x, y, z = centre
        return self.add(self.elbow, "Elbow - Sanitary", (x - 0.06, y, z), (x + 0.06, y, z), 0.06)


def values_of(part, name):
    return {key: value for key, value in (ifcopenshell.util.element.get_pset(part, name) or {}).items() if key != "id"}


class DrainExportTests(unittest.TestCase):
    def round_trip(self, model, change=None, *, again=False, second=None):
        if not again:
            model.close()
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder, "in"), Path(folder, "out")
            source.mkdir()
            model.file.write(str(source / "drains.ifc"))
            self.before = ifcopenshell.open(str(source / "drains.ifc"))
            settings = Settings(name="test")
            if second:
                second.close()
                second.file.write(str(source / "older.ifc"))
            report = inspect_building(sorted(source.iterdir()), settings, cache=None, jobs=1)
            self.results = json.loads(json.dumps(repair_building(report, jobs=1)))
            self.warnings = export_building(source, self.results, target, report)
            self.after = ifcopenshell.open(str(target / "drains.ifc"))
            self.second = ifcopenshell.open(str(target / "older.ifc")) if second else None
            if change:
                change(self.after)
                self.after.write(str(target / "drains.ifc"))
            self.written = read_written(target, settings, cache=None, jobs=1)
            return read_back(report, self.results, self.written, source, target)

    def part(self, number):
        return next(part for part in self.after.by_type("IfcElement") if part.Name.endswith(f":{number}"))

    def test_run_gets_its_fall(self) -> None:
        for schema in ("IFC2X3", "IFC4"):
            for ports in (True, False):
                for turned in (False, True):
                    with self.subTest(schema=schema, ports=ports, turned=turned):
                        answer = self.round_trip(DrainModel(schema, ports, turned=turned))
                        self.assertTrue(answer.ok, answer)
                        self.assertEqual((answer.drain_clashes, answer.expected_drain_clashes, self.results["drains"]["summary"]["length_with_fall_after_m"]), (0, 0, 5.88))
                        self.assertEqual({part.GlobalId for part in self.after.by_type("IfcElement")}, {part.GlobalId for part in self.before.by_type("IfcElement")})
                        self.assertGreater(answer.moved_drains, 2)
                        if ports:
                            self.assertEqual(errors(self.after), errors(self.before))

    def test_sloped_pipe_stays_a_plain_pipe_and_loses_what_is_no_longer_true(self) -> None:
        self.round_trip(DrainModel("IFC4"))
        level = self.part(2)
        self.assertEqual([item.is_a() for item in level.Representation.Representations[0].Items], ["IfcExtrudedAreaSolid"])
        self.assertEqual(values_of(level, "Mechanical"), {"System Name": "Sanitary 1"})
        own = values_of(level, "MEP_Repair")
        self.assertAlmostEqual(own["Fall"], 0.01, places=4)
        self.assertLess(own["End Moved Up"], own["Start Moved Up"])

    def test_ports_stay_on_the_ends(self) -> None:
        for turned in (False, True):
            with self.subTest(turned=turned):
                self.round_trip(DrainModel("IFC4", turned=turned))
                level = self.part(2)
                line = self.written.straights[level.GlobalId]
                for port in ifcopenshell.util.system.get_ports(level):
                    place = ifcopenshell.util.placement.get_local_placement(port.ObjectPlacement)[:3, 3] / 1000
                    self.assertLess(min(np.linalg.norm(place - line.start), np.linalg.norm(place - line.end)), 0.001)

    def test_pipe_with_a_drop(self) -> None:
        for schema in ("IFC2X3", "IFC4"):
            with self.subTest(schema=schema):
                model = DrainModel(schema)
                model.add("IfcBeam", "Beam", (4.8, -2, 0.4), (4.8, 2, 0.4), 0.7)
                model.add("IfcBeam", "Beam", (0, -0.3, -0.2), (0, 0.3, -0.2), 0.05)  # the inlet cannot get longer
                answer = self.round_trip(model)
                summary = self.results["drains"]["summary"]
                self.assertEqual((summary["clashes_before"], summary["clashes_after"], summary["drops"]), (1, 0, 1))
                self.assertTrue(answer.ok, answer)
                self.assertEqual(errors(self.after), errors(self.before))
                old = {part.GlobalId for part in self.before.by_type("IfcElement")}
                new = [part for part in self.after.by_type("IfcElement") if part.GlobalId not in old]
                self.assertEqual(sorted(part.is_a("IfcFlowFitting") for part in new), [False, True])
                for part in new:
                    self.assertTrue(all(ifcopenshell.util.system.get_connected_port(port) for port in ifcopenshell.util.system.get_ports(part)))
                    self.assertEqual(values_of(part, "Mechanical")["System Name"], "Sanitary 1")
                    self.assertTrue(values_of(part, "MEP_Repair")["Replaces"])

    def test_pipe_with_a_sidestep(self) -> None:
        for schema in ("IFC2X3", "IFC4"):
            with self.subTest(schema=schema):
                model = DrainModel(schema)
                model.add("IfcBeam", "Beam", (-1, 0.08, 1.5), (1, 0.08, 1.5), 0.1)
                answer = self.round_trip(model)
                summary = self.results["drains"]["summary"]
                self.assertEqual((summary["clashes_before"], summary["clashes_after"], summary["sidesteps"]), (1, 0, 1))
                self.assertTrue(answer.ok, answer)
                self.assertEqual(errors(self.after), errors(self.before))
                old = {part.GlobalId for part in self.before.by_type("IfcElement")}
                new = [part for part in self.after.by_type("IfcElement") if part.GlobalId not in old]
                self.assertEqual(sorted(part.is_a("IfcFlowFitting") for part in new), [False, False, True, True])
                loose = [port for port in self.after.by_type("IfcPort") if ifcopenshell.util.system.get_connected_port(port) is None]
                self.assertEqual(len(loose), 2)  # where the inlet and the outlet end, as before

    def test_same_drains_in_a_second_file_move_too(self) -> None:
        beam = (4.8, -2, 0.4), (4.8, 2, 0.4), 0.7
        lower = (0, -0.3, -0.2), (0, 0.3, -0.2), 0.05
        for beams, pieces in (((), 0), ((beam, lower), 2)):
            with self.subTest(new=pieces):
                model, second = DrainModel("IFC4"), DrainModel("IFC2X3", ports=False, turned=True)
                for item in beams:
                    model.add("IfcBeam", "Beam", *item)
                parts = len(second.file.by_type("IfcElement"))
                answer = self.round_trip(model, second=second)
                self.assertTrue(answer.ok, answer)
                self.assertGreater(len(self.results["drains"]["moved"]), 2)
                self.assertEqual(len(self.second.by_type("IfcElement")), parts + pieces)
                self.assertFalse({part.GlobalId for part in self.second.by_type("IfcRoot")} & {part.GlobalId for part in self.after.by_type("IfcRoot")})
                level = next(part for part in self.second.by_type("IfcElement") if part.Name.endswith(":2"))
                self.assertIn("Fall", values_of(level, "MEP_Repair"))

    def test_second_export_is_the_same(self) -> None:
        texts, model = [], DrainModel("IFC4")
        for again in (False, True):
            self.round_trip(model, again=again)
            texts.append([line for line in self.after.to_string().splitlines() if not line.startswith("FILE_NAME")])
        self.assertEqual(*texts)

    def test_check_finds_a_drain_at_the_wrong_height(self) -> None:
        def lift(model) -> None:
            part = next(part for part in model.by_type("IfcPipeSegment") if part.Name.endswith(":2"))
            point = part.ObjectPlacement.RelativePlacement.Location
            point.Coordinates = [*point.Coordinates[:2], point.Coordinates[2] + 30]

        answer = self.round_trip(DrainModel("IFC4"), lift)
        self.assertFalse(answer.ok)
        self.assertTrue(answer.wrong)


if __name__ == "__main__":
    unittest.main()
