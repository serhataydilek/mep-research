"""Write a repaired building as IFC files.

The input is the original folder and the results file of ``src.building_repair``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

from .mesh_routing import Point

SHORTEST_M = 1e-4  # shorter pieces are rounding
ON_LINE_M = 1e-3  # results are rounded to 0.01 mm


@dataclass(frozen=True)
class Piece:
    """One pipe or fitting of a repaired place, in metres."""

    kind: Literal["pipe", "elbow", "tee", "reducer"]
    ends: tuple[Point, ...]
    centre: Point
    radius_m: float
    body_radius_m: float
    kept: bool = False
    guessed: bool = False


def _point(values: Sequence[float]) -> Point:
    return tuple(map(float, values))


def _stretches(start: np.ndarray, end: np.ndarray, taken: Sequence[tuple[np.ndarray, np.ndarray]]) -> list[tuple[Point, Point]]:
    """What is left of a straight line without the parts between the given pairs of points."""
    length = float(np.linalg.norm(end - start))
    along = (end - start) / length
    cuts = []
    for pair in taken:
        places = [float((point - start) @ along) for point in pair]
        if all(np.linalg.norm(start + along * place - point) < ON_LINE_M for place, point in zip(places, pair)):
            cuts.append((min(places), max(places)))
    left, at = [], 0.0
    for low, high in [*sorted(cuts), (length, length)]:
        if min(low, length) - at > SHORTEST_M:
            left.append((_point(start + along * at), _point(start + along * min(low, length))))
        at = max(at, high)
    return left


def pieces(place: Mapping[str, Any]) -> list[Piece]:
    """The parts of a repaired place: new pipes, leftover pipes, fittings."""
    taken = []
    for item in place["fittings"]:
        ends, centre = np.array(item["ends_m"], float), np.array(item["position_m"], float)
        taken += [(ends[0], ends[1])] if item["kind"] == "reducer" else [(centre, end) for end in ends]
    pipe = lambda ends, radius, kept: Piece("pipe", ends, _point(np.mean(ends, axis=0)), radius, radius, kept)
    found = []
    for line in place["new_pipes"]:
        points = np.array(line["points_m"], float)
        for start, end in zip(points, points[1:]):
            found += [pipe(ends, line["radius_m"], False) for ends in _stretches(start, end, taken)]
    found += [pipe((_point(line["points_m"][0]), _point(line["points_m"][-1])), line["radius_m"], True) for line in place["kept_pipes"]]
    return found + [Piece(item["kind"], tuple(map(_point, item["ends_m"])), _point(item["position_m"]), item["radius_m"], item["body_radius_m"], guessed=item["derived_size"])
                    for item in place["fittings"]]


def joints(items: Sequence[Piece], tolerance_m: float = 0.002) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    """Pairs of ends, as (piece, end), that lie at the same place.  Every end is used once, the closest pairs first."""
    ends = [(n, k) for n, item in enumerate(items) for k in range(len(item.ends))]
    points = np.array([items[n].ends[k] for n, k in ends]).reshape(-1, 3)
    apart = np.linalg.norm(points[:, None] - points[None], axis=2)
    close = [(apart[a, b], a, b) for a, b in np.argwhere(np.triu(apart <= tolerance_m, 1)) if ends[a][0] != ends[b][0]]
    used: set[int] = set()
    pairs = []
    for _, a, b in sorted(close):
        if not used & {a, b}:
            used |= {a, b}
            pairs.append((ends[a], ends[b]))
    return sorted(pairs)
