import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import ifcopenshell
import ifcopenshell.util.element

from src.building_repair import Settings, ifc_files, inspect_building, repair_building
from src.ifc_export import export_building, main, write_file
from src.ifc_readback import _compare_parts, _wrong_insulation, box_differences, new_parts, read_back, read_written, second_program
from src.insulation import cut_by, middle_points
from src.mesh_detours import box_mesh, tube_mesh
from tests.test_drain_network import Drains
from tests.test_ifc_export import Model, fitting, place


class InsulationTests(unittest.TestCase):
    """A pipe that went to a valve through a bend was replaced, and its insulation with it."""

    def reports(self):
        before, after = Drains(), Drains()
        for building in (before, after):
            building.part("valve", "IfcFlowController", (1, -0.1, -0.1), (1.2, 0.1, 0.1), "heating")
            building.part("filter", "IfcFlowTreatmentDevice", (0.4, 0.06, -0.1), (0.6, 0.2, 0.1), "air")
        before.pipe("old", (0, 0, 0), (0.9, 0, 0), 0.05, "heating")
        before.pipe("short", (0.9, 0, 0), (1, 0, 0), 0.05, "heating")
        before.link("old", "short", "valve")
        return before, after

    def wrong(self, before, after, place):
        after.pipe("new", (0, 0, 0), (0.98, 0, 0), 0.05, "heating")
        after.body("cover", "IfcCovering", tube_mesh([(0, 0, 0), (1.02, 0, 0)], 0.07))
        after.report.insulation["cover"] = "new"
        place = {"place_id": 7, "removed_ids": ["old"], "kept_pipes": [], **place}
        return _wrong_insulation(before.report, after.report, {"new"}, {"new": place})

    def test_only_parts_that_the_old_pipe_did_not_lead_to_are_cut(self) -> None:
        self.assertEqual(self.wrong(*self.reports(), {}), ["The insulation cover cuts into filter."])

    def test_rest_of_a_pipe_keeps_its_insulation(self) -> None:
        self.assertEqual(self.wrong(*self.reports(), {"kept_pipes": [{"points_m": [[0, 0, 0], [0.98, 0, 0]], "radius_m": 0.025}]}), [])

    def test_writer_leaves_out_insulation_that_only_just_cuts(self) -> None:
        points = middle_points([((0, 0, 0), (0.5, 0, 0))])
        edge = lambda away: box_mesh((0.249, away, -0.1), (0.251, 1, 0.1))  # a thin edge between two points that were measured
        self.assertEqual([cut_by(edge(away), 0.03, points) for away in (0.0295, 0.0305)], [True, False])


