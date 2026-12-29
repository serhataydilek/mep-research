"""All engineering checks of a building, as drawn and after the repairs, for the results."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from typing import Any

from .building_repair import Report, describe
from .engineering import Issue, rules_for
from .hanger_checks import check_hangers
from .repaired_building import repaired_building
from .room_checks import check_room
from .size_checks import check_sizes

# For every code its title and its sentence, in the order in which they are shown.
CODES = {
    "REPAIR_CHANGED_SIZE": ("Size changed by the repair", "The new pipe is {value_mm:.0f} mm wide, the old one {limit_mm:.0f} mm."),
    "TOO_FAST": ("Water runs too fast", "The water runs at {value:.1f} m/s. At most {limit:.1f} m/s are allowed."),
    "TOO_MANY_UNITS": ("Drain is too small for its fixtures", "The drain takes {value:.0f} fixture units. Its size is good for {limit:.0f}."),
    "SMALLER_DOWNSTREAM": ("Drain gets smaller on its way out", "This drain is {value_mm:.0f} mm wide, but water comes from a pipe of {limit_mm:.0f} mm."),
    "LOW_POINT": ("Vent with a low point", "Water can stay at the low point of this vent. It needs a drain or another route."),
    "NO_ROOM_FOR_INSULATION": ("Too little room for insulation", "Only {value_mm:.0f} mm are free beside {other}. Insulation and free space need {limit_mm:.0f} mm."),
    "BLOCKED_ABOVE": ("Hanger is blocked", "{other_first} is in the way above. There is no hanger for {value:.1f} m, and at most {limit:.1f} m are allowed."),
    "NOTHING_ABOVE": ("Nothing above to hang from", "No floor, roof or beam is close enough above. There is no hanger for {value:.1f} m, and at most {limit:.1f} m are allowed."),
}
TOUCHING = "{other_first} lies against the pipe. Insulation and free space need {limit_mm:.0f} mm."
LOW_POINT_SOURCE = "general practice: a vent must drain back to the drain, so it has no low point"


def _sentence(issue: Issue, report: Report) -> str:
    other = describe(issue.other_id, report) if issue.other_id in report.elements else "another part"
    text = TOUCHING if issue.code == "NO_ROOM_FOR_INSULATION" and issue.value < 0.0005 else CODES[issue.code][1]
    return text.format(value=issue.value, limit=issue.limit, value_mm=1000 * issue.value, limit_mm=1000 * issue.limit, other=other, other_first=other[0].upper() + other[1:])


def check_engineering(report: Report, results: Mapping[str, Any]) -> dict[str, Any]:
    """Check the building with the repairs in ``results``.  What was already so as drawn is told apart from what a repair causes."""
    rules, _ = rules_for(report.settings)
    after, changed = repaired_building(report, results)
    sizes = check_sizes(report, rules, results["places"])
    room, hangers = check_room(report, rules), check_hangers(report, rules)
    if changed:
        new_room = check_room(after, rules, changed, {(item.part_id, item.other_id) for item in room.issues})
        new_hangers = check_hangers(after, rules, changed, {item.part_id for item in hangers.issues})
    else:
        new_room, new_hangers = room, hangers
    low_points = (results.get("drains") or {}).get("low_points", [])
    before = (results.get("drains") or {"summary": {}})["summary"].get("low_points_before", 0)
    issues = [*sizes.issues, *new_room.issues, *new_hangers.issues]
    issues += [Issue("sizes", "LOW_POINT", item["part_id"], 0.0, 0.0, LOW_POINT_SOURCE, tuple(item["position_m"]), by_repair=item["part_id"].startswith("vent of place ")) for item in low_points]
    issues.sort(key=lambda item: (list(CODES).index(item.code), not item.by_repair, -item.length_m, item.part_id, item.position_m))
    sources = list(dict.fromkeys(item.source for item in issues))
    total = lambda lengths: round(float(sum(lengths.values())), 1)
    missing = lambda found: round(float(sum(item.length_m for item in found.issues)), 1)
    counts = Counter(item.code for item in issues)
    speed, units = sizes.checked["speed"], sizes.checked["drain_units"]
    not_checked = [
        *(f"{length:.0f} m of pipes: the rules have no thickness of insulation for {use}." for use, length in sorted(new_room.no_value_m.items()) if use not in ("drain", "vent") and length >= 0.5),
        *([f"{speed[1] - speed[0]} of {speed[1]} water pipes: the files have no speed of the water, or one that does not fit the size."] if speed[1] > speed[0] else []),
        *([f"{units[1] - units[0]} of {units[1]} level drains: the files have no fixture units."] if units[1] > units[0] else []),
        *([f"{new_hangers.no_value_m:.0f} m of pipes and ducts: the rules have no distance between hangers for this material or size."] if new_hangers.no_value_m >= 0.5 else []),
        *([f"{len(new_hangers.unknown_material)} pipes without a known material: planned with the shortest distance between hangers."] if new_hangers.unknown_material else []),
        *([f"{new_hangers.upright_m:.0f} m of upright pipes and ducts: their fixings are not planned."] if new_hangers.upright_m >= 0.5 else []),
    ]
    return {
        "rules": rules.name, "country": rules.country,
        "summary": {
            "issues": {code: counts[code] for code in CODES if counts[code]}, "by_repair": {code: count for code in CODES if (count := sum(item.by_repair for item in issues if item.code == code))},
            "speed": {"checked": speed[0], "of": speed[1]}, "drain_units": {"checked": units[0], "of": units[1]},
            "insulation": {"checked_m": total(new_room.checked_m), "short_before_m": total(room.short_m), "short_after_m": total(new_room.short_m)},
            "hangers": {"planned": len(new_hangers.planned), "length_m": round(new_hangers.checked_m, 1), "missing_before_m": missing(hangers), "missing_after_m": missing(new_hangers),
                        "in_ground_m": round(new_hangers.in_ground_m, 1), "on_floor_m": round(new_hangers.on_floor_m, 1)},
            "low_points": {"before": before, "after": len(low_points)},
        },
        "not_checked": not_checked, "sources": sources,
        "issues": [{"check": item.check, "code": item.code, "part_id": item.part_id, **({"other_id": item.other_id} if item.other_id else {}), "value": float(item.value), "limit": float(item.limit),
                    "source": sources.index(item.source), "position_m": [float(value) for value in item.position_m], "length_m": float(item.length_m), "by_repair": bool(item.by_repair),
                    "text": _sentence(item, after if item.other_id in after.elements else report)} for item in issues],
        "hangers": [[item.part_id, *map(float, item.position_m), item.carried_by, float(item.rod_m)] for item in new_hangers.planned],
    }
