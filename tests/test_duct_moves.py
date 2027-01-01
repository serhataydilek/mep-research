import json
import unittest

import numpy as np

from src.building_repair import surface_clashes
from src.duct_moves import follow, move_ducts, moves_from, new_clashes, offset_mesh, with_new_pipes
from src.duct_repair import repair_ducts
from src.building_viewer import page_ducts
from src.duct_runs import Moves, Offset, Stretch, offset_size, read_runs
from src.ifc_network import Straight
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
        ducts.part("column", "IfcColumn", (3, -0.9, 0), (3.2, 0.9, 9))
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

    def test_very_short_reducer_far_from_the_origin_counts(self) -> None:
        """Some programs draw reducers of 1 mm.  A tolerance that grows with the distance from the origin loses them."""
        ducts = Ducts().between_risers()
        ducts.part("pipe", "IfcFlowSegment", (159, 0, 1), (161, 0.02, 1.02), "heating", "pipes.ifc")
        reducer = {"kind": "reducer", "position_m": [160.0, 0.0, 1.0], "ends_m": [[159.9995, 0.0, 1.0], [160.0005, 0.0, 1.0]], "radius_m": 0.01, "body_radius_m": 0.011}
        place = {"place_id": 0, "removed_ids": ["pipe"], "new_pipes": [], "kept_pipes": [], "fittings": [reducer], "moved_parts": []}
        after = with_new_pipes(ducts.report, [place])
        low, high = reach(after.elements["repaired place 0, piece 0"][2])
        self.assertEqual((low[0], high[0]), (159.9995, 160.0005))

    def test_reasons(self) -> None:
        def base():
            return Ducts().between_risers()

        ducts = base()
        ducts.part("column", "IfcColumn", (3, -0.9, 0), (3.2, 0.9, 9))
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


class StoredResultTests(unittest.TestCase):
    def test_offsets_of_every_height_keep_their_shape_when_they_are_stored(self) -> None:
        for depth in (0.1, 0.15, 0.25, 0.3, 0.45, 0.5, 0.6):
            line = Straight((0.0, 0.0, 3.0), (6.0, 0.0, 3.0), "rectangular", 0.5, depth, "solid")
            for step in range(1, 25):
                for sign in (-1, 1):
                    rise = sign * step * 0.025
                    length, angle = offset_size(rise, depth)
                    stored = {"moved": [], "offsets": [{"part_id": "level", "start_m": 1.0, "length_m": round(length, 5), "from_m": 0.0, "to_m": rise, "angle_deg": round(float(np.degrees(angle)), 5)}]}
                    mesh = offset_mesh(line, moves_from(stored).offsets[0])
                    with self.subTest(depth=depth, rise=rise):
                        low, high = reach(mesh)
                        np.testing.assert_allclose([low, high], [[1.0, -0.25, 3 - depth / 2 + min(rise, 0)], [1 + length, 0.25, 3 + depth / 2 + max(rise, 0)]], atol=0.0002)
                        self.assertAlmostEqual(volume(mesh), volume(offset_mesh(line, Offset("level", 1.0, length, 0.0, rise, angle))), places=4)

    def test_what_was_checked_is_what_is_stored(self) -> None:
        ducts = Ducts().between_risers()
        ducts.part("grille", "IfcFlowTerminal", (1, -0.1, 2.7), (1.2, 0.1, 2.85), "air")
        ducts.part("beam", "IfcBeam", (3, -1, 3.1), (3.2, 1, 9))
        result = move_ducts(ducts.report, {("level", "beam")}, jobs=1)
        self.assertTrue(result.moves.offsets)
        self.assertEqual(moves_from(json.loads(json.dumps(repair_ducts(ducts.report, [], jobs=1)))), result.moves)


