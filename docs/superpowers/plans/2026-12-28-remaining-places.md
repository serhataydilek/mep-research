# Remaining places: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** no clash place in any building is left without either a repair or a named reason that a person can act on.

**Architecture:** `src/mesh_detours.py` cuts a clashing region out of the pipe network and rebuilds it as a tree. This plan
gives it more freedom: valves move with their pipe, and a repair may start at the face of any fixed part. `src/building_repair.py`
adds what needs knowledge of the building: which parts are valves, what is a connection, and what is a design fault.

**Tech Stack:** Python 3.14, numpy, ifcopenshell 0.8.5, unittest run by pytest.

**Spec:** [PERFECTION_PLAN.md](../../PERFECTION_PLAN.md), stage 2. This replaces the plan of 2026-12-22, which was written for the
clinic alone and only for valves.

## Why 60 places fail

Measured on 2026-12-28 in the clinic (51), Duplex (7) and DigitalHub (2):

| Cause | Places, about | Task |
|---|---:|---|
| A valve holds the fittings beside it, or has no room beside it | 28 | 1, 2 |
| A fitting on any other fixed part counts as fixed, and so do the fittings behind it | 15 | 3 |
| The end lies in a wall or slab that the pipe already runs through | 5 | 4 |
| A connection to equipment, or a fixed end inside a footing | 6 | 5 |
| Search limit reached, or the found route failed the check | 6 | 6 |

## Global Constraints

- No new clash: `new_pipe_clashes` and `new_pipe_to_new_pipe_clashes` stay 0, moved valves included.
- Clearances stay 0.025 m, then 0.010 m. The straight piece at each end stays `2 * (radius + clearance)`.
- Every clash of a repaired place today must still be in a repaired place, or the loss is explained in the report.
- Faucets are also `IfcFlowController` with two ports. They must never move.
- A clinic run stays under 10 minutes on 4 cores. Tests need no IFC file from outside.

## Review Focus

1. A faucet named like a controller must stay in place (Task 1).
2. A valve on a branch must return to that branch, not to the main line (Task 2).
3. A route with no straight piece long enough for the valve is rejected, not squeezed (Task 2).
4. A new pipe that starts at the face of a fixed part leaves it straight, in the direction of that face (Task 3).
5. A pipe may stay in a wall it already ran in, but not run further inside it than before (Task 4).
6. A pipe that passes through equipment still counts as a clash (Task 5).
7. An end beside a footing but not inside it is not a design fault (Task 5).

---

### Task 1: Valves join the repair region

**Files:** `src/mesh_detours.py`, `src/building_repair.py`, `src/ifc_network.py`, `config/service_words.json`; their tests.

**Interfaces:**
- `InlinePart(start: Point, end: Point, radius_m: float, triangles: np.ndarray)`: a valve with the reducers on both sides, as one rigid body
  between two pipe ends. `PipeNetwork.inline: Mapping[str, InlinePart] = {}`.
- `inline_parts(report) -> tuple[dict[str, InlinePart], dict[str, str]]`: the bodies by valve id, and the valve id of every member.

- [x] Failing tests: `test_valve_and_its_reducers_become_one_part`, `test_faucet_is_not_a_valve`, `test_valve_with_a_bend_on_it_stays`,
  `test_region_walks_through_a_valve_but_does_not_cut_it`.
- [x] Implement. A valve is an `IfcValve`, or a controller whose name has a valve word and no faucet word. It has exactly two links, and both
  pipe ends lie on one line with it.
- [x] Commit `Let valves join a repair region`.

### Task 2: Put the valve back on the new route

**Files:** `src/mesh_detours.py`; test `tests/test_mesh_detours.py`.

**Interfaces:** `PlacedPart(part_id: str, start: Point, end: Point, triangles: np.ndarray)`; `Repair.placed_parts`; reasons `NO_ROOM_FOR_VALVE`, `VALVE_SIZE`.

The right pipe: taking the valve out of the old region splits its ends into two groups. The valve may only go on a new piece that splits
the ends into the same groups. Of the free positions the one nearest to its old centre is used.

- [x] Failing tests: `test_valve_moves_with_its_pipe`, `test_valve_returns_to_its_branch`, `test_no_straight_piece_for_the_valve`,
  `test_second_repair_keeps_clear_of_a_placed_valve`.
- [x] Implement. The body is checked with its real shape against everything, walls included.
- [x] Commit `Place moved valves on the rebuilt pipe`.

### Task 3: Start at the face of a fixed part

**Files:** `src/ifc_network.py`, `src/mesh_detours.py`, `src/building_repair.py`; their tests.

**Interfaces:** `joint_face(mesh, other) -> tuple[Point, Point, float] | None` (middle, direction away from `other`, radius);
`PipeNetwork.faces: Mapping[tuple[str, str], Port]`, keyed by (fitting, fixed part).

- [x] Failing tests: `test_joint_face_of_two_fittings`, `test_fitting_on_a_fixed_part_is_rebuilt_from_the_face`, `test_fitting_without_a_clear_face_stays`.
- [x] Implement. A pipe of unknown service takes the service of its neighbours when all known ones are pressure, or all are heating; the report says so.
- [x] Commit `Start repairs at the face of a fixed part`.

### Task 4: Ends inside walls

- [x] Failing tests: `test_pipe_may_stay_in_its_wall`, `test_pipe_may_not_run_further_in_the_wall`.
- [x] Implement in `_rebuild`: a penetrable element that holds an end does not block. The length inside it is measured, listed as a crossing, and may be
  at most 0.25 m longer than before.
- [x] Commit `Let a pipe stay in the wall it runs in`.

### Task 5: Name connections and design faults

**Interfaces:** `Repair.fixed_ends: tuple[Point, ...]`; place field `design_fault: str | None`; summary field `places_with_design_fault`.

- [x] Failing tests: `test_end_inside_a_footing_is_a_design_fault`, `test_end_beside_a_footing_is_not`, `test_part_next_to_a_connection_is_a_connection`,
  `test_pipe_through_equipment_is_a_clash`.
- [x] Implement and commit `Name design faults and connections`.

### Task 6: A last, finer search

- [x] Failing test: `test_fine_search_finds_a_narrow_gap`.
- [x] Implement one extra pass after all windows, for places that failed with a search or check reason: 0.025 m grid, 1,000,000 nodes, 1.0 m margin.
- [x] Commit `Search tight places once more on a finer grid`.

### Task 7: Results for all buildings

- [x] Extend the published-result tests: every place is repaired, has a design fault, or has a reason that the document explains.
- [x] Run all five buildings, compare with today's results, draw moved valves on the page, label design faults "needs a design change".
- [x] Check the pages at 1280 and 390 px, run the full suite, update the documents, commit `Publish results with movable valves`.

## Result (2026-12-28)

| Building | Places repaired before | After | Clashes before and after the repair |
|---|---:|---:|---|
| Medical-Dental Clinic | 89 of 140 | 103 of 112 | 287, 28 |
| Duplex Apartment | 1 of 8 | 2 of 7 | 19, 17 |
| DigitalHub | 0 of 2 | 1 of 2 | 4, 2 |
| BimCraft, Infra-Plumbing | no clashes | no clashes | 0, 0 |

- Every place that is left has a reason in plain words. Three clinic places need a design change.
- No earlier repair was lost. Counts before the repair changed because valves are now checked, and because a
  line that runs through equipment is no longer taken for a connection.
- Still open: two clashes close together on one pipe are not solved together. This blocks two clinic places and
  one Duplex place.
