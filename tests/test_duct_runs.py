import unittest

import numpy as np

from src.building_repair import Report, Settings
from src.duct_runs import Heights, RunEnd, RunPolicy, best_divisions, blocked_shifts, choose_heights, offset_size, read_runs, run_groups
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


class FreeLengthTests(unittest.TestCase):
    def test_what_lies_beyond_the_end_of_a_duct_makes_no_free_length_there(self) -> None:
        ducts = Ducts()
        ducts.duct("level", (0, 0, 3), (4, 0, 3))
        bracket = np.concatenate([box_mesh((3, -1, 3.9), (4.5, 1, 4)), box_mesh((4.3, -1, 2.9), (4.5, 1, 4))])  # over the duct, and down behind its end
        ducts.part("bracket", "IfcBeam", (0, 0, 0), (1, 1, 1))
        ducts.report.elements["bracket"] = "IfcBeam", "bracket", bracket
        heights = Heights(ducts.report, read_runs(ducts.report), [("level", "bracket")], RunPolicy())
        for kind in ("clashes", "all"):
            with self.subTest(kind):
                free = heights._free("level", (0.6, kind))
                self.assertTrue(free)
                self.assertLessEqual(max(end for _, end in free), 4.0)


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

    def test_grille_and_fan_hold_the_run(self) -> None:
        for kind in ("IfcFlowTerminal", "IfcFlowMovingDevice", "IfcEnergyConversionDevice"):
            with self.subTest(kind):
                ducts = Ducts().between_risers()
                ducts.fitting("fixed", (3, 0, 2.7), kind=kind)
                ducts.link("fixed", "level")
                self.assertIn(RunEnd("fixed", "fixed", "level"), read_runs(ducts.report)[0].ends)

    def test_duct_that_may_be_joined_comes_along(self) -> None:
        ducts = Ducts().between_risers()
        ducts.duct("near", (3, 0.15, 3), (3, 2, 3))
        ducts.link("near", "level", uncertain=True)
        run, = [run for run in read_runs(ducts.report) if "level" in run.parts]
        self.assertIn("near", run.parts)
        self.assertNotIn("fixed", {end.kind for end in run.ends})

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


class BlockedShiftTests(unittest.TestCase):
    def shifts(self, obstacle, clearance=0.0, part=box_mesh((0, 0, 3), (2, 0.3, 3.3))):
        return [tuple(round(float(value), 4) for value in pair) for pair in blocked_shifts(part, obstacle, clearance)]

    def test_beam_across_blocks_one_stretch(self) -> None:
        self.assertEqual(self.shifts(box_mesh((1, -1, 3.1), (1.2, 1, 3.6))), [(-0.2, 0.6)])
        self.assertEqual(self.shifts(box_mesh((1, -1, 3.1), (1.2, 1, 3.6)), 0.025), [(-0.225, 0.625)])

    def test_part_beside_blocks_only_with_its_clearance(self) -> None:
        beside = box_mesh((1, 0.32, 0), (1.2, 1, 9))
        self.assertEqual(self.shifts(beside), [])
        self.assertEqual(self.shifts(beside, 0.025), [(-3.325, 6.025)])

    def test_large_body_is_solid(self) -> None:
        """The duct can lie wholly inside, away from every face."""
        self.assertEqual(self.shifts(box_mesh((-9, -9, 0), (9, 9, 9))), [(-3.3, 6.0)])

    def test_bars_leave_a_gap_between_them(self) -> None:
        bars = np.concatenate([box_mesh((1, -1, 3.1), (1.1, 1, 3.2)), box_mesh((1, -1, 4.1), (1.1, 1, 4.2))])
        self.assertEqual(self.shifts(bars), [(-0.2, 0.2), (0.8, 1.2)])

    def test_turned_duct_has_a_turned_footprint(self) -> None:
        turn = np.array([[1, -1, 0], [1, 1, 0], [0, 0, 2 ** 0.5]]) / 2 ** 0.5
        duct = box_mesh((0, 0, 3), (2, 0.3, 3.3)) @ turn.T
        self.assertEqual(self.shifts(box_mesh((1.2, 0, 3), (1.4, 0.2, 3.3)), part=duct), [])  # inside its box, but not inside the duct


class HeightCase(unittest.TestCase):
    def heights(self, ducts, clashes, **policy):
        """The height of every part that moves; a list where a duct has several."""
        self.moves = choose_heights(ducts.report, read_runs(ducts.report), clashes, RunPolicy(**policy))
        return {name: heights[0] if len(heights) == 1 else heights for name, stretches in self.moves.stretches.items()
                for heights in [[round(stretch.height_m, 4) for stretch in stretches]]}

    def all_at(self, height):
        return dict.fromkeys(("elbow 1", "level", "elbow 2"), height)


