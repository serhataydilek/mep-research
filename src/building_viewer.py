"""Build one self-contained 3D page from the results of ``src.building_repair``."""

from __future__ import annotations

import argparse
import base64
from collections import Counter, defaultdict
import gzip
import json
from pathlib import Path
from typing import Any, Iterable, Mapping

import numpy as np

from .building_repair import ROOT, Report, default_output, describe, load_building
from .drain_network import Joints, read_branches
from .drain_repair import changed_drains
from .engineering_report import CODES
from .duct_repair import changed_ducts
from .duct_runs import read_runs

TEMPLATE = ROOT / "viewer" / "building" / "template.html"
SCALE_M = 0.002
DETAILED = 1200  # small parts with more triangles than this are left out of the context
LIMITS = (
    "Every new pipe and fitting was checked against the full 3D shapes of all files. The gap can be smaller where a new pipe meets the old one, because that end cannot move. Not covered: "
    "pressure loss, wall openings, fire protection and all rules that are not named under engineering checks. Pipes of the same file were not compared with each other. Ducts move up or down, and aside where that does not help. Drains and vents move up or down and step aside around a part; how they are sized, vented and joined to the sewer has to be checked by hand. Room height has to be checked by hand."
)


KINDS = {"air": "ducts", "drain": "drains", "unknown": "parts of unknown service"}


def also_found(summary: dict[str, Any]) -> str:
    """The clashes that are counted but never repaired, so that nobody takes the page for a clean result."""
    counts = Counter({KINDS.get(kind, f"{kind} pipes"): count for kind, count in summary["clashes_out_of_scope_by_service"].items()})
    counts += Counter({"parts of unknown service": summary["clashes_of_unknown_service"]})
    return "Also found, but not repaired: " + ", ".join(f"{count} clashes of {name}" for name, count in counts.items()) + "." if counts else ""


def pack(meshes: Iterable[np.ndarray], origin: np.ndarray, scale: float) -> dict[str, str]:
    """Shared rounded vertices and an index, compressed for embedding."""
    corners = np.rint((np.concatenate(list(meshes)).reshape(-1, 3) - origin) / scale).clip(-32767, 32767).astype(np.int16)
    vertices, index = np.unique(corners, axis=0, return_inverse=True)
    faces = index.reshape(-1, 3).astype(np.uint32)
    faces = faces[(faces[:, 0] != faces[:, 1]) & (faces[:, 1] != faces[:, 2]) & (faces[:, 0] != faces[:, 2])]
    encode = lambda data: base64.b64encode(gzip.compress(data.tobytes(), 9, mtime=0)).decode()
    return {"v": encode(vertices), "i": encode(faces)}


def _listed(groups: Mapping[int, Sequence[Mapping[str, Any]]], heights: Mapping[int, Sequence[float]], report: Report) -> list[dict[str, Any]]:
    """The clashes of every run, the runs with most clashes first."""
    listed = []
    for number, clashes in sorted(groups.items(), key=lambda item: (-len(item[1]), item[0])):
        spots = np.array([clash["position_m"] for clash in clashes])
        left = [clash for clash in clashes if clash["reason"]]
        why = sorted(Counter(clash["explanation"] for clash in left).items(), key=lambda item: (-item[1], item[0]))
        moved = heights.get(number)
        listed.append({
            "clashes": len(clashes), "left": len(left), "what": ", ".join(sorted({describe(clash["element_id"], report) for clash in clashes})),
            "why": [[count, text] for text, count in why[:2]], "more": sum(count for _, count in why[2:]), "middle": (spots[np.argmin(np.linalg.norm(spots - np.median(spots, axis=0), axis=1))]).round(3).tolist(),
            "view": round(float(np.clip(1.2 * np.linalg.norm(spots.max(axis=0) - spots.min(axis=0)), 5, 45)), 1), "moved_cm": [round(100 * min(moved), 1), round(100 * max(moved), 1)] if moved else None,
        })
    return listed


