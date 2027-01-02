# Perfection plan

**Goal:** give the tool the IFC models of almost any building. It finds the pipe and duct clashes,
repairs what it can, says clearly what it cannot, and returns an IFC file that an engineer can check
and approve.

No single building defines success. The Medical-Dental Clinic, DigitalHub and the Duplex Apartment are
test buildings, and more will be added. The synthetic buildings stay as regression tests.

## What real IFC files look like

Measured on the 10 pipe and duct files of the three buildings (9,079 straight pieces):

| Property | Found | Handled today |
|---|---|---|
| Schema | IFC2X3 and IFC4 | IFC2X3 only in the repair tool |
| Shape of a pipe or duct | extruded circle or rectangle, hollow profile, or plain triangles | extruded circle: 4,821 pieces (53 %); five files have none |
| Position of connections | in all six DigitalHub files; missing in the clinic and Duplex | not needed |
| Links between parts | 97 % or more in 9 files, none in 1 | needed |
| Service (hot water, waste, ...) | in the type name, in an IFC system, or absent | type name only |
| Language | English and German names | English names |

**A gap in this evidence:** all ten files come from Revit. Since then two buildings from DDS-CAD (DCR and HiTOS) and one from
Revit 2021 were added, and one from MagiCAD (LTU A-House). Files with real pipes from ArchiCAD or Trimble Nova are
still missing. All results are in the [compatibility table](IFC_COMPATIBILITY.md).

## Finish line

| | Now | Finish line |
|---|---|---|
| Straight pipes and ducts understood | 92 to 100 % in eight models, the rest is flexible, bent or without a shape and is listed; none of the 24 pipes with sockets in the Infra-Plumbing scene | at least 95 % in every file, the rest listed with a reason |
| Buildings | 9 published, 7 of them with clashes, from Revit, DDS-CAD, MagiCAD, BimCraft and SketchUp; the same command for all | any IFC set, no code changes; at least 6 buildings from 3 programs |
| Unusable input | error or silence | a plain message: what is missing and what still works |
| Clash places repaired | clinic pipes: 104 of 110; LTU A-House: 344 of 401; the rest with a reason | every place repaired, or listed with a design fault |
| Fittings and bends | real fitting sizes; clinic repairs add 243 bends, 36 % fewer than before | real fitting sizes; at most half the bends |
| Output | IFC files, read back and checked again; opened in web-ifc | the same, and opened once in the engineer's own program |
| Ducts | clinic: 736 of 768 clashes solved, 6 of them by moving drains, the rest with a reason; HiTOS: 70 of 80, 31 of them by moving cable trays; LTU A-House: 135 of 235; Revit 2021 sample: 91 of 122; DCR: 9 of 38 | every clash solved, or listed with a design fault |
| Waste and storm | clinic: 112 of 168 clashes solved, the rest with a reason; 554 of 668 m with enough fall; LTU A-House: 64 of 210 solved, 1552 of 1661 m with enough fall | same rules as pipes, with fall for drains |
| Engineering | insulation, hangers, sizes and vent low points checked with values of the US or Germany; every finding and everything not checked is listed | insulation, supports, sizes and vent low points checked |

"Perfect" does not mean approved for construction. A responsible engineer still has to approve the result.

## Stages

A stage counts as done only when it works on **every** test building, not on one.

1. **Read any building.** Understand pipes and ducts whatever way they are stored, find missing links from
   geometry, recognise services in several languages, and report clearly what cannot be used.
   *Done when* the 95 % line is met on all ten files and one command checks clashes in all three buildings.
   Detailed plan: [any IFC building](superpowers/plans/2026-12-22-any-ifc-building.md).
2. **Repair more places.** Let inline valves move, name design faults, search harder in tight spots.
   *Done when* no place in any building is left without a repair or a named reason.
   Detailed plan: [remaining places](superpowers/plans/2026-12-28-remaining-places.md).
3. **Real fittings and fewer bends.** Give elbows, tees and reducers their real length and body, and remove
   bends that are not needed. *Done when* every fitting passes the clash check and bends are halved.
   Detailed plan: [fittings and bends](superpowers/plans/2026-12-28-fittings-and-bends.md).
   *Result:* every fitting passes the check. The clinic repairs add 249 bends instead of 382, 35 % fewer; the goal of half is not reached.
4. **IFC output.** Write the repaired model in its own schema. *Done when* a separate check reads it back with
   the same clash count and no broken connection, and it opens in a second IFC program.
   Detailed plan: [IFC output](superpowers/plans/2026-12-28-ifc-output.md).
   *Result:* all five test buildings are written, read back with the same clash count and no broken connection, and open in
   web-ifc with every new part at the same place. They were not opened in Revit, Solibri or Navisworks.
