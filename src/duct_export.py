"""Write moved ducts into an opened IFC file.  An upright or flexible duct gets a new shape."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import ifcopenshell.util.system
import numpy as np

from .building_repair import Report
from .duct_joints import END_M, heights_on
from .duct_moves import follow, followers, hose_lift, moves_from, offset_line
from .duct_runs import Moves, hose_ends, read_runs
from .duct_repair import with_slides
from .slides import end_of_hose, section, slides_from, way_in_words
from .ifc_network import Straight
from .part_export import UP, Cut, CutPiece, PartWriter


class DuctWriter(PartWriter):
    sizes = frozenset({"Reference", "Size", "Overall Size", "Free Size", "Width", "Height", "Diameter", "Hydraulic Diameter", "Equivalent Diameter", "Roughness"})

    def __init__(self, writer: Any, ducts: Mapping[str, Any], report: Report) -> None:
        self.moves: Moves = moves_from(ducts)
        runs = read_runs(report)
        super().__init__(writer, report, follow(report, runs, self.moves), (ducts["moved"], ducts["offsets"]))
        self.followers = followers(report, runs, self.moves)
        self.first_of_hose = {name: min(end.at for run in runs for end in run.ends if end.part == name) for name, (kind, *_) in self.followers.items() if kind == "flexible"}

    def write(self) -> None:
        for name in self.names:
            self.writer.owner = self.writer.index[name].OwnerHistory
            if name in self.followers:
                self.adjust(name, *self.followers[name])
            elif len(self.moves.stretches[name]) == 1:
                height = self.moves.stretches[name][0].height_m
                self.move(name, height * UP, ("Moved Up", "length", height))
            else:
                self.cut(name, self.cut_of(name))
        self.finish()

    def adjust(self, name: str, kind: str, first: float, second: float) -> None:
        """An upright duct with new ends, or a flexible one with a new shape."""
        part, mesh = self.writer.index[name], self.report.elements[name][2]
        old = self.writer.old(name)
        if kind == "upright":
            joints = [heights_on(self.report, name, other) for other in self.beside(name)]
            bottom, top = float(mesh[..., 2].min()), float(mesh[..., 2].max())

            def height_at(point: np.ndarray) -> float:
                """A port on the side of the duct stays where it is."""
                side = min(joints, key=lambda joint: max(joint[1] - point[2], point[2] - joint[2]), default=("top" if top - point[2] < point[2] - bottom else "bottom", 0, 0))[0]
                return {"top": second, "bottom": first, "side": 0.0}[side]

            line = self.report.straights[name]
            low, high = sorted((np.array(line.start), np.array(line.end)), key=lambda point: point[2])
            axis = low + first * UP, high + second * UP
            self.note(part, ("Lower End Moved Up", "length", first), ("Upper End Moved Up", "length", second))
        else:
            one, two = hose_ends(self.report, name, self.first_of_hose[name])
            height_at = lambda point: first if np.linalg.norm(point - one) < np.linalg.norm(point - two) else second
            axis = None
            self.note(part, ("Redrawn", "yes", True))
        for port in ifcopenshell.util.system.get_ports(part):
            self.move_port(port, lambda point: height_at(point) * UP)
        if kind == "upright" or not self.lift(part, lambda points: hose_lift(points, (one, two), first, second)):
            self.shape(name, part, old, self.meshes[name][0], axis)
        self.untrue(part, None)

    def cut_of(self, name: str) -> Cut:
        line, stretches = self.report.straights[name], self.moves.stretches[name]
        offsets = sorted((offset for offset in self.moves.offsets if offset.part == name), key=lambda offset: offset.start_m)
        along = np.subtract(line.end, line.start) / np.linalg.norm(np.subtract(line.end, line.start))
        starts = [stretches[0].start_m, *(offset.start_m + offset.length_m for offset in offsets)]
        ends = [*(offset.start_m for offset in offsets), stretches[-1].end_m]
        place = lambda at, stretch: np.array(line.start) + at * along + stretch.height_m * UP
        return Cut([CutPiece((place(low, stretch), place(high, stretch)), stretch.end_m, (("Moved Up", "length", stretch.height_m),)) for stretch, low, high in zip(stretches, starts, ends)],
                   [(offset_name(line, offset), offset_line(line, offset), UP) for offset in offsets], lambda n, _: stretches[n].height_m * UP)


def offset_name(line: Straight, offset: Any, what: str = "high") -> str:
    size = f"{1000 * line.width_m:.0f} mm" if line.shape == "round" else f"{1000 * line.width_m:.0f} x {1000 * line.height_m:.0f} mm"
    return f"Offset with two bends, {size}, {1000 * abs(offset.to_m - offset.from_m):.0f} mm {what}"


class SlideWriter(PartWriter):
    """Parts that slide one after the other, after all are at their new heights.  A piece of a cut duct slides as a part of its own."""

    sizes, notes_name = DuctWriter.sizes, "MEP_Repair_Slide"

    def __init__(self, writer: Any, results: Mapping[str, Any], building: Report) -> None:
        """``building`` has the parts at their new heights."""
        self.slides, self.results = slides_from(results), results
        self.told: dict[int, tuple[Any, dict[str, tuple[str, Any]]]] = {}
        super().__init__(writer, building, {name: () for slide in self.slides for name in slide.parts}, (results["slides"], results.get("trays", ())))

    def write(self) -> None:
        touched: set[str] = set()
        for slide, self.report, self.meshes, *_ in with_slides(self.report, set(), self.slides):
            way, here = np.array(slide.direction), set(self.here(self.meshes))
            text = ("Moved", "text", way_in_words(slide))
            touched |= here
            for name in (name for name in slide.whole if name in here):
                self.own_history(name)
                self.move(name, slide.shift_m * way, text)
            for name in (name for name in dict.fromkeys(offset.part for offset in slide.offsets) if name in here):
                self.own_history(name)
                self.cut(name, self.cut_of(name, slide, way, text))
            for name, kind, end in slide.ends:
                if name in here:
                    self.own_history(name)
                    self.change_end(name, kind, end, slide.shift_m * way, slide)
        for part, notes in self.told.values():
            super().note(part, *((name, kind, value) for name, (kind, value) in notes.items()))
        self.names = sorted(touched)
        self.finish()

    def note(self, part: Any, *values: tuple[str, str, Any]) -> None:
        """A part can slide several times, and gets one set of properties."""
        told = self.told.setdefault(part.id(), (part, {}))[1]
        for name, kind, value in values:
            if name in told and name == "Moved":
                value = f"{told[name][1]}, then {value}"
            elif name in told and kind == "length":
                value += told[name][1]
            told[name] = kind, value

    def own_history(self, name: str) -> None:
        self.writer.owner = self.writer.index[name].OwnerHistory

    def cut_of(self, name: str, slide: Any, way: np.ndarray, text: tuple[str, str, Any]) -> Cut:
        line, own = self.report.straights[name], [offset for offset in slide.offsets if offset.part == name]
        self.writer.rides.pop(name, None)
        length = float(np.linalg.norm(np.subtract(line.end, line.start)))
        along = np.subtract(line.end, line.start) / length
        starts, ends = [0.0, *(offset.start_m + offset.length_m for offset in own)], [*(offset.start_m for offset in own), length]
        far = [own[0].from_m, *(offset.to_m for offset in own)]
        until = [*(offset.start_m + offset.length_m / 2 for offset in own), length]
        place = lambda at, shift: np.array(line.start) + at * along + shift * way
        turned = section(self.report.elements[name][2], line, way)
        return Cut([CutPiece((place(low, shift), place(high, shift)), last, (text,) if shift else ()) for low, high, shift, last in zip(starts, ends, far, until)],
                   [(offset_name(line, offset, "high" if abs(way[2]) > 0.5 else "aside"), offset_line(turned, offset, way), way) for offset in own], lambda n, _: far[n] * way)

    def change_end(self, name: str, kind: str, end: int, shift: np.ndarray, slide: Any) -> None:
        """A duct in the direction of the slide with another length, or a flexible one with a new shape."""
        part, old, mesh = self.writer.index[name], self.writer.old(name), self.report.elements[name][2]
        self.writer.rides.pop(name, None)
        if kind == "straight":
            line = self.report.straights[name]
            points = np.array([line.start, line.end])
            points[end] += shift
            length = float(np.linalg.norm(np.subtract(line.end, line.start)))
            along = np.subtract(line.end, line.start) / length
            for port in ifcopenshell.util.system.get_ports(part):
                self.move_port(port, lambda point: shift * (abs((point - line.start) @ along - end * length) <= END_M))
            self.shape(name, part, old, self.meshes[name][0], tuple(points))
            self.note(part, ("Changed Length", "length", float(np.linalg.norm(points[1] - points[0])) - length))
        else:
            one, two = hose_ends(self.report, name, end_of_hose(self.report, name, slide))
            share = lambda points: hose_lift(points, (one, two), 1.0, 0.0)
            for port in ifcopenshell.util.system.get_ports(part):
                self.move_port(port, lambda point: shift * (np.linalg.norm(point - one) < np.linalg.norm(point - two)))
            way = np.array(slide.direction)
            if not self.lift(part, lambda points: slide.shift_m * share(points), way):
                self.shape(name, part, old, self.meshes[name][0], None)
            self.note(part, ("Redrawn", "yes", True))
        self.untrue(part, None)
