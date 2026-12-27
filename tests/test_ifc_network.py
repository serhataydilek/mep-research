"""Tests for reading pipes and ducts from any IFC shape, on small models built here."""

from __future__ import annotations

from math import cos, pi, radians, sin
import unittest

import ifcopenshell
import ifcopenshell.guid
import numpy as np

from src.ifc_network import Straight, fit_straight, read_straight
from src.mesh_detours import box_mesh


def ring(radius: float, x: float, sides: int = 24) -> np.ndarray:
    return np.array([(x, radius * cos(2 * pi * n / sides), radius * sin(2 * pi * n / sides)) for n in range(sides)])


def skin(first: np.ndarray, second: np.ndarray) -> np.ndarray:
    """Triangles between two rings with the same number of points."""
    one, two = np.roll(first, -1, axis=0), np.roll(second, -1, axis=0)
    return np.concatenate([np.stack([first, one, second], axis=1), np.stack([one, two, second], axis=1)])


def hollow_tube(outer: float, inner: float, length: float) -> np.ndarray:
    ends = [skin(ring(outer, x), ring(inner, x)) for x in (0.0, length)]
    return np.concatenate([skin(ring(outer, 0), ring(outer, length)), skin(ring(inner, 0), ring(inner, length)), *ends])


def full_tube(radius: float, length: float) -> np.ndarray:
    caps = [skin(ring(radius, x), ring(0.0, x))[:24] for x in (0.0, length)]
    return np.concatenate([skin(ring(radius, 0), ring(radius, length)), *caps])


def turned(triangles: np.ndarray, degrees: float) -> np.ndarray:
    angle = radians(degrees)
    return triangles @ np.array([(cos(angle), sin(angle), 0), (-sin(angle), cos(angle), 0), (0, 0, 1)])


def pipe_model(*, foot: float = 0.3048) -> tuple[ifcopenshell.file, ifcopenshell.entity_instance]:
    """IFC2X3 pipe in feet: 10 ft long, radius 0.25 ft, starting at (1, 2, 3) ft and running along Y."""
    model = ifcopenshell.file(schema="IFC2X3")
    point = lambda *values: model.createIfcCartesianPoint([float(value) for value in values])
    direction = lambda *values: model.createIfcDirection([float(value) for value in values])
    metre = model.createIfcSIUnit(None, "LENGTHUNIT", None, "METRE")
    unit = model.createIfcConversionBasedUnit(
        model.createIfcDimensionalExponents(1, 0, 0, 0, 0, 0, 0), "LENGTHUNIT", "FOOT",
        model.createIfcMeasureWithUnit(model.createIfcLengthMeasure(foot), metre))
    model.createIfcProject(ifcopenshell.guid.new(), UnitsInContext=model.createIfcUnitAssignment([unit]))
    context = model.createIfcGeometricRepresentationContext(None, "Model", 3, 1e-5, model.createIfcAxis2Placement3D(point(0, 0, 0)))
    circle = model.createIfcCircleProfileDef("AREA", None, model.createIfcAxis2Placement2D(point(0, 0)), 0.25)
    solid = model.createIfcExtrudedAreaSolid(circle, model.createIfcAxis2Placement3D(point(0, 0, 0)), direction(0, 0, 1), 10.0)
    placed = model.createIfcLocalPlacement(None, model.createIfcAxis2Placement3D(point(1, 2, 3), direction(0, 1, 0), direction(1, 0, 0)))
    body = model.createIfcShapeRepresentation(context, "Body", "SweptSolid", [solid])
    shape = model.createIfcProductDefinitionShape(None, None, [body])
    return model, model.createIfcFlowSegment(ifcopenshell.guid.new(), ObjectPlacement=placed, Representation=shape)


class StraightCase(unittest.TestCase):
    def assert_straight(self, found: Straight | None, start, end, shape: str, width: float, height: float) -> None:
        self.assertIsNotNone(found)
        ends = sorted((found.start, found.end))
        for point, expected in zip(ends, sorted((tuple(start), tuple(end)))):
            self.assertLess(np.linalg.norm(np.subtract(point, expected)), 0.001)
        self.assertEqual(found.shape, shape)
        self.assertAlmostEqual(found.width_m, width, delta=0.02 * width)
        self.assertAlmostEqual(found.height_m, height, delta=0.02 * height)


class FitStraightTests(StraightCase):
    def test_full_and_hollow_pipe_have_the_same_axis(self) -> None:
        full = fit_straight(full_tube(0.05, 2.0))
        hollow = fit_straight(hollow_tube(0.05, 0.045, 2.0))
        for found in (full, hollow):
            self.assert_straight(found, (0, 0, 0), (2, 0, 0), "round", 0.1, 0.1)

    def test_short_wide_pipe(self) -> None:
        self.assert_straight(fit_straight(hollow_tube(0.1, 0.09, 0.05)), (0, 0, 0), (0.05, 0, 0), "round", 0.2, 0.2)

    def test_pipe_as_long_as_it_is_wide(self) -> None:
        # Its face normals are spread evenly, so they have no preferred direction.
        self.assert_straight(fit_straight(full_tube(0.1, 0.2)), (0, 0, 0), (0.2, 0, 0), "round", 0.2, 0.2)

    def test_turned_rectangular_duct(self) -> None:
        duct = turned(box_mesh((0, -0.3, -0.15), (2, 0.3, 0.15)), 30)
        self.assert_straight(fit_straight(duct), (0, 0, 0), (2 * cos(pi / 6), 1, 0), "rectangular", 0.6, 0.3)

    def test_width_is_the_level_side(self) -> None:
        upright = fit_straight(box_mesh((0, -0.15, -0.3), (2, 0.15, 0.3)))
        self.assert_straight(upright, (0, 0, 0), (2, 0, 0), "rectangular", 0.3, 0.6)

    def test_reducer_is_not_straight(self) -> None:
        self.assertIsNone(fit_straight(skin(ring(0.1, 0), ring(0.05, 0.3))))


