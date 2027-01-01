"""Write the table in docs/IFC_COMPATIBILITY.md from the published results.

    python -m src.compatibility_table

A building without terms of use is published with numbers only, so nothing of its geometry is in the repository:

    python -m src.compatibility_table --add out/buildings/<name>/results.json
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from .building_repair import RESULTS, ROOT

DOCUMENT = ROOT / "docs" / "IFC_COMPATIBILITY.md"
START, END = "<!-- table: written by src/compatibility_table.py -->\n", "\n<!-- end of table -->"
HEADER = (
    "| Building | Program | Schema | Pipes and ducts read as straight pieces | Links between parts | Pieces of unknown service | Clashes of movable pipes before | After | Places repaired | Duct clashes before | After | Drain clashes before | After | Drains with enough fall | Engineering checks | Other clashes, only counted | Written as IFC and read back |\n"
    "|---|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---:|---|"
)


def load_results(folder: Path = RESULTS) -> dict[str, dict[str, Any]]:
    """Every published result, with the check of its written IFC files when there is one."""
    read = lambda path: json.loads(path.read_text(encoding="utf-8"))
    return {path.parent.name: {**read(path), **({"readback": read(check)} if (check := path.with_name("readback.json")).exists() else {})} for path in sorted(folder.glob("*/results.json"))}


def numbers_only(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The results without places, ids and coordinates.  The reasons are counted."""
    kept = {key: payload[key] for key in ("schema_version", "dataset", "building", "policy", "findings", "summary")}
    why = lambda items: dict(Counter(item["explanation"] for item in items if item.get("explanation")).most_common())
    kept["reasons"] = {"places": why(payload["places"]), **{kind: why(payload[kind]["clashes"]) for kind in ("ducts", "drains") if payload.get(kind)}}
    for kind in ("ducts", "drains", "engineering"):
        if payload.get(kind):
            kept[kind] = {"summary": payload[kind]["summary"]}
    return {"numbers_only": True, **kept}


def without_ids(answer: Mapping[str, Any]) -> dict[str, Any]:
    """The check of the written files, with its warnings counted instead of listed part by part."""
    return {**answer, "warnings": [f"{count} x {text}" for text, count in Counter(re.sub(r"(?<![\w$])[0-3][\w$]{21}(?![\w$])", "…", line) for line in answer["warnings"]).most_common()]}


def _written(answer: Mapping[str, Any] | None) -> str:
    if not answer:
        return "not written"
    if not answer["ok"]:
        return "check failed"
    second = f", also opened in {answer['second_program']['program']}" if answer["second_program"] else ""
    ducts = f", {answer['moved_ducts']} ducts changed or added, {answer['duct_clashes']} duct clashes" if answer.get("moved_ducts") else ""
    drains = f", {answer['moved_drains']} drains changed or added, {answer['drain_clashes']} drain clashes" if answer.get("moved_drains") else ""
    return f"{answer['new_parts']} new parts, {answer['clashes']} clashes{ducts}{drains}{second}"


def _checked(answer: Mapping[str, Any] | None) -> str:
    if not answer:
        return "not checked"
    room, hangers = answer["summary"]["insulation"], answer["summary"]["hangers"]
    tight = f"insulation too tight on {room['short_after_m']:.0f} of {room['checked_m']:.0f} m, before {room['short_before_m']:.0f} m; " if room["checked_m"] else ""
    return f"{tight}{hangers['planned']} hangers planned, no place on {hangers['missing_after_m']:.0f} m"


def _row(payload: Mapping[str, Any]) -> str:
    files, summary = list(payload["building"]["files"].values()), payload["summary"]
    ducts = payload.get("ducts", {}).get("summary", {})
    drains = payload.get("drains", {}).get("summary", {})
    fall = f"{drains['length_with_fall_after_m']:.0f} of {drains['length_m']:.0f} m, before {drains['length_with_fall_before_m']:.0f} m" if drains.get("length_m") else "no drains"
    total = lambda key: sum(item[key] for item in files)
    links = lambda source: sum(item["links"].get(source, 0) for item in files)
    names = lambda key: ", ".join(sorted({item[key] for item in files if item[key]}))
    share = f"{total('segments_read')} of {total('segments')} ({100 * total('segments_read') / max(total('segments'), 1):.0f} %)"
    unknown = sum(item["services"].get("unknown", 0) for item in files)
    cells = (
        payload["building"]["name"], names("program"), names("schema"), share, f"{links('ports')} stored, {links('geometry')} from positions", unknown,
        summary["clashes_before"], summary["clashes_after"], f"{summary['places_repaired']} of {summary['places']}",
        ducts.get("clashes_before", 0), ducts.get("clashes_after", 0),
        drains.get("clashes_before", 0), drains.get("clashes_after", 0), fall, _checked(payload.get("engineering")),
        summary["clashes_out_of_scope"] + summary["clashes_of_unknown_service"], _written(payload.get("readback")),
    )
    return "| " + " | ".join(map(str, cells)) + " |"


def table(payloads: Mapping[str, Mapping[str, Any]]) -> str:
    return "\n".join([HEADER, *(_row(payloads[name]) for name in sorted(payloads))])


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--add", type=Path, help="publish the numbers of this results.json first, and of the ifc_readback.json beside it")
    if path := parser.parse_args(arguments).add:
        payload = json.loads(path.read_text(encoding="utf-8"))
        folder = RESULTS / path.resolve().parent.name
        folder.mkdir(parents=True, exist_ok=True)
        write = lambda name, data: (folder / name).write_text(json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
        write("results.json", numbers_only(payload))
        if (check := path.with_name("ifc_readback.json")).exists():
            write("readback.json", without_ids(json.loads(check.read_text(encoding="utf-8"))))
    before, rest = DOCUMENT.read_text(encoding="utf-8").split(START)
    DOCUMENT.write_text(before + START + table(load_results()) + END + rest.split(END)[1], encoding="utf-8")
    print(DOCUMENT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
