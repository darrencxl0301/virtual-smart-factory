// Compile Structured Text with the STruC++ library API, mirroring OpenPLC Editor's program-build-pipeline:
// debug:true -> generated_debug.cpp + debug-map.json (the runtime .so needs strucpp::debug::* symbols from it).
// Usage: node tools/strucpp_compile.mjs <strucpp-dir> <input.st> <out-dir> <md5>
import { readFileSync, writeFileSync, mkdirSync } from "node:fs";
import { basename, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";

const [, , strucppDir, input, outDir, md5 = ""] = process.argv;
const lib = await import(pathToFileURL(resolve(strucppDir, "dist/node/index.js")).href);
const source = readFileSync(input, "utf-8");
const result = lib.compile(source, {
  headerFileName: "generated.hpp",
  fileName: basename(input),
  debug: true,
  lineMapping: true,
  libraries: lib.discoverStlibs(resolve(strucppDir, "libs")),
  providedHeaders: [],
  md5,
});
if (!result.success) {
  console.error(JSON.stringify(result.errors, null, 2));
  process.exit(1);
}
mkdirSync(outDir, { recursive: true });
const files = [];
if (result.cppFiles?.length) for (const f of result.cppFiles) files.push([f.name, f.content]);
else files.push(["generated.cpp", result.cppCode]);
files.push(["generated.hpp", result.headerCode]);
if (result.libraryHeader) files.push([result.libraryHeader.name, result.libraryHeader.content]);
if (result.debugTableCpp !== undefined) files.push(["generated_debug.cpp", result.debugTableCpp]);
if (result.debugMap !== undefined) files.push(["debug-map.json", JSON.stringify(result.debugMap, null, 2)]);
for (const [name, content] of files) writeFileSync(join(outDir, name), content);
console.log(JSON.stringify({ files: files.map(([n]) => n), warnings: result.warnings.length }));
