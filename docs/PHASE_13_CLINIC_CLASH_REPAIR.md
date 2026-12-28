# Phase 13: pipe clash repair in the Medical-Dental Clinic

A real two-storey clinic with 15,952 modelled parts. The original design has hot water, cold
water, vent and hydronic pipes that cut into footings, ducts, columns and beams. This phase
finds those clashes from the real geometry and repairs them locally, junctions included.

## Result

| | Before | After |
|---|---:|---:|
| Clashes, pipes in scope | 281 | 99 |
| Places with clashes | 140 | 51 |

- **89 of 140 places are repaired.** The rest stay as they were and are listed with a reason.
- No new pipe cuts into a structural part, duct, device, or pipe that it is not joined to.
- 81 repairs were found with a 25 mm clearance and 8 with 10 mm.
- 20 floor crossings, each at most 0.15 m long, need approval.
- The new pipes total 197 m and have 416 bends, which is a lot for 111 pipes.

| Service | Repaired | Places |
|---|---:|---:|
| Hot water | 40 | 53 |
| Cold water | 28 | 47 |
| Vent | 12 | 21 |
| Hydronic | 9 | 16 |
| Fittings without a service | 0 | 3 |

**Recounted on 2026-12-28.** The first version reported 233 clashes, 72 left, and 91 of 126 places. It only
saw surfaces that cut each other, so it missed 48 fittings and short pipes that lie completely inside a
footing, column or duct. Of the 91 repaired places, 2 are no longer repaired because the pipe may be joined
to a neighbour without the file saying so.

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
4. Repairs are searched in parallel and accepted one by one, so two repairs never use the same space.

The model's IFC ports say which parts are joined but have no position. Pipe ends are read from the
exact extruded circles, which match the meshes within 0.25 mm.

An earlier version rerouted single pipe runs between junctions. It cleared 12 of 112 runs in a
trial with one setting, mostly because junctions themselves sat inside footings.

## Why 51 places are not repaired

| Reason | Places |
|---|---:|
| A pipe or branch end that cannot move has no free space beside it | 20 |
| The clashing fitting sits directly on a valve or is an open end | 20 |
| The clash reaches a part that cannot move | 4 |
| A route was found but failed the final check | 3 |
| The search reached its size limit | 2 |
| The part may be joined to another one, but the file does not say so | 2 |

87 of the 99 clashes left involve footings.

## Limits

- **Waste and storm pipes are out of scope.** The source model draws them level, so a local repair
  cannot give them a fall. They have 194 clashes, which are counted but not repaired.
- **Vents are not checked for fall.** A rerouted vent can have a low point.
- The full clearance is not required beside an end that cannot move. The smallest reported gap is 1.5 mm there.
- Bends and tees have no fitting geometry. Insulation, supports, pressure loss and building code are not checked.
- A size change inside a repair moves to its end, because the main line uses its largest pipe size.
- Pipes may run inside stud walls, but not inside concrete walls or floors.
- Duct clashes (728, mostly with beams and joists) are not repaired: the router handles round pipes only.
- 8 pipe ends and fittings inside equipment are counted as connections, not clashes.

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
