import { spawn } from "node:child_process";
import { readFileSync } from "node:fs";
import AxeBuilder from "@axe-core/playwright";
import { chromium } from "playwright";

const port = 3137;
const origin = `http://127.0.0.1:${port}`;
const server = spawn(process.execPath, ["node_modules/next/dist/bin/next", "start", "-p", String(port)], {
  stdio: ["ignore", "pipe", "pipe"],
});
let serverLog = "";
server.stdout.on("data", (chunk) => { serverLog += chunk; });
server.stderr.on("data", (chunk) => { serverLog += chunk; });

async function ready() {
  for (let attempt = 0; attempt < 60; attempt += 1) {
    try {
      const response = await fetch(`${origin}/astralanx/live`);
      if (response.ok) return;
    } catch {}
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  throw new Error(`Next server did not become ready:\n${serverLog}`);
}

let browser;
let context;
try {
  await ready();
  browser = await chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined,
    args: ["--no-sandbox"],
  });
  context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  const page = await context.newPage();
  for (const route of ["/astralanx/live", "/astralanx/live/gen0194"] ) {
    await page.goto(`${origin}${route}`, { waitUntil: "networkidle" });
    const results = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze();
    if (results.violations.length) {
      throw new Error(`${route} accessibility violations:\n${results.violations.map((item) => {
        const nodes = item.nodes.map((node) => `  ${node.target.join(" ")}: ${node.failureSummary}`).join("\n");
        return `${item.id}: ${item.help}\n${nodes}`;
      }).join("\n")}`);
    }
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    if (overflow > 1) throw new Error(`${route} has ${overflow}px horizontal overflow at 1280px`);
    if (!(await page.getByRole("heading", { level: 1 }).first().isVisible())) {
      throw new Error(`${route} lost its visible primary heading`);
    }
  }
  await page.setViewportSize({ width: 390, height: 844 });
  for (const route of ["/astralanx/live", "/astralanx/live/gen0194"] ) {
    await page.goto(`${origin}${route}`, { waitUntil: "networkidle" });
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    if (overflow > 1) throw new Error(`${route} has ${overflow}px horizontal overflow at 390px`);
  }
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto(`${origin}/astralanx/live/gen0194`, { waitUntil: "networkidle" });
  const simulator = page.getByRole("region", { name: "gen0194 vs fully invested SPY" });
  const manifest = JSON.parse(readFileSync("public/data/manifest.json", "utf8"));
  const index = JSON.parse(readFileSync(`public/data/snapshots/${manifest.snapshot_id}/index.json`, "utf8"));
  const capacity = index.strategies.find(s => s.id === "gen0194").cost_model.impact_book_cap;
  const capacityInput = capacity.toLocaleString("en-US", { maximumFractionDigits: 2 });
  const amount = simulator.getByLabel("Starting amount (USD)");
  const capacityPreset = simulator.getByRole("button", { name: "Capacity", exact: true });
  if (await amount.inputValue() !== capacityInput || await capacityPreset.getAttribute("aria-pressed") !== "true") {
    throw new Error("default amount did not match the strategy capacity");
  }
  await simulator.getByText("Estimated values", {exact:false}).waitFor();
  const amountPreset = capacityInput === "50,000,000" ? "1,000,000" : "50,000,000";
  await simulator.getByRole("button", { name: "$" + amountPreset, exact: true }).click();
  if (await amount.inputValue() !== amountPreset) throw new Error("amount preset failed");
  await amount.fill("123,456.78");
  await simulator.getByLabel("Start date").fill("2026-12-12");
  await simulator.getByLabel("End date").fill("2026-12-14");
  await simulator.getByRole("alert").waitFor();
  await simulator.getByRole("button", { name: "Since fixes" }).click();
  await simulator.getByText("Estimated values", {exact:false}).waitFor();
  if (await amount.inputValue() !== "123,456.78") throw new Error("date reset changed capital");
  await capacityPreset.click();
  if (await amount.inputValue() !== capacityInput) throw new Error("capacity preset failed to restore default");
  await simulator.getByText("Estimated values", {exact:false}).waitFor();
  const postFixes = page.getByRole("button", { name: "Post-fixes live", exact: true });
  await postFixes.click();
  if (await postFixes.getAttribute("aria-pressed") !== "true") {
    throw new Error("post-fixes preset did not become active");
  }
  if (await page.getByLabel("From", { exact: true }).inputValue() !== "2026-10-15") {
    throw new Error("post-fixes preset did not start on October 15, 2026");
  }
  const status = page.getByRole("status").filter({ hasText: "observations from" });
  if (!(await status.isVisible())) throw new Error("post-fixes performance summary missing");
  const live = page.getByRole("button", { name: "Live", exact: true });
  await live.click();
  if (await live.getAttribute("aria-pressed") !== "true" ||
      await page.getByLabel("From", { exact: true }).inputValue() !== "2026-06-15") {
    throw new Error("live preset failed to restore deployment date");
  }
  const checkbox = page.getByRole("checkbox").first();
  await checkbox.focus();
  const before = await checkbox.isChecked();
  await page.keyboard.press("Space");
  if ((await checkbox.isChecked()) === before) throw new Error("chart control did not respond to keyboard input");
  console.log("rendered-page accessibility and layout checks passed");
} finally {
  await context?.close();
  await browser?.close();
  server.kill("SIGTERM");
}
