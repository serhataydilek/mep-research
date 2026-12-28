import math
import unittest

import numpy as np

from src.building_repair import Report, Settings, load_settings, ROOT
from src.drain_network import check_fall, least_fall, low_points, meeting_ends, read_branches
from src.ifc_network import Link, Straight
from src.mesh_detours import box_mesh, tube_mesh


class Drains:
    """A small building of round pipes, in metres."""

    def __init__(self, **settings) -> None:
        self.report = Report(Settings(name="test", **settings))

    def part(self, name, kind, low, high, service=None, file="drains.ifc"):
        return self.body(name, kind, box_mesh(low, high), service, file)

    def body(self, name, kind, mesh, service=None, file="drains.ifc"):
        self.report.elements[name] = kind, name, mesh
        self.report.file_of[name] = file
        if service:
            self.report.services[name] = kind, service, ""
        return name

    def pipe(self, name, start, end, size=0.1, service="drain"):
        self.report.straights[name] = Straight(tuple(map(float, start)), tuple(map(float, end)), "round", size, size, "solid")
        return self.body(name, "IfcFlowSegment", tube_mesh([start, end], size / 2), service)

    def fitting(self, name, centre, size=0.12, service="drain", kind="IfcFlowFitting"):
        return self.part(name, kind, np.array(centre) - size / 2, np.array(centre) + size / 2, service)

    def link(self, *names):
        self.report.links += [Link(*sorted(pair), "ports") for pair in zip(names, names[1:])]

    def stack(self, fall=0.0, length=6.0, height=0.0):
        """Water comes down on the left, runs to the right and goes down there."""
        low = height - fall * length
        self.pipe("inlet", (0, 0, height + 0.06), (0, 0, height + 3))
        self.fitting("elbow 1", (0, 0, height))
        self.pipe("level", (0.06, 0, height), (length - 0.06, 0, low))
        self.fitting("elbow 2", (length, 0, low))
        self.pipe("outlet", (length, 0, low - 0.06), (length, 0, low - 3))
        self.link("inlet", "elbow 1", "level", "elbow 2", "outlet")
        return self


def verdicts(report):
    return {piece.part: piece.verdict for piece in check_fall(report, read_branches(report))}


