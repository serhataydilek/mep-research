"""Choose one height for each of many nodes so that the total cost is as low as possible.

Every node has a cost for each height, and pairs of nodes have a table of costs by both heights.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence

import numpy as np

Pairs = Mapping[tuple[int, int], np.ndarray]


def merged(alone: np.ndarray, pairs: Pairs, group: Sequence[int]) -> tuple[np.ndarray, dict[tuple[int, int], np.ndarray]]:
    """The same costs when all nodes of a group have one height."""
    total, between_groups = np.zeros((max(group, default=-1) + 1, alone.shape[1])), {}
    np.add.at(total, np.array(group, dtype=int), alone)
    for (one, two), cost in pairs.items():
        first, second = group[one], group[two]
        if first == second:
            total[first] += cost.diagonal()
        else:
            key, cost = ((first, second), cost) if first < second else ((second, first), cost.T)
            between_groups[key] = between_groups.get(key, 0) + cost
    return total, between_groups


def total_cost(alone: np.ndarray, pairs: Pairs, chosen: np.ndarray) -> float:
    return float(alone[np.arange(len(chosen)), chosen].sum() + sum(cost[chosen[one], chosen[two]] for (one, two), cost in pairs.items()))


def improve(alone: np.ndarray, pairs: Pairs, start: np.ndarray, rounds: int = 60, patience: int = 15) -> np.ndarray:
    """Choose many nodes at once, again and again, until nothing gets better.

    Every round takes a set of nodes without a loop between them.  Their best heights together can be
    found exactly while all other nodes stay, so a round never makes the result worse.
    """
    near: dict[int, list[tuple[int, np.ndarray]]] = defaultdict(list)
    for (one, two), cost in pairs.items():
        near[one].append((two, cost))
        near[two].append((one, cost.T))
    chosen, random, quiet = start.copy(), np.random.default_rng(0), 0
    best = total_cost(alone, pairs, chosen)
    for _ in range(rounds):
        order, parent, taken, group = [], {}, set(), {}

        def find(node: int) -> int:
            while group[node] != node:
                node = group[node]
            return node

        for root in random.permutation(len(alone)).tolist():
            todo = [root]
            while todo:  # grow a tree along the pairs
                node = todo.pop(int(random.integers(len(todo))))
                if node in taken:
                    continue
                beside = [other for other, _ in near[node] if other in taken]
                roots = {find(other) for other in beside}
                if len(roots) < len(beside):  # it would close a loop
                    continue
                taken.add(node)
                group[node] = node
                for other in roots:
                    group[other] = node
                todo += [other for other, _ in near[node] if other not in taken]
        seen: set[int] = set()
        for root in sorted(taken):
            if root in seen:
                continue
            seen.add(root)
            parent[root], todo = -1, [root]
            while todo:
                node = todo.pop()
                order.append(node)
                for other, _ in near[node]:
                    if other in taken and other not in seen:
                        seen.add(other)
                        parent[other] = node
                        todo.append(other)
        cost = {node: alone[node].copy() for node in order}
        back: dict[int, np.ndarray] = {}
        for node in reversed(order):
            up = None
            for other, table in near[node]:
                if other not in taken:
                    cost[node] += table[:, chosen[other]]
                elif other == parent[node]:
                    up = table
            if up is not None:
                together = cost[node][:, None] + up
                back[node] = together.argmin(axis=0)
                cost[parent[node]] += together.min(axis=0)
        for node in order:
            chosen[node] = back[node][chosen[parent[node]]] if node in back else int(cost[node].argmin())
        now = total_cost(alone, pairs, chosen)
        quiet = 0 if now < best - 1e-9 else quiet + 1
        best = min(best, now)
        if quiet >= patience:
            break
    return chosen


def _priced(alone: np.ndarray, pairs: Pairs, most: float, impossible: float) -> tuple[np.ndarray, dict[tuple[int, int], np.ndarray]]:
    """The same costs, but with an upper limit for everything that is not impossible."""
    limit = lambda cost: np.where(cost < impossible / 2, np.minimum(cost, most), cost)
    return limit(alone), {key: limit(cost) for key, cost in pairs.items()}


def retry(alone: np.ndarray, pairs: Pairs, chosen: np.ndarray, tries: int = 40) -> np.ndarray:
    """Search again around the nodes that still cost something, from other heights and with all else kept.

    It ends after ``tries`` for every such node without an improvement.
    """
    near: dict[int, list[tuple[int, np.ndarray]]] = defaultdict(list)
    for (one, two), cost in pairs.items():
        near[one].append((two, cost))
        near[two].append((one, cost.T))
    chosen, random = chosen.copy(), np.random.default_rng(1)
    quiet = 0
    while len(costly := np.nonzero(alone[np.arange(len(chosen)), chosen] >= 0.9)[0]) * tries > quiet:
        quiet += 1
        region, size = [int(random.choice(costly))], int(random.integers(5, 60))
        seen = set(region)
        for node in region:
            for other, _ in near[node]:
                if other not in seen and len(region) < size:
                    seen.add(other)
                    region.append(other)
        place = {node: index for index, node in enumerate(region)}
        inner, own = {}, alone[region].copy()
        for node in region:
            for other, table in near[node]:
                if other not in place:
                    own[place[node]] += table[:, chosen[other]]
                elif node < other:
                    inner[place[node], place[other]] = table
        found = improve(own, inner, np.full(len(region), int(random.integers(alone.shape[1]))), rounds=30, patience=6)
        if total_cost(own, inner, found) < total_cost(own, inner, chosen[region]) - 1e-9:
            chosen[region], quiet = found, 0
    return chosen


def lowest(alone: np.ndarray, pairs: Pairs, group: Sequence[int], still: np.ndarray, *, impossible: float) -> np.ndarray:
    """The best heights found from several starts.  ``group`` names nodes that may move as one, ``still`` is no movement."""
    whole = improve(*merged(alone, pairs, group), np.full(max(group, default=-1) + 1, still[0] if len(still) else 0))
    found = [improve(alone, pairs, start) for start in (whole[list(group)] if len(still) else still, still)]
    soft = min(found, key=lambda chosen: total_cost(alone, pairs, chosen))
    for most in (1.5, 7.5):  # new clashes are cheap at first, so that ducts can pass each other
        soft = improve(*_priced(alone, pairs, most, impossible), soft)
    return min((*found, improve(alone, pairs, soft)), key=lambda chosen: total_cost(alone, pairs, chosen))
