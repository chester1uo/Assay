"""Event-derived intraday factors and receive-clock XNAS liquidity-taking replay."""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np
import polars as pl

from assay.data.intraday import NS_PER_SECOND, UTC_NS, _bounds
from assay.data.mbo import PRICE_SCALE, BookSamples, compare_xnas_bbo, read_xnas_reference, reconstruct_xnas
from assay.data.trading_status import STATE_NAMES, TRADING, TradingStatus, read_xnas_status
from assay.intraday import IntradayConfig, _evaluate_targets, _Intent, _Ledger

MS = 1_000_000


def mbo_feature_fields(depth: int) -> tuple[str, ...]:
    """Input columns projected at each decision. Labels are held separately."""
    fields = ["book_valid", "trading_state", "book_age_ms", "book_ofi_window", "quote_updates_per_sec",
              "trade_imbalance_window", "trade_direction_coverage", "buy_shares_window", "sell_shares_window",
              "unknown_shares_window", "bid_add_shares_window", "ask_add_shares_window",
              "bid_cancel_shares_window", "ask_cancel_shares_window"]
    for side in ("bid", "ask"):
        for level in range(1, depth + 1):
            suffix = "" if level == 1 else f"_{level}"
            fields.extend((f"{side}_price{suffix}", f"{side}_size{suffix}", f"{side}_orders{suffix}",
                           f"{side}_depth_{level}"))
    return tuple(fields)


@dataclass(frozen=True)
class MboConfig:
    grid_ms: int = 1000
    window_ms: int = 5000
    horizon_ms: int = 5000
    depth: int = 5
    feed_latency_ms: int = 0
    receipt_latency_ms: int = 0
    max_book_age_ms: int = 2000
    max_notional: float | None = None

    def __post_init__(self):
        limits = {"grid_ms": (100, 60_000), "window_ms": (1, 3_600_000),
                  "horizon_ms": (1, 3_600_000), "depth": (1, 10),
                  "feed_latency_ms": (0, 60_000), "receipt_latency_ms": (0, 60_000),
                  "max_book_age_ms": (0, 3_600_000)}
        for field, (lower, upper) in limits.items():
            value = getattr(self, field)
            if not isinstance(value, int) or not lower <= value <= upper:
                raise ValueError(f"{field} must be an integer between {lower} and {upper}")
        if self.max_notional is not None and (not math.isfinite(self.max_notional) or self.max_notional <= 0):
            raise ValueError("max_notional must be finite and positive")


@dataclass(frozen=True)
class _ReplayClock:
    decision: np.ndarray
    visible: np.ndarray
    window_start: np.ndarray
    label: np.ndarray
    arrival: np.ndarray
    markout: np.ndarray
    cutoff: int
    close: int

    @classmethod
    def for_session(cls, day, config, market):
        start, close = _bounds(day)
        cutoff = close - config.flatten_seconds * NS_PER_SECOND
        if cutoff <= start or config.latency_ms > 60_000:
            raise ValueError("flatten offset must fit the session and latency_ms must be at most 60000")
        grid = np.arange(start + market.grid_ms * MS, close, market.grid_ms * MS, dtype=np.int64)
        # A pre-scheduled exit is eligible even when its cutoff is not on the signal grid.
        decision = np.union1d(grid, [cutoff])
        visible = decision - market.feed_latency_ms * MS
        arrival = decision + config.latency_ms * MS
        return cls(decision, visible, visible - market.window_ms * MS,
                   visible + market.horizon_ms * MS, arrival,
                   arrival + market.horizon_ms * MS, cutoff, close)

    def query_times(self, reference):
        endpoints = [] if reference is None else reference[:, 0] - 1
        return np.unique(np.concatenate([self.decision, self.visible, self.window_start, self.label,
                                         self.arrival, self.markout, [self.close - 1], endpoints]))


@dataclass(frozen=True)
class MboSession:
    day: dt.date
    symbol: str
    config: IntradayConfig
    market: MboConfig
    features: pl.DataFrame
    labels: pl.DataFrame
    trades: pl.DataFrame
    quality: dict
    _clock: _ReplayClock
    _samples: BookSamples
    status: TradingStatus | None = None


def _positions(samples, requested):
    idx = np.searchsorted(samples.time_ns, requested)
    if np.any(idx == len(samples.time_ns)) or not np.array_equal(samples.time_ns[idx], requested):
        raise ValueError("missing XNAS replay sample")
    return idx


def _fresh(state, max_age):
    return (state[:, 1] > 0) & (state[:, 2] >= 0) & (state[:, 0] - state[:, 2] <= max_age)


def _mid(levels):
    return (levels[:, 0, 0, 0] + levels[:, 1, 0, 0]) / (2 * PRICE_SCALE)


