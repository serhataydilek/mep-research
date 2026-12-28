# Real Fittings and Fewer Bends Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every new route has elbows, tees and reducers of real size that pass the clash check, and about half as many bends as today.

**Architecture:** Fitting sizes are read from the building's own fittings, so no standard has to be guessed. Routes keep enough straight pipe between two fittings. Simple shapes with few bends are tried before the grid search, and each end of a repair may move on to the next corner of its pipe, so that a whole run shifts instead of jumping around the obstacle.

**Tech Stack:** Python 3.14, NumPy, IfcOpenShell 0.8.5, pytest, three.js 0.160.0 for the page.

**Spec:** [PERFECTION_PLAN.md](../../PERFECTION_PLAN.md), stage 3

## What was measured (clinic, 94 repairs of a trial run)

| Question | Result |
|---|---|
| Elbow size | the same for one diameter in one building: clinic 13 mm pipe 14.3 mm, 114 mm pipe 58.7 mm from corner to pipe end; DigitalHub 15 mm pipe 51 mm |
| Published bends | 513 listed on 264 m; 35 of these points lie on a straight line and are no bends |
| Usual repair | 4 bends: out, along, back, in |
| Whole run shifted, both ends | possible in 10 repairs, because most runs have a tee close by |
| Each end decided alone | solved 27 repairs with two ends; their extra bends fell from 75 to 20 |

## Global Constraints

- A repair may never create a new clash. The final measurement includes every fitting body.
- Clearances stay 0.025 m, then 0.010 m.
- Sizes come from the building. A size the building lacks is derived from its nearest sizes and marked as derived.
- An earlier repair that no real fitting fits into is reported as not repaired, with the reason `NO_ROOM_FOR_FITTING`.
- Same input, same result, with any number of processes.
- Target: at most 256 bends in the clinic (half of 513) and 103 places repaired. A missed target is reported, not hidden.

## Review Focus

1. An elbow turned by less than 90° at a sloping pipe: it needs no more room than a 90° elbow of its size. (Task 2)
2. A building without any elbow or tee: sizes fall back to a fixed ratio and say so. (Task 1)
3. A shifted run with a valve, a tee or a second clash on it: such an end is not shifted. (Task 5)
4. A shift that saves bends but cuts another repair or leaves the ground: rejected, and the local repair is kept. (Task 5)
5. A branch that leaves the main line close to a corner: tee and elbow must not overlap. (Task 2)

---

### Task 1: Read fitting sizes from the building

**Files:** Create `src/pipe_fittings.py`; Test `tests/test_pipe_fittings.py`

**Interfaces:**
- Consumes: `Report.elements`, `.services`, `.straights`, `.links`
- Produces: `Size(takeoff_m: float, body_radius_m: float, derived: bool)`; `FittingSizes.elbow(radius_m) -> Size`, `.tee(run_radius_m, branch_radius_m) -> tuple[float, float, float]` (run takeoff, branch takeoff, body radius), `.reducer(one_m, two_m) -> float` (length); `read_sizes(report, file) -> FittingSizes`, one per file

- [ ] Tests: elbow takeoff is the distance from the crossing of both pipe axes to the pipe end, median per diameter (three elbows of 20, 20 and 35 mm give 20 mm); only turns of 85° to 95° count; a diameter between two known ones is interpolated and `derived`; outside the known range the takeoff-to-diameter ratio of the nearest size is kept; without any elbow the takeoff is 1.5 x diameter and the body radius 1.2 x radius; a tee of unknown size uses the elbow takeoff of the larger pipe.
- [ ] Run them (fail), implement, run them (pass), commit `Read fitting sizes from the building`.

### Task 2: Put fittings on a route

**Files:** Modify `src/pipe_fittings.py`; Test `tests/test_pipe_fittings.py`

**Interfaces:**
- Produces: `Fitting(kind: "elbow" | "tee" | "reducer", centre: Point, ends: tuple[Point, ...], radius_m: float, triangles: np.ndarray)`; `fit(tree: Sequence[PipeLine], ends: Sequence[tuple[Point, float]], sizes: FittingSizes) -> tuple[list[tuple[Point, Point, float]], list[Fitting]] | None` (straight pipes, fittings; `None` when two fittings overlap); `minimum_leg(radius_m, sizes) -> float` = twice the elbow takeoff

