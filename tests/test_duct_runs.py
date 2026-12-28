import unittest

import numpy as np

from src.building_repair import Report, Settings
from src.duct_runs import RunEnd, read_runs
from src.ifc_network import Link, Straight
from src.mesh_detours import box_mesh


class Ducts:
    """A small building of boxes, in metres."""

    def __init__(self, **settings) -> None:
        self.report = Report(Settings(name="test", **settings))

    def part(self, name, kind, low, high, service=None, file="ducts.ifc"):
        self.report.elements[name] = kind, name, box_mesh(low, high)
        self.report.file_of[name] = file
        if service:
            self.report.services[name] = kind, service, ""
        return name

    def duct(self, name, start, end, width=0.3, height=0.3, shape="rectangular", file="ducts.ifc"):
        start, end = np.array(start, float), np.array(end, float)
        along = np.abs(end - start) / np.linalg.norm(end - start)
        half = np.array([width, width, height]) / 2 if along[2] < 0.5 else np.array([width, height, 0]) / 2
        half = half * (1 - along)
        self.report.straights[name] = Straight(tuple(start), tuple(end), shape, width, height, "solid")
        return self.part(name, "IfcFlowSegment", np.minimum(start, end) - half, np.maximum(start, end) + half, "air", file)

    def fitting(self, name, centre, size=0.3, kind="IfcFlowFitting"):
        return self.part(name, kind, np.array(centre) - size / 2, np.array(centre) + size / 2, "air")

    def link(self, *names, uncertain=False):
        for one, two in zip(names, names[1:]):
            (self.report.uncertain if uncertain else self.report.links).append(Link(*sorted((one, two)), "ports"))

    def between_risers(self):
        """An upright duct, a level one and another upright one, joined by two elbows."""
        self.duct("up", (0, 0, 0), (0, 0, 2.85))
        self.fitting("elbow 1", (0, 0, 3))
        self.duct("level", (0.15, 0, 3), (5.85, 0, 3))
        self.fitting("elbow 2", (6, 0, 3))
        self.duct("down", (6, 0, 0), (6, 0, 2.85))
        self.link("up", "elbow 1", "level", "elbow 2", "down")
        return self


class ReadRunsTests(unittest.TestCase):
    def test_level_run_ends_at_upright_ducts(self) -> None:
        (run,) = read_runs(Ducts().between_risers().report)
        self.assertEqual(run.parts, {"elbow 1", "level", "elbow 2"})
        self.assertEqual(run.ends, (RunEnd("down", "upright", "elbow 2"), RunEnd("up", "upright", "elbow 1")))

    def test_upright_duct_separates_two_levels(self) -> None:
        ducts = Ducts().between_risers()
        ducts.fitting("elbow 3", (0, 0, -0.15))
        ducts.duct("low", (0.15, 0, -0.15), (4, 0, -0.15))
        ducts.link("up", "elbow 3", "low")
        self.assertEqual([sorted(run.parts) for run in read_runs(ducts.report)], [["elbow 1", "elbow 2", "level"], ["elbow 3", "low"]])

    def test_slightly_leaning_duct_cannot_get_longer_and_belongs_to_the_run(self) -> None:
        ducts = Ducts()
        ducts.duct("leaning", (0, 0, 0), (0.2, 0, 2))
        ducts.duct("level", (0.2, 0, 2), (4, 0, 2))
        ducts.link("leaning", "level")
        self.assertEqual([run.parts for run in read_runs(ducts.report)], [{"leaning", "level"}])

    def test_flexible_duct_is_an_end(self) -> None:
        ducts = Ducts().between_risers()
        ducts.part("hose", "IfcFlowSegment", (3, 0.15, 2.9), (3.1, 1, 3.1), "air")
        ducts.link("hose", "level")
        self.assertIn(RunEnd("hose", "flexible", "level"), read_runs(ducts.report)[0].ends)

    def test_grille_fan_and_uncertain_joint_hold_the_run(self) -> None:
        for kind in ("IfcFlowTerminal", "IfcFlowMovingDevice", "IfcEnergyConversionDevice"):
            with self.subTest(kind):
                ducts = Ducts().between_risers()
                ducts.fitting("fixed", (3, 0, 2.7), kind=kind)
                ducts.link("fixed", "level")
                self.assertIn(RunEnd("fixed", "fixed", "level"), read_runs(ducts.report)[0].ends)
        ducts = Ducts().between_risers()
        ducts.duct("near", (3, 0.15, 3), (3, 2, 3))
        ducts.link("near", "level", uncertain=True)
        ends = {end for run in read_runs(ducts.report) for end in run.ends if end.kind == "fixed"}
        self.assertEqual(ends, {RunEnd("near", "fixed", "level"), RunEnd("level", "fixed", "near")})

    def test_part_of_another_service_holds_the_run(self) -> None:
        ducts = Ducts().between_risers()
        ducts.part("pipe", "IfcFlowSegment", (3, 0, 2), (3.1, 0.1, 2.85), "heating")
        ducts.link("pipe", "level")
        self.assertIn(RunEnd("pipe", "fixed", "level"), read_runs(ducts.report)[0].ends)

    def test_damper_moves_with_its_duct(self) -> None:
        ducts = Ducts().between_risers()
        ducts.fitting("damper", (3, 0, 3), kind="IfcFlowController")
        ducts.link("damper", "level")
        self.assertIn("damper", read_runs(ducts.report)[0].parts)

    def test_building_without_ducts_or_links(self) -> None:
        ducts = Ducts()
        ducts.part("pipe", "IfcFlowSegment", (0, 0, 0), (1, 0.1, 0.1), "heating")
        self.assertEqual(read_runs(ducts.report), [])
        ducts.duct("a", (0, 0, 3), (2, 0, 3))
        ducts.duct("b", (0, 2, 3), (2, 2, 3))
        self.assertEqual([(run.parts, run.ends) for run in read_runs(ducts.report)], [({"a"}, ()), ({"b"}, ())])


if __name__ == "__main__":
    unittest.main()
