# Which IFC files work

The clash repair reads any folder of IFC2X3 or IFC4 files. This table shows every building it was run
on. All numbers come from `experiments/buildings/*/results.json`, and the last column from the
`readback.json` beside it.

<!-- table: written by src/compatibility_table.py -->
| Building | Program | Schema | Pipes and ducts read as straight pieces | Links between parts | Pieces of unknown service | Clashes of movable pipes before | After | Places repaired | Duct clashes before | After | Drain clashes before | After | Drains with enough fall | Engineering checks | Other clashes, only counted | Written as IFC and read back |
|---|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---:|---|
| BimCraft plant room | BimCraft dev | IFC4 | 19 of 19 (100 %) | 35 stored, 0 from positions | 0 | 0 | 0 | 0 of 0 | 0 | 0 | 0 | 0 | no drains | 0 hangers planned, no place on 12 m | 0 | 0 new parts, 0 clashes, also opened in web-ifc 0.0.81 |
| DCR (LOD 300) | DDS-CAD MEP Version 7.2 Release build 3/9-2010, Scia Engineer 2010, VectorWorks 2010 SP4 (Build 126481) by Nemetschek North America 15_0_4_1 | IFC2X3 | 2980 of 2997 (99 %) | 5611 stored, 31 from positions | 17 | 36 | 0 | 26 of 26 | 38 | 29 | 0 | 0 | no drains | 2502 hangers planned, no place on 15 m | 0 | 369 new parts, 0 clashes, 36 ducts changed or added, 29 duct clashes, also opened in web-ifc 0.0.81 |
| DigitalHub | Autodesk Revit 2019 (DEU) | IFC4 | 1967 of 1967 (100 %) | 4106 stored, 16 from positions | 0 | 4 | 0 | 2 of 2 | 1 | 1 | 1 | 1 | 143 of 143 m, before 143 m | insulation too tight on 170 of 1089 m, before 167 m; 114 hangers planned, no place on 87 m | 0 | 60 new parts, 0 clashes, also opened in web-ifc 0.0.81 |
| Duplex Apartment | Autodesk Revit 2013, Autodesk Revit Architecture 2011, Autodesk Revit MEP 2011 | IFC2X3 | 650 of 658 (99 %) | 485 stored, 868 from positions | 28 | 19 | 11 | 4 of 7 | 0 | 0 | 0 | 0 | 18 of 24 m, before 0 m | insulation too tight on 86 of 170 m, before 118 m; 8 hangers planned, no place on 3 m | 9 | 128 new parts, 11 clashes, 69 drains changed or added, 0 drain clashes, also opened in web-ifc 0.0.81 |
| HiTOS (services only) | DDS-CAD Version 6.40 5/2-2007 11:08 | IFC2X3 | 2764 of 2925 (94 %) | 2150 stored, 4544 from positions | 627 | 18 | 17 | 1 of 14 | 80 | 47 | 0 | 0 | no drains | 0 hangers planned, no place on 1422 m | 42 | 11 new parts, 17 clashes, 268 ducts changed or added, 47 duct clashes, also opened in web-ifc 0.0.81 |
| Infra-Plumbing scene | IFC manager for sketchup 5.6.0 | IFC4 | 0 of 24 (0 %) | 0 stored, 0 from positions | 0 | 0 | 0 | 0 of 0 | 0 | 0 | 0 | 0 | no drains | 0 hangers planned, no place on 0 m | 0 | 0 new parts, 0 clashes, also opened in web-ifc 0.0.81 |
| LTU A-House | Autodesk Revit 2014 (ENU), MagiCAD HPV 2013.4 | IFC2X3 | 33129 of 33152 (100 %) | 0 stored, 63720 from positions | 624 | 811 | 92 | 344 of 401 | 231 | 123 | 210 | 146 | 1560 of 1661 m, before 1210 m | insulation too tight on 5586 of 9305 m, before 5722 m; 12990 hangers planned, no place on 3921 m | 62 | 4739 new parts, 92 clashes, 584 ducts changed or added, 119 duct clashes, 2105 drains changed or added, 146 drain clashes, also opened in web-ifc 0.0.81 |
| Medical-Dental Clinic | Autodesk Revit 2013, Autodesk Revit Architecture 2011, Autodesk Revit MEP 2013 | IFC2X3 | 4223 of 4441 (95 %) | 10221 stored, 14 from positions | 39 | 287 | 15 | 104 of 110 | 768 | 74 | 178 | 63 | 550 of 668 m, before 2 m | insulation too tight on 146 of 1149 m, before 240 m; 1247 hangers planned, no place on 117 m | 4 | 1255 new parts, 15 clashes, 2282 ducts changed or added, 60 duct clashes, 1543 drains changed or added, 63 drain clashes, also opened in web-ifc 0.0.81 |
| Revit 2021 sample | Autodesk Revit 2021 (ENU) | IFC4 | 1235 of 1348 (92 %) | 4047 stored, 2 from positions | 0 | 94 | 47 | 19 of 27 | 122 | 46 | 2 | 1 | 17 of 17 m, before 9 m | insulation too tight on 130 of 858 m, before 134 m; 1085 hangers planned, no place on 338 m | 0 | 249 new parts, 47 clashes, 122 ducts changed or added, 46 duct clashes, 52 drains changed or added, 1 drain clashes, also opened in web-ifc 0.0.81 |
<!-- end of table -->

