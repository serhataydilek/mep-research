# MEP Routing Research Final Experimental Report

## Research Question

How do the implemented deterministic MEP routing and coordination methods compare across routing coverage, conflict burden, route geometry, and exact multi-objective trade-offs in the controlled benchmark?

## Benchmark

The authoritative benchmark contains 4 architectural scenarios, 3 demand profiles, 12 cases, and 292 requested routes. It uses controlled synthetic geometry.

## Methods

The compared methods are B0, B1, B2, P-CORE-SEED, and P-CORE-6C2B. All results use the existing shared evaluators and deterministic inputs.

## Global Results

| Method | Successful / requested | Evaluated pairs | Hard conflicts | Clearance violations | Length (m) | Bends | Vertical (m) | C0-feasible cases |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| B0 | 292 / 292 | 3248 | 1256 | 1257 | 3507.7 | 572 | 0 | 0 |
| B1 | 144 / 292 | 571 | 0 | 0 | 2516.6 | 603 | 12.8 | 0 |
| B2 | 292 / 292 | 3248 | 936 | 941 | 3962.3 | 803 | 11.6 | 0 |
| P-CORE-SEED | 292 / 292 | 3248 | 1020 | 1209 | 3515.1 | 620 | 7.4 | 0 |
| P-CORE-6C2B | 292 / 292 | 3248 | 747 | 926 | 3662.9 | 804 | 17.7 | 0 |

P-CORE-6C2B attempted 28 rounds, accepted 16, and rolled back 12.

## P-CORE Seed-to-Final Changes

| Metric | Seed | Final | Delta | Percentage change |
|---|---:|---:|---:|---:|
| Hard conflicts | 1020 | 747 | -273 | -26.76% |
| Clearance violations | 1209 | 926 | -283 | -23.41% |
| Routed length (m) | 3515.1 | 3662.9 | 147.8 | 4.20% |
| Bends | 620 | 804 | 184 | 29.68% |
| Vertical travel (m) | 7.4 | 17.7 | 10.3 | 139.19% |

## Scenario and Demand Behavior

### Scenario summary

| Stratum | Method | Successful / requested | Evaluated pairs | Hard conflicts | Clearance violations |
|---|---|---:|---:|---:|---:|
| s01 | B0 | 73 / 73 | 812 | 376 | 377 |
| s01 | B1 | 38 / 73 | 151 | 0 | 0 |
| s01 | B2 | 73 / 73 | 812 | 310 | 311 |
| s01 | P-CORE-SEED | 73 / 73 | 812 | 330 | 377 |
| s01 | P-CORE-6C2B | 73 / 73 | 812 | 234 | 273 |
| s02 | B0 | 73 / 73 | 812 | 305 | 305 |
| s02 | B1 | 33 / 73 | 104 | 0 | 0 |
| s02 | B2 | 73 / 73 | 812 | 243 | 243 |
| s02 | P-CORE-SEED | 73 / 73 | 812 | 241 | 288 |
| s02 | P-CORE-6C2B | 73 / 73 | 812 | 162 | 212 |
| s03 | B0 | 73 / 73 | 812 | 262 | 262 |
| s03 | B1 | 30 / 73 | 84 | 0 | 0 |
| s03 | B2 | 73 / 73 | 812 | 164 | 168 |
| s03 | P-CORE-SEED | 73 / 73 | 812 | 191 | 231 |
| s03 | P-CORE-6C2B | 73 / 73 | 812 | 136 | 174 |
| s04 | B0 | 73 / 73 | 812 | 313 | 313 |
| s04 | B1 | 43 / 73 | 232 | 0 | 0 |
| s04 | B2 | 73 / 73 | 812 | 219 | 219 |
| s04 | P-CORE-SEED | 73 / 73 | 812 | 258 | 313 |
| s04 | P-CORE-6C2B | 73 / 73 | 812 | 215 | 267 |

### Demand summary

| Stratum | Method | Successful / requested | Evaluated pairs | Hard conflicts | Clearance violations |
|---|---|---:|---:|---:|---:|
| d01 | B0 | 52 / 52 | 268 | 107 | 107 |
| d01 | B1 | 31 / 52 | 81 | 0 | 0 |
| d01 | B2 | 52 / 52 | 268 | 90 | 90 |
| d01 | P-CORE-SEED | 52 / 52 | 268 | 92 | 104 |
| d01 | P-CORE-6C2B | 52 / 52 | 268 | 55 | 61 |
| d02 | B0 | 96 / 96 | 916 | 351 | 351 |
| d02 | B1 | 48 / 96 | 184 | 0 | 0 |
| d02 | B2 | 96 / 96 | 916 | 241 | 241 |
| d02 | P-CORE-SEED | 96 / 96 | 916 | 294 | 342 |
| d02 | P-CORE-6C2B | 96 / 96 | 916 | 210 | 259 |
| d03 | B0 | 144 / 144 | 2064 | 798 | 799 |
| d03 | B1 | 65 / 144 | 306 | 0 | 0 |
| d03 | B2 | 144 / 144 | 2064 | 605 | 610 |
| d03 | P-CORE-SEED | 144 / 144 | 2064 | 634 | 763 |
| d03 | P-CORE-6C2B | 144 / 144 | 2064 | 482 | 606 |

### System summary

Conflict values below are symmetric partner incidences, not directional fault attribution.

