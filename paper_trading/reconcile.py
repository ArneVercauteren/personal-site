"""An additive, reproducible cash-distribution view. Never mutate the trading book."""

from __future__ import annotations

import csv
import json
import math
from pathlib import Path
from datetime import date, datetime, timedelta, timezone

ROOT = Path(__file__).resolve().parents[1]
CUT = "2026-12-18"
SID = "gen0194"
# Nov 18–23 were marked together, using the Nov 17 basis_rebased event.
CATCH_UP = {("2026-11-19", "NVDY"), ("2026-11-23", "HL")}
OUT = ROOT / "public/data" / f"{SID}-comparison.json"
REVIEW = Path(__file__).with_name("reviewed_distributions.csv")


def reviewed():
    with REVIEW.open() as f:
        return {
            (r["date"], r["ticker"]): (float(r["usd"]), float(r["prior_close"] or 0))
            for r in csv.DictReader(f)
        }


def index_events(events):
    marks, fills, credits = {}, {}, set()
    for e in events:
        d, kind, p = e["session"], e["event_type"], e["payload"]
        if kind == "session_marked":
            if d in marks:
                raise ValueError(f"duplicate mark {d}")
            marks[d] = p
        elif kind == "fills_applied":
            fills[d] = p
        elif kind == "basis_rebased":
            credits.update((d, t) for t in p["factors"])
    return marks, fills, credits


def build(events, distributions, benchmark, embedded=()):
    marks, fills, credits = index_events(events)
    costs = {
        e["session"]: e["payload"]["amount"]
        for e in events
        if e["event_type"] == "costs_charged"
    }
    days = sorted(marks)
    prior = dict(zip(days[1:], days))
    adjustments, log, spy = {}, [], {}
    for (d, t), values in sorted(distributions.items()):
        amount, close = values[:2]
        if d > days[-1]:
            continue
        if not (math.isfinite(amount) and amount > 0):
            raise ValueError(f"invalid distribution {d} {t}")
        if t == "SPY":
            if not math.isfinite(close) or close <= amount or d not in benchmark:
                raise ValueError(f"invalid SPY anchor {d}")
            # Replace just the ex-date return. Reapplying this to the original
            # benchmark is idempotent even if the vendor adjusts days later.
            ratio = benchmark[d] / benchmark[max(x for x in benchmark if x < d)]
            raw = distributions[d, t][2] if len(distributions[d, t]) > 2 else None
            spy[d] = raw / (close - amount) / ratio if raw else close / (close - amount)
            log.append([d, t, amount, "benchmark"])
        elif d not in prior:
            log.append([d, t, amount, "no prior ledger"])
        else:
            prev = prior[d]
            q = marks[prev]["shares"].get(t, 0)
            if not q:
                continue
            if (prev, t) in credits or (d, t) in embedded or (d, t) in CATCH_UP:
                log.append([d, t, amount, "in book"])
                continue
            # Cash entitlement uses the position BEFORE any ex-date fills.
            value = q * amount
            adjustments[d] = adjustments.get(d, 0) + value
            log.append([d, t, amount, "cash", round(value, 4)])
    rows = []
    for d in days:
        m = marks[d]
        if d not in benchmark or not 0 <= m["cash"] <= m["equity"] or m["equity"] <= 0:
            raise ValueError(f"invalid comparison inputs {d}")
        f = fills.get(d)
        row = dict(
            d=d,
            equity=round(m["equity"], 2),
            cash=round(m["cash"], 6),
            income=round(adjustments.get(d, 0), 6),
        )
        if f:
            row.update(
                open=f["equity_open"], after=f["cash_after"], cost=costs.get(d, 0)
            )
        rows.append(row)
    return dict(strategy=SID, through=days[-1], rows=rows, spy=spy, audit=log)


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, allow_nan=False, separators=(",", ":")) + "\n")
    tmp.replace(path)


def archive(root, records, events):
    """Keep capture time distinct from market time, including backfills."""

    def clean(x):
        if isinstance(x, dict):
            return {str(k): clean(v) for k, v in x.items()}
        if isinstance(x, (list, tuple)):
            return [clean(v) for v in x]
        if hasattr(x, "item"):
            return clean(x.item())
        if isinstance(x, float) and not math.isfinite(x):
            return None
        return x

    for rec in records:
        session = rec["session"]
        ids = {
            e["event_type"]: e["event_id"] for e in events if e["session"] == session
        }
        name = session + "-" + ids["session_marked"] + ".json"
        path = root / "paper_ledger" / "evidence" / SID / name
        payload = clean(dict(rec, events=ids))
        if path.exists():
            if json.loads(path.read_text())["record"] != payload:
                raise ValueError(f"capture conflict for {session}")
        else:
            atomic(
                path,
                dict(
                    captured_utc=datetime.now(timezone.utc).isoformat(), record=payload
                ),
            )


