import hashlib
import tempfile
import unittest
from pathlib import Path

import ifcopenshell
import ifcopenshell.util.element

from src.building_repair import Settings, ifc_files, inspect_building, repair_building
from src.ifc_export import export_building
from src.ifc_readback import read_back, read_written
from tests.test_ifc_export import Model


class ReadbackTests(unittest.TestCase):
    """A pipe that runs through a beam is repaired, written and read again."""

    @classmethod
    def setUpClass(cls) -> None:
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.root = Path(folder.name)
        source = cls.root / "in"
        source.mkdir()
        model = Model("IFC4")
        parts = [model.pipe((0, 0, 0), (1, 0, 0)), model.pipe((1, 0, 0), (5, 0, 0)), model.pipe((5, 0, 0), (6, 0, 0))]
        model.join(parts[0], parts[1])
        model.join(parts[1], parts[2])
        cls.neighbour = parts[0].GlobalId
        model.close()
        model.file.write(str(source / "pipes.ifc"))
        beams = Model("IFC4")
        beams.add("IfcBeam", "Beam", (3, -1, 0), (3, 1, 0), 0.1)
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
            return read_back(self.original, self.results, read_written(Path(folder), self.original.settings, cache=None, jobs=1))

    def test_exported_repair_passes(self) -> None:
        self.assertEqual((self.results["summary"]["clashes_before"], self.results["summary"]["clashes_after"], self.findings), (1, 0, []))
        found = self.check()
        self.assertEqual((found.clashes, found.expected_clashes, found.broken, found.open_ends, found.changed), (0, 0, (), (), ()))
        self.assertTrue(found.ok)
        self.assertGreater(found.new_parts, 5)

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


if __name__ == "__main__":
    unittest.main()