Pieces and links are counted in every file, so a pipe that two files share counts twice. Every piece that
was not read, such as a flexible duct, is counted with a reason in the results file. It stays in place
and is still treated as an obstacle.

## What the program does on its own

- **Connections:** taken from the file when it stores them, otherwise from the positions of the parts. Two pipes that meet
  end to end without a fitting between them, as when a riser is drawn storey by storey, are joined too.
- **Services:** taken from system and type names in English, German, Dutch, Swedish and Norwegian (`config/service_words.json`).
  If these say nothing, the property `Medium` of DDS-CAD and at last the name of the layer are read.
  Pipes of unknown service are checked but never moved.
- **Connections to equipment:** a pipe that ends in a radiator, basin, tub or air handling unit of another file
  is joined to it and is not a clash. The same holds for a pipe for heating or cooling that ends in an air terminal, because a
  chilled beam is one, and for a pipe that ends exactly on the face of the equipment. A line that comes out again on another side runs through it and is a clash.
- **Valves:** a valve moves with its pipe and keeps its shape and its branch. Taps, meters and dampers stay.
- **Ducts:** a run of ducts moves up or down, up to 0.6 m, as a whole or only for a stretch between two bends of at most
  45°. Upright ducts get longer or shorter and flexible ones follow. Grilles, fans and other equipment stay where they
  are. Where no height helps, the ducts around the clash go aside, or up or down in a part of the run only, by up to 0.6 m. Only the parts that have to
  come along move: this ends in a duct that gets longer or shorter, in a flexible duct, or in two bends. Each piece of a duct that was cut can move again, and a part can move several times, but never more than 0.6 m in all. Other ducts that are in the way come along. A duct never passes through a ceiling, slab or roof, and never goes aside through a wall. Pipes are repaired first, and ducts respect their new places.
  Every new shape is checked against all other parts except walls and what is joined to it, and a move that would cause
  a new clash is not made. A duct that touches a grille or a unit counts as joined to it there, even if
  no file says so. Ducts that touch each other move together. Dampers and duct silencers move with their duct; filters, fans and other equipment stay. A run that ends in the side of an upright duct keeps its height at that end.
- **Cable trays:** where a duct finds no other place, the cable tray in its way moves instead, up, down or aside, by up to 0.6 m. All trays that are
  joined or touch each other move in one piece, so no bend is added. They stay if anything else is joined to them or lies in them or right at them, such as a
  board, a cable or a lamp, and if the move would cause a new clash. The report names every line of trays that moved. The electrical designer has to agree,
  and the room height has to be checked where trays go down. With `"move_trays": false` in the settings they never move. Cables that are not in the files are not known.