class OutletTests(unittest.TestCase):
    def test_water_leaves_by_the_pipe_that_goes_down(self) -> None:
        (branch,) = read_branches(Drains().stack().report)
        self.assertEqual((branch.parts, branch.outlet, branch.outlet_kind), ({"elbow 1", "level", "elbow 2"}, "outlet", "down"))
        self.assertEqual(branch.flows, {"level": True})

    def test_flow_does_not_depend_on_how_the_pipe_was_drawn(self) -> None:
        drains = Drains().stack()
        line = drains.report.straights["level"]
        drains.report.straights["level"] = Straight(line.end, line.start, "round", 0.1, 0.1, "solid")
        self.assertEqual(read_branches(drains.report)[0].flows, {"level": False})

    def ground(self, stub=0.3, stub_size=0.1, size=0.1):
        """A pipe below the floor that leaves the building on the right and has a stub on the left."""
        drains = Drains()
        drains.pipe("stub", (-0.06 - stub, 0, 0), (-0.06, 0, 0), stub_size)
        drains.fitting("tee", (0, 0, 0))
        drains.pipe("riser", (0, 0, 0.06), (0, 0, 3))
        drains.pipe("sewer", (0.06, 0, 0), (5, 0, 0), size)
        drains.link("stub", "tee", "sewer")
        drains.link("tee", "riser")
        return read_branches(drains.report)[0]

    def test_long_open_pipe_is_the_way_out_and_a_stub_is_not(self) -> None:
        branch = self.ground()
        self.assertEqual((branch.outlet, branch.outlet_kind, branch.flows), ("sewer", "open", {"stub": True, "sewer": True}))

    def test_two_equal_open_ends_are_not_clear(self) -> None:
        branch = self.ground(stub=4.9)
        self.assertEqual((branch.outlet, branch.outlet_kind, branch.flows), (None, "unknown", {"stub": None, "sewer": None}))

    def test_open_end_of_a_thin_pipe_is_no_way_out(self) -> None:
        self.assertEqual(self.ground(stub=0.3, size=0.05).outlet_kind, "unknown")

    def test_lower_one_of_two_pipes_going_down_is_the_way_out(self) -> None:
        for fall, outlet in ((0.01, "outlet"), (-0.01, "other"), (0.0, None)):
            drains = Drains().stack(fall)
            drains.report.links = [link for link in drains.report.links if "inlet" not in (link.first, link.second)]
            drains.pipe("other", (0, 0, -0.06), (0, 0, -3))
            drains.link("other", "elbow 1")
            with self.subTest(fall=fall):
                self.assertEqual(read_branches(drains.report)[0].outlet, outlet)

    def test_drawn_fall_counts_more_than_the_size(self) -> None:
        drains = Drains().stack(0.01)
        drains.report.links = [link for link in drains.report.links if "inlet" not in (link.first, link.second)]
        drains.pipe("wide", (0, 0, -0.06), (0, 0, -3), 0.2)
        drains.link("wide", "elbow 1")
        self.assertEqual(read_branches(drains.report)[0].outlet, "outlet")

    def test_branch_with_a_high_point_runs_to_both_ends(self) -> None:
        drains = Drains()
        drains.pipe("way out 1", (0, 0, -0.06), (0, 0, -3))
        drains.fitting("elbow 1", (0, 0, 0))
        drains.pipe("left", (0.06, 0, 0), (2.94, 0, 0.03))
        drains.fitting("tee", (3, 0, 0.03))
        drains.pipe("right", (3.06, 0, 0.03), (8.94, 0, -0.03))
        drains.fitting("elbow 2", (9, 0, -0.03))
        drains.pipe("way out 2", (9, 0, -0.09), (9, 0, -3))
        drains.pipe("inlet", (3, 0, 0.09), (3, 0, 3))
        drains.link("way out 1", "elbow 1", "left", "tee", "right", "elbow 2", "way out 2")
        drains.link("tee", "inlet")
        (branch,) = read_branches(drains.report)
        self.assertEqual((branch.flows, branch.outlet, branch.more_outlets), ({"left": False, "right": True}, "way out 2", ("way out 1",)))
        self.assertEqual(verdicts(drains.report), {"left": "ok", "right": "ok"})

    def test_tee_between_a_drain_and_a_vent_belongs_to_the_drain(self) -> None:
        for other, parts in (("vent", {"elbow 1", "level", "elbow 2"}), ("pressure", {"level", "elbow 2"})):
            drains = Drains().stack()
            drains.report.services["elbow 1"] = "IfcFlowFitting", "unknown", ""
            drains.pipe("more", (-3, 0, 0), (-0.06, 0, 0), service=other)
            drains.link("more", "elbow 1")
            with self.subTest(other):
                self.assertEqual(read_branches(drains.report)[0].parts, parts)

    def test_loop_ends(self) -> None:
        drains = Drains().stack()
        drains.pipe("back", (0.06, 0.05, 0), (5.94, 0.05, 0))
        drains.link("elbow 1", "back", "elbow 2")
        self.assertEqual(read_branches(drains.report)[0].flows, {"level": True, "back": True})