class NothingIsTornOffTests(unittest.TestCase):
    """Parts that touch a duct without a stored connection, and parts on the side of an upright duct."""

    def beam(self, ducts, x=3, low=3.1, high=9):
        ducts.part("beam", "IfcBeam", (x, -1, low), (x + 0.2, 1, high))

    def result(self, ducts):
        answer = repair_ducts(ducts.report, [], jobs=1)
        return answer, follow(ducts.report, read_runs(ducts.report), moves_from(answer))

    def height_at(self, meshes, name, x):
        """How far the level duct moved at one place."""
        for mesh in meshes.get(name, []):
            if mesh[..., 0].min() <= x <= mesh[..., 0].max():
                return round(float(mesh[..., 2].min()) - 2.85, 3)
        return 0.0

    def test_equipment_at_the_end_of_a_duct_in_another_file(self) -> None:
        for start in (6.0, 5.9, 6.015):
            for service in (None, "air", "pressure"):
                with self.subTest(start=start, service=service):
                    ducts = Ducts()
                    ducts.duct("level", (0, 0, 3), (6, 0, 3))
                    ducts.part("unit", "IfcEnergyConversionDevice", (start, -0.5, 2.5), (7, 0.5, 3.5), service, file="units.ifc")
                    self.beam(ducts)
                    answer, meshes = self.result(ducts)
                    self.assertEqual((answer["summary"]["clashes_before"], answer["summary"]["clashes_after"]), (1, 0))
                    self.assertEqual(self.height_at(meshes, "level", 5.99), 0.0)

    def test_duct_that_continues_in_another_file(self) -> None:
        ducts = Ducts()
        ducts.duct("one", (0, 0, 3), (3, 0, 3))
        ducts.duct("two", (3, 0, 3), (6, 0, 3), file="more.ifc")
        self.beam(ducts, 1)
        answer, meshes = self.result(ducts)
        self.assertEqual(answer["summary"]["clashes_after"], 0)
        self.assertEqual(self.height_at(meshes, "one", 2.99), self.height_at(meshes, "two", 3.01))

    def test_grille_without_a_connection(self) -> None:
        for top, file in ((2.85, "ducts.ifc"), (2.85, "grilles.ifc"), (2.87, "grilles.ifc")):
            with self.subTest(top=top, file=file):
                ducts = Ducts().between_risers()
                ducts.part("grille", "IfcFlowTerminal", (1, -0.1, 2.7), (1.2, 0.1, top), "air", file)
                self.beam(ducts)
                answer, meshes = self.result(ducts)
                self.assertEqual([item["element_id"] for item in answer["clashes"]], ["beam"])
                self.assertEqual(self.height_at(meshes, "level", 1.1), 0.0)

    def test_grille_that_hangs_on_a_hose_does_not_hold_the_duct_above_it(self) -> None:
        ducts = Ducts().between_risers()
        ducts.part("grille", "IfcFlowTerminal", (1, -0.1, 2.7), (1.2, 0.1, 2.84), "air")
        ducts.fitting("boot", (1.1, 0.4, 2.7))
        ducts.link("grille", "boot")
        self.assertEqual([end.kind for run in read_runs(ducts.report) for end in run.ends if "level" in run.parts], ["upright", "upright"])

    def test_branch_in_the_side_of_an_upright_duct(self) -> None:
        for low, high in ((2.1, 9), (0, 1.9)):
            with self.subTest(low=low):
                ducts = Ducts()
                ducts.duct("up", (0, 0, 0), (0, 0, 6))
                ducts.part("fan", "IfcFlowMovingDevice", (-0.3, -0.3, -0.6), (0.3, 0.3, 0), "air")
                ducts.duct("level", (0.15, 0, 2), (6, 0, 2))
                ducts.link("fan", "up", "level")
                self.beam(ducts, 3, low, high)
                answer, meshes = self.result(ducts)
                self.assertEqual((answer["summary"]["clashes_after"], answer["adjusted"]), (0, []))
                self.assertNotIn("up", meshes)

    def test_upright_duct_does_not_get_shorter_than_what_hangs_on_its_side(self) -> None:
        for linked in (True, False):
            with self.subTest(linked=linked):
                ducts = Ducts().between_risers()
                ducts.part("grille", "IfcFlowTerminal", (0.15, -0.1, 2.55), (0.2, 0.1, 2.7), "air")
                if linked:
                    ducts.link("up", "grille")
                self.beam(ducts, 3, 3.0)
                _, meshes = self.result(ducts)
                self.assertGreaterEqual(round(float(meshes["up"][0][..., 2].max()) if "up" in meshes else 2.85, 3), 2.7)

    def test_another_upright_duct_at_the_same_end_holds_the_run(self) -> None:
        ducts = Ducts()
        ducts.duct("low", (0, 0, 0), (0, 0, 2.85))
        ducts.duct("high", (0, 0, 2.85), (0, 0, 6))
        ducts.duct("level", (0.15, 0, 2.7), (6, 0, 2.7))
        ducts.link("low", "high")
        ducts.link("low", "level")
        self.beam(ducts, 3, 2.8)
        _, meshes = self.result(ducts)
        self.assertNotIn("low", meshes)

    def test_hose_with_two_joints_at_its_near_end(self) -> None:
        ducts = Ducts().between_risers()
        self.beam(ducts, 5, 3.1, 3.6)
        hose = np.concatenate([box_mesh((2, 0.15 + n / 4, 2.9), (2.2, 0.4 + n / 4, 3.1)) for n in range(4)])
        ducts.report.elements["hose"], ducts.report.services["hose"], ducts.report.file_of["hose"] = ("IfcFlowSegment", "hose", hose), ("IfcFlowSegment", "air", ""), "ducts.ifc"
        ducts.fitting("grille", (2.1, 1.3, 3.0), kind="IfcFlowTerminal")
        ducts.part("collar", "IfcFlowFitting", (1.95, 0.15, 2.85), (2.25, 0.2, 3.15), "air")
        ducts.link("level", "collar", "hose", "grille")
        ducts.link("level", "hose")
        _, meshes = self.result(ducts)
        far = meshes["hose"][0][np.isclose(meshes["hose"][0][..., 1], 1.15)] if "hose" in meshes else np.array([[0, 0, 2.9]])
        self.assertAlmostEqual(float(far[:, 2].min()), 2.9)

    def test_duct_that_touches_a_ceiling_stays_on_its_side(self) -> None:
        for low, high in ((2.83, 2.87), (2.80, 2.84), (2.80, 2.851)):
            with self.subTest(low=low, high=high):
                ducts = Ducts().between_risers()
                self.beam(ducts)
                ducts.part("ceiling", "IfcCovering", (0.5, -5, low), (5.5, 5, high))
                answer, meshes = self.result(ducts)
                self.assertGreaterEqual(min([float(mesh[..., 2].min()) for mesh in meshes.get("level", [])], default=2.85), 2.84)
                self.assertTrue(answer["clashes"][0]["reason"])

    def test_insulation_around_a_duct_is_no_ceiling(self) -> None:
        ducts = Ducts().between_risers()
        self.beam(ducts)
        ducts.report.elements["insulation"] = "IfcCovering", "Duct Insulation", np.concatenate([box_mesh((0.15, -0.2, 2.8), (5.85, 0.2, 3.2)), box_mesh((0.15, -0.15, 2.85), (5.85, 0.15, 3.15))[:, ::-1]])
        ducts.report.file_of["insulation"] = "ducts.ifc"
        answer, meshes = self.result(ducts)
        self.assertEqual((answer["summary"]["clashes_after"], answer["summary"]["largest_move_m"]), (0, 0.075))

    def test_clash_of_a_duct_and_a_drain_belongs_to_the_duct(self) -> None:
        for name in ("a drain", "z drain"):
            with self.subTest(name):
                ducts = Ducts().between_risers()
                ducts.part(name, "IfcFlowSegment", (3, -1, 3.1), (3.1, 1, 3.2), "drain", file="pipes.ifc")
                answer, _ = self.result(ducts)
                self.assertEqual((answer["summary"]["clashes_before"], answer["summary"]["clashes_after"]), (1, 0))


class DuctPageTests(unittest.TestCase):
    def test_page_shows_moved_ducts_at_both_places(self) -> None:
        ducts = Ducts().between_risers()
        ducts.part("beam", "IfcBeam", (3, -1, 3.1), (3.2, 1, 9))
        ducts.part("column", "IfcColumn", (9, 8, 0), (9.2, 10, 9))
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
