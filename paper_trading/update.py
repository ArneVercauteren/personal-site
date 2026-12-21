"""Entry point — regenerate the OPEN-strategy entries of public/data/*.json.

Run locally or by GitHub Actions:

    python -m paper_trading.update

For each open strategy declared in `paper_trading/strategies/*.json` this:
  1. fetches daily bars for its universe (`prices`),
  2. simulates the paper portfolio (`portfolio` + `signals`),
  3. writes its entry into `portfolio.json`, `trades.json`, `strategies.json`.

It is a **merge, not an overwrite**: secured entries (pushed into this repo by
the private updater) are preserved untouched. Only ids owned by this repo's
open strategies are rewritten. This keeps the open and secured writers from
clobbering each other in the shared files — see
`docs/concepts/data-contract.md` and `docs/concepts/open-vs-secured-strategies.md`.
"""

from __future__ import annotations

import argparse
from datetime import datetime, time, timedelta, timezone
import json
import math
import os
import sys
import tempfile
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from . import benchmark, portfolio, prices, universe
from .contracts import CONTRACT_VERSION, content_hash, validate_public_files, validate_strategy_spec
from .darwin_eval.select_on_date import collect_all_needed_features, required_history_days
from .ledger import LedgerStore, make_event
from .publish import publish_snapshot
from .publish_sanitize import (
    assert_no_internal_paths,
    project_public_performance,
    scrub_internal_paths,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
STRATEGY_DIR = Path(__file__).resolve().parent / "strategies"
DATA_DIR = REPO_ROOT / "public" / "data"
LEDGER_STORE = LedgerStore(REPO_ROOT)

# Extra history before the Yahoo-backed simulation start so the first signal has its full lookback.
WARMUP_DAYS = 400

# Exit status for a failure a retry can never clear. Transient data failures keep
# the usual 1 so CI still retries them; this one means a human has to accept or
# reject a boundary correction before the updater can advance.
EXIT_REVIEW_REQUIRED = 3

# Both limits must hold, cumulatively until a new session is marked. Gross
# impact prevents opposite-signed revisions from cancelling through the gate.
MINOR_REVISION_MAX_PRICE_CHANGE = 0.0015  # 0.15% per held ticker (raw and adjusted)
MINOR_REVISION_MAX_ABSOLUTE_PRICE_CHANGE = 0.005  # half a US cent per held ticker
MINOR_REVISION_ABSOLUTE_EPSILON = 1e-6  # tolerate vendor float32 representation
MINOR_REVISION_MAX_EQUITY_FRACTION = 0.00001  # 0.1 basis points of the account

# Yahoo exposes a moving daily bar while the regular US session is still open.
# Wait until normal post-close finalization before treating that bar as an
# immutable session boundary. The scheduled job runs at 18:30 New York time;
# keeping the cutoff here as well protects manual and ad-hoc runs.
MARKET_TIMEZONE = ZoneInfo("America/New_York")
SESSION_FINALIZATION_TIME = time(17, 0)


class BoundaryReviewRequired(ValueError):
    """A correction proposal is on the ledger and needs a reviewer, not a retry.

    Subclasses ValueError because that is what this path raised before the exit
    code existed, so existing callers that catch ValueError are unaffected.
    """


def _latest_safe_price_date(now: datetime | None = None) -> str:
    """Return the latest calendar date whose US daily bar is safe to ingest.

    Before 17:00 New York time, today's Yahoo bar may still be intraday or
    undergoing post-close corrections, so cap the fetch at the previous
    weekday. Weekends are skipped here for clearer logs; exchange holidays are
    harmless because Yahoo simply returns no bar for them.
    """
    instant = now or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        raise ValueError("session cutoff requires a timezone-aware datetime")
    market_now = instant.astimezone(MARKET_TIMEZONE)
    safe_date = market_now.date()
    if market_now.time() < SESSION_FINALIZATION_TIME:
        safe_date -= timedelta(days=1)
    while safe_date.weekday() >= 5:
        safe_date -= timedelta(days=1)
    return safe_date.isoformat()


def _split_strategy_ids(values: list[str] | None = None) -> set[str] | None:
    raw: list[str] = []
    for value in values or []:
        raw.extend(value.split(","))
    for env_name in ("PAPER_TRADING_STRATEGY", "PAPER_TRADING_STRATEGIES"):
        if os.environ.get(env_name):
            raw.extend(os.environ[env_name].split(","))
    ids = {v.strip() for v in raw if v.strip()}
    return ids or None


def load_strategy_specs(strategy_ids: set[str] | None = None) -> list[dict]:
    specs = []
    seen: set[str] = set()
    for path in sorted(STRATEGY_DIR.glob("*.json")):
        spec = json.loads(path.read_text(encoding="utf-8"))
        validate_strategy_spec(spec)
        if spec.get("visibility") != "open":
            raise ValueError(
                f"{path.name}: only 'open' strategies belong in the public repo; "
                f"got visibility={spec.get('visibility')!r}"
            )
        seen.add(spec["id"])
        if strategy_ids is None or spec["id"] in strategy_ids:
            specs.append(spec)
    if strategy_ids is not None:
        missing = sorted(strategy_ids - seen)
        if missing:
            raise ValueError(f"unknown open strategy id(s): {', '.join(missing)}")
    return specs


def read_json(name: str) -> dict | None:
    path = DATA_DIR / name
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return None


def write_json(name: str, payload: dict) -> None:
    path = DATA_DIR / name
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {path.relative_to(REPO_ROOT)}")


def write_json_batch(payloads: dict[str, dict]) -> None:
    """Replace compatibility files only after the complete batch validates."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="paper-publish-", dir=DATA_DIR.parent) as raw:
        staging = Path(raw)
        for name, payload in payloads.items():
            (staging / name).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        for name in payloads:
            os.replace(staging / name, DATA_DIR / name)
            print(f"wrote {(DATA_DIR / name).relative_to(REPO_ROOT)}")


def _commit_result_to_ledger(spec: dict, result: portfolio.SimResult) -> int:
    if result.checkpoint is None:
        raise ValueError(f"{spec['id']}: simulator did not produce a checkpoint")
    existing = LEDGER_STORE.load_checkpoint(spec["id"])
    events = list(result.ledger_events)
    if existing is None:
        raise ValueError(
            f"{spec['id']}: no accepted checkpoint; run `python -m "
            f"paper_trading.migrate --strategy {spec['id']}` and review/approve it first"
        )
    return LEDGER_STORE.commit(spec["id"], events, result.checkpoint)


def merge_by_id(existing: list[dict], owned: list[dict], owned_ids: set[str]) -> list[dict]:
    """Replace entries whose id we own; keep everyone else (e.g. secured)."""
    preserved = [e for e in existing if e.get("id") not in owned_ids]
    return preserved + owned


def _spec_fetch_window(spec: dict, end: str) -> tuple[list[str], str]:
    """The tickers and earliest start date this spec's simulation needs.

    The Yahoo-backed window begins `warmup` days before the simulation curve
    start (the Astralanx prefix's last date when present, else `backfill_start` /
    `deployed_on`), with enough lookback for the longest feature window.
    Candidates come from the point-in-time snapshots any review through `end`
    may use, not from the moving current universe.
    """
    checkpoint = LEDGER_STORE.load_checkpoint(spec["id"])
    if checkpoint is None:
        tickers = universe.resolve_universe(spec)
    else:
        tickers = sorted(universe.review_members_between(
            spec, checkpoint["last_processed_session"], end,
        ))
    if checkpoint is not None:
        # Continue marking positions selected under an older point-in-time
        # universe even if the current membership has since changed.
        tickers = sorted(set(tickers) | set(checkpoint.get("shares", {}))
                         | set(checkpoint.get("pending_target", {})))
        tickers = sorted(universe.merger_fetch_members(
            tickers, checkpoint["last_processed_session"], end,
        ))
    curve_start = portfolio.simulation_curve_start(spec)
    if "formula" in spec:
        needed = collect_all_needed_features(spec["formula"], include_exit_root=True)
        # `required_history_days` already converts the longest feature window from
        # trading days to a calendar-day estimate (it multiplies by 1.6 and adds a
        # margin internally), so it's used directly here. Applying that weekend
        # margin a second time only pulled ~1.6x more history than any window needs.
        warmup = max(WARMUP_DAYS, required_history_days(needed) + 30)
    else:
        warmup = WARMUP_DAYS
    start = (pd.Timestamp(curve_start) - pd.Timedelta(days=warmup)).strftime("%Y-%m-%d")
    return tickers, start


def _fetch_all_prices(specs: list[dict], end: str) -> pd.DataFrame:
    """Fetch the OHLCV every spec needs, fetching each ticker exactly once.

    Different strategies often share the same self-refreshing universe, so a
    naive per-strategy fetch would pull the same bars several times. Instead we
    take, for each ticker, the **earliest** start date any spec requires, group
    tickers by that start, and fetch each group once through the polite,
    rate-limited chunked path. The result is sliced per spec by the caller.
    """
    earliest: dict[str, str] = {}
    for spec in specs:
        tickers, start = _spec_fetch_window(spec, end)
        for t in tickers:
            cur = earliest.get(t)
            if cur is None or start < cur:
                earliest[t] = start

    by_start: dict[str, list[str]] = {}
    for t, start in earliest.items():
        by_start.setdefault(start, []).append(t)

    session = prices.make_limiter_session()
    frames: list[pd.DataFrame] = []
    total = len(earliest)
    print(f"fetching {total} unique tickers in {len(by_start)} date-group(s) "
          f"through {end}")
    for start, tickers in sorted(by_start.items()):
        try:
            # A missing unheld candidate on an ordinary mark does not affect
            # that day's account. Recover only the bars a held position or an
            # upcoming rebalance actually needs.
            frame = prices.get_ohlcv_chunked(
                sorted(tickers), start, end, session=session, missing_retries=0,
            )
        except RuntimeError as exc:
            if "no data for any" not in str(exc):
                raise
            print(f"  no prices for date-group beginning {start}; checking required symbols")
            continue
        frames.append(frame)
    if not frames:
        raise portfolio.BoundaryPriceUnavailable("no market price bars returned for any strategy")
    long = pd.concat(frames, ignore_index=True)
    # A ticker may return historical bars while missing a review-date bar. Those
    # stale symbols need the same targeted recovery as entirely missing names.
    market_index = pd.DatetimeIndex(sorted(long["date"].unique()))
    for spec in specs:
        checkpoint = LEDGER_STORE.load_checkpoint(spec["id"])
        if checkpoint is None:
            continue
        _, start = _spec_fetch_window(spec, end)
        boundary = checkpoint["last_processed_session"]
        new_sessions = tuple(
            day.strftime("%Y-%m-%d")
            for day in market_index[market_index > pd.Timestamp(boundary)]
        )
        held = sorted({
            ticker for field in ("shares", "pending_target")
            for ticker, amount in checkpoint.get(field, {}).items()
            if float(amount) > 0
        })
        # These names may be needed to mark existing shares or fill a pending
        # order. Retry gaps, but let the simulator decide whether they were
        # actually held on each date before treating a remaining gap as fatal.
        # A reviewed predecessor needs its last traded bar, not a fictional
        # post-merger bar. Its successor must have real bars from the merger.
        mergers = universe.load_mergers()
        required_by_dates: dict[tuple[str, ...], list[str]] = {}
        for ticker in held:
            effective = mergers.get(ticker, {}).get("effective_session", "9999-12-31")
            required = tuple(day for day in (boundary, *new_sessions) if day < effective)
            if required:
                required_by_dates.setdefault(required, []).append(ticker)
        for ticker in universe.merger_fetch_members(held, boundary, end) - set(held):
            first = min(terms["effective_session"] for terms in mergers.values()
                        if terms["successor"] == ticker and boundary < terms["effective_session"] <= end)
            required = tuple(day for day in new_sessions if day >= first)
            if required:
                required_by_dates.setdefault(required, []).append(ticker)
        for required_dates, required_tickers in required_by_dates.items():
            held_gaps = prices.missing_price_tickers(long, required_tickers, required_dates)
            if not held_gaps:
                continue
            try:
                recovered = prices.get_ohlcv_chunked(
                    held_gaps, start, end, session=session,
                    required_dates=required_dates, missing_retries=2,
                )
            except RuntimeError:
                recovered = pd.DataFrame(columns=long.columns)
            long = pd.concat([long, recovered], ignore_index=True).drop_duplicates(
                ["ticker", "date"], keep="last",
            )
        sessions = _upcoming_review_sessions(spec, checkpoint, market_index)
        if not sessions:
            continue
        candidates = {
            review: universe.review_universe(spec, review).members for review in sessions
        }

        def unresolved() -> list[str]:
            return sorted({
                ticker
                for review, members in candidates.items()
                for ticker in prices.missing_price_tickers(long, list(members), (review,))
            })

        missing = unresolved()
        if missing:
            try:
                recovered = prices.get_ohlcv_chunked(
                    missing, start, end, session=session, required_dates=sessions,
                    missing_retries=2,  # initial targeted attempt + two more
                )
            except RuntimeError:
                recovered = pd.DataFrame(columns=long.columns)
            long = pd.concat([long, recovered], ignore_index=True).drop_duplicates(
                ["ticker", "date"], keep="last",
            )
        missing = unresolved()
        if missing:
            raise portfolio.BoundaryPriceUnavailable(
                f"{spec['id']}: incomplete rebalance candidate prices for "
                f"{', '.join(sessions)} after retries: {', '.join(missing)}. "
                "No rebalance was accepted; a Yahoo warning is not proof of delisting."
            )
    return long.sort_values(["ticker", "date"]).reset_index(drop=True)


def _upcoming_review_sessions(
    spec: dict, checkpoint: dict, index: pd.DatetimeIndex,
) -> tuple[str, ...]:
    """Use the incremental simulator's observed-session counter, including catch-up."""
    if spec.get("rebalance_cadence_unit", "calendar_days") != "trading_days":
        return ()
    remaining = checkpoint.get("sessions_until_review")
    if remaining is None:
        raise ValueError("incremental trading-day checkpoint lacks sessions_until_review")
    remaining = int(remaining)
    reviews = []
    for day in index[index > pd.Timestamp(checkpoint["last_processed_session"])]:
        remaining -= 1
        if remaining <= 0:
            reviews.append(day.strftime("%Y-%m-%d"))
            remaining = int(spec["rebalance_cadence_days"])
    return tuple(reviews)


def _minor_revision_usage(checkpoint: dict, payload: dict) -> dict | None:
    """Fail closed without a complete v3 plan; bound raw/adjusted moves and gross impact."""
    revisions = payload.get("revisions") or {}
    if checkpoint.get("price_snapshot_scope") != "held_positions_v3" or not revisions:
        return None
    equity = float(checkpoint["equity"])
    if not math.isfinite(equity) or equity <= 0:
        return None
    prior = checkpoint.get("automatic_revision_usage") or {}
    gross = float(prior.get("gross_equity_impact", 0.0))
    changes = {ticker: dict(values) for ticker, values in prior.get("price_changes", {}).items()}
    absolute_changes = {
        ticker: dict(values) for ticker, values in prior.get("absolute_price_changes", {}).items()
    }
    for ticker, change in revisions.items():
        used = changes.setdefault(ticker, {"adjusted": 0.0, "raw": 0.0})
        # Legacy usage recorded only relative moves. Do not grant a fresh absolute
        # budget on that same boundary when earlier dollar usage is unknown.
        absolute_used = absolute_changes.setdefault(ticker, {
            basis: 0.0 if used[basis] == 0.0 else None
            for basis in ("adjusted", "raw")
        })
        for basis in ("adjusted", "raw"):
            accepted = float(change.get(f"accepted_{basis}") or 0.0)
            observed = float(change.get(f"observed_{basis}") or 0.0)
            if not all(math.isfinite(value) and value > 0 for value in (accepted, observed)):
                return None
            delta = abs(observed - accepted)
            used[basis] += abs(observed / accepted - 1.0)
            if absolute_used[basis] is not None:
                absolute_used[basis] += delta
                if not math.isfinite(absolute_used[basis]):
                    return None
            if not math.isfinite(used[basis]):
                return None
            # Either cumulative price budget may qualify, but the independent
            # gross account-impact limit below must always hold.
            if used[basis] > MINOR_REVISION_MAX_PRICE_CHANGE and (
                absolute_used[basis] is None or absolute_used[basis] > (
                    MINOR_REVISION_MAX_ABSOLUTE_PRICE_CHANGE + MINOR_REVISION_ABSOLUTE_EPSILON
                )
            ):
                return None
        # Recompute at full precision: rounded event impacts must not bypass a
        # threshold when multiple tiny revisions occur.
        gross += abs(float(checkpoint["shares"][ticker]) * (
            float(change["observed_adjusted"]) - float(change["accepted_adjusted"])
        ))
    if not math.isfinite(gross) or gross / equity > MINOR_REVISION_MAX_EQUITY_FRACTION:
        return None
    return {
        "gross_equity_impact": gross, "price_changes": changes,
        "absolute_price_changes": absolute_changes,
    }


def _accept_minor_revision(
    strategy_id: str, checkpoint: dict, proposal: dict, usage: dict,
) -> dict:
    """Restamp the basis with auditable automatic acceptance; preserve historical marks."""
    payload = proposal["payload"]
    restated = portfolio.accept_boundary_revision(checkpoint, payload)
    restated["automatic_revision_usage"] = usage
    approval = make_event(strategy_id, "correction_accepted", proposal["session"], {
        "kind": "price_revision",
        "acceptance": "automatic_minor_price_revision",
        "policy": {
            "max_price_change": MINOR_REVISION_MAX_PRICE_CHANGE,
            "max_absolute_price_change": MINOR_REVISION_MAX_ABSOLUTE_PRICE_CHANGE,
            "absolute_price_epsilon": MINOR_REVISION_ABSOLUTE_EPSILON,
            "max_gross_equity_fraction": MINOR_REVISION_MAX_EQUITY_FRACTION,
        },
        "cumulative_usage": usage,
        "proposal_event_id": proposal["event_id"],
        "checkpoint_hash": payload["checkpoint_hash"],
        "accepted_equity": payload["accepted_equity"],
        "observed_equity": payload["observed_equity"],
        "accepted_price_snapshot_id": payload["observed_price_snapshot_id"],
        "reviewed_tickers": sorted(payload["revisions"]),
        "automatic_rebases": sorted(payload.get("automatic_rebases") or {}),
    })
    events = [proposal, approval]
    rebases = payload.get("automatic_rebases") or {}
    if rebases:
        events.append(make_event(strategy_id, "basis_rebased", proposal["session"], {
            "kind": "corporate_action_rebase",
            "expected_price_snapshot_id": checkpoint["price_snapshot_id"],
            "observed_price_snapshot_id": payload["observed_price_snapshot_id"],
            "accepted_equity": round(float(checkpoint["equity"]), 6),
            "factors": {
                ticker: round(float(change["factor"]), 10)
                for ticker, change in sorted(rebases.items())
            },
            "correction_proposal_event_id": proposal["event_id"],
        }))
    LEDGER_STORE.commit(strategy_id, events, restated)
    print(f"{strategy_id}: automatically accepted minor boundary revision for "
          f"{', '.join(sorted(payload['revisions']))}; historical equity unchanged")
    return restated


def _rebase_boundary(
    strategy_id: str, checkpoint: dict, boundary: pd.Timestamp,
    rebase: portfolio.BoundaryBasisRebase,
) -> dict:
    """Carry the accepted checkpoint onto a re-based adjusted price series.

    A distribution rewrites the adjusted history behind the boundary. Marking
    forward across that shift without re-basing silently drops the distribution
    from the curve, so this is accounting-relevant and gets its own event.

    A reviewed correction is different: accepting it deliberately preserves the
    immutable historical equity while restamping the boundary's price basis.
    That can leave cash + held shares at the accepted price snapshot different
    from ``checkpoint["equity"]`` until the next session is marked. If another
    distribution arrives before then, preserve that accepted *basis mark* during
    the rebase rather than forcing the book back to historical equity.
    """
    rebase_input = checkpoint
    accepted_prices = checkpoint.get("price_snapshot")
    held = sorted(rebase.prices)
    if isinstance(accepted_prices, dict) and all(
        ticker in accepted_prices for ticker in held
    ):
        accepted_basis_mark = float(checkpoint["cash"]) + sum(
            float(checkpoint["shares"].get(ticker, 0.0))
            * float(accepted_prices[ticker])
            for ticker in held
        )
        if abs(accepted_basis_mark - float(checkpoint["equity"])) > 0.02:
            rebase_input = {**checkpoint, "equity": accepted_basis_mark}

    restated = portfolio.rebase_checkpoint(rebase_input, rebase)
    if rebase_input is not checkpoint:
        # The temporary equity above is only the invariant the rebase preserves.
        # Historical accounting remains immutable until a new session is marked.
        restated["equity"] = checkpoint["equity"]

    moved = {
        ticker: round(factor, 10)
        for ticker, factor in sorted(rebase.factors.items())
        if factor != 1.0  # _basis_rebase already snapped the untouched names
    }
    event = make_event(strategy_id, "basis_rebased", boundary.strftime("%Y-%m-%d"), {
        "kind": "corporate_action_rebase",
        "expected_price_snapshot_id": checkpoint["price_snapshot_id"],
        "observed_price_snapshot_id": rebase.price_snapshot_id,
        "expected_raw_price_snapshot_id": checkpoint.get("raw_price_snapshot_id"),
        "observed_raw_price_snapshot_id": rebase.raw_price_snapshot_id,
        "accepted_equity": round(float(checkpoint["equity"]), 6),
        "factors": moved,
    })
    LEDGER_STORE.commit(strategy_id, [event], restated)
    print(
        f"{strategy_id}: re-based {len(moved)} held price(s) at {boundary.date()} "
        "after a corporate action; accepted equity unchanged"
    )
    return restated


def run(strategy_ids: set[str] | None = None) -> str:
    specs = load_strategy_specs(strategy_ids)
    if not specs:
        print("no open strategies declared; nothing to do")
        return ""
    if strategy_ids is not None:
        print(f"selected strategies: {', '.join(sorted(strategy_ids))}")
    specs = [
        {**spec, "_universe_snapshot_id": universe.resolve_universe_snapshot_id(spec)}
        for spec in specs
    ]

    owned_ids = {s["id"] for s in specs}
    existing_portfolio = read_json("portfolio.json") or {"base_currency": "USD", "strategies": []}
    existing_by_id = {
        item["id"]: item for item in existing_portfolio.get("strategies", [])
    }
    portfolio_entries: list[dict] = []
    meta_entries: list[dict] = []
    open_trades: list[dict] = []
    latest_date = ""

    end = _latest_safe_price_date()
    # One deduplicated, rate-limited fetch for every ticker any spec needs; each
    # spec then slices its own tickers + window out of this shared frame.
    long_all = _fetch_all_prices(specs, end)

    for spec in specs:
        tickers, start = _spec_fetch_window(spec, end)
        wanted = set(tickers)
        long = long_all[
            long_all["ticker"].isin(wanted) & (long_all["date"] >= pd.Timestamp(start))
        ].reset_index(drop=True)

        opens, closes = prices.long_to_wide(long)
        raw_closes, dollar_volume = prices.wide_raw_and_dollar_volume(long)
        checkpoint = LEDGER_STORE.load_checkpoint(spec["id"])
        previous = existing_by_id.get(spec["id"])
        if checkpoint is not None:
            if previous is None:
                raise ValueError(f"{spec['id']}: checkpoint exists but public history is missing")
            boundary = pd.Timestamp(checkpoint["last_processed_session"])
            if boundary in closes.index:
                portfolio.restore_merger_boundary(checkpoint, opens, closes, raw_closes, long)
                raw_row = (
                    raw_closes.loc[boundary]
                    if raw_closes is not None and boundary in raw_closes.index
                    else None
                )
                try:
                    rebase = portfolio._verify_checkpoint_prices(
                        checkpoint, closes.loc[boundary], raw_row=raw_row,
                    )
                except portfolio.BoundaryPriceRevision as exc:
                    proposal = make_event(
                        spec["id"], "correction_proposed", boundary.strftime("%Y-%m-%d"),
                        {
                            **exc.details,
                            "checkpoint_hash": content_hash(checkpoint),
                        },
                    )
                    usage = _minor_revision_usage(checkpoint, proposal["payload"])
                    if usage is not None:
                        checkpoint = _accept_minor_revision(spec["id"], checkpoint, proposal, usage)
                        rebase = None  # mixed distribution factors were applied atomically
                    else:
                        LEDGER_STORE.commit(spec["id"], [proposal], checkpoint)
                        raise BoundaryReviewRequired(
                            f"{spec['id']}: material or unclassifiable price revision recorded "
                            "as correction proposal; accepted history was not changed. Review with "
                            f"`python -m paper_trading.migrate --strategy {spec['id']} "
                            "--accept-revision`."
                        )
                if rebase is not None:
                    checkpoint = _rebase_boundary(spec["id"], checkpoint, boundary, rebase)
            evidence = [] if (spec["id"] == "gen0194" and not prices.use_synthetic()
                              and (DATA_DIR / "gen0194-comparison.json").is_file()) else None
            result = portfolio.simulate_incremental(
                spec, checkpoint, previous["equity_curve"], opens, closes, evidence=evidence,
                prices_long=long if "formula" in spec else None,
                dollar_volume=dollar_volume, raw_closes=raw_closes,
                review_universe=lambda session, spec=spec: universe.review_universe(spec, session),
            )
        else:
            raise ValueError(
                f"{spec['id']}: updater cannot bootstrap live state; generate and "
                "approve a migration candidate first"
            )
        latest_date = max(latest_date, result.as_of)
        if evidence:
            from .reconcile import archive
            archive(REPO_ROOT, evidence, result.ledger_events)
        appended_events = _commit_result_to_ledger(spec, result)
        strategy_events = LEDGER_STORE.read_events(spec["id"])
        historical_trades = [
            trade
            for event in strategy_events
            if event["event_type"] == "fills_applied"
            for trade in event["payload"].get("trades", [])
        ]

        entry = {
            "id": spec["id"],
            "name": spec["name"],
            "visibility": "open",
            "equity_curve": result.equity_curve,
            "stats": result.stats,
            "stats_backtest": result.stats_backtest,
            "stats_live": result.stats_live,
            "live_since": spec["deployed_on"],
            "positions": result.positions,
        }
        # Publish the DSL score tree for open formula-strategies so the site can
        # render it (open formulas are public for auditability; the security
        # boundary lives on the secured side — secured entries never carry it).
        if "formula" in spec:
            entry["formula"] = spec["formula"]
        if spec.get("formula_ref"):
            entry["formula_ref"] = spec["formula_ref"]
        portfolio_entries.append(entry)

        meta_entry = {
            "id": spec["id"],
            "name": spec["name"],
            "visibility": "open",
            "portfolio_size": spec["portfolio_size"],
            "base_currency": spec["base_currency"],
            "rebalance_cadence_days": spec["rebalance_cadence_days"],
            "deployed_on": spec["deployed_on"],
            "cost_model": spec["cost_model"],
            "blurb": spec["blurb"],
            "thesis": spec.get("thesis"),
            "expected_behavior": spec.get("expected_behavior"),
            "risks": spec.get("risks", []),
            "failure_modes": spec.get("failure_modes", []),
            "schema_version": CONTRACT_VERSION,
            "rebalance_cadence_unit": spec.get("rebalance_cadence_unit", "calendar_days"),
            "last_review_date": result.checkpoint.get("last_review_session") if result.checkpoint else None,
            "sessions_until_review": result.checkpoint.get("sessions_until_review") if result.checkpoint else None,
            "last_fill_date": max((trade["d"] for trade in historical_trades), default=None),
            "next_review_date": (
                spec.get("next_review_date")
                if spec.get("next_review_date", "") > result.as_of else None
            ),
        }
        # Optional Astralanx provenance for the detail page: the three single-seed
        # runs (training / OOS / combined) plus king-level liquidity measures.
        # Performance is projected onto the site's explicit public contract;
        # the exporter's raw artifacts and duplicate holdings are intentionally
        # omitted. All retained diagnostics are scrubbed because fields such as
        # `sector_map_source` can embed an absolute Darwin-repo path. The final
        # guard fails the updater if any internal path remains.
        # See `docs/concepts/separation-from-darwin.md` and `publish_sanitize.py`.
        for key in ("performance", "active_share", "capacity"):
            if spec.get(key) is not None:
                if key == "performance":
                    meta_entry[key] = project_public_performance(spec[key])
                else:
                    meta_entry[key] = assert_no_internal_paths(
                        scrub_internal_paths(spec[key])
                    )
        meta_entries.append(meta_entry)

        # Reconstruct the public fill history from the immutable event stream,
        # never from a replay or just the most recent simulator result.
        open_trades.extend(
            dict(strategy_id=spec["id"], **trade) for trade in historical_trades
        )
        print(
            f"  {spec['id']}: {result.stats} ({len(result.equity_curve)} pts, "
            f"{appended_events} new ledger events)"
        )

    # --- portfolio.json (mixed open + secured) ---
    pf = existing_portfolio
    pf["base_currency"] = specs[0]["base_currency"]
    pf["as_of"] = max(latest_date, pf.get("as_of", ""))
    pf["strategies"] = merge_by_id(pf.get("strategies", []), portfolio_entries, owned_ids)

    # --- strategies.json (metadata for all) ---
    meta = read_json("strategies.json") or {"strategies": []}
    meta["as_of"] = max(latest_date, meta.get("as_of", ""))
    meta["strategies"] = merge_by_id(meta.get("strategies", []), meta_entries, owned_ids)

    # --- trades.json (open trade log) ---
    trades = read_json("trades.json") or {"trades": []}
    trades["as_of"] = max(latest_date, trades.get("as_of", ""))
    kept = [t for t in trades.get("trades", []) if t.get("strategy_id") not in owned_ids]
    trades["trades"] = kept + open_trades
    fetched_benchmark = benchmark.build_live_benchmark_snapshot(end=end)
    existing_benchmark = read_json("benchmark.json")
    benchmark_payload = (
        benchmark.extend_existing_benchmark_snapshot(existing_benchmark, fetched_benchmark)
        if existing_benchmark else fetched_benchmark
    )
    benchmark_as_of = benchmark_payload["as_of"]
    compatibility_files = {
        "portfolio.json": pf,
        "strategies.json": meta,
        "trades.json": trades,
        "benchmark.json": benchmark_payload,
    }
    validate_public_files(compatibility_files)
    assert_no_internal_paths(compatibility_files)
    write_json_batch(compatibility_files)
    manifest = publish_snapshot(DATA_DIR)
    print(
        f"published snapshot {manifest['snapshot_id'][:12]} "
        f"({len(benchmark_payload['benchmarks'][0]['equity_curve'])} pts, "
        f"as_of={benchmark_as_of})"
    )

    return latest_date


def main(argv: list[str] | None = None) -> str:
    parser = argparse.ArgumentParser(
        description="Regenerate open paper-trading JSON snapshots."
    )
    parser.add_argument(
        "--strategy",
        action="append",
        default=[],
        help=(
            "Only update the given open strategy id. May be repeated or "
            "comma-separated. Env: PAPER_TRADING_STRATEGY / PAPER_TRADING_STRATEGIES."
        ),
    )
    args = parser.parse_args(argv)
    strategy_ids = _split_strategy_ids(args.strategy)
    try:
        as_of = run(strategy_ids)
    except BoundaryReviewRequired as exc:
        # Distinct status so the scheduled job stops instead of burning two more
        # attempts on a failure that is identical every time.
        print(f"boundary review required: {exc}", file=sys.stderr)
        raise SystemExit(EXIT_REVIEW_REQUIRED)
    if (not prices.use_synthetic() and (not strategy_ids or "gen0194" in strategy_ids)
            and (DATA_DIR / "gen0194-comparison.json").is_file()):
        # The published ledger remains authoritative. Never block its daily
        # mark on the availability of an auxiliary market-data service.
        from . import reconcile, crosscheck
        for task in (reconcile, crosscheck):
            try:
                task.run()
            except Exception as exc:
                print(f"::warning::{task.__name__} failed ({type(exc).__name__}): {exc}",
                      file=sys.stderr)
                break
    print(f"done; as_of={as_of} (synthetic={prices.use_synthetic()})")
    return as_of


if __name__ == "__main__":
    main()