class MeetingEndsTests(unittest.TestCase):
    def pairs(self, *pipes):
        drains = Drains()
        for number, (start, end) in enumerate(pipes):
            drains.pipe(f"pipe {number}", start, end)
        return meeting_ends(drains.report)

    def test_ends_in_line_or_at_a_corner_belong_together(self) -> None:
        self.assertEqual(self.pairs(((0, 0, 0), (2, 0, 0)), ((2.2, 0, 0), (4, 0, 0))), {("pipe 0", "pipe 1")})
        self.assertEqual(self.pairs(((0, 0, 0), (2, 0, 0)), ((2.1, 0, 0.1), (2.1, 0, 4))), {("pipe 0", "pipe 1")})

    def test_other_ends_do_not(self) -> None:
        for name, other in (("far", ((2.6, 0, 0), (4, 0, 0))), ("beside", ((2.1, 0.1, 0), (4, 0.1, 0))), ("side by side", ((0, 0.2, 0), (2, 0.2, 0))),
                            ("pointing away", ((2.1, 0, 0.1), (2.1, 4, 0.1))), ("crossing", ((1, -1, 0.2), (1, 1, 0.2)))):
            with self.subTest(name):
                self.assertEqual(self.pairs(((0, 0, 0), (2, 0, 0)), other), frozenset())

    def test_joined_ends_are_not_free(self) -> None:
        drains = Drains().stack()
        self.assertEqual(meeting_ends(drains.report), frozenset())

    def test_pipes_without_fittings_make_one_branch(self) -> None:
        drains = Drains()
        drains.pipe("one", (0, 0, 0), (2, 0, 0))
        drains.pipe("two", (2.2, 0, 0), (4, 0, 0))
        drains.pipe("down", (4.1, 0, -0.1), (4.1, 0, -3))
        (branch,) = read_branches(drains.report)
        self.assertEqual((branch.parts, branch.outlet, branch.flows), ({"one", "two"}, "down", {"one": True, "two": True}))


class FallTests(unittest.TestCase):
    def test_verdicts(self) -> None:
        for fall, verdict in ((0.01, "ok"), (0.03, "ok"), (0.0097, "ok"), (0.005, "too flat"), (0.0, "level"), (-0.01, "against the flow")):
            with self.subTest(fall=fall):
                self.assertEqual(verdicts(Drains().stack(fall).report), {"level": verdict})

    def test_fall_and_need_are_given(self) -> None:
        (piece,) = check_fall(report := Drains().stack(0.005).report, read_branches(report))
        self.assertAlmostEqual(piece.fall, 0.005, places=3)
        self.assertEqual(piece.needed, 0.01)

    def test_stub_between_two_fittings_counts_as_part_of_them(self) -> None:
        self.assertEqual(verdicts(Drains().stack(0, length=0.2).report), {})

    def test_unknown_flow(self) -> None:
        for fall, verdict in ((0.0, "flow unknown"), (0.02, "ok")):
            drains = Drains()
            drains.pipe("alone", (0, 0, 0), (5, 0, -5 * fall))
            with self.subTest(fall=fall):
                self.assertEqual(verdicts(drains.report), {"alone": verdict})

    def test_least_fall_depends_on_the_size(self) -> None:
        settings = Settings(least_fall=((0.075, 0.02), (None, 0.01)))
        self.assertEqual([least_fall(settings, size) for size in (0.05, 0.075, 0.1, 2.0)], [0.02, 0.02, 0.01, 0.01])
        self.assertEqual(least_fall(Settings(), 0.1), 0.01)

    def test_clinic_uses_the_american_table(self) -> None:
        clinic = load_settings(ROOT / "config" / "buildings" / "medical_dental.json")
        self.assertEqual([round(least_fall(clinic, size), 3) for size in (0.06, 0.114, 0.219)], [0.021, 0.01, 0.005])
        self.assertIn("Plumbing Code", clinic.least_fall_source)