- **Clashes of ducts and drains:** the duct is moved first. What is left is tried again with the drain.
- **Drains, storm pipes and vents:** repaired last, after pipes and ducts. A whole branch is laid with a fall towards its
  outlet, moved up or down by up to 0.6 m on top of that (0.98 m in all is the most in the clinic), and led past a beam with a drop of two bends (45°, or 67.5° and 87.5° where a pipe is too short for 45°) or past an
  obstacle beside an upright pipe with a sidestep. An upright pipe that ends in a floor slab may get longer through that slab. Where that does not help, the pipes around the clash go aside at the same height, if they
  keep enough fall over the longer way. A pipe can get steeper, up to 5 %, but never flatter than it was drawn. Only a pipe that gets longer because its neighbours go aside may lose some, and it keeps the least fall. Fixtures, floor drains
  and roof drains stay where they are. Where there is no room for the least fall, the pipe stays as it was drawn and is listed.
- **Floor plates with ribs:** precast plates with a thin floor and ribs below are often stored as beams. Pipes may pass the floor
  between the ribs, as they may pass any other floor. The ribs stay hard. The program says how many plates it found.
- **Insulation in the file** moves with its pipe or duct, and a new route gets insulation as thick as before. Where it would cut into
  another part it is left out and named, because there is no room for it.
- **Least fall:** a setting, `least_fall` with its source in `least_fall_source`, 1 % if nothing is set. The clinic uses
  table 704.1 of the International Plumbing Code. The results list the fall of every piece before and after.
  A pipe that is less than 0.05 percentage points too flat still counts as enough, for example 0.98 % instead of 1 %.
  A drain that is laid anew gets a tenth more than that where there is room, so that it keeps enough when it goes aside and gets longer.
- **Vent low points:** places where water can stay in a vent are listed, before and after the repair. A vent that the pipe repair
  leads below a beam can get one; it then needs a drain or another route.
- **Engineering checks:** the setting `engineering` names a file in `config/engineering/` with the values of a country (`us` or
  `germany`), each with its source. Without the setting the values of `us` are used, and the program says so. Nothing in
  these checks approves a building: they list what does not fit, what could not be checked, and why.
- **Room for insulation:** along every pipe that needs insulation the free distance to the next part is measured, as drawn and
  after the repair. After all clashes are solved, a repaired pipe is moved a little further away where that costs no bend.
  In a narrow place a clash can only be solved with less room than before, as on 3 m in DigitalHub; the list says that it comes from the repair.
  Parts that the pipe is joined to and walls or floors that it crosses do not count.
- **Hangers:** no test building has any, so they are planned: along every level pipe and duct, at most as far apart as the rules allow,
  each with the slab, roof or beam that carries it up to 2 m above. Places with nothing above, or with something in the way,
  are listed. Pipes in the ground, in or on a floor, and upright pipes get none.
- **Sizes:** the speed of the water and the fixture units of drains are checked where the file stores them and they fit the
  shape of the pipe. A drain that gets smaller on its way out is listed, and so is a repair that changes the size of a pipe.
- **Duct and drain clashes that stay:** each one has a reason in plain words, for example that the ceiling has to be lower.
- **Ground:** a pipe that runs in the ground may be moved inside it, but may not come out of it.
- **Places that are not repaired:** each one has a reason in plain words. If a pipe is fixed inside a footing or
  another solid part, the program says that the design has to change.
- **Uncertain joints:** parts that look joined although the file does not say so stay in place.
- **Same pipes in two files:** counted once, and so are beams and columns. When two files hold two versions of one
  network, parts that lie along the other version are ignored, and the program says so. A moved duct or drain that two files
  hold is moved in both files. A file that holds another version of
  several other files is named, with the advice to leave it out if it is an older export.
- **Valves that are drawn too short:** some programs draw a valve that does not reach its pipes. It stays connected to them.
- **Old IFC versions:** a file in IFC2X2 cannot be read. The program names it and stops.
- **Damaged files:** a file that is cut off stops the run. Shapes that cannot be built are listed.
- **Different origins:** if the files do not lie on top of each other, the program stops with a message.

## Known limits

- **Few programs tested.** Four large models come from Revit, two from DDS-CAD, which are 2007 and 2010 exports, and one from
  MagiCAD (2013). The BimCraft and SketchUp models are small examples and prove little about real projects. No building with
  real pipes from ArchiCAD or Trimble Nova was found.
