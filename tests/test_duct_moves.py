import json
import unittest

import numpy as np

from src.building_repair import surface_clashes
from src.duct_moves import follow, move_ducts, moves_from, new_clashes, repair_ducts, with_new_pipes
from src.building_viewer import page_ducts
from src.duct_runs import Moves, Offset, Stretch, offset_size, read_runs
from src.mesh_detours import box_mesh
from tests.test_duct_runs import Ducts


def reach(mesh):
    return mesh.min(axis=(0, 1)).round(4).tolist(), mesh.max(axis=(0, 1)).round(4).tolist()


def volume(mesh):
    return float(np.einsum("ij,ij->", mesh[:, 0], np.cross(mesh[:, 1], mesh[:, 2])) / 6)


class FollowTests(unittest.TestCase):
    def whole(self, ducts, height, parts=("elbow 1", "level", "elbow 2")):
        length = {name: float(np.linalg.norm(np.subtract(line.end, line.start))) for name, line in ducts.report.straights.items()}
        return follow(ducts.report, read_runs(ducts.report), Moves({name: (Stretch(0.0, length.get(name, 0.0), height),) for name in parts}, ()))

    def test_run_moves_and_uprights_get_shorter(self) -> None:
        ducts = Ducts().between_risers()
        new = self.whole(ducts, -0.25)
        self.assertEqual(sorted(new), ["down", "elbow 1", "elbow 2", "level", "up"])
        self.assertEqual(reach(new["level"][0]), ([0.15, -0.15, 2.6], [5.85, 0.15, 2.9]))
        self.assertEqual(reach(new["up"][0]), ([-0.15, -0.15, 0.0], [0.15, 0.15, 2.6]))

    def test_upright_between_two_moved_runs_follows_both(self) -> None:
        ducts = Ducts().between_risers()
        ducts.fitting("elbow 3", (0, 0, -0.15))
        ducts.duct("low", (0.15, 0, -0.15), (4, 0, -0.15))
        ducts.link("up", "elbow 3", "low")
        new = follow(ducts.report, read_runs(ducts.report), Moves({
            **{name: (Stretch(0, 1, -0.1),) for name in ("elbow 1", "level", "elbow 2")}, **{name: (Stretch(0, 1, 0.2),) for name in ("elbow 3", "low")}}, ()))
        self.assertEqual(reach(new["up"][0]), ([-0.15, -0.15, 0.2], [0.15, 0.15, 2.75]))

    def test_hose_keeps_its_far_end(self) -> None:
        ducts = Ducts().between_risers()
        hose = np.concatenate([box_mesh((3, 0.15 + n / 4, 2.9), (3.2, 0.4 + n / 4, 3.1)) for n in range(4)])
        ducts.report.elements["hose"] = "IfcFlowSegment", "hose", hose
        ducts.report.services["hose"] = "IfcFlowSegment", "air", ""
        ducts.fitting("grille", (3.1, 1.3, 3.0), kind="IfcFlowTerminal")
        ducts.link("level", "hose", "grille")
        new = self.whole(ducts, -0.2)["hose"][0]
        near, far = new[np.isclose(new[..., 1], 0.15)], new[np.isclose(new[..., 1], 1.15)]
        self.assertAlmostEqual(near[:, 2].min(), 2.7)
        self.assertAlmostEqual(far[:, 2].min(), 2.9)

    def test_offset_joins_both_stretches_with_the_section_of_the_duct(self) -> None:
        for shape, width, height in (("rectangular", 0.5, 0.3), ("round", 0.3, 0.3)):
            with self.subTest(shape):
                ducts = Ducts()
                ducts.duct("level", (0, 0, 3), (6, 0, 3), width, height, shape)
                length, angle = offset_size(-0.4, 0.3)
                offset = Offset("level", 3 - length / 2, length, 0.0, -0.4, angle)
                pieces = follow(ducts.report, read_runs(ducts.report), Moves({"level": (Stretch(0, 3, 0.0), Stretch(3, 6, -0.4))}, (offset,)))["level"]
                self.assertEqual(len(pieces), 3)
                first, second, bends = pieces
                self.assertAlmostEqual(first[..., 0].max(), 3 - length / 2)
                self.assertAlmostEqual(second[..., 0].min(), 3 + length / 2)
                start, end = (bends[np.isclose(bends[..., 0], 3 + sign * length / 2)] for sign in (-1, 1))
                self.assertEqual([*start.min(axis=0).round(4)[1:], *end.min(axis=0).round(4)[1:]], [-width / 2, 2.85, -width / 2, 2.45])
                self.assertAlmostEqual(bends[..., 2].max(), 3.15)
                self.assertAlmostEqual(bends[..., 2].min(), 2.45)
                area = width * height * (1 if shape == "rectangular" else np.pi / 4)
                path = 2 * 0.3 * angle + (0.4 - 2 * 0.3 * (1 - np.cos(angle))) / np.sin(angle)
                self.assertAlmostEqual(volume(bends), area * path, delta=0.02 * area * path)

    def test_offset_of_a_duct_in_any_direction(self) -> None:
        ducts = Ducts()
        ducts.duct("level", (0, 6, 3), (0, 0, 3))
        length, angle = offset_size(0.1, 0.3)
        pieces = follow(ducts.report, read_runs(ducts.report), Moves({"level": (Stretch(0, 3, 0.0), Stretch(3, 6, 0.1))}, (Offset("level", 3 - length / 2, length, 0.0, 0.1, angle),)))["level"]
        self.assertAlmostEqual(pieces[0][..., 1].min(), 3 + length / 2)
        self.assertEqual(reach(pieces[2]), ([-0.15, round(3 - length / 2, 4), 2.85], [0.15, round(3 + length / 2, 4), 3.25]))


