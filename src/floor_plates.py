"""Tell the floor of a ribbed floor plate from its ribs.

Precast floors come as plates with ribs below, and files often call such a plate a beam.  A pipe may pass
the thin floor between the ribs, as it may pass any floor.  The ribs carry the floor and stay hard.
"""

from __future__ import annotations

import numpy as np

from .grid_occupancy import closed

THICKEST_M = 0.15
NARROWEST_M = 1.0  # steel and concrete beams have flanges too, but these are no floors
SHALLOWEST_RIB_M = 0.05
RIB_SHARE = 0.8  # ribs run along most of the plate
LEVEL_M = 0.001


def _facing(triangles: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Area in plan of each level triangle, more than nothing if it faces up, and its height."""
    cross = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
    return np.where(np.ptp(triangles[..., 2], axis=1) < LEVEL_M, cross[:, 2] / 2, 0.0), triangles[..., 2].mean(axis=1)


def _above(triangles: np.ndarray, height: float) -> np.ndarray:
    """The part of a surface above a height.  What lies in the cut itself is left out."""
    over = triangles[..., 2] - height
    over = np.where(np.abs(over) < LEVEL_M, 0.0, over)
    kept, crossing = triangles[(over >= 0).all(axis=1) & (over > 0).any(axis=1)], (over > 0).any(axis=1) & (over < 0).any(axis=1)
    pieces = [kept]
    for triangle, far in zip(triangles[crossing], over[crossing]):
        corners = []
        for n in range(3):
            one, two, a, b = triangle[n], triangle[(n + 1) % 3], far[n], far[(n + 1) % 3]
            if a >= 0:
                corners.append(one)
            if a * b < 0:
                first, second, c, d = (one, two, a, b) if a > 0 else (two, one, b, a)  # the same point from both triangles at an edge
                corners.append(first + c / (c - d) * (second - first))
        pieces.append(np.array([[corners[0], corners[n], corners[n + 1]] for n in range(1, len(corners) - 1)]))
    return np.concatenate(pieces)


def split_plate(mesh: np.ndarray) -> tuple[np.ndarray, np.ndarray] | None:
    """The ribs and the floor of a level plate with ribs below, or None for any other part."""
    mesh = mesh.astype(float)
    area, height = _facing(mesh)
    bottom, top = float(mesh[..., 2].min()), float(mesh[..., 2].max())
    floor = float(area[height > top - LEVEL_M].sum())
    points = mesh.reshape(-1, 3)[:, :2] - mesh.reshape(-1, 3)[:, :2].mean(axis=0)
    _, axes = np.linalg.eigh(points.T @ points)
    length = float(np.ptp(points @ axes, axis=0).max())
    if floor < NARROWEST_M * length:
        return None
    below = np.flatnonzero((area < 0) & (height > top - THICKEST_M) & (height > bottom + SHALLOWEST_RIB_M) & (height < top - LEVEL_M))
    if not len(below):
        return None
    under = float(np.average(height[below], weights=-area[below]))
    if np.abs(height[below] - under).max() > LEVEL_M or -area[below].sum() < floor / 2:
        return None
    above, ribs = _above(mesh, under), _above(mesh * [1, 1, -1], -under) * [1, 1, -1]
    along = axes[:, np.ptp(points @ axes, axis=0).argmax()]
    if not len(ribs) or np.ptp(ribs[..., :2] @ along) < RIB_SHARE * length:  # a wide head on something
        return None
    return closed(ribs), closed(above)
