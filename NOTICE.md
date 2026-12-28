# Third-party data notices

The viewer and `experiments/digitalhub_v1/` contain geometry and measurements derived from
the public building models below. This file covers only that data. No licence has been chosen
for this repository's own code.

## DigitalHub

- Source: <https://github.com/RWTH-E3D/DigitalHub>, revision `36565d529b4dadeca625de2b793d7e16700171e9`
- Report: DOI `10.18154/RWTH-2020-11683`
- Changes: selected elements were tessellated, cropped and combined with this project's routes.
- Files: `viewer/digitalhub_phase11b_*`, `experiments/digitalhub_v1/`

> MIT License
>
> Copyright (c) 2020 RWTH Aachen University - E3D Institute of Energy Efficiency and Sustainable Building
>
> Permission is hereby granted, free of charge, to any person obtaining a copy
> of this software and associated documentation files (the "Software"), to deal
> in the Software without restriction, including without limitation the rights
> to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
> copies of the Software, and to permit persons to whom the Software is
> furnished to do so, subject to the following conditions:
>
> The above copyright notice and this permission notice shall be included in all
> copies or substantial portions of the Software.
>
> THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
> IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
> FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
> AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
> LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
> OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
> SOFTWARE.

## Medical-Dental Clinic

- Source: <https://github.com/buildingsmart-community/Community-Sample-Test-Files>, revision
  `7ddf57a201f88a0c213d5322b02ed15e94a60a40`
- Licence: [Creative Commons Attribution 4.0 International](https://creativecommons.org/licenses/by/4.0/),
  as recorded in `validation/ifc_samples/manifest.json`
- Changes: elements were tessellated, simplified into viewer chunks and compared for clashes.
- Files: `viewer/medical_dental_*`, `experiments/buildings/medical_dental/`, and the generated page
  `viewer/building/medical_dental.html`, which also shows this project's rerouted pipes

## three.js

- Source: <https://github.com/mrdoob/three.js>, version 0.160.0, MIT License, copyright 2010-2023 three.js authors
- Used by: the generated page `viewer/building/medical_dental.html`, which embeds the library with its licence header
