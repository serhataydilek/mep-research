"""Check written IFC files against the original building and the reported result.

The files are read like any other building.  Nothing is taken from the program that wrote them.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import numpy as np

from .building_repair import CACHE, Report, Settings, find_clashes, ifc_files, inspect_building
from .mesh_detours import mesh_gap
from .mesh_routing import surface_distance

MOVED_M = 0.001
JOINED_M = 0.02  # joined parts are at most this far apart
SAME_BOX_M = 0.005  # two programs draw a circle with another number of corners
SECOND_READER = Path(__file__).resolve().parents[1] / "scripts" / "second_reader.mjs"


@dataclass(frozen=True)
class Readback:
    clashes: int
    expected_clashes: int
    new_parts: int
    broken: tuple[str, ...]  # parts that were joined through replaced pipes and are not joined any more
    open_ends: tuple[str, ...]  # new parts with an end that joins nothing, where the original had no open end
    changed: tuple[str, ...]  # parts outside the repairs that are missing, moved or added

    @property
    def ok(self) -> bool:
        return self.clashes == self.expected_clashes and not (self.broken or self.open_ends or self.changed)


def read_written(folder: Path, settings: Settings, *, cache: Path | None = CACHE, jobs: int = 4) -> Report:
    """The written files.  The checksums in the settings belong to the original files and are not compared."""
    return inspect_building(ifc_files(folder), replace(settings, files={}), cache=cache, jobs=jobs)


def _links(report: Report, through: set[str]) -> dict[str, set[str]]:
    """What the given parts are linked to, as far as the two parts really are at the same place."""
    found: dict[str, set[str]] = {}
    for link in report.links:
        if {link.first, link.second} & through and {link.first, link.second} <= report.elements.keys() and mesh_gap(report.elements[link.first][2], report.elements[link.second][2], 2 * JOINED_M) < JOINED_M:
            found.setdefault(link.first, set()).add(link.second)
            found.setdefault(link.second, set()).add(link.first)
    return found


def _groups(links: Mapping[str, set[str]]) -> list[set[str]]:
    groups, seen = [], set()
    for name in links:
        if name not in seen:
            group, todo = set(), [name]
            while todo:
                if (part := todo.pop()) not in group:
                    group.add(part)
                    todo += links[part]
            seen |= group
            groups.append(group)
    return groups


def _open_ends(report: Report, names: Iterable[str], links: Mapping[str, set[str]]) -> list[tuple[str, np.ndarray]]:
    """Ends of pipes that no linked part touches."""
    found = []
    for name in sorted(names):
        if (piece := report.straights.get(name)) is None:
            continue
        ends = np.array([piece.start, piece.end])
        open_ = {0, 1}
        for other in links.get(name, ()):  # a linked part closes the end that is nearer to it
            apart = surface_distance(ends, report.elements[other][2], 1.0)
            if apart.min() < JOINED_M + (piece.width_m / 2 if other in report.straights else 0):
                open_.discard(int(apart.argmin()))
        found += [(name, ends[n]) for n in sorted(open_)]
    return found


def new_parts(original: Report, results: Mapping[str, Any], written: Report) -> set[str]:
    """Parts that the repair made, changed or moved."""
    replaced = {name for place in results["places"] for name in place["removed_ids"]}
    return {name for name in written.elements if name not in original.elements or name in replaced}


def read_back(original: Report, results: Mapping[str, Any], written: Report) -> Readback:
    replaced = {name for place in results["places"] for name in place["removed_ids"]}
    moved = {name for place in results["places"] for part in place["moved_parts"] for name in part["part_ids"]}
    new = new_parts(original, results, written)
    before, after = _links(original, replaced), _links(written, new)
    group_of = {name: n for n, group in enumerate(_groups(after)) for name in group}
    broken = set()
    for group in _groups(before):
        stay = sorted((group - replaced) | (group & moved))
        numbers = [group_of.get(name) for name in stay]
        if len(stay) > 1 and (None in numbers or len(set(numbers)) > 1):
            common = max(set(numbers) - {None}, key=numbers.count, default=None)
            broken |= {name for name, number in zip(stay, numbers) if number is None or number != common}
    were_open = np.array([end for _, end in _open_ends(original, replaced, before)]).reshape(-1, 3)
    opened = {name for name, end in _open_ends(written, new, after) if not (np.linalg.norm(were_open - end, axis=1) < JOINED_M).any()}
    changed = set()
    for name, (_, _, mesh) in original.elements.items():
        if name in replaced:
            continue
        other = written.elements.get(name)
        if other is None or max(np.abs(mesh.min(axis=(0, 1)) - other[2].min(axis=(0, 1))).max(), np.abs(mesh.max(axis=(0, 1)) - other[2].max(axis=(0, 1))).max()) > MOVED_M:
            changed.add(name)
    return Readback(len(find_clashes(written).clashes), results["summary"]["clashes_after"], len(new - moved), tuple(sorted(broken)), tuple(sorted(opened)), tuple(sorted(changed)))


def box_differences(boxes: Mapping[str, Sequence[Sequence[float]]], written: Report, names: Collection[str]) -> list[str]:
    """New parts that another program does not show, or shows at another place or with another size."""
    found = []
    for name in sorted(names):
        mesh = written.elements[name][2]
        if name not in boxes:
            found.append(f"{name} is not shown.")
        elif (apart := float(np.abs(np.array([mesh.min(axis=(0, 1)), mesh.max(axis=(0, 1))]) - boxes[name]).max())) > SAME_BOX_M:
            found.append(f"{name} differs by {apart * 1000:.0f} mm.")
    return found


def second_program(folder: Path, web_ifc: Path, written: Report, names: Collection[str]) -> dict[str, Any]:
    """Open the files with new parts in web-ifc, which shares no code with IfcOpenShell."""
    boxes: dict[str, Any] = {}
    for file in sorted({written.file_of[name] for name in names}):
        answer = subprocess.run(["node", str(SECOND_READER), str(web_ifc), str(folder / file)], capture_output=True, text=True, check=True)
        boxes |= json.loads(answer.stdout)["boxes"]
    version = json.loads((web_ifc / "package.json").read_text(encoding="utf-8"))["version"]
    return {"program": f"web-ifc {version}", "new_parts": len(names), "differences": box_differences(boxes, written, names)}
