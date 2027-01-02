"""Repair a folder of IFC files with one command: repaired files, a list of open clashes as BCF, and a report.

    python -m src.run path/to/folder
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from .bcf import write_bcf
from .building_repair import CACHE, ifc_files, load_building, repair_building
from .ifc_export import ExportError, write_and_check
from .ifc_readback import second_program_problem
from .repair_report import report_page

OUTPUT = CACHE.parent / "repairs"
WRITTEN = {
    "report.html": "this page",
    "open_clashes.bcf": "every clash that is left, for Revit, Solibri, Navisworks and other programs that read BCF",
    "ifc": "the repaired files, with the names of the original ones",
    "ifc_readback.json": "the check of the repaired files",
    "results.json": "every repair with its new route",
}


def run(folder: Path, settings: Path | None, output: Path, *, web_ifc: Path | None = None, jobs: int = 4) -> int:
    """0: all is written and checked, 1: the check of the written files failed, 2: nothing was written."""
    started = time.perf_counter()
    step = lambda text: print(f"[{(time.perf_counter() - started) / 60:.0f} min] {text}", flush=True)
    # A large building takes hours, so everything that can be wrong is asked first.
    if output.is_file() or output.is_dir() and any(output.iterdir()):
        print(f"{output} already holds something. Choose a new or empty folder with --output.")
        return 2
    if web_ifc and (problem := second_program_problem(web_ifc)):
        print(problem)
        return 2
    step(f"Reading {len(ifc_files(folder))} files")
    report = load_building(folder, settings, jobs=jobs)
    for item in report.findings:
        print(f"{item.level.upper():8}{item.text}")
    if report.stopped:
        return 2
    step("Looking for clashes and repairing them")
    text = json.dumps(repair_building(report, jobs=jobs), indent=1, sort_keys=True) + "\n"
    results = json.loads(text)
    output.mkdir(parents=True, exist_ok=True)
    (output / "results.json").write_text(text, encoding="utf-8")
    issues = write_bcf(results, output / "open_clashes.bcf")
    step("Writing the repaired files and reading them again")
    try:
        answer = write_and_check(folder, results, output / "ifc", report, web_ifc=web_ifc, jobs=jobs)
    except ExportError as problem:
        print(problem)
        answer = None
    files = {name: text for name, text in WRITTEN.items() if name == "report.html" or (output / name).exists()}
    (output / "report.html").write_text(report_page(results, answer, files=files), encoding="utf-8")
    step(f"Done. {issues} {'issue is' if issues == 1 else 'issues are'} left to do by hand. Open {output / 'report.html'}")
    return 0 if answer and answer["ok"] else 1


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", type=Path, help="the original IFC files, or a single file")
    parser.add_argument("--settings", type=Path, help="JSON file, see config/buildings/; an unknown building needs none")
    parser.add_argument("--output", type=Path, help="new or empty folder; by default out/repairs/<name>")
    parser.add_argument("--web-ifc", type=Path, help="folder of the npm package web-ifc, to open the files in a second program as well")
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args(arguments)
    return run(args.folder, args.settings, args.output or OUTPUT / (args.settings or args.folder.resolve()).stem, web_ifc=args.web_ifc, jobs=args.jobs)


if __name__ == "__main__":
    raise SystemExit(main())
