"""Tests for checking and repairing a folder of IFC files, and for the published results."""

from __future__ import annotations

import base64
from collections import defaultdict
from dataclasses import replace
import gzip
import json
import re
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import ifcopenshell
import ifcopenshell.guid
import numpy as np

from src import building_repair
from src.building_repair import (
    REASONS, RESULTS, Settings, _off_line, _solved_beside, default_output, describe, design_fault, explain, ends_in_equipment, find_clashes, group_places, inline_parts, inspect_building, load_building, load_settings, movable_network,
    outside_clashes, repair_building, surface_clashes, without_inside,
)
from src.building_viewer import page_data
from src.compatibility_table import DOCUMENT, load_results, numbers_only, table, without_ids
from src.drain_network import LEVEL
from src.mesh_detours import FixedEnd, Repair, box_mesh, tube_mesh
from src.mesh_routing import Port, inside_mesh, surface_distance
from src.slides import changed_ids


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

    def bar(self, kind: str, name: str, start: tuple[float, float, float], axis: tuple[float, float, float], length: float, width: float = 0.2):
        return self.add(kind, name, start, self.file.createIfcRectangleProfileDef("AREA", None, None, float(width), float(width)), axis, length)

    def beam(self, x: float, y: float = 0.0, z: float = 0.0):
        """A beam along Y that crosses the X axis at height 0."""
        return self.add("IfcBeam", "Beam", (x, y - 2, z), self.file.createIfcRectangleProfileDef("AREA", None, None, 0.2, 0.2), (0.0, 1.0, 0.0), 4.0)


class BuildingTestCase(unittest.TestCase):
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

    def valve_in_a_footing(self) -> None:
        pipes, structure = Model(), Model()
        pipes.pipe("Pipe Types:Cold Water:1", (0, 0, 0), 4.0)
        pipes.bar("IfcValve", "Ball Valve:1", (4, 0, 0), (1.0, 0.0, 0.0), 0.2, 0.16)
        pipes.pipe("Pipe Types:Cold Water:2", (4.2, 0, 0), 4.0)
        structure.bar("IfcFooting", "Footing", (4.1, 0, -0.3), (0.0, 0.0, 1.0), 0.5, 1.2)
        self.write("pipes.ifc", pipes)
        self.write("structure.ifc", structure)

    def building(self, *, beam_x: float = 2.0) -> None:
        pipes, structure = Model(), Model()
        pipes.pipe("Pipe Types:Cold Water:1", (0, 0, 0))
        structure.beam(beam_x)
        self.write("pipes.ifc", pipes)
        self.write("structure.ifc", structure)


class InspectBuildingTests(BuildingTestCase):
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

    def test_valve_in_a_footing_is_moved_with_its_pipe(self) -> None:
        self.valve_in_a_footing()
        report = self.inspect()
        found = find_clashes(report)
        self.assertEqual(sorted(report.elements[piece][0] for piece, _ in found.clashes), ["IfcFlowController", "IfcFlowSegment", "IfcFlowSegment"])
        result = repair_building(report, jobs=1)
        self.assertEqual([result["summary"][key] for key in ("clashes_before", "clashes_after", "places_repaired", "valves_moved", "new_pipe_clashes")], [3, 0, 1, 1, 0])
        part, = result["places"][0]["moved_parts"]
        self.assertEqual(report.elements[part["part_id"]][1], "Ball Valve:1")
        self.assertEqual(part["part_ids"], [part["part_id"]])
        self.assertEqual(np.shape(part["matrix"]), (3, 4))
        self.assertAlmostEqual(np.linalg.norm(np.subtract(*(part[key] for key in ("start_m", "end_m")))), 0.2, places=4)
        matrix = np.array(part["matrix"])
        new = report.elements[part["part_id"]][2] @ matrix[:, :3].T + matrix[:, 3]
        footing, = [item[2] for item in report.elements.values() if item[0] == "IfcFooting"]
        self.assertEqual(surface_clashes({"valve": new}, {"footing": footing}), {})

    def test_moved_valve_that_hits_something_is_withdrawn(self) -> None:
        """The final measurement looks at the valve itself, not only at the pipe through it."""
        self.valve_in_a_footing()
        report = self.inspect()
        place = lambda *items: replace(items[0], placed_parts=tuple(replace(part, triangles=box_mesh((3.9, -0.1, -0.1), (4.3, 0.1, 0.1))) for part in items[0].placed_parts))
        original = building_repair.repair_network
        with mock.patch.object(building_repair, "repair_network", lambda *args, **options: [place(item) for item in original(*args, **options)]):
            summary = repair_building(report, jobs=1)["summary"]
        self.assertEqual([summary[key] for key in ("repairs_withdrawn", "places_repaired", "new_pipe_clashes")], [1, 0, 0])
        self.assertEqual(summary["clashes_after"], summary["clashes_before"])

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
        self.assertNotIn("MERGED_COPY", [item.code for item in report.findings])  # nobody can say which of the two counts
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

    def test_old_ifc_version_is_named(self) -> None:
        self.building()
        path = self.folder / "pipes.ifc"
        path.write_text(path.read_text(encoding="utf-8").replace("'IFC4'", "'IFC2X2_FINAL'"), encoding="utf-8")
        text = self.assert_finding(self.inspect(), "stop", "OLD_IFC_VERSION")
        self.assertIn("IFC2X2_FINAL", text)
        self.assertIn("IFC4", text)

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


class InsulationTests(BuildingTestCase):
    def insulated(self, kind: str = "INSULATION") -> tuple[str, str]:
        model = Model()
        pipe = model.pipe("Pipe Types:Cold Water:1", (0, 0, 0))
        cover = model.add("IfcCovering", "Insulation", (0, 0, 0), model.file.createIfcCircleProfileDef("AREA", None, None, 0.09), (1.0, 0.0, 0.0), 4.0)
        cover.PredefinedType = kind
        model.file.createIfcRelCoversBldgElements(ifcopenshell.guid.new(), None, None, None, pipe, [cover])
        model.beam(2.0)
        self.write("pipes.ifc", model)
        return pipe.GlobalId, cover.GlobalId

    def test_insulation_is_read_with_its_pipe(self) -> None:
        pipe, cover = self.insulated()
        report = self.inspect()
        self.assertEqual(report.insulation, {cover: pipe})
        self.assertIn(cover, find_clashes(report).network.covers[pipe])

    def test_ceiling_is_no_insulation(self) -> None:
        self.insulated("CEILING")
        self.assertEqual(self.inspect().insulation, {})


