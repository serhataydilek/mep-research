# Phase 12: clash-free tree routing and mesh-exact real-IFC routes

Two results, each checked by code that is separate from the search that produced it.
Neither is engineering approval.

## 1. Synthetic benchmark: NCR-TREE

`src/negotiated_routing.py` routes each system as one tree (trunk and branches). All
systems first take their cheapest path. Places used by two systems then become more
expensive, round by round, until no two systems need the same space. The idea comes from
PathFinder, the negotiated-congestion method used for chip routing.

`src/layout_validation.py` then measures the finished layout from its coordinates and
service sizes only. It does not import the router or read its grid.

| Same 12 cases, 292 connections | NCR-TREE | P-CORE-6C2B |
|---|---:|---:|
| Connections routed | 292 | 292 |
| Hard-conflicting route pairs | **0** | 747 |
| Clearance-violating route pairs | **0** | 926 |
| Layouts accepted by the independent validator | **12/12** | 0/12 |
| Smallest gap between systems | 0.055 m | -0.175 m (overlap) |
| Physical network length (shared trunk counted once) | 2,792.5 m | 2,890.8 m |
| Sum of source-to-terminal lengths | 4,536.5 m | 3,662.9 m |
| Bends, summed per connection | 1,147 | 804 |
| Vertical travel, summed per connection | 80.8 m | 17.7 m |

**What it costs:** individual connections are longer and have more bends and level changes.
The total amount of pipe and duct is slightly lower because branches share trunks.

**Not modelled:** trunk sizing (a shared trunk keeps the nominal service size), fittings,
supports, access and insulation. Drainage slope is the benchmark's average per connection,
not a slope on every segment.

Reproduce (about 75 seconds):

```text
python -m src.negotiated_benchmark
```

Evidence: `experiments/negotiated_v1/results.json` and `layouts.json`. The densest case can be
opened in the viewer as `ncr_s03_d03_fixture.json`.

## 2. Real building: DigitalHub V1

`src/mesh_routing.py` searches one pipe or duct against the actual IFC triangles instead of
0.1 m voxel boxes. `check_route` then measures the finished centreline. Drains must fall
evenly at 1 % or more over their whole length.

| Request | Phase 11B | Phase 12 | Clearance used | Length | Bends | Smallest gap | Wall crossings |
|---|---|---|---:|---:|---:|---:|---:|
| DH11B-V1 | `CLEARANCE_VIOLATION` | `VALID` | 10 mm | 4.08 m | 3 | 11.5 mm | 0 |
| DH11B-H1 | `SEARCH_NO_PATH` | `VALID` | 50 mm | 4.20 m | 2 | 21.6 mm | 0 |
| DH11B-H2 | `SEARCH_NO_PATH` | `VALID_WITH_PENETRATIONS` | 10 mm | 9.74 m | 3 | 7.9 mm | 2 |
| DH11B-S1 | `SEARCH_NO_PATH` | `VALID_WITH_PENETRATIONS` | 10 mm | 4.82 m | 3 | 9.4 mm | 1 |
| DH11B-S2 | `SEARCH_NO_PATH` | `NO_ACCEPTED_ROUTE` | - | - | - | - | - |

How to read this table:

- **Clearance is a preference, not a standard.** 50, 25 and 10 mm are tried in that order and
  the first success is reported. Only H1 passes at 50 mm. The project has no declared
  clearance rule for this building. Phase 11B required no contact and no extra clearance.
- **The smallest gap can be below the clearance used.** Near the two connectors the position is
  fixed, so only contact is forbidden there. Reported gaps are lower bounds.
- **H2 and S1 depend on a new rule.** Straight crossings through `IfcWall` elements are allowed
  and reported as proposals. Phase 11B did not allow any. Slabs, beams and columns stay
  closed. Every crossing needs architectural and structural approval. The original
  installation crosses the same walls, and the IFC has no modelled openings there.
- **Each request is routed on its own** against the rest of the existing building. This is not
  yet coordination of several new systems in a real model.

### Correction to Phase 11B: DH11B-V1 used the wrong endpoints

Both IFC ports at each end agree with each other, but Phase 11B did not use them:

| | Phase 11B point | IFC port | Error |
|---|---|---|---:|
| Start | (8.933, 12.102, 3.050), a duct corner | (8.933, 12.002, 3.150) | 0.141 m |
| End | (12.263, 11.335, 3.127), a pipe edge | (12.325, 11.335, 3.127) | 0.061 m |

The recorded clearance violation came from that error. The Phase 11B files are kept as they
were published. They should no longer be read as evidence that V1 is hard to route.

### Why DH11B-S2 is still open

The end port is within 40 mm of a 300 mm concrete wall and points into it at 45 degrees. A pipe
leaving it must bend inside the wall, and the check rejects that. The original
installation does the same, so its geometry fails the same check. Accepting S2 needs a
project decision: allow embedded fittings, or move the connector.

### Control: the original installation

The same check, asking only for no contact, accepts the original V1, H1 and H2 routes. It
rejects S1 and S2 because their elbows sit inside a concrete wall. Original elbows are
simplified to straight chords, so this control is approximate.

Reproduce (about 3 minutes, needs the pinned dataset):

```text
python -m src.digitalhub_mesh_benchmark path/to/DigitalHub/Version_1
```

Evidence: `experiments/digitalhub_v1/phase12_mesh_results.json`.

## Next steps

1. Size trunks from the demand they carry and re-run the validator with real sizes.
2. Add fitting geometry (elbows, tees) to both routers and both checks.
3. Enforce drainage slope on every segment of the synthetic trees.
4. Route several systems together in the DigitalHub meshes.
5. Write accepted routes back to IFC and check them again from the exported file.
