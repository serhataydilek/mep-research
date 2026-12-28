# Any IFC building: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** check and repair pipe clashes in any folder of IFC files, without code changes for each building.

**Architecture:** a reader (`src/ifc_network.py`) turns IFC files of any schema into one simple network of parts,
axes, links and services. A general runner (`src/building_repair.py`) takes that network and a settings object, and
calls the existing `repair_network`. The clinic modules become one settings file.

**Tech Stack:** Python 3.14, numpy, ifcopenshell 0.8.5, unittest run by pytest.

**Spec:** [PERFECTION_PLAN.md](../../PERFECTION_PLAN.md), stage 1.

## Global Constraints

- At least 95 % of straight pieces understood in each of the ten test files. Every other piece has a reason.
- The clinic result stays 233 clashes before, 72 after, 91 of 126 places repaired.
- Lengths are metres inside the code, whatever the file unit is.
- Nothing is guessed silently: each axis, link and service records where it came from.
- Unit tests use small models built in the test, not downloaded files.

## Review Focus

1. A flexible or curved duct is not a straight piece: it stays in place and is listed (Task 1).
2. Two pipes that cross and touch are not joined (Task 2).
3. An unknown service is checked for clashes but never moved (Task 3).
4. Two files with different origins do not overlap: stop with a message, not "0 clashes" (Task 4).
5. The same pipes in two files, as in the two Duplex files, are reported as duplicates, not as clashes (Task 4).

---

### Task 1: Read any straight pipe or duct

**Files:** create `src/ifc_network.py`; test `tests/test_ifc_network.py`.

**Interfaces:**
- Produces: `Straight(start: Point, end: Point, shape: Literal["round", "rectangular"], width_m: float, height_m: float, source: Literal["solid", "ports", "mesh"])`;
  `read_straight(element, triangles: np.ndarray, scale: float) -> tuple[Straight | None, str]`, where the text is the reason when there is no result;
  `fit_straight(triangles: np.ndarray) -> Straight | None`.

`fit_straight` works on triangles only. Its possible axes are the three eigenvectors of the area-weighted covariance of the
face normals. An axis is accepted when every vertex lies within 1 mm of one of two planes across it. If several fit,
as in a box, the longest wins. The outline is round when all outer vertices lie within 2 % of one radius.
Order of sources: exact solid, then placed ports, then mesh.

- [x] **Step 1: Write the failing tests.** For each, compare ends within 1 mm and sizes within 2 %:
  - `test_full_and_hollow_pipe_have_the_same_axis` (24-sided tube, with and without an inner wall)
  - `test_short_wide_pipe` (0.05 m long, 0.2 m diameter)
  - `test_turned_rectangular_duct` (0.6 x 0.3 m, 2 m long, turned 30 degrees)
  - `test_bent_pipe_is_not_straight`: result `None`, reason `"NOT_STRAIGHT"`
  - `test_pipe_in_feet`: an IFC2X3 model with foot units returns metres
- [x] **Step 2: Run them.** `pytest tests/test_ifc_network.py -q`. Expected: import error.
- [x] **Step 3: Implement** the three names above.
- [x] **Step 4: Run the tests.** Expected: pass.
- [x] **Step 5: Measure all ten files** with a script in the scratch folder. Expected: at least 95 % of straight pieces in each.
  The clinic's 209 flexible ducts count as `NOT_STRAIGHT`, not as failures. Every mesh fit agrees with the exact solid, where both exist, within 1 mm.
- [x] **Step 6: Commit** `Read straight pipes and ducts from any IFC shape`.

**Result (2026-12-27).** All ten files pass the 95 % line; the only pieces not read are 209 flexible ducts, 8 bent conduits and
9 straight clinic pipes with extra rings along their length. Sizes and lengths match the exact solids within 0.05 mm.

**Changed from the plan:** the solid of a rectangular duct is not used for its direction. In DigitalHub v1 it points along the
duct in 16 of 434 cases, and the longest side in 269; port pairs settle all 434. `Straight` therefore has a new field
`direction_known`. It is false for the 658 rectangular ducts of the clinic, whose ports have no position.

### Task 2: Links from ports or geometry

**Files:** modify `src/ifc_network.py`; test `tests/test_ifc_network.py`.

**Interfaces:**
- Consumes: `Straight`.
- Produces: `Link(first: str, second: str, source: Literal["ports", "geometry"])`; `port_links(model) -> list[Link]` for IFC2X3
  (`IfcRelConnectsPortToElement`) and IFC4 (`IfcRelNests`); `geometry_links(straights, fittings: Mapping[str, np.ndarray], tolerance_m=0.005) -> list[Link]`.

A geometry link needs a pipe **end** within the tolerance of a fitting's surface, or two ends that meet with axes in one line.
Geometry links are used only for parts that have no port link.

Links also settle the direction of ducts with `direction_known = False`: the ends are the two faces that the linked parts touch.

- [x] **Step 1: Write the failing tests:** `test_linked_parts_settle_the_direction_of_a_duct`, `test_ifc4_nested_ports_are_linked`, `test_pipe_end_at_elbow_is_linked`,
  `test_crossing_pipes_are_not_linked`, `test_port_link_wins_over_geometry`.
- [x] **Step 2: Run them.** Expected: 4 failures.
- [x] **Step 3: Implement** both functions.
- [x] **Step 4: Run the tests,** then remove the ports from Duplex_Plumbing in memory and compare: at least 95 % of its port links
  are found from geometry, with at most 1 % false links.