def page_ducts(ducts: Mapping[str, Any], report: Report) -> dict[str, Any]:
    """Ducts that moved, at their old and new places, and the clashes of every run."""
    runs = read_runs(report)
    meshes = changed_ducts(report, ducts)
    run_of = {name: number for number, run in enumerate(runs) for name in run.parts}
    groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for clash in ducts["clashes"]:
        groups[run_of.get(clash["part_id"], run_of.get(clash["element_id"], -1))].append(clash)
    heights: dict[int, list[float]] = defaultdict(list)
    for item in ducts["moved"]:
        heights[run_of.get(item["part_id"], -1)] += [stretch[2] for stretch in item["stretches"] if stretch[2]]
    heights.pop(-1, None)
    return {"gone": set(meshes), "new": [mesh for pieces in meshes.values() for mesh in pieces], "runs": _listed(groups, heights, report), "spots": [[*clash["position_m"], bool(clash["reason"])] for clash in ducts["clashes"]]}


def ducts_after_drains(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The duct results without the clashes that went away because a drain was moved."""
    solved = {(item["element_id"], item["part_id"]) for item in payload.get("drains", {}).get("clashes", ()) if not item["reason"]}
    return {**payload["ducts"], "clashes": [{**item, "reason": "", "explanation": ""} if (item["part_id"], item["element_id"]) in solved else item for item in payload["ducts"]["clashes"]]}


def page_drains(drains: Mapping[str, Any], report: Report, ducts: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Drains that moved, at their old and new places, the clashes of every branch, and what a person has to look at."""
    meshes, joints, run_of = changed_drains(report, drains), Joints(report), {}
    for number, branch in enumerate(read_branches(report, joints)):
        run_of |= {name: number for name in branch.parts}
    beside = lambda name: run_of.get(name, min((run_of[other] for other in joints.of(name) if other in run_of), default=-1))
    groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for clash in drains["clashes"]:
        groups[beside(clash["part_id"])].append(clash)
    heights: dict[int, list[float]] = defaultdict(list)
    for item in drains["moved"]:
        if item["part_id"] in run_of:
            heights[run_of[item["part_id"]]] += [height for height in (item["start_m"], item["end_m"]) if height]
    of_ducts = {(item["element_id"], item["part_id"]) for item in ducts["clashes"]} if ducts else set()  # shown with the ducts
    summary, notes = drains["summary"], []
    if summary["length_m"]:
        notes.append(f"{summary['length_with_fall_after_m']:.0f} of {summary['length_m']:.0f} m of drains have enough fall, {summary['length_with_fall_before_m']:.0f} m in the original design. Used for this: {drains['policy']['least_fall_source']}.")
    if lower := [item for item in drains["outlets"] if item["moved_m"] < -0.005]:
        notes.append(f"{len(lower)} drains that end at the edge of the model now leave the building lower, by up to {-100 * min(item['moved_m'] for item in lower):.0f} cm. The pipe outside has to fit.")
    if drains["low_points"]:
        notes.append(f"Vents have {many(len(drains['low_points']), 'low point')} where water can stay, {summary['low_points_before']} in the original design. Each needs a drain or another route.")
    return {"gone": set(meshes), "new": [mesh for pieces in meshes.values() for mesh in pieces], "runs": _listed(groups, heights, report), "notes": notes,
            "spots": [[*clash["position_m"], bool(clash["reason"])] for clash in drains["clashes"] if (clash["part_id"], clash["element_id"]) not in of_ducts]}


def many(count: int, what: str) -> str:
    return f"{count} {what}{'' if count == 1 else 's'}"


def engineering_view(checks: Mapping[str, Any]) -> dict[str, Any]:
    """The engineering checks for the page: a few lines, and for every kind of finding its places."""
    summary, lines = checks["summary"], [f"Values of {checks['country']}. Only what is listed here was checked, and an engineer has to approve the result."]
    room, hangers = summary["insulation"], summary["hangers"]
    if room["checked_m"]:
        lines.append(f"Insulation: {room['short_after_m']:.0f} of {room['checked_m']:.0f} m of insulated pipes have too little room, {room['short_before_m']:.0f} m in the original design.")
    if hangers["length_m"]:
        lines.append(f"Hangers: {hangers['planned']} planned on {hangers['length_m']:.0f} m, and walls hold {hangers['in_walls']} more places. For {hangers['missing_after_m']:.0f} m there is no place for one, {hangers['missing_before_m']:.0f} m in the original design.")
    for key, what in (("speed", "water pipes were checked for the speed of the water"), ("drain_units", "level drains were checked for their size")):
        if summary[key]["of"]:
            lines.append(f"{summary[key]['checked']} of {summary[key]['of']} {what}.")
    kinds = []
    for code, count in summary["issues"].items():
        own = [item for item in checks["issues"] if item["code"] == code]
        length = sum(item["length_m"] for item in own)
        kinds.append({"title": CODES[code][0], "count": count, "by_repair": summary["by_repair"].get(code, 0), "length_m": round(length), "spots": [[*item["position_m"], item["text"], item["source"]] for item in own]})
    return {"lines": lines, "kinds": kinds, "not_checked": checks["not_checked"], "sources": checks["sources"], "hangers": [item[1:4] + [item[5]] for item in checks["hangers"]]}


def page_data(payload: dict[str, Any], report: Report) -> dict[str, Any]:
    elements, services = report.elements, report.services
    removed = {name for place in payload["places"] for name in place["removed_ids"]}
    stuck = {name for place in payload["places"] for name in place["clashing_ids"]} - removed
    hit = {item["element_id"] for place in payload["places"] for item in place["original_clashes"]}
    structure = {name for name, item in elements.items() if item[0].startswith(report.settings.structure)}
    air = {name for name, item in services.items() if name in elements and (item[1] == "air" or item[0] in ("IfcEnergyConversionDevice", "IfcFlowMovingDevice"))}
    nothing = {"gone": set(), "new": [], "runs": [], "spots": [], "notes": []}
    ducts = page_ducts(ducts_after_drains(payload), report) if payload.get("ducts") else nothing
    drains = page_drains(payload["drains"], report, payload.get("ducts")) if payload.get("drains") else nothing
    air -= ducts["gone"]
    pipes = {name for name, item in services.items() if name in elements and name not in air | ducts["gone"] | drains["gone"] | removed | stuck and item[1] != "electrical"
             and item[0] in ("IfcFlowSegment", "IfcFlowFitting") and len(elements[name][2]) < DETAILED}
    of_class = lambda kind: {name for name, item in elements.items() if item[0].startswith(kind)}
    groups = [
        ("Structure", 0x7b858e, 1, True, structure), ("Ducts and equipment", 0xb9c6cf, 1, True, air),
        ("Other pipes", 0xcfd5d9, 1, True, pipes), ("Other clashing parts", 0x7b858e, 1, True, hit - structure - air - pipes - removed - stuck - drains["gone"]),
        ("Walls", 0xc9c2b4, 0.22, not structure, of_class("IfcWall")), ("Floors", 0xa9b0b5, 0.25, False, of_class("IfcSlab")),
        ("was", 0xD9230F, 1, False, removed), ("stuck", 0xE07A00, 1, False, stuck), ("ducts before", 0xE39A8E, 1, True, ducts["gone"]), ("drains before", 0xB5533C, 1, True, drains["gone"]),
    ]
    groups = [(*item, [elements[name][2] for name in sorted(names) if name in elements]) for *item, names in groups]
    valves = [elements[name][2] @ matrix[:, :3].T + matrix[:, 3] for place in payload["places"] for part in place["moved_parts"]
              for matrix in [np.array(part["matrix"])] for name in part["part_ids"]]
    groups.append(("moved", 0x0057D9, 1, True, valves))
    groups.append(("ducts after", 0x35A3B8, 1, True, ducts["new"]))
    groups.append(("drains after", 0x2F8F4E, 1, True, drains["new"]))
    shown = np.concatenate([mesh.reshape(-1, 3) for *_, meshes in groups for mesh in meshes])
    low, high = shown.min(axis=0), shown.max(axis=0)
    origin, scale = ((low + high) / 2).round(4), max(SCALE_M, float((high - low).max()) / 2 / 32000)
    places = []
    for place in sorted(payload["places"], key=lambda item: (item["status"], -len(item["original_clashes"]), item["place_id"])):
        spots = np.array([item["position_m"] for item in place["original_clashes"]])
        middle = spots[np.argmin(np.linalg.norm(spots - np.median(spots, axis=0), axis=1))]
        ends = np.array([point for pipe in place["new_pipes"] for point in pipe["points_m"]] or [middle])
        reach = float(np.median(np.linalg.norm(ends - middle, axis=1)))
        places.append({
            **{key: place[key] for key in ("services", "status", "new_pipes", "kept_pipes")},
            "original_clashes": [{"position_m": item["position_m"], "what": describe(item["element_id"], report)} for item in place["original_clashes"]],
            "middle": middle.round(3).tolist(), "view": round(min(max(2.5, 2.4 * reach), 7.0), 2),
            "gap_mm": None if place["minimum_gap_m"] is None else round(place["minimum_gap_m"] * 1000, 1), "crossings": len(place["penetrations"]),
            "why": place["explanation"], "fault": place["design_fault"] is not None, "valves": len(place["moved_parts"]),
            "fittings": [[item["kind"], item["body_radius_m"], item["position_m"], *item["ends_m"]] for item in place["fittings"]],
            "bends": sum(item["kind"] == "elbow" for item in place["fittings"]) - place["bends_removed"],
        })
    return {
        "name": payload["building"]["name"], "credit": payload["building"]["credit"], "parts": len(elements), "files": len(payload["building"]["files"]),
        "origin": origin.tolist(), "scale": scale, "center": origin.round(3).tolist(), "size": round(float((high - low).max()), 1), "summary": payload["summary"],
        "limits": LIMITS, "also": also_found(payload["summary"]), "findings": [*(item["text"] for item in payload["findings"]), *drains["notes"]], "places": places,
        "ducts": {"summary": payload["ducts"]["summary"], "runs": ducts["runs"], "spots": ducts["spots"]} if payload.get("ducts") else None,
        "drains": {"summary": payload["drains"]["summary"], "runs": drains["runs"], "spots": drains["spots"]} if payload.get("drains") else None,
        "engineering": engineering_view(payload["engineering"]) if payload.get("engineering") else None,
        "groups": [{"name": name, "color": color, "opacity": opacity, "on": on, **pack(meshes, origin, scale)} for name, color, opacity, on, meshes in groups if meshes],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("three_js", type=Path, help="three.module.js, version 0.160.0")
    parser.add_argument("--settings", type=Path)
    parser.add_argument("--results", type=Path, help="by default out/buildings/<name>/results.json")
    parser.add_argument("--output", type=Path, help="by default viewer/building/<name>.html")
    args = parser.parse_args()
    name = args.settings.stem if args.settings else args.folder.resolve().name
    payload = json.loads((args.results or default_output(args.folder, args.settings)).read_text(encoding="utf-8"))
    report = load_building(args.folder, args.settings)
    if report.stopped or {file: item["sha256"] for file, item in report.files.items()} != {file: item["sha256"] for file, item in payload["building"]["files"].items()}:
        raise SystemExit("The results do not belong to the files in this folder.")
    page = TEMPLATE.read_text(encoding="utf-8")
    page = page.replace("/*DATA*/", json.dumps(page_data(payload, report), separators=(",", ":")).replace("</", "<\\/"))
    page = page.replace("/*THREE*/", args.three_js.read_text(encoding="utf-8").replace("</script", "<\\/script"))
    output = args.output or TEMPLATE.parent / f"{name}.html"
    output.write_text(page, encoding="utf-8")
    print(output, f"{output.stat().st_size / 1e6:.1f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
