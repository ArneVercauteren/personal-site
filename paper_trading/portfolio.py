"""Paper-portfolio simulator — deterministic, re-runnable, no broker.

Walks a strategy forward from its simulation start to the last available bar.
The start is `backfill_start` / `deployed_on`, or the final date of an
authoritative Astralanx `darwin_equity_curve` prefix when provided:

  * On each rebalance date, evaluate the signal (`signals.evaluate`) to get
    target weights and execute the implied trades at the **next** bar's open,
    charging commission + slippage (the cost model).
  * Every trading day, mark holdings to that day's close and record an equity
    point.
  * From the daily equity series, compute CAGR / Sharpe / max-drawdown.

This is paper only: it never places an order, holds no credentials, and the
whole curve is recomputed from price history on every run, so a given price
history always yields the same result (see `docs/concepts/paper-trading-only.md`).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import hashlib
from typing import Any

import numpy as np
import pandas as pd

from . import costs
from . import portfolio_state as ps
from . import signals
from . import universe as listing_universe
from .contracts import CONTRACT_VERSION, ENGINE_VERSION, content_hash
from .ledger import make_event

__all__ = ["simulate", "simulate_incremental", "SimResult", "simulation_curve_start"]

TRADING_DAYS = 252


@dataclass
class SimResult:
    equity_curve: list[dict]          # [{"d": "YYYY-MM-DD", "v": float}, ...]
    stats: dict                       # {"cagr", "sharpe", "max_dd"} over the full curve
    positions: list[dict]             # [{"ticker", "weight"}, ...] (latest)
    trades: list[dict]                # most-recent rebalance's trades
    as_of: str                        # latest bar date, ISO
    # Split stats around `live_since` (= deployed_on). The curve can start
    # earlier than the live date (a one-time backfill), so the pre-live segment
    # is an out-of-sample backtest and the post-live segment is real forward
    # paper-trading. Either may be all-zeros when its segment has < 2 points.
    stats_backtest: dict = None       # [curve start, live_since)
    stats_live: dict = None           # [live_since, last bar]
    checkpoint: dict | None = None    # exact accounting state at ``as_of``
    ledger_events: list[dict] = field(default_factory=list)


def _darwin_equity_curve(strategy: dict) -> list[dict]:
    raw = strategy.get("darwin_equity_curve") or []
    if not raw:
        return []
    curve: list[dict] = []
    prev: pd.Timestamp | None = None
    for point in raw:
        day = pd.Timestamp(point["d"]).normalize()
        value = float(point["v"])
        if value <= 0 or not np.isfinite(value):
            raise ValueError(f"{strategy['id']}: darwin_equity_curve has invalid value {value!r}")
        if prev is not None and day <= prev:
            raise ValueError(f"{strategy['id']}: darwin_equity_curve dates must be strictly increasing")
        curve.append({"d": day.strftime("%Y-%m-%d"), "v": round(value, 2)})
        prev = day
    return curve


def _impact_account_book(cfg, equity_now: float, base: float) -> float:
    """Total account book used to translate weight changes into trade dollars."""
    if base <= 0.0:
        return float(cfg.impact_portfolio_size)
    return float(cfg.impact_portfolio_size) * (float(equity_now) / float(base))


def _cap_target_weights(
    target: dict[str, float],
    cfg,
    equity_now: float,
    base: float,
) -> dict[str, float]:
    """Scale target weights so invested capital stays at or below capacity."""
    cap = float(getattr(cfg, "impact_book_cap", 0.0) or 0.0)
    if cap <= 0.0 or not target:
        return target
    invested_weight = sum(max(0.0, float(weight)) for weight in target.values())
    account_book = _impact_account_book(cfg, equity_now, base)
    target_dollars = invested_weight * account_book
    if target_dollars <= cap or target_dollars <= 0.0:
        return target
    scale = cap / target_dollars
    return {ticker: float(weight) * scale for ticker, weight in target.items()}


def simulation_curve_start(strategy: dict) -> str:
    """First date the Yahoo-backed simulator must cover for this spec.

    Astralanx can export the authoritative training+OOS prefix. When present, the
    site only needs Yahoo data from that prefix's last date onward.
    """
    curve = _darwin_equity_curve(strategy)
    if curve:
        return curve[-1]["d"]
    return strategy.get("backfill_start") or strategy["deployed_on"]


def _starting_capital(strategy: dict, darwin_curve: list[dict]) -> float:
    if darwin_curve:
        return float(darwin_curve[-1]["v"])
    return float(strategy["portfolio_size"])


def _stitch_curve(darwin_curve: list[dict], continuation: list[dict]) -> tuple[list[dict], pd.Series]:
    if not darwin_curve:
        dates = [pd.Timestamp(p["d"]) for p in continuation]
        equity = pd.Series([float(p["v"]) for p in continuation], index=pd.DatetimeIndex(dates))
        return continuation, equity
    cutoff = darwin_curve[-1]["d"]
    tail = [p for p in continuation if p["d"] > cutoff]
    stitched = darwin_curve + tail
    dates = [pd.Timestamp(p["d"]) for p in stitched]
    equity = pd.Series([float(p["v"]) for p in stitched], index=pd.DatetimeIndex(dates))
    return stitched, equity


def _calendar_rebalance_dates(
    index: pd.DatetimeIndex,
    deployed_on: pd.Timestamp,
    cadence_days: int,
) -> list[pd.Timestamp]:
    """Legacy schedule: add calendar days, then snap to the next price bar."""
    target = deployed_on
    last = index[-1]
    out: list[pd.Timestamp] = []
    while target <= last:
        # Snap to the first trading day on/after the target calendar date.
        pos = index.searchsorted(target, side="left")
        if pos < len(index):
            d = index[pos]
            if not out or d != out[-1]:
                out.append(d)
        target = target + pd.Timedelta(days=cadence_days)
    return out


def _rebalance_dates(
    index: pd.DatetimeIndex,
    deployed_on: pd.Timestamp,
    cadence_days: int,
    *,
    cadence_unit: str = "calendar_days",
    transition_anchor: str | pd.Timestamp | None = None,
) -> list[pd.Timestamp]:
    """Return review dates on the supplied market-price index.

    ``calendar_days`` preserves the original behavior: add ordinary calendar
    days and snap weekends/holidays to the next available bar.

    ``trading_days`` counts entries in ``index``.  A strategy may supply a
    ``transition_anchor`` to preserve its already-published legacy schedule up
    to and including that review date, then count trading sessions from it.
    This makes cadence migrations forward-only instead of rewriting a live
    paper track record.
    """
    if cadence_days <= 0:
        raise ValueError("rebalance cadence must be positive")
    if len(index) == 0:
        return []
    if cadence_unit not in {"calendar_days", "trading_days"}:
        raise ValueError(
            "rebalance_cadence_unit must be 'calendar_days' or 'trading_days'"
        )
    if cadence_unit == "calendar_days":
        if transition_anchor is not None:
            raise ValueError(
                "rebalance_transition_anchor requires a trading_days cadence"
            )
        return _calendar_rebalance_dates(index, deployed_on, cadence_days)

    start_pos = int(index.searchsorted(deployed_on, side="left"))
    if start_pos >= len(index):
        return []
    if transition_anchor is None:
        return list(index[start_pos::cadence_days])

    anchor = pd.Timestamp(transition_anchor).normalize()
    anchor_pos = int(index.searchsorted(anchor, side="left"))
    if anchor_pos >= len(index) or index[anchor_pos].normalize() != anchor:
        raise ValueError(
            f"rebalance_transition_anchor {anchor.date()} is not in the price index"
        )

    legacy = _calendar_rebalance_dates(index, deployed_on, cadence_days)
    if anchor not in legacy:
        raise ValueError(
            f"rebalance_transition_anchor {anchor.date()} is not a legacy review date"
        )
    preserved = [day for day in legacy if day <= anchor]
    future = list(index[anchor_pos + cadence_days :: cadence_days])
    return preserved + future


def _strategy_rebalance_dates(
    index: pd.DatetimeIndex,
    sim_start: pd.Timestamp,
    strategy: dict,
) -> list[pd.Timestamp]:
    """Resolve a strategy's backward-compatible cadence configuration."""
    return _rebalance_dates(
        index,
        sim_start,
        int(strategy["rebalance_cadence_days"]),
        cadence_unit=strategy.get("rebalance_cadence_unit", "calendar_days"),
        transition_anchor=strategy.get("rebalance_transition_anchor"),
    )


def _market_returns(closes: pd.DataFrame) -> pd.Series:
    """Equal-weighted market daily-return proxy (mean across tickers).

    Feeds the volatility cost multiplier, mirroring Astralanx's market proxy
    (`nanmean` of per-ticker returns) in `cost_models.py`.
    """
    return closes.pct_change().mean(axis=1)


