# IFC Output Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Write the repaired building as IFC files that a normal IFC program opens, and prove by reading them back that they hold the reported result.

**Architecture:** `src/ifc_export.py` takes the original folder and `results.json`, so a result can be exported later without a new repair run. It opens each file that has repaired parts, takes out the removed parts, and adds the new pipes, fittings and connections in the schema of that file. All other files are copied unchanged. `src/ifc_readback.py` then reads the written folder like any other building and compares it with the original and the result. A small Node script reads the files with web-ifc, which shares no code with IfcOpenShell.

**Tech Stack:** Python, ifcopenshell 0.8.5, numpy, pytest; web-ifc 0.0.81 (npm, MPL-2.0) for the check in a second program only.

**Spec:** `docs/PERFECTION_PLAN.md`, stage 4: "Write the repaired model in its own schema. Done when a separate check reads it back with the same clash count and no broken connection, and it opens in a second IFC program."

## Global Constraints

- The original files are never changed; the output folder must not be the input folder.
- Every file keeps its schema (IFC2X3 or IFC4), its units, its name, and all parts that the repair did not touch.
- New parts have the class, type, storey, system and owner history of the removed part they replace.
- Results are in metres and world coordinates; files are in their own unit, below their own placements.
- The same input gives the same GlobalIds.
- No IFC model file is committed. web-ifc is not added to `requirements.txt` and is not needed to export.

## Facts from the test buildings

| | Clinic | Duplex | DigitalHub |
|---|---|---|---|
| File with repairs | Clinic_Plumbing, IFC2X3 | Duplex_MEP, IFC2X3 | FM_HZG, IFC4 |
| Parts taken out | 595 | 105 | 23 |
| Valves moved | 8 | 0 | 0 |
| Ports | `IfcRelConnectsPortToElement` | none, links come from positions | `IfcRelNests` |
| Systems | in properties | in properties | `IfcRelAssignsToGroup` |

## Decisions

1. **Pipes** are extruded circles. **Elbows** are circles turned along an arc. **Tees** are two extruded circles and **reducers** one, with the body radius that was checked. The arc differs by a few millimetres from the curve of the search, so the read-back check decides.
2. **Pieces that stay** of a cut pipe: the longest keeps the GlobalId of that pipe with its new length. Lists that refer to the pipe then stay valid. All other new parts get a GlobalId from a hash of building, place and number.
3. **Valves** keep their entity, GlobalId and shape. Only the placement changes, for the valve and its reducers.
4. **Properties**: only those that stay true are copied: system name, type, classification and abbreviation, schedule, size, inner and outer diameter, phase, level, reference. Lengths, offsets and marks are not copied. Every new part gets a property set `MEP_Repair` with place number, replaced GlobalIds, and whether the size was guessed.
5. **Fitting types** of the building carry their own shape, so new fittings get a new type without a shape, one per kind and size.
6. **Ports** are written only where the removed parts had ports, in the way of that file.

## Review Focus

- A part whose GlobalId is used twice in the file (the reader calls it `GUID#number`): the right one is taken out.
- A storey that is moved and turned, in a file in millimetres or feet: new pipes are at the right place.
- An output folder that already holds files, or is the input folder: a plain message, and nothing is overwritten.
- Results that belong to other files than those in the folder: refused with a message, by checksum.
- Parts that hang on a removed pipe, such as insulation (`IfcCovering`) or an opening: they are named in a warning and do not point to nothing.

---

### Task 1: Pieces of a repaired place

**Files:** Create `src/ifc_export.py`; Test `tests/test_ifc_export.py`

**Interfaces:**
- Produces: `Piece(kind: Literal["pipe", "elbow", "tee", "reducer"], ends: tuple[Point, ...], centre: Point, radius_m: float, body_radius_m: float, kept: bool, guessed: bool)`; `pieces(place: Mapping[str, Any]) -> list[Piece]`; `joints(items: Sequence[Piece], tolerance_m: float = 0.002) -> list[tuple[tuple[int, int], tuple[int, int]]]` with (piece, end) pairs.

- [ ] **Step 1: Write the failing tests** `test_straight_pieces_stop_at_the_fittings` (a U-shaped line with two elbows of takeoff 0.1 gives three pipes of 0.9, 0.8 and 0.9 m), `test_tee_cuts_the_run_in_two` (3 pipes meet the 3 ends of the tee), `test_every_inner_end_is_joined_once` (all ends except the open ones are in exactly one joint).
- [ ] **Step 2: Run** `pytest tests/test_ifc_export.py -q`. Expected: FAIL, no module `src.ifc_export`.
- [ ] **Step 3: Implement.** On each straight leg of a new pipe, the stretches covered by fittings are taken out; what is left and longer than 0.1 mm is a pipe. Kept pipes are added with `kept=True`.
- [ ] **Step 4: Run again.** Expected: PASS.
- [ ] **Step 5: Check on the published results:** for all places of the five buildings, the pieces' joints leave open only the ends of the replaced part. Commit.

### Task 2: Write one file

**Files:** Modify `src/ifc_export.py`; Test `tests/test_ifc_export.py`

