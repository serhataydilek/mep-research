import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree

import numpy as np

from src.bcf import open_issues, write_bcf

PIPE, BEAM, DUCT, DRAIN, TRAY, WALL = (f"{n}aaaaaaaaaaaaaaaaaaaaa" for n in range(6))
WHEN = datetime(2027, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


def clash(part, element, kind="IfcBeam", at=(1.0, 2.0, 3.0), **more):
    return {"part_id": part, "element_id": element, "class": kind, "position_m": list(at), **more}


def place(number, status, clashes, explanation="No way round was found.", fault=None, services=("Cold Water",)):
    return {"place_id": number, "status": status, "original_clashes": clashes, "explanation": explanation, "design_fault": fault, "services": list(services), "reasons": ["NO_PATH_IN_REGION"]}


def results(places=(), ducts=(), drains=()):
    answer = {"dataset": "House <1>", "building": {"files": {"b.ifc": {}, "a & c.ifc": {}}}, "places": list(places)}
    return answer | {name: {"clashes": list(items)} for name, items in (("ducts", ducts), ("drains", drains)) if items}


class OpenIssuesTests(unittest.TestCase):
    def test_repaired_places_and_solved_clashes_are_left_out(self) -> None:
        issues = open_issues(results([
            place(0, "CLEARED", [clash(PIPE, BEAM, open=False)]),
            place(1, "NOT_CLEARED", [clash(PIPE, BEAM, open=True), clash(PIPE, DUCT, "IfcFlowSegment", open=False)]),
            place(2, "NOT_CLEARED", [clash(PIPE, DUCT, "IfcFlowSegment", open=False)]),
        ]))
        self.assertEqual([(issue.kind, issue.number, [item["element_id"] for item in issue.clashes]) for issue in issues], [("Pipe", "1", [BEAM])])

    def test_results_without_the_mark_count_every_clash_of_an_open_place(self) -> None:
        self.assertEqual(len(open_issues(results([place(1, "PARTLY_CLEARED", [clash(PIPE, BEAM)])]))[0].clashes), 1)

    def test_drains_that_only_the_design_can_clear_are_marked(self) -> None:
        issues = open_issues(results(drains=[clash(DRAIN, WALL, "IfcFooting", reason="RISER_ON_FOOTING", explanation="Fixed."), clash(DRAIN, BEAM, reason="UPRIGHT", explanation="Upright.")]))
        self.assertEqual([issue.labels for issue in issues], [("Drain", "Design has to change"), ("Drain",)])

    def test_duct_and_drain_clashes_are_grouped_by_part_and_not_named_twice(self) -> None:
        ducts = [clash(DUCT, BEAM, reason="HELD", explanation="Held."), clash(DUCT, WALL, reason="HELD", explanation="Held."), clash(DUCT, TRAY, reason="", explanation=""),
                 clash(DUCT, DRAIN, "IfcFlowSegment", reason="HELD", explanation="Held."), clash(TRAY, DRAIN, "IfcFlowSegment", reason="HELD", explanation="Held.")]
        drains = [clash(DRAIN, DUCT, "IfcFlowSegment", reason="UPRIGHT", explanation="Upright."), clash(DRAIN, TRAY, "IfcFlowSegment", reason="", explanation="")]
        issues = open_issues(results(ducts=ducts, drains=drains))
        self.assertEqual([(issue.kind, [item["element_id"] for item in issue.clashes], issue.text) for issue in issues], [("Duct", [BEAM, WALL], "Held."), ("Drain", [DUCT], "Upright.")])


class WriteTests(unittest.TestCase):
    def write(self, answer):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "open.bcf"
            count = write_bcf(answer, path, created=WHEN)
            with zipfile.ZipFile(path) as file:
                return count, {name: file.read(name) for name in file.namelist()}, path.read_bytes()

    def example(self):
        return results([place(7, "NOT_CLEARED", [clash(PIPE, BEAM, open=True), clash(f"{DUCT}#12", BEAM, at=(2.0, 2.0, 3.0), open=True)], "Fixed in a beam.", "FIXED_END_IN_FOOTING", ("Hot <Water>\x07",))])

    def test_one_folder_for_every_issue(self) -> None:
        count, files, _ = self.write(self.example())
        self.assertEqual(count, 1)
        self.assertEqual(ElementTree.fromstring(files["bcf.version"]).get("VersionId"), "2.1")
        folder = next(name for name in files if name.endswith("/"))
        self.assertEqual(files.keys() - {"bcf.version"}, {folder, folder + "markup.bcf", folder + "viewpoint.bcfv"})
        markup = ElementTree.fromstring(files[folder + "markup.bcf"])
        topic = markup.find("Topic")
        self.assertEqual((topic.get("Guid") + "/", topic.get("TopicType"), topic.get("TopicStatus")), (folder, "Clash", "Open"))
        self.assertEqual(topic.findtext("Title"), "Pipe place 7: Hot <Water> cuts into a beam")
        self.assertEqual(topic.findtext("CreationDate"), "2027-01-02T03:04:05Z")
        self.assertIn("Fixed in a beam.", topic.findtext("Description"))
        self.assertEqual([item.text for item in topic.findall("Labels")], ["Pipe", "Design has to change"])
        self.assertEqual([item.findtext("Filename") for item in markup.find("Header")], ["a & c.ifc", "b.ifc"])
        self.assertEqual(markup.findtext("Viewpoints/Viewpoint"), "viewpoint.bcfv")

    def test_view_selects_the_parts_and_looks_at_the_clash(self) -> None:
        _, files, _ = self.write(self.example())
        view = ElementTree.fromstring(next(item for name, item in files.items() if name.endswith(".bcfv")))
        self.assertEqual([item.get("IfcGuid") for item in view.findall("Components/Selection/Component")], [PIPE, BEAM, DUCT])
        self.assertEqual(view.find("Components/Visibility").get("DefaultVisibility"), "true")
        point, along, up = (np.array([float(view.findtext(f"PerspectiveCamera/{name}/{axis}")) for axis in "XYZ"]) for name in ("CameraViewPoint", "CameraDirection", "CameraUpVector"))
        np.testing.assert_allclose((np.linalg.norm(along), np.linalg.norm(up), along @ up), (1, 1, 0), atol=1e-6)
        away = np.array((1.5, 2, 3)) - point
        np.testing.assert_allclose(away / np.linalg.norm(away), along, atol=1e-5)
        self.assertGreater(up[2], 0)

    def test_same_results_give_the_same_file(self) -> None:
        self.assertEqual(self.write(self.example())[2], self.write(self.example())[2])

    def test_building_without_open_clashes_gives_a_file_without_issues(self) -> None:
        count, files, _ = self.write(results())
        self.assertEqual((count, set(files)), (0, {"bcf.version"}))


if __name__ == "__main__":
    unittest.main()
