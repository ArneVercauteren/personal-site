import { readFileSync, readdirSync } from "node:fs";

// The public archive remains available as static assets, but server functions
// only read the content-addressed snapshot selected by the build's manifest.
const dataDirectory = new URL("./public/data/", import.meta.url);
const manifest = JSON.parse(readFileSync(new URL("manifest.json", dataDirectory), "utf8"));
const snapshotId = manifest.snapshot_id;
if (typeof snapshotId !== "string" || !/^[a-f0-9]{64}$/.test(snapshotId)) {
  throw new Error("Cannot configure output tracing: invalid active snapshot ID");
}
const snapshotDirectories = readdirSync(new URL("snapshots/", dataDirectory), { withFileTypes: true })
  .filter((entry) => entry.isDirectory() && /^[a-f0-9]{64}$/.test(entry.name))
  .map((entry) => entry.name);
if (!snapshotDirectories.includes(snapshotId)) {
  throw new Error("Cannot configure output tracing: active snapshot directory is missing");
}
const archivedSnapshots = snapshotDirectories
  .filter((id) => id !== snapshotId)
  .sort()
  .map((id) => `./public/data/snapshots/${id}/**/*`);
const snapshotRuntimeFiles = [
  "./public/data/manifest.json",
  `./public/data/snapshots/${snapshotId}/**/*`,
  "./paper_trading/strategies/*.json",
];

/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  outputFileTracingExcludes: {
    '/*': archivedSnapshots,
    'next-server': archivedSnapshots,
  },
  outputFileTracingIncludes: {
    '/astralanx/live': snapshotRuntimeFiles,
    '/astralanx/live/**': snapshotRuntimeFiles,
    '/sitemap.xml': snapshotRuntimeFiles,
  },
  // Next 16's CLI checker cannot reliably parse `tsc --showConfig` under
  // constrained build environments. The TypeScript API checker performs the
  // same validation without spawning that CLI subprocess.
  experimental: {
    useTypeScriptCli: false,
  },
};

export default nextConfig;
