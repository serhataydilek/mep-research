"""Move whole level runs of ducts to a free height.

Going round an obstacle costs a duct four bends and a lot of pressure.  A run of level ducts is
therefore moved up or down in one piece, whatever its shape.  The upright ducts at its ends get
longer or shorter, and flexible ducts are drawn anew, so that no bend is added.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np

from .building_repair import Report, _neighbours

UPRIGHT_COSINE = 0.9998  # about one degree: a duct that leans more cannot get longer without leaving its place
RIGID = ("IfcFlowFitting", "IfcFlowController")

EndKind = Literal["upright", "flexible", "fixed"]


@dataclass(frozen=True)
class RunEnd:
    part: str  # the part that does not belong to the run
    kind: EndKind
    at: str  # the part of the run that it is joined to


@dataclass(frozen=True)
class Run:
    """Ducts, fittings and dampers that keep their places to each other."""

    parts: frozenset[str]
    ends: tuple[RunEnd, ...]


def is_upright(report: Report, name: str) -> bool:
    line = report.straights.get(name)
    if line is None:
        return False
    along = np.subtract(line.end, line.start)
    return bool(abs(along[2]) > UPRIGHT_COSINE * np.linalg.norm(along))


def read_runs(report: Report) -> list[Run]:
    """All runs, in the order of their first part."""
    ducts = {name for name, (_, service, _) in report.services.items() if service == "air" and name in report.elements}
    kinds: dict[str, EndKind] = {}
    for name in ducts:
        kind = report.services[name][0]
        if kind == "IfcFlowSegment" and (name not in report.straights or is_upright(report, name)):
            kinds[name] = "upright" if name in report.straights else "flexible"
        elif kind != "IfcFlowSegment" and kind not in RIGID:
            kinds[name] = "fixed"
    rigid = ducts - kinds.keys()
    joined = _neighbours((link.first, link.second) for link in report.links)
    unsure = _neighbours((link.first, link.second) for link in report.uncertain)
    runs, seen = [], set()
    for first in sorted(rigid):
        if first in seen:
            continue
        parts, todo = set(), [first]
        while todo:
            if (name := todo.pop()) not in parts:
                parts.add(name)
                todo += joined.get(name, set()) & rigid
        seen |= parts
        ends = {RunEnd(other, kinds.get(other, "fixed"), name) for name in parts for other in joined.get(name, set()) - rigid}
        ends |= {RunEnd(other, "fixed", name) for name in parts for other in unsure.get(name, set()) - parts}
        runs.append(Run(frozenset(parts), tuple(sorted(ends, key=lambda end: (end.part, end.at, end.kind)))))
    return runs