- [x] **Step 5: Commit** `Find links between parts without ports`.

### Task 3: Know the service

**Files:** modify `src/ifc_network.py`; create `config/service_words.json`; test `tests/test_ifc_network.py`.

**Interfaces:**
- Produces: `service_kind(system_names: Sequence[str], type_name: str, words: Mapping[str, Sequence[str]]) -> tuple[Kind, str]`,
  with `Kind = Literal["pressure", "heating", "vent", "drain", "gas", "sprinkler", "air", "electrical", "unknown"]`; the text is the word that matched.

An IFC system name counts before the type name. Words match whole tokens, without regard to case. The file starts with English and
German words, and with the DigitalHub codes `H_VL`, `H_RL` (heating), `S_TWK`, `S_TWW` (drinking water), `S_RW` (rain water), `ZUL`, `ABL`, `AUL`, `FOL` (air).

- [x] **Step 1: Write the failing tests:** one assertion for each kind in English and German; `test_system_wins_over_type_name`;
  `test_unknown_name_is_unknown`; `test_vent_inside_a_longer_word_does_not_match` (`"Ventil"` is a valve in German).
- [x] **Step 2: Run them.** Expected: failures.
- [x] **Step 3: Implement** the function and the word file.
- [x] **Step 4: Run the tests,** then list all `unknown` names in the ten files. Add missing words only when their meaning is certain.
- [x] **Step 5: Commit** `Recognise services in English and German`.

### Task 4: Check a folder before repairing it

**Files:** create `src/building_repair.py`, `config/buildings/medical_dental.json`; test `tests/test_building_repair.py`.

**Interfaces:**
- Consumes: everything from Tasks 1 to 3.
- Produces: `Settings` (files with optional SHA-256, `movable_kinds`, `penetrable`, `inside_allowed`, `clearances_m`), `load_settings(path: Path | None) -> Settings`;
  `Finding(level: Literal["stop", "warning", "info"], code: str, text: str)`; `inspect_building(paths: Sequence[Path], settings: Settings) -> Report`;
  command `python -m src.building_repair <folder> [--settings file] [--check-only]`.

Without a settings file: all `*.ifc` files in the folder; `pressure`, `heating` and `vent` pipes may move; walls, floors and ceilings may be crossed; clearances 0.025 and 0.010 m.

- [x] **Step 1: Write the failing tests,** each asserting the finding's level and code:
  - `test_files_with_different_origins_stop` -> `stop`, `MODELS_DO_NOT_OVERLAP`
  - `test_same_pipes_in_two_files_are_reported` -> `warning`, `DUPLICATE_PARTS`; the copies are left out of the clash count
  - `test_folder_without_pipes` -> `stop`, `NO_PIPES_OR_DUCTS`
  - `test_broken_file_is_named` -> `stop`, `FILE_NOT_READABLE`, with the file name in the text
  - `test_unknown_service_is_checked_but_not_moved` -> `info`, `UNKNOWN_SERVICE`
- [x] **Step 2: Run them.** Expected: import error.
- [x] **Step 3: Implement.** Two parts are duplicates when their ends match within 5 mm and their sizes within 2 %.
- [x] **Step 4: Run the tests.** Expected: pass.
- [x] **Step 5: Commit** `Check any building folder before a repair`.

### Task 5: One runner for every building

**Files:** modify `src/building_repair.py`; rename `src/clinic_viewer.py` to `src/building_viewer.py` and `viewer/clinic/` to `viewer/building/`;
delete `src/clinic_coordination.py` after moving its functions; move its tests; update `docs/PHASE_13_CLINIC_CLASH_REPAIR.md` and `README.md`.

**Interfaces:**
- Produces: `repair_building(report: Report, *, jobs: int = 4) -> dict[str, Any]` with the current result format, plus `building` and `findings`.

- [x] **Step 1: Change the published-result test** to read every `experiments/buildings/*/results.json`. Expected: failure, no such files.
- [x] **Step 2: Move the code,** then run the clinic with its settings file. Expected: 233, 72 and 91 of 126, as before.
- [x] **Step 3: Run DigitalHub and Duplex** without a settings file. Expected for DigitalHub: heating pipes against ducts 0 clashes, against sanitary fixtures 4.
- [x] **Step 4: Build the 3D page** for all three and check each in Chromium at 1280 and 390 px: no console errors.
- [x] **Step 5: Run the full test suite and commit** `Run the clash repair on any building`.

### Task 6: Compatibility table

**Files:** create `docs/IFC_COMPATIBILITY.md`, `src/compatibility_table.py`; test `tests/test_building_repair.py`.

- [x] **Step 1: Write the failing test** `test_table_matches_results`: every number in the table is produced from `results.json`.
- [x] **Step 2: Implement** `python -m src.compatibility_table`. Columns: building, authoring program, schema, pieces understood, links by source,
  unknown services, clashes before and after, limits found.
- [x] **Step 3: Add two freely licensed models** from programs other than Revit, with source, licence and checksum. If none can be found,
  say so in the document and ask the project owner for files.
- [x] **Step 4: Run the full test suite and commit** `Publish the IFC compatibility table`.

## Result (2026-12-28)

All six tasks are done. The new program first gave the clinic result of 233, 72 and 91 of 126 exactly. A review
then found that parts lying completely inside a footing or duct were missed. They are counted now, so the clinic
result is 281 clashes before, 99 after, and 89 of 140 places repaired. See `docs/IFC_COMPATIBILITY.md` for all buildings.