class ReviewTests(BuildingTestCase):
    """Ways in which a real clash could disappear, or a wrong number be shown, without a message."""

    def files(self, **models: Model) -> None:
        for name, model in models.items():
            self.write(f"{name}.ifc", model)

    def clashes(self, settings: Settings = Settings()) -> int:
        return len(find_clashes(self.inspect(settings)).clashes)

    def test_drains_and_ducts_that_clash_are_counted_by_service(self) -> None:
        pipes, structure = Model(), Model()
        pipes.pipe("Pipe Types:Waste:1", (0, 0, 0))
        duct = pipes.bar("IfcDuctSegment", "Duct 1", (0, 1, 0), (1.0, 0.0, 0.0), 4.0)
        structure.beam(2)
        self.files(pipes=pipes, structure=structure)
        self.assertEqual(outside_clashes(self.inspect(), jobs=1), {"air": 1, "drain": 1})
        counts = lambda result: tuple(result["summary"][key] for key in ("clashes_before", "clashes_out_of_scope", "clashes_out_of_scope_by_service"))
        fixed = repair_building(self.inspect(Settings(move_ducts=False, move_drains=False)), jobs=1)
        self.assertEqual((counts(fixed), "ducts" in fixed), ((0, 2, {"air": 1, "drain": 1}), False))
        moved = repair_building(self.inspect(), jobs=1)
        self.assertEqual((counts(moved), moved["ducts"]["summary"]["clashes_before"], moved["drains"]["summary"]["clashes_before"]), ((0, 0, {}), 1, 1))
        still = repair_building(self.inspect(Settings(move_drains=False)), jobs=1)
        self.assertEqual((counts(still), "drains" in still), ((0, 1, {"drain": 1}), False))
        self.assertEqual([item["part_id"] for item in moved["ducts"]["clashes"]], [duct.GlobalId])

    def test_part_does_not_clash_with_itself_or_with_what_it_is_joined_to(self) -> None:
        pipes, more = Model(), Model()
        pipes.bar("IfcDuctFitting", "Duct 1", (0, 0, 0), (1.0, 0.0, 0.0), 1.0)
        pipes.bar("IfcDuctSegment", "Duct 2", (1, 0, 0), (1.0, 0.0, 0.0), 3.0)
        more.beam(8)
        self.files(pipes=pipes, structure=more)
        self.assertEqual(outside_clashes(self.inspect(), jobs=1), {})

    def test_crossing_of_two_cut_pipes_stays_in_the_count(self) -> None:
        first, second, structure = Model(), Model(), Model()
        first.pipe("Cold Water:a", (0, 0, 0), length=20)
        second.add("IfcPipeSegment", "Heating:b", (10, -3, 0.03), second.file.createIfcCircleProfileDef("AREA", None, None, 0.05), (0.0, 1.0, 0.0), 20.0)
        structure.beam(3)
        structure.bar("IfcBeam", "Beam", (8, 10, 0.03), (1.0, 0.0, 0.0), 4.0)
        structure.bar("IfcBuildingElementProxy", "Block", (10, 0, -1.5), (0.0, 0.0, 1.0), 3.0, width=3)
        self.files(a=first, b=second, structure=structure)
        payload = repair_building(self.inspect(), jobs=1)
        self.assertEqual((payload["summary"]["clashes_before"], payload["summary"]["places_repaired"], payload["summary"]["clashes_after"]), (3, 2, 1))

    def test_file_that_is_cut_off_stops(self) -> None:
        self.building()
        path = self.folder / "structure.ifc"
        path.write_bytes(path.read_bytes()[:-40])
        self.assertIn("structure.ifc", self.assert_finding(self.inspect(), "stop", "FILE_INCOMPLETE"))

    def test_shape_that_cannot_be_built_is_reported(self) -> None:
        self.building()
        structure = Model()
        structure.beam(2)
        structure.beam(3).Representation.Representations[0].Items[0].Depth = 0.0
        self.write("structure.ifc", structure)
        self.assertIn("1 IfcBeam", self.assert_finding(self.inspect(), "warning", "SHAPES_MISSING"))

    def test_two_parts_with_one_id_both_count(self) -> None:
        pipes, structure = Model(), Model()
        pipes.pipe("Pipe Types:Cold Water:1", (0, 0, 0))
        structure.beam(3).GlobalId = structure.beam(1).GlobalId
        self.files(pipes=pipes, structure=structure)
        self.assertEqual(self.clashes(), 2)
        self.assert_finding(self.inspect(), "warning", "REPEATED_IDS")

    def test_pipe_with_an_uncertain_joint_stays(self) -> None:
        pipes, structure = Model(), Model()
        main = pipes.pipe("Cold Water:main", (0, 0, 0), length=8)
        pipes.add("IfcPipeSegment", "Cold Water:branch", (4, 0.05, 0), pipes.file.createIfcCircleProfileDef("AREA", None, None, 0.03), (0.0, 1.0, 0.0), 3.0)
        structure.beam(2)
        self.files(pipes=pipes, structure=structure)
        report = self.inspect()
        self.assertIn(main.GlobalId, find_clashes(report).stuck)
        self.assert_finding(report, "info", "UNCERTAIN_JOINTS")
        payload = repair_building(report, jobs=1)
        self.assertEqual([place["reasons"] for place in payload["places"]], [["UNCERTAIN_JOINT"]])
        self.assertEqual(payload["summary"]["clashes_after"], 1)

    def test_older_merged_copy_of_several_files_does_not_clash_with_them(self) -> None:
        """Only a fifth of the merged file matches each single file, because it also holds the pipes of the other one."""
        north, south, merged, structure = Model(), Model(), Model(), Model()
        for model, far in ((north, 0), (south, 100)):
            for n in range(30):
                model.pipe(f"Heating:{far + n}", (0, far + n, 0))
                merged.pipe(f"Heating:{far + n}", (0 if n < 12 else 1, far + n, 0))
        merged.pipe("Heating:only here", (0, 50, 0))
        structure.beam(2, 50)
        self.files(a=north, b=south, merged=merged, structure=structure)
        self.assertEqual(self.clashes(), 1)  # the pipe that only the merged file has
        texts = [item.text for item in self.inspect().findings if item.code == "TWO_VERSIONS"]
        self.assertEqual([("a.ifc" in text, "18 more" in text) for text in texts], [(True, True), (False, True)])
        advice = self.assert_finding(self.inspect(), "warning", "MERGED_COPY")
        self.assertTrue(advice.startswith("merged.ifc holds another version of the pipes of a.ifc and b.ifc."))
        self.assertIn("leave it out", advice)

    def test_pipes_that_only_one_version_has_are_kept(self) -> None:
        first, second, structure = Model(), Model(), Model()
        for n in range(12):
            first.pipe(f"Cold Water:{n}", (0, n, 0))
            second.pipe(f"Cold Water:{n}", (0, n, 0))
        for n in range(6):
            second.pipe(f"Cold Water:new {n}", (0, n, 5))
        structure.beam(2, z=5)
        self.files(a=first, b=second, structure=structure)
        self.assertEqual(self.clashes(), 3)  # the pipes at 0, 1 and 2 m

    def test_same_beam_in_two_files_counts_once(self) -> None:
        self.building()
        again = Model()
        again.beam(2)
        self.write("architecture.ifc", again)
        report = self.inspect()
        self.assertEqual(len(find_clashes(report).clashes), 1)
        self.assert_finding(report, "warning", "DUPLICATE_PARTS")

    def test_clashes_without_a_cut_surface_are_found(self) -> None:
        for name, other in {
            "pipe inside a footing": lambda model: model.bar("IfcFooting", "Footing", (0, 0, -2), (0.0, 0.0, 1.0), 4.0, width=10),
            "pipe inside a duct": lambda model: model.bar("IfcDuctSegment", "Duct", (-1, 0, 0), (1.0, 0.0, 0.0), 6.0, width=0.4),
            "same line": lambda model: model.pipe("Heating:1", (1, 0, 0), length=6),
        }.items():
            with self.subTest(name):
                pipes, second = Model(), Model()
                pipes.pipe("Cold Water:1", (0, 0, 0))
                other(second)
                self.files(pipes=pipes, second=second)
                self.assertEqual(self.clashes(), 1)

    def test_fitting_inside_equipment_is_a_connection(self) -> None:
        pipes, second = Model(), Model()
        fitting = pipes.bar("IfcPipeFitting", "Heating elbow", (0, 0, 0), (1.0, 0.0, 0.0), 0.2, width=0.1)
        for start, axis in (((0.2, 0, 0), (1.0, 0.0, 0.0)), ((0, 0, 0), (-1.0, 0.0, 0.0))):
            pipes.add("IfcPipeSegment", "Heating:1", start, pipes.file.createIfcCircleProfileDef("AREA", None, None, 0.04), axis, 0.1)
        chiller = second.bar("IfcChiller", "Chiller", (-1, 0, 0), (1.0, 0.0, 0.0), 3.0, width=2)
        self.files(pipes=pipes, second=second)
        found = find_clashes(self.inspect())
        self.assertEqual(found.clashes, {})
        self.assertIn((fitting.GlobalId, chiller.GlobalId), found.connections)

    def chiller_with_a_pipe(self) -> tuple[list[str], str]:
        """Pipe a ends in a chiller, its elbow b also cuts the chiller; pipe c two links away cuts it too."""
        pipes, second = Model(), Model()
        circle = pipes.file.createIfcCircleProfileDef("AREA", None, None, 0.04)
        a = pipes.add("IfcPipeSegment", "Heating:a", (0.1, 0, 0), circle, (-1.0, 0.0, 0.0), 0.5)
        b = pipes.bar("IfcPipeFitting", "Heating elbow", (0.1, 0, 0), (1.0, 0.0, 0.0), 0.2, width=0.1)
        c = pipes.add("IfcPipeSegment", "Heating:c", (0.2, 0.05, 0), circle, (0.0, 1.0, 0.0), 3.0)
        chiller = second.bar("IfcChiller", "Chiller", (-1, 0, 0), (1.0, 0.0, 0.0), 1.15, width=0.4)
        second.bar("IfcChiller", "Other chiller", (-1, 1.5, 0), (1.0, 0.0, 0.0), 3, width=0.4)
        self.files(pipes=pipes, second=second)
        return [item.GlobalId for item in (a, b, c)], chiller.GlobalId

    def test_part_next_to_a_connection_is_a_connection(self) -> None:
        (a, b, _), chiller = self.chiller_with_a_pipe()
        found = find_clashes(self.inspect())
        self.assertLessEqual({(a, chiller), (b, chiller)}, found.connections)

    def test_pipe_through_equipment_is_a_clash(self) -> None:
        (_, _, c), _ = self.chiller_with_a_pipe()
        report = self.inspect()
        self.assertEqual([(piece, report.elements[name][1]) for piece, name in find_clashes(report).clashes], [(c, "Other chiller")])

    def test_pipe_that_ends_in_a_fixture_of_another_file_is_connected_to_it(self) -> None:
        pipes, second = Model(), Model()
        pipe = pipes.pipe("Pipe Types:Cold Water:1", (0, 0, 0), 4.0)
        tub = second.bar("IfcSanitaryTerminal", "Bath tub", (-0.3, 0, 0), (1.0, 0.0, 0.0), 0.4, 0.4)
        basin = second.bar("IfcSanitaryTerminal", "Basin", (1, 0, 0), (1.0, 0.0, 0.0), 0.4, 0.4)
        self.files(pipes=pipes, second=second)
        found = find_clashes(self.inspect())
        self.assertEqual((set(found.connections), set(found.clashes)), ({(pipe.GlobalId, tub.GlobalId)}, {(pipe.GlobalId, basin.GlobalId)}))
        self.assertEqual(found.network.connected, {pipe.GlobalId: {tub.GlobalId}})

    def test_cooling_pipe_that_ends_in_an_air_terminal_is_connected_to_it(self) -> None:
        """A chilled beam is an air terminal with pipes for cooling.  Nothing but heating and cooling is joined to one."""
        model = Model()
        ending = model.pipe("Pipe Types:Chilled Water:1", (0, 0, 0), 4.0)
        through = model.pipe("Pipe Types:Chilled Water:2", (-1, 0.1, 0), 5.0)
        water = model.pipe("Pipe Types:Cold Water:3", (0, -0.1, 0), 4.0)
        terminal = model.bar("IfcAirTerminal", "Chilled beam", (-0.5, 0, 0), (1.0, 0.0, 0.0), 0.6, 0.6)
        self.files(pipes=model)
        found = find_clashes(self.inspect())
        self.assertEqual(set(found.connections), {(ending.GlobalId, terminal.GlobalId)})
        self.assertEqual(set(found.clashes), {(through.GlobalId, terminal.GlobalId), (water.GlobalId, terminal.GlobalId)})

    def test_pipe_that_ends_on_the_face_of_equipment_is_connected_to_it(self) -> None:
        """Some programs let the pipe stop exactly where the equipment starts."""
        for gap in (-0.1, 0.0, 0.002):
            with self.subTest(gap=gap):
                model = Model()
                ending = model.pipe("Pipe Types:Chilled Water:1", (0.5 + gap, 0, 0), 4.0)
                along = model.pipe("Pipe Types:Chilled Water:2", (-1, 0.29, 0), 5.0)
                terminal = model.bar("IfcAirTerminal", "Chilled beam", (-0.5, 0, 0), (1.0, 0.0, 0.0), 1.0, 0.6)
                self.files(pipes=model)
                report = self.inspect()
                pairs = {(ending.GlobalId, terminal.GlobalId): (0.5, 0.0, 0.0), (along.GlobalId, terminal.GlobalId): (0.0, 0.29, 0.0)}
                joined = building_repair._connections(report, pairs, defaultdict(set))
                self.assertEqual(joined, {(ending.GlobalId, terminal.GlobalId)})

    def test_fitting_that_cuts_something_withdraws_the_repair(self) -> None:
        """The search is told that nothing is near the elbows; the final measurement still finds out."""
        self.building()
        report, real = self.inspect(), building_repair.repair_network
        beam = next(item[2] for item in report.elements.values() if item[0] == "IfcBeam")

        def careless(*args, **options):
            return [replace(item, fittings=(replace(item.fittings[0], triangles=beam + 0.01), *item.fittings[1:])) for item in real(*args, **options)]

        with mock.patch.object(building_repair, "repair_network", careless):
            summary = repair_building(report, jobs=1)["summary"]
        self.assertEqual([summary[key] for key in ("repairs_withdrawn", "places_repaired", "fittings", "new_pipe_clashes")], [1, 0, 0, 0])

    def test_wide_version_that_clashes_gives_way_to_the_one_before(self) -> None:
        self.building()
        report, real = self.inspect(), building_repair.repair_network
        wide = lambda *args, **options: [replace(item, new_pipes=((((0.5, 0, 0), (3.5, 0, 0)), 0.05),), narrow=item) for item in real(*args, **options)]
        today = repair_building(report, jobs=1)
        with mock.patch.object(building_repair, "repair_network", wide):
            result = repair_building(report, jobs=1)
        self.assertEqual(result, today)
        self.assertEqual(result["summary"]["repairs_withdrawn"], 0)

    def test_narrow_version_beside_a_wide_neighbour_is_not_lost(self) -> None:
        """The wide neighbour was laid around the wide version, and the narrow version touches it."""
        pipes, structure = Model(), Model()
        for y in (0, 1):
            pipes.pipe(f"Pipe Types:Cold Water:{y}", (0, y, 0), 6.0)
        structure.bar("IfcBeam", "Beam", (3, -3, 0), (0.0, 1.0, 0.0), 8, 0.2)
        self.files(pipes=pipes, structure=structure)
        report, real = self.inspect(), building_repair.repair_network
        today = repair_building(report, jobs=1)
        self.assertEqual(today["summary"]["places_repaired"], today["summary"]["places"])

        def widened(*args, **options):
            first, second = [item for item in real(*args, **options)][:2]
            return [replace(first, new_pipes=(*first.new_pipes, *second.new_pipes), narrow=first), replace(second, new_pipes=((((0.5, 0, 0), (3.5, 0, 0)), 0.05),), narrow=second)]

        with mock.patch.object(building_repair, "repair_network", widened):
            result = repair_building(report, jobs=1)
        self.assertEqual([result["summary"][key] for key in ("repairs_withdrawn", "clashes_after", "places_repaired")], [0, 0, today["summary"]["places_repaired"]])

    def test_result_lists_the_fittings(self) -> None:
        self.building()
        result = repair_building(self.inspect(), jobs=1)
        summary, place = result["summary"], result["places"][0]
        corners = sum(len(pipe["points_m"]) - 2 for pipe in place["new_pipes"])
        self.assertGreater(corners, 0)
        self.assertEqual([summary[key] for key in ("bends", "bends_removed", "bends_added", "fittings", "fittings_with_derived_size")], [corners, 0, corners, corners, corners])
        self.assertEqual({item["kind"] for item in place["fittings"]}, {"elbow"})
        note = f"{corners} of {corners} new fittings have a guessed size, because the building has no fitting of that size."
        self.assertIn(("info", "SIZES_GUESSED", note), [(item["level"], item["code"], item["text"]) for item in result["findings"]])
        self.assertIn(note, page_data(result, self.inspect())["findings"])
        shown, = page_data(result, self.inspect())["places"]
        self.assertEqual((len(shown["fittings"]), shown["bends"]), (corners, corners))
        self.assertGreater(shown["fittings"][0][1], place["fittings"][0]["radius_m"])

    def test_ground_drawn_as_a_part_does_not_stop_a_repair(self) -> None:
        self.building()
        ground = Model()
        ground.bar("IfcBuildingElementProxy", "Surface", (-20, 0, 0), (1.0, 0.0, 0.0), 40, 40)
        self.files(ground=ground)
        summary = repair_building(self.inspect(), jobs=1)["summary"]
        self.assertEqual([summary[key] for key in ("places_repaired", "new_pipe_clashes", "clashes_after")], [1, 0, 0])

    def test_result_does_not_depend_on_the_number_of_processes(self) -> None:
        pipes, structure = Model(), Model()
        for n in range(4):
            pipes.pipe(f"Pipe Types:Cold Water:{n}", (0, 0.3 * n, 0))
        structure.beam(1.0)
        structure.beam(3.0)
        self.files(pipes=pipes, structure=structure)
        one, two = (repair_building(self.inspect(), jobs=jobs) for jobs in (1, 2))
        self.assertGreater(one["summary"]["places_repaired"], 1)
        self.assertEqual(one, two)

    def test_unnamed_kinds_of_parts_are_described_by_their_name(self) -> None:
        self.building()
        ground = Model()
        part = ground.bar("IfcBuildingElementProxy", "Surface:12", (0, 5, 0), (1.0, 0.0, 0.0), 1, 1)
        self.files(ground=ground)
        self.assertEqual(describe(part.GlobalId, self.inspect()), "“Surface”")

    def test_faucet_type_on_the_type_object_counts(self) -> None:
        for kind, moved in (("FAUCET", 0), ("ISOLATING", 1)):
            with self.subTest(kind=kind):
                pipes, structure = Model(), Model()
                pipes.pipe("Pipe Types:Cold Water:1", (0, 0, 0), 4.0)
                valve = pipes.bar("IfcValve", "Mixing Valve 15 mm", (4, 0, 0), (1.0, 0.0, 0.0), 0.2, 0.16)
                pipes.pipe("Pipe Types:Cold Water:2", (4.2, 0, 0), 4.0)
                pipes.file.createIfcRelDefinesByType(ifcopenshell.guid.new(), RelatedObjects=[valve],
                                                     RelatingType=pipes.file.createIfcValveType(ifcopenshell.guid.new(), Name="Type", PredefinedType=kind))
                structure.bar("IfcFooting", "Footing", (4.1, 0, -0.3), (0.0, 0.0, 1.0), 0.5, 1.2)
                self.files(pipes=pipes, structure=structure)
                self.assertEqual(len(find_clashes(self.inspect()).network.inline), moved)

    def test_line_with_a_joint_inside_a_fixture_is_a_clash(self) -> None:
        pipes, second = Model(), Model()
        pipes.pipe("Pipe Types:Cold Water:1", (0, 0, 0), 2.0)
        pipes.pipe("Pipe Types:Cold Water:2", (2, 0, 0), 2.0)
        second.bar("IfcSanitaryTerminal", "Bath tub", (1.5, 0, 0), (1.0, 0.0, 0.0), 1.0, 0.6)
        self.files(pipes=pipes, second=second)
        found = find_clashes(self.inspect())
        self.assertEqual((len(found.clashes), found.connections), (2, frozenset()))

    def test_riser_that_grazes_connected_equipment_is_a_clash_of_its_own(self) -> None:
        """The riser beside the unit cuts into its casing, but the pipe that enters the unit stays a connection."""
        pipes, second = Model(), Model()
        inner = pipes.pipe("Pipe Types:Cold Water:1", (0.1, 0, 0), 1.0)
        elbow = pipes.bar("IfcPipeFitting", "Elbow", (-0.06, 0, 0), (1.0, 0.0, 0.0), 0.16, 0.2)
        riser = pipes.add("IfcPipeSegment", "Pipe Types:Cold Water:2", (0, 0, 0.1), pipes.file.createIfcCircleProfileDef("AREA", None, None, 0.05), (0.0, 0.0, 1.0), 2.0)
        second.bar("IfcSanitaryTerminal", "Bath tub", (0.04, 0, 0), (1.0, 0.0, 0.0), 2.0, 0.6)
        self.files(pipes=pipes, second=second)
        found = find_clashes(self.inspect())
        self.assertEqual(({piece for piece, _ in found.clashes}, {piece for piece, _ in found.connections}), ({riser.GlobalId}, {inner.GlobalId, elbow.GlobalId}))

    def test_pipe_that_ends_in_a_lamp_is_a_clash(self) -> None:
        pipes, second = Model(), Model()
        pipes.pipe("Pipe Types:Cold Water:1", (0, 0, 0), 2.0)
        second.bar("IfcLightFixture", "Lamp", (-0.3, 0, 0), (1.0, 0.0, 0.0), 0.5, 0.4)
        self.files(pipes=pipes, second=second)
        self.assertEqual(len(find_clashes(self.inspect()).clashes), 1)

    def test_repair_that_starts_in_connected_equipment_adds_no_clash(self) -> None:
        pipes, second, structure = Model(), Model(), Model()
        pipes.pipe("Pipe Types:Cold Water:1", (0, 0, 0), 4.0)
        second.bar("IfcSanitaryTerminal", "Bath tub", (-0.3, 0, 0), (1.0, 0.0, 0.0), 0.35, 0.4)
        structure.beam(0.8)
        self.files(pipes=pipes, second=second, structure=structure)
        summary = repair_building(self.inspect(), jobs=1)["summary"]
        self.assertEqual([summary[key] for key in ("places_repaired", "new_pipe_clashes", "clashes_after", "equipment_connections")], [1, 0, 0, 1])

    def test_results_mark_the_clashes_that_stay_open(self) -> None:
        pipes, structure = Model(), Model()
        pipes.pipe("Pipe Types:Cold Water:1", (0, 0, 0), 4.0)
        pipes.pipe("Pipe Types:Cold Water:2", (0, 5, 0), 4.0)
        structure.beam(2)
        structure.bar("IfcFooting", "Footing", (3.5, 5, 0), (1.0, 0.0, 0.0), 1.0, width=3)  # the pipe ends in it
        self.files(pipes=pipes, structure=structure)
        results = repair_building(self.inspect(), jobs=1)
        self.assertEqual({place["status"]: [clash["open"] for clash in place["original_clashes"]] for place in results["places"]}, {"CLEARED": [False], "NOT_CLEARED": [True]})
        self.assertEqual(results["summary"]["clashes_after"], 1)

    def test_rest_of_a_pipe_has_no_clash_that_the_pipe_did_not_have(self) -> None:
        """The tube that stands for the rest is a little wider than the drawn pipe, and can touch what the pipe only passes."""
        pipes, structure = Model(), Model()
        pipes.pipe("Pipe Types:Cold Water:1", (0, 0, 0), 6.0)
        structure.beam(4.5)
        structure.beam(0.8, z=-0.1508)  # its top is 0.8 mm below the pipe
        self.files(pipes=pipes, structure=structure)
        report = self.inspect()
        self.assertEqual(len(find_clashes(report).clashes), 1)
        summary = repair_building(report, jobs=1)["summary"]
        self.assertEqual([summary[key] for key in ("places_repaired", "new_pipe_clashes", "clashes_after")], [1, 0, 0])

    def test_elbow_may_touch_the_equipment_only_where_the_pipe_ends_in_it(self) -> None:
        pipes, second, structure = Model(), Model(), Model()
        pipes.pipe("Pipe Types:Cold Water:1", (0, 0, 0), 4.0)
        second.bar("IfcSanitaryTerminal", "Radiator", (-0.3, 0, 0), (1.0, 0.0, 0.0), 0.35, 0.4)
        structure.beam(0.8)
        self.files(pipes=pipes, second=second, structure=structure)
        report, real = self.inspect(), building_repair.repair_network
        for distance, withdrawn in ((0.1, 0), (0.5, 1)):
            touching = box_mesh((0.02, -0.06, -0.06), (0.15, 0.06, 0.06))

            def placed(*args, **options):
                item, = real(*args, **options)
                (points, radius), = item.new_pipes
                points = ((0.0, 0.0, 0.0), *points[1:]) if points[0][0] < points[-1][0] else (*points[:-1], (0.0, 0.0, 0.0))  # up to the radiator
                return [replace(item, new_pipes=((points, radius),), fittings=(replace(item.fittings[0], centre=(distance, 0.0, 0.0), triangles=touching), *item.fittings[1:]))]

            with self.subTest(distance=distance), mock.patch.object(building_repair, "repair_network", placed):
                summary = repair_building(report, jobs=1)["summary"]
                self.assertEqual((summary["repairs_withdrawn"], summary["places_repaired"]), (withdrawn, 1 - withdrawn))

    def test_published_pipes_have_no_piece_without_length(self) -> None:
        points = [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (1.0, 0.000003, 0.0), (1.0, 2.0, 0.0), (1.0, 2.000003, 0.0)]
        self.assertEqual(building_repair._rounded(points), [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [1.0, 2.0, 0.0]])

    def test_place_with_a_new_clash_is_not_called_repaired(self) -> None:
        """If the search were wrong, the final measurement must not let it pass."""
        self.building()
        report = self.inspect()
        original = building_repair.repair_network
        wrong = lambda *args, **options: [replace(item, new_pipes=((((0.5, 0, 0), (3.5, 0, 0)), 0.05),)) for item in original(*args, **options)]
        with mock.patch.object(building_repair, "repair_network", wrong):
            result = repair_building(report, jobs=1)
        summary, place = result["summary"], result["places"][0]
        self.assertEqual((summary["places_repaired"], summary["new_pipe_clashes"], summary["clashes_after"]), (0, 0, summary["clashes_before"]))
        self.assertEqual((place["status"], place["reasons"], place["new_pipes"], place["kept_pipes"], place["removed_ids"]), ("NOT_CLEARED", ["NEW_CLASH"], [], [], []))
        self.assertEqual(place["clearance_m"], None)
        self.assertIn("clash", result["places"][0]["explanation"])

    def test_repairs_of_one_pipe_are_withdrawn_together(self) -> None:
        """Two repairs cut the same pipe.  Without the first, the pieces it kept would be missing."""
        pipes, structure = Model(), Model()
        pipes.pipe("Pipe Types:Cold Water:1", (0, 0, 0), 12.0)
        structure.beam(3)
        structure.beam(9)
        self.files(pipes=pipes, structure=structure)
        report, original = self.inspect(), building_repair.repair_network
        self.assertEqual(repair_building(report, jobs=1)["summary"]["places_repaired"], 2)
        for bad in (0, 1):
            def wrong(*args, **options):
                repairs = original(*args, **options)
                points = ((repairs[bad].spots[0][0] - 1, 0, 0), (repairs[bad].spots[0][0] + 1, 0, 0))
                repairs[bad] = replace(repairs[bad], new_pipes=((points, 0.05),))
                return repairs
            with self.subTest(bad=bad), mock.patch.object(building_repair, "repair_network", wrong):
                summary = repair_building(report, jobs=1)["summary"]
                self.assertEqual((summary["places_repaired"], summary["new_pipe_clashes"], summary["clashes_after"]), (0, 0, 2))

    def test_moved_valve_that_cuts_its_own_pipe_is_noticed(self) -> None:
        self.valve_in_a_footing()
        report, original = self.inspect(), building_repair.repair_network
        def wrong(*args, **options):
            repair, = original(*args, **options)
            corner = max(repair.new_pipes[0][0][1:-1], key=lambda point: np.linalg.norm(np.subtract(point, repair.placed_parts[0].start)))
            far = box_mesh(np.subtract(corner, 0.07), np.add(corner, 0.07))
            return [replace(repair, placed_parts=(replace(repair.placed_parts[0], triangles=far),))]
        with mock.patch.object(building_repair, "repair_network", wrong):
            result = repair_building(report, jobs=1)
        self.assertEqual((result["summary"]["places_repaired"], result["summary"]["valves_moved"], result["places"][0]["reasons"]), (0, 0, ["NEW_CLASH"]))

    def test_open_sheet_has_no_inside(self) -> None:
        """Ground is often drawn as one surface without a bottom."""
        sheet, box = box_mesh((0, 0, 0), (4, 4, 1))[:4], box_mesh((0, 0, 0), (4, 4, 1))
        lid = box[np.ptp(box[:, :, 2], axis=1) == 0][:2]
        point = np.array([(1.2, 2.1, 0.5), (1.2, 2.1, -0.5), (1.2, 2.1, 1.5)])
        self.assertFalse(inside_mesh(point, without_inside(lid)).any())
        self.assertEqual(inside_mesh(point, without_inside(box)).tolist(), [True, False, False])
        self.assertFalse(inside_mesh(point, without_inside(sheet)).any())
        self.assertAlmostEqual(float(surface_distance(point[:1], without_inside(lid), 5.0)[0]), float(surface_distance(point[:1], lid, 5.0)[0]))

    def test_place_with_an_end_inside_a_footing_has_a_design_fault(self) -> None:
        """The pipe is joined to a sink that stands inside the footing: no route can clear it."""
        for depth, fault in ((0.3, "FIXED_END_IN_FOOTING"), (0.8, None)):
            with self.subTest(depth=depth):
                pipes, structure = Model(), Model()
                pipes.pipe("Pipe Types:Cold Water:1", (0, 0, 0), 5.0)
                pipes.bar("IfcSanitaryTerminal", "Sink", (-0.3, 0, 0), (1.0, 0.0, 0.0), 0.3, 0.2)
                structure.bar("IfcFooting", "Footing", (0.5, 0, -0.4), (0.0, 0.0, 1.0), 0.8, 1.2 if fault else 0.3)  # the smaller one leaves room for an elbow in front of it
                self.files(pipes=pipes, structure=structure)
                result = repair_building(self.inspect(), jobs=1)
                self.assertEqual([place["design_fault"] for place in result["places"]], [fault])
                self.assertEqual(result["summary"]["places_with_design_fault"], int(fault is not None))
                self.assertEqual([place["status"] for place in result["places"]], ["NOT_CLEARED" if fault else "CLEARED"])
                self.assertEqual([bool(place["explanation"]) for place in result["places"]], [fault is not None])

    def test_pipes_that_meet_end_to_end_across_files_do_not_clash(self) -> None:
        pipes, second = Model(), Model()
        pipes.pipe("Cold Water:1", (0, 0, 0))
        second.pipe("Cold Water:2", (4, 0, 0))
        self.files(pipes=pipes, second=second)
        self.assertEqual(self.clashes(), 0)

    def test_single_file_says_what_is_not_compared(self) -> None:
        pipes = Model()
        pipes.pipe("Cold Water:1", (0, 0, 0))
        pipes.beam(9)
        self.files(all=pipes)
        self.assert_finding(self.inspect(), "warning", "ONE_FILE")

    def test_damaged_cache_is_rebuilt(self) -> None:
        self.building()
        cache = self.folder / "cache"
        for _ in range(2):
            report = inspect_building(sorted(self.folder.glob("*.ifc")), Settings(), cache=cache, jobs=1)
            self.assertEqual(len(find_clashes(report).clashes), 1)
            for path in cache.iterdir():
                path.write_bytes(path.read_bytes()[:50])

    def test_pipe_joined_to_furniture_is_read(self) -> None:
        pipes = Model()
        pipe = pipes.pipe("Cold Water:1", (0, 0, 0))
        pipes.beam(9)
        sink = pipes.file.createIfcFurnishingElement(ifcopenshell.guid.new(), Name="Sink")
        ports = [pipes.file.createIfcDistributionPort(ifcopenshell.guid.new()) for _ in range(2)]
        for part, port in zip((pipe, sink), ports):
            pipes.file.createIfcRelNests(ifcopenshell.guid.new(), RelatingObject=part, RelatedObjects=[port])
        pipes.file.createIfcRelConnectsPorts(ifcopenshell.guid.new(), RelatingPort=ports[0], RelatedPort=ports[1])
        pipes.file.createIfcApplication(ApplicationDeveloper=pipes.file.createIfcOrganization(Name="Tool"), ApplicationFullName="Tool")
        self.files(pipes=pipes)
        report = self.inspect()
        self.assertFalse(report.stopped, report.findings)
        self.assertEqual(find_clashes(report).clashes, {})

    def test_ignored_files_and_wrong_settings_are_reported(self) -> None:
        self.building()
        self.assert_finding(self.inspect(Settings(files={"pipes.ifc": None})), "warning", "FILE_NOT_USED")
        self.assert_finding(self.inspect(Settings(clash_files=("strcture.ifc",))), "stop", "WRONG_SETTINGS")
        self.assert_finding(self.inspect(Settings(movable_kinds=("presure",))), "stop", "WRONG_SETTINGS")

    def test_folder_problems_have_a_message(self) -> None:
        empty = load_building(self.folder, None)
        self.assertEqual([item.code for item in empty.findings], ["NO_IFC_FILES"])
        self.assertEqual([item.code for item in load_building(self.folder / "missing", None).findings], ["NO_IFC_FILES"])
        (self.folder / "below").mkdir()
        (self.folder / "below" / "deep.ifc").write_text("")
        (self.folder / "packed.ifczip").write_text("")
        self.assertIn("deep.ifc, packed.ifczip", load_building(self.folder, None).findings[0].text)

    def test_own_folder_is_not_written_into_the_evidence(self) -> None:
        self.assertNotIn(RESULTS, default_output(Path("anywhere/duplex"), None).parents)