def _review_maps(day, names, raw_closes, closes, dollar_volume, impact_volatility=None):
    """Per-ticker review-date `(price, dollar_volume)` for the cost model.

    Price uses nominal (raw) close when available — the price-scaled slippage is
    a nominal-price notion — else the adjusted close. Dollar volume is None when
    no volume frame was supplied, which makes the cost model skip the impact term.
    """
    price = {}
    for t in names:
        if raw_closes is not None and t in raw_closes.columns and day in raw_closes.index:
            v = raw_closes.at[day, t]
            price[t] = float(v) if pd.notna(v) else float(closes.at[day, t])
        else:
            price[t] = float(closes.at[day, t])

    dvol = None
    if dollar_volume is not None:
        dvol = {}
        for t in names:
            if t in dollar_volume.columns and day in dollar_volume.index:
                val = dollar_volume.at[day, t]
                dvol[t] = float(val) if pd.notna(val) else None
            else:
                dvol[t] = None
    volatility = None
    if impact_volatility is not None:
        volatility = {}
        for ticker in names:
            if ticker in impact_volatility.columns and day in impact_volatility.index:
                value = impact_volatility.at[day, ticker]
                volatility[ticker] = float(value) if pd.notna(value) else None
            else:
                volatility[ticker] = None
    return price, dvol, volatility


def _impact_inputs(
    closes: pd.DataFrame,
    dollar_volume: pd.DataFrame | None,
    cfg: costs.CostModel,
) -> tuple[pd.DataFrame | None, pd.DataFrame | None]:
    """Causal rolling ADV and daily volatility used by Darwin's impact model."""
    if dollar_volume is None:
        return None, None
    # Specs exported before the sliced-execution contract used review-day
    # dollar volume directly. Keep that path byte-for-byte compatible; only
    # an explicit positive execution_max_days opts a strategy into Darwin's
    # rolling, lagged liquidity and volatility inputs.
    if cfg.execution_max_days <= 0:
        return dollar_volume, None
    lookback = max(1, int(cfg.impact_lookback_days))
    adv = dollar_volume.rolling(window=lookback, min_periods=lookback).median().shift(1)
    volatility = (
        closes.pct_change(fill_method=None)
        .rolling(window=lookback, min_periods=lookback)
        .std()
        .shift(1)
    )
    return adv, volatility


def _finite_price(row, ticker: str) -> float | None:
    try:
        value = float(row[ticker])
    except Exception:
        return None
    return value if np.isfinite(value) and value > 0.0 else None


def _position_value(shares: dict[str, float], prices, tickers: list[str]) -> float:
    total = 0.0
    for t in tickers:
        qty = float(shares.get(t, 0.0))
        if abs(qty) <= 1e-12:
            continue
        px = _finite_price(prices, t)
        if px is not None:
            total += qty * px
    return total


def _current_weights(
    shares: dict[str, float],
    prices,
    equity: float,
    tickers: list[str],
) -> dict[str, float]:
    if equity <= 0:
        return {}
    out: dict[str, float] = {}
    for t in tickers:
        qty = float(shares.get(t, 0.0))
        if abs(qty) <= 1e-12:
            continue
        px = _finite_price(prices, t)
        if px is None:
            continue
        val = qty * px
        if val > 0:
            out[t] = val / equity
    return out


def _price_map(row, tickers: list[str]) -> dict[str, float]:
    """Accepted prices at full precision.

    Deliberately unrounded, unlike the snapshot hash below: these are divided
    against the observed prices to recover a corporate action's factor, so a
    ticker that did not move has to compare exactly equal. Rounding here put a
    spurious factor on every held name and broke the re-based reconciliation.
    """
    prices = {}
    for ticker in tickers:
        value = _finite_price(row, ticker)
        if value is not None:
            prices[ticker] = value
    return prices


def _price_snapshot_id(day: pd.Timestamp, row, tickers: list[str]) -> str:
    # Rounded so a vendor's last-digit jitter is not read as a revision.
    closes = {
        ticker: round(price, 8) for ticker, price in _price_map(row, tickers).items()
    }
    return content_hash({"session": day.strftime("%Y-%m-%d"), "closes": closes})


# Below this, a factor is vendor float jitter rather than a corporate action.
REBASE_EPSILON = 1e-12


@dataclass(frozen=True)
class BoundaryChangePlan:
    """Per-ticker boundary classification and the complete observed basis.

    ``factors`` contains safe distribution rebases; ``revisions`` contains raw
    changes that need approval. The full adjusted/raw maps let acceptance write
    one internally consistent checkpoint even when both kinds happen together.
    """

    factors: dict[str, float]
    price_snapshot_id: str
    prices: dict[str, float]
    raw_price_snapshot_id: str | None = None
    raw_prices: dict[str, float] | None = None
    revisions: dict[str, dict] = field(default_factory=dict)


# Compatibility name for callers that only handle distribution-only plans.
BoundaryBasisRebase = BoundaryChangePlan


class BoundaryPriceUnavailable(ValueError):
    """A held position lacks the accepted boundary price; a later retry may recover it."""


class BoundaryPriceRevision(ValueError):
    """Prices affecting accepted boundary accounting changed and need review."""

    def __init__(
        self, message: str, details: dict,
        change_plan: BoundaryChangePlan | None = None,
    ):
        super().__init__(message)
        self.details = details
        self.change_plan = change_plan


def _held_checkpoint_tickers(checkpoint: dict) -> list[str]:
    return sorted(
        ticker
        for ticker, quantity in checkpoint.get("shares", {}).items()
        if abs(float(quantity)) > 1e-12
    )


def _verify_checkpoint_prices(
    checkpoint: dict, row, raw_row=None, tolerance: float = 0.02,
) -> "BoundaryChangePlan | None":
    """Verify only prices that can affect the accepted account boundary.

    Returns None when the boundary is unchanged, or a ``BoundaryBasisRebase``
    when a corporate action re-based the adjusted series and the caller should
    carry the checkpoint across it. Raises when a reviewer is needed.

    Three outcomes, separated per ticker by the raw close as a control:

    * adjusted hash matches — nothing happened.
    * adjusted moved, raw did not — a distribution rewrote the adjusted history
      behind the boundary. Arithmetic, not a revision; re-base and continue.
    * raw moved — a split or a corrected print. The account genuinely changed
      value, so fail closed.

    ``held_positions_v3`` checkpoints retain both accepted adjusted and raw
    prices. This lets an unrelated corrected print remain reviewable without
    preventing a distribution on another ticker from being identified. Legacy
    checkpoints without the raw map keep the aggregate, fail-closed behavior.
    """

    held = _held_checkpoint_tickers(checkpoint)
    missing = [ticker for ticker in held if _finite_price(row, ticker) is None]
    if missing:
        raise BoundaryPriceUnavailable(
            "missing accepted-boundary prices for held positions: " + ", ".join(missing)
        )

    day = pd.Timestamp(checkpoint["last_processed_session"])
    snapshot_tickers = list(checkpoint.get("price_tickers") or held)
    observed = _price_snapshot_id(day, row, snapshot_tickers)
    accepted_prices = checkpoint.get("price_snapshot")
    accepted_raw_prices = checkpoint.get("raw_price_snapshot")
    raw_snapshot_id = checkpoint.get("raw_price_snapshot_id")
    adjusted_matches = observed == checkpoint["price_snapshot_id"]
    if adjusted_matches:
        # A raw-only vendor correction does not change today's mark, but it must
        # still be reviewed and restamped or it will poison classification of a
        # later dividend on another symbol.
        if accepted_raw_prices and raw_row is not None:
            observed_raw_id = _price_snapshot_id(day, raw_row, snapshot_tickers)
            if observed_raw_id != raw_snapshot_id:
                plan = _classify_boundary_changes(
                    checkpoint, held, accepted_prices, accepted_raw_prices,
                    row, raw_row, observed,
                )
                raise BoundaryPriceRevision(
                    "held-position raw prices changed and need review",
                    _revision_details(
                        checkpoint, observed, float(checkpoint["equity"]), plan
                    ),
                    plan,
                )
        return None
    if accepted_raw_prices and raw_row is None:
        raise BoundaryPriceUnavailable(
            "raw accepted-boundary prices are unavailable for per-ticker classification"
        )
    if accepted_prices and accepted_raw_prices and raw_row is not None:
        plan = _classify_boundary_changes(
            checkpoint, held, accepted_prices, accepted_raw_prices, row, raw_row,
            observed,
        )
        if plan.revisions:
            marked = float(checkpoint["cash"]) + _position_value(
                checkpoint["shares"], row, held,
            )
            raise BoundaryPriceRevision(
                "held-position raw prices changed and need review",
                _revision_details(checkpoint, observed, marked, plan),
                plan,
            )
        return plan

    # v2 compatibility: the aggregate raw hash can prove that every raw close
    # is unchanged, but cannot identify which ticker moved after a mismatch.
    # A successful rebase or reviewed acceptance upgrades the checkpoint to v3.
    if accepted_prices and raw_snapshot_id and raw_row is not None:
        if _price_snapshot_id(day, raw_row, snapshot_tickers) == raw_snapshot_id:
            return _basis_rebase(
                checkpoint, held, accepted_prices, row, observed, raw_row=raw_row,
            )
        # Raw closes moved too: a split, or a genuine correction to a print.
        # Both change what the account is worth, so both need a reviewer.

    if checkpoint.get("price_snapshot_scope") not in {"held_positions_v1", "held_positions_v2"}:
        marked = float(checkpoint["cash"]) + _position_value(
            checkpoint["shares"], row, held,
        )
        if abs(marked - float(checkpoint["equity"])) <= tolerance:
            return None
    else:
        marked = float(checkpoint["cash"]) + _position_value(
            checkpoint["shares"], row, held,
        )

    details = _revision_details(checkpoint, observed, marked)
    if accepted_prices and raw_row is not None:
        observed_prices = _price_map(row, held)
        observed_raw_prices = _price_map(raw_row, held)
        details.update({
            "automatic_rebases": {},
            "revisions": {
                ticker: {
                    "accepted_adjusted": float(accepted_prices[ticker]),
                    "observed_adjusted": float(observed_prices[ticker]),
                    "accepted_raw": None,
                    "observed_raw": float(observed_raw_prices[ticker]),
                    "equity_impact": round(
                        float(checkpoint["shares"][ticker])
                        * (float(observed_prices[ticker])
                           - float(accepted_prices[ticker])),
                        6,
                    ),
                }
                for ticker in held
                if abs(
                    float(observed_prices[ticker]) - float(accepted_prices[ticker])
                ) > REBASE_EPSILON
            },
            "observed_price_snapshot": observed_prices,
            "observed_raw_price_snapshot": observed_raw_prices,
            "observed_raw_price_snapshot_id": _price_snapshot_id(
                day, raw_row, held
            ),
            "legacy_raw_baseline": True,
        })
    raise BoundaryPriceRevision(
        "held-position prices no longer reconcile to the accepted boundary",
        details,
    )


