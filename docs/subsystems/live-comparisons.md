# Live investment replay for gen0194

The dashboard and detail page share one simulator. The published history remains separate. It includes the earlier deployment period and retains its original dividend treatment. The simulator defaults to October 15, 2026. August 21 is the first ledger close with sufficient position data.

## Returns and sizing

Start both series at the selected contribution, immediately before the first closing trade. Buy fractional shares in that close’s basket. Ignore all earlier returns, fees, cash and distributions. SPY invests the entire contribution and compounds the benchmark series with the missing dividend factors in `gen0194-comparison.json`. Both sides must have the same trading dates. Reject missing schedules, invalid holdings or gaps.

Scale each day’s recorded invested dollars and cash movements by simulated invested dollars divided by the previous recorded invested dollars. Add missing distributions as cash on the ex-date. At a review, cap the target using the strategy’s impact_book_cap. Apply that target fraction and the estimated cost fraction to the next opening value after the overnight move. Reserve enough to cover fees without borrowing. Use the new basket’s open-to-close return after removing the published fee. Let holdings drift until the next review. Cash earns zero. Ending values exclude liquidation costs.

The replay follows the recorded selections. It does not rerun signals or simulate different fills. The difference is strategy minus SPY. Trading costs assume a frictionless SPY purchase and charge the strategy for entry and subsequent turnover.

## Cost inputs

Each entry or review in `gen0194-sizing.json` contains a linear rate plus rows of prior and target weights normalized separately to invested capital, dollar volume and daily volatility. Apply the deployed sliced execution model per absolute dollar order. New observations come from the daily evidence capture. Historical entry estimates through December 18 use ledger quantities, archived prices where available, Yahoo bars and ChartExchange history for PSNL. The historical volatility multiplier uses a trailing equal-weight basket proxy. Both historical review rates were calibrated to reproduce the charged fees after estimated impact. Matching those fees is a regression check, not independent validation of historical liquidity or execution.

## Audit trail

The reviewed CSV lists candidate distributions from deployment through December 18, 2026. Entries before the first usable position are unverified. A cash entry adds estimated income, an in-book entry indicates an existing adjustment, and a benchmark entry applies to SPY. The November catch-up includes two adjustments associated with the November 17 checkpoint.

The daily updater checks Yahoo corporate actions over a rolling 60-day window extended for missed runs. It stores signal features, eligibility, weights and execution opens with UTC capture times under `paper_ledger/evidence`. A backfilled session retains its actual capture time.

Stock Analysis supplies independent closes and adjusted closes. When Yahoo omits a payout, the updater can supplement it if an adjustment implies more than $0.012 per share and a separate ex-date listing agrees within $0.012. A later Yahoo record takes precedence without adding the payout twice. A local run can use Tiingo by setting `TIINGO_API_KEY`. The independent check uses recorded trades and fees. Daily differences above two basis points trigger review. Missing coverage creates a warning. Auxiliary feed failures leave the original paper update available.

Run `python -m paper_trading.reconcile` to refresh distributions and `python -m paper_trading.crosscheck` to check outstanding sessions. Run `node --test scripts/test-live-comparison.mjs` with Node 24 and `python -m pytest paper_trading/tests/test_income.py` for focused checks.
