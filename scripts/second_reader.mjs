// Prints the box of every part of an IFC file as seen by web-ifc, in metres with Z up.
// web-ifc is not part of this project: npm install web-ifc@0.0.81 in any folder.
// Usage: node second_reader.mjs <folder of web-ifc> <file.ifc>
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { resolve } from 'node:path';

const [folder, file] = process.argv.slice(2);
const { IfcAPI, LogLevel } = createRequire(import.meta.url)(resolve(folder, 'web-ifc-api-node.js'));
const api = new IfcAPI();
await api.Init();
api.SetLogLevel(LogLevel.LOG_LEVEL_OFF);
const model = api.OpenModel(readFileSync(file), { COORDINATE_TO_ORIGIN: false, CIRCLE_SEGMENTS: 32 });
if (model < 0) throw new Error(`web-ifc cannot open ${file}`);
const boxes = {};
api.StreamAllMeshes(model, (mesh) => {
  const low = [Infinity, Infinity, Infinity], high = [-Infinity, -Infinity, -Infinity];
  for (let n = 0; n < mesh.geometries.size(); n++) {
    const placed = mesh.geometries.get(n), m = placed.flatTransformation;
    const geometry = api.GetGeometry(model, placed.geometryExpressID);
    const values = api.GetVertexArray(geometry.GetVertexData(), geometry.GetVertexDataSize());
    for (let i = 0; i < values.length; i += 6) {
      const [x, y, z] = values.subarray(i, i + 3);
      const p = [0, 1, 2].map((k) => m[k] * x + m[4 + k] * y + m[8 + k] * z + m[12 + k]);
      [p[0], -p[2], p[1]].forEach((value, k) => { low[k] = Math.min(low[k], value); high[k] = Math.max(high[k], value); });
    }
    geometry.delete();
  }
  if (low[0] < Infinity) boxes[api.GetLine(model, mesh.expressID).GlobalId.value] = [low, high];
});
console.log(JSON.stringify({ schema: api.GetModelSchema(model), boxes }));
api.CloseModel(model);
