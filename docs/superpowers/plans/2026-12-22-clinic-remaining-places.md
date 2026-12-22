# Clinic remaining places: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** leave no clinic place without either a repair or a named design fault.

**Architecture:** `src/mesh_detours.py` repairs a pipe network by cutting out the clashing region and
rebuilding it as a tree. This plan lets inline valves be part of that region and puts them back on
the new pipes. `src/clinic_coordination.py` gains the rules that need IFC knowledge: what is a valve,
what is a connection, and what is a design fault.

**Tech Stack:** Python 3.14, numpy, ifcopenshell 0.8.5, unittest run by pytest.

**Spec:** [PERFECTION_PLAN.md](../../PERFECTION_PLAN.md), stage 2. Current results:
[PHASE_13_CLINIC_CLASH_REPAIR.md](../../PHASE_13_CLINIC_CLASH_REPAIR.md).

**Run this after** [any IFC building](2026-12-22-any-ifc-building.md). That plan moves the functions of
`src/clinic_coordination.py` to `src/building_repair.py` and `src/ifc_network.py`; use the new files then.
The rules below apply to every building. The clinic is where the failures were measured.

## Why the 35 places fail

Measured on `experiments/medical_dental_v1/coordination_results.json`:

| Cause | Places |
|---|---:|
| Clashing fitting sits on a ball valve | 6 |
| Region ends at a ball valve with no room beside it, in part with other causes | about 6 |
| A fixed end lies inside or against a footing | about 10 |
| Fixed end lies inside the chiller: a connection, not a clash | 2 |
| Search limit reached, or found route failed the check | 5 |
| Other | 6 |

## Global Constraints

- No new clash: `new_pipe_clashes` and `new_pipe_to_new_pipe_clashes` stay 0.
- None of the 91 places repaired today may become unrepaired.
- Clearances stay 0.025 m, then 0.010 m. The straight piece at each end stays `2 * (radius + clearance)`.
- Faucets are also `IfcFlowController` with two ports. They must never move.
- A clinic run stays under 10 minutes on 4 cores. Tests need no IFC file.

## Review Focus

1. A faucet named like a controller must stay in place (Task 1).
2. A valve on a branch must return to that branch, not to the main line (Task 2).
3. A new route with no straight piece long enough for the valve must be rejected, not squeezed (Task 2).
4. A pipe that ends beside a footing but not inside it is not a design fault (Task 3).
5. A pipe that passes through the chiller must still count as a clash (Task 3).

---

### Task 1: Valves become movable parts

**Files:** modify `src/mesh_detours.py`, `src/clinic_coordination.py`; test both matching test files.

**Interfaces:**
- Produces: `InlinePart(start: Point, end: Point, radius_m: float)`, a frozen dataclass;
  `PipeNetwork.inline: Mapping[str, InlinePart] = {}` as a new last field;
  `movable_network(kinds, links, axes, centres, services, inline={})`, where `inline` maps valve ids to `InlinePart`;
  `inline_valves(model, meshes, links, axes) -> dict[str, InlinePart]`.

- [ ] **Step 1: Write the failing tests**
  - `test_valve_between_fittings_may_move`: links `hot - f1 - valve - f2 - hot2`, valve in `inline`.
    Assert `valve` is in `network.inline`, `f1` and `f2` are in `network.fittings`, and `stuck` is empty.
  - `test_faucet_stays`: same links, `inline={}`. Assert `stuck == {"f1", "f2"}`.
  - `test_valve_blocks_a_cut_but_not_the_walk` in `test_mesh_detours.py`: a valve 0.2 m long between two
    pipes, 0.3 m from the clash, window 0.4 m. Assert the region's `removed` contains the valve and both pipes.
- [ ] **Step 2: Run them.** `pytest tests/test_clinic_coordination.py tests/test_mesh_detours.py -q`. Expected: 3 failures.
- [ ] **Step 3: Implement.** `_Graph` adds an inline part as one edge between two nodes, `start` and `end`.
  `_regions` never cuts on it. `inline_valves` accepts an `IfcFlowController` with exactly two links and
  "Valve" in its name. Its axis is the longest side of its bounding box, its ends are the two faces on that
  axis, and its radius is half the larger of the other two sides.
- [ ] **Step 4: Run the tests.** Expected: pass.
- [ ] **Step 5: Commit** `Let inline valves join a repair region`.

### Task 2: Put the valve back on the new route

**Files:** modify `src/mesh_detours.py`; test `tests/test_mesh_detours.py`.

**Interfaces:**
- Consumes: `InlinePart`, `PipeNetwork.inline`.
- Produces: `PlacedPart(part_id: str, start: Point, end: Point, radius_m: float)`;
  `Repair.placed_parts: tuple[PlacedPart, ...] = ()`; new failure reason `NO_ROOM_FOR_VALVE`.

The right pipe: removing the valve from the old region splits its ends into two groups. The valve may
only go on a new pipe piece that splits the ends into the same two groups. If several pieces fit, use
the one nearest to the valve's old centre. The straight piece must be at least
`valve length + 4 * pipe radius` long, and the valve goes to its middle or as near its old place as that allows.

