from itertools import product
import unittest

import numpy as np

from src.height_search import improve, lowest, merged, retry, total_cost


def problem(seed, nodes=6, heights=5, pairs=9):
    random = np.random.default_rng(seed)
    alone, tables = random.integers(0, 6, (nodes, heights)).astype(float), {}
    for _ in range(pairs):
        one, two = sorted(random.choice(nodes, 2, replace=False).tolist())
        tables[one, two] = random.integers(0, 6, (heights, heights)).astype(float)
    return alone, tables


class HeightSearchTests(unittest.TestCase):
    def test_finds_the_best_of_all_choices(self) -> None:
        for seed in range(12):
            with self.subTest(seed):
                alone, pairs = problem(seed)
                best = min(total_cost(alone, pairs, np.array(choice)) for choice in product(range(5), repeat=6))
                found = retry(alone, pairs, lowest(alone, pairs, [0, 0, 1, 1, 2, 2], np.full(6, 2), impossible=1e6), tries=20)
                self.assertEqual(total_cost(alone, pairs, found), best)

    def test_never_gets_worse_and_is_the_same_every_time(self) -> None:
        alone, pairs = problem(3, nodes=40, pairs=90)
        start = np.full(40, 2)
        found = improve(alone, pairs, start, rounds=3)
        self.assertLessEqual(total_cost(alone, pairs, found), total_cost(alone, pairs, start))
        self.assertEqual(found.tolist(), improve(alone, pairs, start, rounds=3).tolist())

    def test_nodes_of_a_group_have_one_height(self) -> None:
        alone, pairs = problem(5)
        group = [0, 1, 0, 1, 1, 0]
        together = merged(alone, pairs, group)
        for choice in product(range(5), repeat=2):
            self.assertAlmostEqual(total_cost(*together, np.array(choice)), total_cost(alone, pairs, np.array(choice)[group]))

    def test_no_nodes(self) -> None:
        self.assertEqual(lowest(np.zeros((0, 5)), {}, [], np.zeros(0, int), impossible=1e6).tolist(), [])


if __name__ == "__main__":
    unittest.main()
