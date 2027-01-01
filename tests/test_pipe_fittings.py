"""Real sizes for elbows, tees and reducers, and their places on a route."""

from collections import Counter
from types import SimpleNamespace
import unittest

import numpy as np

from src.ifc_network import Link, Straight
from src.mesh_detours import box_mesh, mesh_contacts, tube_mesh
from src.pipe_fittings import FittingSizes, fit, minimum_leg, read_sizes, touches_itself


class Building:
    """Just enough of a report: pipes along the axes, and the fittings between them."""

    def __init__(self) -> None:
        self.settings = SimpleNamespace(movable_kinds=("pressure",))
        self.elements, self.straights, self.services, self.links, self.file_of = {}, {}, {}, [], {}

    def pipe(self, start, end, radius) -> str:
        name = f"pipe{len(self.straights)}"
        self.straights[name] = Straight(start, end, "round", 2 * radius, 2 * radius, "solid")
        self.elements[name], self.services[name], self.file_of[name] = ("IfcPipeSegment", name, tube_mesh((start, end), radius)), ("IfcFlowSegment", "pressure", ""), "a.ifc"
        return name

    def fitting(self, mesh, *pipes, kind="pressure", file="a.ifc") -> None:
        name = f"fitting{len(self.elements)}"
        self.elements[name], self.services[name], self.file_of[name] = ("IfcPipeFitting", "Fitting", mesh), ("IfcFlowFitting", kind, ""), file
        self.links += [Link(name, pipe, "ports") for pipe in pipes]

    def elbow(self, takeoff, radius, direction=(0.0, 1.0, 0.0), body=1.0, **options) -> None:
        along = np.array(direction)
        one = self.pipe((-1.0, 0.0, 0.0), (-takeoff, 0.0, 0.0), radius)
        two = self.pipe(tuple(along * takeoff), tuple(along), radius)
        self.fitting(tube_mesh(((-takeoff, 0, 0), (0, 0, 0), tuple(along * takeoff)), radius * body * np.cos(np.pi / 12)), one, two, **options)

    def sizes(self) -> FittingSizes:
        return read_sizes(self, "a.ifc")


