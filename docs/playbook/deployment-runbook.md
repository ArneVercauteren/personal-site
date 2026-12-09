# Playbook — paper-data deployment and recovery

## Normal operation

The weekday workflow runs once at 22:30 UTC, retries the updater up to three times, runs the Python
suite and `paper_trading.validate_data`, then commits the compatibility files, immutable
`paper_ledger/`, checkpoint in `paper_state/`, and content-addressed public snapshot. The manifest is
written last. All data writers use the `paper-data-writer-main` concurrency group; push-time rebase
detects a writer from another repository instead of silently overwriting it.

GitHub's failed-workflow notification is the failed-update/rebalance alert. A separate weekday
freshness workflow fails when the last good manifest is more than four calendar days old.

## Frontend function size

The production build reads `public/data/manifest.json` in `next.config.mjs` and excludes
all inactive snapshot directories from Next.js server-file tracing. Archived snapshots remain
committed and served as static public assets; the manifest-selected snapshot and committed
strategy bundles remain available to the dashboard, strategy pages, analytics and sitemap.
Do not delete the archive or enable larger Vercel functions just to work around trace growth.

`npm run build` runs `scripts/check-function-traces.mjs` after Next's build. It rejects
archived snapshot files in server traces and estimates route sizes from the deduplicated
server and route trace files, with a conservative 230 MB budget below Vercel's 250 MB limit.
This check also runs on data-only production builds even when their commits skip GitHub CI.
The estimate is not the final Vercel package measurement; check the deployment output if
a size failure persists.

## Before deploying a new open strategy

1. Validate the scrubbed spec and run `pytest paper_trading/tests -q`.
2. Run `python -m paper_trading.migrate --strategy <id>`.
3. Review `paper_migration/<id>.candidate.json`: an exact replay is preferred. If the current price
   vendor revision differs, `boundary_reconciled` must be true, the Darwin prefix/fill basket/current
   holdings must match, and the documented scale must reconcile shares/cash exactly to the published
   boundary without changing any public point.
4. A reviewer runs `python -m paper_trading.migrate --strategy <id> --approve --reviewer "Name"`.
5. Run the normal updater and `python -m paper_trading.validate_data` before committing.

## Corrections and recovery

- Never edit a JSONL event or accepted checkpoint by hand.
- Ordinary boundary hashes cover held positions; full-universe input hashes are retained on review
  events. Missing held prices stop the run as retryable data failures. Missing/unusable candidate
  bars are retried individually, and any unresolved declared-universe member on a review session
  stops the run before selection, including reviews encountered during catch-up. A Yahoo delisting
  warning is not evidence permitting automatic removal from the universe.
  A material or unclassifiable held-position boundary mismatch stops the updater and records a
  `correction_proposed` event; the failed CI job uploads
  its ledger/checkpoint state as a 14-day review artifact without changing the branch. It exits
  **3** — a status CI never retries, because the same inputs fail identically every time.
- Minor v3 corrections are automatically accepted when cumulative raw and adjusted changes are
  at most **0.15% per revised ticker** and cumulative gross equity impact is at most **0.1 basis
  points** of account equity at the boundary. Opposing impacts cannot cancel, and repeated
  corrections share the same limits until a new mark. Linked proposal/acceptance events record
  `acceptance: "automatic_minor_price_revision"`, the thresholds, and usage; all historical marks
  stay fixed. Material changes and legacy checkpoints still use manual review below.
- A dividend or other distribution on a held name is **not** a revision: that ticker's raw close is
  unchanged, so the updater re-bases its share count, records `basis_rebased`, and continues without
  review. Classification is per ticker: an unrelated raw correction can stop for review without
  hiding safe distribution rebases elsewhere in the book. A raw-only change is also reviewable,
  even when adjusted equity has not moved, unless it meets the minor-correction policy; either
  acceptance path restamps the raw baseline to avoid misclassifying a later distribution.
- To clear a boundary price revision:
  1. `python -m paper_trading.migrate --strategy <id> --accept-revision` re-fetches the boundary
     prices, reports each affected ticker's old/new adjusted and raw values, its equity impact, and
     any distribution rebases that can be applied safely. It writes nothing. The CI artifact is a
     convenience for reading the proposal — this command reproduces it from live prices, so a
     lapsed artifact does not block recovery.
  2. Confirm every reviewable change is explained. An ex-dividend adjustment with an unchanged raw
     close is handled automatically. A split or corrected raw print remains reviewable; investigate
     an unexplained change instead of accepting it.
  3. `... --accept-revision --reviewer "Name"` atomically re-stamps the complete adjusted/raw maps
     and both hashes, records an immutable `correction_accepted` event, and applies any independently
     safe distribution rebases with a linked `basis_rebased` event. Shares change only for those
     distributions; cash and accepted equity remain untouched. A reviewed correction's delta appears
     as a one-session step in the forward curve rather than a rewrite of published history. The
     reviewer name is published in `rebalances.json`.
- Do not hand-upgrade a `held_positions_v2` checkpoint. Its aggregate raw hash cannot identify which
  ticker changed. Review and accept the next mismatch normally; that acceptance captures complete
  held-position adjusted/raw maps and upgrades the checkpoint to `held_positions_v3`.
- An interrupted ledger/checkpoint commit is completed from `paper_state/.transactions/` on the next
  read. Public data is not published until state, compatibility files, hashes, and byte budgets pass.
- To audit without writing, run `python -m paper_trading.audit --strategy <id>`.
- To roll the site back, point `public/data/manifest.json` at a previously committed, validated
  content-addressed snapshot. Preserve the ledger and checkpoint; they are the authoritative record.

## Required repository settings

Protect the default branch and require the `paper-trading` and `frontend` CI jobs. Repository-hosted
settings cannot be encoded in this checkout, so verify them after creating or transferring the repo.
