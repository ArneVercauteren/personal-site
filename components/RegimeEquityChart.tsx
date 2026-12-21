"use client";

import { useId, useState } from "react";
import {
  Area,
  AreaChart,
  CartesianGrid,
  Line,
  ReferenceArea,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import type { Benchmark, EquityPoint } from "@/lib/data";
import { axisDate, compactMoney, money, shortDate, spanDays } from "@/lib/format";
import { scaledBenchmarkOverlay } from "@/components/charts/benchmarkOverlay";
import { CHART } from "@/components/charts/chartColors";
import {
  IMPLEMENTATION_WARNING_COLOR,
  IMPLEMENTATION_WARNING_LABEL,
  IMPLEMENTATION_WARNING_NOTE,
  implementationWarningWindow,
} from "@/lib/paperTradingCaveats";

export type RegimeKind = "training" | "oos" | "live";

export interface Regime {
  start: string;
  end: string;
  kind: RegimeKind;
  label?: string;
}

const REGIME_STYLE: Record<RegimeKind, { color: string; name: string }> = {
  training: { color: CHART.inkMuted, name: "Training (in-sample)" },
  oos: { color: CHART.accent, name: "Out-of-sample" },
  live: { color: CHART.gain, name: "Live (paper)" },
};

// Continuous equity curve with lifecycle bands behind it. On the strategy
// detail page, everything before the live marker is shaded as out-of-sample
// backtest history and everything after it as live paper history. The line is
// one tone; the regimes are translucent bands so the whole history reads as one
// curve. Boundaries snap to the nearest curve date.
export function RegimeEquityChart({
  points,
  regimes,
  benchmark,
  currency = "USD",
  liveSince,
  implementationFixDate,
  seriesName = "Account equity",
  height = 260,
}: {
  points: EquityPoint[];
  regimes: Regime[];
  benchmark?: Benchmark;
  currency?: string;
  liveSince?: string;
  implementationFixDate?: string;
  seriesName?: string;
  height?: number;
}) {
  const rawId = useId().replace(/:/g, "");
  const gradientId = `regime-equity-${rawId}`;
  const [showBenchmark, setShowBenchmark] = useState(Boolean(benchmark));
  const [logScale, setLogScale] = useState(false);
  if (points.length < 2) return null;

  const dates = points.map((p) => p.d);
  const first = dates[0];
  const last = dates[dates.length - 1];
  // Snap a [start,end] window onto the curve's category axis. ReferenceArea
  // needs both bounds to be values present in the data, so we clamp+snap.
  const snap = (start: string, end: string): [string, string] | null => {
    const lo = start < first ? first : start;
    const hi = end > last ? last : end;
    if (lo > last || hi < first || lo > hi) return null;
    const x1 = dates.find((d) => d >= lo) ?? null;
    let x2: string | null = null;
    for (let i = dates.length - 1; i >= 0; i--) {
      if (dates[i] <= hi) {
        x2 = dates[i];
        break;
      }
    }
    return x1 && x2 && x1 <= x2 ? [x1, x2] : null;
  };

  const bands = regimes
    .map((r) => ({ regime: r, span: snap(r.start, r.end) }))
    .filter((b): b is { regime: Regime; span: [string, string] } => b.span !== null);

  const { overlay, values: benchmarkValues } = scaledBenchmarkOverlay(points, benchmark);
  const benchmarkVisible = Boolean(benchmark && showBenchmark && benchmarkValues.length > 1);
  const values = benchmarkVisible ? points.map((p) => p.v).concat(benchmarkValues) : points.map((p) => p.v);
  const min = Math.min(...values);
  const max = Math.max(...values);
  const pad = (max - min) * 0.08 || max * 0.02;
  // Log scale needs strictly-positive, slightly-padded bounds; linear keeps the
  // additive padding. Bands and the y-axis share these bounds.
  const loBound = logScale ? Math.max(min * 0.9, 1e-9) : min - pad;
  const hiBound = logScale ? max * 1.1 : max + pad;
  // Compact y labels (e.g. "$147M") once values run into the millions, where a
  // full "$146,638,651" would overflow the axis; full money below that.
  const fmtY = (v: number) => (max >= 1_000_000 ? compactMoney(v, currency) : money(v, currency));
  const span = spanDays(first, last);
  const up = points[points.length - 1].v >= points[0].v;
  const stroke = up ? CHART.gain : CHART.loss;

  const warning = implementationWarningWindow(dates, liveSince, implementationFixDate);
  const markerD = liveSince && liveSince >= first && liveSince <= last
    ? (dates.find((d) => d >= liveSince) ?? null)
    : null;

  // Which regime kinds actually rendered — drives the legend.
  const shownKinds = Array.from(new Set(bands.map((b) => b.regime.kind)));
  const data = points.map((p, i) => ({ ...p, vBenchmark: overlay[i]?.vBenchmark ?? null }));
  const BenchmarkToggle = benchmark ? (
    <label className="inline-flex cursor-pointer items-center gap-1.5">
      <input
        type="checkbox"
        checked={showBenchmark}
        onChange={(e) => setShowBenchmark(e.target.checked)}
        className="h-3 w-3 accent-accent"
      />
      <span className="inline-block h-0 w-3 border-t border-dashed" style={{ borderColor: CHART.benchmark }} />
      {benchmark.name}
    </label>
  ) : null;
  const LogToggle = (
    <label className="inline-flex cursor-pointer items-center gap-1.5">
      <input
        type="checkbox"
        checked={logScale}
        onChange={(e) => setLogScale(e.target.checked)}
        className="h-3 w-3 accent-accent"
      />
      Log scale
    </label>
  );

  return (
    <div>
      <div
        role="img"
        aria-label={`Lifecycle equity from ${shortDate(first)} to ${shortDate(last)}, moving from ${money(points[0].v, currency)} to ${money(points.at(-1)!.v, currency)} across ${shownKinds.map((kind) => REGIME_STYLE[kind].name).join(", ")}.`}
        style={{ width: "100%", height }}
      >
        <ResponsiveContainer minWidth={0} initialDimension={{ width: 800, height }}>
          <AreaChart data={data} margin={{ top: 4, right: 4, bottom: 0, left: 0 }}>
            <defs>
              <linearGradient id={gradientId} x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={stroke} stopOpacity={0.18} />
                <stop offset="100%" stopColor={stroke} stopOpacity={0} />
              </linearGradient>
            </defs>
            <CartesianGrid stroke={CHART.grid} strokeDasharray="2 4" vertical={false} />
            {bands.map((b, i) => (
              <ReferenceArea
                key={`${b.regime.kind}-${i}`}
                x1={b.span[0]}
                x2={b.span[1]}
                y1={loBound}
                y2={hiBound}
                fill={REGIME_STYLE[b.regime.kind].color}
                fillOpacity={0.1}
                stroke="none"
                ifOverflow="hidden"
              />
            ))}
            {warning.affected ? (
              <ReferenceArea
                x1={warning.affected[0]}
                x2={warning.affected[1]}
                fill={IMPLEMENTATION_WARNING_COLOR}
                fillOpacity={0.14}
                stroke="none"
                ifOverflow="hidden"
              />
            ) : null}
            <XAxis
              dataKey="d"
              tickFormatter={(d: string) => axisDate(d, span)}
              tick={{ fill: CHART.inkMuted, fontSize: 10 }}
              tickLine={false}
              axisLine={{ stroke: CHART.grid }}
              minTickGap={36}
            />
            <YAxis
              width={56}
              domain={[loBound, hiBound]}
              tickFormatter={fmtY}
              tick={{ fill: CHART.inkMuted, fontSize: 10 }}
              tickLine={false}
              axisLine={false}
              {...(logScale ? { scale: "log" as const, allowDataOverflow: true } : {})}
            />
            <Tooltip
              cursor={{ stroke: CHART.inkMuted, strokeDasharray: "3 3" }}
              contentStyle={{
                background: CHART.panel,
                border: `1px solid ${CHART.grid}`,
                borderRadius: 6,
                fontSize: 12,
              }}
              labelStyle={{ color: CHART.inkMuted }}
              itemStyle={{ color: CHART.ink }}
              labelFormatter={(d) => shortDate(String(d))}
              formatter={(v, name) => [
                money(Number(v), currency),
                name === "vBenchmark" ? (benchmark?.name ?? "S&P 500") : seriesName,
              ]}
            />
            {markerD ? (
              <ReferenceLine
                x={markerD}
                stroke={CHART.accent}
                strokeDasharray="3 3"
                label={{
                  value: "Live",
                  position: "insideTopRight",
                  fill: CHART.accent,
                  fontSize: 10,
                }}
              />
            ) : null}
            {warning.marker ? (
              <ReferenceLine
                x={warning.marker}
                stroke={IMPLEMENTATION_WARNING_COLOR}
                strokeWidth={2}
                strokeDasharray="4 3"
                label={{
                  value: IMPLEMENTATION_WARNING_LABEL,
                  position: warning.marker === first ? "insideBottomRight" : "insideBottomLeft",
                  fill: IMPLEMENTATION_WARNING_COLOR,
                  fontSize: 10,
                }}
              />
            ) : null}
            <Area
              type="monotone"
              dataKey="v"
              stroke={stroke}
              strokeWidth={1.5}
              fill={`url(#${gradientId})`}
              dot={false}
              activeDot={{ r: 3, fill: stroke }}
              isAnimationActive={false}
            />
            {benchmarkVisible ? (
              <Line
                type="monotone"
                dataKey="vBenchmark"
                stroke={CHART.benchmark}
                strokeWidth={1.35}
                strokeDasharray="2 3"
                dot={false}
                activeDot={{ r: 3, fill: CHART.benchmark }}
                connectNulls={false}
                isAnimationActive={false}
              />
            ) : null}
          </AreaChart>
        </ResponsiveContainer>
      </div>
      <p className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 font-mono text-[10px] text-ink-muted">
        {shownKinds.map((k) => (
          <span key={k} className="inline-flex items-center gap-1.5">
            <span
              className="inline-block h-2.5 w-2.5 rounded-sm"
              style={{ backgroundColor: REGIME_STYLE[k].color, opacity: 0.5 }}
            />
            {REGIME_STYLE[k].name}
          </span>
        ))}
        {BenchmarkToggle}
        {LogToggle}
      </p>
      {warning.affected || warning.marker ? (
        <p className="mt-2 text-xs text-ink-muted">
          <span className="font-semibold" style={{ color: IMPLEMENTATION_WARNING_COLOR }}>
            Implementation caution.{" "}
          </span>
          {IMPLEMENTATION_WARNING_NOTE}
        </p>
      ) : null}
    </div>
  );
}