class ReadSizesTests(unittest.TestCase):
    def test_elbow_size_is_the_median_of_its_diameter(self) -> None:
        house = Building()
        for takeoff in (0.020, 0.020, 0.035):
            house.elbow(takeoff, 0.01, body=1.3)
        house.elbow(0.5, 0.01, direction=(np.sqrt(0.5), np.sqrt(0.5), 0.0))  # a flat turn is measured differently
        house.elbow(0.5, 0.01, kind="drain")
        house.elbow(0.5, 0.01, file="b.ifc")
        size = house.sizes().elbow(0.01)
        self.assertAlmostEqual(size.takeoff_m, 0.020, places=6)
        self.assertAlmostEqual(size.body_radius_m, 0.013, places=4)
        self.assertFalse(size.derived)

    def test_other_diameters_are_derived(self) -> None:
        house = Building()
        house.elbow(0.02, 0.01, body=1.2)
        house.elbow(0.04, 0.02, body=1.2)
        sizes = house.sizes()
        for radius, takeoff in ((0.015, 0.03), (0.04, 0.08), (0.005, 0.01)):
            with self.subTest(radius=radius):
                size = sizes.elbow(radius)
                self.assertAlmostEqual(size.takeoff_m, takeoff, places=6)
                self.assertAlmostEqual(size.body_radius_m, 1.2 * radius, places=4)
                self.assertTrue(size.derived)

    def test_building_without_fittings_uses_fixed_ratios(self) -> None:
        sizes = Building().sizes()
        size = sizes.elbow(0.02)
        self.assertEqual((round(size.takeoff_m, 6), round(size.body_radius_m, 6), size.derived), (0.06, 0.024, True))
        self.assertEqual(tuple(round(v, 6) for v in sizes.tee(0.02, 0.01)), (0.06, 0.06, 0.024))
        self.assertAlmostEqual(sizes.reducer(0.02, 0.01), 0.02)

    def test_tee_and_reducer(self) -> None:
        house = Building()
        run = house.pipe((-1.0, 0.0, 0.0), (-0.03, 0.0, 0.0), 0.02), house.pipe((0.03, 0.0, 0.0), (1.0, 0.0, 0.0), 0.02)
        branch = house.pipe((0.0, 0.05, 0.0), (0.0, 1.0, 0.0), 0.01)
        house.fitting(box_mesh((-0.03, -0.02, -0.02), (0.03, 0.05, 0.02)), *run, branch)
        small = house.pipe((1.025, 0.0, 0.0), (2.0, 0.0, 0.0), 0.01)
        house.fitting(box_mesh((1.0, -0.02, -0.02), (1.025, 0.02, 0.02)), run[1], small)
        sizes = house.sizes()
        self.assertEqual(tuple(round(v, 6) for v in sizes.tee(0.02, 0.01)[:2]), (0.03, 0.05))
        self.assertAlmostEqual(sizes.reducer(0.02, 0.01), 0.025)
        self.assertAlmostEqual(sizes.reducer(0.01, 0.02), 0.025)

    def test_missing_tee_is_derived_from_tees_before_elbows(self) -> None:
        house = Building()
        house.elbow(0.02, 0.01)
        self.assertAlmostEqual(house.sizes().tee(0.01, 0.01)[0], 0.02)
        run = house.pipe((-1.0, 0.0, 0.0), (-0.03, 0.0, 0.0), 0.01), house.pipe((0.03, 0.0, 0.0), (1.0, 0.0, 0.0), 0.01)
        house.fitting(box_mesh((-0.03, -0.01, -0.01), (0.03, 0.03, 0.01)), *run, house.pipe((0.0, 0.03, 0.0), (0.0, 1.0, 0.0), 0.01))
        self.assertEqual(tuple(round(v, 6) for v in house.sizes().tee(0.02, 0.01)[:2]), (0.06, 0.06))


class TouchesItselfTests(unittest.TestCase):
    def test_pipe_that_comes_back_to_its_own_line_touches_itself(self) -> None:
        loop = [(0, 0, 0), (0, 1, 0), (1, 1, 0), (1, 1, 1), (0, 1, 1), (0, 1, 0), (0, 3, 0)]
        self.assertTrue(touches_itself(loop, 0.01))

    def test_pipe_that_crosses_itself_touches_itself(self) -> None:
        cross = [(0, 0, 0), (2, 0, 0), (2, 1, 0), (1, 1, 0), (1, -1, 0)]
        self.assertTrue(touches_itself(cross, 0.01))
        self.assertFalse(touches_itself([*cross[:3], (2, 1, 0.1), (1, 1, 0.1), (1, -1, 0.1)], 0.04))
        self.assertTrue(touches_itself([*cross[:3], (2, 1, 0.1), (1, 1, 0.1), (1, -1, 0.1)], 0.06))

    def test_bends_and_detours_do_not(self) -> None:
        self.assertFalse(touches_itself([(0, 0, 0), (1, 0, 0), (1, 0.03, 0), (2, 0.03, 0)], 0.02))  # a small step to the side
        self.assertFalse(touches_itself([(0, 0, 0), (1, 0, 0), (1, 0.05, 0), (0, 0.05, 0)], 0.02))  # back with room between
        self.assertTrue(touches_itself([(0, 0, 0), (1, 0, 0), (1, 0.03, 0), (0, 0.03, 0)], 0.02))