def _divide(x, y):
    return np.divide(x, y, out=np.full(x.shape, np.nan), where=y != 0)


def _features(samples, clock, market, open_ns, status=None):
    current = _positions(samples, clock.visible)
    before = _positions(samples, clock.window_start)
    state = samples.state[current]
    start = samples.state[before]
    trading = status.at(clock.visible) if status is not None else np.full(len(state), TRADING)
    good = _fresh(state, market.max_book_age_ms * MS) & (clock.visible >= open_ns) & (trading == TRADING)
    covered = (good & (start[:, 1] > 0) & (start[:, 3] == state[:, 3])
               & (clock.window_start >= open_ns))
    if status is not None:
        covered &= status.continuous(clock.window_start, clock.visible)
    delta = np.where(covered[:, None], state[:, 4:] - start[:, 4:], np.nan)
    ofi, updates, buy, sell, unknown, bid_add, ask_add, bid_cancel, ask_cancel = delta.T
    features = {
        "ts": clock.decision,
        "book_valid": good,
        "trading_state": trading,
        "book_age_ms": np.where(state[:, 2] >= 0, (state[:, 0] - state[:, 2]) / MS, np.nan),
        "book_ofi_window": ofi,
        "quote_updates_per_sec": updates / (market.window_ms / 1000),
        "trade_imbalance_window": _divide(buy - sell, buy + sell),
        "trade_direction_coverage": _divide(buy + sell, buy + sell + unknown),
        "buy_shares_window": buy,
        "sell_shares_window": sell,
        "unknown_shares_window": unknown,
        "bid_add_shares_window": bid_add,
        "ask_add_shares_window": ask_add,
        "bid_cancel_shares_window": bid_cancel,
        "ask_cancel_shares_window": ask_cancel,
    }
    levels = samples.levels[current]
    for side_index, side in enumerate(("bid", "ask")):
        depth = levels[:, side_index]
        cumulative = np.cumsum(depth[:, :, 1], axis=1)
        for i in range(market.depth):
            suffix = "" if i == 0 else f"_{i + 1}"
            level = depth[:, i]
            features[f"{side}_price{suffix}"] = np.where(good & (level[:, 0] > 0),
                                                         level[:, 0] / PRICE_SCALE, np.nan)
            features[f"{side}_size{suffix}"] = np.where(good, level[:, 1], np.nan)
            features[f"{side}_orders{suffix}"] = np.where(good, level[:, 2], np.nan)
            features[f"{side}_depth_{i + 1}"] = np.where(good, cumulative[:, i], np.nan)

    horizon = _positions(samples, clock.label)
    horizon_state = samples.state[horizon]
    label_good = (good & _fresh(horizon_state, market.max_book_age_ms * MS)
                  & (state[:, 3] == horizon_state[:, 3])
                  & (clock.decision + market.horizon_ms * MS < clock.close))
    if status is not None:
        label_good &= status.continuous(clock.visible, clock.label)
    change = _divide(_mid(samples.levels[horizon]), _mid(levels)) - 1
    labels = pl.DataFrame(dict(ts=clock.decision, future_mid_return_bps=np.where(label_good, change * 10_000, np.nan)))
    frame = pl.DataFrame(features).with_columns(pl.col("ts").cast(UTC_NS))
    return frame, labels.with_columns(pl.col("ts").cast(UTC_NS))


def prepare_mbo_session(path: str | Path, day: dt.date, symbol: str, *,
                        config: IntradayConfig = IntradayConfig(), market: MboConfig = MboConfig(),
                        reference: str | Path | None = None, status_path: str | Path | None = None,
                        chunk_rows: int = 500_000) -> MboSession:
    """Prepare receive-time book queries for signal decisions and hypothetical order arrivals."""
    if int(config.max_shares) != config.max_shares:
        raise ValueError("MBO replay uses integer shares")
    clock = _ReplayClock.for_session(day, config, market)
    ref, ref_metadata = read_xnas_reference(reference, day, symbol) if reference else (None, None)
    samples = reconstruct_xnas(path, day, symbol, clock.query_times(ref), depth=market.depth, chunk_rows=chunk_rows)
    quality = dict(samples.quality)
    if ref is not None:
        if samples.quality["instrument_id"] != ref_metadata["instrument_id"]:
            raise ValueError("XNAS MBO and BBO reference instrument IDs differ")
        quality["bbo_reconciliation"] = dict(ref_metadata, **compare_xnas_bbo(samples, ref))
    open_ns, _ = _bounds(day)
    status = read_xnas_status(status_path, day, symbol, samples.quality["instrument_id"]) if status_path else None
    if status is None:
        quality["trading_status"] = {"type": "calendar_assumption"}
    else:
        transitions = [{"ts_ns": int(time), "state": STATE_NAMES[state]}
                       for time, state in zip(status.time_ns, status.states)
                       if open_ns < time < clock.close]
        quality["trading_status"] = dict(status.source, state_at_open=STATE_NAMES[status.at(open_ns)],
                                         transitions=transitions)
    features, labels = _features(samples, clock, market, open_ns, status)
    if not features["book_valid"].any() and (features["trading_state"] == TRADING).any():
        raise ValueError("no usable MBO decision quotes on the configured clock")
    return MboSession(day, symbol, config, market, features, labels, samples.trades, quality, clock, samples, status)


