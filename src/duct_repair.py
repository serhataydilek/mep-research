"""Repair the duct clashes of a building: first new heights for whole runs, then slides for what is left, then cable trays that make room."""

from __future__ import annotations

from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import replace
from typing import Any

import numpy as np

from .building_repair import Pair, Report, outside_pairs
from .duct_joints import insulation, loose_contacts
from .duct_moves import DuctMoves, Meshes, explain, follow, followers, move_ducts, moves_from, with_new_pipes
from .duct_runs import Run, RunPolicy, read_runs
from .pieces import after_slide, names_of, pieces_of, whole_part, with_pieces
from .slides import UP, Slide, Slides, run_slides, slide_meshes, slides_from, stored_offset, stored_slides, way_in_words
from .trays import move_trays


def at_new_heights(report: Report, ducts: Mapping[str, Any] | DuctMoves, runs: Sequence[Run] = ()) -> tuple[Report, dict[str, list[np.ndarray]], set[str]]:
    """The building with its ducts at their new heights, the shapes of those that changed, and the ducts that were cut.

    A duct that was cut has no single line any more.
    """
    moves = ducts.moves if isinstance(ducts, DuctMoves) else moves_from(ducts)
    if not moves.stretches:
        return report, {}, set()
    runs = runs or read_runs(report)
    meshes = follow(report, runs, moves)
    cut, up = {name for name, pieces in meshes.items() if len(pieces) > 1}, np.array([0.0, 0.0, 1.0])
    straights = {name: line for name, line in report.straights.items() if name not in cut}
    for name, stretches in moves.stretches.items():
        if name in straights and len(stretches) == 1:
            line, height = straights[name], stretches[0].height_m
            straights[name] = replace(line, start=tuple((np.array(line.start) + height * up).tolist()), end=tuple((np.array(line.end) + height * up).tolist()))
    for name, (kind, bottom, top) in followers(report, runs, moves).items():
        if kind == "upright" and (line := straights.get(name)):
            first, second = (bottom, top) if line.end[2] > line.start[2] else (top, bottom)
            straights[name] = replace(line, start=tuple((np.array(line.start) + first * up).tolist()), end=tuple((np.array(line.end) + second * up).tolist()))
    elements = report.elements | {name: (*report.elements[name][:2], np.concatenate(pieces)) for name, pieces in meshes.items()}
    return replace(report, elements=elements, straights=straights), meshes, cut


def in_pieces(report: Report, ducts: Mapping[str, Any] | DuctMoves, runs: Sequence[Run] = ()) -> tuple[Report, set[str]]:
    """The building with its ducts at their new heights, where each piece of a cut duct is a part of its own, and the names of all that changed."""
    moves = ducts.moves if isinstance(ducts, DuctMoves) else moves_from(ducts)
    building, meshes, cut = at_new_heights(report, ducts, runs)
    cuts = {}
    for part in sorted(cut):
        stretches, offsets = moves.stretches[part], sorted((offset for offset in moves.offsets if offset.part == part), key=lambda offset: offset.start_m)
        cuts[part] = pieces_of(report.straights[part], meshes[part], offsets, [stretches[0].start_m, *(item.end_m for item in stretches)], [item.height_m for item in stretches], UP)
    return with_pieces(report, building, cuts), (meshes.keys() - cut) | {name for part, pieces in cuts.items() for names in names_of(part, pieces) for name in names}


def with_slides(building: Report, changed: set[str], slides: Sequence[Slide]) -> Iterator[tuple[Slide, Report, Meshes, Report, set[str]]]:
    """Every slide with the building before it, its new shapes, the building after it, and the names of all parts that changed so far."""
    for slide in slides:
        meshes = slide_meshes(building, slide)
        after, cuts = after_slide(building, slide, meshes)
        changed = (changed | meshes.keys()) - cuts.keys() | {name for part, pieces in cuts.items() for names in names_of(part, pieces) for name in names}
        yield slide, building, meshes, after, changed
        building = after


def after_all(building: Report, changed: set[str], slides: Sequence[Slide]) -> tuple[Report, set[str]]:
    for *_, building, changed in with_slides(building, changed, slides):
        pass
    return building, changed


def shapes_of(building: Report, changed: Collection[str]) -> dict[str, list[np.ndarray]]:
    """The shapes of all changed parts, with the pieces of a cut one together."""
    shapes: dict[str, list[np.ndarray]] = {}
    for name in sorted(changed):
        shapes.setdefault(whole_part(name), []).append(building.elements[name][2])
    return shapes


def changed_ducts(report: Report, ducts: Mapping[str, Any]) -> dict[str, list[np.ndarray]]:
    """The new shape of every duct that the results change."""
    return shapes_of(*after_all(*in_pieces(report, ducts), slides_from(ducts)))


