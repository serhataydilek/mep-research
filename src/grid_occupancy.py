"""Which nodes of a grid lie close to triangles or inside a closed mesh."""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np

PAIRS = 400_000  # node and triangle pairs that are measured at once
PASSES = 6  # triangles side by side mark the same nodes, so each pass leaves out what the earlier ones marked
RAY_SHIFT = (1.31e-6, 2.17e-6)  # a ray exactly along a grid line could run through the edge between two triangles


def _ranges(line: np.ndarray, low: np.ndarray, high: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    first = np.searchsorted(line, low)
    return first, np.maximum(np.searchsorted(line, high, "right") - first, 0)


def _pairs(counts: np.ndarray) -> tuple[np.ndarray, list[np.ndarray]]:
    """Every combination of steps within the counts of each row: the row numbers, and the step along each column."""
    size = counts.prod(axis=1)
    row = np.repeat(np.arange(len(counts)), size)
    number = np.arange(size.sum()) - np.repeat(np.cumsum(size) - size, size)
    steps = []
    for column in range(counts.shape[1] - 1, -1, -1):
        number, step = np.divmod(number, counts[row, column])
        steps.append(step)
    return row, steps[::-1]


def _batches(sizes: np.ndarray) -> list[slice]:
    """Slices of rows with about PAIRS pairs each."""
    cuts = np.unique(np.searchsorted(np.cumsum(sizes), np.arange(PAIRS, sizes.sum(), PAIRS)))
    return [slice(a, b) for a, b in zip([0, *cuts], [*cuts, len(sizes)]) if b > a]


def _dot(one: np.ndarray, two: np.ndarray) -> np.ndarray:
    return np.einsum("ij,ij->i", one, two)


def _squared_distance(points: np.ndarray, triangles: np.ndarray) -> np.ndarray:
    """Squared distance of every point to its own triangle."""
    a, ab, ac = triangles[:, 0], triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0]
    from_a = points - a

    def to_edge(relative: np.ndarray, along: np.ndarray) -> np.ndarray:
        length = _dot(along, along)
        share = np.clip(_dot(relative, along) / np.where(length > 0, length, 1), 0, 1)
        rest = relative - share[:, None] * along
        return _dot(rest, rest)

    nearest = np.minimum(np.minimum(to_edge(from_a, ab), to_edge(from_a, ac)), to_edge(from_a - ab, ac - ab))
    normal = np.cross(ab, ac)
    area = _dot(normal, normal)
    proper = area > 1e-16
    scale = np.where(proper, 1 / np.where(proper, area, 1), 0)
    v, w = _dot(np.cross(from_a, ac), normal) * scale, _dot(np.cross(ab, from_a), normal) * scale
    return np.where(proper & (v >= 0) & (w >= 0) & (v + w <= 1), _dot(from_a, normal) ** 2 * scale, nearest)


def mark_near(axes: Sequence[np.ndarray], triangles: np.ndarray, reach: float, marked: np.ndarray) -> None:
    """Mark the nodes that are closer than ``reach`` to one of the triangles."""
    low, high = triangles.min(axis=1) - reach, triangles.max(axis=1) + reach
    firsts, counts = (np.stack(item, axis=1) for item in zip(*(_ranges(line, low[:, n], high[:, n]) for n, line in enumerate(axes))))
    used = counts.all(axis=1)
    triangles, firsts, counts, flat = triangles[used].astype(float), firsts[used], counts[used], marked.reshape(-1)
    strides = np.array([marked.shape[1] * marked.shape[2], marked.shape[2], 1])
    for start in range(min(PASSES, len(triangles))):
        mine, first, count = triangles[start::PASSES], firsts[start::PASSES], counts[start::PASSES]
        for part in _batches(count.prod(axis=1)):
            row, steps = _pairs(count[part])
            place = [first[part][row, n] + step for n, step in enumerate(steps)]
            node = place[0] * strides[0] + place[1] * strides[1] + place[2]
            left = np.flatnonzero(~flat[node])
            row, node, points = row[left], node[left], np.stack([line[item[left]] for line, item in zip(axes, place)], axis=1)
            corner = points - mine[part][row, 0]  # close to a corner is close enough, and quick to see
            sure = _dot(corner, corner) < reach * reach
            flat[node[sure]] = True
            left = np.flatnonzero(~flat[node])
            flat[node[left][_squared_distance(points[left], mine[part][row[left]]) < reach * reach]] = True