class ExplanationTests(unittest.TestCase):
    def why(self, *reasons: str, blocked: tuple[str, ...] = (), fault: str | None = None) -> str:
        return explain(reasons, blocked, fault)

    def test_every_reason_has_its_own_sentence(self) -> None:
        names = ("END_BLOCKED", "SEARCH_LIMIT", "NO_PATH_IN_REGION", "CLASH", "CLEARANCE", "NO_ROOM_FOR_VALVE", "VALVE_SIZE", "VALVE_IN_LOOP", "LEAVES_THE_GROUND", "NEW_CLASH", "NO_ROOM_FOR_TEE",
                 "UNCERTAIN_JOINT", "FITTING_ON_A_FIXED_PART", "FIXED_PART_AT_CLASH", "BESIDE_ANOTHER_REPAIR", "SINGLE_END", "LONGER_IN_WALL", "LONG_CROSSING", "BEND_INSIDE_WALL", "PORT_STUB_BLOCKED")
        for name in names:
            with self.subTest(name=name):
                self.assertNotIn("_", self.why(name))
                self.assertEqual(self.why(name), self.why("BRANCH_" + name))
        self.assertEqual(self.why("SOMETHING_NEW"), "No way round was found near the pipe.")

    def test_blocking_parts_are_named(self) -> None:
        self.assertIn("a footing", self.why("END_BLOCKED", blocked=("a footing",)))
        self.assertIn("a footing and another pipe", self.why("BRANCH_CLASH+CLEARANCE", blocked=("another pipe", "a footing", "a footing")))

    def test_design_fault_comes_first(self) -> None:
        self.assertIn("inside a beam", self.why(fault="FIXED_END_IN_BEAMSTANDARDCASE"))
        text = self.why("END_BLOCKED", blocked=("a footing",), fault="FIXED_END_IN_FOOTING")
        self.assertIn("fixed inside a footing", text)
        self.assertIn("design has to change", text)