def add_slides(report: Report, result: DuctMoves, policy: RunPolicy) -> tuple[list[Slide], Meshes, dict[Pair, tuple[str, tuple[str, ...]]]]:
    """Slide ducts aside where a clash is left.  Gives the slides, all new shapes, and what is still left."""
    building, changed = in_pieces(report, result, result.runs)
    if not result.left:
        return [], shapes_of(building, changed), {}
    parts = {name for name, (_, service, _) in building.services.items() if service == "air" and name in building.elements}
    found, gone = run_slides(Slides(building, policy, parts, loose_contacts(building), covers=insulation(building)), result.left.keys())
    return found, shapes_of(*after_all(building, changed, found)), {pair: why for pair, why in result.left.items() if pair not in gone}


def add_trays(report: Report, new: Meshes, left: Collection[Pair], policy: RunPolicy) -> tuple[list[Slide], set[Pair]]:
    """Move cable trays out of the way of ducts that could not go anywhere.  Gives the moves, and the clashes that are gone."""
    if not report.settings.move_trays or not any(name in report.trays for pair in left for name in pair):
        return [], set()
    return move_trays(replace(report, elements=report.elements | {name: (*report.elements[name][:2], np.concatenate(pieces)) for name, pieces in new.items()}), left, policy)


def repair_ducts(report: Report, places: Sequence[Mapping[str, Any]], clashes: Mapping[Pair, Sequence[float]] | None = None, *, jobs: int = 4) -> dict[str, Any]:
    """Move the ducts of a building whose pipes are repaired.  ``clashes`` are those of the ducts, with their places."""
    if clashes is None:
        clashes = {pair: place for pair, (service, place) in outside_pairs(report, jobs=jobs).items() if service == "air"}
    wide, *less = report.settings.clearances_m
    policy = RunPolicy(clearance_m=wide, least_clearance_m=min((wide, *less)))
    after = with_new_pipes(report, places)
    result = move_ducts(after, {pair for pair in clashes if set(pair) <= set(after.elements)}, policy, jobs=jobs)
    slides, new, left = add_slides(after, result, policy)
    by_slides = len(result.left) - len(left)
    trays, cleared = add_trays(after, new, left.keys(), policy)
    left = {pair: why for pair, why in left.items() if pair not in cleared}
    adjusted = followers(after, result.runs, result.moves)
    heights = [abs(stretch.height_m) for stretches in result.moves.stretches.values() for stretch in stretches]
    offsets = len(result.moves.offsets) + sum(len(slide.offsets) for slide in slides)
    return {
        "summary": {
            "clashes_before": len(clashes), "clashes_after": len(left), "parts_moved": len(result.moves.stretches),
            "uprights_adjusted": sum(kind == "upright" for kind, *_ in adjusted.values()), "hoses_adjusted": sum(kind == "flexible" for kind, *_ in adjusted.values()),
            "offsets": offsets, "bends_added": 2 * offsets, "largest_move_m": max(heights, default=0.0), "runs": len(result.runs),
            "slides": len(slides), "parts_in_slides": sum(len(slide.parts) for slide in slides), "clashes_solved_by_slides": by_slides, "largest_slide_m": max((slide.shift_m for slide in slides), default=0.0),
            "tray_lines_moved": len(trays), "trays_moved": sum(len(slide.whole) for slide in trays), "clashes_solved_by_trays": len(cleared), "largest_tray_move_m": max((slide.shift_m for slide in trays), default=0.0),
        },
        "policy": {"clearance_m": policy.clearance_m, "least_clearance_m": policy.least_clearance_m, "step_m": policy.step_m, "farthest_m": policy.farthest_m, "shortest_upright_m": policy.shortest_upright_m},
        "moved": [{"part_id": part, "stretches": [[round(item.start_m, 5), round(item.end_m, 5), item.height_m] for item in stretches]} for part, stretches in sorted(result.moves.stretches.items())],
        "offsets": [stored_offset(item) for item in result.moves.offsets],
        "adjusted": [{"part_id": part, "kind": kind, "first_m": first, "second_m": second} for part, (kind, first, second) in sorted(adjusted.items())],
        "slides": stored_slides(slides),
        "trays": [{**stored, "moved": way_in_words(slide), "file": report.file_of.get(slide.whole[0], ""), "clashes_solved": sum(not set(pair).isdisjoint(slide.whole) for pair in cleared)} for slide, stored in zip(trays, stored_slides(trays))],
        "clashes": [{"part_id": pair[0], "element_id": pair[1], "class": report.elements[pair[1]][0], "position_m": list(place), "reason": reason, "explanation": explain(reason, blocked, after, policy) if reason else ""}
                    for pair, place in sorted(clashes.items()) for reason, blocked in [left.get(pair, ("", ()))]],
    }
