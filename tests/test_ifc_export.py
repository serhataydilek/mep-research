import unittest

import numpy as np

from src.ifc_export import joints, pieces


def fitting(kind, centre, *ends, radius=0.05):
    return {"kind": kind, "position_m": list(centre), "ends_m": [list(end) for end in ends], "radius_m": radius, "body_radius_m": radius + 0.01, "derived_size": False}


def place(new, fittings=(), kept=(), radius=0.05):
    line = lambda points: {"radius_m": radius, "points_m": [list(point) for point in points]}
    return {"new_pipes": [line(points) for points in new], "kept_pipes": [line(points) for points in kept], "fittings": list(fittings)}


U_SHAPE = place([[(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)]],
                [fitting("elbow", (1, 0, 0), (0.9, 0, 0), (1, 0.1, 0)), fitting("elbow", (1, 1, 0), (1, 0.9, 0), (0.9, 1, 0))], [[(-1, 0, 0), (0, 0, 0)]])
TEE = place([[(0, 0, 0), (2, 0, 0)], [(1, 1, 0), (1, 0, 0)]], [fitting("tee", (1, 0, 0), (0.9, 0, 0), (1.1, 0, 0), (1, 0.1, 0))])


class PieceTests(unittest.TestCase):
    def test_straight_pieces_stop_at_the_fittings(self) -> None:
        pipes = [item for item in pieces(U_SHAPE) if item.kind == "pipe" and not item.kept]
        self.assertEqual([round(float(np.linalg.norm(np.subtract(*item.ends))), 6) for item in pipes], [0.9, 0.8, 0.9])
        self.assertEqual([item.kind for item in pieces(U_SHAPE) if item.kept], ["pipe"])

    def test_reducer_takes_its_length_from_the_pipe(self) -> None:
        items = pieces(place([[(0, 0, 0), (1, 0, 0)]], [fitting("reducer", (0.05, 0, 0), (0, 0, 0), (0.1, 0, 0))]))
        self.assertEqual([(item.kind, item.ends) for item in items], [("pipe", ((0.1, 0.0, 0.0), (1.0, 0.0, 0.0))), ("reducer", ((0.0, 0.0, 0.0), (0.1, 0.0, 0.0)))])

    def test_tee_cuts_the_run_in_two(self) -> None:
        items = pieces(TEE)
        self.assertEqual([item.kind for item in items], ["pipe", "pipe", "pipe", "tee"])
        self.assertEqual({joint for pair in joints(items) for joint in pair if joint[0] == 3}, {(3, 0), (3, 1), (3, 2)})

    def test_every_inner_end_is_joined_once(self) -> None:
        for name, item, open_ends in (("u", U_SHAPE, {(-1, 0, 0), (0, 1, 0)}), ("tee", TEE, {(0, 0, 0), (2, 0, 0), (1, 1, 0)})):
            with self.subTest(name):
                items = pieces(item)
                joined = [end for pair in joints(items) for end in pair]
                self.assertEqual(len(joined), len(set(joined)))
                self.assertEqual({end for n, piece in enumerate(items) for k, end in enumerate(piece.ends) if (n, k) not in joined}, open_ends)


if __name__ == "__main__":
    unittest.main()