| System | Method | Successful / attempted | Hard partner incidences | Clearance partner incidences |
|---|---|---:|---:|---:|
| hvac | B0 | 64 / 64 | 679 | 679 |
| hvac | B1 | 64 / 64 | 0 | 0 |
| hvac | B2 | 64 / 64 | 582 | 586 |
| hvac | P-CORE-SEED | 64 / 64 | 652 | 679 |
| hvac | P-CORE-6C2B | 64 / 64 | 568 | 595 |
| drainage | B0 | 48 / 48 | 357 | 358 |
| drainage | B1 | 8 / 48 | 0 | 0 |
| drainage | B2 | 48 / 48 | 218 | 223 |
| drainage | P-CORE-SEED | 48 / 48 | 121 | 310 |
| drainage | P-CORE-6C2B | 48 / 48 | 103 | 277 |
| water | B0 | 48 / 48 | 435 | 436 |
| water | B1 | 24 / 48 | 0 | 0 |
| water | B2 | 48 / 48 | 313 | 314 |
| water | P-CORE-SEED | 48 / 48 | 410 | 429 |
| water | P-CORE-6C2B | 48 / 48 | 223 | 245 |
| fire | B0 | 68 / 68 | 362 | 362 |
| fire | B1 | 47 / 68 | 0 | 0 |
| fire | B2 | 68 / 68 | 189 | 189 |
| fire | P-CORE-SEED | 68 / 68 | 311 | 353 |
| fire | P-CORE-6C2B | 68 / 68 | 194 | 226 |
| electrical | B0 | 64 / 64 | 679 | 679 |
| electrical | B1 | 1 / 64 | 0 | 0 |
| electrical | B2 | 64 / 64 | 570 | 570 |
| electrical | P-CORE-SEED | 64 / 64 | 546 | 647 |
| electrical | P-CORE-6C2B | 64 / 64 | 406 | 509 |

## Multi-Objective / Pareto Analysis

The global operational and common-success non-dominated sets both contain B0, B1, B2, P-CORE-SEED, and P-CORE-6C2B. Non-dominated membership is not an overall ordering or a claim of automatic superiority.

Objective-set sensitivity:

- `conflict_only`: B1
- `conflict_geometry`: B0, B1, B2, P-CORE-SEED, P-CORE-6C2B
- `operational`: B0, B1, B2, P-CORE-SEED, P-CORE-6C2B

P-CORE case transitions: 11 tradeoffs, 1 unchanged, 0 strict multi-objective improvements, and 0 regressions.

## Main Findings

- **Routing Coverage And Conflict Visibility:** B1's zero observed conflicts must be read together with its reduced route completion and smaller evaluated-pair population. Scope: The fixed 12-case synthetic benchmark and the shared conflict evaluator.
- **Pcore Conflict Reduction:** The coordination rounds reduced both conflict measures without reducing route completion in this benchmark. Scope: P-CORE-SEED and P-CORE-6C2B on the established benchmark.
- **Pcore Geometry Tradeoff:** Conflict reduction was usually accompanied by worsening in at least one tracked geometry metric; one case was unchanged. Scope: Exact five-metric seed-to-final vectors for the 12 benchmark cases.
- **Pareto Objective Sensitivity:** Pareto membership depends materially on the included objectives and comparison population. Scope: The implemented methods, populations, and exact Phase 7 objective definitions.
- **Benchmark C0 Feasibility:** No implemented method produced a complete hard-feasible C0 case under the current benchmark definition. Scope: The project-specific C0 benchmark definition across 12 cases.

## Limitations

### Benchmark Scope

- Four architectural scenarios and three demand profiles produce only 12 controlled synthetic cases.
- The benchmark does not sample the diversity of real building types, project scales, or construction conditions.

### Routing Abstraction

- Routing uses a discrete voxel grid and simplified centerline geometry.
- Explicit fabrication fitting geometry and many installation details are not represented.
- System dimensions and clearance envelopes are controlled benchmark abstractions where noted by earlier phases.

### Engineering Semantics

- Engineering-code coverage and discipline-specific requirements are limited.
- C0 is a simplified benchmark feasibility definition, not real-world engineering approval.
- Constructability checks do not cover the full set of supports, access, fabrication, maintenance, or jurisdictional constraints.

### Ifc Scope

- IFC is used to generate and reopen the controlled architecture and to derive fixed obstacle and shaft-reservation bounds from tessellated geometry.
- General compatibility with arbitrary real-world IFC authoring patterns, complex geometry, or external project models has not been validated.

### Optimization Scope

- The implemented methods are deterministic algorithms and heuristics; no global optimum is proved.
- Pareto analysis compares only the five implemented methods and the declared objectives.
- No human preference model or scalar utility is included.

### External Validity

- Observed results from this controlled benchmark are not automatically representative of all buildings or real construction projects.

## Threats to Validity

### Internal Validity

- Results can depend on deterministic routing order, fixed configuration, conflict-envelope definitions, and implementation assumptions.
- Regression checks reduce unintended drift but do not remove dependence on those design choices.

### Construct Validity

- Route length, bends, vertical travel, conflict counts, and simplified C0 feasibility do not fully represent real MEP layout quality.

### External Validity

- The limited synthetic benchmark constrains generalization to real projects and other building typologies.

### Reproducibility

- Fixed scenario and demand inputs, stable ordering, byte-identical serialization, and regression tests reduce reproducibility risk.
- Reproduction still depends on the documented software environment and the preserved repository inputs.

## Conclusion

Independent routing retained complete coverage with substantial conflicts. Fixed-priority sequential reservation removed observed conflicts while completing fewer routes. Selective repair reduced conflicts while retaining complete coverage, and P-CORE further reduced conflict burden without reducing completion, usually with geometry trade-offs. No single implemented method dominated across every tracked objective, and changing the objective set materially changed the Pareto frontier.

Scope: The controlled 12-case benchmark only.
