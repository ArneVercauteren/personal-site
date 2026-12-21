import type { CostModel } from "./data";

type Point = { d: string; v: number };
type Day = {
  d: string; equity: number; cash: number; income: number;
  open?: number; after?: number; cost?: number;
};
type Schedule = { linear: number; slices: number[][] };
type Sizing = Record<string, { entry: Schedule; rebalance?: Schedule }>;
type Comparison = { rows: Day[]; spy: Record<string, number>; through: string };

export function parseAmount(raw: string) {
  const clean = raw.trim().replace(/^\$\s*/, "");
  if (!/^(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?$/.test(clean)) return NaN;
  const n = Number(clean.replaceAll(",", ""));
  return n >= 1 && n <= 1e12 ? n : NaN;
}

// Mirror paper_trading.costs on actual order sizes. Old and new weights
// are each normalized to their own invested capital, excluding cash.
export function tradeCost(plan: Schedule, before: number, target: number, cfg: CostModel) {
  const maxDays = cfg.execution_max_days ?? 3;
  const participation = cfg.execution_participation_rate ?? 0.01;
  const impact = cfg.volume_impact_coef ?? 0.5;
  let total = 0;
  for (const [old, next, adv, sigma] of plan.slices) {
    const order = Math.abs(next * target - old * before);
    if (!order) continue;
    let rate = plan.linear;
    if (impact > 0) {
      if (!(adv > 0)) rate += 0.05;
      else if (maxDays <= 0) rate += impact * Math.sqrt(order / adv);
      else {
        const days = Math.min(maxDays, Math.max(1, Math.ceil(order / (adv * participation))));
        rate += impact * sigma * Math.sqrt(order / (days * adv))
          + (cfg.execution_delay_risk_coef ?? 0.25) * sigma * Math.sqrt((days - 1) / 252)
          + (cfg.execution_overflow_penalty_bps ?? 500) / 10000 *
            Math.max(0, 1 - days * participation * adv / order);
      }
    }
    total += order * rate;
  }
  return total;
}

export function simulate(amount: number, from: string, to: string, spy: Point[],
                         data: Comparison, sizing: Sizing, cfg: CostModel) {
  const cap = cfg.impact_book_cap ?? 0;
  const rows = data.rows.filter(r => r.d >= from && r.d <= to);
  const prices = spy.filter(p => p.d >= from && p.d <= to);
  if (!(amount > 0 && cap > 0) || rows.length < 2 || rows.length !== prices.length ||
      from < data.rows[0]?.d || to > data.through ||
      rows.some((r,i) => r.d !== prices[i].d || !(prices[i].v > 0) ||
        (i > 0 && r.d <= rows[i-1].d) || !(r.equity > r.cash && r.cash >= 0))) return null;

  const start = rows[0].d;
  const entry = sizing[start]?.entry;
  if (!entry?.slices.length) return null;
  const entryCost = tradeCost(entry, 0, Math.min(cap, amount), cfg);
  const initialBook = Math.min(cap, amount - entryCost);
  if (!(initialBook > 0)) return null;
  let invested = initialBook, cash = amount - entryCost - invested;
  let market = amount, costs = entryCost;
  // The starting point is capital contributed just before the closing trade.
  const strategy = [{d:start, v:amount}], benchmark = [{d:start, v:amount}];
  for (let i=1; i<rows.length; i++) {
    const prev = rows[i-1], cur = rows[i];
    market *= prices[i].v / prices[i-1].v * (data.spy[cur.d] ?? 1);
    const scale = invested / (prev.equity - prev.cash);
    const review = sizing[prev.d]?.rebalance;
    if (cur.open !== undefined) {
      if (!review?.slices.length || cur.after === undefined || cur.cost === undefined) return null;
      const newBook = cur.open - cur.after - cur.cost;
      if (!(newBook > 0)) return null;
      // Target weight and cost fraction are fixed at review, then applied
      // at the next open. Strip out the published account's own fee.
      const nav = invested + cash;
      const target = Math.min(cap, nav);
      const arrival = cash + scale * (cur.open - prev.cash + cur.income);
      const fee = tradeCost(review, invested, target, cfg) * arrival / nav;
      costs += fee;
      const bought = Math.min(arrival - fee, arrival * (target / nav));
      cash = arrival - fee - bought;
      invested = bought * (cur.equity - cur.cash) / newBook;
    } else {
      if (review || cur.after !== undefined || cur.cost !== undefined) return null;
      cash += scale * (cur.cash - prev.cash + cur.income);
      invested = scale * (cur.equity - cur.cash);
    }
    if (!(invested > 0 && cash >= -0.0001 && market > 0 && Number.isFinite(invested + cash + market))) return null;
    strategy.push({d:cur.d, v:invested + cash});
    benchmark.push({d:cur.d, v:market});
  }
  return {strategy, benchmark, initialBook, entryCost, costs, cash, invested, market};
}