def _revision_details(
    checkpoint: dict, observed_id: str, marked: float,
    plan: BoundaryChangePlan | None = None,
) -> dict:
    details = {
        "kind": "price_revision",
        "expected_price_snapshot_id": checkpoint["price_snapshot_id"],
        "observed_price_snapshot_id": observed_id,
        "accepted_equity": float(checkpoint["equity"]),
        # Rounded so the proposal payload — and therefore its stable event id —
        # is identical across runs. Summation order over the held book is not
        # bit-stable, and raw floats made two identical revisions look like two
        # distinct proposals.
        "observed_equity": round(marked, 6),
        "price_snapshot_scope": checkpoint.get(
            "price_snapshot_scope", "legacy_universe_v1"
        ),
    }
    if plan is not None:
        details.update({
            "automatic_rebases": {
                ticker: {
                    "factor": round(float(factor), 12),
                    "accepted_adjusted": float(checkpoint["price_snapshot"][ticker]),
                    "observed_adjusted": float(plan.prices[ticker]),
                    "accepted_raw": float(checkpoint["raw_price_snapshot"][ticker]),
                    "observed_raw": float(plan.raw_prices[ticker]),
                    "equity_impact_before_rebase": round(
                        float(checkpoint["shares"][ticker])
                        * (float(plan.prices[ticker])
                           - float(checkpoint["price_snapshot"][ticker])),
                        6,
                    ),
                }
                for ticker, factor in sorted(plan.factors.items())
                if factor != 1.0
            },
            "revisions": plan.revisions,
            # Acceptance must restamp a complete, internally consistent basis.
            # These maps are small (held names only) and make the immutable
            # proposal independently auditable after the vendor changes again.
            "observed_price_snapshot": plan.prices,
            "observed_raw_price_snapshot": plan.raw_prices,
            "observed_raw_price_snapshot_id": plan.raw_price_snapshot_id,
        })
    return details


def _classify_boundary_changes(
    checkpoint: dict,
    held: list[str],
    accepted_prices: dict,
    accepted_raw_prices: dict,
    row,
    raw_row,
    observed_id: str,
) -> BoundaryChangePlan:
    """Classify adjusted/raw boundary movements independently per ticker."""
    day = pd.Timestamp(checkpoint["last_processed_session"])
    missing_raw = [ticker for ticker in held if _finite_price(raw_row, ticker) is None]
    if missing_raw:
        raise BoundaryPriceUnavailable(
            "missing accepted-boundary raw prices for held positions: "
            + ", ".join(missing_raw)
        )

    factors: dict[str, float] = {}
    revisions: dict[str, dict] = {}
    prices = _price_map(row, held)
    raw_prices = _price_map(raw_row, held)
    for ticker in held:
        accepted_value = accepted_prices.get(ticker)
        accepted_raw_value = accepted_raw_prices.get(ticker)
        accepted = 0.0 if accepted_value is None else float(accepted_value)
        accepted_raw = 0.0 if accepted_raw_value is None else float(accepted_raw_value)
        current = prices[ticker]
        current_raw = raw_prices[ticker]
        if accepted <= 0.0 or accepted_raw <= 0.0:
            raise BoundaryPriceRevision(
                "cannot classify the boundary: no accepted adjusted/raw price for " + ticker,
                _revision_details(checkpoint, observed_id, float(checkpoint["equity"])),
            )

        adjusted_factor = current / accepted
        raw_factor = current_raw / accepted_raw
        adjusted_changed = abs(adjusted_factor - 1.0) > REBASE_EPSILON
        raw_changed = abs(raw_factor - 1.0) > REBASE_EPSILON
        if raw_changed:
            revisions[ticker] = {
                "accepted_adjusted": accepted,
                "observed_adjusted": current,
                "accepted_raw": accepted_raw,
                "observed_raw": current_raw,
                "adjusted_factor": round(adjusted_factor, 12),
                "raw_factor": round(raw_factor, 12),
                "equity_impact": round(
                    float(checkpoint["shares"][ticker]) * (current - accepted), 6
                ),
            }
            factors[ticker] = 1.0
        else:
            factors[ticker] = adjusted_factor if adjusted_changed else 1.0

    return BoundaryChangePlan(
        factors=factors,
        price_snapshot_id=observed_id,
        prices=prices,
        raw_price_snapshot_id=_price_snapshot_id(day, raw_row, held),
        raw_prices=raw_prices,
        revisions=revisions,
    )


def _basis_rebase(
    checkpoint: dict, held: list[str], accepted_prices: dict, row, observed_id: str,
    raw_row=None,
) -> BoundaryChangePlan:
    """Per-ticker observed/accepted ratios for a re-based adjusted series."""
    factors: dict[str, float] = {}
    prices: dict[str, float] = {}
    for ticker in held:
        accepted = float(accepted_prices.get(ticker, 0.0))
        current = _finite_price(row, ticker)
        if accepted <= 0.0 or current is None:
            raise BoundaryPriceRevision(
                "cannot re-base the boundary: no accepted price for " + ticker,
                _revision_details(checkpoint, observed_id, float(checkpoint["equity"])),
            )
        factor = current / accepted
        # Snap the untouched names to exactly 1 so they are neither rescaled nor
        # reported as having moved.
        factors[ticker] = 1.0 if abs(factor - 1.0) <= REBASE_EPSILON else factor
        prices[ticker] = current
    day = pd.Timestamp(checkpoint["last_processed_session"])
    return BoundaryChangePlan(
        factors, observed_id, prices,
        raw_price_snapshot_id=(
            None if raw_row is None else _price_snapshot_id(day, raw_row, held)
        ),
        raw_prices=(None if raw_row is None else _price_map(raw_row, held)),
    )


def rebase_checkpoint(
    checkpoint: dict, rebase: BoundaryChangePlan, tolerance: float = 0.02,
) -> dict:
    """Carry an accepted checkpoint onto a re-based adjusted price series.

    Share counts absorb the corporate action so cash, equity and every prior
    published point stay exactly as accepted. Marking forward without this is
    what silently drops distributions from the curve.
    """
    # Untouched names keep their exact accepted quantity. Passing the whole book
    # through _nonzero_shares would re-round every entry, which silently moved
    # the smallest positions in the last bit.
    shares = {
        ticker: (
            round(float(quantity) / rebase.factors[ticker], 12)
            if rebase.factors.get(ticker, 1.0) != 1.0 else quantity
        )
        for ticker, quantity in checkpoint["shares"].items()
    }
    restated = {
        **checkpoint,
        "shares": shares,
        "price_snapshot": rebase.prices,
        "price_snapshot_id": rebase.price_snapshot_id,
    }
    if rebase.raw_prices is not None and rebase.raw_price_snapshot_id is not None:
        restated.update({
            "price_snapshot_scope": "held_positions_v3",
            "raw_price_snapshot": rebase.raw_prices,
            "raw_price_snapshot_id": rebase.raw_price_snapshot_id,
        })
    marked = float(restated["cash"]) + _position_value(
        restated["shares"], pd.Series(rebase.prices), sorted(rebase.prices),
    )
    if abs(marked - float(checkpoint["equity"])) > tolerance:
        raise BoundaryPriceRevision(
            "re-based book does not reconcile to the accepted boundary",
            _revision_details(checkpoint, rebase.price_snapshot_id, marked),
        )
    return restated


