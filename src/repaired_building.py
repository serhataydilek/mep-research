"""The whole building after all repairs, with every pipe as a straight piece of its own."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

import numpy as np

from .building_repair import Report
from .drain_repair import after_pipes_and_ducts, at_new_falls, with_single_pieces
from .duct_repair import after_all, in_pieces
from .pieces import whole_part
from .slides import changed_ids, slides_from


OFF_LINE_M = 0.005
STAYS_M = 0.0005


def _on_an_old_pipe(report: Report, after: Report, piece: str, places: Mapping[int, Mapping[str, Any]]) -> bool:
    """Whether a piece of a repaired place lies where a pipe was before."""
    line, place = after.straights[piece], places[int(piece.split(",")[0].rsplit(" ", 1)[1])]
    ends = np.array([line.start, line.end])
    for name in place["removed_ids"]:
        if (old := report.straights.get(name)) and abs(old.width_m - line.width_m) < OFF_LINE_M:
            start, along = np.array(old.start), np.subtract(old.end, old.start)
            at = np.clip((ends - start) @ along / (along @ along), 0, 1)
            if np.linalg.norm(start + at[:, None] * along - ends, axis=1).max() < OFF_LINE_M:
                return True
    return False


def _stays(before: Report, after: Report, name: str) -> bool:
    """Whether a piece of a cut duct or drain lies where the whole one was."""
    old, line = before.straights.get(whole_part(name)), after.straights.get(name)
    if name == whole_part(name) or old is None or line is None:
        return False
    start, along = np.array(old.start), np.subtract(old.end, old.start)
    ends = np.array([line.start, line.end]) - start
    return bool(np.abs(ends - (ends @ along / (along @ along))[:, None] * along).max() < STAYS_M)


def repaired_building(report: Report, results: Mapping[str, Any]) -> tuple[Report, dict[str, frozenset[str]], dict[str, frozenset[str]]]:
    """The building as the results leave it, all parts that a repair laid in another place, and new pieces that lie where the old part was.

    The last two give for each part the parts of the files that it was before.
    """
    places, ducts, drains = results["places"], results.get("ducts"), results.get("drains")
    after, _ = after_pipes_and_ducts(report, places, None)
    changed = {name for place in places for valve in place["moved_parts"] for name in valve["part_ids"]}
    if ducts and changed_ids(ducts):
        after, moved = after_all(*in_pieces(after, ducts), slides_from(ducts))
        changed |= {name for name in moved if not _stays(report, after, name)}
    if drains and changed_ids(drains):
        lowered, shapes = at_new_falls(after, drains)
        after, moved = after_all(lowered, set(shapes), slides_from(drains))
        changed |= {name for name in moved if not _stays(report, after, name)}
    before = set(after.elements)
    after = with_single_pieces(after, report, places, "pipe of place")
    by_id = {place["place_id"]: place for place in places}
    pieces = after.elements.keys() - before
    # Each repaired pipe is there twice now: as one body and as its pieces.
    laid = {name for name in before - report.elements.keys() if name.startswith("repaired place ")}
    bodies = {name for name in laid if after.services[name][0] == "IfcFlowSegment"}
    keep = lambda items: {name: item for name, item in items.items() if name not in bodies}
    after = replace(after, elements=keep(after.elements), services=keep(after.services), file_of=keep(after.file_of))
    number = lambda name: int(name.split(",")[0].rsplit(" ", 1)[1])
    old = {name: frozenset(by_id[number(name)]["removed_ids"]) for name in pieces | laid}
    old |= {name: frozenset({name if name in report.elements else whole_part(name)}) for name in changed}
    kept = {name for name in pieces if _on_an_old_pipe(report, after, name, by_id)}
    if named := {name for results_of in (ducts, drains) if results_of for name in changed_ids(results_of)}:
        for name in after.elements.keys() - old.keys() - report.elements.keys():
            if (duct := whole_part(name)) in named:
                old[name] = frozenset({duct})
                kept.add(name)
    old = {name: old[name] for name in sorted(old) if name in after.elements}
    return after, {name: parts for name, parts in old.items() if name not in kept}, {name: parts for name, parts in old.items() if name in kept}