class DesignFaultTests(unittest.TestCase):
    def setUp(self) -> None:
        self.elements = {"f": ("IfcFooting", "Footing", box_mesh((0, 0, 0), (1, 1, 1))), "w": ("IfcWall", "Wall", box_mesh((4, 0, 0), (5, 1, 1)))}

    def fault(self, x: float) -> str | None:
        return self.at((x, 0.5, 0.5), (0, 1, 0))

    def at(self, point, axis, allowed=lambda owner, name: False) -> str | None:
        return design_fault(Repair("NOT_CLEARED", frozenset({"p"}), fixed_ends=(FixedEnd(point, axis, 0.05, "p"),)), self.elements, ("IfcWall",), allowed)

    def test_end_inside_a_footing_is_a_design_fault(self) -> None:
        self.assertEqual(self.fault(0.5), "FIXED_END_IN_FOOTING")
        self.assertEqual(self.fault(1.03), "FIXED_END_IN_FOOTING")  # the pipe itself is 5 cm thick on each side

    def test_end_beside_a_footing_is_not(self) -> None:
        self.assertIsNone(self.fault(1.06))
        self.assertIsNone(self.fault(4.5))  # walls may be crossed
        self.assertIsNone(self.at((1.02, 0.5, 0.5), (1, 0, 0)))  # the pipe stops 2 cm in front of the footing

    def test_connection_is_not_a_design_fault(self) -> None:
        self.assertIsNone(self.at((0.5, 0.5, 0.5), (1, 0, 0), lambda owner, name: (owner, name) == ("p", "f")))