class ReadbackTests(unittest.TestCase):
    """A pipe that runs through a beam is repaired, written and read again."""

    @classmethod
    def setUpClass(cls) -> None:
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.root = Path(folder.name)
        source = cls.root / "in"
        source.mkdir()
        cls.build(source)

    @classmethod
    def build(cls, source: Path, gap: float = 0.0) -> None:
        """Write, repair and export the building.  With a gap the first pipe is drawn too short, as some valves are."""
        model = Model("IFC4")
        parts = [model.pipe((0, 0, 0), (1 - gap, 0, 0)), model.pipe((1, 0, 0), (5, 0, 0)), model.pipe((5, 0, 0), (6, 0, 0))]
        model.join(parts[0], parts[1])
        model.join(parts[1], parts[2])
        cls.neighbour = parts[0].GlobalId
        same = model.guid()
        parts[2].GlobalId = same  # the beam of the other file, which is read first, has the same id
        model.close()
        model.file.write(str(source / "pipes.ifc"))
        beams = Model("IFC4")
        beams.add("IfcBeam", "Beam", (3, -1, 0), (3, 1, 0), 0.1)
        beams.parts[0].GlobalId = same
        beams.close()
        beams.file.write(str(source / "beams.ifc"))
        settings = Settings(name="test", files={path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in source.iterdir()})
        cls.original = inspect_building(ifc_files(source), settings, cache=None, jobs=1)
        cls.results = repair_building(cls.original, jobs=1)
        cls.written = cls.root / "out"
        cls.findings = export_building(source, cls.results, cls.written, cls.original)

    def check(self, change=None, file="pipes.ifc"):
        with tempfile.TemporaryDirectory() as folder:
            for path in self.written.iterdir():
                (Path(folder) / path.name).write_bytes(path.read_bytes())
            if change:
                model = ifcopenshell.open(str(Path(folder) / file))
                change(model)
                model.write(str(Path(folder) / file))
            written = read_written(Path(folder), self.original.settings, cache=None, jobs=1)
            return read_back(self.original, self.results, written, self.root / "in", Path(folder))

    def test_exported_repair_passes(self) -> None:
        self.assertEqual((self.results["summary"]["clashes_before"], self.results["summary"]["clashes_after"], self.findings), (1, 0, []))
        found = self.check()
        self.assertEqual((found.clashes, found.expected_clashes, found.broken, found.open_ends, found.changed), (0, 0, (), (), ()))
        self.assertTrue(found.ok)
        self.assertGreater(found.new_parts, 5)
        self.assertEqual(found.wrong, ())

    def new(self, model, kind="IfcPipeSegment"):
        return [part for part in model.by_type(kind) if part.GlobalId not in self.original.elements]

    def test_missing_port_connection_is_found(self) -> None:
        """The parts still touch, so the positions alone would say that all is well."""
        def cut(model) -> None:
            for link in model.by_type("IfcRelConnectsPorts"):
                model.remove(link)
        found = self.check(cut)
        self.assertTrue(found.broken)
        self.assertFalse(found.ok)

    def check_gap(self, change=None):
        """The same with a first pipe that ends 35 mm before the pipe that it is connected to."""
        with tempfile.TemporaryDirectory() as folder:
            other = type("Other", (ReadbackTests,), {"root": Path(folder)})
            (other.root / "in").mkdir()
            other.build(other.root / "in", gap=0.035)
            return ReadbackTests.check(other(), change), other.neighbour

    def test_lost_connection_to_a_part_that_is_drawn_too_short_is_found(self) -> None:
        def cut(model) -> None:
            for link in model.by_type("IfcRelConnectsPorts"):
                owners = [ifcopenshell.util.element.get_nest(port) for port in (link.RelatingPort, link.RelatedPort)]
                if any(owner.is_a("IfcPipeSegment") and owner.Name.endswith(":0") for owner in owners):
                    model.remove(link)
        self.assertTrue(self.check_gap()[0].ok)
        found, neighbour = self.check_gap(cut)
        self.assertEqual(found.broken, (neighbour,))
        self.assertFalse(found.ok)

    def test_wrong_width_is_found(self) -> None:
        def thin(model) -> None:
            for part in (*self.new(model), *self.new(model, "IfcPipeFitting")):
                part.Representation.Representations[0].Items[0].SweptArea.Radius *= 0.8
        found = self.check(thin)
        fittings = len(self.results["places"][0]["fittings"])
        self.assertEqual(sum("not part of the reported route" in text for text in found.wrong), found.new_parts - 1)  # the cut pipe is as it was
        self.assertEqual(sum("missing" in text for text in found.wrong), fittings)
        self.assertFalse(found.ok)

    def test_part_that_is_written_twice_is_found(self) -> None:
        def double(model) -> None:
            for part in (self.new(model)[0], self.new(model, "IfcPipeFitting")[0]):
                copy = ifcopenshell.util.element.copy(model, part)
                copy.ObjectPlacement, copy.Representation = part.ObjectPlacement, part.Representation
                model.by_type("IfcRelContainedInSpatialStructure")[0].RelatedElements += (copy,)
        wrong = self.check(double).wrong
        self.assertEqual([sum(text in item for item in wrong) for text in ("is there twice", "lies on another new pipe")], [1, 1])

    def test_part_without_storey_type_or_system_is_found(self) -> None:
        for kind, word in (("IfcRelContainedInSpatialStructure", "storey"), ("IfcRelDefinesByType", "type"), ("IfcRelAssignsToGroup", "system")):
            def lose(model) -> None:
                name = self.new(model)[0].GlobalId
                for relation in model.by_type(kind):
                    side = "RelatedElements" if "Contained" in kind else "RelatedObjects"
                    setattr(relation, side, [part for part in getattr(relation, side) if part.GlobalId != name])
            with self.subTest(word):
                found = self.check(lose)
                self.assertEqual(len(found.wrong), 1)
                self.assertIn(word, found.wrong[0])

    def test_pipe_at_a_very_short_elbow_is_not_taken_for_the_elbow(self) -> None:
        """The rim of the pipe touches both end planes of the elbow."""
        for turn in (0.03, 0.035, 0.04, 0.0416, 0.0433, 0.0462, 0.049, 0.1):
            with self.subTest(turn):
                model = Model("IFC4")
                pipe = model.pipe((0, 0, 0), (3, 0, 0))
                at = model.at
                item = place([[at((0, 0, 0)), at((1, 0, 0)), at((1, 0, 1))]], [fitting("elbow", at((1, 0, 0)), at((1 - turn, 0, 0)), at((1, 0, turn)))])
                item["removed_ids"] = [pipe.GlobalId]
                model.close()
                write_file(model.file, [item], model.report(), "test")
                written = model.report()
                self.assertEqual(_compare_parts({"places": [item]}, written, set(written.elements))[0], [])
                pipes = {name for name, (kind, _, _) in written.elements.items() if "Fitting" not in kind}
                self.assertEqual([text.split(" ")[1] for text in _compare_parts({"places": [item]}, written, pipes)[0]], ["elbow"])

    def test_tee_beside_an_elbow_is_told_from_it_in_any_order(self) -> None:
        """The body of the tee also ends where the elbow ends, so the first match can be the wrong one."""
        model = Model("IFC4")
        pipe, at = model.pipe((0, 0, 0), (3, 0, 0), radius=0.03016), model.at
        corner, branch = (1, 0, 0), (1.07454, 0, 0)
        elbow = fitting("elbow", at(corner), at((1.0258, 0, 0)), at((1, 0, -0.0258)), radius=0.03016)
        tee = fitting("tee", at(branch), at((1.12328, 0, 0)), at((1.0258, 0, 0)), at((1.07454, 0.04875, 0)), radius=0.03016)
        item = place([[at((2, 0, 0)), at(corner), at((1, 0, -1))]], [{**part, "body_radius_m": 0.03016} for part in (elbow, tee)], radius=0.03016)
        item["new_pipes"].append({"radius_m": 0.0167, "points_m": [list(at((1.07454, 1, 0))), list(at(branch))]})
        item["removed_ids"] = [pipe.GlobalId]
        model.close()
        write_file(model.file, [item], model.report(), "test")
        written = model.report()
        bodies = sorted((kind, name) for name, (kind, _, _) in written.elements.items())
        for order in (bodies, bodies[::-1]):
            for first, second in (("elbow", "tee"), ("tee", "elbow")):
                with self.subTest(first=first, order=order[0]):
                    renamed = mock.Mock(elements={f"{n}": written.elements[name] for n, (_, name) in enumerate(order)})
                    parts = {"elbow": elbow, "tee": tee}
                    listed = {**item, "fittings": [{**parts[kind], "body_radius_m": 0.03016} for kind in (first, second)]}
                    self.assertEqual(_compare_parts({"places": [listed]}, renamed, set(renamed.elements))[0], [])

    def test_missing_elbow_is_found(self) -> None:
        found = self.check(lambda model: model.remove(model.by_type("IfcPipeFitting")[0]))
        self.assertFalse(found.ok)
        self.assertTrue(found.broken and found.open_ends)

    def test_pipe_that_ends_short_is_found(self) -> None:
        """Its ports still say that it is connected."""
        def shorten(model) -> None:
            pipe = max((part for part in model.by_type("IfcPipeSegment") if part.GlobalId not in self.original.elements), key=lambda part: part.Representation.Representations[0].Items[0].Depth)
            solid = pipe.Representation.Representations[0].Items[0]
            solid.Depth = solid.Depth - 60
        found = self.check(shorten)
        self.assertFalse(found.ok)
        self.assertTrue(found.open_ends)

    def test_new_clash_is_found(self) -> None:
        def grow(model) -> None:
            model.by_type("IfcBeam")[0].Representation.Representations[0].Items[0].SweptArea.Radius = 800.0
        found = self.check(grow, "beams.ifc")
        self.assertGreater(found.clashes, found.expected_clashes)
        self.assertFalse(found.ok)

    def test_moved_neighbour_is_found(self) -> None:
        def shift(model) -> None:
            point = model.by_guid(self.neighbour).ObjectPlacement.RelativePlacement.Location
            point.Coordinates = (point.Coordinates[0] - 5, *point.Coordinates[1:])
        found = self.check(shift)
        self.assertEqual(found.changed, (self.neighbour,))
        self.assertFalse(found.ok)

    def test_box_that_differs_in_the_second_program_is_reported(self) -> None:
        written = read_written(self.written, self.original.settings, cache=None, jobs=1)
        names = new_parts(self.original, self.results, written)
        boxes = {name: [written.elements[name][2].min(axis=(0, 1)).tolist(), written.elements[name][2].max(axis=(0, 1)).tolist()] for name in names}
        self.assertEqual(box_differences(boxes, written, names), [])
        one, two, *_ = sorted(names)
        boxes[one][0][2] -= 0.01
        del boxes[two]
        self.assertEqual([text.split(" ")[0] for text in box_differences(boxes, written, names)], [one, two])

    def test_command_exports_and_checks(self) -> None:
        with tempfile.TemporaryDirectory() as folder, mock.patch("builtins.print") as printed:
            results = Path(folder) / "results.json"
            results.write_text(json.dumps(self.results))
            command = ["ifc_export", str(self.root / "in"), "--results", str(results), "--output", str(Path(folder) / "ifc")]
            with mock.patch("sys.argv", command):
                self.assertEqual(main(), 0)
                self.assertEqual(main(), 2)  # the folder is not empty any more
            answer = json.loads((Path(folder) / "ifc_readback.json").read_text())
            self.assertEqual((answer["ok"], answer["clashes"], answer["broken"], answer["second_program"]), (True, 0, [], None))
            self.assertIn("already holds files", str(printed.call_args_list[-1]))

    def test_command_refuses_before_it_reads_the_building(self) -> None:
        with tempfile.TemporaryDirectory() as folder, mock.patch("builtins.print") as printed, mock.patch("src.ifc_export.load_building") as load:
            results, broken = Path(folder) / "results.json", Path(folder) / "broken.json"
            results.write_text(json.dumps(self.results))
            broken.write_text("{")
            command = ["ifc_export", str(self.root / "in"), "--output", str(Path(folder) / "ifc"), "--results"]
            for extra, text in (([str(broken)], "not a results file"), ([str(results), "--web-ifc", folder], "web-ifc"), ([str(Path(folder) / "none.json")], "none.json"),
                                ([str(results), "--output", str(results)], "is a file"), ([str(results), "--output", str(self.root / "in")], "already holds files")):
                with self.subTest(text), mock.patch("sys.argv", [*command, *extra]):
                    self.assertEqual(main(), 2)
                    self.assertIn(text, str(printed.call_args_list[-1]))
            load.assert_not_called()

    def test_second_program_opens_every_file(self) -> None:
        with tempfile.TemporaryDirectory() as folder, mock.patch("subprocess.run") as run:
            (Path(folder) / "package.json").write_text('{"version": "1"}')
            run.return_value.stdout = '{"boxes": {}}'
            written = read_written(self.written, self.original.settings, cache=None, jobs=1)
            answer = second_program(self.written, Path(folder), written, set())
        self.assertEqual((answer["files"], run.call_count), (["beams.ifc", "pipes.ifc"], 2))


if __name__ == "__main__":
    unittest.main()