- [ ] Tests: an L route of two 1 m legs gives two pipes, each shorter by the takeoff, and one elbow that touches both; a 60 mm leg between two elbows of 40 mm gives `None`; a turn of 45° uses the 90° takeoff; a turn of more than 95° gives `None`; a branch gives one tee that cuts the main line into two pipes; a tee nearer to a corner than both takeoffs gives `None`; an end of another diameter gets a reducer; no point on a straight line becomes an elbow; every body is closed.
- [ ] Run them (fail), implement, run them (pass), commit `Put elbows, tees and reducers on a route`.

### Task 3: Search routes that leave room for fittings

**Files:** Modify `src/mesh_routing.py`, `src/mesh_detours.py`; Test `tests/test_mesh_routing.py`, `tests/test_mesh_detours.py`

**Interfaces:**
- Consumes: Task 1 and 2
- Produces: `RouteRequest.minimum_leg_m: float = 0.0`; `PipeNetwork.sizes: Mapping[str, FittingSizes]` by part; `Repair.fittings: tuple[Fitting, ...]`, `Repair.straights`; reason `NO_ROOM_FOR_FITTING`

- [ ] Tests: with `minimum_leg_m=0.3` no inner leg is shorter and a route is still found around the test beam; with 0.0 every existing route is unchanged; stubs are at least one takeoff long; a branch keeps tee takeoff plus elbow takeoff from the corners; a moved valve does not overlap an elbow; a fitting body closer to an obstacle than the clearance rejects the route, and a second search with the body radius finds a wider one.
- [ ] Run them (fail), implement: the run length since the last turn is part of the search state. Run them (pass), commit `Leave room for fittings in every route`.

### Task 4: Try shapes with few bends first

**Files:** Create `src/simple_routes.py`; Test `tests/test_simple_routes.py`

**Interfaces:**
- Produces: `simple_routes(start: Port, goal: Port, stub_m: float, leg_m: float, reach_m: float, step_m: float = 0.05) -> Iterator[tuple[Point, ...]]`, fewest bends first, then shortest; at most 4 bends

- [ ] Tests: opposite ports on one line give the straight pipe first, then routes with 4 bends; ports at a right angle give 1 bend first; parallel ports facing the same side give 2 bends; no route turns back on itself or has a leg under `leg_m`; `_connect` returns a valid simple route before it starts the grid search and never one with more bends than the grid finds in the test cases.
- [ ] Run them (fail), implement, run them (pass), commit `Try simple shapes before the grid search`.

### Task 5: Shift a run up to its next corner

**Files:** Modify `src/mesh_detours.py`; Test `tests/test_mesh_detours.py`

**Interfaces:**
- Produces: `_shifted(graph, end: _End, clearance) -> _End | None` with the parts it removes; `_rebuild` tries every choice of shifted ends of a region and keeps the one with the fewest added bends (new elbows minus removed elbows), then the shortest

- [ ] Tests: a pipe between two corners that hits a beam shifts as a whole and gets no extra bend; with a tee on one side only the other end shifts, 2 extra bends; a valve, a fixed part, a second clash or another repair on the way stops the shift; a shift that would clash keeps the local repair; removed parts of a shift are not used by a second repair.
- [ ] Run them (fail), implement, run them (pass), commit `Shift whole runs instead of jumping around obstacles`.

### Task 6: Results, page and documents

**Files:** Modify `src/building_repair.py`, `src/building_viewer.py`, `viewer/building/template.html`, tests, documents, `experiments/buildings/*/results.json`

- [ ] Tests: the final measurement counts a fitting that cuts something; every published bend has an elbow and every branch a tee; no published fitting clashes; summary has `bends`, `bends_removed`, `fittings`, `fittings_with_derived_size`.
- [ ] Run all five buildings, compare with stage 2, show fittings on the page, check it at 1280 and 390 px.
- [ ] Update the documents, run the full suite, commit `Publish results with real fittings`, then one independent review of the whole branch and one round of fixes.