class PageTests(BuildingTestCase):
    def test_page_shows_the_valve_at_its_new_place(self) -> None:
        self.valve_in_a_footing()
        report = self.inspect()
        payload = repair_building(report, jobs=1)
        data = page_data(payload, report)
        group, = [item for item in data["groups"] if item["name"] == "moved"]
        vertices = np.frombuffer(gzip.decompress(base64.b64decode(group["v"])), dtype=np.int16).reshape(-1, 3) * data["scale"] + data["origin"]
        part, = payload["places"][0]["moved_parts"]
        np.testing.assert_allclose((vertices.min(axis=0) + vertices.max(axis=0)) / 2, np.add(part["start_m"], part["end_m"]) / 2, atol=0.01)
        self.assertEqual(data["places"][0]["valves"], 1)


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

    def test_fitting_with_a_clear_face_on_a_fixed_part_may_move_last(self) -> None:
        face = (Port((0, 0, 0), (1, 0, 0)), 0.02)
        network, stuck = movable_network(self.kinds, self.links, self.axes, self.centres, ("Hot Water",), faces={("adapter", "sink"): face, ("mixed", "waste"): face})
        self.assertEqual((set(network.fittings), set(network.faces), network.last), ({"tee", "adapter"}, {("adapter", "sink")}, {"adapter"}))
        self.assertEqual(stuck, {"cap"})

    def test_segment_without_an_exact_axis_stays(self) -> None:
        del self.axes["hot2"]
        network, stuck = movable_network(self.kinds, self.links, self.axes, self.centres, ("Hot Water",))
        self.assertNotIn("hot2", network.segments)
        self.assertIn("hot2", stuck)