class MoveDuctsTests(unittest.TestCase):
    def test_new_clash_is_found_and_old_ones_and_joints_are_not(self) -> None:
        ducts = Ducts().between_risers()
        ducts.part("beam", "IfcBeam", (3, -1, 3.1), (3.2, 1, 3.6))
        ducts.part("tray", "IfcMember", (4, -1, 2.5), (4.2, 1, 2.7))
        moves = Moves({name: (Stretch(0, 5.7, -0.05 if name == "level" else 0.0),) for name in ("level",)}, ())
        self.assertEqual(set(new_clashes(ducts.report, follow(ducts.report, read_runs(ducts.report), moves), jobs=1)), set())
        moves = Moves({name: (Stretch(0, 5.7, -0.25),) for name in ("elbow 1", "level", "elbow 2")}, ())
        self.assertEqual(set(new_clashes(ducts.report, follow(ducts.report, read_runs(ducts.report), moves), jobs=1)), {("level", "tray")})

    def test_result_is_free_of_clashes(self) -> None:
        ducts = Ducts().between_risers()
        ducts.duct("cross", (3, -2, 2.68), (3, 2, 2.68))
        ducts.part("beam", "IfcBeam", (4, -1, 3.0), (4.2, 1, 3.6))
        result = move_ducts(ducts.report, {("level", "beam")}, jobs=1)
        meshes = {name: mesh for name, pieces in result.meshes.items() for mesh in pieces}
        self.assertEqual(result.left, {})
        self.assertEqual(sorted(meshes), ["cross", "down", "elbow 1", "elbow 2", "level", "up"])
        self.assertEqual(surface_clashes({"level": meshes["level"]}, {"beam": ducts.report.elements["beam"][2], "cross": meshes["cross"]}), {})

    def test_move_that_fails_the_exact_check_is_tried_again(self) -> None:
        """A hose is drawn anew, which the search does not foresee."""
        ducts = Ducts().between_risers()
        hose = np.concatenate([box_mesh((2, 0.15 + n / 4, 2.9), (2.2, 0.4 + n / 4, 3.1)) for n in range(4)])
        ducts.report.elements["hose"] = "IfcFlowSegment", "hose", hose
        ducts.report.services["hose"] = "IfcFlowSegment", "air", ""
        ducts.fitting("grille", (2.1, 1.3, 3.0), kind="IfcFlowTerminal")
        ducts.link("level", "hose", "grille")
        ducts.part("beam", "IfcBeam", (4, -1, 2.95), (4.2, 0.2, 3.1))
        ducts.part("tray", "IfcMember", (1, 0.3, 2.7), (3, 0.5, 2.88))
        result = move_ducts(ducts.report, {("level", "beam")}, jobs=1)
        self.assertEqual(result.left, {})
        self.assertGreater(result.moves.stretches["level"][-1].height_m, 0)
        self.assertEqual(set(new_clashes(ducts.report, result.meshes, jobs=1)), set())

    def test_clash_that_stays_is_reported(self) -> None:
        ducts = Ducts().between_risers()
        ducts.part("column", "IfcColumn", (3, -0.1, 0), (3.2, 0.1, 9))
        result = move_ducts(ducts.report, {("level", "column")}, jobs=1)
        self.assertEqual((set(result.left), result.meshes), ({("level", "column")}, {}))


