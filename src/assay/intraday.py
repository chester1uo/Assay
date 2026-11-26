"""Replay factor expressions as intraday target positions with a cash ledger."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass

import numpy as np
import polars as pl

from assay.data.intraday import BOOK_FIELDS, MINUTE_NS, NS_PER_SECOND, IntradaySession
from assay.engine import FactorEngine, operators, parse
from assay.engine.ast import iter_ops


@dataclass(frozen=True)
class IntradayConfig:
    initial_cash: float = 10_000.0
    max_shares: float = 1.0
    cost_bps: float = 0.0
    latency_ms: int = 0
    flatten_seconds: int = 60
    drawdown_limit_bps: float | None = None

    def __post_init__(self):
        for name in ("initial_cash", "max_shares", "cost_bps", "drawdown_limit_bps"):
            value = getattr(self, name)
            if name == "drawdown_limit_bps" and value is None:
                continue
            if not math.isfinite(value) or (value < 0 if name == "cost_bps" else value <= 0):
                raise ValueError(f"invalid {name}: {value!r}")
        if not isinstance(self.latency_ms, int) or self.latency_ms < 0:
            raise ValueError("latency_ms must be a non-negative integer")
        if not isinstance(self.flatten_seconds, int) or self.flatten_seconds <= 0:
            raise ValueError("flatten_seconds must be a positive integer")


@dataclass(frozen=True)
class _Intent:
    decision_ns: int
    target_shares: float
    reason: str


class _Ledger:
    def __init__(self, config):
        self.cash = self.peak = self.equity = config.initial_cash
        self.shares = self.fees = self.turnover = self.max_drawdown_bps = 0.0
        self.fee_rate = config.cost_bps / 10_000
        self.fills = []
        self.unfilled_attempts = 0

    def mark(self, price):
        if math.isfinite(price):
            self.equity = self.cash + self.shares * float(price)
            self.peak = max(self.peak, self.equity)
        drawdown = (self.peak - self.equity) / self.peak * 10_000
        self.max_drawdown_bps = max(self.max_drawdown_bps, drawdown)
        return drawdown

    def fill(self, intent, ts, bid, ask, bid_size, ask_size):
        requested = intent.target_shares - self.shares
        if requested == 0:
            return
        price, size = (ask, ask_size) if requested > 0 else (bid, bid_size)
        if not math.isfinite(price):
            self.unfilled_attempts += 1
            return
        quantity = math.copysign(min(abs(requested), size), requested)
        self.record_fill(intent, ts, requested, quantity, float(price))

    def record_fill(self, intent, ts, requested, quantity, price, **details):
        notional = abs(quantity * price)
        fee = self.fee_rate * notional
        self.shares = intent.target_shares if quantity == requested else self.shares + quantity
        self.cash -= quantity * price + fee
        self.turnover += notional
        self.fees += fee
        self.fills.append(dict(decision_ns=int(intent.decision_ns), fill_ns=int(ts), reason=intent.reason,
                               requested_shares=requested, filled_shares=quantity, price=price,
                               fees=fee, position_shares=self.shares, cash_after=self.cash, **details))


def _replay(session, expr, signals, config, include_trace):
    times = session.frame["ts"].dt.epoch("ns").to_numpy()
    book = session.mode == "book"
    if book:
        bid, ask, bid_size, ask_size = (session.frame[f].to_numpy() for f in BOOK_FIELDS)
        execution_times = times
        marks = bid + (ask - bid) / 2
    else:
        bid = ask = session.frame["open"].to_numpy()
        bid_size = ask_size = np.full(len(times), np.inf)
        execution_times = times - MINUTE_NS
        marks = session.frame["close"].to_numpy()

    cutoff = session.close_ns - config.flatten_seconds * NS_PER_SECOND
    scheduled = _Intent(cutoff, 0.0, "session_flatten")
    latency = config.latency_ms * 1_000_000
    ledger = _Ledger(config)
    pending = locked = None
    trace = []
    finite_signals = 0
    for i, (observed_ns, execution_ns) in enumerate(zip(times, execution_times)):
        if execution_ns >= cutoff:
            pending = None
        intent = locked or (scheduled if execution_ns >= cutoff else pending)
        ledger.mark(marks[i] if book else bid[i])

        if intent is not None and execution_ns - intent.decision_ns >= latency and (
            not book or execution_ns > intent.decision_ns
        ):
            ledger.fill(intent, execution_ns, bid[i], ask[i], bid_size[i], ask_size[i])
            pending = None  # one execution attempt per ordinary order, including partial fills
            if not book:
                ledger.mark(bid[i])

        drawdown = ledger.mark(marks[i])
        if observed_ns < cutoff and locked is None and config.drawdown_limit_bps is not None:
            if math.isfinite(marks[i]) and drawdown >= config.drawdown_limit_bps:
                locked = _Intent(observed_ns, 0.0, "drawdown_lock")
                pending = None

        signal = float(signals[i])
        available = math.isfinite(marks[i]) and math.isfinite(signal)
        if available:
            finite_signals += 1
        if observed_ns < cutoff and locked is None and pending is None and available:
            target = max(-1.0, min(1.0, signal)) * config.max_shares
            if target != ledger.shares:
                pending = _Intent(observed_ns, target, "signal")

        if include_trace:
            trace.append(dict(ts_ns=int(observed_ns), signal=signal if available else None,
                              mark_price=float(marks[i]) if math.isfinite(marks[i]) else None,
                              position_shares=ledger.shares, equity=ledger.equity,
                              drawdown_bps=drawdown,
                              target_shares=(0.0 if locked or observed_ns >= cutoff else
                                             pending.target_shares if pending else ledger.shares)))

    mark_times = times[np.isfinite(marks)]
    return dict(expression=expr, day=session.day.isoformat(), symbol=session.symbol, mode=session.mode,
                config=asdict(config), flatten_at_ns=cutoff, observations=len(times),
                valid_marks=len(mark_times), first_mark_ns=int(mark_times[0]), last_mark_ns=int(mark_times[-1]),
                finite_signals=finite_signals,
                fees=ledger.fees, traded_notional=ledger.turnover,
                return_bps=(ledger.equity / config.initial_cash - 1) * 10_000,
                max_drawdown_bps=ledger.max_drawdown_bps, ending_cash=ledger.cash,
                ending_equity=ledger.equity, ending_shares=ledger.shares,
                flat_at_end=ledger.shares == 0, unfilled_attempts=ledger.unfilled_attempts,
                drawdown_lock_ns=int(locked.decision_ns) if locked else None, fills=ledger.fills,
                **({"trace": trace} if include_trace else {}))


def replay_intraday(session: IntradaySession, expressions: Sequence[str], *,
                    config: IntradayConfig = IntradayConfig(), include_trace: bool = False) -> list[dict]:
    """Compare expressions on one session, resetting rolling windows and cash each call.

    Expressions emit signed fractions of ``max_shares``. The session supplies
    an availability clock. Minute orders use the next bar's open, and book
    orders use a strictly later snapshot subject to the per-side displayed size.
    """
    if isinstance(expressions, str) or not expressions:
        raise ValueError("expressions must be a non-empty sequence of expression strings")
    if session.mode not in {"book", "minute"}:
        raise ValueError(f"unsupported intraday mode {session.mode!r}")
    if config.flatten_seconds * NS_PER_SECOND >= session.close_ns - session.open_ns:
        raise ValueError("flatten_seconds must be shorter than the regular session")
    if session.mode == "minute" and (config.latency_ms or config.flatten_seconds % (MINUTE_NS // NS_PER_SECOND)):
        raise ValueError("minute replay uses zero explicit latency and a whole-minute flatten offset")

    return [_replay(session, expr, values, config, include_trace)
            for expr, values in zip(expressions, _evaluate_targets(session.frame, session.symbol, expressions))]


def _evaluate_targets(frame, symbol, expressions):
    nodes = [parse(expr) for expr in expressions]
    for node in nodes:
        for name in iter_ops(node):
            if not operators.get(name).fn.__module__.startswith("assay.engine.operators."):
                raise ValueError(f"intraday replay requires built-in causal operators, got {name!r}")
    engine = FactorEngine(frame.rename({"ts": "date"}).with_columns(pl.lit(symbol).alias("symbol")))
    for result in engine.evaluate_iter(nodes):
        yield result.values[:, 0]
