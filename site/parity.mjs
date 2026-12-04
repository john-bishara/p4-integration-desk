// Parity runner: load the built site's Pyodide and engine.zip in Node and diagnose every input.
//   node site/parity.mjs <built_site_dir> <inputs.json>   -> prints {id: result} as JSON
// tests/test_static_site.py compares this with the same engine run in CPython.
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import path from "node:path";

const site = path.resolve(process.argv[2]);
const inputs = JSON.parse(readFileSync(process.argv[3], "utf8"));
const { loadPyodide } = await import(pathToFileURL(path.join(site, "pyodide", "pyodide.mjs")).href);
const py = await loadPyodide({ indexURL: path.join(site, "pyodide") + path.sep });
py.unpackArchive(new Uint8Array(readFileSync(path.join(site, "engine.zip"))), "zip", { extractDir: "/home/pyodide/engine" });
py.runPython("import sys; sys.path.insert(0, '/home/pyodide/engine')");
const engine = py.pyimport("browser_engine");
const out = {};
for (const [id, text] of Object.entries(inputs)) out[id] = JSON.parse(await engine.diagnose(text));
process.stdout.write(JSON.stringify(out));