def accept_boundary_revision(
    checkpoint: dict, payload: dict, tolerance: float = 0.02,
) -> dict:
    """Apply a reviewed mixed revision/rebase plan without rewriting equity."""
    prices = payload.get("observed_price_snapshot")
    raw_prices = payload.get("observed_raw_price_snapshot")
    if not isinstance(prices, dict) or not isinstance(raw_prices, dict):
        raise ValueError("reviewed proposal lacks per-ticker observed price maps")

    held = _held_checkpoint_tickers(checkpoint)
    if any(ticker not in prices or ticker not in raw_prices for ticker in held):
        raise ValueError("reviewed proposal does not cover every held position")
    rebases = payload.get("automatic_rebases") or {}
    shares = dict(checkpoint["shares"])
    for ticker, change in rebases.items():
        factor = float(change["factor"])
        if ticker not in shares or factor <= 0.0:
            raise ValueError(f"invalid automatic rebase for {ticker}")
        shares[ticker] = round(float(shares[ticker]) / factor, 12)

    restated = {
        **checkpoint,
        "shares": shares,
        "price_snapshot_scope": "held_positions_v3",
        "price_tickers": held,
        "price_snapshot": {ticker: float(prices[ticker]) for ticker in held},
        "raw_price_snapshot": {ticker: float(raw_prices[ticker]) for ticker in held},
        "price_snapshot_id": payload["observed_price_snapshot_id"],
        "raw_price_snapshot_id": payload["observed_raw_price_snapshot_id"],
    }

    marked = float(restated["cash"]) + _position_value(
        restated["shares"], pd.Series(restated["price_snapshot"]), held,
    )
    revision_delta = sum(
        float(change["equity_impact"])
        for change in (payload.get("revisions") or {}).values()
    )
    # A previous accepted correction at this same boundary may already have
    # restamped the basis without changing historical equity.
    accepted_prices = checkpoint.get("price_snapshot")
    prior_basis_mark = float(checkpoint["equity"])
    if isinstance(accepted_prices, dict) and all(ticker in accepted_prices for ticker in held):
        prior_basis_mark = float(checkpoint["cash"]) + _position_value(
            checkpoint["shares"], pd.Series(accepted_prices), held,
        )
    expected_mark = prior_basis_mark + revision_delta
    if abs(marked - expected_mark) > tolerance:
        raise ValueError(
            "reviewed boundary plan does not reconcile: "
            f"marked={marked:.6f}, expected={expected_mark:.6f}"
        )
    return restated


def _review_price_snapshot_id(
    day: pd.Timestamp,
    close_row,
    tickers: list[str],
    prices_long: pd.DataFrame | None,
) -> str:
    """Hash the exact causal OHLCV frame supplied to a formula review."""
    if prices_long is None:
        return _price_snapshot_id(day, close_row, tickers)
    columns = [
        column for column in ("date", "ticker", "open", "high", "low", "close", "adj_close", "volume")
        if column in prices_long.columns
    ]
    frame = prices_long[
        (prices_long["date"] <= day) & prices_long["ticker"].isin(tickers)
    ][columns].sort_values(["date", "ticker"], kind="stable").copy()
    frame["date"] = pd.to_datetime(frame["date"]).dt.strftime("%Y-%m-%d")
    digest = hashlib.sha256()
    digest.update("ohlcv-v1\n".encode())
    digest.update("|".join(columns).encode())
    digest.update(pd.util.hash_pandas_object(frame, index=False).to_numpy().tobytes())
    return digest.hexdigest()


def _nonzero_shares(shares: dict[str, float]) -> dict[str, float]:
    return {
        ticker: round(float(quantity), 12)
        for ticker, quantity in sorted(shares.items())
        if abs(float(quantity)) > 1e-12
    }


def _checkpoint(
    strategy: dict,
    *,
    day: pd.Timestamp,
    cash: float,
    shares: dict[str, float],
    equity: float,
    peak_equity: float,
    state: ps.PortfolioState,
    pending_target: dict[str, float] | None,
    pending_cost: float,
    equity_at_prev_rebal: float | None,
    last_review: str | None,
    sessions_until_review: int | None,
    universe: list[str],
    price_row,
    raw_price_row=None,
    universe_snapshot_id: str | None = None,
) -> dict:
    formula = strategy.get("formula") or strategy.get("signal") or {}
    held_tickers = sorted(_nonzero_shares(shares))
    return {
        "schema_version": CONTRACT_VERSION,
        "strategy_id": strategy["id"],
        "last_processed_session": day.strftime("%Y-%m-%d"),
        "cash": float(cash),
        "shares": {
            ticker: float(quantity)
            for ticker, quantity in sorted(shares.items())
            if abs(float(quantity)) > 1e-12
        },
        "equity": float(equity),
        "peak_equity": float(peak_equity),
        "portfolio_state": state.to_dict(),
        "pending_target": dict(sorted((pending_target or {}).items())),
        "pending_cost_fraction": float(pending_cost),
        "equity_at_previous_review": equity_at_prev_rebal,
        "last_review_session": last_review,
        "sessions_until_review": sessions_until_review,
        "deployment_hash": content_hash({
            key: strategy.get(key)
            for key in (
                "id", "visibility", "deployed_on", "portfolio_size", "base_currency",
                "rebalance_cadence_days", "rebalance_cadence_unit",
                "rebalance_transition_anchor", "cost_model", "formula", "signal",
            )
        }),
        "formula_hash": content_hash(formula),
        "universe_snapshot_id": (
            universe_snapshot_id
            or strategy.get("_universe_snapshot_id")
            or content_hash(sorted(universe))
        ),
        "price_snapshot_id": _price_snapshot_id(day, price_row, held_tickers),
        "price_snapshot_scope": (
            "held_positions_v3" if raw_price_row is not None else "held_positions_v2"
        ),
        "price_tickers": held_tickers,
        # The accepted prices themselves, not just their hash. A hash can only
        # say *that* the boundary moved; these say by how much, per ticker,
        # which is what separates a corporate action from a bad print.
        "price_snapshot": _price_map(price_row, held_tickers),
        # Raw closes are immune to dividends, so they are the control: if the
        # adjusted basis moved and this did not, the cause was a distribution.
        "raw_price_snapshot_id": (
            None if raw_price_row is None
            else _price_snapshot_id(day, raw_price_row, held_tickers)
        ),
        "raw_price_snapshot": (
            None if raw_price_row is None
            else _price_map(raw_price_row, held_tickers)
        ),
        "cost_model_hash": content_hash(strategy["cost_model"]),
        "engine_version": ENGINE_VERSION,
    }


def _sessions_until_next_review(
    sim_index: pd.DatetimeIndex,
    rebal_dates: list[pd.Timestamp],
    cadence_days: int,
    cadence_unit: str,
) -> int | None:
    if cadence_unit != "trading_days" or not rebal_dates:
        return None
    last_review = rebal_dates[-1]
    observed_after = int((sim_index > last_review).sum())
    return max(0, cadence_days - observed_after)


def simulate(
    strategy: dict,
    opens: pd.DataFrame,
    closes: pd.DataFrame,
    prices_long: pd.DataFrame | None = None,
    dollar_volume: pd.DataFrame | None = None,
    raw_closes: pd.DataFrame | None = None,
) -> SimResult:
    """Simulate a strategy. Dispatches on the spec:

    * ``formula`` (a DSL tree) → the real vendored Astralanx evaluator, with
      engine-faithful portfolio-state threading. Requires ``prices_long``.
    * ``signal`` (a momentum block) → the lightweight built-in path.

    Costs are charged the Astralanx way (see `costs.py`): a per-rebalance equity
    haircut from turnover-scaled commission + price-scaled slippage + sqrt volume
    impact. `dollar_volume` (review-date `price × volume`) and `raw_closes`
    (nominal price) feed that model; both are optional — without `dollar_volume`
    the impact term is skipped, and without `raw_closes` the adjusted close is
    used for price scaling.

    When the spec's `cost_model` carries `impact_book_cap`, target weights are
    scaled so invested capital stays at or below capacity and excess equity
    remains cash, matching how Astralanx generated the curve prefix.
    """
    if "formula" in strategy:
        if prices_long is None:
            raise ValueError(
                f"{strategy['id']}: DSL strategies require prices_long (long OHLCV)."
            )
        return _simulate_dsl(strategy, opens, closes, prices_long, dollar_volume, raw_closes)
    return _simulate_signal(strategy, opens, closes, dollar_volume, raw_closes)


