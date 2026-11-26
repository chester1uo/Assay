"""Point-in-time inputs for single-symbol US regular-session replay."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import polars as pl

from assay.data.calendar import session_open_close
from assay.data.frequency import MINUTE_1

NS_PER_SECOND = 1_000_000_000
MINUTE_NS = MINUTE_1.step_seconds * NS_PER_SECOND
UTC_NS = pl.Datetime("ns", "UTC")
BOOK_FIELDS = ("bid_price", "ask_price", "bid_size", "ask_size")
BAR_FIELDS = ("open", "high", "low", "close", "volume", "transactions")
_DBN_BAD_TS_RECV = 1 << 3
_DBN_MAYBE_BAD_BOOK = 1 << 2


@dataclass(frozen=True)
class IntradaySession:
    day: dt.date
    symbol: str
    mode: str
    frame: pl.DataFrame  # ts is the first time each input row is observable
    open_ns: int
    close_ns: int


def _bounds(day):
    return tuple(int(value.timestamp()) * NS_PER_SECOND for value in session_open_close(day))


def _utc_ns(frame, column):
    dtype = frame.schema[column]
    if not (dtype.is_integer() or isinstance(dtype, pl.Datetime) and dtype.time_zone):
        raise ValueError(f"{column} must be UTC epoch nanoseconds or a timezone-aware timestamp")
    if frame[column].null_count():
        raise ValueError(f"{column} contains missing timestamps")
    return frame.with_columns(pl.col(column).cast(UTC_NS))


def _assert_unique(frame, field):
    if frame[field].n_unique() != frame.height:
        raise ValueError(f"duplicate {field}; supply one completed snapshot per timestamp and symbol")


def _book_frame(frame, symbol, open_ns, close_ns, *, include_close=False):
    # Keep invalid updates on the clock so that they invalidate older quotes.
    if "symbol" in frame.columns:
        frame = frame.filter(pl.col("symbol") == symbol)
    frame = _utc_ns(frame, "ts").filter(pl.col("ts").cast(pl.Int64).is_between(
        open_ns, close_ns, closed="both" if include_close else "left")).sort("ts")
    _assert_unique(frame, "ts")
    frame = frame.with_columns(pl.col(*BOOK_FIELDS).cast(pl.Float64))
    bid, ask, bs, az = map(pl.col, BOOK_FIELDS)
    valid = (pl.all_horizontal(pl.col(*BOOK_FIELDS).is_finite()) & (bid > 0)
             & (ask >= bid) & (bs > 0) & (az > 0)).fill_null(False)
    fields = [pl.when(valid).then(pl.col(field)).alias(field) for field in BOOK_FIELDS]

    # Optional deeper sizes are zero when the provider explicitly reports an empty level.
    names = set(frame.columns)
    for side in ("bid", "ask"):
        sizes = [pl.col(f"{side}_size")]
        depths = sorted(int(name.rsplit("_", 1)[1]) for name in names
                        if name.startswith(f"{side}_size_") and name.rsplit("_", 1)[1].isdigit())
        if depths != list(range(2, 2 + len(depths))):
            raise ValueError(f"{side} depth size fields must be consecutive from level 2")
        for level in depths:
            sizes.append(pl.col(f"{side}_size_{level}").cast(pl.Float64))
            present = valid & pl.all_horizontal(size.is_finite() & (size >= 0) for size in sizes)
            fields.append(pl.when(present).then(pl.sum_horizontal(sizes)).alias(f"{side}_depth_{level}"))
    return frame.select("ts", *fields)


def book_session(frame: pl.DataFrame, day: dt.date, symbol: str) -> IntradaySession:
    """Build an event-time panel from completed snapshots on their availability clock."""
    open_ns, close_ns = _bounds(day)
    panel = _book_frame(frame, symbol, open_ns, close_ns)
    if panel["bid_price"].null_count() == panel.height:
        raise ValueError(f"no valid regular-session quotes for {symbol} on {day}")
    return IntradaySession(day, symbol, "book", panel, open_ns, close_ns)


def minute_session(frame: pl.DataFrame, day: dt.date, symbol: str, *,
                   book: pl.DataFrame | None = None, quote_age_ms: int = 2_000) -> IntradaySession:
    """Build a dense bar-close panel with optional backward as-of book observations."""
    open_ns, close_ns = _bounds(day)
    if "symbol" in frame.columns:
        frame = frame.filter(pl.col("symbol") == symbol)
    bars = _utc_ns(frame, "window_start").filter(pl.col("window_start").cast(pl.Int64)
                                                .is_between(open_ns, close_ns, closed="left"))
    _assert_unique(bars, "window_start")
    starts = bars["window_start"].cast(pl.Int64).to_numpy()
    if np.any((starts - open_ns) % MINUTE_NS != 0):
        raise ValueError("minute bars must start on the exchange's regular-session minute grid")
    numeric = bars.select("window_start", pl.col(*BAR_FIELDS).cast(pl.Float64))
    clean = numeric.with_columns(
        pl.when(pl.col(f).is_finite() & (pl.col(f) > 0 if f in BAR_FIELDS[:4] else pl.col(f) >= 0))
        .then(pl.col(f)).alias(f) for f in BAR_FIELDS
    )
    if clean["close"].null_count() == clean.height:
        raise ValueError(f"no valid regular-session minute closes for {symbol} on {day}")

    grid = pl.DataFrame({"window_start": np.arange(open_ns, close_ns, MINUTE_NS, dtype=np.int64)})
    panel = (grid.with_columns(pl.col("window_start").cast(UTC_NS))
             .join(clean, on="window_start", how="left").sort("window_start")
             .with_columns((pl.col("window_start") + pl.duration(minutes=1, time_unit="ns")).alias("ts"))
             .select("ts", *BAR_FIELDS))
    if book is not None:
        if not isinstance(quote_age_ms, int) or quote_age_ms < 0:
            raise ValueError("quote_age_ms must be a non-negative integer")
        quotes = _book_frame(book, symbol, open_ns, close_ns, include_close=True).rename({"ts": "quote_ts"})
        panel = panel.join_asof(quotes, left_on="ts", right_on="quote_ts", strategy="backward",
                                tolerance=dt.timedelta(milliseconds=quote_age_ms))
        panel = panel.with_columns(
            ((pl.col("ts") - pl.col("quote_ts")).dt.total_nanoseconds() / 1e6).alias("book_age_ms")
        ).drop("quote_ts")
    return IntradaySession(day, symbol, "minute", panel, open_ns, close_ns)


def read_book(path: str | Path, symbol: str) -> pl.DataFrame:
    """Load canonical Parquet or a Databento single-symbol BBO-1s file."""
    path = Path(path)
    if path.suffix == ".parquet":
        frame = pl.scan_parquet(path)
        if "symbol" in frame.collect_schema():
            frame = frame.filter(pl.col("symbol") == symbol)
        return frame.collect()

    if not (path.name.endswith(".dbn.zst") or path.suffix == ".dbn"):
        raise ValueError("book input must be Parquet or Databento DBN")
    try:
        import databento
    except ImportError as exc:
        raise ValueError("install assay[intraday] to read Databento DBN files") from exc

    store = databento.DBNStore.from_file(path)
    schema = str(store.metadata.schema)
    if schema not in {"bbo-1s", "cbbo-1s"}:
        raise ValueError(f"DBN schema {schema!r} requires conversion to completed snapshots in Parquet")
    if list(store.metadata.symbols) != [symbol] or str(store.metadata.stype_in) != "raw_symbol":
        raise ValueError(f"DBN metadata must bind the single raw symbol {symbol!r}")
    records = store.to_ndarray()
    if np.unique(records["instrument_id"]).size > 1:
        raise ValueError("DBN contains multiple instrument IDs")
    flags = records["flags"]
    if np.any(flags & _DBN_BAD_TS_RECV):
        raise ValueError("DBN contains unreliable ts_recv values (F_BAD_TS_RECV)")
    valid_book = (flags & _DBN_MAYBE_BAD_BOOK) == 0
    fields = {"ts": records["ts_recv"].astype(np.int64)}
    for side in ("bid", "ask"):
        price = records[f"{side}_px_00"]
        fields[f"{side}_price"] = np.where(valid_book & (price != np.iinfo(np.int64).max), price / 1e9, np.nan)
        fields[f"{side}_size"] = np.where(valid_book, records[f"{side}_sz_00"], np.nan)
    return pl.DataFrame(fields)
