"""The whole building after all repairs, with every pipe as a straight piece of its own."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

import numpy as np

from .building_repair import Report
from .drain_repair import after_drains, after_pipes_and_ducts, changed_drains, stored_moves, with_single_pieces
from .duct_moves import changed_ducts, moves_from
from .ifc_network import Link, Straight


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


def _with_duct_pieces(report: Report, after: Report, ducts: Mapping[str, Any]) -> tuple[Report, set[str]]:
    """The building with its moved ducts as straight parts: a duct with offsets becomes one piece for each height.  Also the parts that moved."""
    shapes, moves = changed_ducts(report, ducts), moves_from(ducts)
    changed, straights, split = set(shapes), {}, {}
    elements, services, file_of = dict(after.elements), dict(after.services), dict(after.file_of)

    def lifted(line: Straight, start_m: float, end_m: float, first: float, second: float) -> Straight:
        start, along = np.array(line.start), np.subtract(line.end, line.start) / np.linalg.norm(np.subtract(line.end, line.start))
        one, two = start + start_m * along + [0, 0, first], start + end_m * along + [0, 0, second]
        return replace(line, start=tuple(one.tolist()), end=tuple(two.tolist()))

    length = lambda line: float(np.linalg.norm(np.subtract(line.end, line.start)))
    for part, stretches in moves.stretches.items():
        if (line := report.straights.get(part)) is None or part not in shapes and len(stretches) > 1:
            continue
        if len(stretches) == 1:
            straights[part] = lifted(line, 0, length(line), stretches[0].height_m, stretches[0].height_m)
            continue
        offsets = sorted((offset for offset in moves.offsets if offset.part == part), key=lambda offset: offset.start_m)
        starts, ends = [stretches[0].start_m, *(offset.start_m + offset.length_m for offset in offsets)], [*(offset.start_m for offset in offsets), stretches[-1].end_m]
        names = [f"{part}, piece {number}" for number in range(len(stretches))]
        split[part] = names, [f"{part}, offset {number}" for number in range(len(offsets))]
        for name, stretch, low, high in zip(names, stretches, starts, ends):
            straights[name] = lifted(line, low, high, stretch.height_m, stretch.height_m)
        kind, title, _ = elements.pop(part)
        service, file = services.pop(part), file_of.pop(part)
        for name, mesh in zip((*names, *split[part][1]), shapes[part]):
            elements[name], services[name], file_of[name] = (kind, title, mesh), service if name in names else ("IfcFlowFitting", *service[1:]), file
        changed -= {part}
        changed |= {name for name, stretch in zip(names, stretches) if stretch.height_m} | set(split[part][1])
    for item in ducts["adjusted"]:
        if item["kind"] == "upright" and (line := report.straights.get(item["part_id"])):
            first, second = (item["first_m"], item["second_m"])[::1 if line.end[2] > line.start[2] else -1]
            straights[item["part_id"]] = lifted(line, 0, length(line), first, second)
    of = lambda name: split[name][0] if name in split else [name]
    links = [Link(*sorted((one, two)), link.source) for link in after.links for one in of(link.first) for two in of(link.second)]
    for names, offsets in split.values():
        links += [Link(*sorted(pair), "geometry") for number, offset in enumerate(offsets) for pair in ((names[number], offset), (offset, names[number + 1]))]
    kept = {name: line for name, line in after.straights.items() if name not in split}
    return replace(after, elements=elements, services=services, file_of=file_of, straights=kept | straights, links=links), changed


def repaired_building(report: Report, results: Mapping[str, Any]) -> tuple[Report, dict[str, frozenset[str]], dict[str, frozenset[str]]]:
    """The building as the results leave it, all parts that a repair laid in another place, and new pieces that lie where the old part was.

    The last two give for each part the parts of the files that it was before.
    """
    places, ducts, drains = results["places"], results.get("ducts"), results.get("drains")
    after, _ = after_pipes_and_ducts(report, places, ducts)
    changed = {name for place in places for valve in place["moved_parts"] for name in valve["part_ids"]}
    if ducts and ducts["moved"]:
        after, moved = _with_duct_pieces(report, after, ducts)
        changed |= moved
    if drains and drains["moved"]:
        shapes, moves = changed_drains(after, drains), stored_moves(drains)
        after = after_drains(after, replace(moves, meshes=shapes))
        changed |= shapes.keys()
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
    old |= {name: frozenset({name if name in report.elements else name.split(", ")[0]}) for name in changed}
    kept = {name for name in pieces if _on_an_old_pipe(report, after, name, by_id)}
    if ducts and ducts["moved"]:
        named = {item["part_id"] for item in ducts["moved"]}
        for name in after.elements.keys() - old.keys() - report.elements.keys():
            if (duct := name.split(", ")[0]) in named:
                old[name] = frozenset({duct})
                kept.add(name)
    old = {name: old[name] for name in sorted(old) if name in after.elements}
    return after, {name: parts for name, parts in old.items() if name not in kept}, {name: parts for name, parts in old.items() if name in kept}
