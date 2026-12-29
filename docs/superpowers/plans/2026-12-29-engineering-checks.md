# Engineering Checks Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** For every building, check the room for insulation, the hangers, the sizes and the free space of each service against values from a settings file that names its source, and let the pipe repair keep room for insulation where there is some.

**Architecture:** A file of rules per country (`config/engineering/<name>.json`) holds every value with its source. `src/engineering.py` reads the rules and runs three independent checks on the building as drawn and as repaired: room (`room_checks.py`), hangers (`hanger_checks.py`), sizes (`size_checks.py`). The pipe repair takes its first free distance from the same rules and falls back to today's distances, so it can only get better.

**Tech Stack:** Python 3.14, NumPy, IfcOpenShell 0.8.5, pytest.

**Spec:** `docs/PERFECTION_PLAN.md`, stage 7: "Insulation, support spacing, sizes and clearance per service, each from a settings file with its source." Finish line: "insulation, supports, sizes and vent low points checked". Done when it works on every test building.

## Facts measured before this plan

- No test building contains a hanger, a pipe clamp or insulation. They cannot be checked as drawn, only planned: is there room, and is there something to hang from.
- Sizes: the clinic and the Duplex store flow, outer and inner diameter, material and fixture units for every pipe, in feet although the files are in millimetres. The outer diameter compared with the shape gives the unit. DigitalHub stores none of them, and names the material in the pipe type.
- Room in the clinic: 47 of 145 m of new hot water pipe have a place with less than 38 mm around them, 25 m less than 25 mm; as drawn it is 354 of 967 m.

## Global Constraints

- A repair may never create a new clash. Clashes after the repair and places repaired must not get worse in any building: clinic pipes 18 left, 104 of 111 places; ducts 77; drains 86; Duplex 11; DigitalHub 2, 1 and 1.
- Every value has a source in the rules file. A value that could not be confirmed is left out, and the check then says "no value" and does not guess.
- What the file does not say (material, flow, temperature) is named as not known. Nothing is assumed without saying so.
- The report always separates what was drawn that way from what a repair made.
- "Not found" never means "approved": the text says that an engineer has to approve the result.
- Plain words in every message. No IFC model files in the repository.

## Rules and their sources

| Rule | `us` | `germany` |
|---|---|---|
| Insulation, hot water | 25 mm, from 1 1/2 inch 38 mm (IECC, 105 to 140 °F) | inner diameter up to 22 mm: 20 mm; up to 35: 30; up to 100: the diameter; above: 100 (GEG Anlage 8) |
| Insulation, heating | 38 mm, from 1 1/2 inch 51 mm (IECC, 141 to 200 °F) | as hot water |
| Insulation, cooling | no value | 9 mm up to 22 mm, 19 mm above (GEG Anlage 8 No. 2) |
| Hangers, pipes | IPC table 308.5: copper tube 1.83 m, from 1 1/2 inch 3.05 m; steel 3.66; PVC and ABS 1.22; PEX up to 1 inch 0.81; CPVC up to 1 inch 0.91; cast iron 1.52 | copper, DIN 1988: 12 and 15 mm 1.25 m; 18: 1.50; 22: 2.00; 28: 2.25; 35: 2.75 |
| Hangers, ducts | 3.05 m (Chicago Building Code; the IMC refers to SMACNA) | no value |
| Drain sizes | IPC table 710.1(2): 1 1/2 inch 3 units, 2: 6, 2 1/2: 12, 3: 20, 4: 160, 6: 620; never smaller downstream (IPC 704.2) | never smaller downstream |
| Water speed | cold 2.4 m/s, hot 1.5 m/s (Copper Development Association) | no value |
| Free space around the insulation | 10 mm, a value of this project | 10 mm |

## Review Focus

- Units: a size property in feet, in millimetres, missing or zero must never give a wrong speed; it gives a value or "not known".
- A pipe that is not insulated, or of unknown service: it gets no insulation problem, and the report says which services were not checked.
- A long pipe that is close to something at one spot only: the length at fault is that spot, not the whole pipe.
- Pipes below the ground slab need no hangers; pipes that lie on a slab or go upright are not hung.
- Two buildings with different rules in one run; a building without a chosen country is told which rules were used.

---

### Task 1: Rules with sources

