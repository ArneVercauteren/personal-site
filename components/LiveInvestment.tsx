"use client";

import { useState } from "react";
import type { Benchmark, CostModel } from "@/lib/data";
import { money, signedPct, shortDate } from "@/lib/format";
import { parseAmount, simulate } from "@/lib/liveComparison";
import data from "@/public/data/gen0194-comparison.json";
import sizing from "@/public/data/gen0194-sizing.json";
import { RegimeEquityChart } from "./RegimeEquityChart";

const fix = "2026-10-15";
const first = data.rows[0].d;
const field = "block mt-1 w-full min-w-0 rounded border border-hair bg-panel px-3 py-2 font-mono text-sm text-ink [color-scheme:dark]";
const chip = "rounded border border-hair px-2 py-1 text-xs hover:text-accent aria-pressed:border-accent aria-pressed:text-accent";
const dollars = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });

export function LiveInvestment({ benchmark, model }: { benchmark: Benchmark; model: CostModel }) {
  const cap = model.impact_book_cap ?? 0;
  const capacityInput = cap.toLocaleString("en-US", { maximumFractionDigits: 2 });
  const capacityAmount = parseAmount(capacityInput);
  const hasCapacity = Number.isFinite(capacityAmount);
  const [input, setInput] = useState(hasCapacity ? capacityInput : "100,000");
  const [from, setFrom] = useState(fix);
  const [to, setTo] = useState(data.through);
  const amount = parseAmount(input);
  const result = simulate(amount, from, to, benchmark.equity_curve, data, sizing, model);
  const ending = result?.strategy.at(-1)?.v ?? 0;
  const gap = ending - (result?.market ?? 0);
  const start = result?.strategy[0].d ?? from;
  const end = result?.strategy.at(-1)?.d ?? to;

  return (
    <section className="panel my-8 min-w-0 space-y-5 p-4 sm:p-6" aria-labelledby="investment-title">
      <div>
        <p className="font-mono text-xs uppercase tracking-widest text-accent">Investment simulator</p>
        <h2 id="investment-title" className="mt-1 font-serif text-3xl text-ink">gen0194 vs fully invested SPY</h2>
        <p className="mt-2 text-sm text-ink-muted">
          Both start with the same amount at the first trading close in your range.
          gen0194 targets up to {money(cap)} at entry and each rebalance review. Excess cash earns no interest.
        </p>
      </div>
      <div className="grid gap-3 text-sm text-ink-muted sm:grid-cols-2 lg:grid-cols-4">
        <div className="min-w-0 sm:col-span-2">
          <label>Starting amount (USD)
            <input className={field} inputMode="decimal" value={input} aria-invalid={!Number.isFinite(amount)}
              onChange={e => setInput(e.target.value)} />
          </label>
          <div className="mt-2 flex flex-wrap gap-2">
            {[10000, 100000, 1000000, 50000000].filter(n => n !== capacityAmount).map(n => (
              <button key={n} className={chip} aria-pressed={amount === n}
                onClick={() => setInput(n.toLocaleString("en-US"))}>{money(n)}</button>
            ))}
            {hasCapacity && (
              <button className={chip} aria-pressed={amount === capacityAmount}
                onClick={() => setInput(capacityInput)}>Capacity</button>
            )}
          </div>
        </div>
        <div className="grid min-w-0 gap-x-3 gap-y-2 sm:col-span-2 sm:grid-cols-2">
          <label className="min-w-0">Start date
            <input type="date" className={field} min={first} max={data.through} value={from}
              onChange={e => setFrom(e.target.value)} />
          </label>
          <label className="min-w-0">End date
            <input type="date" className={field} min={first} max={data.through} value={to}
              onChange={e => setTo(e.target.value)} />
          </label>
          <div className="flex flex-wrap gap-2 sm:col-span-2">
            <button className={chip} aria-pressed={from === fix && to === data.through}
              onClick={() => { setFrom(fix); setTo(data.through); }}>Since fixes</button>
            <button className={chip} aria-pressed={from === first && to === data.through}
              onClick={() => { setFrom(first); setTo(data.through); }}>All replay dates</button>
          </div>
        </div>
      </div>
      {start < fix && <p className="text-sm text-ink">Results before October 15, 2026 may reflect rebalancing and accounting bugs.</p>}
      {!result ? (
        <p role="alert" className="text-sm text-ink">{!Number.isFinite(amount)
          ? "Enter $1 to $1,000,000,000,000 with up to two decimal places."
          : "Choose at least two trading closes with complete data in the available range."}</p>
      ) : (
        <>
          <div aria-live="polite">
            <p className="mb-3 text-xs text-ink-muted">Estimated values · {shortDate(start)} – {shortDate(end)}</p>
            <div className="grid gap-4 border-y border-hair py-4 sm:grid-cols-3">
              {[
                ["gen0194", dollars.format(ending), signedPct(ending / amount - 1, 2)],
                ["SPY", dollars.format(result.market), signedPct(result.market / amount - 1, 2)],
                ["Difference", dollars.format(gap), (gap / amount * 100).toFixed(2) + " pp"],
              ].map(([label, value, change]) => (
                <div key={label} className="min-w-0">
                  <p className="text-sm text-ink-muted">{label}</p>
                  <p className="break-words font-mono text-lg text-ink lg:text-xl">{value}</p>
                  <p className="font-mono text-sm text-ink-muted">{change}</p>
                </div>
              ))}
            </div>
          </div>
          <RegimeEquityChart points={result.strategy} seriesName="gen0194" currency="USD"
            benchmark={{...benchmark, name:"SPY · total return", equity_curve:result.benchmark}}
            regimes={[{kind:"live", start, end}]} liveSince="2026-06-15"
            implementationFixDate={start < fix ? fix : undefined} />
          <p className="text-sm text-ink-muted">
            gen0194 started with {dollars.format(result.initialBook)} invested and {dollars.format(amount - result.entryCost - result.initialBook)} in cash after entry costs.
            Estimated trading costs over the period were {dollars.format(result.costs)}.
          </p>
          <details className="text-sm text-ink-muted">
            <summary className="cursor-pointer text-ink">How the replay works</summary>
            <div className="mt-3 max-w-prose space-y-2">
              <p>Each start date buys the basket held at that close. Holdings drift between reviews. New weights take effect at the next open, so invested value can move above the target.</p>
              <p>Costs include estimated commission, slippage and market impact. Historical liquidity and volatility inputs are partly reconstructed. Both accounts allow fractional shares. SPY reinvests dividends and has no trading charge.</p>
              <p>Strategy dividends missing from recorded prices are credited as cash. Ending values use closing prices without selling. The published paper account below has its own starting balance and history.</p>
              <p>Replay data starts on August 21, 2026, the first available daily ledger close. Ending strategy cash was {dollars.format(result.cash)}.</p>
              <a className="block text-accent underline" download href="/data/gen0194-comparison.json">Download allocation and dividend audit (JSON)</a>
            </div>
          </details>
        </>
      )}
    </section>
  );
}
