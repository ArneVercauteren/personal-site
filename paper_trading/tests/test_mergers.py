"""Reviewed corporate actions must advance the ledger without stale marks."""
import pandas as pd
import pytest

from paper_trading import portfolio, prices, universe, update
from paper_trading.ledger import validate_checkpoint, reconcile_checkpoint
from paper_trading.tests.test_update import _live_spec, _live_checkpoint


def _case(monkeypatch, *, missing_successor=False, pending=False, missing_old_boundary=False):
    terms = {
        "effective_session": "2026-01-05", "last_trading_session": "2026-01-02",
        "successor": "C", "cash_per_share": 3.0, "stock_per_share": 0.5,
        "source": "reviewed", "terms_source": "reviewed",
    }
    monkeypatch.setattr(universe, "load_mergers", lambda: {"A": terms})
    spec = _live_spec()
    checkpoint = _live_checkpoint(spec, remaining=5)
    checkpoint["shares"] = {"A": 2.0, "B": 3.0}
    checkpoint["cash"] = 20.0
    checkpoint["equity"] = 100.0
    checkpoint["peak_equity"] = 100.0
    last = pd.Timestamp("2026-01-02")
    day = pd.Timestamp("2026-01-05")
    rows = []
    for ticker, date, adj, raw in [
        ("A", last, 10.0, 20.0), ("B", last, 20.0, 20.0),
        ("B", day, 20.0, 20.0), ("C", last, 20.0, 40.0), ("C", day, 25.0, 50.0),
    ]:
        if (missing_successor and ticker == "C" and date == day
                or missing_old_boundary and ticker == "A"):
            continue
        rows.append(dict(ticker=ticker, date=date, open=raw, high=raw,
                         low=raw, close=raw, adj_close=adj, volume=10000))
    bars = pd.DataFrame(rows)
    opens, closes = prices.long_to_wide(bars)
    raw, dv = prices.wide_raw_and_dollar_volume(bars)
    checkpoint.update(
        price_snapshot_scope="held_positions_v3", price_tickers=["A", "B"],
        price_snapshot={"A": 10.0, "B": 20.0},
        raw_price_snapshot={"A": 20.0, "B": 20.0},
        price_snapshot_id=portfolio._price_snapshot_id(last, {"A": 10.0, "B": 20.0}, ["A", "B"]),
        raw_price_snapshot_id=portfolio._price_snapshot_id(last, {"A": 20.0, "B": 20.0}, ["A", "B"]),
    )
    if pending:
        checkpoint["pending_target"] = {"A": 0.2, "B": 0.6}
    curve = [{"d": "2026-01-02", "v": 100.0}]
    return spec, checkpoint, curve, opens, closes, bars, dv, raw


@pytest.mark.parametrize("missing_old_boundary", [False, True])
def test_merger_marks_cash_and_successor_once(monkeypatch, missing_old_boundary):
    args = _case(monkeypatch, missing_old_boundary=missing_old_boundary)
    spec, cp, curve, opens, closes, bars, dv, raw = args
    result = portfolio.simulate_incremental(
        spec, cp, curve, opens, closes, prices_long=bars, dollar_volume=dv, raw_closes=raw,
    )
    assert result.equity_curve == [*curve, {"d": "2026-01-05", "v": 108.0}]
    assert result.checkpoint["shares"] == {"B": 3.0, "C": 1.0}
    assert result.checkpoint["cash"] == 23.0
    assert [e["event_type"] for e in result.ledger_events] == [
        "corporate_actions_applied", "session_marked",
    ]
    assert result.ledger_events[0]["payload"]["actions"][0]["actual_successor_shares"] == 0.5
    validate_checkpoint(result.checkpoint)
    reconcile_checkpoint(result.checkpoint, {"B": 20.0, "C": 25.0})
    again = portfolio.simulate_incremental(
        spec, result.checkpoint, result.equity_curve, opens, closes,
        prices_long=bars, dollar_volume=dv, raw_closes=raw,
    )
    assert not again.ledger_events
    assert again.checkpoint == result.checkpoint


def test_missing_successor_remains_fatal(monkeypatch):
    spec, cp, curve, opens, closes, bars, dv, raw = _case(monkeypatch, missing_successor=True)
    with pytest.raises(portfolio.BoundaryPriceUnavailable, match="successor"):
        portfolio.simulate_incremental(
            spec, cp, curve, opens, closes, prices_long=bars, dollar_volume=dv, raw_closes=raw,
        )


def test_canceled_predecessor_target_is_not_filled(monkeypatch):
    spec, cp, curve, opens, closes, bars, dv, raw = _case(monkeypatch, pending=True)
    result = portfolio.simulate_incremental(
        spec, cp, curve, opens, closes, prices_long=bars, dollar_volume=dv, raw_closes=raw,
    )
    assert result.ledger_events[0]["payload"]["actions"][0]["canceled_target_weight"] == 0.2
    assert all(t["ticker"] != "A" for t in result.trades)
    assert result.checkpoint["pending_target"] == {}


def test_successor_is_fetched_even_outside_universe(monkeypatch):
    spec, cp, *_ = _case(monkeypatch)
    monkeypatch.setattr(update.LEDGER_STORE, "load_checkpoint", lambda _: cp)
    assert set(update._spec_fetch_window(spec, "2026-01-05")[0]) == {"A", "B", "C"}


def test_psnl_terms_and_review_exclusion():
    action = universe.load_mergers()["PSNL"]
    assert action["effective_session"] == "2026-12-01"
    assert action["cash_per_share"] == pytest.approx(6.2695, abs=0.001)
    assert action["stock_per_share"] == pytest.approx(0.15017, abs=0.00001)
    spec = {"universe": ["PSNL", "TEM"]}
    assert "PSNL" in universe.review_universe(spec, "2026-11-30").members
    assert universe.review_universe(spec, "2026-12-01").members == ("TEM",)