def closed(triangles: np.ndarray) -> np.ndarray:
    """The mesh with its openings closed.  Pipes and ducts are often tubes without ends.

    An edge with an odd number of triangles borders an opening.  Joined edges of that kind get triangles to their common centre.
    """
    places, corners = np.unique(np.round(triangles.reshape(-1, 3).astype(float), 5), axis=0, return_inverse=True)
    corners = corners.reshape(-1, 3)
    edges = np.sort(np.concatenate([corners[:, [0, 1]], corners[:, [1, 2]], corners[:, [2, 0]]]), axis=1)
    edges, counts = np.unique(edges[edges[:, 0] != edges[:, 1]], axis=0, return_counts=True)
    edges = edges[counts % 2 == 1]
    if not len(edges):
        return triangles
    group = np.arange(len(places))
    while True:  # every corner takes the lowest number among the corners that it is joined to
        lowest = np.minimum(group[edges[:, 0]], group[edges[:, 1]])
        after = group.copy()
        np.minimum.at(after, edges.reshape(-1), np.repeat(lowest, 2))
        if (after == group).all():
            break
        group = after
    used = np.unique(edges)
    centres, sizes = np.zeros((len(places), 3)), np.bincount(group[used], minlength=len(places))
    np.add.at(centres, group[used], places[used])
    middle = centres[group[edges[:, 0]]] / sizes[group[edges[:, 0]]][:, None]
    return np.concatenate([triangles, np.stack([places[edges[:, 0]], places[edges[:, 1]], middle], axis=1)])


def mark_inside(axes: Sequence[np.ndarray], triangles: np.ndarray, marked: np.ndarray) -> None:
    """Mark the nodes inside a mesh: those with an odd number of triangles ahead along the first axis, once its openings are closed."""
    triangles = closed(triangles)
    lines = [axes[1] + RAY_SHIFT[0], axes[2] + RAY_SHIFT[1]]
    low, high = triangles.min(axis=1), triangles.max(axis=1)
    firsts, counts = (np.stack(item, axis=1) for item in zip(*(_ranges(line, low[:, n + 1], high[:, n + 1]) for n, line in enumerate(lines))))
    used = counts.all(axis=1)
    triangles, firsts, counts = triangles[used].astype(float), firsts[used], counts[used]
    hits = np.zeros((len(axes[0]) + 1, len(axes[1]), len(axes[2])), dtype=np.int32)
    for part in _batches(counts.prod(axis=1)) if len(triangles) else ():
        row, steps = _pairs(counts[part])
        y, z = (firsts[part][row, n] + step for n, step in enumerate(steps))
        a, ab, ac = (item[part][row] for item in (triangles[:, 0], triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0]))
        from_y, from_z, area = lines[0][y] - a[:, 1], lines[1][z] - a[:, 2], ab[:, 1] * ac[:, 2] - ab[:, 2] * ac[:, 1]
        proper = np.abs(area) > 1e-14
        scale = np.where(proper, 1 / np.where(proper, area, 1), 0)
        v, w = (from_y * ac[:, 2] - from_z * ac[:, 1]) * scale, (ab[:, 1] * from_z - ab[:, 2] * from_y) * scale
        hit = np.flatnonzero(proper & (v >= 0) & (w >= 0) & (v + w <= 1))
        x = a[hit, 0] + v[hit] * ab[hit, 0] + w[hit] * ac[hit, 0]
        np.add.at(hits, (np.searchsorted(axes[0], x), y[hit], z[hit]), 1)
    marked |= np.cumsum(hits[::-1], axis=0)[::-1][1:] % 2 == 1
