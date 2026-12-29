"""Check pipe sizes against the flow that the file states, and that drains never get smaller on their way out."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from .building_repair import Report
from .drain_network import Joints, read_branches
from .duct_runs import is_upright
from .engineering import Issue, Rules, use_of

SMALLER = 0.94  # the same nominal size differs by up to 5 % between materials, such as 42 mm steel and 40 mm plastic
SAME_SIZE_M = 0.001
WATER = ("cold water", "hot water", "water", "heating", "cooling")
CLOSET_M = ((0.1, 0.12), (0.08, 0.095))  # from 4 to 3 inches right at a water closet is no reduction
NO_REDUCTION = "International Plumbing Code 704.2 and general practice: a drain must not get smaller in the direction of the flow"
KEEP_SIZE = "rule of this project: a repair keeps the size of the pipe"


@dataclass(frozen=True)
class Sizes:
    issues: tuple[Issue, ...]
    checked: Mapping[str, tuple[int, int, int]]  # for each rule: pipes checked, pipes that it is meant for, and those of them without a value in the rules


def _middle(report: Report, name: str) -> tuple[float, float, float]:
    line = report.straights[name]
    return tuple(np.round(np.add(line.start, line.end) / 2, 3).tolist())


def _downstream(report: Report) -> dict[str, set[str]]:
    """For every drain pipe the next pipes that its water reaches, where the way of the water is known."""
    joints, onward = Joints(report), defaultdict(set)
    flow = {name: way for branch in read_branches(report, joints) for name, way in branch.flows.items() if way is not None}
    drains = {name for name in joints.pipes if report.services[name][1] == "drain"}
    # Water falls through an upright pipe.
    flow |= {name: report.straights[name].start[2] > report.straights[name].end[2] for name in drains if is_upright(report, name)}
    for name in sorted(flow):
        todo, seen = [other for other in joints.of(name) if joints.end_at(name, other) == int(flow[name])], {name}
        came_from = {other: name for other in todo}
        while todo:
            other = todo.pop()
            if other in seen:
                continue
            seen.add(other)
            if other in joints.pipes:
                if other in flow and joints.end_at(other, came_from[other]) in (int(not flow[other]), None):
                    onward[name].add(other)
            elif joints.fittings.get(other) == "drain":
                for after in joints.of(other) - seen:
                    came_from[after] = other
                    todo.append(after)
    return onward


def check_sizes(report: Report, rules: Rules, places: Sequence[Mapping[str, Any]]) -> Sizes:
    """Speed of water, load of level drains, drains that get smaller, and new pipes of another size than the old ones."""
    issues, counts = [], {"speed": [0, 0, 0], "drain_units": [0, 0, 0]}
    for name, data in sorted(report.data.items()):
        if name not in report.straights:
            continue
        use, outer = use_of(report, name), report.straights[name].width_m
        level_drain = use == "drain" and not is_upright(report, name)
        for table, value, code, wanted in (("speed", data.speed_ms, "TOO_FAST", use in WATER), ("drain_units", data.fixture_units, "TOO_MANY_UNITS", level_drain)):
            if not wanted:
                continue
            counts[table][1] += 1
            if (limit := rules.value(table, use, outer, data.inner_m)) is None:
                counts[table][2] += 1
                continue
            if value is None or data.inner_m is None:
                continue
            counts[table][0] += 1
            if value > limit.value * (1 + 1e-6):
                issues.append(Issue("sizes", code, name, round(value, 3), limit.value, limit.source, _middle(report, name)))
    before: dict[str, str] = {}  # the largest pipe that runs into a smaller one
    at_fixture = {name for link in report.links for name, other in ((link.first, link.second), (link.second, link.first)) if report.services.get(other, ("",))[0] == "IfcFlowTerminal"}
    closet = lambda one, two: one in at_fixture and all(low <= report.straights[name].width_m <= high for name, (low, high) in zip((one, two), CLOSET_M))
    for name, others in sorted(_downstream(report).items()):
        for other in others:
            wide = report.straights[name].width_m
            if report.straights[other].width_m < SMALLER * wide and not closet(name, other) and wide > (report.straights[before[other]].width_m if other in before else 0):
                before[other] = name
    issues += [Issue("sizes", "SMALLER_DOWNSTREAM", name, report.straights[name].width_m, report.straights[other].width_m, NO_REDUCTION, _middle(report, name), other_id=other) for name, other in sorted(before.items())]
    for place in places:
        sizes = [report.straights[name].width_m for name in place["removed_ids"] if name in report.straights]
        for pipe in place["new_pipes"]:
            width = 2 * pipe["radius_m"]
            if sizes and (nearest := min(sizes, key=lambda size: abs(size - width))) and abs(nearest - width) > SAME_SIZE_M:
                issues.append(Issue("sizes", "REPAIR_CHANGED_SIZE", f"place {place['place_id']}", round(width, 5), nearest, KEEP_SIZE, tuple(pipe["points_m"][0]), by_repair=True))
    return Sizes(tuple(issues), {table: tuple(count) for table, count in counts.items()})
