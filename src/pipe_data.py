"""What an IFC file says about the size, material and flow of a pipe."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import ifcopenshell.util.element

from .engineering import material_of

UNITS_M = (1.0, 0.3048, 0.001, 0.0254, 0.01)  # programs also store feet in files whose unit is another
OUTER = ("Outer Diameter", "OuterDiameter", "Außendurchmesser")
INNER = ("Inner Diameter", "InnerDiameter", "Innendurchmesser")
FLOW = ("Flow", "Durchfluss", "Volumenstrom")
SPEED = ("Velocity", "Geschwindigkeit")
UNITS = ("Fixture Units",)
MATERIAL = ("Material", "Werkstoff")
SAME_SIZE = 0.03  # a stored outer diameter that differs more from the shape says nothing
SAME_SPEED = 0.05
THINNEST = 0.5  # an inner diameter below half the outer one is not believed


@dataclass(frozen=True)
class PipeData:
    """Everything that is not stored, or that does not fit the other values, is ``None`` or empty."""

    material: str = ""
    inner_m: float | None = None
    speed_ms: float | None = None
    fixture_units: float | None = None


def _number(values: Mapping[str, Sequence[Any]], names: Sequence[str]) -> list[float]:
    """All positive numbers that are stored under one of the names."""
    return [float(value) for name in names for value in values.get(name, ()) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0]


def pipe_data(values: Mapping[str, Any], name: str, materials: Sequence[str], width_m: float) -> PipeData:
    """Read the properties of a round pipe that is ``width_m`` wide.  A property may have one value or a list, one of each property set."""
    values = {key: value if isinstance(value, list) else [value] for key, value in values.items()}
    material = next(filter(None, map(material_of, (*(text for key in MATERIAL for text in values.get(key, ()) if isinstance(text, str)), *materials, name))), "")
    units = next((value for value in _number(values, UNITS)), None)
    unit = next((unit for outer in _number(values, OUTER) for unit in UNITS_M if abs(outer * unit - width_m) <= SAME_SIZE * width_m), None)
    if unit is None:
        return PipeData(material, fixture_units=units)
    inner = next((value for value in _number(values, INNER) if THINNEST * width_m <= value * unit < width_m), None)
    speed = None
    if inner is not None:
        area = math.pi / 4 * inner**2
        speed = next((value * unit for value in _number(values, SPEED) for flow in _number(values, FLOW) if abs(flow / area - value) <= SAME_SPEED * value), None)
    return PipeData(material, inner * unit if inner is not None else None, speed, units)


def read_pipe_data(element: Any, width_m: float) -> PipeData:
    values: dict[str, list[Any]] = {}
    for properties in ifcopenshell.util.element.get_psets(element, psets_only=True).values():
        for key, value in properties.items():
            values.setdefault(key, []).append(value)
    materials = [material.Name for material in ifcopenshell.util.element.get_materials(element) if getattr(material, "Name", None)]
    return pipe_data(values, element.Name or "", materials, width_m)
