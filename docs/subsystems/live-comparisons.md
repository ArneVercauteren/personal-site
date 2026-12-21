# Live comparisons for gen0194

The published ledger, benchmark and snapshot history remain unchanged. The chart reads a separate comparison file from `public/data/gen0194-comparison.json`. Its first holdings record is August 21, 2026. A comparison requires an exact match to the selected account dates and values.

## Returns

Each window starts at the first displayed close. The adjusted strategy holds estimated missing distributions as cash from the ex-date, using the previous closing position. The original paper account continues to determine trades and fees. SPY reinvests distributions using the adjusted-close convention. The gap is the strategy return minus the benchmark return in percentage points.

The matched benchmark uses the preceding close’s invested fraction, with zero interest on cash and no benchmark trading costs. The fully invested view compounds returns on invested capital. On fill days it separates the overnight move from the intraday move and charges the recorded fee once. This hypothetical view ignores capacity and additional price impact. The allocation history always describes the recorded account.

## Audit trail

The reviewed CSV lists candidate distributions from deployment through December 18, 2026. Entries before the first usable position are unverified. A cash entry adds estimated income, an in-book entry indicates an existing adjustment, and a benchmark entry applies to SPY. The November catch-up includes two adjustments associated with the November 17 checkpoint.

The daily updater checks Yahoo corporate actions over a rolling 60-day window extended for missed runs. It stores signal features, eligibility, weights and execution opens with UTC capture times under `paper_ledger/evidence`. A backfilled session retains its actual capture time.

Stock Analysis supplies independent closes and adjusted closes. When Yahoo omits a payout, the updater can supplement it if an adjustment implies more than $0.012 per share and a separate ex-date listing agrees within $0.012. A later Yahoo record takes precedence without adding the payout twice. A local run can use Tiingo by setting `TIINGO_API_KEY`. The independent check uses recorded trades and fees. Daily differences above two basis points trigger review. Missing coverage creates a warning. Auxiliary feed failures leave the original paper update available.

Run `python -m paper_trading.reconcile` to refresh distributions and `python -m paper_trading.crosscheck` to check outstanding sessions. Run `node --test scripts/test-live-comparison.mjs` with Node 24 and `python -m pytest paper_trading/tests/test_income.py` for focused checks.
