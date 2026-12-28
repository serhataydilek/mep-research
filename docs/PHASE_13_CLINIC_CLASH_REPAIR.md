# Phase 13: pipe clash repair in the Medical-Dental Clinic

A real two-storey clinic with 15,952 modelled parts. The original design has hot water, cold
water, vent and hydronic pipes that cut into footings, ducts, columns and beams. This phase
finds those clashes from the real geometry and repairs them locally, junctions included.

## Result

| | Before | After |
|---|---:|---:|
| Clashes, pipes and valves in scope | 287 | 28 |
| Places with clashes | 112 | 9 |

- **103 of 112 places are repaired.** The other 9 stay as they were, each with a reason in plain words.
- 3 of these 9 cannot be repaired by any route: the pipe is fixed inside a footing, so the design has to change.
- 8 valves moved with their pipe. Each keeps its shape, its branch and the direction it is built in.
- No new pipe or valve cuts into a structural part, duct, device, or pipe that it is not joined to.
- 92 repairs were found with a 25 mm clearance and 11 with 10 mm.
- 25 floor crossings, each at most 0.15 m long, need approval.
- The new pipes total 264 m and have 513 bends, which is a lot for 136 pipes.

| Service | Repaired | Places |
|---|---:|---:|
| Hot water | 44 | 44 |
| Cold water | 34 | 35 |
| Vent | 14 | 19 |
| Hydronic | 11 | 14 |

**How the numbers changed.** Clashes are counted before and after the repair with the same rule each time.

| Version | Clashes before | After | Places repaired | What changed |
|---|---:|---:|---:|---|
| 2026-12-22 | 233 | 72 | 91 of 126 | first version, saw only surfaces that cut each other |
| 2026-12-28, stage 1 | 281 | 99 | 89 of 140 | also finds parts that lie completely inside a footing, column or duct |
| 2026-12-28, stage 2 | 287 | 28 | 103 of 112 | valves can move and are checked too; more ways are searched |

There are fewer places than in stage 1 because clashes that are solved together count as one place.

Two measurements support this. The route check measures the distance from each new centreline to
the building's triangles. Afterwards, every new and leftover pipe is rebuilt as a closed tube and
tested for surface cuts, the same test that found the original clashes.

## How it works

1. A clash is a pipe or fitting surface that cuts the surface of a footing, beam, column, duct or device,
   or that lies completely inside one.
2. The pipe network is walked outward from the clash until each branch can be cut: on a straight
   piece, with free space around it.
3. Everything between the cuts is removed and rebuilt as a small tree. The two largest ends are
   joined first and the others branch off at a right angle.
4. Valves are first treated as fixed. If no way is found, the valve moves with the pipe and is placed on a
   straight piece of the same branch.
5. If that fails, the search is repeated with a coarse grid over a wider area and a fine grid for narrow gaps.
6. Repairs are searched in parallel and accepted one by one, so two repairs never use the same space.
7. At the end everything is measured again. A repair that clashes in this check is withdrawn.

The model's IFC ports say which parts are joined but have no position. Pipe ends are read from the
exact extruded circles, which match the meshes within 0.25 mm.

An earlier version rerouted single pipe runs between junctions. It cleared 12 of 112 runs in a
trial with one setting, mostly because junctions themselves sat inside footings.

## Why 9 places are not repaired

| Reason given by the program | Places | Clashes |
|---|---:|---:|
| The pipe is fixed inside a footing, so no route can clear it. The design has to change. | 3 | 13 |
| A repair close by already changed the same pipe and left no room for a second one. The two have to be solved together by hand. | 2 | 10 |
| The pipe ends at a part that stays, and there is no room to leave it beside a fixture or air grille. | 1 | 1 |
| No way round was found near the pipe that stays clear of a beam. | 1 | 1 |
| The pipe ends at a part that stays, and there is no room to leave it beside a floor slab. | 1 | 1 |
| The fitting is held by a part that stays. | 1 | 2 |

24 of the 28 clashes left involve footings.

## Limits

- **Waste and storm pipes are out of scope.** The source model draws them level, so a local repair
  cannot give them a fall. They have 195 clashes, which are counted but not repaired.
- **Vents are not checked for fall.** A rerouted vent can have a low point.
- The full clearance is not required beside an end that cannot move. The smallest reported gap is 6.1 mm there.
- Bends and tees have no fitting geometry. Insulation, supports, pressure loss and building code are not checked.
- A size change inside a repair moves to its end, because the main line uses its largest pipe size.
- Pipes may run inside stud walls, but not inside concrete walls or floors.
- Duct clashes (728, mostly with beams and joists) are not repaired: the router handles round pipes only.
- 10 pipe ends and fittings inside equipment are counted as connections, not clashes.
- Two valves in a row can change their order.
- Two clashes close together on one pipe are repaired one after the other. The first repair can block the second.

## Other buildings checked

- **DigitalHub:** its 1,707 heating parts have no clash with the 1,309 duct parts and 4 with
  sanitary fixtures. It is already coordinated, so it is a control and not a repair example.
- **Duplex Apartment:** 8 beams, 7 footings and almost no ducts, so it was not used.

## Reproduce

Needs the five `Clinic_*.ifc` files from the revision in [NOTICE.md](../NOTICE.md). Their SHA-256
values are checked. The first run also meshes
the models, which takes about 5 minutes. Later runs take about 3 minutes on 4 cores.

```text
python -m src.building_repair path/to/medical_dental --settings config/buildings/medical_dental.json --output experiments/buildings/medical_dental/results.json
python -m src.building_viewer path/to/medical_dental path/to/three.module.min.js --settings config/buildings/medical_dental.json --results experiments/buildings/medical_dental/results.json
```

The second command writes `viewer/building/medical_dental.html`, a page that works offline. It needs the
three.js 0.160.0 module. The page is not tracked because it is 14 MB.

Evidence: `experiments/buildings/medical_dental/results.json`.