- [ ] **Step 1: Write the failing tests**
  - `test_valve_moves_with_its_pipe`: the valve sits inside a footing. Assert `CLEARED`, one placed part of the
    same length, both its ends on the new centreline (within 1 mm), and no contact between its tube and the footing.
  - `test_valve_returns_to_its_branch`: a tee with the valve on the 0.03 m branch. Assert the valve lies on the branch pipe.
  - `test_no_straight_piece_for_the_valve`: a valve 3 m long in a 1 m space. Assert `NOT_CLEARED` with `NO_ROOM_FOR_VALVE`.
  - `test_second_repair_keeps_clear_of_a_placed_valve`: two parallel pipes, the first with a valve.
    Assert no contact between the second route and the placed valve.
- [ ] **Step 2: Run them.** Expected: 4 failures.
- [ ] **Step 3: Implement** `_place_valves(region, tree, obstacles, clearance) -> tuple[PlacedPart, ...] | None`, called at the end
  of `_rebuild`. The valve body is checked as a tube with the repair's clearance. Accepted valves are added to `added`
  and to the `_conflicts` check.
- [ ] **Step 4: Run the tests.** Expected: pass, including the existing `test_valve_is_kept_in_place`, where the valve is not in `inline`.
- [ ] **Step 5: Commit** `Place moved valves on the rebuilt pipe`.

### Task 3: Name design faults and connections

**Files:** modify `src/clinic_coordination.py`; test `tests/test_clinic_coordination.py`.

**Interfaces:**
- Produces: `design_fault(repair: Repair, fixed_ends: Sequence[Point], elements: Mapping[str, Element]) -> str | None`,
  which returns for example `"FIXED_END_INSIDE_FOOTING"`; `connected_equipment(connections: set[tuple[str, str]], original: Collection[tuple[str, str]], links) -> set[tuple[str, str]]`;
  `Repair.fixed_ends: tuple[Point, ...] = ()`; place field `design_fault`; summary field `places_with_design_fault`.

- [ ] **Step 1: Write the failing tests**
  - `test_end_inside_a_footing_is_a_design_fault` and `test_end_beside_a_footing_is_not` (10 mm away): the first
    returns `"FIXED_END_INSIDE_FOOTING"`, the second `None`.
  - `test_part_next_to_a_connection_is_a_connection`: pipe `a` ends in the chiller, its elbow `b` also cuts the chiller.
    Assert both pairs are returned. A pipe `c` two links away is not returned.
- [ ] **Step 2: Run them.** Expected: 3 failures.
- [ ] **Step 3: Implement.** Only fixed ends of the failed region are tested, with `inside_mesh`, against hard structure and ducts.
- [ ] **Step 4: Run the tests.** Expected: pass.
- [ ] **Step 5: Commit** `Report design faults separately from failed repairs`.

### Task 4: A last, finer search

**Files:** modify `src/mesh_detours.py`; test `tests/test_mesh_detours.py`.

**Interfaces:**
- Produces: `RepairPolicy.last_grid_step_m: float = 0.025`, `RepairPolicy.last_maximum_nodes: int = 1_000_000`.

- [ ] **Step 1: Write the failing test** `test_fine_search_finds_a_narrow_gap`: a wall with one slot. Choose the slot width so that the
  0.05 m grid returns `NO_PATH_IN_REGION` and a 0.025 m grid finds a route; assert both outcomes with
  `last_maximum_nodes=0` (no last search) and the default.
- [ ] **Step 2: Run it.** Expected: failure on the second assertion.
- [ ] **Step 3: Implement** one extra pass after all windows, with the 1.0 m window, 1.0 m margin and 0.010 m clearance. It runs
  only for clashes whose last reason contains `CLASH`, `CLEARANCE`, `SEARCH_LIMIT` or `NO_PATH_IN_REGION`.
- [ ] **Step 4: Run the test.** Expected: pass.
- [ ] **Step 5: Commit** `Search tight places once more on a finer grid`.

### Task 5: New clinic results and page

**Files:** modify `src/clinic_coordination.py`, `src/clinic_viewer.py`, `viewer/clinic/template.html`, `tests/test_clinic_coordination.py`,
`docs/PHASE_13_CLINIC_CLASH_REPAIR.md`, `docs/PERFECTION_PLAN.md`, `README.md`; regenerate `experiments/medical_dental_v1/coordination_results.json`.

- [ ] **Step 1: Extend the published-result test.** Every place is `CLEARED`, or has a `design_fault`, or is listed in the document
  with its own explanation. Every `placed_parts` entry has the same length as the original valve. Run it: it fails on the old file.
- [ ] **Step 2: Run the clinic** and compare with the old file. Every part in today's repaired `clashing_ids` must still be in a repaired place.
- [ ] **Step 3: Update the page.** Draw moved valves, and label design faults "needs a design change" instead of "not repaired".
- [ ] **Step 4: Check the page** in Chromium at 1280 and 390 px wide: no console errors, no sideways scrolling, one moved valve visible before and after.
- [ ] **Step 5: Run the full test suite,** update the numbers in the documents, and commit `Publish clinic results with movable valves`.
