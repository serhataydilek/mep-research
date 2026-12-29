"""The whole building after all repairs, with every pipe as a straight piece of its own."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

import numpy as np

from .building_repair import Report
from .drain_repair import after_drains, after_pipes_and_ducts, changed_drains, stored_moves, with_single_pieces
from .duct_moves import changed_ducts, moves_from
from .ifc_network import Straight


OFF_LINE_M = 0.005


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


def repaired_building(report: Report, results: Mapping[str, Any]) -> tuple[Report, frozenset[str]]:
    """The building as the results leave it, and all parts that a repair laid in another place."""
    places, ducts, drains = results["places"], results.get("ducts"), results.get("drains")
    after, _ = after_pipes_and_ducts(report, places, ducts)
    changed = {name for place in places for valve in place["moved_parts"] for name in valve["part_ids"]}
    if ducts and ducts["moved"]:
        changed |= changed_ducts(report, ducts).keys()
        # A duct that moved as one piece is still straight.
        lifts = {part: stretches[0].height_m for part, stretches in moves_from(ducts).stretches.items() if len(stretches) == 1}
        lifted = lambda line, up: replace(line, start=(*line.start[:2], line.start[2] + up), end=(*line.end[:2], line.end[2] + up))
        straights: dict[str, Straight] = {part: lifted(report.straights[part], up) for part, up in lifts.items() if part in report.straights}
        after = replace(after, straights=after.straights | straights)
    if drains and drains["moved"]:
        shapes, moves = changed_drains(after, drains), stored_moves(drains)
        after = after_drains(after, replace(moves, meshes=shapes))
        changed |= shapes.keys()
    before = set(after.elements)
    after = with_single_pieces(after, report, places, "pipe of place")
    by_id = {place["place_id"]: place for place in places}
    pieces = {name for name in after.elements.keys() - before if not _on_an_old_pipe(report, after, name, by_id)}
    # Each repaired pipe is there twice now: as one body and as its pieces.
    bodies = {name for name in before - report.elements.keys() if after.services[name][0] == "IfcFlowSegment"}
    keep = lambda items: {name: item for name, item in items.items() if name not in bodies}
    after = replace(after, elements=keep(after.elements), services=keep(after.services), file_of=keep(after.file_of))
    return after, frozenset((changed | pieces | before - report.elements.keys()) & after.elements.keys())
