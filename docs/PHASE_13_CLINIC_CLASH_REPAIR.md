# Phase 13: pipe clash repair in the Medical-Dental Clinic

A real two-storey clinic with 15,952 modelled parts. The original design has hot water, cold
water, vent and hydronic pipes that cut into footings, ducts, columns and beams. This phase
finds those clashes from the real geometry and repairs them locally, junctions included.

## Result

| | Before | After |
|---|---:|---:|
| Clashes, pipes and valves in scope | 287 | 20 |
| Places with clashes | 111 | 7 |

- **104 of 111 places are repaired.** The other 7 stay as they were, each with a reason in plain words.
- 3 of these 7 cannot be repaired by any route: the pipe is fixed inside a footing, so the design has to change.
- 8 valves moved with their pipe. Each keeps its shape, its branch and the direction it is built in.
- The new pipes have 412 elbows, 36 tees and 11 reducers. Their length and body are read from the clinic's own
  fittings; 35 have a size that the clinic does not contain, so it is derived from similar ones.
- No new pipe, fitting or valve cuts into a structural part, duct, device, or pipe that it is not joined to.
- 92 repairs were found with a 25 mm clearance and 12 with 10 mm.
- 45 crossings of floors and ceilings, each at most 0.15 m long, need approval (stage 2: 25).
- **The repairs add 249 bends**, 35 % fewer than the 382 of stage 2, although more places are repaired. The goal was half
  (191) and is not reached. The price is longer new pipe: 384 m instead of 264 m, because a whole run is moved instead of jumping around the obstacle, and more floors and ceilings are crossed.

| Service | Repaired | Places |
|---|---:|---:|
| Hot water | 43 | 43 |
| Cold water | 35 | 35 |
| Vent | 14 | 19 |
| Hydronic | 12 | 14 |

**How the numbers changed.** Clashes are counted before and after the repair with the same rule each time.

| Version | Clashes before | After | Places repaired | What changed |
|---|---:|---:|---:|---|
| 2026-12-22 | 233 | 72 | 91 of 126 | first version, saw only surfaces that cut each other |
| 2026-12-28, stage 1 | 281 | 99 | 89 of 140 | also finds parts that lie completely inside a footing, column or duct |
| 2026-12-28, stage 2 | 287 | 28 | 103 of 112 | valves can move and are checked too; more ways are searched |
| 2026-12-28, stage 3 | 287 | 20 | 104 of 111 | elbows, tees and reducers have their real size; pipe runs are moved to save bends |

There are fewer places than in earlier stages because clashes that are solved together count as one place.

Two measurements support this. The route check measures the distance from each new centreline to
the building's triangles. Afterwards, every new and leftover pipe and every new fitting is rebuilt as a closed body and
tested for surface cuts, the same test that found the original clashes.

## How it works

1. A clash is a pipe or fitting surface that cuts the surface of a footing, beam, column, duct or device,
   or that lies completely inside one.
2. The pipe network is walked outward from the clash until each branch can be cut: on a straight
   piece, with free space around it.
3. Everything between the cuts is removed and rebuilt as a small tree. The two largest ends are
   joined first and the others branch off at a right angle. Every corner and branch gets a fitting of real size.
4. To save bends, the cut may move on past the next corners of the same run, so that the run is laid beside the
   obstacle. Repairs that add at most two bends are accepted first, before others can take their space.
5. Valves are first treated as fixed. If no way is found, the valve moves with the pipe and is placed on a
   straight piece of the same branch.
6. If that fails, the search is repeated with a coarse grid over a wider area and a fine grid for narrow gaps.
7. Repairs are searched in parallel and accepted one by one, so two repairs never use the same space.
8. If a repair took the pipe that another place needs, it is taken back and both are solved in another order. This stays only if fewer parts clash.
9. At the end everything is measured again. A repair that clashes in this check is withdrawn.

The model's IFC ports say which parts are joined but have no position. Pipe ends are read from the
exact extruded circles, which match the meshes within 0.25 mm.

An earlier version rerouted single pipe runs between junctions. It cleared 12 of 112 runs in a
trial with one setting, mostly because junctions themselves sat inside footings.

## Why 7 places are not repaired

| Reason given by the program | Places | Clashes |
|---|---:|---:|
| The pipe is fixed inside a footing, so no route can clear it. The design has to change. | 3 | 13 |
| No way round was found near the pipe that stays clear of a beam. | 1 | 1 |
| The pipe ends at a part that stays, and there is no room to leave it beside a floor slab. | 1 | 1 |
| The fitting is held by a part that stays. | 1 | 2 |
| A repair close by already changed the same pipe and left no room for a second one. The two have to be solved together by hand. | 1 | 3 |

17 of the 20 clashes left involve footings.

## Limits

- **Waste and storm pipes are out of scope.** The source model draws them level, so a local repair
  cannot give them a fall. They have 195 clashes, which are counted but not repaired.
- **Vents are not checked for fall.** A rerouted vent can have a low point.
- The full clearance is not required beside an end that cannot move. The smallest reported gap is 1.1 mm there, to a fitting of the same pipe line.
- A fitting is a simple body with the length and width of the building's own fittings, not a product shape. Insulation, supports, pressure loss and building code are not checked.
- A size change inside a repair moves to its end, because the main line uses its largest pipe size.
- Pipes may run inside stud walls, but not inside concrete walls or floors.
- Duct clashes (728, mostly with beams and joists) are not repaired: the router handles round pipes only.
- 10 pipe ends and fittings inside equipment are counted as connections, not clashes.
- Two valves in a row can change their order.
- Each obstacle set has its own cheapest order. The program tries another order only for places that are still open, so it can miss a solution with fewer bends.

## Other buildings checked

See [Which IFC files work](IFC_COMPATIBILITY.md).

## Reproduce

Needs the five `Clinic_*.ifc` files from the revision in [NOTICE.md](../NOTICE.md). Their SHA-256
values are checked. The first run also meshes
the models, which takes about 5 minutes. Later runs take about 20 minutes on 4 cores.

```text
python -m src.building_repair path/to/medical_dental --settings config/buildings/medical_dental.json --output experiments/buildings/medical_dental/results.json
python -m src.building_viewer path/to/medical_dental path/to/three.module.min.js --settings config/buildings/medical_dental.json --results experiments/buildings/medical_dental/results.json
python -m src.ifc_export path/to/medical_dental --settings config/buildings/medical_dental.json --results experiments/buildings/medical_dental/results.json
```

The third command writes the repaired IFC files, see [Which IFC files work](IFC_COMPATIBILITY.md#run-it-on-your-own-files). The second command writes `viewer/building/medical_dental.html`, a page that works offline. It needs the
three.js 0.160.0 module. The page is not tracked because it is 14 MB.

Evidence: `experiments/buildings/medical_dental/results.json`.