def restore_merger_boundary(checkpoint, opens, closes, raw_closes, prices_long=None):
    """Use the accepted last-trade snapshot if a reviewed merger erased its bar.

    Never inject a tradable bar into prices_long or overwrite a genuine vendor
    print. The existing accepted-boundary hash still has to reconcile.
    """
    if raw_closes is None:
        return
    last = checkpoint["last_processed_session"]
    day = pd.Timestamp(last)
    if day not in closes.index or day not in raw_closes.index:
        return
    for old, terms in listing_universe.load_mergers().items():
        if (terms["last_trading_session"] != last
                or not checkpoint.get("shares", {}).get(old)):
            continue
        if _finite_price(raw_closes.loc[day], old) is not None:
            continue
        if prices_long is not None and not prices_long.loc[
            (prices_long["date"] == day) & (prices_long["ticker"] == old)
        ].empty:
            continue  # a malformed vendor bar is not a disappeared bar
        adjusted = _finite_price(checkpoint.get("price_snapshot") or {}, old)
        raw = _finite_price(checkpoint.get("raw_price_snapshot") or {}, old)
        if adjusted is None or raw is None:
            continue
        closes.loc[day, old] = adjusted
        raw_closes.loc[day, old] = raw
        opens.loc[day, old] = adjusted  # boundary open is never executed


