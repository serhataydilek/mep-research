"""Write moved drains and vents into an opened IFC file.  A pipe with a new slope stays the same plain pipe."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import ifcopenshell.util.system
import numpy as np

from .building_repair import Report
from .drain_moves import moved_line, plan_length
from .drain_repair import at_new_falls, stored_moves
from .drain_sidesteps import offsets_of
from .duct_export import SlideWriter
from .duct_moves import offset_line
from .duct_runs import Offset
from .part_export import UP, Cut, CutPiece, Note, PartWriter

SLOPE_WORDS = re.compile(r"slope|gefälle|neigung|\bfall\b", re.IGNORECASE)


def fall_note(drains: Mapping[str, Any], name: str) -> tuple[Note, ...]:
    """The fall along the flow; less than nothing where water would have to climb.  Vents, and pipes whose flow is not known, have none."""
    return tuple(("Fall", "number", item["after"]) for item in drains["falls"] if item["part_id"] == name and item["verdict"] != "flow unknown")


def no_slope(writer: PartWriter, part: Any) -> None:
    writer.untrue(part, lambda item: item.is_a("IfcPropertySingleValue") and bool(SLOPE_WORDS.search(item.Name)))


class DrainWriter(PartWriter):
    word, fitting = "drain", "IfcPipeFitting"
    sizes = frozenset({"Reference", "Size", "Overall Size", "Diameter", "Outside Diameter", "Outer Diameter", "Inside Diameter", "Inner Diameter", "Schedule/Type", "Roughness"})

    def __init__(self, writer: Any, drains: Mapping[str, Any], report: Report) -> None:
        self.moves, self.drains = stored_moves(drains), drains
        super().__init__(writer, report, at_new_falls(report, drains)[1], (drains["moved"], drains["drops"], drains["sidesteps"]))

    def write(self) -> None:
        for name in self.names:
            part, (first, second) = self.writer.index[name], self.moves.heights[name]
            self.writer.owner = part.OwnerHistory
            if name in self.moves.drops:
                self.cut(name, self.with_drop(name))
                no_slope(self, part)
            elif name in self.moves.sidesteps:
                self.cut(name, self.with_sidestep(name))
            elif first == second:
                self.move(name, first * UP, ("Moved Up", "length", first))
            else:
                self.tilt(name, first, second)
        self.finish()

    def tilt(self, name: str, first: float, second: float) -> None:
        """A pipe whose ends move up by different heights."""
        part, line = self.writer.index[name], self.report.straights[name]
        old, new = self.writer.old(name), moved_line(line, (first, second))
        start, along = np.array(line.start), np.subtract(line.end, line.start)

        def lift(point: np.ndarray) -> np.ndarray:
            share = float((point - start) @ along / (along @ along))
            return (first + share * (second - first)) * UP

        for port in ifcopenshell.util.system.get_ports(part):
            self.move_port(port, lift)
        self.shape(name, part, old, self.meshes[name][0], (np.array(new.start), np.array(new.end)))
        self.untrue(part, None)
        no_slope(self, part)
        self.note(part, ("Start Moved Up", "length", first), ("End Moved Up", "length", second), *fall_note(self.drains, name))

    def with_drop(self, name: str) -> Cut:
        line, drop, (first, _) = self.report.straights[name], self.moves.drops[name], self.moves.heights[name]
        plan, length = plan_length(line), float(np.linalg.norm(np.subtract(line.end, line.start)))
        slope = (line.end[2] - line.start[2]) / plan
        whole = moved_line(line, (first, first + (drop.slope - slope) * plan))
        start, step = np.array(whole.start), np.subtract(whole.end, whole.start) / plan  # for every metre in plan
        low, high, longer = drop.start_m, drop.start_m + drop.length_m, float(np.hypot(1, drop.slope))
        notes = (("Fall", "number", round(drop.fall, 5)),)
        old = np.subtract(line.end, line.start) / length
        offset = Offset("", low * longer, drop.length_m * longer, 0.0, drop.rise_m, drop.angle)
        label = f"Drop with two bends, {1000 * line.width_m:.0f} mm, {1000 * abs(drop.rise_m):.0f} mm high"
        return Cut([CutPiece((start, start + low * step), (low + high) / 2 * length / plan, notes), CutPiece((start + high * step + drop.rise_m * UP, start + plan * step + drop.rise_m * UP), length, notes)],
                   [(label, offset_line(whole, offset), UP)], lambda n, place: start + place * plan / length * step + n * drop.rise_m * UP - np.array(line.start) - place * old)

    def with_sidestep(self, name: str) -> Cut:
        line, step, ends = self.report.straights[name], self.moves.sidesteps[name], self.moves.heights[name]
        new, aside = moved_line(line, ends), np.array([*step.aside, 0.0])
        length, old_length = (float(np.linalg.norm(np.subtract(item.end, item.start))) for item in (new, line))
        start, along = np.array(new.start), np.subtract(new.end, new.start) / length
        first, second = step.first_m, step.second_m
        places = ((0.0, first, 0.0), (first + step.length_m, second, step.shift_m), (second + step.length_m, length, 0.0))
        notes = tuple(("Start Moved Up", "length", ends[0]) if n == 0 else ("End Moved Up", "length", ends[1]) if n == 2 else ("Moved Aside", "length", step.shift_m) for n in range(3))
        label = f"Sidestep with two bends, {1000 * line.width_m:.0f} mm, {1000 * step.shift_m:.0f} mm wide"
        return Cut([CutPiece((start + low * along + out * aside, start + high * along + out * aside), (high + step.length_m / 2) * old_length / length, (note,)) for (low, high, out), note in zip(places, notes)],
                   [(label, offset_line(new, offset, aside), aside) for offset in offsets_of(step)],
                   lambda n, place: (ends[0] + place / old_length * (ends[1] - ends[0])) * UP + places[n][2] * aside)


class DrainSlideWriter(SlideWriter):
    word, fitting, sizes = DrainWriter.word, DrainWriter.fitting, DrainWriter.sizes

    def change_end(self, name: str, kind: str, end: int, shift: np.ndarray, slide: Any) -> None:
        super().change_end(name, kind, end, shift, slide)
        part = self.writer.index[name]
        no_slope(self, part)
        self.note(part, *fall_note(self.results, name))