class InlinePartTests(unittest.TestCase):
    """hot - f1 - valve - f2 - hot2, all on the X axis."""

    def setUp(self) -> None:
        self.axes = {"hot": ((0, 0, 0), (1, 0, 0), 0.02), "hot2": ((1.4, 0, 0), (3, 0, 0), 0.02)}
        self.kinds = {"hot": ("IfcFlowSegment", "pressure"), "hot2": ("IfcFlowSegment", "pressure"), "f1": ("IfcFlowFitting", "pressure"),
                      "f2": ("IfcFlowFitting", "pressure"), "valve": ("IfcFlowController", "pressure")}
        self.names = {"hot": "Pipe", "hot2": "Pipe", "f1": "Reducer", "f2": "Reducer", "valve": "M_Ball Valve - 50 mm:1"}
        self.meshes = {name: box_mesh((x, -0.05, -0.05), (x + d, 0.05, 0.05)) for name, x, d in (("f1", 1, 0.1), ("valve", 1.1, 0.2), ("f2", 1.3, 0.1))}
        self.links = [("hot", "f1"), ("f1", "valve"), ("valve", "f2"), ("f2", "hot2")]

    def parts(self):
        return inline_parts(self.kinds, self.names, self.links, self.axes, self.meshes)

    def network(self):
        centres = {name: (1.2, 0, 0) for name in self.meshes}
        return movable_network(self.kinds, self.links, self.axes, centres, ("pressure",), self.parts())

    def test_valve_and_its_reducers_become_one_part(self) -> None:
        body = self.parts()["valve"]
        self.assertEqual((set(body.members), body.radius_m), ({"valve", "f1", "f2"}, 0.02))
        self.assertEqual({body.start[0], body.end[0]}, {1, 1.4})
        self.assertEqual(len(body.triangles), 36)
        network, stuck = self.network()
        self.assertEqual((set(network.inline), stuck, network.last), ({"valve"}, set(), {"valve", "f1", "f2"}))

    def test_faucet_is_not_a_valve(self) -> None:
        for name in ("Lavatory Faucet:1", "Wasserhahn", "Faucet valve", "Brandschutzklappe", "Auslaufventil DN 15", "Zapfventil", ""):
            self.names["valve"] = name
            self.assertEqual(self.parts(), {}, name)
        self.assertEqual(self.network()[1], {"f1", "f2"})
        for name in ("Kugelhahn DN 10 - 50 - Gewinde", "Absperrventil allgemein", "Rückschlagklappe - Flansch"):
            self.names["valve"] = name
            self.assertEqual(set(self.parts()), {"valve"}, name)

    def test_valve_with_a_bend_on_it_stays(self) -> None:
        for start, end, radius in (((1.4, 0, 0), (1.4, 2, 0), 0.02), ((1.4, 0.05, 0), (3, 0.05, 0), 0.02), ((1.4, 0, 0), (3, 0, 0), 0.03)):
            self.axes["hot2"] = (start, end, radius)
            self.assertEqual(self.parts(), {})

    def test_valve_beside_a_pipe_that_stays_is_not_moved(self) -> None:
        self.kinds["hot2"] = ("IfcFlowSegment", "drain")
        network, stuck = self.network()
        self.assertEqual((network.inline, stuck), ({}, {"f1"}))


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
    def test_clash_is_gone_when_another_repair_replaced_the_other_pipe(self) -> None:
        pairs = [("stuck", "moved"), ("stuck", "cut"), ("stuck", "beam")]
        replaced = {"moved": ["1/new/0"], "cut": ["2/new/0", "2/kept/0"]}
        after = {frozenset(("stuck", "2/kept/0")), frozenset(("stuck", "beam"))}
        self.assertEqual(_solved_beside(pairs, replaced, after), {frozenset(("stuck", "moved"))})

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
        cls.published = load_results()
        cls.payloads = {name: payload for name, payload in cls.published.items() if not payload.get("numbers_only")}

    def test_all_test_buildings_are_published(self) -> None:
        self.assertLessEqual({"medical_dental", "digitalhub", "duplex"}, set(self.payloads))

    def test_clinic_result_is_the_documented_one(self) -> None:
        summary = self.payloads["medical_dental"]["summary"]
        self.assertEqual([summary[key] for key in ("clashes_before", "clashes_after", "places_repaired", "places")], [287, 15, 104, 110])

    def test_engineering_checks_are_published_with_their_sources(self) -> None:
        for name, payload in self.payloads.items():
            checks = payload["engineering"]
            with self.subTest(name):
                self.assertEqual(sum(checks["summary"]["issues"].values()), len(checks["issues"]))
                self.assertTrue(all(checks["sources"][item["source"]] and item["text"] for item in checks["issues"]))
                self.assertEqual(checks["summary"]["low_points"]["after"], len(payload["drains"]["low_points"]) if payload.get("drains") else 0)
                # Where a repair leaves less room for insulation than the design, the list says that it comes from the repair.
                named, room = sum(item["length_m"] for item in checks["issues"] if item["code"] == "NO_ROOM_FOR_INSULATION" and item["by_repair"]), checks["summary"]["insulation"]
                self.assertLessEqual(room["short_after_m"], room["short_before_m"] + named)

    def test_numbers_only_give_the_same_row_without_any_geometry(self) -> None:
        payload = self.payloads["medical_dental"]
        short = numbers_only(payload)
        self.assertEqual(table({"house": {**short, "readback": payload["readback"]}}), table({"house": payload}))
        self.assertEqual(sum(short["reasons"]["ducts"].values()), sum(bool(item["explanation"]) for item in payload["ducts"]["clashes"]))
        text = json.dumps(short)
        for word in ("position_m", "points_m", "part_id", "element_id", "removed_ids"):
            self.assertNotIn(word, text)

    def test_warnings_are_published_as_counts_without_ids(self) -> None:
        text = "IfcCovering {} belonged to the removed part {} and is left where it was."
        answer = {"ok": True, "warnings": [text.format("3uuSjyhYn84OgqGZfvyS7$", "103jakeo18YgDLWbI_0rA$"), text.format("3vz7CTvPTB7RC27CywJMNa", "3$w9XnjpX5gv5Yy7IHuczI"), "One file was skipped."]}
        self.assertEqual(without_ids(answer), {"ok": True, "warnings": ["2 x IfcCovering … belonged to the removed part … and is left where it was.", "1 x One file was skipped."]})
        for name, payload in self.published.items():
            if payload.get("numbers_only"):
                self.assertNotRegex(json.dumps({key: value for key, value in payload.items() if key != "building"}), r"(?<![\w$])[0-3][\w$]{21}(?![\w$])", name)

    def test_buildings_with_numbers_only_keep_the_promises_that_numbers_show(self) -> None:
        for name in sorted(self.published.keys() - self.payloads.keys()):
            payload = self.published[name]
            with self.subTest(name):
                summary, ducts, drains, answer = payload["summary"], payload["ducts"]["summary"], payload["drains"]["summary"], payload["readback"]
                self.assertEqual((summary["new_pipe_clashes"], summary["new_pipe_to_new_pipe_clashes"]), (0, 0))
                for part in (summary, ducts, drains):
                    self.assertLessEqual(part["clashes_after"], part["clashes_before"])
                self.assertEqual(sum(payload["reasons"]["places"].values()), summary["places"] - summary["places_repaired"])
                self.assertEqual(sum(payload["reasons"]["ducts"].values()), ducts["clashes_after"])
                self.assertEqual((answer["ok"], answer["clashes"], answer["drain_clashes"]), (True, summary["clashes_after"], drains["clashes_after"]))
                self.assertEqual(answer["duct_clashes"], ducts["clashes_after"] - drains["duct_clashes_solved"])
                self.assertEqual((answer["broken"], answer["open_ends"], answer["changed"], answer["second_program"]["differences"]), ([], [], [], []))
                self.assertNotIn("position_m", json.dumps(payload))

    def test_table_matches_results(self) -> None:
        text = DOCUMENT.read_text(encoding="utf-8")
        self.assertIn(table(self.published), text)
        for payload in self.published.values():
            self.assertIn(payload["building"]["name"], text)

    def test_table_counts_come_from_the_results(self) -> None:
        file = {"schema": "IFC4", "program": "Tool 1", "segments": 10, "segments_read": 9, "links": {"ports": 3, "geometry": 2}, "services": {"unknown": 1, "drain": 9}}
        payload = {"building": {"name": "House", "files": {"a.ifc": file, "b.ifc": {**file, "segments": 0, "segments_read": 0, "links": {}, "services": {}}}},
                   "summary": {"clashes_before": 7, "clashes_after": 2, "places": 4, "places_repaired": 3, "clashes_out_of_scope": 5, "clashes_of_unknown_service": 1}}
        self.assertEqual(table({"house": payload}).splitlines()[-1], "| House | Tool 1 | IFC4 | 9 of 10 (90 %) | 3 stored, 2 from positions | 1 | 7 | 2 | 3 of 4 | 0 | 0 | 0 | 0 | no drains | not checked | 6 | not written |")
        payload["engineering"] = {"summary": {"insulation": {"checked_m": 90.4, "short_before_m": 30, "short_after_m": 20.2}, "hangers": {"planned": 12, "missing_after_m": 3.1}}}
        self.assertIn("| insulation too tight on 20 of 90 m, before 30 m; 12 hangers planned, no place on 3 m |", table({"house": payload}))
        payload["readback"] = {"ok": True, "clashes": 2, "new_parts": 9, "second_program": {"program": "web-ifc 1"}}
        self.assertTrue(table({"house": payload}).endswith("| 6 | 9 new parts, 2 clashes, also opened in web-ifc 1 |"))
        moved = {**payload, "ducts": {"summary": {"clashes_before": 8, "clashes_after": 3}}, "readback": {**payload["readback"], "moved_ducts": 5, "duct_clashes": 3}}
        self.assertTrue(table({"house": moved}).endswith("| 8 | 3 | 0 | 0 | no drains | insulation too tight on 20 of 90 m, before 30 m; 12 hangers planned, no place on 3 m | 6 | 9 new parts, 2 clashes, 5 ducts changed or added, 3 duct clashes, also opened in web-ifc 1 |"))
        wet = {**payload, "drains": {"summary": {"clashes_before": 5, "clashes_after": 1, "length_m": 20.4, "length_with_fall_before_m": 3.2, "length_with_fall_after_m": 18.6}}, "readback": {**payload["readback"], "moved_drains": 7, "drain_clashes": 1}}
        self.assertTrue(table({"house": wet}).endswith("| 0 | 0 | 5 | 1 | 19 of 20 m, before 3 m | insulation too tight on 20 of 90 m, before 30 m; 12 hangers planned, no place on 3 m | 6 | 9 new parts, 2 clashes, 7 drains changed or added, 1 drain clashes, also opened in web-ifc 1 |"))
        self.assertTrue(table({"house": {**payload, "readback": {**payload["readback"], "ok": False}}}).endswith("| check failed |"))

    def test_written_files_match_the_results(self) -> None:
        offsets = lambda results: sum(len(slide["offsets"]) for slide in results["slides"])
        for name, payload in self.payloads.items():
            with self.subTest(name):
                answer = payload["readback"]
                self.assertTrue(answer["ok"])
                self.assertEqual(answer["clashes"], payload["summary"]["clashes_after"])
                drains = payload["drains"]
                self.assertEqual(answer["duct_clashes"], payload["ducts"]["summary"]["clashes_after"] - drains["summary"]["duct_clashes_solved"])
                self.assertEqual(answer["drain_clashes"], drains["summary"]["clashes_after"])
                self.assertEqual(answer["moved_drains"], len(changed_ids(drains)) + 2 * (len(drains["drops"]) + offsets(drains)) + 4 * len(drains["sidesteps"]))
                ducts = payload["ducts"]
                self.assertEqual(answer["moved_ducts"], len(changed_ids(ducts)) + 2 * (len(ducts["offsets"]) + offsets(ducts)))  # each offset adds itself and the straight piece behind it
                self.assertEqual((answer["broken"], answer["open_ends"], answer["changed"], answer["second_program"]["differences"]), ([], [], [], []))

    def test_every_duct_clash_is_solved_or_explained(self) -> None:
        clinic = self.payloads["medical_dental"]["ducts"]
        self.assertEqual([clinic["summary"][key] for key in ("clashes_before", "clashes_after")], [768, 38])
        # Moving drains solves more of them.  Pipes, ducts and drains together must not get worse (a drain in a duct counts for both here).
        whole = self.payloads["medical_dental"]
        ducts = clinic["summary"]["clashes_after"] - whole["drains"]["summary"]["duct_clashes_solved"]
        self.assertLessEqual(ducts, 32)
        self.assertLessEqual(whole["summary"]["clashes_after"] + ducts + whole["drains"]["summary"]["clashes_after"], 103)
        structure = [item for item in clinic["clashes"] if not item["class"].startswith("IfcFlow")]
        self.assertEqual((len(structure), sum(bool(item["reason"]) for item in structure)), (728, 25))
        for name, payload in self.payloads.items():
            with self.subTest(building=name):
                ducts, policy = payload["ducts"], payload["ducts"]["policy"]
                summary = ducts["summary"]
                self.assertEqual(summary["clashes_before"], len(ducts["clashes"]))
                left = [item for item in ducts["clashes"] if item["reason"]]
                self.assertEqual(summary["clashes_after"], len(left))
                self.assertTrue(all(item["explanation"].endswith(".") for item in left))
                heights = [stretch[2] for item in ducts["moved"] for stretch in item["stretches"]]
                self.assertLessEqual(max(map(abs, heights), default=0), policy["farthest_m"] + 1e-9)
                self.assertNotIn("air", payload["summary"]["clashes_out_of_scope_by_service"])
                for results in (ducts, payload["drains"]):
                    self.assertEqual(results["summary"]["slides"], len(results["slides"]))
                    self.assertLessEqual(max((slide["shift_m"] for slide in results["slides"]), default=0), results["policy"]["farthest_m"] + 1e-9)

    def test_every_drain_clash_is_solved_or_explained(self) -> None:
        for name, payload in self.payloads.items():
            with self.subTest(building=name):
                drains = payload["drains"]
                summary, policy = drains["summary"], drains["policy"]
                left = [item for item in drains["clashes"] if item["reason"]]
                self.assertEqual((summary["clashes_before"], summary["clashes_after"]), (len(drains["clashes"]), len(left)))
                self.assertTrue(all(item["explanation"].endswith(".") for item in left))
                self.assertGreaterEqual(summary["length_with_fall_after_m"], summary["length_with_fall_before_m"])
                self.assertEqual(summary["low_points_after"], len(drains["low_points"]))
                known = {item["part_id"]: item for item in drains["falls"]}
                for item in known.values():
                    self.assertTrue(item["verdict"] != "ok" or item["after"] >= item["needed"] - LEVEL, item)
                    self.assertFalse(item["before"] is not None and item["after"] is not None and item["after"] < min(item["before"], item["needed"]) - 1e-4, item)  # no drain gets flatter
                self.assertTrue(policy["least_fall_source"])
        clinic = self.payloads["medical_dental"]["drains"]["summary"]
        self.assertEqual((clinic["clashes_before"], clinic["length_m"]), (168, 668.47))  # ducts that moved solved 10 others
        self.assertLessEqual(clinic["clashes_after"], 56)
        self.assertGreater(clinic["length_with_fall_after_m"], 550)

    def test_summary_matches_the_listed_places(self) -> None:
        for name, payload in self.payloads.items():
            with self.subTest(building=name):
                summary, places = payload["summary"], payload["places"]
                self.assertEqual(summary["places"], len(places))
                self.assertEqual(summary["places_repaired"], sum(place["status"] == "CLEARED" for place in places))
                self.assertTrue(all(place["original_clashes"] for place in places))
                self.assertEqual(summary["clashes_before"], sum(len(place["original_clashes"]) for place in places))
                moved = {part for place in places if place["status"] == "CLEARED" for part in place["removed_ids"]}
                left = [clash for place in places if place["status"] != "CLEARED" for clash in place["original_clashes"]]
                beside = len(left) - summary["clashes_solved_by_ducts"] - summary["clashes_solved_by_drains"] - summary["clashes_after"]  # gone because a neighbour was repaired
                self.assertLessEqual(0, beside)
                self.assertLessEqual(beside, sum(bool({clash["part_id"], clash["element_id"]} & moved) for clash in left))
                told = [int(number) for place in places for number in re.findall(r"(\d+) of these clashes went away because another pipe was moved", place["explanation"])]
                self.assertEqual(sum(told), beside)
                self.assertFalse([item for item in payload["findings"] if item["level"] == "stop"])

    def test_every_place_is_repaired_or_explained(self) -> None:
        """Stage 2 is done when no place is left without a repair or a reason that a person can act on."""
        for name, payload in self.payloads.items():
            for place in payload["places"]:
                with self.subTest(building=name, place=place["place_id"]):
                    if place["status"] == "CLEARED":
                        self.assertEqual((place["reasons"], place["design_fault"], place["explanation"]), ([], None, ""))
                        continue
                    self.assertTrue(place["reasons"])
                    self.assertLessEqual({word for reason in place["reasons"] for word in reason.removeprefix("BRANCH_").split("+")}, set(REASONS))
                    self.assertTrue(place["explanation"].endswith("."))
                    if place["design_fault"]:
                        self.assertIn("design has to change", place["explanation"])
            self.assertEqual(payload["summary"]["places_with_design_fault"], sum(place["design_fault"] is not None for place in payload["places"]))
            self.assertEqual(payload["summary"]["valves_moved"], sum(len(place["moved_parts"]) for place in payload["places"]))

    def test_moved_valves_keep_their_shape_and_sit_on_a_new_pipe(self) -> None:
        for name, payload in self.payloads.items():
            for place in payload["places"]:
                for part in place["moved_parts"]:
                    with self.subTest(building=name, part=part["part_id"]):
                        matrix = np.array(part["matrix"])
                        np.testing.assert_allclose(matrix[:, :3] @ matrix[:, :3].T, np.eye(3), atol=1e-4)
                        self.assertAlmostEqual(float(np.linalg.det(matrix[:, :3])), 1.0, places=3)
                        for end in (part["start_m"], part["end_m"]):
                            gaps = [_off_line(np.array(end), *leg) for pipe in place["new_pipes"] for leg in zip(pipe["points_m"], pipe["points_m"][1:])]
                            self.assertLess(min(gaps), 0.002)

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
