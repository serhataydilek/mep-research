"""Tests for the clinic network rules and for the published clinic results."""

from __future__ import annotations

import json
import unittest

import numpy as np

from src.clinic_coordination import OUTPUT, ends_in_equipment, group_places, movable_network, surface_clashes
from src.mesh_detours import Repair, box_mesh, tube_mesh


class MovableNetworkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.axes = {name: ((n, 0, 0), (n + 1, 0, 0), 0.02) for n, name in enumerate(("hot", "hot2", "waste", "to_sink"))}
        self.kinds = {
            "hot": ("IfcFlowSegment", "Hot Water"), "hot2": ("IfcFlowSegment", "Hot Water"), "to_sink": ("IfcFlowSegment", "Hot Water"),
            "waste": ("IfcFlowSegment", "Waste"), "tee": ("IfcFlowFitting", ""), "mixed": ("IfcFlowFitting", ""),
            "adapter": ("IfcFlowFitting", ""), "cap": ("IfcFlowFitting", ""), "sink": ("IfcFlowTerminal", ""),
        }
        self.centres = {name: (0.0, 0.0, 0.0) for name in self.kinds}
        self.links = [("hot", "tee"), ("tee", "hot2"), ("tee", "to_sink"), ("hot2", "mixed"), ("mixed", "waste"), ("to_sink", "adapter"), ("adapter", "sink"), ("hot", "cap")]

    def test_only_parts_that_serve_the_chosen_systems_may_move(self) -> None:
        network, stuck = movable_network(self.kinds, self.links, self.axes, self.centres, ("Hot Water",))
        self.assertEqual(set(network.segments), {"hot", "hot2", "to_sink"})
        self.assertEqual(set(network.fittings), {"tee"})
        self.assertEqual(stuck, {"adapter", "cap"})
        self.assertIn(("mixed", "waste"), self.links)
        self.assertNotIn(("mixed", "waste"), network.links)
        self.assertIn(("hot2", "mixed"), network.links)

    def test_segment_without_an_exact_axis_stays(self) -> None:
        del self.axes["hot2"]
        network, stuck = movable_network(self.kinds, self.links, self.axes, self.centres, ("Hot Water",))
        self.assertNotIn("hot2", network.segments)
        self.assertIn("hot2", stuck)


class SurfaceClashTests(unittest.TestCase):
    def test_clash_is_reported_with_its_place(self) -> None:
        hard = {"beam": box_mesh((1, -1, -1), (1.2, 1, 1)), "far": box_mesh((5, 5, 5), (6, 6, 6))}
        found = surface_clashes({"pipe": tube_mesh([(0, 0, 0), (3, 0, 0)], 0.05)}, hard)
        self.assertEqual(list(found), [("pipe", "beam")])
        np.testing.assert_allclose(found["pipe", "beam"], (1.1, 0, 0), atol=0.01)


    def test_pipe_ending_in_equipment_is_a_connection_and_a_passing_pipe_is_not(self) -> None:
        chiller = ("IfcEnergyConversionDevice", "Chiller", box_mesh((0, -1, -1), (2, 1, 1)))
        duct = ("IfcFlowSegment", "Duct", chiller[2])
        self.assertTrue(ends_in_equipment([(1, 0, 0), (5, 0, 0)], chiller))
        self.assertFalse(ends_in_equipment([(-1, 0, 0), (5, 0, 0)], chiller))
        self.assertFalse(ends_in_equipment([(1, 0, 0), (5, 0, 0)], duct))


class PlaceTests(unittest.TestCase):
    def test_every_clash_belongs_to_the_nearest_repair_and_no_place_is_empty(self) -> None:
        one = Repair("CLEARED", frozenset({"p"}), spots=((0.0, 0.0, 0.0),))
        two = Repair("CLEARED", frozenset({"p"}), spots=((5.0, 0.0, 0.0),))
        rest = Repair("NOT_CLEARED", frozenset({"p"}), spots=((5.4, 0.0, 0.0),))
        clashes = {("p", "beam"): [0.1, 0, 0], ("p", "footing"): [5.1, 0, 0]}
        places = group_places([one, two, rest], clashes)
        self.assertEqual([(place, pairs) for place, pairs in places], [([one], [("p", "beam")]), ([two, rest], [("p", "footing")])])


@unittest.skipUnless(OUTPUT.exists(), "clinic results are not part of this checkout")
class PublishedClinicResultTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.payload = json.loads(OUTPUT.read_text(encoding="utf-8"))

    def test_summary_matches_the_listed_places(self) -> None:
        summary, places = self.payload["summary"], self.payload["places"]
        self.assertEqual(summary["places"], len(places))
        self.assertEqual(summary["places_repaired"], sum(place["status"] == "CLEARED" for place in places))
        self.assertTrue(all(place["original_clashes"] for place in places))
        self.assertEqual(summary["clashes_after"], sum(len(place["original_clashes"]) for place in places if place["status"] != "CLEARED"))
        self.assertEqual(summary["clashes_before"], sum(len(place["original_clashes"]) for place in places))

    def test_repaired_places_are_clash_free_and_continuous(self) -> None:
        summary = self.payload["summary"]
        self.assertEqual((summary["new_pipe_clashes"], summary["new_pipe_to_new_pipe_clashes"]), (0, 0))
        for place in self.payload["places"]:
            with self.subTest(place=place["place_id"]):
                self.assertIn(place["status"], ("CLEARED", "PARTLY_CLEARED", "NOT_CLEARED"))
                self.assertEqual(place["status"] == "NOT_CLEARED", not place["new_pipes"])
                self.assertEqual(place["status"] == "CLEARED", not place["reasons"])
                if place["status"] == "NOT_CLEARED":
                    continue
                # The full clearance is not demanded beside an end that cannot move, but nothing may touch.
                self.assertGreater(1.0 if place["minimum_gap_m"] is None else place["minimum_gap_m"], 0.0)
                for pipe in place["new_pipes"]:
                    steps = np.diff(np.array(pipe["points_m"]), axis=0)
                    self.assertTrue((np.linalg.norm(steps, axis=1) > 0).all())


if __name__ == "__main__":
    unittest.main()
