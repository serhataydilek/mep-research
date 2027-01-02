"""Move cable trays that stand in the way of ducts.

A tray belongs to the electrical design, so it moves only where a clash of a duct is left after the ducts
were moved.  All trays that are joined or touch each other move in one piece, up, down or aside, so that no
bend is added.  A line of trays stays where it is if anything else is joined to it or lies in it.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection

import numpy as np

from .building_repair import Pair, Report, _neighbours, surface_clashes
from .duct_runs import RunPolicy, blocked_shifts
from .mesh_detours import mesh_gap
from .slides import Slide, Slides, _Group, clear, fits, frame_of, slide_meshes

TOUCH_M = 0.02  # trays this close to each other, or to something they carry, belong together
TRIES = 12  # places that are drawn exactly before a line is given up


def tray_lines(report: Report) -> list[tuple[str, ...]]:
    """Trays that have to move together.  Lines that hold something else, or are held by it, are left out."""
    trays = sorted(report.trays & report.elements.keys())
    body = lambda name: report.elements[name][2]
    links = [(link.first, link.second) for link in (*report.links, *report.uncertain)]
    others = sorted(name for name, (_, service, _) in report.services.items() if service == "electrical" and name in report.elements and name not in report.trays)
    names = [*trays, *others]
    if not trays:
        return []
    low, high = np.array([body(name).min(axis=(0, 1)) for name in names]), np.array([body(name).max(axis=(0, 1)) for name in names])
    held = {one for pair in links for one, two in (pair, pair[::-1]) if two not in report.trays or two not in report.elements}
    for number, name in enumerate(trays):
        for index in np.flatnonzero(((low < high[number] + TOUCH_M) & (high > low[number] - TOUCH_M)).all(axis=1)):
            other = names[index]
            if other in report.trays:
                if index > number and mesh_gap(body(name), body(other), 2 * TOUCH_M) <= TOUCH_M:
                    links.append((name, other))
            elif name not in held and any(start <= 0 <= end for start, end in blocked_shifts(body(name), body(other), TOUCH_M)):
                held.add(name)  # a cable in the tray, or a lamp below it
    joined, lines, seen = _neighbours(links), [], set()
    for first in trays:
        if first in seen:
            continue
        line, todo = set(), [first]
        while todo:
            if (name := todo.pop()) not in line:
                line.add(name)
                todo += joined.get(name, set()) & set(trays)
        seen |= line
        if not line & held:
            lines.append(tuple(sorted(line)))
    return lines


def _directions(report: Report, line: Collection[str]) -> list[np.ndarray]:
    """Up and down, and both ways along and across the longest tray."""
    points = max((report.elements[name][2].reshape(-1, 3)[:, :2] for name in sorted(line)), key=lambda points: float(np.ptp(points, axis=0).max()))
    along = np.linalg.svd(points - points.mean(axis=0), full_matrices=False)[2][0]
    return [sign * np.array(way) for way in ((0.0, 0.0, 1.0), (-along[1], along[0], 0.0), (along[0], along[1], 0.0)) for sign in (1, -1)]


def _best_place(slides: Slides, line: tuple[str, ...], clashes: Collection[Pair]) -> Slide | None:
    """The place that takes the most clashes away, then the one with the full clearance, then the nearest."""
    policy, bodies = slides.policy, slides.bodies
    steps = (np.arange(1, round(policy.farthest_m / policy.step_m) + 1) * policy.step_m).tolist()
    group, places = _Group(set(line), {}, {}), []
    for number, direction in enumerate(_directions(slides.report, line)):
        frame = frame_of(direction)
        stops = [blocked_shifts(bodies[tray] @ frame.T, bodies[other] @ frame.T, policy.least_clearance_m) for tray, other in clashes]
        for shift in steps:
            if solved := sum(not ((stop[:, 0] < shift - 1e-6) & (stop[:, 1] > shift + 1e-6)).any() for stop in stops):
                places += [(-solved, near, shift, number, direction) for near in range(len({policy.clearance_m, policy.least_clearance_m}))]
    tries = 0
    for _, near, shift, _, direction in sorted(places, key=lambda place: place[:4]):
        if not clear(slides, group, direction, shift, (policy.clearance_m, policy.least_clearance_m)[near]):
            continue
        slide = Slide(tuple(np.round(direction, 9).tolist()), round(shift, 5), line, (), ())
        meshes = slide_meshes(slides.report, slide)
        if any(fits(slides, meshes, pair) for pair in _gone(slides, meshes, clashes)[:1]):
            return slide
        tries += 1
        if tries == TRIES:
            break
    return None


def _gone(slides: Slides, meshes: dict[str, list[np.ndarray]], clashes: Collection[Pair]) -> list[Pair]:
    return [(tray, other) for tray, other in clashes if not any(surface_clashes({"tray": piece}, {"other": slides.bodies[other]}) for piece in meshes[tray])]


def move_trays(report: Report, clashes: Collection[Pair], policy: RunPolicy) -> tuple[list[Slide], set[Pair]]:
    """Move lines of trays so that clashes go and no new one comes.  Gives the moves, and the clashes that are gone."""
    of_tray: dict[str, list[Pair]] = defaultdict(list)
    for pair in sorted(clashes):
        for tray, other in (pair, pair[::-1]):
            if tray in report.trays and other not in report.trays:
                of_tray[tray].append((tray, other))
    if not of_tray:
        return [], set()
    found, solved = [], set()
    slides = Slides(report, policy, report.trays, ())
    lines = [(line, own) for line in tray_lines(report) if (own := [pair for name in line for pair in of_tray.get(name, ())])]
    for line, own in sorted(lines, key=lambda item: (-len(item[1]), item[0])):
        if slide := _best_place(slides, line, own):
            meshes = slide_meshes(slides.report, slide)
            solved |= {pair if pair in clashes else pair[::-1] for pair in _gone(slides, meshes, own)}
            slides.put(slide, meshes)
            found.append(slide)
    return found, solved
