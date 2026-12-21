"""Independent daily check. Never fill gaps using the trading feed."""

from __future__ import annotations

import json
import math
import os
import time
from datetime import datetime
from bs4 import BeautifulSoup
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from .reconcile import CUT, OUT, ROOT, atomic, index_events, rebuild


def fetch(url, headers):
    request = Request(url, headers={"Accept": "application/json", **headers})
    with urlopen(request, timeout=8) as r:
        return json.load(r)


def external(symbol, start, end):
    token = os.environ.get("TIINGO_API_KEY")
    t = quote(symbol.replace(".", "-"), safe="")
    if token:
        params = urlencode(dict(startDate=start, endDate=end))
        rows = fetch(
            f"https://api.tiingo.com/tiingo/daily/{t}/prices?{params}",
            {"Authorization": "Token " + token},
        )
        return {r["date"][:10]: (float(r["close"]), float(r["divCash"])) for r in rows}

    return parse_history(page(symbol, "history"))


def page(symbol, section):
    t = quote(symbol.replace(".", "-"), safe="")
    category = "etf" if symbol in {"SPY", "PSLV", "NVDY"} else "stocks"
    url = f"https://stockanalysis.com/{category}/{t.lower()}/{section}/"
    with urlopen(
        Request(
            url,
            headers={
                "Accept": "text/html",
                "User-Agent": "Astralanx/1.0 (+https://astralanx.com)",
            },
        ),
        timeout=10,
    ) as response:
        return response.read()


def parse_history(html):
    """Infer the distribution from the change in adjusted/raw price ratio.
    Values are rounded by the independent feed. This is diagnostic only.
    """
    table = BeautifulSoup(html, "html.parser").select_one("table")
    if not table or "Adj" not in table.get_text():
        raise ValueError("missing adjusted close")
    prices = {}
    for row in table.select("tr"):
        cells = [x.get_text(strip=True) for x in row.select("td")]
        if len(cells) < 6:
            continue
        d = datetime.strptime(cells[0], "%b %d, %Y").date().isoformat()
        close, adjusted = (float(x.replace(",", "")) for x in cells[4:6])
        if not (close > 0 and adjusted > 0):
            raise ValueError("invalid price")
        prices[d] = close, adjusted
    out = {}
    prior = None
    for d, (close, adjusted) in sorted(prices.items()):
        income = 0 if prior is None else prior[0] - prior[1] * close / adjusted
        out[d] = (close, income)
        prior = (close, adjusted)
    if not out:
        raise ValueError("empty history")
    return out


def confirmed_income(symbol, implied):
    """Only accept a separately listed payout consistent with the price adjustment."""
    html = page(symbol, "dividend")
    table = BeautifulSoup(html, "html.parser").select_one("table")
    if not table or "Ex-Div" not in table.get_text():
        raise ValueError("no ex-date table")
    confirmed = {}
    for row in table.select("tr"):
        cells = [x.get_text(strip=True) for x in row.select("td")]
        if len(cells) < 2:
            continue
        d = datetime.strptime(cells[0], "%b %d, %Y").date().isoformat()
        if d in implied:
            amount = float(cells[1].removeprefix("$"))
            if amount > 0 and abs(amount - implied[d]) < 0.012:
                confirmed[d] = amount
    return confirmed


def supplement(data, marks, bars, events, spy):
    """Catch missing Yahoo actions even below the aggregate review threshold."""
    path = ROOT / "paper_ledger/evidence/secondary_income.json"
    extra = json.loads(path.read_text()) if path.exists() else {}
    known = {(d, t) for d, t, *_ in data["audit"]}
    days = sorted(marks)
    changes = {}
    for t, prices in bars.items():
        implied = {
            d: prices[d][1]
            for prev, d in zip(days, days[1:])
            if d > CUT
            and (d, t) not in known
            and d in prices
            and prev in prices
            and prices[d][1] > 0.012
            and (t == "SPY" or t in marks[prev]["shares"])
        }
        if not implied:
            continue
        try:
            verified = confirmed_income(t, implied)
        except (OSError, ValueError, TypeError):
            verified = {}
        for d, amount in implied.items():
            if d not in verified:
                print(f"::warning::Check possible missing distribution for {t} on {d}")
                continue
            prev = days[days.index(d) - 1]
            changes[d + " " + t] = (
                [verified[d], prices[prev][0], prices[d][0]]
                if t == "SPY"
                else [verified[d], 0]
            )
            print(f"::warning::Supplemented missing distribution for {t} on {d}")
    if changes:
        extra.update(changes)
        atomic(path, extra)
        return rebuild(events, spy)
    return data


