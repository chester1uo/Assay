# CLI Reference

All commands run as `python -m assay.cli <subcommand>` (or `assay <subcommand>` once
`pip install -e .`'d — the console scripts are `assay` and `assay-data`). Commands resolve
config from the environment / `.env`; only data-touching commands need MASSIVE credentials.

## Data pipeline

| Command | Purpose |
|---|---|
| `discover` | List MASSIVE flat-file prefixes (connectivity sanity check) |
| `prepare-nasdaq100 --start S --end E` | Full prepare: universe → corp-actions → prices. Flags: `--skip-universe/-corp-actions/-prices` |
| `universe --index NASDAQ100 --start S --end E` | Build `universe_snapshots` |
| `corp-actions --start S --end E [--symbols A,B]` | Fetch splits & dividends |
| `prices --start S --end E [--symbols A,B]` | Download & normalize day aggregates |
| `status` | Show ingested rows, date range, partitions |
| `verify --start S --end E [--adj split]` | Read a PIT panel and print a summary |

## Factor engine

| Command | Purpose |
|---|---|
| `parse '<expr>'` | Parse a factor expression → dialect, AST, fields, operators (no data needed) |
| `eval '<expr>' --start S --end E [--as-of D] [--adj split] [--index NASDAQ100]` | Evaluate the factor matrix over the PIT panel; print coverage + top/bottom names |

## Backtest & library (SDK-backed)

| Command | Purpose |
|---|---|
| `run '<expr>' --start S --end E [...]` | Full scored `FactorReport` summary (rank_ic, rank_icir, decay, failure_mode, suggestion) |
| `batch <file|exprs...> --start S --end E [--output results.parquet]` | Batch-evaluate (one expr per line in a file; `#` comments skipped), sorted by rank_icir |
| `report <factor_id>` | Pretty-print a saved factor from the library |
| `library list/get/delete/prune [...]` | Manage the factor library (e.g. `library list --sort rank_icir --limit 20`) |
| `portfolio '<expr>' --start S --end E [--rebalance monthly] [--weight-method signal_prop] [--market US] [--long-short] [--output pf.json]` | Run a portfolio backtest; print total/annual return, Sharpe, max drawdown, turnover, cost drag |

## Intraday replay

`assay intraday` compares target-position expressions for one symbol in one US regular trading session. Each expression emits a signed fraction of `--max-shares`. Use `1`, `-1`, and `0` for fixed long, short, and flat baselines. Cash, positions, and lookback windows start fresh for each session.

```bash
assay intraday --mode minute --date 2026-05-20 --symbol QQQ \
  --max-shares 10 --cost-bps 1 --drawdown-limit-bps 50 \
  'sign(ts_ema(close,5)-ts_ema(close,20))' 1 0

assay intraday --mode book --date 2026-05-20 --symbol QQQ \
  --book qqq-quotes.parquet --latency-ms 100 --cost-bps 1 \
  'where(book_spread_bps(bid_price,ask_price)<2,sign(ts_mean(book_ofi(bid_price,ask_price,bid_size,ask_size),5)),0)' 0
```

Minute replay reads the local MASSIVE mirror under `MASSIVE_DATA_DIR`. A bar becomes observable at its close, and the next bar's open is the execution proxy. Supply `--book` to join snapshots backward at each bar close with `--quote-age-ms` (default 2000).

Book replay attempts execution on a strictly later snapshot that meets the latency floor. Buys use the ask, sells use the bid, and fills are capped by displayed size. The remaining quantity on a regular order is canceled. A book Parquet needs `ts`, `bid_price`, `ask_price`, `bid_size`, and `ask_size`. Use timezone-aware availability timestamps or UTC Unix nanoseconds and one completed state per symbol and timestamp. An optional `symbol` column supports filtering. Supply consecutive deeper size columns such as `bid_size_2` and `ask_size_2` to access cumulative `bid_depth_2` and `ask_depth_2` in expressions. OFI uses consecutive valid observations and is measured in shares. Lookback windows count observations in book mode and minutes in minute mode.

Install `assay[intraday]` to read single-symbol Databento BBO-1s or CBBO-1s DBN files. `ts_recv` is their interval end. The reader marks unreliable books as missing and rejects files with unreliable receive timestamps. A snapshot can repeat a previously reported quote, so simulated fills are proxies based on observed prices and displayed size. [Databento BBO schema](https://databento.com/docs/schemas/bbo) · [Quality flags](https://databento.com/docs/conventions/common-fields-enums-types#flags)

The report includes net return, maximum drawdown, fees, fills, and residual shares. `--flatten-seconds` starts liquidation 60 seconds before the exchange close by default, including half days. `--trace` includes signals, positions, and equity per observation, with timestamps in Unix nanoseconds. In Python, construct a panel with `minute_session` or `book_session` from `assay.data.intraday`, then call `assay.intraday.replay_intraday`.

### Market-by-order replay

`--mode mbo` streams a local, single-symbol XNAS.ITCH MBO DBN file for one US regular session. Install `assay[intraday]` and make a C++17 compiler available as `c++`. An optional same-venue BBO-1s DBN file supplied with `--book` adds a price and displayed-size reconciliation report.

```bash
assay intraday --mode mbo --date 2026-05-20 --symbol QQQ \
  --mbo qqq-mbo.dbn.zst --book qqq-xnas-bbo-1s.dbn.zst \
  --grid-ms 1000 --window-ms 5000 --depth 5 --initial-cash 10000 \
  --max-shares 10 --cost-bps 1 --latency-ms 100 --receipt-latency-ms 100 \
  --features-output qqq-features.parquet --trades-output qqq-trades.parquet \
  --labels-output qqq-labels.parquet \
  'sign(book_ofi_window)' 'sign(trade_imbalance_window)' 0
```

The receive-time book supplies per-level prices, shares and order counts, event-derived `book_ofi_window`, `trade_imbalance_window`, known trade direction coverage and quote update rate. The feature window is set by `--window-ms`. Future labels are exported separately. Order intents use a fixed grid (at least 100 ms). Arrival and fill receipt have separate configured delays. The simulation sweeps displayed levels and subtracts previously consumed shares while each level remains active. The position notional cap defaults to initial cash and can be set via `--max-notional`. Purchases that increase a long position are also constrained by cash after fees.

The execution proxy uses observed capture time, a single venue's displayed order book and the regular-session calendar. Python entry points are `assay.intraday_mbo.prepare_mbo_session` and `replay_mbo_session`. [Databento XNAS.ITCH specification](https://databento.com/docs/datasets/xnas-itch)

### Passive orders and trading status

Use `--execution passive` with `--mode mbo`. The strategy posts one order at the observed same-side touch. At simulated arrival it joins the displayed queue or is rejected if the limit would cross. Identified cancellations and executions reduce ahead quantity. After the displayed queue ahead has cleared, executions of historical orders behind the simulated order at the same price can produce full or partial fills. The replay assumes the historical flow is unchanged and uses a receive-clock proxy. [Nasdaq execution priority](https://listingcenter.nasdaq.com/rulebook/nasdaq/rules/nasdaq-equity-4) · [XNAS.ITCH MBO normalization](https://databento.com/docs/datasets/xnas-itch)

`--maker-ttl-ms` sets the time from arrival until a cancel is sent (after acknowledgment). `--cancel-latency-ms` sets cancel arrival delay. Later fills can arrive while cancellation is in flight. A new order waits for the previous order's terminal receipt. Risk and session-end exits first retire the passive order, then try an active sweep. Both roles use `--cost-bps`.

`--status` accepts same-symbol XNAS status DBN or a Parquet file with receive timestamps `ts` and states `trading`, `halted`, `quote_only`, `closed`, or `unknown`. The file is restricted to the selected New York date. Nontrading states block execution and cancel resting orders under this simulation policy, and a resumed order starts with a new queue position. Without a status file the report identifies the calendar assumption. Scenario Parquet can include a `provenance` field. [Databento status schema](https://databento.com/docs/schemas/status)

## Multi-session QQQ/SPY research

`assay pair-research --manifest xnas-paired-sessions.json --plan request.json --output pair-run` evaluates fixed target-position expressions for QQQ and SPY using common XNAS decision timestamps. The input manifest specifies `venue` and `sessions`. A session has `day` and per-symbol `QQQ` and `SPY` objects containing `mbo`, `bbo-1s`, and optional `status` file paths. Relative paths are resolved against the manifest.

The plan supplies ordered, nonoverlapping `dates.development`, `dates.validation`, and `dates.holdout` arrays and a `candidates` list of `id`, `expression`, and optional `baseline` records. `peer_` fields are the other ETF's features already available on the same decision clock. `execution` and `market` accept the single-session configuration fields. Choose `mode: "passive"` and optional `maker.ttl_ms` and `maker.cancel_latency_ms` to use displayed FIFO replay. Each target uses its own cash and inventory.

The runner freezes the plan, saves daily receipts, and seals candidate selection using validation net returns before opening holdout dates. The clock, cutoff and valid books from both ETFs determine the trading cohort independently of the candidate list. Missing signals and residual inventory affect only the corresponding candidate. Finite future labels determine prediction eligibility only. The summary records timestamp fingerprints and reports paired Rank IC differences only for identical scored timestamps. Reuse the same output directory to resume with the same inputs and implementation.

## Agent-driven intraday execution

`assay intraday-execute --settings execution.json --journal execution.sqlite` takes JSONL on stdin and emits one JSON reply per event. Start with `{"day":"2026-05-20","mode":"paper"}`. Each event has a unique `id`, a `kind`, and a nondecreasing UTC Unix nanosecond `receive_ns`. Send `activate` with a strategy and revision, then `phase` and a fresh `quote` for the symbol. A `target` supplies the revision, signed net `shares`, and an `ioc` or `post_only` style. Prices and cash use billionths of a US dollar, and `fee_ppm` is parts per million of traded notional.

Paper mode simulates executions on replayed quotes and trades. Bridge mode supplies durable submit and cancel commands to an external broker adapter. After a `gateway` connection event, send a reconciled snapshot of positions, cash, and open orders with the same gateway ID before submitting orders.

## Servers

| Command | Purpose |
|---|---|
| `serve-api [--host 0.0.0.0] [--port 8000]` | Run the FastAPI REST API + WebUI (uvicorn) |
| `serve-mcp [--transport stdio|http|sse] [--port 8001]` | Run the MCP server for LLM agents |

## Examples

```bash
# prepare + inspect
python -m assay.cli prepare-nasdaq100 --start 2025-01-01 --end 2026-06-09
python -m assay.cli status

# evaluate
python -m assay.cli parse 'cs_rank(ts_corr(close, volume, 20))'
python -m assay.cli run   'cs_rank(ts_corr(close, volume, 20))' --start 2025-01-02 --end 2026-06-09

# batch from a file
printf 'ts_returns(close, 20)\nts_corr(close, volume, 20)\n' > factors.txt
python -m assay.cli batch factors.txt --start 2025-01-02 --end 2026-06-09 --output out.parquet

# portfolio
python -m assay.cli portfolio 'cs_rank(ts_returns(close, 20))' \
    --start 2025-01-02 --end 2026-06-09 --rebalance monthly --weight-method signal_prop

# serve
python -m assay.cli serve-api --port 8000        # http://localhost:8000
```

Add `-v` before any subcommand for debug logging.
