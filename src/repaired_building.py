"""The whole building after all repairs, with every pipe as a straight piece of its own."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

import numpy as np

from .building_repair import Report
from .drain_repair import after_pipes_and_ducts, at_new_falls, with_single_pieces
from .duct_moves import Meshes, moves_from
from .duct_repair import at_new_heights
from .duct_runs import Offset
from .slides import UP, changed_ids, slide_meshes, slides_from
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


def _with_pieces(report: Report, building: Report, shapes: Meshes, after: Report, results: Mapping[str, Any]) -> tuple[Report, set[str]]:
    """The building with its changed ducts or drains as straight parts: one with offsets becomes a piece for each place.  Also the parts that moved.

    ``building`` has them at their new heights, where nothing went aside yet, and ``shapes`` are those that changed for it.
    """
    changed, straights, split = set(shapes), {}, {}
    straights |= {name: line for name, line in building.straights.items() if name in shapes}
    elements, services, file_of = dict(after.elements), dict(after.services), dict(after.file_of)

    def shifted(line: Straight, start_m: float, end_m: float, first: np.ndarray, second: np.ndarray) -> Straight:
        start, along = np.array(line.start), np.subtract(line.end, line.start) / np.linalg.norm(np.subtract(line.end, line.start))
        return replace(line, start=tuple((start + start_m * along + first).tolist()), end=tuple((start + end_m * along + second).tolist()))

    def cut(part: str, line: Straight, meshes: Sequence[np.ndarray], own: Sequence[Offset], places: Sequence[tuple[float, float, float]], way: np.ndarray) -> None:
        nonlocal changed
        starts, ends = [places[0][0], *(offset.start_m + offset.length_m for offset in own)], [*(offset.start_m for offset in own), places[-1][1]]
        names = [f"{part}, piece {number}" for number in range(len(places))]
        split[part] = names, [f"{part}, offset {number}" for number in range(len(own))]
        for name, (_, _, far), low, high in zip(names, places, starts, ends):
            straights[name] = shifted(line, low, high, far * way, far * way)
        straights.pop(part, None)
        kind, title, _ = elements.pop(part)
        service, file = services.pop(part), file_of.pop(part)
        for name, mesh in zip((*names, *split[part][1]), meshes):
            elements[name], services[name], file_of[name] = (kind, title, mesh), service if name in names else ("IfcFlowFitting", *service[1:]), file
        whole = any(way[:2]) and part in shapes  # it had changed its height before it went aside
        changed = changed - {part} | {name for name, (_, _, far) in zip(names, places) if far or whole} | set(split[part][1])

    length = lambda line: float(np.linalg.norm(np.subtract(line.end, line.start)))
    offsets: dict[str, list[Offset]] = defaultdict(list)
    moves = moves_from(results) if "offsets" in results else None  # only ducts have them
    for offset in sorted(moves.offsets if moves else (), key=lambda offset: offset.start_m):
        offsets[offset.part].append(offset)
    for part, stretches in moves.stretches.items() if moves else ():
        if len(stretches) > 1 and part in shapes and part in report.straights:
            cut(part, report.straights[part], shapes[part], offsets[part], [(item.start_m, item.end_m, item.height_m) for item in stretches], UP)
    for slide in slides_from(results):
        meshes, way = slide_meshes(building, slide), np.array(slide.direction)
        changed |= meshes.keys()
        elements |= {name: (*elements[name][:2], np.concatenate(pieces)) for name, pieces in meshes.items()}
        for name in slide.whole:
            if line := building.straights.get(name):
                straights[name] = shifted(line, 0, length(line), slide.shift_m * way, slide.shift_m * way)
        for name, kind, end in slide.ends:
            if line := building.straights.get(name):
                straights[name] = shifted(line, 0, length(line), (1 - end) * slide.shift_m * way, end * slide.shift_m * way)
        for part in dict.fromkeys(offset.part for offset in slide.offsets):
            line, own = building.straights[part], [offset for offset in slide.offsets if offset.part == part]
            bounds = [0.0, *(offset.start_m + offset.length_m / 2 for offset in own), length(line)]
            cut(part, line, meshes[part], own, list(zip(bounds, bounds[1:], [own[0].from_m, *(offset.to_m for offset in own)])), way)
    of = lambda name: split[name][0] if name in split else [name]
    links = [Link(*sorted((one, two)), link.source) for link in after.links for one in of(link.first) for two in of(link.second)]
    for names, between in split.values():
        links += [Link(*sorted(pair), "geometry") for number, offset in enumerate(between) for pair in ((names[number], offset), (offset, names[number + 1]))]
    kept = {name: line for name, line in after.straights.items() if name not in split}
    return replace(after, elements=elements, services=services, file_of=file_of, straights=kept | straights, links=links), changed


def repaired_building(report: Report, results: Mapping[str, Any]) -> tuple[Report, dict[str, frozenset[str]], dict[str, frozenset[str]]]:
    """The building as the results leave it, all parts that a repair laid in another place, and new pieces that lie where the old part was.

    The last two give for each part the parts of the files that it was before.
    """
    places, ducts, drains = results["places"], results.get("ducts"), results.get("drains")
    after, _ = after_pipes_and_ducts(report, places, ducts)
    changed = {name for place in places for valve in place["moved_parts"] for name in valve["part_ids"]}
    if ducts and changed_ids(ducts):
        after, moved = _with_pieces(report, *at_new_heights(report, ducts)[:2], after, ducts)
        changed |= moved
    if drains and changed_ids(drains):
        lowered, shapes = at_new_falls(after, drains)
        after, moved = _with_pieces(report, lowered, shapes, lowered, drains)
        changed |= moved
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
    if named := {name for results_of in (ducts, drains) if results_of for name in changed_ids(results_of)}:
        for name in after.elements.keys() - old.keys() - report.elements.keys():
            if (duct := name.split(", ")[0]) in named:
                old[name] = frozenset({duct})
                kept.add(name)
    old = {name: old[name] for name in sorted(old) if name in after.elements}
    return after, {name: parts for name, parts in old.items() if name not in kept}, {name: parts for name, parts in old.items() if name in kept}