def measure(prev, day, marks, bars, fill, cost, income, spy_return, actions):
    old = marks[prev]
    shares = dict(old["shares"])
    cash = old["cash"]

    def price(t, d):
        v = bars[t][d][0]
        if not (math.isfinite(v) and v > 0):
            raise ValueError("invalid close")
        return v

    start = cash + sum(q * price(t, prev) for t, q in shares.items())
    for action in actions:
        shares.pop(action["ticker"])
        successor = action["successor"]
        shares[successor] = shares.get(successor, 0) + action["actual_successor_shares"]
        cash += action["cash_received"]
    dividends = sum(
        q * bars[t][day][1] for t, q in old["shares"].items() if t in shares
    )
    for trade in fill.get("trades", []):
        t = trade["ticker"]
        shares[t] = shares.get(t, 0) + trade["quantity"]
        cash -= trade["quantity"] * trade["price"]
    end = (
        cash
        + dividends
        - cost
        + sum(q * price(t, day) for t, q in shares.items() if abs(q) > 1e-7)
    )
    strategy = (marks[day]["equity"] + income) / old["equity"] - end / start
    market = spy_return - price("SPY", day) / (price("SPY", prev) - bars["SPY"][day][1])
    if not math.isfinite(strategy + market):
        raise ValueError("invalid comparison")
    return {
        "strategy_bp": round(strategy * 10000, 4),
        "spy_bp": round(market * 10000, 4),
    }


def run():
    data = json.loads(OUT.read_text())
    events = [
        json.loads(x)
        for x in (ROOT / "paper_ledger/gen0194.jsonl").read_text().splitlines()
    ]
    marks, fills, _ = index_events(events)
    if max(marks) != data["through"]:
        raise ValueError("Reconciliation is stale")
    b = json.loads((ROOT / "public/data/benchmark.json").read_text())["benchmarks"][0]
    spy = {x["d"]: x["v"] for x in b["equity_curve"]}
    rows = data["rows"]
    path = ROOT / "paper_ledger/evidence/crosscheck.json"
    history = json.loads(path.read_text()) if path.exists() else {}
    first = next(
        (
            i
            for i, r in enumerate(rows)
            if r["d"] > "2026-12-18" and history.get(r["d"], {}).get("status") != "ok"
        ),
        len(rows),
    )
    if first == len(rows):
        return
    window = rows[max(0, min(first - 1, len(rows) - 6)) :]
    tickers = sorted({"SPY"} | {t for r in window for t in marks[r["d"]]["shares"]})
    provider = "Tiingo" if os.environ.get("TIINGO_API_KEY") else "Stock Analysis"
    bars, missing = {}, []
    deadline = time.monotonic() + 600
    for t in tickers:
        if time.monotonic() >= deadline or (len(missing) >= 5 and not bars):
            missing.append(t)
            continue
        try:
            time.sleep(1)
            bars[t] = external(t, window[0]["d"], window[-1]["d"])
        except (OSError, ValueError, TypeError, KeyError) as exc:
            print(f"::warning::{provider} unavailable for {t} ({type(exc).__name__})")
            missing.append(t)
    if provider == "Stock Analysis":
        data = supplement(data, marks, bars, events, spy)
        window = data["rows"][-len(window) :]
    for before, row in zip(window, window[1:]):
        p, d = before["d"], row["d"]
        session = {e["event_type"]: e["payload"] for e in events if e["session"] == d}
        try:
            result = measure(
                p,
                d,
                marks,
                bars,
                fills.get(d, {}),
                session.get("costs_charged", {}).get("amount", 0),
                row["income"],
                spy[d] / spy[p] * data["spy"].get(d, 1),
                session.get("corporate_actions_applied", {}).get("actions", []),
            )
            status = "review" if max(map(abs, result.values())) > 2 else "ok"
        except (KeyError, ValueError, ZeroDivisionError) as exc:
            status = "incomplete"
            result = {"gap": str(exc), "missing": missing}
        if status != "ok":
            print(f"::warning::{provider} cross-check {d} {status} {result}")
        if status != "incomplete" or history.get(d, {}).get("status") != "ok":
            history[d] = dict(provider=provider, status=status, **result)
    atomic(path, history)


if __name__ == "__main__":
    run()
