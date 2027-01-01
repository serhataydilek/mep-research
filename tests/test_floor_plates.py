from pathlib import Path
import tempfile
import unittest

import numpy as np

from src.building_repair import Settings, find_clashes, inspect_building, surface_clashes
from src.floor_plates import split_plate
from src.mesh_detours import box_mesh, tube_mesh
from src.mesh_routing import inside_mesh
from tests.test_ifc_export import Model


def plate(width=2.4, length=12.0, rib=0.2, floor=0.05, depth=0.4, turn=0.0):
    """A floor with two ribs, as one closed surface that was drawn along its length."""
    half, inner = width / 2, width / 4
    outline = [(-half, 0), (half, 0), (half, -floor)]
    for middle in (inner, -inner):
        outline += [(middle + rib / 2, -floor), (middle + rib / 2, -depth), (middle - rib / 2, -depth), (middle - rib / 2, -floor)]
    outline += [(-half, -floor)]
    at = lambda point, y: np.array([point[0], y, point[1]])
    faces = []
    for one, two in zip(outline, outline[1:] + outline[:1]):
        faces += [[at(one, 0), at(two, 0), at(two, length)], [at(one, 0), at(two, length), at(one, length)]]
    strips = [(-half, half, -floor, 0)] + [(middle - rib / 2, middle + rib / 2, -depth, -floor) for middle in (-inner, inner)]
    edges = sorted({x for x, _ in outline})
    for y, side in ((0, 1), (length, -1)):
        for low, high, down, up in strips:
            own = [x for x in edges if low <= x <= high]
            for a, b in zip(own, own[1:]):
                square = [at((a, down), y), at((b, down), y), at((b, up), y), at((a, up), y)]
                faces += [[square[0], square[1], square[2]][::side], [square[0], square[2], square[3]][::side]]
    mesh = np.array(faces)
    turned = np.array([[np.cos(turn), -np.sin(turn), 0], [np.sin(turn), np.cos(turn), 0], [0, 0, 1]])
    return mesh @ turned.T


def column_with_a_head():
    """A shaft of 40 cm below a head of 1.5 m, as one closed surface."""
    shaft, head = box_mesh((-0.2, -0.2, 0), (0.2, 0.2, 2.88)), box_mesh((-0.75, -0.75, 2.88), (0.75, 0.75, 3))
    return np.concatenate([shaft[(shaft[..., 2] < 2.87).any(axis=1)], head])


class SplitPlateTests(unittest.TestCase):
    def test_floor_and_ribs(self) -> None:
        for turn in (0.0, 0.4):
            with self.subTest(turn=turn):
                mesh = plate(turn=turn)
                ribs, floor = split_plate(mesh)
                self.assertAlmostEqual(floor[..., 2].min(), -0.05)
                self.assertAlmostEqual(ribs[..., 2].max(), -0.05)
                points = np.random.default_rng(1).uniform(mesh.min(axis=(0, 1)) - 0.1, mesh.max(axis=(0, 1)) + 0.1, (4000, 3))
                np.testing.assert_array_equal(inside_mesh(points, mesh), inside_mesh(points, ribs) | inside_mesh(points, floor))
                self.assertFalse((inside_mesh(points, ribs) & inside_mesh(points, floor)).any())
                np.testing.assert_array_equal(inside_mesh(points, floor), inside_mesh(points, mesh) & (points[:, 2] > -0.05))

    def test_pipe_passes_between_the_ribs_only(self) -> None:
        ribs, _ = split_plate(plate())
        cuts = lambda x: bool(surface_clashes({"pipe": tube_mesh([(x, 6, -1), (x, 6, 1)], 0.05)}, {"ribs": ribs}))
        self.assertEqual([cuts(0.0), cuts(1.0), cuts(0.6), cuts(0.45)], [False, False, True, True])

    def test_other_parts_stay_whole(self) -> None:
        for name, mesh in (("box", box_mesh((0, 0, 0), (2.4, 12, 0.4))), ("steel beam", plate(width=0.3, rib=0.01, floor=0.02, depth=0.3)), ("thick floor", plate(floor=0.2)), ("column with a wide head", column_with_a_head()), ("thin plate", box_mesh((0, 0, 0), (2.4, 12, 0.1)))):
            with self.subTest(name):
                self.assertIsNone(split_plate(mesh))

    def test_building_with_a_ribbed_floor(self) -> None:
        """Two upright pipes pass the floor, one of them through a rib."""
        model = Model("IFC4")
        f, beam = model.file, model.add("IfcBeam", "Beam Precast TT", (0, 0, 0), (6, 0, 0))
        outline = [(0, -1.2), (0, 1.2), (-50, 1.2), (-50, 0.7), (-400, 0.7), (-400, 0.5), (-50, 0.5), (-50, -0.5), (-400, -0.5), (-400, -0.7), (-50, -0.7), (-50, -1.2)]  # height in mm, width in m
        points = [f.createIfcCartesianPoint((float(z), 1000.0 * y)) for z, y in outline]
        beam.Representation.Representations[0].Items[0].SweptArea = f.createIfcArbitraryClosedProfileDef("AREA", None, f.createIfcPolyline([*points, points[0]]))
        free, held = model.pipe((3, 0, -2), (3, 0, 2)), model.pipe((2, 0.6, -2), (2, 0.6, 2))
        model.close()
        with tempfile.TemporaryDirectory() as folder:
            model.file.write(str(Path(folder, "all.ifc")))
            report = inspect_building([Path(folder, "all.ifc")], Settings(name="test", clash_files=("all.ifc",)), cache=None, jobs=1)
        self.assertEqual([report.elements[name][0] for name in (beam.GlobalId, f"{beam.GlobalId}#floor")], ["IfcBeam", "IfcSlab"])
        self.assertIn("RIBBED_FLOORS", [item.code for item in report.findings])
        self.assertEqual(find_clashes(report).clashes.keys(), {(held.GlobalId, beam.GlobalId)})
        self.assertTrue(free)


if __name__ == "__main__":
    unittest.main()
