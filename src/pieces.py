"""Ducts and drains that were cut, as parts of their own.

A duct that changes its height or goes aside on its way becomes several straight pieces with offsets between
them.  Each gets a name, such as "duct, piece 1", a shape, a line and its joints, so that it can move again.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import numpy as np

from .building_repair import Pair, Report
from .duct_joints import joint_on
from .ifc_network import Link, Straight

if TYPE_CHECKING:
    from .duct_runs import Offset
    from .slides import Slide


PIECE = re.compile(r"(, (piece|offset) \d+)+$")


@dataclass(frozen=True)
class Pieces:
    """What one straight part becomes."""

    lines: Sequence[Straight]
    until_m: Sequence[float]  # what is joined to the old part up to this place belongs to the piece
    meshes: Sequence[np.ndarray]  # of the pieces in their order, then of the offsets


def names_of(part: str, pieces: Pieces) -> tuple[list[str], list[str]]:
    count = len(pieces.lines)
    return [f"{part}, piece {n}" for n in range(count)], [f"{part}, offset {n}" for n in range(len(pieces.meshes) - count)]


def whole_part(name: str) -> str:
    """The part of the files that a piece comes from."""
    return PIECE.sub("", name)


def shifted(line: Straight, start_m: float, end_m: float, first: np.ndarray, second: np.ndarray) -> Straight:
    """A stretch of a line whose ends move."""
    start, along = np.array(line.start), np.subtract(line.end, line.start) / np.linalg.norm(np.subtract(line.end, line.start))
    return replace(line, start=tuple((start + start_m * along + first).tolist()), end=tuple((start + end_m * along + second).tolist()))


def pieces_of(line: Straight, meshes: Sequence[np.ndarray], offsets: Sequence[Offset], bounds: Sequence[float], far: Sequence[float], way: np.ndarray) -> Pieces:
    """``bounds`` are where the pieces part on the old line, with its start and end, and ``far`` is how far each moves."""
    starts, ends = [bounds[0], *(offset.start_m + offset.length_m for offset in offsets)], [*(offset.start_m for offset in offsets), bounds[-1]]
    return Pieces([shifted(line, low, high, shift * way, shift * way) for low, high, shift in zip(starts, ends, far)], list(bounds[1:]), meshes)


class _Places:
    """Which piece another part is joined to."""

    def __init__(self, report: Report, cuts: Mapping[str, Pieces]) -> None:
        self.report, self.cuts = report, cuts

    def of(self, part: str, other: str) -> str:
        if (pieces := self.cuts.get(part)) is None:
            return part
        place = sum(joint_on(self.report, part, other)) / 2
        return f"{part}, piece {next((n for n, until in enumerate(pieces.until_m) if place <= until), len(pieces.lines) - 1)}"


def cut_pairs(report: Report, cuts: Mapping[str, Pieces], pairs: Iterable[Pair]) -> list[Pair]:
    """Joined pairs with the pieces in place of the parts that were cut.  ``report`` still has the old parts."""
    places = _Places(report, cuts)
    return [(places.of(one, two), places.of(two, one)) if one in cuts or two in cuts else (one, two) for one, two in pairs]


def with_pieces(before: Report, after: Report, cuts: Mapping[str, Pieces]) -> Report:
    """The building ``after`` a move with its cut parts as pieces.  The joints are found where the parts were ``before``."""
    if not cuts:
        return after
    elements, services, file_of, straights = dict(after.elements), dict(after.services), dict(after.file_of), dict(after.straights)
    inner = []
    for part, pieces in cuts.items():
        kind, title, _ = elements.pop(part)
        service, file = services.pop(part), file_of.pop(part, None)
        straights.pop(part, None)
        names, offsets = names_of(part, pieces)
        for name, mesh in zip((*names, *offsets), pieces.meshes):
            elements[name], services[name] = (kind, title, mesh), service if name in names else ("IfcFlowFitting", *service[1:])
            if file is not None:
                file_of[name] = file
        straights |= dict(zip(names, pieces.lines))
        inner += [Link(*sorted(pair), "geometry") for n, offset in enumerate(offsets) for pair in ((names[n], offset), (offset, names[n + 1]))]

    def links(old: Sequence[Link]) -> list[Link]:
        new = cut_pairs(before, cuts, [(link.first, link.second) for link in old])
        return [link if pair == (link.first, link.second) else Link(*sorted(pair), link.source) for link, pair in zip(old, new)]

    return replace(after, elements=elements, services=services, file_of=file_of, straights=straights, links=[*links(after.links), *inner], uncertain=links(after.uncertain))


def after_slide(report: Report, slide: Slide, meshes: Mapping[str, Sequence[np.ndarray]]) -> tuple[Report, dict[str, Pieces]]:
    """The building after a slide, and the parts that it cut."""
    way, straights, cuts = np.array(slide.direction), dict(report.straights), {}
    length: Callable[[Straight], float] = lambda line: float(np.linalg.norm(np.subtract(line.end, line.start)))
    for name, first, second in [*((name, 1, 1) for name in slide.whole), *((name, 1 - end, end) for name, _, end in slide.ends)]:
        if line := straights.get(name):
            straights[name] = shifted(line, 0, length(line), first * slide.shift_m * way, second * slide.shift_m * way)
    own: dict[str, list[Offset]] = defaultdict(list)
    for offset in slide.offsets:
        own[offset.part].append(offset)
    for part, offsets in own.items():
        bounds = [0.0, *(offset.start_m + offset.length_m / 2 for offset in offsets), length(report.straights[part])]
        cuts[part] = pieces_of(report.straights[part], meshes[part], offsets, bounds, [offsets[0].from_m, *(offset.to_m for offset in offsets)], way)
    elements = report.elements | {name: (*report.elements[name][:2], np.concatenate(pieces)) for name, pieces in meshes.items()}
    return with_pieces(report, replace(report, elements=elements, straights=straights), cuts), cuts
