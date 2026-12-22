# Perfection plan

**Goal:** load a building's IFC models, repair the pipe and duct clashes, and return an IFC file that
an engineer can open, check and approve. The Medical-Dental Clinic is the main test and the
demonstration. The synthetic buildings stay as regression tests.

## Where the project stands

| | Now | Finish line |
|---|---|---|
| Clinic pipe clash places repaired | 91 of 126 | every place repaired, or listed with a design fault that only a person can solve |
| Bends in the new pipes | 425 on 204 m | at most half as many |
| Fittings | none: pipes meet at points | real elbow, tee and reducer sizes, checked for clashes |
| Output | results file and 3D page | IFC file, read back and checked again |
| Buildings | clinic only, settings in code | any IFC set with one settings file; two buildings proven |
| Ducts against beams and joists | 721 clashes, not handled | same rule as pipes |
| Waste and storm pipes | 151 clashes, not handled | repaired with a fall that is checked |
| Engineering | clearance only | insulation, supports, sizes and vent low points checked |

"Perfect" does not mean approved for construction. A responsible engineer still has to approve the result.

## Stages

Each stage ends with new clinic numbers, an updated 3D page and all tests passing. Stages 1 to 4
make one complete product for pipes. Stages 5 to 7 widen it.

1. **Finish the clinic pipes.** Let ball valves move with their pipe, name design faults, and search
   harder in tight spots. *Done when* no place is left without a repair or a named design fault.
   Expected: at least 100 repaired. Detailed plan:
   [clinic remaining places](superpowers/plans/2026-12-22-clinic-remaining-places.md).
2. **Real fittings and fewer bends.** Give elbows, tees and reducers their real length and body.
   Remove bends that are not needed. *Done when* every fitting passes the clash check, bends are at
   most half of today's number, and no repaired place is lost without a reason.
3. **IFC output.** Write the repaired clinic plumbing model, with pipes, fittings, valves and
   connections. *Done when* the file is read back by a separate check that finds the same clash count
   and no broken connection, and it opens in a second IFC program.
4. **One tool for any building.** Move the clinic settings into a file: models, services, what may
   be crossed, clearances. *Done when* DigitalHub (IFC4) runs with only a settings file and reports
   its 4 known clashes, and a wrong or missing file gives a clear message.
5. **Ducts.** Route round ducts (681 straight pieces in the clinic) with the pipe router, then add
   rectangular ones (658) with width, height and turning direction. *Done when* all 721 clashes
   with beams and joists are repaired or explained.
6. **Waste, storm and vents.** Regrade whole branches, because the source draws them level. Check
   the fall on every piece and report vent low points. *Done when* the 151 waste and storm clashes
   are repaired or explained and every new drain has its required fall.
7. **Engineering checks.** Insulation thickness, support spacing, pipe sizes from fixture demand,
   and clearance per service. *Done when* each rule is in a settings file with its source and every
   repair is checked against it.

**Alongside:** merge finished stages into `main`, and move experiments that nothing uses any more
into `archive/` after stage 4, with their results kept.

## Order and risk

- Fittings come before IFC output, because an IFC pipe system without fittings is not usable.
- Ducts are the hardest stage. Many clinic joists leave little room, so some clashes may need a
  smaller duct or a lower ceiling. Those are reported, not hidden.
- A repair may never move a clash somewhere else. Every stage keeps the rule of zero new clashes.

## Decisions for the project owner

| Decision | Needed before | Suggested |
|---|---|---|
| Merge the finished work into `main` | now | yes, by pull request |
| Licence for the project's own code | sharing it | MIT if it should be open; otherwise state "all rights reserved" |
| Country or standard for falls, supports and sizes | stage 6 | Eurocode-area standards if the target is Europe or Türkiye |
| Required clearance | stage 7 | keep 25 mm, with 10 mm only as a marked exception |
