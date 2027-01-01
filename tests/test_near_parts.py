import unittest

import numpy as np

from src.near_parts import Boxes


class BoxesTests(unittest.TestCase):
    def test_same_as_comparing_all(self) -> None:
        random = np.random.default_rng(3)
        low = random.uniform(-40, 40, (2000, 3))
        high = low + random.exponential(1.5, (2000, 3)) * np.where(random.random((2000, 1)) < 0.02, 20, 1)
        boxes = Boxes(low, high)
        self.assertGreater(len(boxes.wide), 0)
        for size in (0.01, 1.0, 9.0, 200.0):
            for centre in random.uniform(-45, 45, (100, 3)):
                near, far = centre - size / 2, centre + size / 2
                np.testing.assert_array_equal(boxes.touching(near, far), np.flatnonzero(((low < far) & (high > near)).all(axis=1)))

    def test_edges_and_nothing(self) -> None:
        boxes = Boxes(np.array([[0.0, 0, 0]]), np.array([[4.0, 4, 4]]))
        self.assertEqual(boxes.touching(np.array([4.0, 0, 0]), np.array([5.0, 1, 1])).tolist(), [])  # they only touch
        self.assertEqual(boxes.touching(np.array([3.9, 0, 0]), np.array([5.0, 1, 1])).tolist(), [0])
        self.assertEqual(Boxes(np.zeros((0, 3)), np.zeros((0, 3))).touching(np.zeros(3), np.ones(3)).tolist(), [])


if __name__ == "__main__":
    unittest.main()