def simulate_incremental(
    strategy: dict,
    checkpoint: dict,
    prior_curve: list[dict],
    opens: pd.DataFrame,
    closes: pd.DataFrame,
    prices_long: pd.DataFrame | None = None,
    dollar_volume: pd.DataFrame | None = None,
    raw_closes: pd.DataFrame | None = None,
    active_universe: list[str] | None = None,
    review_universe: Callable[[str], Any] | None = None,
    evidence: list[dict] | None = None,
) -> SimResult:
    """Advance an accepted checkpoint across unseen sessions only.

    ``review_universe(session)`` (a ``universe.ReviewUniverse``) supplies the
    point-in-time candidates for each review; ``active_universe`` is the legacy
    fixed membership used when it is absent.

    Historical accounting comes exclusively from ``checkpoint`` and
    ``prior_curve``.  Older bars may be supplied as causal feature warm-up, but
    are never replayed or rewritten.  A same-session price revision is rejected
    so the caller can publish a correction proposal instead of silently
    mutating the record.
    """
    if checkpoint.get("strategy_id") != strategy["id"]:
        raise ValueError("checkpoint strategy does not match spec")
    if strategy.get("rebalance_cadence_unit", "calendar_days") != "trading_days":
        raise ValueError("incremental updates require a trading_days cadence")
    if "formula" in strategy and prices_long is None:
        raise ValueError(f"{strategy['id']}: DSL strategies require prices_long")

    expected = _checkpoint_hashes(strategy)
    for key, value in expected.items():
        if checkpoint.get(key) != value:
            raise ValueError(f"{strategy['id']}: accepted checkpoint {key} no longer matches spec")

    last = pd.Timestamp(checkpoint["last_processed_session"])
    if last not in closes.index:
        raise ValueError(f"{strategy['id']}: checkpoint session {last.date()} is absent from prices")
    restore_merger_boundary(checkpoint, opens, closes, raw_closes, prices_long)
    _verify_checkpoint_prices(checkpoint, closes.loc[last])

    existing = list(prior_curve)
    if not existing or existing[-1]["d"] != last.strftime("%Y-%m-%d"):
        raise ValueError("published curve does not end at the accepted checkpoint")

    new_index = closes.index[closes.index > last]
    tickers = list(closes.columns)
    decision_universe = list(active_universe or tickers)
    cash = float(checkpoint["cash"])
    shares = {ticker: float(checkpoint["shares"].get(ticker, 0.0)) for ticker in tickers}
    missing_columns = set(_held_checkpoint_tickers(checkpoint)) - set(tickers)
    if missing_columns:
        raise BoundaryPriceUnavailable("missing held columns: " + ", ".join(sorted(missing_columns)))
    pending_target = {
        ticker: float(weight) for ticker, weight in checkpoint.get("pending_target", {}).items()
    }
    pending_cost = float(checkpoint.get("pending_cost_fraction", 0.0))
    equity_at_prev_rebal = checkpoint.get("equity_at_previous_review")
    state = ps.PortfolioState.from_dict(checkpoint["portfolio_state"])
    account_peak = float(checkpoint["peak_equity"])
    last_review = checkpoint.get("last_review_session")
    decision_universe_snapshot_id = checkpoint["universe_snapshot_id"]
    remaining = checkpoint.get("sessions_until_review")
    if remaining is None:
        raise ValueError("incremental trading-day checkpoint lacks sessions_until_review")
    remaining = int(remaining)
    cadence = int(strategy["rebalance_cadence_days"])
    cfg = costs.CostModel.from_spec(strategy["cost_model"])
    impact_base = float(strategy["portfolio_size"])
    market_rets = _market_returns(closes)
    impact_adv, impact_volatility = _impact_inputs(closes, dollar_volume, cfg)
    needed_state = signals.formula_state_features(strategy["formula"]) if "formula" in strategy else set()
    live_since = pd.Timestamp(strategy["deployed_on"])
    ledger_events: list[dict] = []
    tail: list[dict] = []
    last_trades: list[dict] = []
    final_equity = float(checkpoint["equity"])
    mergers = listing_universe.load_mergers()
    previous_day = last

    for day in new_index:
        session = day.strftime("%Y-%m-%d")
        execute_pending = bool(pending_target)
        record = {"session": session}
        if evidence is not None and raw_closes is not None:
            # Adjusted/raw ratio changes within a catch-up run can credit
            # distributions before a new checkpoint has been persisted.
            record["embedded"] = [
                t for t, q in shares.items() if q and raw_closes.at[previous_day,t] > 0
                and raw_closes.at[day,t] > 0 and
                closes.at[day,t] / raw_closes.at[day,t] >
                (closes.at[previous_day,t] / raw_closes.at[previous_day,t]) * 1.00001
            ]
        actions = []
        # Process before validating today's held bars or executing queued orders:
        # the predecessor no longer exists on this session.
        for old, terms in sorted(mergers.items()):
            effective = terms["effective_session"]
            if not (previous_day.strftime("%Y-%m-%d") < effective <= session):
                continue
            qty = shares.get(old, 0.0)
            canceled = pending_target.pop(old, 0.0)
            if not qty and not canceled:
                continue
            if effective != session:
                raise BoundaryPriceUnavailable(f"{old}: missing merger effective session {effective}")
            successor = terms["successor"]
            actual_qty = cash_received = actual_received = credited = 0.0
            if qty:
                # The engine stores adjusted-basis quantities. Translate via
                # raw prices so the legal consideration is per actual share.
                adj_before = _finite_price(closes.loc[previous_day], old)
                raw_before = (_finite_price(raw_closes.loc[previous_day], old)
                              if raw_closes is not None and previous_day in raw_closes.index else None)
                if adj_before is None or raw_before is None:
                    raise BoundaryPriceUnavailable(f"{old}: missing pre-merger raw/adjusted basis")
                actual_qty = qty * adj_before / raw_before
                cash_received = actual_qty * terms["cash_per_share"]
                actual_received = actual_qty * terms["stock_per_share"]
                if actual_received:
                    adj_after = _finite_price(closes.loc[day], successor)
                    raw_after = (_finite_price(raw_closes.loc[day], successor)
                                 if raw_closes is not None and day in raw_closes.index else None)
                    if adj_after is None or raw_after is None:
                        raise BoundaryPriceUnavailable(f"{old}: missing merger successor price for {successor} on {session}")
                    credited = actual_received * raw_after / adj_after
                    shares[successor] += credited
                shares[old] = 0.0
                cash += cash_received
            actions.append({
                "ticker": old, "successor": successor, "shares_removed": qty,
                "actual_shares_surrendered": actual_qty, "cash_received": cash_received,
                "actual_successor_shares": actual_received,
                "adjusted_successor_shares": credited, "canceled_target_weight": canceled,
                "terms": terms,
            })
        if actions:
            ledger_events.append(make_event(strategy["id"], "corporate_actions_applied", session, {
                "actions": actions, "cash_after": cash, "shares_after": _nonzero_shares(shares),
            }))
        if prices_long is not None:
            # The wide accounting view forward-fills missing bars. That is
            # harmless for an unheld candidate between reviews, but a real
            # bar is required to mark current shares or execute a pending fill.
            from .prices import missing_price_tickers

            needed = sorted(
                {ticker for ticker, amount in shares.items() if amount != 0}
                | {ticker for ticker, weight in pending_target.items() if weight > 0}
            )
            day_bars = prices_long.loc[prices_long["date"] == day]
            missing_held = missing_price_tickers(day_bars, needed) if needed else []
            if missing_held:
                raise BoundaryPriceUnavailable(
                    f"{strategy['id']}: missing held or pending-fill prices on {session}: "
                    + ", ".join(missing_held)
                    + ". Check the market-data feed and verify whether any listed ticker "
                    "merged or delisted. For confirmed events, review the corporate-action "
                    "registry (paper_trading/delistings.json)."
                )
        if execute_pending:
            if evidence is not None:
                record["execution"] = {
                    "targets": dict(pending_target),
                    "adjusted_open": {t: float(opens.at[day,t]) for t in tickers
                                      if shares.get(t) or pending_target.get(t)},
                }
            equity_open = cash + _position_value(shares, opens.loc[day], tickers)
            shares, cash, trades = _apply_targets(
                pending_target, shares, cash, opens.loc[day], equity_open, tickers,
            )
            cash -= equity_open * pending_cost
            if trades:
                last_trades = [dict(d=session, **trade) for trade in trades]
                ledger_events.append(make_event(
                    strategy["id"], "fills_applied", session,
                    {
                        "trades": last_trades, "equity_open": round(equity_open, 8),
                        "cash_after": round(cash, 8), "shares_after": _nonzero_shares(shares),
                    },
                ))
            if pending_cost:
                ledger_events.append(make_event(
                    strategy["id"], "costs_charged", session,
                    {"fraction": pending_cost, "amount": equity_open * pending_cost},
                ))
            pending_target = {}
            pending_cost = 0.0

        remaining -= 1
        if remaining <= 0:
            review_excluded: tuple[str, ...] = ()
            review_renamed: tuple[tuple[str, str], ...] = ()
            if review_universe is not None:
                chosen = review_universe(session)
                decision_universe = list(chosen.members)
                review_excluded = tuple(chosen.excluded)
                review_renamed = tuple(chosen.renamed)
            # Fixed-universe callers must also exclude reviewed predecessors.
            decision_universe = [t for t in decision_universe
                                 if t not in mergers or mergers[t]["effective_session"] > session]
            if prices_long is not None:
                # The wide accounting frame forward-fills gaps. Candidate
                # completeness must use real bars on this review session.
                from .prices import missing_price_tickers

                missing = missing_price_tickers(
                    prices_long, decision_universe, (session,),
                )
            else:
                missing = [
                    ticker for ticker in decision_universe
                    if _finite_price(closes.loc[day], ticker) is None
                ]
            if missing:
                raise BoundaryPriceUnavailable(
                    f"{strategy['id']}: incomplete rebalance candidate prices on {session}: "
                    + ", ".join(missing)
                )
            equity_now = cash + _position_value(shares, closes.loc[day], tickers)
            prior_w = _current_weights(shares, closes.loc[day], equity_now, tickers)
            if "formula" in strategy:
                if equity_at_prev_rebal is not None and float(equity_at_prev_rebal) > 0:
                    state.push_period_return(equity_now / float(equity_at_prev_rebal) - 1.0)
                    state.update_peak(equity_now)
                override = state.scalars_for(needed_state, equity=equity_now, weights=prior_w)
                evaluated = signals.evaluate_formula(
                    strategy["formula"], prices_long=prices_long, asof=day,
                    universe=decision_universe, portfolio_size=float(strategy["portfolio_size"]),
                    prior_weights=prior_w, prior_holdings=list(prior_w),
                    portfolio_state_override=override,
                )
                target = {
                    ticker: float(weight)
                    for ticker, weight in evaluated["final_weights"].items()
                    if weight > 0
                }
                state.push_turnover(target, prior_w)
            else:
                target = signals.evaluate(strategy["signal"], closes[decision_universe], day)
            target = _cap_target_weights(target, cfg, equity_now, impact_base)
            names = set(prior_w) | set(target)
            review_price, review_adv, review_vol = _review_maps(
                day, names, raw_closes, closes, impact_adv, impact_volatility,
            )
            multiplier = costs.volatility_cost_multiplier(market_rets.loc[:day].to_numpy(), cfg)
            pending_cost = costs.rebalance_cost_fraction(
                prior_w, target, review_price, review_adv, cfg, multiplier,
                impact_book=_impact_account_book(cfg, equity_now, impact_base),
                review_daily_volatility=review_vol,
            )["total_fraction"]
            pending_target = target
            equity_at_prev_rebal = equity_now
            last_review = session
            remaining = cadence
            if review_universe is not None:
                decision_universe_snapshot_id = chosen.snapshot_id
            else:
                decision_universe_snapshot_id = (
                    strategy.get("_universe_snapshot_id")
                    or content_hash(sorted(decision_universe))
                )
            common = {
                "formula_hash": expected["formula_hash"],
                "cost_model_hash": expected["cost_model_hash"],
                "universe_snapshot_id": decision_universe_snapshot_id,
                "price_snapshot_id": _review_price_snapshot_id(
                    day, closes.loc[day], decision_universe, prices_long,
                ),
            }
            if evidence is not None:
                from .sizing import schedule
                record["rebalance"] = schedule(
                    prior_w, target, review_price, review_adv, review_vol, multiplier, cfg
                ) if target else None
                record["review"] = {
                    **common, "members": decision_universe, "prior_weights": prior_w,
                    "targets": target, "cost_fraction": pending_cost,
                    "inputs": {key: evaluated.get(key) for key in
                               ("signal_features", "eligible_symbols", "portfolio_state", "scores")}
                              if "formula" in strategy else {},
                }
            if review_excluded:
                # Members that had stopped trading before this session; the
                # snapshot id alone would not reproduce the reviewed candidates.
                common["excluded_delisted"] = list(review_excluded)
            if review_renamed:
                common["renamed_symbols"] = dict(review_renamed)
            ledger_events.append(make_event(strategy["id"], "rebalance_reviewed", session, common))
            ledger_events.append(make_event(
                strategy["id"], "targets_computed", session,
                {**common, "weights": dict(sorted(target.items()))},
            ))

        if evidence is not None:
            from .sizing import schedule
            basket = {t: q * float(closes.at[day, t]) for t, q in shares.items() if q > 0}
            if basket:
                entry_inputs = _review_maps(day, basket, raw_closes, closes, impact_adv, impact_volatility)
                record["entry"] = schedule(
                    {}, basket, *entry_inputs,
                    costs.volatility_cost_multiplier(market_rets.loc[:day].to_numpy(), cfg), cfg
                )
            evidence.append(record)
        previous_day = day
        equity_close = cash + _position_value(shares, closes.loc[day], tickers)
        final_equity = equity_close
        account_peak = max(account_peak, equity_close)
        tail.append({"d": session, "v": round(equity_close, 2)})
        ledger_events.append(make_event(
            strategy["id"], "session_marked", session,
            {
                "equity": round(equity_close, 8), "cash": round(cash, 8),
                "shares": _nonzero_shares(shares),
                "price_snapshot_id": _price_snapshot_id(
                    day, closes.loc[day], sorted(_nonzero_shares(shares)),
                ),
            },
        ))

    curve = existing + tail
    equity = pd.Series(
        [float(point["v"]) for point in curve],
        index=pd.DatetimeIndex([pd.Timestamp(point["d"]) for point in curve]),
    )
    final_day = new_index[-1] if len(new_index) else last
    final_checkpoint = dict(checkpoint)
    if len(new_index):
        final_checkpoint = _checkpoint(
            strategy, day=final_day, cash=cash, shares=shares, equity=final_equity,
            peak_equity=account_peak, state=state, pending_target=pending_target,
            pending_cost=pending_cost, equity_at_prev_rebal=equity_at_prev_rebal,
            last_review=last_review, sessions_until_review=remaining,
            universe=tickers,
            price_row=closes.loc[final_day],
            raw_price_row=(
                None if raw_closes is None or final_day not in raw_closes.index
                else raw_closes.loc[final_day]
            ),
            universe_snapshot_id=decision_universe_snapshot_id,
        )
    positions = _latest_positions(shares, closes.loc[final_day], final_equity, tickers)
    stats_backtest, stats_live = _split_stats(equity, live_since)
    return SimResult(
        equity_curve=curve, stats=_stats(equity), positions=positions,
        trades=last_trades, as_of=final_day.strftime("%Y-%m-%d"),
        stats_backtest=stats_backtest, stats_live=stats_live,
        checkpoint=final_checkpoint, ledger_events=ledger_events,
    )


def _checkpoint_hashes(strategy: dict) -> dict[str, str]:
    formula = strategy.get("formula") or strategy.get("signal") or {}
    return {
        "deployment_hash": content_hash({
            key: strategy.get(key)
            for key in (
                "id", "visibility", "deployed_on", "portfolio_size", "base_currency",
                "rebalance_cadence_days", "rebalance_cadence_unit",
                "rebalance_transition_anchor", "cost_model", "formula", "signal",
            )
        }),
        "formula_hash": content_hash(formula),
        "cost_model_hash": content_hash(strategy["cost_model"]),
        "engine_version": ENGINE_VERSION,
    }