class RepairDuctsTests(unittest.TestCase):
    def repair(self, ducts, places=()):
        self.after = with_new_pipes(ducts.report, places)
        self.result = repair_ducts(ducts.report, places, jobs=1)
        return self.result

    def reasons(self, ducts):
        return {(item["part_id"], item["reason"]) for item in self.repair(ducts)["clashes"] if item["reason"]}

    def test_result_can_be_drawn_again(self) -> None:
        ducts = Ducts().between_risers()
        ducts.fitting("grille", (1, 0, 2.7), kind="IfcFlowTerminal")
        ducts.link("grille", "level")
        ducts.part("beam", "IfcBeam", (5, -1, 3.1), (5.2, 1, 3.6))
        result = json.loads(json.dumps(self.repair(ducts)))
        self.assertEqual([result["summary"][key] for key in ("clashes_before", "clashes_after", "parts_moved", "uprights_adjusted", "hoses_adjusted", "offsets", "bends_added", "largest_move_m")],
                         [1, 0, 2, 1, 0, 1, 2, 0.075])
        self.assertEqual([(item["part_id"], item["element_id"], item["class"], item["reason"], item["explanation"]) for item in result["clashes"]], [("level", "beam", "IfcBeam", "", "")])
        new = follow(ducts.report, read_runs(ducts.report), moves_from(result))
        self.assertEqual(sorted(new), ["down", "elbow 2", "level"])
        self.assertEqual(new_clashes(ducts.report, new, jobs=1), set())
        self.assertEqual(surface_clashes({str(n): mesh for n, mesh in enumerate(new["level"])}, {"beam": ducts.report.elements["beam"][2]}), {})

    def test_repaired_pipe_counts_at_its_new_place(self) -> None:
        ducts = Ducts().between_risers()
        ducts.part("beam", "IfcBeam", (3, -1, 3.1), (3.2, 1, 9))
        ducts.part("pipe", "IfcFlowSegment", (3.7, -1, 1), (4.3, 1, 1.6), "heating", "pipes.ifc")
        self.assertEqual(self.repair(ducts)["summary"]["clashes_after"], 0)
        place = {"place_id": 0, "removed_ids": ["pipe"], "new_pipes": [{"points_m": [[4, -1, 2.53], [4, 1, 2.53]], "radius_m": 0.3}], "kept_pipes": [], "fittings": [], "moved_parts": []}
        result = self.repair(ducts, [place])
        self.assertNotIn("pipe", self.after.elements)
        self.assertEqual((result["summary"]["clashes_after"], result["clashes"][0]["reason"]), (0, ""))
        self.assertTrue(result["offsets"])  # the duct dips only at the beam

    def test_reasons(self) -> None:
        def base():
            return Ducts().between_risers()

        ducts = base()
        ducts.part("column", "IfcColumn", (3, -0.1, 0), (3.2, 0.1, 9))
        self.assertEqual(self.reasons(ducts), {("level", "NO_FREE_HEIGHT")})
        ducts = base()
        ducts.part("beam", "IfcBeam", (3, -1, 3.0), (3.2, 1, 9))
        ducts.part("ceiling", "IfcCovering", (0.5, -5, 2.7), (5.5, 5, 2.72))
        self.assertEqual(self.reasons(ducts), {("level", "NEEDS_LOWER_CEILING")})
        self.assertIn("ceiling", self.result["clashes"][0]["explanation"])
        ducts = base()
        ducts.part("beam", "IfcBeam", (-1, -1, 1), (1, 1, 1.2))
        self.assertEqual(self.reasons(ducts), {("up", "UPRIGHT")})
        ducts = Ducts()
        ducts.duct("level", (0, 0, 3), (1, 0, 3))
        ducts.fitting("grille", (0.5, 0, 2.7), kind="IfcFlowTerminal")
        ducts.link("grille", "level")
        ducts.part("beam", "IfcBeam", (0.7, -1, 3.1), (0.9, 1, 9))
        self.assertEqual(self.reasons(ducts), {("level", "HELD")})
        self.assertIn("air grille", self.result["clashes"][0]["explanation"])

    def test_drain_that_already_cuts_through_a_duct_does_not_hold_it(self) -> None:
        ducts = Ducts().between_risers()
        ducts.part("drain", "IfcFlowSegment", (4, -0.05, 0), (4.1, 0.05, 9), "drain")
        self.assertEqual(self.repair(ducts)["moved"], [])  # and it is no reason to move
        ducts.part("beam", "IfcBeam", (3, -1, 3.1), (3.2, 1, 9))
        self.assertEqual([item["reason"] for item in self.repair(ducts)["clashes"] if item["element_id"] == "beam"], [""])

    def test_nothing_to_do(self) -> None:
        for ducts in (Ducts(), Ducts().between_risers()):
            result = self.repair(ducts)
            self.assertEqual((result["summary"]["clashes_before"], result["moved"], result["offsets"], result["clashes"]), (0, [], [], []))


class DuctPageTests(unittest.TestCase):
    def test_page_shows_moved_ducts_at_both_places(self) -> None:
        ducts = Ducts().between_risers()
        ducts.part("beam", "IfcBeam", (3, -1, 3.1), (3.2, 1, 9))
        ducts.part("column", "IfcColumn", (9, 9, 0), (9.2, 9.2, 9))
        ducts.duct("other", (8, 9.1, 3), (10, 9.1, 3))
        ducts.fitting("grille", (8.2, 9.1, 2.7), kind="IfcFlowTerminal")
        ducts.link("grille", "other")
        result = repair_ducts(ducts.report, [], jobs=1)
        places = page_ducts(result, ducts.report)
        self.assertEqual(sorted(places["gone"]), ["down", "elbow 1", "elbow 2", "level", "up"])
        self.assertEqual(reach(np.concatenate(places["new"]))[1][2], 3.075)
        self.assertEqual([(item["clashes"], item["left"]) for item in places["runs"]], [(1, 0), (1, 1)])
        self.assertEqual([item["what"] for item in places["runs"]], ["a beam", "a column"])
        self.assertIn("no free height", places["runs"][1]["why"][0][1])


if __name__ == "__main__":
    unittest.main()
