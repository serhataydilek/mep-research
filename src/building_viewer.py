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
from .duct_moves import follow, moves_from
from .duct_runs import read_runs

TEMPLATE = ROOT / "viewer" / "building" / "template.html"
SCALE_M = 0.002
DETAILED = 1200  # small parts with more triangles than this are left out of the context
LIMITS = (
    "Every new pipe and fitting was checked against the full 3D shapes of all files. The gap can be smaller where a new pipe meets the old one, because that end cannot move. Not covered: insulation, supports, "
    "pressure loss and building code. Pipes of the same file were not compared with each other. Drains are never moved, because a local repair cannot keep their fall. Ducts only move up or down. Openings in walls, hangers and room height have to be checked by hand."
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


def page_ducts(ducts: Mapping[str, Any], report: Report) -> dict[str, Any]:
    """Ducts that moved, at their old and new places, and the clashes of every run."""
    runs = read_runs(report)
    meshes = follow(report, runs, moves_from(ducts))
    run_of = {name: number for number, run in enumerate(runs) for name in run.parts}
    groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for clash in ducts["clashes"]:
        groups[run_of.get(clash["part_id"], run_of.get(clash["element_id"], -1))].append(clash)
    heights = {item["part_id"]: [stretch[2] for stretch in item["stretches"]] for item in ducts["moved"]}
    listed = []
    for number, clashes in sorted(groups.items(), key=lambda item: (-len(item[1]), item[0])):
        spots = np.array([clash["position_m"] for clash in clashes])
        left = [clash for clash in clashes if clash["reason"]]
        why = sorted(Counter(clash["explanation"] for clash in left).items(), key=lambda item: (-item[1], item[0]))
        moved = [height for name in (runs[number].parts if number >= 0 else ()) for height in heights.get(name, ()) if height]
        listed.append({
            "clashes": len(clashes), "left": len(left), "what": ", ".join(sorted({describe(clash["element_id"], report) for clash in clashes})),
            "why": [[count, text] for text, count in why[:2]], "more": sum(count for _, count in why[2:]), "middle": (spots[np.argmin(np.linalg.norm(spots - np.median(spots, axis=0), axis=1))]).round(3).tolist(),
            "view": round(float(np.clip(1.2 * np.linalg.norm(spots.max(axis=0) - spots.min(axis=0)), 5, 45)), 1), "moved_cm": [round(100 * min(moved), 1), round(100 * max(moved), 1)] if moved else None,
        })
    return {"gone": set(meshes), "new": [mesh for pieces in meshes.values() for mesh in pieces], "runs": listed, "spots": [[*clash["position_m"], bool(clash["reason"])] for clash in ducts["clashes"]]}


def page_data(payload: dict[str, Any], report: Report) -> dict[str, Any]:
    elements, services = report.elements, report.services
    removed = {name for place in payload["places"] for name in place["removed_ids"]}
    stuck = {name for place in payload["places"] for name in place["clashing_ids"]} - removed
    hit = {item["element_id"] for place in payload["places"] for item in place["original_clashes"]}
    structure = {name for name, item in elements.items() if item[0].startswith(report.settings.structure)}
    air = {name for name, item in services.items() if name in elements and (item[1] == "air" or item[0] in ("IfcEnergyConversionDevice", "IfcFlowMovingDevice"))}
    ducts = page_ducts(payload["ducts"], report) if payload.get("ducts") else {"gone": set(), "new": [], "runs": [], "spots": []}
    air -= ducts["gone"]
    pipes = {name for name, item in services.items() if name in elements and name not in air | ducts["gone"] | removed | stuck and item[1] != "electrical"
             and item[0] in ("IfcFlowSegment", "IfcFlowFitting") and len(elements[name][2]) < DETAILED}
    of_class = lambda kind: {name for name, item in elements.items() if item[0].startswith(kind)}
    groups = [
        ("Structure", 0x7b858e, 1, True, structure), ("Ducts and equipment", 0xb9c6cf, 1, True, air),
        ("Other pipes", 0xcfd5d9, 1, True, pipes), ("Other clashing parts", 0x7b858e, 1, True, hit - structure - air - pipes - removed - stuck),
        ("Walls", 0xc9c2b4, 0.22, not structure, of_class("IfcWall")), ("Floors", 0xa9b0b5, 0.25, False, of_class("IfcSlab")),
        ("was", 0xD9230F, 1, False, removed), ("stuck", 0xE07A00, 1, False, stuck), ("ducts before", 0xE39A8E, 1, True, ducts["gone"]),
    ]
    groups = [(*item, [elements[name][2] for name in sorted(names) if name in elements]) for *item, names in groups]
    valves = [elements[name][2] @ matrix[:, :3].T + matrix[:, 3] for place in payload["places"] for part in place["moved_parts"]
              for matrix in [np.array(part["matrix"])] for name in part["part_ids"]]
    groups.append(("moved", 0x0057D9, 1, True, valves))
    groups.append(("ducts after", 0x35A3B8, 1, True, ducts["new"]))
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
        "limits": LIMITS, "also": also_found(payload["summary"]), "findings": [item["text"] for item in payload["findings"]], "places": places,
        "ducts": {"summary": payload["ducts"]["summary"], "runs": ducts["runs"], "spots": ducts["spots"]} if payload.get("ducts") else None,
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