def _simulate_signal(
    strategy: dict,
    opens: pd.DataFrame,
    closes: pd.DataFrame,
    dollar_volume: pd.DataFrame | None = None,
    raw_closes: pd.DataFrame | None = None,
) -> SimResult:
    darwin_curve = _darwin_equity_curve(strategy)
    capital = _starting_capital(strategy, darwin_curve)
    impact_base = float(strategy["portfolio_size"])
    sim_start = pd.Timestamp(simulation_curve_start(strategy))
    live_since = pd.Timestamp(strategy["deployed_on"])
    cfg = costs.CostModel.from_spec(strategy["cost_model"])
    signal = strategy["signal"]
    tickers = list(closes.columns)
    market_rets = _market_returns(closes)
    impact_adv, impact_volatility = _impact_inputs(closes, dollar_volume, cfg)

    sim_index = closes.loc[sim_start:].index
    if len(sim_index) == 0:
        raise ValueError(
            f"{strategy['id']}: no price bars on/after curve start {sim_start.date()}"
        )

    review_dates = _strategy_rebalance_dates(sim_index, sim_start, strategy)
    rebal_dates = set(review_dates)

    cash = capital
    shares = {t: 0.0 for t in tickers}
    pending_target: dict[str, float] = {}
    pending_cost = 0.0
    last_trades: list[dict] = []
    state = ps.PortfolioState(capital)
    account_peak = capital
    ledger_events: list[dict] = []

    curve: list[dict] = []
    equity_values: list[float] = []

    for i, day in enumerate(sim_index):
        # Execute the previous rebalance's target at today's open, then charge
        # the Astralanx equity haircut computed on the review date.
        if pending_target and i > 0:
            equity_open = cash + _position_value(shares, opens.loc[day], tickers)
            shares, cash, trades = _apply_targets(
                pending_target, shares, cash, opens.loc[day], equity_open, tickers,
            )
            cash -= equity_open * pending_cost
            if trades:
                last_trades = [dict(d=day.strftime("%Y-%m-%d"), **tr) for tr in trades]
                if day >= live_since:
                    ledger_events.append(make_event(
                        strategy["id"], "fills_applied", day.strftime("%Y-%m-%d"),
                        {
                            "trades": last_trades, "equity_open": round(equity_open, 8),
                            "cash_after": round(cash, 8), "shares_after": _nonzero_shares(shares),
                        },
                    ))
            if pending_cost and day >= live_since:
                ledger_events.append(make_event(
                    strategy["id"], "costs_charged", day.strftime("%Y-%m-%d"),
                    {"fraction": pending_cost, "amount": equity_open * pending_cost},
                ))
            pending_target = {}
            pending_cost = 0.0

        # Decide a new target on rebalance days (filled next open).
        if day in rebal_dates:
            target = signals.evaluate(signal, closes, day)
            equity_now = cash + _position_value(shares, closes.loc[day], tickers)
            target = _cap_target_weights(target, cfg, equity_now, impact_base)
            prior_w = _current_weights(shares, closes.loc[day], equity_now, tickers)
            names = set(prior_w) | set(target)
            price, dvol, daily_vol = _review_maps(
                day, names, raw_closes, closes, impact_adv, impact_volatility,
            )
            vol_mult = costs.volatility_cost_multiplier(market_rets.loc[:day].to_numpy(), cfg)
            pending_cost = costs.rebalance_cost_fraction(
                prior_w, target, price, dvol, cfg, vol_mult,
                impact_book=_impact_account_book(cfg, equity_now, impact_base),
                review_daily_volatility=daily_vol,
            )["total_fraction"]
            pending_target = target
            if day >= live_since:
                session = day.strftime("%Y-%m-%d")
                common = {
                    "formula_hash": content_hash(strategy.get("formula") or strategy.get("signal")),
                    "cost_model_hash": content_hash(strategy["cost_model"]),
                    "universe_snapshot_id": strategy.get("_universe_snapshot_id") or content_hash(sorted(tickers)),
                    "price_snapshot_id": _review_price_snapshot_id(
                        day, closes.loc[day], tickers, None,
                    ),
                }
                ledger_events.append(make_event(
                    strategy["id"], "rebalance_reviewed", session, common,
                ))
                ledger_events.append(make_event(
                    strategy["id"], "targets_computed", session,
                    {**common, "weights": dict(sorted(target.items()))},
                ))

        equity_close = cash + _position_value(shares, closes.loc[day], tickers)
        account_peak = max(account_peak, equity_close)
        equity_values.append(equity_close)
        curve.append({"d": day.strftime("%Y-%m-%d"), "v": round(equity_close, 2)})
        if day >= live_since:
            ledger_events.append(make_event(
                strategy["id"], "session_marked", day.strftime("%Y-%m-%d"),
                {
                    "equity": round(equity_close, 8),
                    "cash": round(cash, 8), "shares": _nonzero_shares(shares),
                    "price_snapshot_id": _price_snapshot_id(
                        day, closes.loc[day], sorted(_nonzero_shares(shares)),
                    ),
                },
            ))

    curve, equity = _stitch_curve(darwin_curve, curve)
    stats = _stats(equity)
    stats_backtest, stats_live = _split_stats(equity, live_since)
    positions = _latest_positions(shares, closes.iloc[-1], equity_values[-1], tickers)

    final_day = sim_index[-1]
    checkpoint = _checkpoint(
        strategy,
        day=final_day,
        cash=cash,
        shares=shares,
        equity=equity_values[-1],
        peak_equity=account_peak,
        state=state,
        pending_target=pending_target,
        pending_cost=pending_cost,
        equity_at_prev_rebal=None,
        last_review=review_dates[-1].strftime("%Y-%m-%d") if review_dates else None,
        sessions_until_review=_sessions_until_next_review(
            sim_index, review_dates, int(strategy["rebalance_cadence_days"]),
            strategy.get("rebalance_cadence_unit", "calendar_days"),
        ),
        universe=tickers,
        price_row=closes.loc[final_day],
        raw_price_row=(
            None if raw_closes is None or final_day not in raw_closes.index
            else raw_closes.loc[final_day]
        ),
    )
    return SimResult(
        equity_curve=curve,
        stats=stats,
        positions=positions,
        trades=last_trades,
        as_of=equity.index[-1].strftime("%Y-%m-%d"),
        stats_backtest=stats_backtest,
        stats_live=stats_live,
        checkpoint=checkpoint,
        ledger_events=ledger_events,
    )


