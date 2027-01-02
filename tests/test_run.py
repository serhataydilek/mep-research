import json
import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import ifcopenshell

from src import run as command
from src.ifc_export import ExportError
from src.repair_report import report_page
from tests.test_ifc_export import Model


def building(folder: Path) -> None:
    """Two pipes through a beam; the second one ends inside a footing and cannot be repaired."""
    pipes, structure = Model("IFC4"), Model("IFC4")
    pipes.pipe((0, 0, 0), (6, 0, 0))
    pipes.pipe((0, 5, 0), (4, 5, 0))
    structure.add("IfcBeam", "Beam", (3, -1, 0), (3, 1, 0), 0.1)
    structure.add("IfcFooting", "Footing", (3.5, 5, 0), (4.5, 5, 0), 1.5)
    for name, model in (("pipes", pipes), ("structure <1>", structure)):
        model.close()
        model.file.write(str(folder / f"{name}.ifc"))


class RunTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.source, cls.output = Path(folder.name) / "house", Path(folder.name) / "new" / "repaired"
        cls.source.mkdir()
        building(cls.source)
        with mock.patch("builtins.print") as cls.printed:
            cls.code = command.main([str(cls.source), "--output", str(cls.output), "--jobs", "1"])
        cls.results = json.loads((cls.output / "results.json").read_text())

    def test_everything_is_written_and_checked(self) -> None:
        self.assertEqual(self.code, 0, self.printed.call_args_list)
        self.assertEqual({path.name for path in self.output.iterdir()}, set(command.WRITTEN))
        self.assertEqual({path.name for path in (self.output / "ifc").iterdir()}, {"pipes.ifc", "structure <1>.ifc"})
        self.assertEqual((self.results["summary"]["clashes_before"], self.results["summary"]["clashes_after"]), (2, 1))
        self.assertTrue(json.loads((self.output / "ifc_readback.json").read_text())["ok"])

    def test_issues_name_parts_of_the_written_files(self) -> None:
        with zipfile.ZipFile(self.output / "open_clashes.bcf") as file:
            views = [file.read(name).decode() for name in file.namelist() if name.endswith(".bcfv")]
        self.assertEqual(len(views), 1)
        names = {part.GlobalId for path in (self.output / "ifc").iterdir() for part in ifcopenshell.open(str(path)).by_type("IfcElement")}
        picked = set(re.findall('IfcGuid="([^"]+)"', views[0]))
        self.assertEqual((len(picked), picked - names), (2, set()))

    def test_report_tells_what_was_solved_and_what_is_left(self) -> None:
        page = (self.output / "report.html").read_text()
        for text in ('class="ok"', '<td>Pipes</td><td class="n">2</td><td class="n">1</td>', "1 of 2 places", "Left to do by hand", "open_clashes.bcf"):
            self.assertIn(text, page)
        self.assertNotIn("Do not use", page)

    def test_report_names_every_cable_tray_that_moved(self) -> None:
        trays = [{"file": "power.ifc", "whole": ["tray 1", "tray 2"], "moved": "75 mm up", "clashes_solved": 3}]
        page = report_page({**self.results, "ducts": {**self.results["ducts"], "trays": trays}}, {"ok": True, "warnings": []})
        self.assertIn('<td>power.ifc</td><td>tray 1</td><td class="n">2</td><td>75 mm up</td><td class="n">3</td>', page)
        self.assertNotIn("Cable trays", report_page(self.results, {"ok": True, "warnings": []}))

    def test_report_warns_of_wrong_files_and_shows_names_as_text(self) -> None:
        for answer in (None, {"ok": False, "warnings": ["<script>x</script>"]}):
            page = report_page({**self.results, "dataset": "<b>House</b>"}, answer)
            self.assertIn("Do not use the written files.", page)
            self.assertNotIn("<script>", page)
            self.assertNotIn("<b>House", page)

    def test_folder_that_holds_something_is_refused_before_the_work(self) -> None:
        with mock.patch("builtins.print") as printed, mock.patch.object(command, "load_building") as load:
            self.assertEqual(command.main([str(self.source), "--output", str(self.output)]), 2)
            self.assertIn("already holds", str(printed.call_args))
            self.assertEqual(command.main([str(self.source), "--output", str(self.output / "other"), "--web-ifc", str(self.source)]), 2)
            load.assert_not_called()

    def test_folder_without_files_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as folder, mock.patch("builtins.print"):
            self.assertEqual(command.main([folder, "--output", str(Path(folder) / "out")]), 2)
            self.assertFalse((Path(folder) / "out").exists())

    def test_results_are_kept_when_the_files_cannot_be_written(self) -> None:
        with tempfile.TemporaryDirectory() as folder, mock.patch("builtins.print"), mock.patch.object(command, "write_and_check", side_effect=ExportError("no")):
            self.assertEqual(command.main([str(self.source), "--output", str(Path(folder) / "out"), "--jobs", "1"]), 1)
            self.assertIn("Do not use", (Path(folder) / "out" / "report.html").read_text())
            self.assertEqual({path.name for path in (Path(folder) / "out").iterdir()}, {"results.json", "open_clashes.bcf", "report.html"})


if __name__ == "__main__":
    unittest.main()
