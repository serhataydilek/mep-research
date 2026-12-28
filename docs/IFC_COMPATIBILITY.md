# Which IFC files work

The clash repair reads any folder of IFC2X3 or IFC4 files. This table shows every building it was run
on. All numbers come from `experiments/buildings/*/results.json`.

<!-- table: written by src/compatibility_table.py -->
| Building | Program | Schema | Pipes and ducts read as straight pieces | Links between parts | Pieces of unknown service | Clashes before | Clashes after | Places repaired |
|---|---|---|---:|---|---:|---:|---:|---:|
| BimCraft plant room | BimCraft dev | IFC4 | 19 of 19 (100 %) | 35 stored, 0 from positions | 0 | 0 | 0 | 0 of 0 |
| DigitalHub | Autodesk Revit 2019 (DEU) 2019 | IFC4 | 1967 of 1967 (100 %) | 4106 stored, 16 from positions | 0 | 4 | 4 | 0 of 2 |
| Duplex Apartment | Autodesk Revit 2013 2013, Autodesk Revit Architecture 2011 2011, Autodesk Revit MEP 2011 2011 | IFC2X3 | 650 of 658 (99 %) | 485 stored, 868 from positions | 28 | 16 | 15 | 1 of 8 |
| Infra-Plumbing scene | IFC manager for sketchup 5.6.0 | IFC4 | 0 of 24 (0 %) | 0 stored, 0 from positions | 0 | 0 | 0 | 0 of 0 |
| Medical-Dental Clinic | Autodesk Revit 2013 2013, Autodesk Revit Architecture 2011 2011, Autodesk Revit MEP 2013 2013 | IFC2X3 | 4223 of 4441 (95 %) | 10221 stored, 14 from positions | 39 | 233 | 72 | 91 of 126 |
<!-- end of table -->

Pieces and links are counted in every file, so a pipe that two files share counts twice. Every piece that
was not read, such as a flexible duct, is counted with a reason in the results file. It stays in place
and is still treated as an obstacle.

## What the program does on its own

- **Connections:** taken from the file when it stores them, otherwise from the positions of the parts.
- **Services:** taken from system and type names in English and German (`config/service_words.json`).
  Pipes of unknown service are checked but never moved.
- **Same pipes in two files:** counted once. When two files hold two versions of one network, the
  program uses one of them and says so.
- **Different origins:** if the files do not lie on top of each other, the program stops with a message.

## Known limits

- **Few programs tested.** The three large models come from Revit. The BimCraft and SketchUp models are
  small examples and prove little about real projects. No freely licensed building with pipes from
  MagiCAD, ArchiCAD, Trimble Nova or DDS-CAD was found; files from such a project are needed.
- **Pipes with a socket** (Infra-Plumbing) are reported as not straight, because their width changes.
- **Flexible ducts** and bent conduits are not understood as straight pieces.
- **Clashes inside one file** are only checked between pipes and ducts or structure, not between two pipes.
- **Clinic numbers** count clashes with the structure and the ventilation file only, so that they stay
  comparable with [Phase 13](PHASE_13_CLINIC_CLASH_REPAIR.md). See `clash_files` in
  `config/buildings/medical_dental.json`.

## Run it on your own files

```bash
python -m src.building_repair path/to/folder --check-only
```

```bash
python -m src.building_repair path/to/folder
```

The first command lists problems with the files and counts clashes. The second also repairs them and
writes `experiments/buildings/<folder>/results.json`.

## Sources of the two small models

- **BimCraft plant room:** `examples/bim-plant-room-clash/bimcraft-mep-plant-room.ifc` from
  <https://github.com/getcadcraft/bimcraft>, Apache License 2.0
- **Infra-Plumbing:** `IFC 4.0.2.1 (IFC 4 ADD2 TC1)/Simple-Scene/Infra-Plumbing.ifc` from
  <https://github.com/buildingSMART/Certification-datasets>, CC BY 4.0

Checksums are in `config/buildings/`. The models themselves are not part of this repository.
