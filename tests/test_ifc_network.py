"""Tests for reading pipes and ducts from any IFC shape, on small models built here."""

from __future__ import annotations

from math import cos, pi, radians, sin
import unittest

import ifcopenshell
import ifcopenshell.guid
import numpy as np

from src.ifc_network import (
    Link, Straight, all_links, contact_links, element_service, fit_straight, geometry_links, joint_face, port_links, read_straight, service_kind, service_words, settle_directions, uncertain_joints, end_to_end,
)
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


def pipe(start, end, width: float = 0.1) -> Straight:
    return Straight(start, end, "round", width, width, "solid")


class PortLinkTests(unittest.TestCase):
    def connect(self, schema: str) -> tuple[ifcopenshell.file, list[str]]:
        model = ifcopenshell.file(schema=schema)
        parts = [model.create_entity("IfcFlowSegment", ifcopenshell.guid.new()), model.create_entity("IfcFlowFitting", ifcopenshell.guid.new())]
        ports = [model.createIfcDistributionPort(ifcopenshell.guid.new()) for _ in parts]
        for part, port in zip(parts, ports):
            if schema == "IFC2X3":
                model.createIfcRelConnectsPortToElement(ifcopenshell.guid.new(), RelatingPort=port, RelatedElement=part)
            else:
                model.createIfcRelNests(ifcopenshell.guid.new(), RelatingObject=part, RelatedObjects=[port])
        model.createIfcRelConnectsPorts(ifcopenshell.guid.new(), RelatingPort=ports[0], RelatedPort=ports[1])
        return model, sorted(part.GlobalId for part in parts)

    def test_ifc4_nested_ports_are_linked(self) -> None:
        for schema in ("IFC2X3", "IFC4"):
            with self.subTest(schema=schema):
                model, (first, second) = self.connect(schema)
                self.assertEqual(port_links(model), [Link(first, second, "ports")])

    def test_port_link_wins_over_geometry(self) -> None:
        ports = [Link("a", "b", "ports"), Link("b", "c", "ports")]
        geometry = [Link("a", "b", "geometry"), Link("a", "c", "geometry"), Link("c", "loose", "geometry")]
        self.assertEqual(all_links(ports, geometry), [*ports, Link("c", "loose", "geometry")])


class GeometryLinkTests(unittest.TestCase):
    def test_pipe_end_at_elbow_is_linked(self) -> None:
        solid = box_mesh((1, -0.06, -0.06), (1.12, 0.06, 0.06))
        hollow = hollow_tube(0.05, 0.045, 0.1) + (1, 0, 0)
        for name, elbow in (("solid", solid), ("hollow", hollow)):
            with self.subTest(fitting=name):
                self.assertEqual(geometry_links({"p": pipe((0, 0, 0), (1, 0, 0))}, {"elbow": elbow}), [Link("elbow", "p", "geometry")])
                self.assertEqual(geometry_links({"p": pipe((0, 0, 0), (0.9, 0, 0))}, {"elbow": elbow}), [])

    def test_two_pipes_in_one_line_are_linked(self) -> None:
        self.assertEqual(geometry_links({"p": pipe((0, 0, 0), (1, 0, 0)), "q": pipe((2, 0, 0), (1.002, 0, 0))}, {}), [Link("p", "q", "geometry")])

    def test_crossing_pipes_are_not_linked(self) -> None:
        crossing = {"p": pipe((0, 0, 0), (2, 0, 0)), "q": pipe((1, -1, 0), (1, 1, 0))}
        corner = {"p": pipe((0, 0, 0), (1, 0, 0)), "q": pipe((1, 0, 0), (1, 1, 0))}
        self.assertEqual(geometry_links(crossing, {}) + geometry_links(corner, {}), [])

    def test_pipe_passing_a_fitting_is_not_linked(self) -> None:
        self.assertEqual(geometry_links({"p": pipe((0, 0, 0), (2, 0, 0))}, {"tee": box_mesh((0.9, 0.05, -0.1), (1.1, 0.2, 0.1))}), [])


    def test_end_joins_only_the_part_that_fits_best(self) -> None:
        elbow, sink = box_mesh((1, -0.06, -0.06), (1.12, 0.06, 0.06)), box_mesh((1.004, -0.5, -0.5), (1.5, 0.5, 0.5))
        self.assertEqual(geometry_links({"p": pipe((0, 0, 0), (1, 0, 0))}, {"sink": sink, "elbow": elbow}), [Link("elbow", "p", "geometry")])

    def test_coupling_drawn_as_two_discs_sits_between_its_pipes(self) -> None:
        pipes = {"p": pipe((0, 0, 0), (1, 0, 0)), "q": pipe((1.004, 0, 0), (2, 0, 0))}
        disc = lambda x: box_mesh((x, -0.05, -0.05), (x, 0.05, 0.05))
        found = lambda fittings: {(link.first, link.second) for link in geometry_links(pipes, fittings)}
        self.assertEqual(found({"a": disc(1.0), "b": disc(1.004)}), {("a", "p"), ("a", "b"), ("b", "q")})
        self.assertEqual(found({"a": disc(1.0)}), {("a", "p"), ("a", "q"), ("p", "q")})
        self.assertEqual(found({"a": disc(0.0), "b": disc(2.0)}), {("a", "p"), ("p", "q"), ("b", "q")})  # caps at the far ends

    def test_fitting_on_a_valve_is_linked(self) -> None:
        # Without this link the fitting would look free and could be moved away from its valve.
        elbow, valve = hollow_tube(0.05, 0.045, 0.1), hollow_tube(0.05, 0.045, 0.2) + (0.1, 0, 0)
        beside = box_mesh((0.2, 0.052, -0.1), (0.3, 0.2, 0.1))
        self.assertEqual(contact_links({"elbow": elbow}, {"valve": valve, "beside": beside}), [Link("elbow", "valve", "geometry")])
        self.assertEqual(contact_links({"elbow": elbow, "valve": valve}, {}), [Link("elbow", "valve", "geometry")])