class HeightTests(HeightCase):
    def test_run_goes_down_by_the_least_height_that_clears_the_beam(self) -> None:
        ducts = Ducts().between_risers()
        ducts.part("beam", "IfcBeam", (3, -1, 3.1), (3.2, 1, 3.6))
        self.assertEqual(self.heights(ducts, {("level", "beam")}), self.all_at(-0.075))

    def test_run_goes_up_where_that_is_nearer(self) -> None:
        ducts = Ducts().between_risers()
        ducts.part("beam", "IfcBeam", (3, -1, 2.4), (3.2, 1, 2.9))
        self.assertEqual(self.heights(ducts, {("level", "beam")}), self.all_at(0.075))

    def test_nothing_moves_without_a_clash(self) -> None:
        ducts = Ducts().between_risers()
        ducts.part("beam", "IfcBeam", (3, -1, 3.16), (3.2, 1, 3.6))
        self.assertEqual(self.heights(ducts, set()), {})

    def test_crossing_runs_go_down_together(self) -> None:
        ducts = Ducts().between_risers()
        ducts.duct("cross", (3, -2, 2.68), (3, 2, 2.68))
        ducts.part("beam", "IfcBeam", (4, -1, 3.0), (4.2, 1, 3.6))
        self.assertEqual(self.heights(ducts, {("level", "beam")}), {**self.all_at(-0.175), "cross": -0.175})

    def test_ceiling_stops_the_run(self) -> None:
        ducts = Ducts().between_risers()
        ducts.part("beam", "IfcBeam", (3, -1, 3.0), (3.2, 1, 4.6))
        ducts.part("ceiling", "IfcCovering", (0.5, -5, 2.7), (5.5, 5, 2.72))
        self.assertEqual(self.heights(ducts, {("level", "beam")}), {})

    def test_less_clearance_only_where_there_is_no_other_way(self) -> None:
        for tray, height in ((2.6, -0.125), (2.7125, -0.125), (2.72, None)):  # 0.025 m below the beam; tray at 0.0125 m; at 0.005 m
            with self.subTest(tray):
                ducts = Ducts().between_risers()
                ducts.part("beam", "IfcBeam", (3, -1, 3.05), (3.2, 1, 9))
                ducts.part("tray", "IfcMember", (3, -1, 1), (3.2, 1, tray))
                self.assertEqual(self.heights(ducts, {("level", "beam")}, offsets=False), self.all_at(height) if height else {})

    def test_wall_does_not_stop_the_run(self) -> None:
        ducts = Ducts().between_risers()
        ducts.part("beam", "IfcBeam", (3, -1, 3.1), (3.2, 1, 3.6))
        ducts.part("wall", "IfcWallStandardCase", (2, -5, 0), (2.1, 5, 2.8))
        self.assertEqual(self.heights(ducts, {("level", "beam")}), self.all_at(-0.075))

    def test_run_on_a_fixed_part_stays(self) -> None:
        ducts = Ducts().between_risers()
        ducts.fitting("grille", (3, 0, 2.7), kind="IfcFlowTerminal")
        ducts.link("grille", "level")
        ducts.part("beam", "IfcBeam", (4, -1, 3.1), (4.2, 1, 3.6))
        self.assertEqual(self.heights(ducts, {("level", "beam")}, offsets=False), {})

    def test_short_upright_limits_the_run(self) -> None:
        for length, height in ((0.2, -0.1), (0.15, 0.0)):
            with self.subTest(length):
                ducts = Ducts().between_risers()
                ducts.duct("short", (3, 0, 2.85 - length), (3, 0, 2.85))
                ducts.link("short", "level")
                ducts.part("beam", "IfcBeam", (4, -1, 3.075), (4.2, 1, 3.9))
                self.assertEqual(self.heights(ducts, {("level", "beam")}, offsets=False), self.all_at(height) if height else {})

    def test_what_is_close_beside_may_stay_that_close(self) -> None:
        ducts = Ducts().between_risers()
        ducts.part("beam", "IfcBeam", (3, -1, 3.1), (3.2, 1, 3.6))
        ducts.part("column", "IfcColumn", (2, 0.16, 0), (2.3, 0.5, 6))
        self.assertEqual(self.heights(ducts, {("level", "beam")}), self.all_at(-0.075))

    def test_touching_ducts_do_not_go_deeper_into_each_other(self) -> None:
        ducts = Ducts().between_risers()
        ducts.duct("stacked", (1, 0, 2.71), (5, 0, 2.71))
        ducts.fitting("grille", (3, 0, 2.5), size=0.2, kind="IfcFlowTerminal")
        ducts.link("grille", "stacked")
        ducts.part("beam", "IfcBeam", (3, -1, 3.1), (3.2, 1, 9))
        self.assertEqual(self.heights(ducts, {("level", "beam")}, offsets=False), {})


