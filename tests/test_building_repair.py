"""Tests for checking and repairing a folder of IFC files, and for the published results."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

import ifcopenshell
import ifcopenshell.guid
import numpy as np

from src.building_repair import (
    RESULTS, Settings, ends_in_equipment, find_clashes, group_places, inspect_building, load_settings, movable_network, repair_building, surface_clashes,
)
from src.compatibility_table import DOCUMENT, table
from src.mesh_detours import Repair, box_mesh, tube_mesh


class Model:
    """A small IFC4 file in metres: every part is one extruded circle or rectangle."""

    def __init__(self) -> None:
        self.file = ifcopenshell.file(schema="IFC4")
        unit = self.file.createIfcSIUnit(None, "LENGTHUNIT", None, "METRE")
        self.origin = self.file.createIfcAxis2Placement3D(self.point(0, 0, 0))
        self.file.createIfcProject(ifcopenshell.guid.new(), UnitsInContext=self.file.createIfcUnitAssignment([unit]))
        self.context = self.file.createIfcGeometricRepresentationContext(None, "Model", 3, 1e-5, self.origin)

    def point(self, *values: float):
        return self.file.createIfcCartesianPoint([float(value) for value in values])

    def add(self, kind: str, name: str, start: tuple[float, float, float], profile, axis: tuple[float, float, float], length: float):
        side = (0.0, 0.0, 1.0) if axis[2] == 0 else (1.0, 0.0, 0.0)
        direction = self.file.createIfcDirection
        place = self.file.createIfcLocalPlacement(None, self.file.createIfcAxis2Placement3D(self.point(*start), direction(axis), direction(side)))
        solid = self.file.createIfcExtrudedAreaSolid(profile, self.origin, direction((0.0, 0.0, 1.0)), float(length))
        body = self.file.createIfcShapeRepresentation(self.context, "Body", "SweptSolid", [solid])
        shape = self.file.createIfcProductDefinitionShape(None, None, [body])
        return self.file.create_entity(kind, ifcopenshell.guid.new(), Name=name, ObjectPlacement=place, Representation=shape)

    def pipe(self, name: str, start: tuple[float, float, float], length: float = 4.0, radius: float = 0.05):
        """A pipe along X."""
        return self.add("IfcPipeSegment", name, start, self.file.createIfcCircleProfileDef("AREA", None, None, radius), (1.0, 0.0, 0.0), length)

    def beam(self, x: float, y: float = 0.0):
        """A beam along Y that crosses the X axis at height 0."""
        return self.add("IfcBeam", "Beam", (x, y - 2, 0.0), self.file.createIfcRectangleProfileDef("AREA", None, None, 0.2, 0.2), (0.0, 1.0, 0.0), 4.0)


class InspectBuildingTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def write(self, name: str, model: Model) -> Path:
        path = self.folder / name
        model.file.write(str(path))
        return path

    def inspect(self, settings: Settings = Settings()):
        return inspect_building(sorted(self.folder.glob("*.ifc")), settings, cache=None, jobs=1)

    def assert_finding(self, report, level: str, code: str) -> str:
        found = [item for item in report.findings if item.code == code]
        self.assertEqual([item.level for item in found], [level], report.findings)
        return found[0].text

    def building(self, *, beam_x: float = 2.0) -> None:
        pipes, structure = Model(), Model()
        pipes.pipe("Pipe Types:Cold Water:1", (0, 0, 0))
        structure.beam(beam_x)
        self.write("pipes.ifc", pipes)
        self.write("structure.ifc", structure)

    def test_clash_is_found_in_a_folder_without_settings(self) -> None:
        self.building()
        report = self.inspect()
        self.assertFalse(report.stopped)
        found = find_clashes(report)
        self.assertEqual([(report.elements[a][0], report.elements[b][0]) for a, b in found.clashes], [("IfcFlowSegment", "IfcBeam")])

    def test_clash_is_repaired_and_measured_again(self) -> None:
        self.building()
        payload = repair_building(self.inspect(), jobs=1)
        summary = payload["summary"]
        self.assertEqual((summary["clashes_before"], summary["clashes_after"], summary["places_repaired"]), (1, 0, 1))
        self.assertEqual(sorted(payload["building"]["files"]), ["pipes.ifc", "structure.ifc"])

    def test_stopped_building_is_not_repaired(self) -> None:
        self.building(beam_x=5000.0)
        with self.assertRaisesRegex(ValueError, "different origins"):
            repair_building(self.inspect())

    def test_files_with_different_origins_stop(self) -> None:
        self.building(beam_x=5000.0)
        report = self.inspect()
        self.assertTrue(report.stopped)
        text = self.assert_finding(report, "stop", "MODELS_DO_NOT_OVERLAP")
        self.assertIn("structure.ifc", text)

    def test_same_pipes_in_two_files_are_reported(self) -> None:
        self.building()
        again = Model()
        again.pipe("Pipe Types:Cold Water:9", (0.001, 0, 0))
        again.pipe("Pipe Types:Cold Water:10", (0, 3, 0))
        self.write("same_pipes.ifc", again)
        report = self.inspect()
        self.assertIn("1 ", self.assert_finding(report, "warning", "DUPLICATE_PARTS"))
        self.assertEqual(len(find_clashes(report).clashes), 1)

    def test_two_versions_of_the_same_pipes_do_not_clash(self) -> None:
        # The second file repeats twelve water pipes, cuts two others at new places and adds a heating pipe across them.
        first, second = Model(), Model()
        for n in range(14):
            first.pipe(f"Pipe Types:Cold Water:{n}", (0, n, 0))
            second.pipe(f"Pipe Types:Cold Water:{n}", (0 if n < 12 else 1, n, 0))
        heating = second.add("IfcPipeSegment", "Pipe Types:Heating:1", (2, -1, 0), second.file.createIfcCircleProfileDef("AREA", None, None, 0.03), (0.0, 1.0, 0.0), 1.5)
        self.write("a.ifc", first)
        self.write("b.ifc", second)
        report = self.inspect()
        self.assertIn("2 more", self.assert_finding(report, "warning", "TWO_VERSIONS"))
        self.assertEqual({heating.GlobalId in pair for pair in find_clashes(report).clashes}, {True})
        self.assertEqual(len(find_clashes(report).clashes), 1)

    def test_folder_without_pipes(self) -> None:
        structure = Model()
        structure.beam(2.0)
        self.write("structure.ifc", structure)
        self.assert_finding(self.inspect(), "stop", "NO_PIPES_OR_DUCTS")

    def test_broken_file_is_named(self) -> None:
        self.building()
        (self.folder / "broken.ifc").write_text("not an IFC file", encoding="utf-8")
        self.assertIn("broken.ifc", self.assert_finding(self.inspect(), "stop", "FILE_NOT_READABLE"))

    def test_changed_file_is_named(self) -> None:
        self.building()
        report = self.inspect(Settings(files={"pipes.ifc": "0" * 64}))
        self.assertIn("pipes.ifc", self.assert_finding(report, "stop", "FILE_CHANGED"))

    def test_unknown_service_is_checked_but_not_moved(self) -> None:
        pipes, structure = Model(), Model()
        part = pipes.pipe("Pipe Types:Standard:1", (0, 0, 0))
        structure.beam(2.0)
        self.write("pipes.ifc", pipes)
        self.write("structure.ifc", structure)
        report = self.inspect()
        self.assertIn("Standard", self.assert_finding(report, "info", "UNKNOWN_SERVICE"))
        found = find_clashes(report)
        self.assertEqual([piece for piece, _ in found.unknown_service], [part.GlobalId])
        self.assertEqual((found.clashes, found.network.segments), ({}, {}))

    def test_settings_of_the_clinic_are_complete(self) -> None:
        settings = load_settings(Path(__file__).resolve().parents[1] / "config" / "buildings" / "medical_dental.json")
        self.assertEqual(len(settings.files), 5)
        self.assertEqual((settings.movable_kinds, settings.clearances_m), (("pressure", "heating", "vent"), (0.025, 0.01)))
        self.assertEqual(load_settings(None), Settings())


class MovableNetworkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.axes = {name: ((n, 0, 0), (n + 1, 0, 0), 0.02) for n, name in enumerate(("hot", "hot2", "waste", "to_sink"))}
        self.kinds = {
            "hot": ("IfcFlowSegment", "Hot Water"), "hot2": ("IfcFlowSegment", "Hot Water"), "to_sink": ("IfcFlowSegment", "Hot Water"),
            "waste": ("IfcFlowSegment", "Waste"), "tee": ("IfcFlowFitting", ""), "mixed": ("IfcFlowFitting", ""),
            "adapter": ("IfcFlowFitting", ""), "cap": ("IfcFlowFitting", ""), "sink": ("IfcFlowTerminal", ""),
        }
        self.centres = {name: (0.0, 0.0, 0.0) for name in self.kinds}
        self.links = [("hot", "tee"), ("tee", "hot2"), ("tee", "to_sink"), ("hot2", "mixed"), ("mixed", "waste"), ("to_sink", "adapter"), ("adapter", "sink"), ("hot", "cap")]

    def test_only_parts_that_serve_the_chosen_systems_may_move(self) -> None:
        network, stuck = movable_network(self.kinds, self.links, self.axes, self.centres, ("Hot Water",))
        self.assertEqual(set(network.segments), {"hot", "hot2", "to_sink"})
        self.assertEqual(set(network.fittings), {"tee"})
        self.assertEqual(stuck, {"adapter", "cap"})
        self.assertIn(("mixed", "waste"), self.links)
        self.assertNotIn(("mixed", "waste"), network.links)
        self.assertIn(("hot2", "mixed"), network.links)

    def test_segment_without_an_exact_axis_stays(self) -> None:
        del self.axes["hot2"]
        network, stuck = movable_network(self.kinds, self.links, self.axes, self.centres, ("Hot Water",))
        self.assertNotIn("hot2", network.segments)
        self.assertIn("hot2", stuck)


class SurfaceClashTests(unittest.TestCase):
    def test_clash_is_reported_with_its_place(self) -> None:
        hard = {"beam": box_mesh((1, -1, -1), (1.2, 1, 1)), "far": box_mesh((5, 5, 5), (6, 6, 6))}
        found = surface_clashes({"pipe": tube_mesh([(0, 0, 0), (3, 0, 0)], 0.05)}, hard)
        self.assertEqual(list(found), [("pipe", "beam")])
        np.testing.assert_allclose(found["pipe", "beam"], (1.1, 0, 0), atol=0.01)


    def test_pipe_ending_in_equipment_is_a_connection_and_a_passing_pipe_is_not(self) -> None:
        chiller = ("IfcEnergyConversionDevice", "Chiller", box_mesh((0, -1, -1), (2, 1, 1)))
        duct = ("IfcFlowSegment", "Duct", chiller[2])
        self.assertTrue(ends_in_equipment([(1, 0, 0), (5, 0, 0)], chiller))
        self.assertFalse(ends_in_equipment([(-1, 0, 0), (5, 0, 0)], chiller))
        self.assertFalse(ends_in_equipment([(1, 0, 0), (5, 0, 0)], duct))


class PlaceTests(unittest.TestCase):
    def test_every_clash_belongs_to_the_nearest_repair_and_no_place_is_empty(self) -> None:
        one = Repair("CLEARED", frozenset({"p"}), spots=((0.0, 0.0, 0.0),))
        two = Repair("CLEARED", frozenset({"p"}), spots=((5.0, 0.0, 0.0),))
        rest = Repair("NOT_CLEARED", frozenset({"p"}), spots=((5.4, 0.0, 0.0),))
        clashes = {("p", "beam"): [0.1, 0, 0], ("p", "footing"): [5.1, 0, 0]}
        places = group_places([one, two, rest], clashes)
        self.assertEqual([(place, pairs) for place, pairs in places], [([one], [("p", "beam")]), ([two, rest], [("p", "footing")])])


class PublishedResultTests(unittest.TestCase):
    """Every published building must keep these promises."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.payloads = {path.parent.name: json.loads(path.read_text(encoding="utf-8")) for path in sorted(RESULTS.glob("*/results.json"))}

    def test_all_test_buildings_are_published(self) -> None:
        self.assertLessEqual({"medical_dental", "digitalhub", "duplex"}, set(self.payloads))

    def test_clinic_result_is_unchanged(self) -> None:
        summary = self.payloads["medical_dental"]["summary"]
        self.assertEqual([summary[key] for key in ("clashes_before", "clashes_after", "places_repaired", "places")], [233, 72, 91, 126])

    def test_table_matches_results(self) -> None:
        text = DOCUMENT.read_text(encoding="utf-8")
        self.assertIn(table(self.payloads), text)
        for payload in self.payloads.values():
            self.assertIn(payload["building"]["name"], text)

    def test_table_counts_come_from_the_results(self) -> None:
        file = {"schema": "IFC4", "program": "Tool 1", "segments": 10, "segments_read": 9, "links": {"ports": 3, "geometry": 2}, "services": {"unknown": 1, "drain": 9}}
        payload = {"building": {"name": "House", "files": {"a.ifc": file, "b.ifc": {**file, "segments": 0, "segments_read": 0, "links": {}, "services": {}}}},
                   "summary": {"clashes_before": 7, "clashes_after": 2, "places": 4, "places_repaired": 3}}
        self.assertEqual(table({"house": payload}).splitlines()[-1], "| House | Tool 1 | IFC4 | 9 of 10 (90 %) | 3 stored, 2 from positions | 1 | 7 | 2 | 3 of 4 |")

    def test_summary_matches_the_listed_places(self) -> None:
        for name, payload in self.payloads.items():
            with self.subTest(building=name):
                summary, places = payload["summary"], payload["places"]
                self.assertEqual(summary["places"], len(places))
                self.assertEqual(summary["places_repaired"], sum(place["status"] == "CLEARED" for place in places))
                self.assertTrue(all(place["original_clashes"] for place in places))
                self.assertEqual(summary["clashes_before"], sum(len(place["original_clashes"]) for place in places))
                self.assertLessEqual(summary["clashes_after"], sum(len(place["original_clashes"]) for place in places if place["status"] != "CLEARED"))
                self.assertFalse([item for item in payload["findings"] if item["level"] == "stop"])

    def test_repaired_places_are_clash_free_and_continuous(self) -> None:
        for name, payload in self.payloads.items():
            summary = payload["summary"]
            self.assertEqual((summary["new_pipe_clashes"], summary["new_pipe_to_new_pipe_clashes"]), (0, 0))
            for place in payload["places"]:
                with self.subTest(building=name, place=place["place_id"]):
                    self.assertIn(place["status"], ("CLEARED", "PARTLY_CLEARED", "NOT_CLEARED"))
                    self.assertEqual(place["status"] == "NOT_CLEARED", not place["new_pipes"])
                    self.assertEqual(place["status"] == "CLEARED", not place["reasons"])
                    if place["status"] == "NOT_CLEARED":
                        continue
                    # The full clearance is not demanded beside an end that cannot move, but nothing may touch.
                    self.assertGreater(1.0 if place["minimum_gap_m"] is None else place["minimum_gap_m"], 0.0)
                    for pipe in place["new_pipes"]:
                        steps = np.diff(np.array(pipe["points_m"]), axis=0)
                        self.assertTrue((np.linalg.norm(steps, axis=1) > 0).all())


if __name__ == "__main__":
    unittest.main()