def bend(radius: float = 0.05, reach: float = 0.2) -> np.ndarray:
    """An elbow from the origin, where it runs along +X, to (reach, reach, 0), where it runs along +Y."""
    rings = []
    for angle in np.linspace(0, pi / 2, 7):
        centre, across = np.array((reach * sin(angle), reach * (1 - cos(angle)), 0)), np.array((-sin(angle), cos(angle), 0))
        rings.append(np.array([centre + radius * (cos(2 * pi * n / 16) * across + sin(2 * pi * n / 16) * np.array((0, 0, 1))) for n in range(16)]))
    sides = [np.array(triangle) for one, two in zip(rings, rings[1:]) for n in range(16) for m in [(n + 1) % 16] for triangle in ((one[n], one[m], two[m]), (one[n], two[m], two[n]))]
    caps = [np.array((ring[0], ring[n], ring[n + 1])) for ring in (rings[0], rings[-1]) for n in range(1, 15)]
    return np.array([*sides, *caps])


class ServiceFromClassTests(unittest.TestCase):
    def test_lamps_and_grilles_have_a_service_from_their_class(self) -> None:
        file = ifcopenshell.file(schema="IFC4")
        for name, kind in (("IfcLightFixture", "electrical"), ("IfcOutlet", "electrical"), ("IfcAirTerminal", "air"), ("IfcSanitaryTerminal", "unknown")):
            self.assertEqual(element_service(file.create_entity(name, ifcopenshell.guid.new(), Name="Part"), service_words())[0], kind)
        old = ifcopenshell.file(schema="IFC2X3")
        lamp, kind = old.createIfcFlowTerminal(ifcopenshell.guid.new(), Name="Part"), old.createIfcLightFixtureType(ifcopenshell.guid.new(), PredefinedType="POINTSOURCE")
        old.createIfcRelDefinesByType(ifcopenshell.guid.new(), RelatedObjects=[lamp], RelatingType=kind)
        self.assertEqual(element_service(lamp, service_words())[0], "electrical")


class UncertainJointTests(unittest.TestCase):
    def test_pipe_whose_two_ends_are_joined_already_is_not_joined_to_what_it_runs_into(self) -> None:
        straights = {"main": pipe((0, 0, 0), (4, 0, 0)), "small": pipe((2, 0.03, 0), (2, 1, 0), 0.03)}
        meshes = {"elbow": box_mesh((1.9, 1, -0.1), (2.1, 1.2, 0.1)), "reducer": box_mesh((1.9, -0.02, -0.05), (2.1, 0.03, 0.05)),
                  "tap": box_mesh((1.98, 0.5, 0.01), (2.02, 0.54, 0.1))}
        links = {name: Link("small", name, "geometry") for name in meshes}
        find = lambda *names: uncertain_joints(straights, [], [links[name] for name in names], meshes=meshes)
        self.assertEqual(len(find()), 1)
        self.assertEqual(len(find("elbow")), 1)
        self.assertEqual(find("elbow", "reducer"), [])
        self.assertEqual(len(find("elbow", "tap")), 1)  # two links, but the end at the main pipe is open