class OffsetTests(HeightCase):
    def test_size_of_an_offset(self) -> None:
        length, angle = offset_size(0.4, 0.3)
        self.assertAlmostEqual(angle, np.pi / 4)
        self.assertAlmostEqual(length, 0.4 + 2 * 0.3 * np.tan(np.pi / 8))
        length, angle = offset_size(0.1, 0.3)  # too low for two bends of 45 degrees
        self.assertAlmostEqual(2 * 0.3 * (1 - np.cos(angle)), 0.1)
        self.assertAlmostEqual(length, 2 * 0.3 * np.sin(angle))
        self.assertEqual(offset_size(0.0, 0.3), (0.0, 0.0))

    def held(self, beam_at=5.0):
        ducts = Ducts().between_risers()
        ducts.fitting("grille", (1, 0, 2.7), kind="IfcFlowTerminal")
        ducts.link("grille", "level")
        ducts.part("beam", "IfcBeam", (beam_at, -1, 3.1), (beam_at + 0.2, 1, 3.6))
        return ducts

    def test_only_the_stretch_at_the_beam_moves(self) -> None:
        heights = self.heights(self.held(), {("level", "beam")})
        self.assertEqual(heights, {"level": [0.0, -0.075], "elbow 2": -0.075})
        (offset,) = self.moves.offsets
        self.assertEqual((offset.part, offset.from_m, offset.to_m), ("level", 0.0, -0.075))
        self.assertGreater(offset.start_m + 0.15, 1.15)  # behind the grille
        self.assertLess(offset.start_m + offset.length_m + 0.15, 5 - 0.025)  # and in front of the beam
        self.assertAlmostEqual(offset.length_m, offset_size(0.075, 0.3)[0], places=5)

    def test_no_offset_where_the_duct_is_too_short(self) -> None:
        self.assertEqual(self.heights(self.held(beam_at=1.35), {("level", "beam")}), {})

    def test_offset_keeps_off_a_branch(self) -> None:
        ducts = self.held(beam_at=3.0)
        ducts.duct("branch", (2.2, 0.15, 3), (2.2, 3, 3), width=1.6)
        ducts.link("branch", "level")
        self.assertEqual(self.heights(ducts, {("level", "beam")}), {})

    def test_whole_run_moves_rather_than_two_offsets(self) -> None:
        ducts = Ducts().between_risers()
        ducts.part("beam", "IfcBeam", (3, -1, 3.1), (3.2, 1, 3.6))
        self.assertEqual(self.heights(ducts, {("level", "beam")}), self.all_at(-0.075))
        self.assertEqual(self.moves.offsets, ())

    def test_duct_dips_under_the_beam_between_two_grilles(self) -> None:
        ducts = self.held(beam_at=3.0)
        ducts.fitting("grille 2", (5.4, 0, 2.7), kind="IfcFlowTerminal")
        ducts.link("grille 2", "level")
        self.assertEqual(self.heights(ducts, {("level", "beam")}), {"level": [0.0, -0.075, 0.0]})

    def test_height_changes_in_the_gap_between_two_obstacles(self) -> None:
        ducts = self.held(beam_at=3.0)
        ducts.part("tray", "IfcMember", (3.7, -1, 1), (6, 1, 2.83))
        self.assertEqual(self.heights(ducts, {("level", "beam")})["level"], [0.0, -0.075, 0.0])
        self.assertLess(self.moves.offsets[1].start_m + self.moves.offsets[1].length_m + 0.15, 3.7 - 0.01)

    def test_every_group_of_runs_gets_the_division_that_suits_it(self) -> None:
        groups = run_groups(4, [(0, 2), (3, 2)])
        self.assertEqual(groups, [0, 1, 0, 0])
        self.assertEqual(best_divisions([[3.0, 1.0, 1.0, 1.0], [2.0, 5.0, 1.0, 1.0]], groups, (0.6, 1.2)), [1.2, 0.6, 1.2, 1.2])

    def test_flat_outline_still_has_a_width(self) -> None:
        flat = np.array([[[0, 0, 3], [0, 1, 3], [0, 1, 3.3]], [[0, 0, 3], [0, 1, 3.3], [0, 0, 3.3]]], float)
        self.assertEqual(len(blocked_shifts(flat, box_mesh((-1, 0.4, 3.4), (1, 0.6, 3.5)), 0.025)), 1)

    def test_upright_does_not_grow_into_something(self) -> None:
        ducts = Ducts().between_risers()
        ducts.duct("riser", (3, 0, 3.15), (3, 0, 5))
        ducts.link("riser", "level")
        ducts.part("beam", "IfcBeam", (4, -1, 2.4), (4.2, 1, 2.9))
        self.assertEqual(self.heights(ducts, {("level", "beam")}, offsets=False), self.all_at(0.075))
        ducts.duct("up", (0, 0, 0), (0, 0, 2.85), width=0.8)
        ducts.part("tray", "IfcMember", (-0.35, 0, 2.88), (-0.2, 0.02, 2.9))  # beside the elbow and above the wide upright duct
        self.assertEqual(self.heights(ducts, {("level", "beam")}, offsets=False), {})


if __name__ == "__main__":
    unittest.main()