def _simulate_dsl(
    strategy: dict,
    opens: pd.DataFrame,
    closes: pd.DataFrame,
    prices_long: pd.DataFrame,
    dollar_volume: pd.DataFrame | None = None,
    raw_closes: pd.DataFrame | None = None,
) -> SimResult:
    """Simulate a real DSL king via the vendored evaluator.

    At each rebalance the formula is evaluated with the **drifted actual** prior
    weights and engine-faithful portfolio-state features (drawdown, trailing
    turnover/volatility/hit-rate), matching how Astralanx's backtest engine carries
    state. The returned `final_weights` are the target; fills happen at the next
    open under our cost model. See docs/subsystems/paper-trading-updater.md.
    """
    darwin_curve = _darwin_equity_curve(strategy)
    capital = _starting_capital(strategy, darwin_curve)
    impact_base = float(strategy["portfolio_size"])
    sim_start = pd.Timestamp(simulation_curve_start(strategy))
    live_since = pd.Timestamp(strategy["deployed_on"])
    cfg = costs.CostModel.from_spec(strategy["cost_model"])
    formula = strategy["formula"]
    universe = list(closes.columns)
    market_rets = _market_returns(closes)
    impact_adv, impact_volatility = _impact_inputs(closes, dollar_volume, cfg)

    sim_index = closes.loc[sim_start:].index
    if len(sim_index) == 0:
        raise ValueError(
            f"{strategy['id']}: no price bars on/after curve start {sim_start.date()}"
        )

    review_dates = _strategy_rebalance_dates(sim_index, sim_start, strategy)
    rebal_set = set(review_dates)
    needed_state = signals.formula_state_features(formula)

    state = ps.PortfolioState(capital)
    cash = capital
    shares = {t: 0.0 for t in universe}
    pending_target: dict[str, float] | None = None
    pending_cost = 0.0
    equity_at_prev_rebal: float | None = None
    last_trades: list[dict] = []
    account_peak = capital
    ledger_events: list[dict] = []

    curve: list[dict] = []
    equity_values: list[float] = []

    for i, day in enumerate(sim_index):
        # Execute the previous rebalance's target at today's open, then charge
        # the Astralanx equity haircut computed on the review date.
        if pending_target is not None and i > 0:
            equity_open = cash + _position_value(shares, opens.loc[day], universe)
            shares, cash, trades = _apply_targets(
                pending_target, shares, cash, opens.loc[day], equity_open, universe,
            )
            cash -= equity_open * pending_cost
            if trades:
                last_trades = [dict(d=day.strftime("%Y-%m-%d"), **tr) for tr in trades]
                if day >= live_since:
                    ledger_events.append(make_event(
                        strategy["id"], "fills_applied", day.strftime("%Y-%m-%d"),
                        {
                            "trades": last_trades, "equity_open": round(equity_open, 8),
                            "cash_after": round(cash, 8), "shares_after": _nonzero_shares(shares),
                        },
                    ))
            if pending_cost and day >= live_since:
                ledger_events.append(make_event(
                    strategy["id"], "costs_charged", day.strftime("%Y-%m-%d"),
                    {"fraction": pending_cost, "amount": equity_open * pending_cost},
                ))
            pending_target = None
            pending_cost = 0.0

        # Rebalance decision on review days (filled at next open).
        if day in rebal_set:
            equity_now = cash + _position_value(shares, closes.loc[day], universe)

            # Close out the prior holding period's return + peak BEFORE reading
            # state, mirroring native_eval.c (peak updates at period end).
            if equity_at_prev_rebal is not None and equity_at_prev_rebal > 0:
                state.push_period_return(equity_now / equity_at_prev_rebal - 1.0)
                state.update_peak(equity_now)

            prior_w = _current_weights(shares, closes.loc[day], equity_now, universe)
            prior_holdings = list(prior_w)
            override = state.scalars_for(needed_state, equity=equity_now, weights=prior_w)

            res = signals.evaluate_formula(
                formula,
                prices_long=prices_long,
                asof=day,
                universe=universe,
                portfolio_size=capital,
                prior_weights=prior_w,
                prior_holdings=prior_holdings,
                portfolio_state_override=override,
            )
            target = {t: float(w) for t, w in res["final_weights"].items() if w > 0}
            target = _cap_target_weights(target, cfg, equity_now, impact_base)
            state.push_turnover(target, prior_w)

            names = set(prior_w) | set(target)
            price, dvol, daily_vol = _review_maps(
                day, names, raw_closes, closes, impact_adv, impact_volatility,
            )
            vol_mult = costs.volatility_cost_multiplier(market_rets.loc[:day].to_numpy(), cfg)
            pending_cost = costs.rebalance_cost_fraction(
                prior_w, target, price, dvol, cfg, vol_mult,
                impact_book=_impact_account_book(cfg, equity_now, impact_base),
                review_daily_volatility=daily_vol,
            )["total_fraction"]
            pending_target = target
            equity_at_prev_rebal = equity_now
            if day >= live_since:
                session = day.strftime("%Y-%m-%d")
                common = {
                    "formula_hash": content_hash(formula),
                    "cost_model_hash": content_hash(strategy["cost_model"]),
                    "universe_snapshot_id": strategy.get("_universe_snapshot_id") or content_hash(sorted(universe)),
                    "price_snapshot_id": _review_price_snapshot_id(
                        day, closes.loc[day], universe, prices_long,
                    ),
                }
                ledger_events.append(make_event(
                    strategy["id"], "rebalance_reviewed", session, common,
                ))
                ledger_events.append(make_event(
                    strategy["id"], "targets_computed", session,
                    {**common, "weights": dict(sorted(target.items()))},
                ))

        equity_close = cash + _position_value(shares, closes.loc[day], universe)
        account_peak = max(account_peak, equity_close)
        equity_values.append(equity_close)
        curve.append({"d": day.strftime("%Y-%m-%d"), "v": round(equity_close, 2)})
        if day >= live_since:
            ledger_events.append(make_event(
                strategy["id"], "session_marked", day.strftime("%Y-%m-%d"),
                {
                    "equity": round(equity_close, 8),
                    "cash": round(cash, 8), "shares": _nonzero_shares(shares),
                    "price_snapshot_id": _price_snapshot_id(
                        day, closes.loc[day], sorted(_nonzero_shares(shares)),
                    ),
                },
            ))

    curve, equity = _stitch_curve(darwin_curve, curve)
    stats = _stats(equity)
    stats_backtest, stats_live = _split_stats(equity, live_since)
    positions = _latest_positions(shares, closes.iloc[-1], equity_values[-1], universe)

    final_day = sim_index[-1]
    checkpoint = _checkpoint(
        strategy,
        day=final_day,
        cash=cash,
        shares=shares,
        equity=equity_values[-1],
        peak_equity=account_peak,
        state=state,
        pending_target=pending_target,
        pending_cost=pending_cost,
        equity_at_prev_rebal=equity_at_prev_rebal,
        last_review=review_dates[-1].strftime("%Y-%m-%d") if review_dates else None,
        sessions_until_review=_sessions_until_next_review(
            sim_index, review_dates, int(strategy["rebalance_cadence_days"]),
            strategy.get("rebalance_cadence_unit", "calendar_days"),
        ),
        universe=universe,
        price_row=closes.loc[final_day],
        raw_price_row=(
            None if raw_closes is None or final_day not in raw_closes.index
            else raw_closes.loc[final_day]
        ),
    )
    return SimResult(
        equity_curve=curve,
        stats=stats,
        positions=positions,
        trades=last_trades,
        as_of=equity.index[-1].strftime("%Y-%m-%d"),
        stats_backtest=stats_backtest,
        stats_live=stats_live,
        checkpoint=checkpoint,
        ledger_events=ledger_events,
    )


def _apply_targets(targets, shares, cash, open_px, equity, tickers):
    """Move holdings toward `targets` at today's open (cost-free fills).

    Fills happen at the open with no per-share slippage or commission — costs are
    charged separately as a Astralanx-style equity haircut (see `costs.py`), so the
    fill itself is equity-neutral. Returns (new_shares, new_cash, trades) where
    each trade records the *change in weight* for the ticker.
    """
    new_shares = dict(shares)
    trades: list[dict] = []

    for t in tickers:
        px = _finite_price(open_px, t)
        if px is None:
            continue
        cur_val = shares[t] * px
        cur_w = cur_val / equity if equity > 0 else 0.0
        tgt_w = targets.get(t, 0.0)
        delta_w = tgt_w - cur_w
        if abs(delta_w) < 1e-6:
            continue

        target_val = tgt_w * equity
        delta_val = target_val - cur_val
        qty = delta_val / px
        new_shares[t] = shares[t] + qty
        cash -= qty * px
        side = "buy" if delta_val > 0 else "sell"

        trades.append({
            "ticker": t,
            "side": side,
            "weight": round(abs(delta_w), 4),
            "target_weight": round(float(tgt_w), 8),
            "quantity": round(float(qty), 12),
            "price": round(float(px), 8),
            "notional": round(abs(float(delta_val)), 8),
        })

    return new_shares, cash, trades


def _stats(equity: pd.Series) -> dict:
    """CAGR, annualized Sharpe (rf=0), and max drawdown from a daily curve."""
    if len(equity) < 2:
        return {"cagr": 0.0, "sharpe": 0.0, "max_dd": 0.0}

    start_v, end_v = float(equity.iloc[0]), float(equity.iloc[-1])
    years = (equity.index[-1] - equity.index[0]).days / 365.25
    cagr = (end_v / start_v) ** (1 / years) - 1 if years > 0 and start_v > 0 else 0.0

    rets = equity.pct_change().dropna()
    if rets.std(ddof=0) > 0:
        sharpe = (rets.mean() / rets.std(ddof=0)) * np.sqrt(TRADING_DAYS)
    else:
        sharpe = 0.0

    running_max = equity.cummax()
    drawdown = equity / running_max - 1.0
    max_dd = float(drawdown.min())

    return {
        "cagr": round(float(cagr), 4),
        "sharpe": round(float(sharpe), 2),
        "max_dd": round(max_dd, 4),
    }


def _split_stats(equity: pd.Series, live_since: pd.Timestamp) -> tuple[dict, dict]:
    """Stats for the pre-live (backtest) and post-live segments of the curve.

    The boundary point `live_since` is included in both segments as their anchor.
    A segment with fewer than 2 points yields all-zeros (see `_stats`).
    """
    backtest = _stats(equity.loc[:live_since])
    live = _stats(equity.loc[live_since:])
    return backtest, live


def _latest_positions(shares, close_px, equity, tickers) -> list[dict]:
    out = []
    for t in tickers:
        px = _finite_price(close_px, t)
        if px is None:
            continue
        val = shares[t] * px
        w = val / equity if equity > 0 else 0.0
        if w > 1e-4:
            out.append({"ticker": t, "weight": round(w, 4)})
    out.sort(key=lambda p: p["weight"], reverse=True)
    return out
