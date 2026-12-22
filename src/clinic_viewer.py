"""Build one self-contained 3D page from the clinic coordination results."""

from __future__ import annotations

import argparse
import base64
import gzip
import json
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from .clinic_coordination import OUTPUT, ROOT, load_meshes

TEMPLATE = ROOT / "viewer" / "clinic" / "template.html"
SCALE_M = 0.002
WORDS = {
    "IfcBeam": "a steel beam or joist", "IfcColumn": "a column", "IfcFooting": "a footing", "IfcFlowSegment": "a duct",
    "IfcFlowFitting": "a duct fitting", "IfcFlowController": "an air valve", "IfcFlowMovingDevice": "an air unit",
    "IfcFlowTerminal": "an air grille", "IfcEnergyConversionDevice": "the chiller",
}
LIMITS = (
    "Every new pipe was checked against the full 3D shapes of the whole building model. Not covered: insulation, supports, "
    "bend fittings, pressure loss and building code. Waste and storm pipes are left out: the source model draws them "
    "with no slope, so they need a wider redesign. Duct clashes with steel are not repaired either."
)


def pack(meshes: Iterable[np.ndarray], origin: np.ndarray) -> dict[str, str]:
    """Shared 2 mm vertices and an index, compressed for embedding."""
    corners = np.rint((np.concatenate(list(meshes)).reshape(-1, 3) - origin) / SCALE_M).astype(np.int16)
    vertices, index = np.unique(corners, axis=0, return_inverse=True)
    faces = index.reshape(-1, 3).astype(np.uint32)
    faces = faces[(faces[:, 0] != faces[:, 1]) & (faces[:, 1] != faces[:, 2]) & (faces[:, 0] != faces[:, 2])]
    encode = lambda data: base64.b64encode(gzip.compress(data.tobytes(), 9, mtime=0)).decode()
    return {"v": encode(vertices), "i": encode(faces)}


def page_data(payload: dict[str, Any], meshes: dict[str, dict[str, Any]]) -> dict[str, Any]:
    everything = np.concatenate([item[2].reshape(-1, 3) for role in ("Structural", "HVAC") for item in meshes[role].values()])
    origin = ((everything.min(axis=0) + everything.max(axis=0)) / 2).round(4)
    plumbing = meshes["Plumbing"]
    removed = {name for place in payload["places"] for name in place["removed_ids"]}
    stuck = {name for place in payload["places"] for name in place["clashing_ids"]} - removed
    pick = lambda role, *kinds: [item[2] for item in meshes[role].values() if item[0].startswith(kinds)]
    chosen = lambda names: [plumbing[name][2] for name in sorted(names) if name in plumbing]
    pipes = [item[2] for name, item in plumbing.items() if item[0] in ("IfcFlowSegment", "IfcFlowFitting") and name not in removed | stuck and len(item[2]) < 1200]
    groups = [
        ("Steel and footings", 0x7b858e, 1, True, pick("Structural", "IfcBeam", "IfcColumn", "IfcFooting")),
        ("Ducts and equipment", 0xb9c6cf, 1, True, [item[2] for item in meshes["HVAC"].values()]),
        ("Other pipes", 0xcfd5d9, 1, True, pipes),
        ("Walls", 0xc9c2b4, 0.22, False, pick("Architectural", "IfcWall")),
        ("Floors", 0xa9b0b5, 0.25, False, pick("Structural", "IfcSlab")),
        ("was", 0xD9230F, 1, False, chosen(removed)),
        ("stuck", 0xE07A00, 1, False, chosen(stuck)),
    ]
    places = []
    for place in sorted(payload["places"], key=lambda item: (item["status"], -len(item["original_clashes"]), item["place_id"])):
        spots = np.array([item["position_m"] for item in place["original_clashes"]])
        middle = spots[np.argmin(np.linalg.norm(spots - np.median(spots, axis=0), axis=1))]
        ends = np.array([point for pipe in place["new_pipes"] for point in pipe["points_m"]] or [middle])
        reach = float(np.median(np.linalg.norm(ends - middle, axis=1)))
        places.append({
            **{key: place[key] for key in ("services", "status", "original_clashes", "new_pipes", "kept_pipes")},
            "middle": middle.round(3).tolist(), "view": round(min(max(2.5, 2.4 * reach), 7.0), 2),
            "gap_mm": None if place["minimum_gap_m"] is None else round(place["minimum_gap_m"] * 1000, 1), "crossings": len(place["penetrations"]),
        })
    return {
        "origin": origin.tolist(), "scale": SCALE_M, "center": origin.round(3).tolist(), "size": round(float(np.ptp(everything, axis=0).max()), 1), "summary": payload["summary"],
        "building": payload["building"], "words": WORDS, "limits": LIMITS, "places": places,
        "groups": [{"name": name, "color": color, "opacity": opacity, "on": shown, **pack(triangles, origin)} for name, color, opacity, shown, triangles in groups if triangles],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_dir", type=Path)
    parser.add_argument("three_js", type=Path, help="three.module.js, version 0.160.0")
    parser.add_argument("--results", type=Path, default=OUTPUT)
    parser.add_argument("--output", type=Path, default=ROOT / "viewer" / "clinic" / "index.html")
    args = parser.parse_args()
    payload = json.loads(args.results.read_text(encoding="utf-8"))
    data = page_data(payload, {role: load_meshes(args.data_dir, role) for role in ("Structural", "HVAC", "Architectural", "Plumbing")})
    page = TEMPLATE.read_text(encoding="utf-8")
    page = page.replace("/*DATA*/", json.dumps(data, separators=(",", ":")).replace("</", "<\\/"))
    page = page.replace("/*THREE*/", args.three_js.read_text(encoding="utf-8").replace("</script", "<\\/script"))
    args.output.write_text(page, encoding="utf-8")
    print(args.output, f"{args.output.stat().st_size / 1e6:.1f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