class EndToEndTests(unittest.TestCase):
    """A riser drawn as one pipe per storey: each pipe is linked at its far end only, and the joint between the two is not stored."""

    def found(self, second: Straight, *more: Link, meshes={}) -> list[Link]:
        straights = {"low": pipe((0, 0, 0), (0, 0, 3)), "high": second}
        links = [Link("elbow", "low", "ports"), Link("high", "tee", "ports"), *more]
        return end_to_end(straights, [Link("high", "low", "geometry")], links, {"elbow": box_mesh((-1, -1, -1), (1, 1, 0)), "tee": box_mesh((-1, -1, 6), (1, 1, 7)), **meshes})

    def test_equal_pipes_that_meet_exactly_are_joined(self) -> None:
        self.assertEqual(self.found(pipe((0, 0, 3), (0, 0, 6))), [Link("high", "low", "geometry")])

    def test_anything_less_exact_stays_uncertain(self) -> None:
        for reason, second in {"gap": pipe((0, 0, 3.004), (0, 0, 6)), "beside": pipe((0.004, 0, 3), (0.004, 0, 6)), "other size": pipe((0, 0, 3), (0, 0, 6), 0.08),
                               "bend": pipe((0, 0, 3), (3, 0, 3)), "same way": pipe((0, 0, 3), (0, 0, 1))}.items():
            with self.subTest(reason):
                self.assertEqual(self.found(second), [])

    def test_end_with_a_fitting_on_it_is_taken(self) -> None:
        coupling = {"coupling": box_mesh((-0.1, -0.1, 2.95), (0.1, 0.1, 3.05))}
        self.assertEqual(self.found(pipe((0, 0, 3), (0, 0, 6)), Link("coupling", "low", "ports"), meshes=coupling), [])


class JointFaceTests(unittest.TestCase):
    def assert_face(self, other: np.ndarray, centre, direction) -> None:
        for mesh in (bend(), bend()[:, ::-1]):  # the winding of the triangles must not matter
            found = joint_face(mesh, other)
            self.assertIsNotNone(found)
            np.testing.assert_allclose(found[0], centre, atol=1e-4)
            np.testing.assert_allclose(found[1], direction, atol=1e-6)
            self.assertAlmostEqual(found[2], 0.05, places=3)

    def test_joint_face_of_two_fittings(self) -> None:
        self.assert_face(bend() * (-1, 1, 1), (0, 0, 0), (1, 0, 0))

    def test_joint_face_on_the_side_of_equipment(self) -> None:
        self.assert_face(box_mesh((-1, -1, -1), (0, 1, 1)), (0, 0, 0), (1, 0, 0))
        self.assert_face(box_mesh((-1, 0.2, -1), (1, 1, 1)), (0.2, 0.2, 0), (0, -1, 0))

    def test_uneven_ring_is_a_round_end_and_a_square_is_not(self) -> None:
        """Revit's reducers have end faces whose corners lie on two circles, 6 % apart."""
        rings = [np.array([(x, r * cos(2 * pi * n / 16), r * sin(2 * pi * n / 16)) for n in range(16) for r in [size * (1 if n % 4 < 2 else 0.943)]]) for x, size in ((0.0, 0.0175), (0.05, 0.027))]
        reducer = np.concatenate([skin(*rings), *(np.array([(ring[0], ring[n], ring[n + 1]) for n in range(1, 15)]) for ring in rings)])
        found = joint_face(reducer, box_mesh((0.05, -1, -1), (1, 1, 1)))
        self.assertIsNotNone(found)
        np.testing.assert_allclose(found[0], (0.05, 0, 0), atol=0.001)
        self.assertAlmostEqual(found[2], 0.027, places=3)
        self.assertIsNone(joint_face(box_mesh((0, -0.1, -0.1), (0.1, 0.1, 0.1)), box_mesh((0.1, -1, -1), (1, 1, 1))))

    def test_end_that_is_pushed_into_the_other_part_is_a_face(self) -> None:
        self.assert_face(box_mesh((-1, -1, -1), (0.02, 1, 1)), (0, 0, 0), (1, 0, 0))

    def test_no_face_when_the_parts_do_not_meet_at_an_end(self) -> None:
        self.assertIsNone(joint_face(bend(), box_mesh((0.5, 0.5, 0.5), (1, 1, 1))))
        self.assertIsNone(joint_face(bend(), box_mesh((-1, -1, -1), (1, 1, -0.05))))
        both = np.concatenate([box_mesh((-1, -1, -1), (0, 1, 1)), box_mesh((-1, 0.2, -1), (1, 1, 1))])
        self.assertIsNone(joint_face(bend(), both))


