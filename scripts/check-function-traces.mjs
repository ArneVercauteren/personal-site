import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("../", import.meta.url));
const build = path.join(root, ".next");
const manifest = JSON.parse(readFileSync(path.join(root, "public/data/manifest.json"), "utf8"));
const active = manifest.snapshot_id;
if (typeof active !== "string" || !/^[a-f0-9]{64}$/.test(active)) {
  throw new Error("Invalid active snapshot in build trace check");
}

// Leave headroom for the Vercel wrapper and other deployment overhead. This
// is a conservative estimate from Next's traces, not a measured Vercel bundle.
const budget = 230_000_000;
const snapshots = path.join(root, "public/data/snapshots");
const serverTrace = path.join(build, "next-server.js.nft.json");
const minimalTrace = path.join(build, "next-minimal-server.js.nft.json");
if (!existsSync(serverTrace)) throw new Error("Missing Next.js production server trace");

function tracesIn(directory) {
  if (!existsSync(directory)) return [];
  return readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const file = path.join(directory, entry.name);
    if (entry.isDirectory()) return tracesIn(file);
    return entry.name.endsWith(".nft.json") ? [file] : [];
  });
}

function traceFiles(trace) {
  const { files } = JSON.parse(readFileSync(trace, "utf8"));
  if (!Array.isArray(files)) throw new Error(`Invalid file trace: ${trace}`);
  const result = new Set(files.map((file) => path.resolve(path.dirname(trace), file)));
  const entry = trace.slice(0, -".nft.json".length);
  if (existsSync(entry)) result.add(entry);
  return result;
}

const sizes = new Map();
function inspect(file, trace) {
  const relative = path.relative(snapshots, file);
  const snapshot = relative.split(path.sep)[0];
  if (/^[a-f0-9]{64}$/.test(snapshot) && snapshot !== active) {
    throw new Error(`Archived snapshot ${snapshot} leaked into ${path.relative(root, trace)}`);
  }
  if (!sizes.has(file)) {
    const stat = statSync(file);
    sizes.set(file, stat.isFile() ? stat.size : 0);
  }
  return sizes.get(file);
}

const shared = traceFiles(serverTrace);
const minimal = existsSync(minimalTrace) ? traceFiles(minimalTrace) : new Set();
const routes = [...tracesIn(path.join(build, "server/app")), ...tracesIn(path.join(build, "server/pages"))];
let largest = { name: "", bytes: 0 };
function check(trace, files) {
  const bytes = [...files].reduce((sum, file) => sum + inspect(file, trace), 0);
  const name = path.relative(root, trace);
  if (bytes > budget) {
    throw new Error(`${name}: traced files total ${(bytes / 1e6).toFixed(2)} MB; budget is ${budget / 1e6} MB`);
  }
  if (bytes > largest.bytes) largest = { name, bytes };
}
check(serverTrace, shared);
if (existsSync(minimalTrace)) check(minimalTrace, minimal);
for (const route of routes) {
  check(route, new Set([...shared, ...minimal, ...traceFiles(route)]));
}
console.log(`Function trace check passed (${routes.length} route traces); largest estimated bundle: ${(largest.bytes / 1e6).toFixed(2)} MB (${largest.name})`);
