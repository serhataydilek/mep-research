"""One page about a repaired building that a person can read: what was solved, what is left, and whether the files are right."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from html import escape
from typing import Any

from .bcf import open_issues

STYLE = """
body { font: 16px/1.5 system-ui, sans-serif; max-width: 60rem; margin: 2rem auto; padding: 0 1rem; color: #1c1c1c; background: #fff }
h1 { line-height: 1.2 } h2 { margin-top: 2.2rem }
table { border-collapse: collapse; width: 100% } th, td { text-align: left; vertical-align: top; padding: .4rem .8rem .4rem 0; border-bottom: 1px solid #ccc }
td.n, th.n { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap }
.ok, .bad { padding: .7rem 1rem; border-left: .4rem solid } .ok { border-color: #1a7f37; background: #eaf6ec } .bad { border-color: #b42318; background: #fdeeec }
@media (prefers-color-scheme: dark) { body { color: #e8e8e8; background: #181818 } th, td { border-color: #444 } .ok { background: #16301c } .bad { background: #3a1a17 } }
"""


def _table(head: Sequence[str], rows: Iterable[Sequence[Any]]) -> str:
    """Numbers stand on the right."""
    rows = [list(row) for row in rows]
    side = [' class="n"' if rows and all(isinstance(row[n], int) for row in rows) else "" for n in range(len(head))]
    line = lambda tag, row: "<tr>" + "".join(f"<{tag}{side[n]}>{escape(f'{item:,}' if isinstance(item, int) else str(item))}</{tag}>" for n, item in enumerate(row)) + "</tr>"
    return f"<table><thead>{line('th', head)}</thead><tbody>{''.join(line('td', row) for row in rows)}</tbody></table>"


def _listed(items: Iterable[str]) -> str:
    return "<ul>" + "".join(f"<li>{escape(item)}</li>" for item in items) + "</ul>"


def _verdict(answer: Mapping[str, Any] | None) -> str:
    if answer and answer["ok"]:
        return '<p class="ok">The repaired files were written and read again. Every new part is where it should be, no connection is lost, and no other part changed.</p>'
    text = "They could not be written in full, or cannot be read again." if answer is None else "The repaired files were read again, and they are not as they should be. Details are in ifc_readback.json."
    return f'<p class="bad"><strong>Do not use the written files.</strong> {text}</p>'


def report_page(results: Mapping[str, Any], answer: Mapping[str, Any] | None, *, files: Mapping[str, str] = {}) -> str:
    """The page as HTML.  ``answer`` is the check of the written files, ``files`` what lies beside the page."""
    summary = results["summary"]
    ducts, drains = (results.get(kind, {}).get("summary") for kind in ("ducts", "drains"))
    rows = [("Pipes", summary["clashes_before"], summary["clashes_after"])]
    if ducts:
        rows.append(("Ducts", ducts["clashes_before"], ducts["clashes_after"] - (drains or {}).get("duct_clashes_solved", 0)))
    if drains:
        rows.append(("Drains and vents", drains["clashes_before"], drains["clashes_after"]))
    parts = ["<h2>Clashes</h2>", _table(("", "Before", "After"), rows), f"<p>{summary['places_repaired']:,} of {summary['places']:,} places where pipes clashed are repaired.</p>"]
    if drains and drains["clashes_with_ducts"]:
        parts.append(f"<p>{drains['clashes_with_ducts']:,} of the drain clashes are clashes with ducts, so they count among the ducts too.</p>")
    if drains and drains["length_m"]:
        parts.append(f"<p>{drains['length_with_fall_after_m']:,.0f} of {drains['length_m']:,.0f} m of drains have enough fall, {drains['length_with_fall_before_m']:,.0f} m before.</p>")
    if trays := results.get("ducts", {}).get("trays"):
        parts += ["<h2>Cable trays that were moved</h2>", "<p>These ducts had no other place to go. Ask the electrical designer whether the trays may move, and check the room height where they go down.</p>",
                  _table(("File", "One of its parts", "Parts", "Moved", "Duct clashes solved"), ((item["file"], item["whole"][0], len(item["whole"]), item["moved"], item["clashes_solved"]) for item in trays))]
    if issues := open_issues(results):
        groups: dict[tuple[str, str], list[int]] = {}
        for issue in issues:
            groups.setdefault((issue.kind, issue.text), []).append(len(issue.clashes))
        parts += ["<h2>Left to do by hand</h2>", "<p>The BCF file has every one of these with its place.</p>",
                  _table(("Part", "Why it stays", "Issues", "Clashes"), ((kind, text, len(counts), sum(counts)) for (kind, text), counts in sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))))]
    notes = []
    if summary["clashes_of_unknown_service"]:
        notes.append(f"{summary['clashes_of_unknown_service']:,} clashes of pipes whose service is not known. These pipes are never moved.")
    if summary["clashes_out_of_scope"]:
        kinds = ", ".join(f"{count:,} of service {name}" for name, count in summary["clashes_out_of_scope_by_service"].items())
        notes.append(f"{summary['clashes_out_of_scope']:,} other clashes, which are counted but not repaired: {kinds}.")
    if notes:
        parts += ["<h2>Not in the BCF file</h2>", _listed(notes)]
    if problems := Counter((item["check"], item["by_repair"]) for item in results.get("engineering", {}).get("issues", ())):
        names = {"room": "Too little room for insulation", "sizes": "Sizes and speed of the water", "hangers": "No place for a hanger"}
        parts += ["<h2>Engineering checks</h2>", _table(("Check", "Places", "Of these from the repair"), ((names.get(check, check), sum(count for (name, _), count in problems.items() if name == check), problems[check, True]) for check in sorted({check for check, _ in problems})))]
    if found := [item["text"] for item in results["findings"] if item["level"] != "info"]:
        parts += ["<h2>About your files</h2>", _listed(found)]
    if answer and answer["warnings"]:
        parts += ["<h2>About the written files</h2>", _listed(answer["warnings"])]
    if files:
        parts += ["<h2>In this folder</h2>", _table(("File", "What it is"), files.items())]
    title = f"Repair of {results['dataset']}"
    return (f'<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{escape(title)}</title><style>{STYLE}</style></head>'
            f"<body><h1>{escape(title)}</h1>{_verdict(answer)}{''.join(parts)}"
            "<p>This is a research tool. A person who is responsible for the building has to check every change before it is used.</p></body></html>\n")
