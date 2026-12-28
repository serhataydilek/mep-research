"""Write moved ducts into an opened IFC file.  An upright or flexible duct gets a new shape."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import ifcopenshell.util.system
import numpy as np

from .building_repair import Report
from .duct_joints import heights_on
from .duct_moves import follow, followers, hose_lift, moves_from, offset_line
from .duct_runs import Moves, hose_ends, read_runs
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
                self.move(name, self.moves.stretches[name][0].height_m)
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
                   [(self.offset_name(line, offset), offset_line(line, offset), UP) for offset in offsets], lambda n, _: stretches[n].height_m * UP)

    @staticmethod
    def offset_name(line: Straight, offset: Any) -> str:
        size = f"{1000 * line.width_m:.0f} mm" if line.shape == "round" else f"{1000 * line.width_m:.0f} x {1000 * line.height_m:.0f} mm"
        return f"Offset with two bends, {size}, {1000 * abs(offset.to_m - offset.from_m):.0f} mm high"
