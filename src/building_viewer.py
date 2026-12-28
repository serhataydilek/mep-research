"""Build one self-contained 3D page from the results of ``src.building_repair``."""

from __future__ import annotations

import argparse
import base64
from collections import Counter
import gzip
import json
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from .building_repair import ROOT, Report, default_output, load_building

TEMPLATE = ROOT / "viewer" / "building" / "template.html"
SCALE_M = 0.002
DETAILED = 1200  # small parts with more triangles than this are left out of the context
WORDS = {
    "IfcBeam": "a beam", "IfcColumn": "a column", "IfcFooting": "a footing", "IfcPile": "a pile", "IfcFlowController": "a valve or damper",
    "IfcFlowMovingDevice": "a fan or pump", "IfcFlowTerminal": "a fixture or air grille", "IfcEnergyConversionDevice": "heating or cooling equipment",
    "IfcFlowStorageDevice": "a tank",
}
LIMITS = (
    "Every new pipe was checked against the full 3D shapes of all files. Not covered: insulation, supports, bend fittings, "
    "pressure loss and building code. Pipes of the same file were not compared with each other. Drains are never moved, because a local repair cannot keep their fall. Duct clashes are not repaired either."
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


def _what(name: str, report: Report) -> str:
    kind = report.elements[name][0]
    if kind in ("IfcFlowSegment", "IfcFlowFitting"):
        return "a duct" if report.services[name][1] == "air" else "another pipe"
    return next((word for prefix, word in WORDS.items() if kind.startswith(prefix)), "another part")


def page_data(payload: dict[str, Any], report: Report) -> dict[str, Any]:
    elements, services = report.elements, report.services
    removed = {name for place in payload["places"] for name in place["removed_ids"]}
    stuck = {name for place in payload["places"] for name in place["clashing_ids"]} - removed
    hit = {item["element_id"] for place in payload["places"] for item in place["original_clashes"]}
    structure = {name for name, item in elements.items() if item[0].startswith(report.settings.structure)}
    air = {name for name, item in services.items() if name in elements and (item[1] == "air" or item[0] in ("IfcEnergyConversionDevice", "IfcFlowMovingDevice"))}
    pipes = {name for name, item in services.items() if name in elements and name not in air | removed | stuck and item[1] != "electrical"
             and item[0] in ("IfcFlowSegment", "IfcFlowFitting") and len(elements[name][2]) < DETAILED}
    of_class = lambda kind: {name for name, item in elements.items() if item[0].startswith(kind)}
    groups = [
        ("Structure", 0x7b858e, 1, True, structure), ("Ducts and equipment", 0xb9c6cf, 1, True, air),
        ("Other pipes", 0xcfd5d9, 1, True, pipes), ("Other clashing parts", 0x7b858e, 1, True, hit - structure - air - pipes - removed - stuck),
        ("Walls", 0xc9c2b4, 0.22, not structure, of_class("IfcWall")), ("Floors", 0xa9b0b5, 0.25, False, of_class("IfcSlab")),
        ("was", 0xD9230F, 1, False, removed), ("stuck", 0xE07A00, 1, False, stuck),
    ]
    groups = [(*item, [elements[name][2] for name in sorted(names) if name in elements]) for *item, names in groups]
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
            "original_clashes": [{"position_m": item["position_m"], "what": _what(item["element_id"], report)} for item in place["original_clashes"]],
            "middle": middle.round(3).tolist(), "view": round(min(max(2.5, 2.4 * reach), 7.0), 2),
            "gap_mm": None if place["minimum_gap_m"] is None else round(place["minimum_gap_m"] * 1000, 1), "crossings": len(place["penetrations"]),
        })
    return {
        "name": payload["building"]["name"], "credit": payload["building"]["credit"], "parts": len(elements), "files": len(payload["building"]["files"]),
        "origin": origin.tolist(), "scale": scale, "center": origin.round(3).tolist(), "size": round(float((high - low).max()), 1), "summary": payload["summary"],
        "limits": LIMITS, "also": also_found(payload["summary"]), "findings": [item["text"] for item in payload["findings"]], "places": places,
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