class LowPointTests(unittest.TestCase):
    def vent(self, second_goes, drain=False):
        """A vent that comes down on the left, runs level and goes up or down on the right."""
        drains = Drains()
        drains.pipe("left", (0, 0, 0.06), (0, 0, 2), service="vent")
        drains.fitting("elbow 1", (0, 0, 0), service="vent")
        drains.pipe("bottom", (0.06, 0, 0), (2.94, 0, 0), service="vent")
        drains.fitting("elbow 2", (3, 0, 0), service="vent")
        drains.pipe("right", (3, 0, 0.06 * second_goes), (3, 0, 2 * second_goes), service="vent")
        drains.link("left", "elbow 1", "bottom", "elbow 2", "right")
        if drain:
            drains.fitting("tee", (3, 0, 2 * second_goes), service="drain")
            drains.link("right", "tee")
        return low_points(drains.report)

    def test_dip_is_a_low_point(self) -> None:
        (point,) = self.vent(1)
        self.assertEqual((point.part, point.position_m[2]), ("bottom", 0.0))

    def test_way_down_to_a_drain_is_none(self) -> None:
        self.assertEqual(self.vent(-1, drain=True), [])
        self.assertEqual(self.vent(-1), [])  # it goes on where the file ends

    def test_dip_before_a_drain_higher_up_is_one(self) -> None:
        self.assertEqual(len(self.vent(1, drain=True)), 1)

    def test_loop_has_one_low_point(self) -> None:
        drains = Drains()
        corners = [(0, 0, 0), (3, 0, 0), (3, 0, 2), (0, 0, 2)]
        for number, corner in enumerate(corners):
            drains.fitting(f"elbow {number}", corner, service="vent")
        for number, (one, two) in enumerate(zip(corners, corners[1:] + corners[:1])):
            step = np.sign(np.subtract(two, one)) * 0.06
            drains.pipe(f"pipe {number}", tuple(np.array(one) + step), tuple(np.array(two) - step), service="vent")
            drains.link(f"elbow {number}", f"pipe {number}", f"elbow {(number + 1) % 4}")
        self.assertEqual([point.part for point in low_points(drains.report)], ["pipe 0"])

class ReviewedCases(unittest.TestCase):
    """Cases that an independent review of the branch found."""

    def collector(self, kind="IfcFlowController", service="drain", drop=0.0):
        drains = Drains()
        drains.pipe("stub", (-0.36, 0, 0), (-0.06, 0, 0))
        drains.fitting("tee", (0, 0, 0))
        drains.pipe("riser", (0, 0, 0.06), (0, 0, 3))
        drains.pipe("collector", (0.06, 0, 0), (7.9, 0, drop))
        drains.part("beyond", kind, (7.9, -0.1, drop - 0.1), (8.3, 0.1, drop + 0.1), service)
        drains.link("stub", "tee", "collector", "beyond")
        drains.link("tee", "riser")
        return read_branches(drains.report)[0]

    def test_branch_that_goes_on_in_a_part_that_is_no_plain_pipe_has_no_known_way_out(self) -> None:
        for kind, service in (("IfcFlowController", "drain"), ("IfcFlowMovingDevice", "drain"), ("IfcFlowStorageDevice", "unknown"), ("IfcFlowSegment", "unknown"), ("IfcFlowSegment", "drain")):
            with self.subTest(kind=kind, service=service):
                branch = self.collector(kind, service)
                self.assertEqual((branch.outlet, branch.outlet_kind, branch.flows["collector"]), (None, "unknown", None))

    def test_fixture_at_the_end_is_not_a_way_out(self) -> None:
        self.assertEqual(self.collector("IfcFlowTerminal").outlet, "stub")

    def test_drawn_fall_shows_the_way_out_beside_a_valve(self) -> None:
        self.assertEqual(self.collector(drop=0.3).outlet, "stub")
        self.assertIsNone(self.collector(drop=-0.3).outlet)

    def sag(self, depth, loop):
        drains = Drains()
        drains.fitting("tee", (0, 0, 1))
        drains.pipe("a", (0.06, 0, 1), (2.94, 0, 1 - depth), 0.05, "vent")
        drains.fitting("mid", (3, 0, 1 - depth), 0.1, "vent")
        drains.pipe("b", (3.06, 0, 1 - depth), (5.94, 0, 1), 0.05, "vent")
        drains.fitting("end", (6, 0, 1), 0.1, "drain" if loop else "vent")
        drains.link("tee", "a", "mid", "b", "end")
        if not loop:
            drains.pipe("stack", (6, 0, 1.06), (6, 0, 4), 0.05, "vent")
            drains.link("end", "stack")
        return low_points(drains.report)

    def test_vent_that_sags_between_two_sloped_pipes_has_its_low_point_in_the_middle(self) -> None:
        for loop in (False, True):
            with self.subTest(loop=loop):
                point, = self.sag(0.3, loop)
                self.assertAlmostEqual(point.position_m[2], 0.7, places=2)
                self.assertAlmostEqual(point.position_m[0], 3.0, delta=0.1)
                self.assertEqual(self.sag(0.0, loop), [])


if __name__ == "__main__":
    unittest.main()