class ReadStraightTests(StraightCase):
    def test_bent_pipe_is_not_straight(self) -> None:
        model = ifcopenshell.file(schema="IFC2X3")
        element = model.createIfcFlowSegment(ifcopenshell.guid.new())
        bend = [skin(ring(0.05, 0), ring(0.05, 1)), skin(ring(0.05, 1), ring(0.05, 2) + (0, 0.5, 0))]
        self.assertEqual(read_straight(element, np.concatenate(bend), 1.0), (None, "NOT_STRAIGHT"))

    def test_pipe_in_feet(self) -> None:
        _, element = pipe_model()
        found, reason = read_straight(element, np.empty((0, 3, 3)), 0.3048)
        self.assertEqual((found.source, reason), ("solid", ""))
        self.assert_straight(found, (0.3048, 0.6096, 0.9144), (0.3048, 3.6576, 0.9144), "round", 0.1524, 0.1524)

    def test_part_without_a_shape_has_a_reason(self) -> None:
        element = ifcopenshell.file(schema="IFC4").createIfcPipeSegment(ifcopenshell.guid.new())
        self.assertEqual(read_straight(element, np.empty((0, 3, 3)), 1.0), (None, "NO_SHAPE"))

    def duct(self, *ports: tuple[float, float, float]) -> ifcopenshell.entity_instance:
        """IFC4 duct in millimetres with ports at the given places."""
        model = ifcopenshell.file(schema="IFC4")
        duct = model.createIfcDuctSegment(ifcopenshell.guid.new())
        placed = []
        for port in ports:
            place = model.createIfcAxis2Placement3D(model.createIfcCartesianPoint([float(value) for value in port]))
            placed.append(model.createIfcDistributionPort(ifcopenshell.guid.new(), ObjectPlacement=model.createIfcLocalPlacement(None, place)))
        if placed:
            model.createIfcRelNests(ifcopenshell.guid.new(), RelatingObject=duct, RelatedObjects=placed)
        self.model = model  # keeps the file alive as long as its duct
        return duct

    def test_ports_settle_which_way_a_short_duct_runs(self) -> None:
        # 0.1 m long and 0.6 m wide: the shape alone looks like a 0.6 m long piece.
        found, _ = read_straight(self.duct((0, 0, 0), (100, 0, 0)), box_mesh((0, -0.3, -0.15), (0.1, 0.3, 0.15)), 0.001)
        self.assertEqual((found.source, found.direction_known), ("ports", True))
        self.assert_straight(found, (0, 0, 0), (0.1, 0, 0), "rectangular", 0.6, 0.3)

    def test_side_branch_does_not_hide_the_direction(self) -> None:
        duct = self.duct((0, 0, 0), (50, 300, 0), (100, 0, 0))
        found, _ = read_straight(duct, box_mesh((0, -0.3, -0.15), (0.1, 0.3, 0.15)), 0.001)
        self.assertEqual((found.source, found.direction_known), ("ports", True))
        self.assert_straight(found, (0, 0, 0), (0.1, 0, 0), "rectangular", 0.6, 0.3)

    def test_ports_on_all_four_sides_leave_the_direction_open(self) -> None:
        duct = self.duct((0, 0, 0), (100, 0, 0), (50, 300, 0), (50, -300, 0))
        found, _ = read_straight(duct, box_mesh((0, -0.3, -0.15), (0.1, 0.3, 0.15)), 0.001)
        self.assertEqual((found.source, found.direction_known), ("mesh", False))

    def test_duct_drawn_sideways_is_not_read_along_its_solid(self) -> None:
        # Revit extrudes many ducts from their plan outline: 2 m long, but the solid is 0.3 m deep.
        duct = self.duct()
        model = self.model
        profile = model.createIfcRectangleProfileDef("AREA", None, None, 2000.0, 600.0)
        origin = model.createIfcAxis2Placement3D(model.createIfcCartesianPoint((0.0, 0.0, 0.0)))
        solid = model.createIfcExtrudedAreaSolid(profile, origin, model.createIfcDirection((0.0, 0.0, 1.0)), 300.0)
        duct.ObjectPlacement = model.createIfcLocalPlacement(None, origin)
        context = model.createIfcGeometricRepresentationContext(None, "Model", 3, 1e-5, origin)
        duct.Representation = model.createIfcProductDefinitionShape(None, None, [model.createIfcShapeRepresentation(context, "Body", "SweptSolid", [solid])])
        found, _ = read_straight(duct, box_mesh((-1, -0.3, 0), (1, 0.3, 0.3)), 0.001)
        self.assert_straight(found, (-1, 0, 0.15), (1, 0, 0.15), "rectangular", 0.6, 0.3)
        self.assertFalse(found.direction_known)

    def test_direction_of_a_round_pipe_is_always_known(self) -> None:
        self.assertTrue(fit_straight(full_tube(0.05, 0.03)).direction_known)


if __name__ == "__main__":
    unittest.main()
