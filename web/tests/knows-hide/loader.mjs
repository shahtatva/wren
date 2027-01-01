// Loads the real web/ .ts and .tsx files in memory (a TypeScript transpile, nothing written), with React
// resolved to Next's compiled React (what the App Router runs in the browser), and three stand-ins: next/link
// (a plain <a>), and @/lib/knows-api and @/lib/jobs-api (fake APIs the test controls). Ported from the 2026-12-09 review's
// D03 reproduction. Returns the loader for the test's own imports.
import fs from "node:fs";
import Module, { createRequire } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const WEB = path.resolve(HERE, "..", "..");
const NM = path.join(WEB, "node_modules");
const load = createRequire(import.meta.url);
const ts = load(path.join(NM, "typescript"));

const MAP = {
  react: path.join(NM, "next/dist/compiled/react/index.js"),
  "react/jsx-runtime": path.join(NM, "next/dist/compiled/react/jsx-runtime.js"),
  "react/jsx-dev-runtime": path.join(NM, "next/dist/compiled/react/jsx-dev-runtime.js"),
  "react-dom": path.join(NM, "next/dist/compiled/react-dom/index.js"),
  "react-dom/client": path.join(NM, "next/dist/compiled/react-dom/client.js"),
  "@/lib/knows-api": path.join(HERE, "fake-knows-api.cjs"),
  "@/lib/jobs-api": path.join(HERE, "fake-jobs-api.cjs"),
  "next/link": path.join(HERE, "next-link"), // never on disk: the module is put in the cache below
};

const { jsx } = load(MAP["react/jsx-runtime"]);
const link = new Module(MAP["next/link"]);
link.filename = MAP["next/link"];
link.exports = { __esModule: true, default: ({ href, className, children, "aria-label": label }) => jsx("a", { href, className, children, "aria-label": label }) };
link.loaded = true;
Module._cache[MAP["next/link"]] = link;

const resolve = Module._resolveFilename;
Module._resolveFilename = function (request, parent, ...rest) {
  if (MAP[request]) return MAP[request];
  if (request.startsWith("@/")) {
    const base = path.join(WEB, request.slice(2));
    for (const ext of ["", ".tsx", ".ts"]) if (fs.existsSync(base + ext) && fs.statSync(base + ext).isFile()) return base + ext;
  }
  return resolve.call(this, request, parent, ...rest);
};

const compile = (module, filename) => {
  const out = ts.transpileModule(fs.readFileSync(filename, "utf8"), {
    fileName: filename,
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
  });
  module._compile(out.outputText, filename);
};
Module._extensions[".ts"] = compile;
Module._extensions[".tsx"] = compile;

export { load };
