type Point = { d: string; v: number };
export type Day = {
  d: string; equity: number; cash: number; income: number;
  open?: number; after?: number; cost?: number;
};
export type Comparison = { rows: Day[]; spy: Record<string, number>; through: string };
export type Mode = "original" | "adjusted" | "matched" | "full";

// Rebase only at the first displayed close. No future allocation can set
// yesterday's exposure. Missing dates invalidate the comparison.
export function compare(points: Point[], spy: Point[], data: Comparison, mode: Mode) {
  const values = new Map(spy.map(p => [p.d, p.v]));
  const rows = data.rows.filter(r => r.d >= points[0]?.d && r.d <= points.at(-1)!.d);
  if (points.length < 2 || rows.length !== points.length ||
      rows.some((r,i) => r.d !== points[i].d || r.equity !== points[i].v ||
        !(values.get(r.d)! > 0) || !(r.cash >= 0 && r.cash <= r.equity))) return null;
  let account = points[0].v, market = account, income = 0;
  const strategy = [points[0]], benchmark = [{d: points[0].d, v: market}];
  for (let i=1; i<rows.length; i++) {
    const prev = rows[i-1], cur = rows[i];
    const exposure = 1 - prev.cash / prev.equity;
    const change = values.get(cur.d)! / values.get(prev.d)! *
      (mode === "original" ? 1 : data.spy[cur.d] ?? 1) - 1;
    market *= 1 + change * (mode === "matched" ? exposure : 1);
    income += cur.income;
    if (mode === "full") {
      const invested = prev.equity - prev.cash;
      if (!(invested > 0)) return null;
      if (cur.open !== undefined && cur.after !== undefined) {
        // Old basket overnight, new basket intraday. Deduct recorded costs
        // once via after-trade cash, scaled to the new invested amount.
        const newBook = cur.open - cur.after - (cur.cost ?? 0);
        if (!(newBook > 0)) return null;
        account *= (cur.open - prev.cash + cur.income) / invested *
          (cur.equity - cur.after - (cur.cost ?? 0)) / newBook;
      } else {
        account *= 1 + (cur.equity - prev.equity + cur.income) / invested;
      }
    } else {
      account = cur.equity + (mode === "original" ? 0 : income);
    }
    if (!(account > 0 && market > 0 && Number.isFinite(account + market))) return null;
    strategy.push({d:cur.d,v:account});
    benchmark.push({d:cur.d,v:market});
  }
  return {strategy, benchmark, rows};
}
