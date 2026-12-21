import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from paper_trading import reconcile as r
from paper_trading.crosscheck import measure


def mark(d, q, equity):
    return {
        "event_type": "session_marked",
        "session": d,
        "event_id": "id" + d,
        "payload": {"cash": 50, "shares": {"X": q}, "equity": equity},
    }


class IncomeTest(unittest.TestCase):
    def setUp(self):
        self.events = [mark("a", 5, 100), mark("b", 5, 95), mark("c", 5, 95)]
        self.b = dict(a=100, b=99, c=99)

    def test_late_action_and_repeat(self):
        before = r.build(self.events, {}, self.b)
        actions = {("b", "X"): (1, 0), ("b", "SPY"): (1, 100, 99)}
        result = r.build(self.events, actions, self.b)
        self.assertEqual(before["rows"][1]["income"], 0)
        self.assertEqual(result["rows"][1]["income"], 5)
        self.assertAlmostEqual(result["spy"]["b"] * 0.99, 1)
        self.assertEqual(result, r.build(self.events, actions, self.b))
        self.assertEqual(
            r.build(self.events, actions, dict(a=100, b=100, c=100))["spy"]["b"], 1
        )

    def test_backfill_pre_fill_quantity_and_embedded(self):
        self.events[1]["payload"]["shares"] = {}
        ds = {("b", "X"): (1, 0), ("c", "X"): (1, 0)}
        self.assertEqual(
            [x["income"] for x in r.build(self.events, ds, self.b)["rows"]], [0, 5, 0]
        )
        self.assertEqual(
            r.build(self.events, ds, self.b, {("b", "X")})["rows"][1]["income"], 0
        )
        self.events.append(
            dict(
                event_type="basis_rebased", session="a", payload={"factors": {"X": 0.9}}
            )
        )
        self.assertEqual(r.build(self.events, ds, self.b)["rows"][1]["income"], 0)

    def test_unavailable_sessions(self):
        with self.assertRaises(ValueError):
            r.build(self.events, {}, dict(a=100, c=99))
        with self.assertRaises(ValueError):
            r.build(self.events + self.events, {}, self.b)

    def test_immutable_capture(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rec = [{"session": "a", "review": {"feature": float("nan")}}]
            r.archive(root, rec, self.events)
            path = next(root.rglob("*.json"))
            first = path.read_text()
            self.assertIn("captured_utc", json.loads(first))
            r.archive(root, rec, self.events)
            self.assertEqual(path.read_text(), first)
            with self.assertRaises(ValueError):
                r.archive(root, [{"session": "a"}], self.events)

    def test_independent_return(self):
        marks, _, _ = r.index_events(self.events)
        bars = {"X": {"a": (10, 0), "b": (9, 1)}, "SPY": {"a": (100, 0), "b": (99, 1)}}
        self.assertEqual(
            measure("a", "b", marks, bars, {}, 0, 5, 1, []),
            {"strategy_bp": 0, "spy_bp": 0},
        )
        del bars["X"]["b"]
        with self.assertRaises(KeyError):
            measure("a", "b", marks, bars, {}, 0, 5, 1, [])

    def test_delayed_download(self):
        import pandas as pd

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(r, "ROOT", Path(tmp)),
            patch.object(r, "OUT", Path(tmp) / "data.json"),
            patch.object(r, "reviewed", return_value={}),
        ):
            events = [mark("2027-01-04", 5, 100), mark("2027-01-05", 5, 95)]
            for e in events:
                r.archive(r.ROOT, [{"session": e["session"]}], events)
            b = {"2027-01-04": 100, "2027-01-05": 99}
            f = pd.DataFrame(
                {"Close": [10, 9], "Dividends": [0.0, 0.0]},
                index=pd.to_datetime(list(b)),
            )

            def run():
                return r.refresh(events, b, {"X": f}, "2027-01-04")["rows"][-1][
                    "income"
                ]

            self.assertEqual(run(), 0)
            f.iloc[1, 1] = 1
            self.assertEqual(run(), 5)
            self.assertEqual(run(), 5)


def test_review_and_execution_capture(universe, long_prices, tmp_path):
    from paper_trading import portfolio, prices
    from paper_trading.tests.test_simulate_dsl import (
        _checkpoint_one_session_before_review,
        _roc_topn,
        _spec,
    )

    opens, closes = prices.long_to_wide(long_prices)
    raw, volume = prices.wide_raw_and_dollar_volume(long_prices)
    spec = dict(
        _spec(universe, _roc_topn()),
        rebalance_cadence_days=42,
        rebalance_cadence_unit="trading_days",
    )
    before, day = _checkpoint_one_session_before_review(
        spec, opens, closes, long_prices
    )
    end = closes.index[closes.index.get_loc(day) + 1]
    records = []

    def simulate(sink):
        return portfolio.simulate_incremental(
            spec,
            before.checkpoint,
            before.equity_curve,
            opens.loc[:end],
            closes.loc[:end],
            prices_long=long_prices[long_prices.date <= end],
            raw_closes=raw.loc[:end],
            dollar_volume=volume.loc[:end],
            evidence=sink,
        )

    result = simulate(records)
    assert result.ledger_events == simulate(None).ledger_events
    assert records[0]["review"]["inputs"]["signal_features"]
    assert records[0]["review"]["targets"] == records[1]["execution"]["targets"]
    assert records[1]["execution"]["adjusted_open"]
    r.archive(tmp_path, records, result.ledger_events)
    assert len(list(tmp_path.rglob("*.json"))) == 2


def test_independent_prices():
    from paper_trading.crosscheck import parse_history

    table = """<table><tr><th>Adj. Close</th></tr>
      <tr><td>Jan 5, 2027</td><td></td><td></td><td></td><td>99</td><td>99</td></tr>
      <tr><td>Jan 4, 2027</td><td></td><td></td><td></td><td>100</td><td>99</td></tr>
    </table>"""
    assert parse_history(table)["2027-01-05"] == (99, 1)


def test_secondary_requires_listed_distribution_and_never_credits_twice(tmp_path):
    from paper_trading import crosscheck as c

    events = [mark("2027-01-04", 5, 100), mark("2027-01-05", 5, 95)]
    benchmark = {"2027-01-04": 100, "2027-01-05": 99}
    marks, _, _ = r.index_events(events)
    with (
        patch.object(r, "ROOT", tmp_path),
        patch.object(c, "ROOT", tmp_path),
        patch.object(r, "OUT", tmp_path / "view.json"),
        patch.object(r, "reviewed", return_value={}),
    ):
        for e in events:
            r.archive(tmp_path, [{"session": e["session"]}], events)
        view = r.rebuild(events, benchmark)
        prices = {"X": {"2027-01-04": (10, 0), "2027-01-05": (9, 1)}}
        source = b"""<table><tr><th>Ex-Div Date</th></tr>
          <tr><td>Jan 5, 2027</td><td>$1.00</td></tr></table>"""
        with patch.object(c, "page", return_value=source):
            assert c.confirmed_income("X", {"2027-01-05": 0.80}) == {}
            updated = c.supplement(view, marks, prices, events, benchmark)
        assert updated["rows"][1]["income"] == 5
        assert r.rebuild(events, benchmark, {"2027-01-05 X": [1, 0]}) == updated