class FitTests(unittest.TestCase):
    sizes = FittingSizes(elbows={0.02: (0.04, 0.024)}, tees={(0.02, 0.02): (0.05, 0.05)}, reducers={(0.01, 0.02): 0.03})

    def fit(self, *tree, ends=()):
        return fit(tree, ends, self.sizes)

    def test_one_corner(self) -> None:
        pipes, fittings = self.fit((((0, 0, 0), (1, 0, 0), (1, 1, 0)), 0.02))
        self.assertEqual([(np.round(a, 6).tolist(), np.round(b, 6).tolist()) for a, b, _ in pipes], [([0, 0, 0], [0.96, 0, 0]), ([1, 0.04, 0], [1, 1, 0])])
        elbow, = fittings
        self.assertEqual((elbow.kind, elbow.centre), ("elbow", (1, 0, 0)))
        self.assertTrue(all(len(mesh_contacts(elbow.triangles, tube_mesh((a, b), r))) for a, b, r in pipes))

    def test_fittings_that_overlap_do_not_fit(self) -> None:
        step = lambda leg: (((0, 0, 0), (1, 0, 0), (1, leg, 0), (2, leg, 0)), 0.02)
        self.assertIsNone(self.fit(step(0.06)))
        self.assertIsNotNone(self.fit(step(0.081)))
        self.assertAlmostEqual(minimum_leg(0.02, self.sizes), 0.08)

    def test_angles(self) -> None:
        turn = lambda degrees: (((0, 0, 0), (1, 0, 0), (1 + np.cos(np.radians(degrees)), np.sin(np.radians(degrees)), 0)), 0.02)
        pipes, _ = self.fit(turn(45))
        self.assertAlmostEqual(pipes[0][1][0], 0.96)
        self.assertIsNone(self.fit(turn(110)))
        pipes, fittings = self.fit((((0, 0, 0), (1, 0, 0), (2, 0, 0)), 0.02))
        self.assertEqual((len(pipes), fittings), (1, []))

    def test_branch(self) -> None:
        main = ((0, 0, 0), (2, 0, 0), (2, 2, 0)), 0.02
        pipes, fittings = self.fit(main, (((1, 1, 0), (1, 0, 0)), 0.02))
        self.assertEqual(Counter(item.kind for item in fittings), {"elbow": 1, "tee": 1})
        self.assertEqual(len(pipes), 4)
        self.assertAlmostEqual(sum(np.linalg.norm(np.subtract(b, a)) for a, b, _ in pipes), 5 - 2 * 0.04 - 3 * 0.05)
        self.assertIsNone(self.fit(main, (((1.95, 1, 0), (1.95, 0, 0)), 0.02)))
        self.assertIsNotNone(self.fit(main, (((1.9, 1, 0), (1.9, 0, 0)), 0.02)))
        self.assertIsNone(self.fit(main, (((1, 1, 0), (1, 0, 0)), 0.02), (((1.05, -1, 0), (1.05, 0, 0)), 0.02)))

    def test_branch_on_a_branch(self) -> None:
        pipes, fittings = self.fit((((0, 0, 0), (2, 0, 0)), 0.02), (((1, 1, 0), (1, 0, 0)), 0.02), (((2, 0.5, 0), (1, 0.5, 0)), 0.02))
        self.assertEqual((Counter(item.kind for item in fittings), len(pipes)), ({"tee": 2}, 5))

    def test_reducer_where_the_kept_pipe_is_thinner(self) -> None:
        pipes, (reducer,) = self.fit((((0, 0, 0), (1, 0, 0)), 0.02), ends=[((1, 0, 0), 0.01), ((0, 0, 0), 0.02)])
        self.assertEqual((reducer.kind, round(pipes[0][1][0], 6)), ("reducer", 0.97))
        self.assertIsNone(self.fit((((0, 0, 0), (1, 0, 0), (1, 0.06, 0)), 0.02), ends=[((1, 0.06, 0), 0.01)]))

    def test_bodies_are_closed(self) -> None:
        _, fittings = self.fit((((0, 0, 0), (2, 0, 0), (2, 2, 0)), 0.02), (((1, 1, 0), (1, 0, 0)), 0.02), ends=[((0, 0, 0), 0.01)])
        self.assertEqual(len(fittings), 3)
        for item in fittings:
            edges = Counter(tuple(sorted(map(tuple, triangle[[i, j]].round(7).tolist()))) for triangle in item.triangles for i, j in ((0, 1), (1, 2), (2, 0)))
            self.assertTrue(all(count % 2 == 0 for count in edges.values()), item.kind)


if __name__ == "__main__":
    unittest.main()