**Files:** Create `config/engineering/us.json`, `config/engineering/germany.json`, `src/engineering.py`, `tests/test_engineering.py`. Modify `Settings` (`engineering: str = ""`), `config/buildings/*.json`.

**Produces:** `load_rules(name: str) -> Rules`; `Rules.insulation(use, outer_m, inner_m) -> Value | None`, `Rules.hanger(material, outer_m) -> Value | None`, `Rules.drain_units(inner_m)`, `Rules.speed(use)`, `Value(value: float, source: str)`; `use_of(report, name) -> "cold water" | "hot water" | "heating" | "cooling" | "drain" | "vent" | "air" | "unknown"`.

- [ ] Tests first: every number has a source; each row of the table above at its limits; unknown country, unknown field and rows out of order are refused with a plain message; use from English and German names.
- [ ] Implement, commit.

### Task 2: What the file says about a pipe

**Files:** Modify the reading of a file (`src/ifc_network.py`, `src/building_repair.py`: `Report.data: dict[str, PipeData]`), tests.

**Produces:** `PipeData(material: str, outer_m, inner_m, flow_m3s, fixture_units)`, each `None` if not stored, not positive or not believable.

- [ ] Tests first: feet and millimetres by the outer diameter; missing or zero values; material from the property, the material, or the type name in English and German; a size that fits no unit gives nothing.
- [ ] Implement, look at all five buildings, commit.

### Task 3: Sizes

**Files:** Create `src/size_checks.py`, tests. **Produces:** `check_sizes(report, rules, places) -> list[Issue]` with codes `TOO_FAST`, `TOO_MANY_UNITS`, `SMALLER_DOWNSTREAM`, `REPAIR_CHANGED_SIZE`; `Issue(check, code, part_id, value, limit, source, position_m, by_repair)`.

- [ ] Tests first for each code, just inside and just outside the limit, and for flow that is not known.
- [ ] Implement, commit.

### Task 4: Room for insulation

**Files:** Create `src/room_checks.py`, tests. **Produces:** `check_room(report, rules) -> Room(checked_m, short_m, issues)`: for every straight pipe with insulation the stretches where insulation and free space do not fit beside other parts. Parts it is joined to and walls or slabs it crosses do not count; two insulated pipes need both thicknesses.

- [ ] Tests first: beside a beam at the exact limit; two insulated pipes; one near spot of a long pipe; a wall crossing; the joined fitting; new pieces of a repair.
- [ ] Implement, measure as drawn against repaired, commit.

### Task 5: Hangers

**Files:** Create `src/hanger_checks.py`, tests. **Produces:** `check_hangers(report, rules) -> Hangers(planned, runs, issues)`: places for hangers along every level or sloped run at most the allowed distance apart, and for each the part above that can carry it within 2 m. Codes `NOTHING_ABOVE`, `BLOCKED_ABOVE`.

- [ ] Tests first: number and distance over one long pipe and over a run of short pieces; slab and beam above; a duct in between moves the hanger along the pipe within the allowed distance; upright pipe; pipe in the ground; unknown material uses the shortest distance and says so.
- [ ] Implement, commit.

### Task 6: Repairs that keep room for insulation

**Files:** Modify `src/mesh_detours.py` / `repair_building`, tests.

The free distances that are tried start with insulation plus free space for the use of the pipe, then today's 25 and 10 mm.

- [ ] Tests first: route with room keeps the larger distance; tight place is still repaired; a pipe without insulation gives the route of today.
- [ ] Run the clinic: no constraint above gets worse, less new pipe is short of room. If it does get worse, keep today's distances and say so. Commit.

### Task 7: Results for all buildings

**Files:** `src/building_repair.py` (`results["engineering"]`), `src/building_viewer.py`, `viewer/building/template.html`, `src/compatibility_table.py`, `docs/IFC_COMPATIBILITY.md`, `docs/PERFECTION_PLAN.md`, `README.md`, `experiments/buildings/*`.

- [ ] Tests first: summary equals its list; every issue has a sentence, a value, a limit and a source; the page shows the checks; vent low points are part of them.
- [ ] Repair, export and read back all five buildings, web-ifc without differences, whole suite, commit, push.
- [ ] Independent review, one pass of fixes, results again if they change.