5. **Ducts.** Round first, then rectangular with width, height and turning direction.
   *Done when* every duct clash in every test building is solved, or listed with a reason, and no new clash is made.
   Detailed plan: [ducts](superpowers/plans/2026-12-28-ducts.md).
   *Result:* in the clinic 678 of 768 duct clashes are solved: 667 of 728 with the structure and 11 of 40 with drains. Each of the 90 others
   has a reason. No new clash is made. Of the other four buildings only DigitalHub has a duct clash, a single one with a drain that needs a lower ceiling and stays. So the method is proven on one building only. Ducts moved up or down, but never sideways.
   *Later:* ducts go aside too where no height helps, and 708 of 768 are solved in the clinic, 112 of 231 in LTU A-House.
   Then the pieces of a duct that was cut may move again, other ducts in the way come along, silencers move with their duct, and cable trays
   make room where a duct finds no other place: 736 of 768 are solved in the clinic and 135 of 235 in LTU A-House, where 4 clashes of silencers
   are counted now. In HiTOS 70 of 80 are solved instead of 33. There 4 lines with 47 parts of cable trays move by up to 0.6 m; one line of
   26 parts goes down 0.6 m for a single clash. The electrical designer has to agree, and no file of HiTOS shows the ceilings.
6. **Waste, storm and vents.** Regrade whole branches, check the fall on every piece, report vent low points.
   Detailed plan: [drains](superpowers/plans/2026-12-28-drains.md).
   *Result:* in the clinic 99 of 184 drain clashes are solved, and 13 duct clashes and 2 pipe clashes with them. Each of the 85 others has a
   reason: most often a footing or beam leaves no room for the fall, or a floor or roof drain sits in a beam. No new clash is made. 506 of 668 m
   have enough fall, against 2 m as drawn; in the Duplex 18 of 24 m, against none. 10 of 122 branches in the clinic and 11 of 18 in the Duplex
   have no known way out, and pieces whose flow is not known are listed as such. The least fall is a setting (1 % if nothing is given, the
   sizes of the IPC for the clinic). The clinic has 3 vent low points; 2 of them come from the pipe repair and need a change by hand.
   *Later:* drains go aside too where that leaves enough fall, and 114 of 178 clashes are solved in the clinic.
   Uprights that end in a floor slab may get longer, steep and short pipes may drop, drains get a tenth more than the least fall where there is room, and the search first moves whole networks: 550 of 668 m have enough fall in
   the clinic and 115 of 178 clashes are solved, and in LTU A-House 64 of 210 clashes are solved instead of 48.
   With the ducts that move again, 10 of the clinic's 178 clashes are gone before the drains move, 56 stay instead of 63, and 554 m have
   enough fall. In LTU A-House 1552 m have enough fall instead of 1560 m, because some ducts take other places; 146 clashes stay as before.
7. **Engineering checks.** Insulation, support spacing, sizes and clearance per service, each from a settings
   file with its source.
   Detailed plan: [engineering checks](superpowers/plans/2026-12-29-engineering-checks.md).
   *Result:* room for insulation, hangers, sizes and vent low points are checked in every test building, as drawn and after the repair.
   In the clinic 176 of 1148 m of insulated pipe have too little room, 240 m as drawn; in the Duplex 87 of 170 m, 118 m as drawn. For 1247 hangers
   a place was found in the clinic, for 122 m of pipes and ducts none. Pipes were moved away from their neighbours only where that added no
   bend and no new clash. The ducts and drains that are moved after them take other places then: 4 duct clashes stay that were solved before, and
   4 others are solved, one of them with a drain. In all 164 stay, as many as before. Speed and drain load can be checked only where the files store them: 139 of 1732 water pipes and 101 of 670 drains
   in the clinic, none in DigitalHub. The values come from secondary sources and have to be compared with the codes of the project.

**Alongside, from stage 1:** add test buildings from other programs. For each one, record the licence,
the checksum and the results in one compatibility table. Merge finished stages into `main`.
After stage 4, move unused experiments into `archive/` with their results kept.

## Order and risk

- Reading comes first because every later stage depends on it.
- Some files will stay unusable, for example pipes drawn as one merged shape. The tool must say so and not guess.
- Finding links from geometry can join parts that only touch. Such links are marked as inferred, and a
  part is moved only when all its links are certain or confirmed by matching ends.
- Ducts are the hardest repair. Some clashes may need a smaller duct or a lower ceiling and are then reported.
- A repair may never create a new clash. This rule holds in every stage.

## Decisions for the project owner

| Decision | Needed before | Suggested |
|---|---|---|
| Merge the finished work into `main` | now | yes, by pull request |
| Share real project files for testing, if allowed | end of stage 1 | 2 or 3 files from programs other than Revit |
| Licence for the project's own code | sharing it | MIT if it should be open; otherwise state "all rights reserved" |
| Country or standard for falls, supports and sizes | stage 6 | the standard of the first real project |