**Interfaces:**
- Consumes: `pieces`, `joints`.
- Produces: `write_file(model: ifcopenshell.file, places: Sequence[Mapping[str, Any]], building: str) -> list[Finding]`, which changes `model`; `find_part(model, part_id: str) -> entity` for ids with and without `#number`.

- [ ] **Step 1: Write the failing tests**, each for IFC2X3 and IFC4 where it matters: `test_new_pipe_is_where_the_result_says` (storey moved by (10, 5, 3) m and turned by 30 degrees, unit millimetre; read back with the geometry engine, bounds within 1 mm), `test_elbow_and_tee_have_the_checked_width`, `test_new_part_keeps_type_storey_and_system`, `test_longest_kept_piece_keeps_its_global_id`, `test_valve_moves_and_keeps_its_shape`, `test_ports_join_new_and_old_parts`, `test_file_without_ports_gets_none`, `test_lengths_are_not_copied`, `test_part_with_a_repeated_global_id_is_the_right_one`, `test_insulation_of_a_removed_pipe_is_reported`, `test_same_input_gives_the_same_ids`, `test_written_file_is_valid` (`ifcopenshell.validate` finds nothing that the original does not have).
- [ ] **Step 2: Run.** Expected: FAIL, `write_file` is missing.
- [ ] **Step 3: Implement.** The part that a new piece replaces is the removed segment of the same radius nearest to it. An outside port that was joined to a removed port is joined to the new end at the same place.
- [ ] **Step 4: Run again.** Expected: PASS. Commit.

### Task 3: Export a building

**Files:** Modify `src/ifc_export.py`; Test `tests/test_ifc_export.py`

**Interfaces:**
- Consumes: `write_file`.
- Produces: `export_building(folder: Path, results: Mapping[str, Any], output: Path) -> list[Finding]`; command `python -m src.ifc_export <folder> [--settings] [--results] [--output]`, by default to `out/buildings/<name>/ifc/`.

- [ ] **Step 1: Write the failing tests** `test_untouched_files_are_copied_byte_for_byte`, `test_other_files_than_those_of_the_result_are_refused`, `test_output_folder_must_be_new_or_empty`, `test_original_files_do_not_change`.
- [ ] **Step 2: Run.** Expected: FAIL, `export_building` is missing.
- [ ] **Step 3: Implement**, then run again. Expected: PASS. Commit.

### Task 4: Read the files back

**Files:** Create `src/ifc_readback.py`; Modify `src/ifc_export.py` (the command runs the check at the end and returns 1 when it fails); Test `tests/test_ifc_readback.py`

**Interfaces:**
- Consumes: `load_building`, `find_clashes`, `Report.links`.
- Produces: `Readback(clashes: int, expected_clashes: int, broken: tuple[str, ...], open_ends: tuple[str, ...], changed: tuple[str, ...])` with `ok: bool`; `read_back(original: Report, results: Mapping[str, Any], written: Report) -> Readback`.

- `broken`: parts that were joined through the removed parts of a place and are no longer joined through the new ones.
- `open_ends`: new parts with an end that joins nothing, where the original had no open end.
- `changed`: parts outside the repair that are missing or have moved by more than 1 mm.

- [ ] **Step 1: Write the failing tests** `test_exported_repair_passes`, and one for each fault, made by hand in the written file: `test_missing_elbow_is_found`, `test_pipe_that_ends_short_is_found`, `test_new_clash_is_found`, `test_moved_neighbour_is_found`.
- [ ] **Step 2: Run.** Expected: FAIL, no module `src.ifc_readback`.
- [ ] **Step 3: Implement**, then run again. Expected: PASS. Commit.
- [ ] **Step 4: Export and read back all five buildings.** Expected: clashes 20, 12, 2, 0 and 0; `broken`, `open_ends` and `changed` empty.

### Task 5: Open it in a second program

**Files:** Create `scripts/second_reader.mjs`; Modify `src/ifc_readback.py` (`second_reader(folder, results, report) -> list[str]`); Test `tests/test_ifc_readback.py`

- [ ] **Step 1: Write the failing test** `test_box_that_differs_is_reported` with a saved answer of the script, so that the test needs no Node.
- [ ] **Step 2: Implement.** The script prints a box in metres for every part of a file. Every new part must exist, with a box within 5 mm of the box that IfcOpenShell gives.
- [ ] **Step 3: Run it on the clinic, Duplex and DigitalHub.** Expected: no difference.
- [ ] **Step 4: Commit.**

### Task 6: Results, documents, review

- [ ] Add a column "Written as IFC and read back" to the compatibility table, from `experiments/buildings/*/readback.json`.
- [ ] Update `README.md` (how to export), `docs/PHASE_13_CLINIC_CLASH_REPAIR.md`, `docs/PERFECTION_PLAN.md`.
- [ ] Whole test suite green; then one independent review of the branch, one fix pass, and ask the owner before merging.

## Not in this stage

Product shapes of a manufacturer, new insulation, and changes to walls or floors for the crossings. The crossings stay listed in the results for approval.