class DuctDirectionTests(StraightCase):
    def test_linked_parts_settle_the_direction_of_a_duct(self) -> None:
        # The duct is 0.1 m long and 0.6 m wide, between two fittings, with a branch on its side.
        shape = box_mesh((0, -0.3, -0.15), (0.1, 0.3, 0.15))
        meshes = {"duct": shape, "before": box_mesh((-0.4, -0.3, -0.15), (0, 0.3, 0.15)), "after": box_mesh((0.1, -0.3, -0.15), (0.5, 0.3, 0.15)),
                  "branch": box_mesh((0.02, 0.3, -0.05), (0.08, 0.5, 0.05))}
        links = [Link(name, "duct", "ports") for name in ("before", "after", "branch")]
        found = settle_directions({"duct": fit_straight(shape)}, meshes, links)["duct"]
        self.assertTrue(found.direction_known)
        self.assert_straight(found, (0, 0, 0), (0.1, 0, 0), "rectangular", 0.6, 0.3)

    def test_direction_stays_open_without_evidence(self) -> None:
        shape = box_mesh((0, -0.3, -0.15), (0.1, 0.3, 0.15))
        duct = fit_straight(shape)
        meshes = {"duct": shape, "one": box_mesh((-0.4, -0.3, -0.15), (0, 0.3, 0.15)), "two": box_mesh((0, 0.3, -0.15), (0.1, 0.5, 0.15))}
        self.assertEqual(settle_directions({"duct": duct}, meshes, [])["duct"], duct)
        corner = settle_directions({"duct": duct}, meshes, [Link("duct", "one", "ports"), Link("duct", "two", "ports")])
        self.assertFalse(corner["duct"].direction_known)


class ServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.words = service_words()

    def kind(self, name: str) -> str:
        return service_kind([], name, self.words)[0]

    def test_every_kind_in_english_and_german(self) -> None:
        for kind, names in {
            "pressure": ("Pipe Types:Hot Water", "Rohr:Trinkwasser kalt", "S_TWK 2", "S_PWH_11"),
            "heating": ("Pipe Types:Mechanical Pipe", "Heizung Vorlauf", "H_VL 9"),
            "vent": ("Pipe Types:Vent", "Entlüftungsleitung"),
            "drain": ("Pipe Types:Waste", "Rohrtypen:Abwasser HT", "S_RW 1", "Storm"),
            "gas": ("Natural Gas", "Erdgas"),
            "sprinkler": ("Fire Protection Wet", "Sprinkleranlage"),
            "air": ("Supply Air", "Außenluft", "ZUL_R 2", "Round Duct:Taps"),
            "electrical": ("Conduit with Fittings:EMT", "Kabeltrasse"),
        }.items():
            for name in names:
                with self.subTest(name=name):
                    self.assertEqual(self.kind(name), kind)

    def test_every_kind_in_dutch_swedish_and_norwegian(self) -> None:
        for kind, names in {
            "pressure": ("koud water 22", "Warmtapwater", "Kallvatten KV1", "Varmvattencirkulation", "Kaldtvann", "Varmtvann"),
            "heating": ("CV aanvoer", "Verwarming retour", "Värme tillopp", "Kylvatten", "Varmeanlegg tur"),
            "vent": ("Ontluchting riolering", "Avloppsluftning", "Avløpslufting"),
            "drain": ("hwa afvoer", "Vuilwaterafvoer", "Spillvatten", "Dagvatten", "Spillvann", "Overvann"),
            "gas": ("Gasleiding", "Naturgas"),
            "sprinkler": ("Sprinklerinstallatie",),
            "air": ("Luchttoevoer", "Ventilatie afzuiging", "Tilluft TF01", "Frånluft", "Avtrekk"),
            "electrical": ("Kabelgoot", "Kabelstege"),
        }.items():
            for name in names:
                with self.subTest(name=name):
                    self.assertEqual(self.kind(name), kind)

    def test_system_wins_over_type_name(self) -> None:
        self.assertEqual(service_kind(["S_Schmutzwasser 3"], "Pipe Types:Cold Water", self.words), ("drain", "Schmutzwasser"))
        self.assertEqual(service_kind(["Level 2 North"], "Pipe Types:Cold Water", self.words), ("pressure", "Cold Water"))

    def test_unknown_name_is_unknown(self) -> None:
        self.assertEqual(service_kind([], "Pipe Types:Standard", self.words), ("unknown", ""))

    def test_vent_inside_a_longer_word_does_not_match(self) -> None:
        self.assertEqual(self.kind("Ventil DN20"), "unknown")

    def test_names_that_say_two_things_are_unknown(self) -> None:
        # A pipe that may be a drain must not be moved like a water pipe.
        self.assertEqual(service_kind([], "Hot Water Waste", self.words), ("unknown", "Hot Water, Waste"))
        self.assertEqual(service_kind(["H_VL 1", "S_SW 3"], "", self.words)[0], "unknown")
        self.assertEqual(self.kind("Sanitary Vent"), "vent")

    def test_system_of_an_element_is_read_from_the_model(self) -> None:
        model = ifcopenshell.file(schema="IFC4")
        element = model.createIfcPipeSegment(ifcopenshell.guid.new(), Name="Rohr:Standard:1")
        system = model.createIfcDistributionSystem(ifcopenshell.guid.new(), Name="A 12", PredefinedType="DOMESTICCOLDWATER")
        self.assertEqual(element_service(element, self.words)[0], "unknown")
        model.createIfcRelAssignsToGroup(ifcopenshell.guid.new(), RelatedObjects=[element], RelatingGroup=system)
        self.assertEqual(element_service(element, self.words)[0], "pressure")

    def test_service_is_read_from_the_property_medium(self) -> None:
        # DDS-CAD leaves the names of its pipes empty and writes what flows in them into its own properties.
        for medium, kind in (("Gulvvarme", "heating"), ("Tur varme", "heating"), ("KV", "pressure"), ("VV", "pressure"), ("Spillvann", "drain"), ("Tilluft 10", "air"), ("Annet", "unknown")):
            with self.subTest(medium=medium):
                model = ifcopenshell.file(schema="IFC4")
                element = model.createIfcPipeSegment(ifcopenshell.guid.new())
                value = model.createIfcPropertySingleValue("Medium", None, model.createIfcText(medium), None)
                properties = model.createIfcPropertySet(ifcopenshell.guid.new(), None, "Pset_DDS", None, [value])
                model.createIfcRelDefinesByProperties(ifcopenshell.guid.new(), RelatedObjects=[element], RelatingPropertyDefinition=properties)
                self.assertEqual(element_service(element, self.words)[0], kind)
                element.Name = "Natural Gas"
                self.assertEqual(element_service(element, self.words)[0], "gas")

    def test_layer_tells_the_service_when_nothing_else_does(self) -> None:
        for layer, kind in (("LEDNINGSNETT FOR KJØLEROMSYSTEMER", "heating"), ("LEDNINGSNETT FOR FORBRUKSVANN", "pressure"), ("LEDNINGSNETT FOR SPILLVANN", "drain"), ("0", "unknown")):
            for schema in ("IFC2X3", "IFC4"):
                with self.subTest(layer=layer, schema=schema):
                    model = ifcopenshell.file(schema=schema)
                    context = model.createIfcGeometricRepresentationContext(None, "Model", 3, 1e-5, model.createIfcAxis2Placement3D(model.createIfcCartesianPoint((0.0, 0.0, 0.0))))
                    shape = model.createIfcShapeRepresentation(context, "Body", "Brep", [model.createIfcCartesianPoint((0.0, 0.0, 0.0))])
                    element = model.createIfcFlowSegment(ifcopenshell.guid.new(), Representation=model.createIfcProductDefinitionShape(None, None, [shape]))
                    self.assertEqual(element_service(element, self.words), ("unknown", ""))
                    model.createIfcPresentationLayerAssignment(layer, None, [shape])
                    self.assertEqual(element_service(element, self.words)[0], kind)
                    element.Name = "Supply Air"
                    self.assertEqual(element_service(element, self.words)[0], "air")

    def test_short_names_of_water_count_only_as_medium(self) -> None:
        self.assertEqual(self.kind("Kabel 10 KV"), "unknown")

    def test_class_tells_the_service_when_no_name_does(self) -> None:
        model = ifcopenshell.file(schema="IFC4")
        self.assertEqual(element_service(model.createIfcDuctSegment(ifcopenshell.guid.new(), Name="A 1"), self.words), ("air", "IfcDuctSegment"))
        self.assertEqual(element_service(model.createIfcCableCarrierSegment(ifcopenshell.guid.new()), self.words), ("electrical", "IfcCableCarrierSegment"))


if __name__ == "__main__":
    unittest.main()