- **HiTOS is hardly repaired** (1 of 14 places). In 7 places a pipe ends inside a duct, 577 pipes have no information about their
  service and are never moved, and the structure is missing.
- **Large, crowded buildings take hours.** LTU A-House has almost 40,000 movable parts and 811 pipe clashes. Its repair took
  about 70 minutes with two processes, and 57 of its 401 places stay open. The reasons are counted in its `results.json`.
- **Pipes with a socket** (Infra-Plumbing) are reported as not straight, because their width changes.
- **Flexible ducts** and bent conduits are not understood as straight pieces. A flexible duct can still follow its ends.
- **Ducts** keep their size. Openings in walls are not moved with them, and a wall does not stop a duct that only changes its
  height. Hangers, pressure loss and the height of the room have to be checked by hand.
  Insulation of a duct that is cut or gets another length stays at its old place, and the program names it.
- **Drains** keep their size. The two bends of a pipe that goes aside have a little less fall than the pipe; the fall is checked over the whole way. Sizing, vents that are missing, cleanouts, trap
  heights, slope of fixture drains inside walls and the level of the sewer have to be checked by hand. A drain that ends at the
  edge of the model may leave the building lower than before; the results list these ends.
  A drain may end up under a footing. The program does not check the load on it there; an engineer has to.
- **Joints of drains** that a file does not store are read from positions and listed as inferred. In the clinic the storm drains
  have no fittings at all.
- **Drain clashes come almost only from two buildings**, the clinic (115 of 178 solved) and LTU A-House (64 of 210). The drains of the
  clinic are drawn level, so most of them had no fall to keep. In LTU A-House 90 of the
  146 open ones are at footings that a pipe from above comes down onto. The drain cannot go below such a footing, so the design has to change there.
- **Duct clashes** are solved less often in the other buildings (DCR 9 of 38, HiTOS 33 of 80, LTU A-House 112 of 231, Revit 2021 sample 76 of 122) than in the
  clinic. In DCR most of them have no free height between a beam and the ceiling.
- **Clashes inside one file** are only checked between pipes and ducts or structure. Two pipes, or a pipe
  and a fixture, are not compared. If all pipes are in one file, the program warns about this.
- **Engineering checks** find where something does not fit. They do not calculate a pipe network: no flow, pressure loss, expansion
  or fire protection. The values come from secondary sources, because the texts of the codes are not free, and have to be compared with the
  code that applies. Values that could not be confirmed are left out, so cold water has no thickness of insulation and Germany no
  speed of the water. Hangers are single rods (two for a duct); their load is not calculated. A pipe under the lowest slab in the
  files counts as laid in the ground.
- **Clinic numbers** count clashes with the structure and the ventilation file only, so that they stay
  comparable with [Phase 13](PHASE_13_CLINIC_CLASH_REPAIR.md). See `clash_files` in
  `config/buildings/medical_dental.json`.

## Run it on your own files

```bash
python -m src.building_repair path/to/folder --check-only
```

This lists problems with the files and counts clashes. It changes nothing.

```bash
python -m src.run path/to/folder
```

This does everything: it repairs the clashes, writes the repaired files, reads them again to check them, and lists what is left.
A small building takes minutes, a large one can take more than an hour. The folder `out/repairs/<folder>/` then holds:

- `report.html`: open this first. It says whether the written files are right, what was solved and what is left.
- `open_clashes.bcf`: one issue for every pipe place, duct and drain that still clashes, with the reason, the parts and a view of
  the place. It is BCF 2.1, which Solibri, Navisworks and Revit read, some of them with an add-in. The ids are those of the
  repaired files, so load these files with it. It was checked against the official schemas and read with the BCF library of
  IfcOpenShell, but not yet opened in these programs.
- `ifc/`: the repaired files. `ifc_readback.json` has their check, and `results.json` every repair with its route.

An existing result is never overwritten. Choose another folder with `--output`. Clashes of pipes without a known service and other
clashes that are only counted are in the report, not in the BCF file.

The two steps can also be run one by one. The first writes `out/buildings/<folder>/results.json`, which is not tracked by git:

```bash
python -m src.building_repair path/to/folder
```