class _MarketReplay:
    def __init__(self, session, include_trace):
        self.session = session
        self.clock = session._clock
        self.samples = session._samples
        self.config = session.config
        self.max_notional = session.market.max_notional or self.config.initial_cash
        age = session.market.max_book_age_ms * MS
        self.fresh = _fresh(self.samples.state, age)
        if session.status is not None:
            self.fresh &= session.status.at(self.samples.time_ns) == TRADING
        self.mid = np.where(self.fresh, _mid(self.samples.levels), np.nan)
        self.arrivals = _positions(self.samples, self.clock.arrival)
        self.markouts = _positions(self.samples, self.clock.markout)
        self.marks = _positions(self.samples, self.clock.decision)
        self.ending_mark = int(_positions(self.samples, np.array([self.clock.close - 1]))[0])
        self.visible = _positions(self.samples, self.clock.visible)
        self.known_marks = np.where(session.features["book_valid"].to_numpy(), self.mid[self.visible], np.nan)
        self.actual = _Ledger(self.config)
        self.last_mark_ns = None
        self.last_mark_price = None
        self.known = _Ledger(self.config)
        self.consumed = {}  # (side, price, level generation) -> simulated shares consumed
        self.pending = None
        self.receipt = None
        self.lock_ns = None
        self.orders = []
        self.trace = [] if include_trace else None

    def _mark(self, index):
        price = self.mid[index]
        if math.isfinite(price):
            self.last_mark_ns = int(self.samples.time_ns[index])
            self.last_mark_price = float(price)
        self.actual.mark(price)

    def _risk_capacity(self, direction, price):
        capacity = math.floor(self.max_notional / price) - direction * int(self.actual.shares)
        if direction > 0:
            affordable = math.floor(self.actual.cash / (price * (1 + self.actual.fee_rate)))
            capacity = min(capacity, max(affordable, -int(self.actual.shares)))
        return max(0, capacity)

    def _execute(self, intent, row):
        index = self.arrivals[row]
        time = int(self.clock.arrival[row])
        self._mark(index)
        requested = int(intent.target_shares - self.actual.shares)
        remainder = abs(requested)
        sign = 1 if requested > 0 else -1
        side = int(requested > 0)
        fees_before = self.actual.fees
        notional = 0.0
        order_id = len(self.orders) + 1
        round_trip = time + self.session.market.receipt_latency_ms * MS
        if time < self.clock.close and self.fresh[index]:
            for price, shares, _, generation in self.samples.levels[index, side]:
                if not price or not remainder:
                    break
                key = (side, int(price), int(generation))
                taken = self.consumed.get(key, 0)
                level_price = int(price) / PRICE_SCALE
                capacity = self._risk_capacity(sign, level_price)
                quantity = min(remainder, max(0, int(shares) - taken), capacity)
                if quantity:
                    self.consumed[key] = taken + quantity
                    self.actual.record_fill(intent, time, sign * remainder, sign * quantity,
                                            level_price, level_price_int=int(price), order_id=order_id,
                                            receipt_ns=round_trip, liquidity="taker")
                    notional += quantity * level_price
                    remainder -= quantity
        filled = abs(requested) - remainder
        if not filled:
            self.actual.unfilled_attempts += 1
        average = notional / filled if filled else None
        arrival_mid = float(self.mid[index]) if self.fresh[index] and time < self.clock.close else None
        markout_index = self.markouts[row]
        markout = None
        if filled and time + self.session.market.horizon_ms * MS < self.clock.close and self.fresh[markout_index]:
            continuous = (self.session.status is None or self.session.status.continuous(
                time, time + self.session.market.horizon_ms * MS))
            if continuous and self.samples.state[markout_index, 3] == self.samples.state[index, 3]:
                markout = sign * (float(self.mid[markout_index]) / average - 1) * 10_000
        decision_mid = self.known_marks[row]
        self.orders.append(dict(order_id=order_id, liquidity="taker", decision_ns=int(intent.decision_ns),
                                arrival_ns=time, receipt_ns=round_trip,
                                reason=intent.reason, requested_shares=requested, filled_shares=sign * filled,
                                unfilled_shares=remainder, average_price=average,
                                decision_mid=float(decision_mid) if math.isfinite(decision_mid) else None,
                                arrival_mid=arrival_mid, markout_bps=markout,
                                fees=self.actual.fees - fees_before))
        self._mark(index)
        self.receipt = round_trip, self.actual.cash, self.actual.shares

    def _advance(self, time):
        if self.pending is not None:
            intent, row = self.pending
            if self.clock.arrival[row] <= time:
                self._execute(intent, row)
                self.pending = None
        if self.receipt is not None and self.receipt[0] <= time:
            _, self.known.cash, self.known.shares = self.receipt
            self.receipt = None

    def _taker_reserved_shares(self):
        if self.pending is not None:
            return self.pending[0].target_shares - self.known.shares
        if self.receipt is not None:
            return self.orders[-1]["requested_shares"]
        return 0

    def run(self, expression, signals):
        for i, instant in enumerate(self.clock.decision):
            time = int(instant)
            self._advance(time)
            known_mid = self.known_marks[i]
            drawdown = self.known.mark(known_mid)
            self._mark(self.marks[i])
            if (self.lock_ns is None and time < self.clock.cutoff and math.isfinite(known_mid)
                    and self.config.drawdown_limit_bps is not None and drawdown >= self.config.drawdown_limit_bps):
                self.lock_ns = time

            signal = float(signals[i])
            fresh_signal = math.isfinite(signal) and math.isfinite(known_mid)
            target = self.known.shares
            reason = "signal"
            if time >= self.clock.cutoff:
                target, reason = 0, "session_flatten"
            elif self.lock_ns is not None:
                target, reason = 0, "drawdown_lock"
            elif fresh_signal:
                shares = min(self.config.max_shares, math.floor(self.max_notional / known_mid))
                target = math.trunc(max(-1.0, min(1.0, signal)) * shares)

            can_arrive = self.clock.arrival[i] < (self.clock.cutoff if reason == "signal" else self.clock.close)
            if (target != self.known.shares and self.pending is None and self.receipt is None and can_arrive
                    and self.session.features["trading_state"][i] == TRADING):
                self.pending = _Intent(time, target, reason), i
                self._advance(time)
            if self.trace is not None:
                self.trace.append(dict(ts_ns=time, signal=signal if math.isfinite(signal) else None,
                                       target_action="set_target" if fresh_signal or reason != "signal" else "hold",
                                       target_reason=reason,
                                       decision_mid=float(known_mid) if math.isfinite(known_mid) else None,
                                       target_shares=target, known_shares=self.known.shares,
                                       actual_shares=self.actual.shares, reserved_shares=self._taker_reserved_shares(),
                                       equity=self.actual.equity, known_drawdown_bps=drawdown))

        self._advance(self.clock.close - 1)
        self._mark(self.ending_mark)
        return self._report(expression, signals)

    def _report(self, expression, signals):
        ledger = self.actual
        report = dict(expression=expression, symbol=self.session.symbol, day=self.session.day.isoformat(),
                      mode="mbo", execution_clock="capture_receive_proxy",
                      trading_status_source=(self.session.status.source["type"] if self.session.status is not None
                                             else "calendar_and_valid_book"),
                      config=asdict(self.config), market=asdict(self.session.market),
                      effective_max_notional=self.max_notional,
                      last_mark_ns=self.last_mark_ns,
                      observations=len(signals), valid_marks=int(np.isfinite(self.known_marks).sum()),
                      finite_signals=int(np.isfinite(signals).sum()), flatten_at_ns=self.clock.cutoff,
                      fees=ledger.fees, traded_notional=ledger.turnover,
                      return_bps=(ledger.equity / self.config.initial_cash - 1) * 10_000,
                      max_drawdown_bps=ledger.max_drawdown_bps, ending_cash=ledger.cash,
                      ending_equity=ledger.equity, ending_shares=ledger.shares,
                      ending_known_shares=self.known.shares, flat_at_end=ledger.shares == 0,
                      drawdown_lock_ns=self.lock_ns, unfilled_attempts=ledger.unfilled_attempts,
                      orders=self.orders, fills=ledger.fills)
        if self.trace is not None:
            report["trace"] = self.trace
        return report


def replay_mbo_session(session: MboSession, expressions: Sequence[str], *, include_trace=False) -> list[dict]:
    """Evaluate target-position expressions over event-derived, trailing features."""
    if isinstance(expressions, str) or not expressions:
        raise ValueError("expressions must be a non-empty sequence of expression strings")
    values = _evaluate_targets(session.features, session.symbol, expressions)
    return [_MarketReplay(session, include_trace).run(expr, series)
            for expr, series in zip(expressions, values)]
