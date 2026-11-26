"""Receive-time trading states for continuous-session XNAS replay."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import polars as pl

from assay.data.intraday import _utc_ns
from assay.data.mbo import XNAS, _open_dbn, _source_identity, _unchanged_source_digest

UNKNOWN, TRADING, HALTED, QUOTE_ONLY, CLOSED = range(5)
STATES = {"unknown": UNKNOWN, "trading": TRADING, "halted": HALTED,
          "quote_only": QUOTE_ONLY, "closed": CLOSED}
STATE_NAMES = tuple(STATES)


@dataclass(frozen=True)
class TradingStatus:
    time_ns: np.ndarray
    states: np.ndarray
    source: dict

    def at(self, time):
        indices = np.searchsorted(self.time_ns, time, side="right")
        return np.concatenate(([UNKNOWN], self.states))[indices]

    def continuous(self, start, end):
        left = np.searchsorted(self.time_ns, start, side="right")
        right = np.searchsorted(self.time_ns, end, side="right")
        return (left == right) & (self.at(start) == TRADING)

    def next_block(self, start, end):
        """First nontrading transition in (start, end], if any."""
        lo = int(np.searchsorted(self.time_ns, start, side="right"))
        hi = int(np.searchsorted(self.time_ns, end, side="right"))
        for idx in range(lo, hi):
            if self.states[idx] != TRADING:
                return int(self.time_ns[idx]), STATE_NAMES[self.states[idx]]
        return None


def _timeline(times, states, source):
    if not len(times) or np.any(times[1:] < times[:-1]):
        raise ValueError("status records must have an increasing receive-time axis")
    if np.any(times < 0):
        raise ValueError("status records contain an invalid receive timestamp")
    # as-of queries use the final message at a timestamp. Keep intermediate
    # changes so a halt/resume round trip still interrupts existing orders.
    changes = np.r_[True, states[1:] != states[:-1]]
    return TradingStatus(times[changes], states[changes], source)


def _session_day_bounds(day):
    eastern = ZoneInfo("America/New_York")
    return tuple(int(dt.datetime.combine(date, dt.time(), tzinfo=eastern).timestamp()) * 1_000_000_000
                 for date in (day, day + dt.timedelta(days=1)))


def read_xnas_status(path: str | Path, day: dt.date, symbol: str, instrument_id: int) -> TradingStatus:
    path = Path(path)
    identity = _source_identity(path)
    start, end = _session_day_bounds(day)
    if path.suffix == ".parquet":
        frame = pl.read_parquet(path)
        if "venue" in frame.columns:
            frame = frame.filter(pl.col("venue") == XNAS)
        if "symbol" in frame.columns:
            frame = frame.filter(pl.col("symbol") == symbol)
        if "instrument_id" in frame.columns:
            frame = frame.filter(pl.col("instrument_id") == instrument_id)
        frame = _utc_ns(frame, "ts").filter(
            pl.col("ts").dt.epoch("ns").is_between(start, end, closed="left"))
        provenance = "caller_supplied"
        if "provenance" in frame.columns:
            values = frame["provenance"].unique().to_list()
            if len(values) != 1 or not values[0]:
                raise ValueError("status Parquet must specify a single provenance value")
            provenance = str(values[0])
        times = frame["ts"].dt.epoch("ns").to_numpy()
        try:
            states = np.array([STATES[state] for state in frame["state"].to_list()], dtype=np.int8)
        except KeyError as exc:
            raise ValueError(f"unknown trading state: {exc.args[0]!r}") from exc
        flavor = "status_parquet"
    else:
        store = _open_dbn(path, symbol, "status", day)
        rows = store.to_ndarray()
        if not len(rows) or set(rows["instrument_id"]) != {instrument_id}:
            raise ValueError("XNAS status file must bind the MBO instrument")
        current_day = rows[(rows["ts_recv"] >= start) & (rows["ts_recv"] < end)]
        times, states = _dbn_transitions(current_day)
        flavor, provenance = "databento_xnas_status", "provider_archive"
    if not len(times):
        raise ValueError(f"no trading status updates on US session date {day}")
    source = {"type": flavor, "provenance": provenance, "path": str(path),
              "sha256": _unchanged_source_digest(path, identity)}
    return _timeline(times, states, source)


def _dbn_transitions(rows):
    # Databento Status action codes distinguish auction and quote-only periods
    # even if a provider supplies a generic is_trading flag.
    action_states = {1: QUOTE_ONLY, 2: QUOTE_ONLY, 3: QUOTE_ONLY, 4: QUOTE_ONLY, 5: QUOTE_ONLY,
                     7: TRADING, 8: HALTED, 9: HALTED, 10: HALTED, 12: CLOSED, 13: CLOSED,
                     15: UNKNOWN}
    times, states = [], []
    previous = UNKNOWN
    explicit = False
    for row in rows:
        action = int(row["action"])
        state = action_states.get(action)
        trading = row["is_trading"]
        if state is not None:
            explicit = True
            if state == TRADING and trading in (b"N", "N", ord("N")):
                state = UNKNOWN
        elif trading in (b"N", "N", ord("N")) and previous == TRADING:
            state = UNKNOWN
        elif not explicit and previous == UNKNOWN and trading in (b"Y", "Y", ord("Y")):
            state = TRADING
        else:
            state = previous
        times.append(int(row["ts_recv"]))
        states.append(state)
        previous = state
    return np.asarray(times, dtype=np.int64), np.asarray(states, dtype=np.int8)