```bash
python -m src.ifc_export path/to/folder
```

This writes the repaired building to `out/buildings/<folder>/ifc/`, in the schema of each original file. The original
files are not changed. Files without repairs are copied.

- **What is new:** pipes and fittings on the storey, in the system and with the connections and colour of the pipes they
  replace. New pipes keep the type, new fittings get a type of their own. A moved valve keeps its id and shape. Every new
  part has the property set `MEP_Repair` with the number of the place in the results, the ids it replaces and its
  outer diameter.
- **Properties:** the longest piece of a cut pipe keeps its id and its properties, except lengths, heights, areas,
  weights and quantities, which are not true any more. Other new pipes get only the name of the system, the level and, if
  they are as wide, the size. Fill in material, marks and product data for them.
- **What is checked:** the written files are read again. The clash count must match. Connections that the file stored must be
  stored again. No pipe may end in the open. Every new part must have the place and width of the reported route, and a
  storey, type and system if the old pipe had one. No other part may be missing or moved. The answer is in
  `ifc_readback.json` beside the folder.
- **Ducts:** a moved duct keeps its id. An upright duct gets a new length and a hose a new shape. Where a duct changes its
  height, its longest piece keeps the id, the other pieces are new, and each change of height is one new fitting with
  both bends. `MEP_Repair` says how far each part moved. Heights and lengths that are not true any more are removed.
  The check compares the surface of every moved duct with the results, looks whether ducts still touch what they touched, and counts the duct clashes of the written files again.
- **Drains:** a pipe with a new fall keeps its id and stays a plain pipe. `MEP_Repair` gives its fall and how far each end
  moved. Around a drop or a sidestep the longest piece keeps the id, the other pieces are new, and each pair of bends is one new
  fitting. The check compares every surface with the results and counts the drain clashes of the written files again.
- **Second program:** with `--web-ifc path/to/node_modules/web-ifc` the files are also opened in
  [web-ifc](https://github.com/ThatOpen/engine_web-ifc) 0.0.81, which shares no code with this project. Every file
  must open, and every new part must be at the same place there.
- **Cannot be written yet:** a place whose pipes are in two files. The program stops with a message.
- **Insulation** that the file links to its pipe or duct is written at the new place, and the check looks that it lies around its
  part and cuts nothing new.
- **Ducts and drains that go aside**, and cable trays that moved, have the property set `MEP_Repair_Slide` with the distance.
- **What stays to be done by hand:** other parts that belong to a removed or shortened pipe are not changed, nor is the
  insulation of a duct that was cut. The program names them. New fittings are simple bodies, not product shapes.

## Buildings without terms of use

No terms of use were found for these models. They are not part of this repository, and only numbers are published: their
`results.json` and `readback.json` have no places, ids or coordinates. Checksums are in `config/buildings/`.

- **DCR, HiTOS and LTU A-House:** from the DURAARK data set at TIB Hannover, <https://tib.eu/data/duraark/BuildingData/>
  (`01_IFC/NVW_DCR-LOD_ifc.zip`, `01_IFC/SGD_HiTOS_ifc.zip`, `03_IFC_E57/LTU_A-House_2014-09-25_ifc.zip`)
- **Revit 2021 sample:** `Ifc4_Revit_ARC.ifc`, `Ifc4_Revit_MEP.ifc` and `Ifc4_Revit_STR.ifc` from
  <https://github.com/youshengCode/IfcSampleFiles>

HiTOS is checked without its architecture, which is stored in IFC2X2. LTU A-House is checked without `LTU_A-House_Plumbing.ifc`,
an older copy of the other files.

## Sources of the two small models

- **BimCraft plant room:** `examples/bim-plant-room-clash/bimcraft-mep-plant-room.ifc` from
  <https://github.com/getcadcraft/bimcraft>, Apache License 2.0
- **Infra-Plumbing:** `IFC 4.0.2.1 (IFC 4 ADD2 TC1)/Simple-Scene/Infra-Plumbing.ifc` from
  <https://github.com/buildingSMART/Certification-datasets>, CC BY 4.0

Checksums are in `config/buildings/`. The models themselves are not part of this repository.