def refresh(events, benchmark, bars, start):
    """Refresh a rolling action window, retaining older and temporarily missing records."""
    import pandas as pd

    store = ROOT / "paper_ledger" / "evidence" / "distribution_history.json"
    hist = json.loads(store.read_text()) if store.exists() else {}
    marks, _, _ = index_events(events)
    days = sorted(marks)
    for t, frame in bars.items():
        frame = frame.dropna(subset=["Close"]).sort_index()
        for stamp, row in frame[frame["Dividends"] > 0].iterrows():
            d = stamp.strftime("%Y-%m-%d")
            if d <= CUT or d < start or d > days[-1] or d not in marks:
                continue
            prev = days[days.index(d) - 1]
            if t != "SPY" and t not in marks[prev]["shares"]:
                continue
            # Vendor historical dividends are on today's split basis.
            splits = (
                frame.loc[stamp:, "Stock Splits"]
                if "Stock Splits" in frame
                else pd.Series(dtype=float)
            )
            item = [float(row["Dividends"]) * float(splits[splits > 0].prod()), 0]
            if t == "SPY":
                item = [
                    item[0],
                    float(frame.loc[pd.Timestamp(prev), "Close"]),
                    float(row["Close"]),
                ]
            hist[d + " " + t] = item
    return rebuild(events, benchmark, hist)


def rebuild(events, benchmark, hist=None):
    store = ROOT / "paper_ledger" / "evidence" / "distribution_history.json"
    if hist is None:
        hist = json.loads(store.read_text()) if store.exists() else {}
    secondary = store.with_name("secondary_income.json")
    extra = json.loads(secondary.read_text()) if secondary.exists() else {}
    distributions = {
        **reviewed(),
        **{tuple(k.split()): v for k, v in {**extra, **hist}.items()},
    }
    # Within a multi-session catch-up, a distribution can already be in
    # adjusted prices without a separate boundary rebase event.
    embedded = set()
    sizing_path = OUT.with_name("gen0194-sizing.json")
    sizing = json.loads(sizing_path.read_text()) if sizing_path.exists() else None
    for e in events:
        d = e["session"]
        if e["event_type"] != "session_marked" or d <= CUT:
            continue
        path = store.parent / SID / (d + "-" + e["event_id"] + ".json")
        rec = json.loads(path.read_text())["record"]
        embedded.update((d, t) for t in rec.get("embedded", []))
        if sizing is not None and rec.get("entry"):
            sizing[d] = {k:rec[k] for k in ("entry","rebalance") if rec.get(k)}
    data = build(events, distributions, benchmark, embedded)
    atomic(store, hist)
    if sizing is not None:
        atomic(sizing_path, sizing)
    atomic(OUT, data)
    return data


def run():
    events = [
        json.loads(x)
        for x in (ROOT / "paper_ledger/gen0194.jsonl").read_text().splitlines()
    ]
    marks, _, _ = index_events(events)
    end = max(marks)
    start = max(
        CUT,
        min(
            json.loads(OUT.read_text())["through"],
            (date.fromisoformat(end) - timedelta(days=60)).isoformat(),
        ),
    )
    names = sorted(
        {"SPY"} | {t for d, m in marks.items() if d >= start for t in m["shares"]}
    )
    benchmark = {
        x["d"]: x["v"]
        for x in json.loads((ROOT / "public/data/benchmark.json").read_text())[
            "benchmarks"
        ][0]["equity_curve"]
    }
    bars = {}
    if end > CUT:
        import yfinance as yf

        for i in range(0, len(names), 25):
            batch = names[i : i + 25]
            frame = yf.download(
                batch,
                start=(date.fromisoformat(start) - timedelta(days=7)).isoformat(),
                end=(date.fromisoformat(end) + timedelta(days=1)).isoformat(),
                actions=True,
                auto_adjust=False,
                progress=False,
                group_by="ticker",
                threads=3,
                timeout=15,
                multi_level_index=True,
            )
            for t in batch:
                f = frame[t]
                days = sorted(marks)
                needed = {
                    d
                    for prev, d in zip(days, days[1:])
                    if d > start
                    and (t == "SPY" or t in marks[prev]["shares"])
                    and not any(
                        e["session"] == d
                        and e["event_type"] == "corporate_actions_applied"
                        and any(a["ticker"] == t for a in e["payload"]["actions"])
                        for e in events
                    )
                }
                if "Dividends" not in f or needed - set(
                    f.dropna(subset=["Close", "Dividends"]).index.strftime("%Y-%m-%d")
                ):
                    raise ValueError(f"incomplete dividend coverage for {t}")
                bars[t] = f
    return refresh(events, benchmark, bars, start)


if __name__ == "__main__":
    run()
