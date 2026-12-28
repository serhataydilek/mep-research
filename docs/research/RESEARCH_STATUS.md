# Current research status

## Demonstrated

- Deterministic synthetic 3D routing and comparative measurement across 292
  fixed requests, with explicit completeness/conflict trade-offs.
- Bounded real-IFC reading, source-mesh provenance, endpoint evidence,
  unit/placement checks, and a viewer for DigitalHub Phase 11B artifacts.
- One saved real-IFC A* search path (DH11B-V1), with a recorded
  `CLEARANCE_VIOLATION`; four other Phase 11B requests are `SEARCH_NO_PATH`.
- Phase 12: a complete synthetic result with zero conflicts and zero clearance
  violations (292/292), accepted by an independent validator.
- Phase 12: accepted DigitalHub routes for 4 of 5 requests, checked against IFC
  triangles from true ports. Two need approval for wall crossings; only one keeps 50 mm.
- Phase 13: 104 of 111 pipe clash places repaired in the Medical-Dental Clinic, checked
  against the meshes of five models. Clashes in scope fall from 287 to 20.

## Not demonstrated

- A physically acceptable route from Phase 11B itself: **0/5** (superseded by Phase 12).
- A route for DH11B-S2, whose port forces a bend inside a wall.
- General real-IFC routing, complete multi-system real-IFC coordination (Phase 13 covers
  part of one building), duct rerouting,
  connector/fitting generation, validated penetrations, or IFC write-back.
- Building-code, fabrication, maintenance, support, or jurisdictional approval.

## Publication gate

Any publication must distinguish controlled synthetic conflict metrics from
real-IFC physical validation. It must report the invalid Phase 11A proxy route,
the endpoint correction, all Phase 11B no-path results, and V1's clearance
failure with its endpoint error. The next claim requiring evidence is several systems
coordinated together in a real model, with sized trunks and fittings.
