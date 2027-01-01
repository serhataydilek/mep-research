"""Find the parts near a place quickly, in a building with tens of thousands of them."""

from __future__ import annotations

from collections import defaultdict

import numpy as np

SQUARE_M = 4.0
MOST_SQUARES = 9  # a part over more squares than this is compared every time


class Boxes:
    """Boxes around parts, sorted into squares of the plan."""

    def __init__(self, low: np.ndarray, high: np.ndarray) -> None:
        self.low, self.high = low, high
        first, last = (np.floor(side[:, :2] / SQUARE_M).astype(int) for side in (low, high))
        wide = np.prod(last - first + 1, axis=1) > MOST_SQUARES
        squares: dict[tuple[int, int], list[int]] = defaultdict(list)
        for number in np.flatnonzero(~wide).tolist():
            (a, b), (c, d) = first[number].tolist(), last[number].tolist()
            for x in range(a, c + 1):
                for y in range(b, d + 1):
                    squares[x, y].append(number)
        self.wide = np.flatnonzero(wide)
        self.squares = {square: np.array(numbers) for square, numbers in squares.items()}

    def touching(self, low: np.ndarray, high: np.ndarray) -> np.ndarray:
        """The numbers of the boxes that overlap a box, in their order."""
        (a, b), (c, d) = (np.floor(np.asarray(side)[:2] / SQUARE_M).astype(int).tolist() for side in (low, high))
        if (c - a + 1) * (d - b + 1) > len(self.squares):
            return np.flatnonzero(((self.low < high) & (self.high > low)).all(axis=1))
        found = [self.squares[x, y] for x in range(a, c + 1) for y in range(b, d + 1) if (x, y) in self.squares]
        numbers = np.unique(np.concatenate([self.wide, *found]))
        return numbers[((self.low[numbers] < high) & (self.high[numbers] > low)).all(axis=1)]
