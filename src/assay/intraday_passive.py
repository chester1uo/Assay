"""Single resting-order, displayed FIFO counterfactual over XNAS MBO evidence."""

from __future__ import annotations

import heapq
import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field

import numpy as np

from assay.data.mbo import PRICE_SCALE, reconstruct_xnas
from assay.data.trading_status import STATE_NAMES, TRADING
from assay.intraday import _evaluate_targets, _Intent
from assay.intraday_mbo import MS, MboSession, _MarketReplay, _positions

ACCEPTED, REJECTED, AHEAD_CANCEL, AHEAD_EXECUTION, OPPORTUNITY, INVALIDATED = range(1, 7)
_PRIORITY = {"halt": 0, "invalidate": 0, "cancel": 0, "arrive": 1, "queue": 2,
             "receipt": 3, "ttl": 4}


@dataclass(frozen=True)
class PassiveConfig:
    ttl_ms: int = 2000
    cancel_latency_ms: int = 100

    def __post_init__(self):
        if not isinstance(self.ttl_ms, int) or not 1 <= self.ttl_ms <= 60_000:
            raise ValueError("passive ttl_ms must be an integer between 1 and 60000")
        if not isinstance(self.cancel_latency_ms, int) or not 0 <= self.cancel_latency_ms <= 60_000:
            raise ValueError("cancel_latency_ms must be an integer between 0 and 60000")


@dataclass(frozen=True)
class _Evidence:
    probes: np.ndarray  # decision index by [bid, ask] -> probe id
    prices: np.ndarray
    rows: np.ndarray
    ends: np.ndarray

    def for_order(self, row, side):
        index = self.probes[row, side]
        return self.rows[self.ends[index]:self.ends[index + 1]]


def _probe_requests(session, maker):
    clock = session._clock
    visible = _positions(session._samples, clock.visible)
    prices = session._samples.levels[visible, :, 0, 0]
    duration = (max(maker.ttl_ms, session.market.receipt_latency_ms) + maker.cancel_latency_ms) * MS
    eligible = session.features["book_valid"].to_numpy() & (clock.arrival < clock.cutoff)
    row, side = np.nonzero(eligible[:, None] & (prices > 0))
    start = clock.arrival[row]
    end = np.minimum(start + duration, clock.close)
    specs = np.column_stack((start, end, prices[row, side], np.where(side == 0, ord("B"), ord("A"))))
    indices = np.full(prices.shape, -1, dtype=np.int64)
    indices[row, side] = np.arange(len(specs))
    return specs, indices, prices


def _organize_evidence(indices, prices, rows):
    # Place an invalidation ahead of execution evidence at the same clock tick.
    order = np.lexsort((rows[:, 2] != INVALIDATED, rows[:, 1], rows[:, 0]))
    rows = rows[order]
    count = int((indices >= 0).sum())
    boundaries = np.searchsorted(rows[:, 0], np.arange(count + 1))
    if count and (np.any(np.diff(boundaries) == 0)
                  or not np.isin(rows[boundaries[:-1], 2], [ACCEPTED, REJECTED]).all()):
        raise ValueError("XNAS queue replay is missing an admission decision")
    return _Evidence(indices, prices, rows, boundaries)


def _prepare_evidence(session, maker, chunk_rows):
    specs, indices, prices = _probe_requests(session, maker)
    if not len(specs):
        return _organize_evidence(indices, prices, np.zeros((0, 6), dtype=np.int64))
    quality = session._samples.quality
    result = reconstruct_xnas(quality["path"], session.day, session.symbol, np.empty(0, dtype=np.int64),
                              depth=1, chunk_rows=chunk_rows, queue_requests=specs,
                              max_queue_age_ns=session.market.max_book_age_ms * MS)
    if (result.quality["sha256"], result.quality["kernel_sha256"]) != (quality["sha256"], quality["kernel_sha256"]):
        raise ValueError("MBO input or reconstruction kernel changed between feature and queue passes")
    return _organize_evidence(indices, prices, result.queue_events)


@dataclass
class _Order:
    intent: _Intent
    arrival: int
    price: int
    direction: int
    shares: int
    venue_status: str = "in_flight"
    acknowledged: bool = False
    queue_ahead: int | None = None
    filled: int = 0
    reported_filled: int = 0
    cancel_sent: bool = False
    log: dict = field(default_factory=dict)


class _PassiveReplay(_MarketReplay):
    def __init__(self, session, maker, evidence, include_trace):
        super().__init__(session, include_trace)
        self.maker = maker
        self.evidence = evidence
        self.current: _Order | None = None
        self.events = []
        self.serial = 0
        self.receive_delay = session.market.receipt_latency_ms * MS

    def _schedule(self, time, kind, order, payload=None):
        self.serial += 1
        heapq.heappush(self.events, (time, _PRIORITY[kind], self.serial, kind, order, payload))

    def _notify(self, time, order, kind):
        self._schedule(time + self.receive_delay, "receipt", order,
                       (kind, self.actual.cash, self.actual.shares, order.filled))

    def _terminate(self, time, order, status):
        order.venue_status = status
        order.log.update(status=status, terminal_ns=time, terminal_receipt_ns=time + self.receive_delay,
                         remaining_shares=order.shares - order.filled)
        self._notify(time, order, "terminal")

    def _submit(self, time, row, target):
        desired = int(target - self.known.shares)
        side = int(desired < 0)
        if self.evidence.probes[row, side] < 0:
            return
        price = int(self.evidence.prices[row, side])
        direction = 1 if desired > 0 else -1
        qty = min(abs(desired), self._risk_capacity(direction, price / PRICE_SCALE))
        if not qty:
            return
        order_id = len(self.orders) + 1
        arrival = int(self.clock.arrival[row])
        intent = _Intent(time, self.known.shares + direction * qty, "maker_signal")
        order = _Order(intent, arrival, price, direction, qty)
        order.log = dict(order_id=order_id, liquidity="maker", decision_ns=time, arrival_ns=arrival,
                         decision_mid=float(self.known_marks[row]),
                         limit_price=price / PRICE_SCALE, requested_shares=direction * qty,
                         filled_shares=0, status="in_flight", fees=0.0, ahead_cancelled_shares=0,
                         ahead_executed_shares=0, fills_during_cancel_shares=0)
        self.orders.append(order.log)
        self.current = order
        self._schedule(arrival, "arrive", order, row)

    def _arrive(self, time, order, row):
        arrival_mid = self.mid[self.arrivals[row]]
        order.log["arrival_mid"] = float(arrival_mid) if math.isfinite(arrival_mid) else None
        status = self.session.status
        if status is not None and status.at(time) != TRADING:
            order.log["venue_trading_state"] = STATE_NAMES[status.at(time)]
            self._terminate(time, order, "status_rejected")
            return
        evidence = self.evidence.for_order(row, int(order.direction < 0))
        if not len(evidence) or evidence[0, 1] != time:
            raise ValueError("missing XNAS passive order arrival evidence")
        if evidence[0, 2] == REJECTED:
            self._terminate(time, order, "post_only_rejected")
            return
        order.venue_status = "resting"
        order.queue_ahead = int(evidence[0, 4])
        order.log.update(status="resting", queue_ahead_at_entry=order.queue_ahead,
                         ack_ns=time + self.receive_delay, queue_ahead_last=order.queue_ahead)
        self._notify(time, order, "ack")
        ttl = max(time + self.receive_delay, time + self.maker.ttl_ms * MS)
        self._schedule(ttl, "ttl", order)
        halt = status.next_block(time, self.clock.close - 1) if status is not None else None
        if halt is not None:
            self._schedule(halt[0], "halt", order, halt[1])
        for event in evidence[1:]:
            event_time = int(event[1])
            if halt is not None and event_time >= halt[0]:
                break
            kind = "invalidate" if event[2] == INVALIDATED else "queue"
            self._schedule(event_time, kind, order, event)

    def _request_cancel(self, time, order, reason):
        if order.cancel_sent:
            return
        order.cancel_sent = True
        effective = time + self.maker.cancel_latency_ms * MS
        order.log.update(cancel_sent_ns=time, cancel_due_ns=effective, cancel_reason=reason,
                         cancel_outcome="pending")
        self._schedule(effective, "cancel", order)

    def _queue(self, time, order, event):
        _, _, kind, shares, ahead, sequence = map(int, event)
        order.queue_ahead = ahead
        order.log["queue_ahead_last"] = ahead
        if kind == AHEAD_CANCEL:
            order.log["ahead_cancelled_shares"] += shares
        elif kind == AHEAD_EXECUTION:
            order.log["ahead_executed_shares"] += shares
        elif kind == OPPORTUNITY:
            qty = min(shares, order.shares - order.filled, self._risk_capacity(order.direction, order.price / PRICE_SCALE))
            if qty:
                remaining = order.shares - order.filled
                fees = self.actual.fees
                in_cancel = order.cancel_sent
                self.actual.record_fill(order.intent, time, order.direction * remaining, order.direction * qty,
                                        order.price / PRICE_SCALE, liquidity="maker", order_id=order.log["order_id"],
                                        level_price_int=order.price, receipt_ns=time + self.receive_delay,
                                        source_sequence=sequence, queue_ahead=0, cancel_in_flight=in_cancel)
                # A fill changes inventory and cash even when the next
                # decision mark is stale (for example just before a halt).
                if self.last_mark_price is None:
                    self.last_mark_price = order.price / PRICE_SCALE
                    self.last_mark_ns = time
                self.actual.mark(self.last_mark_price)
                order.filled += qty
                order.log["filled_shares"] = order.direction * order.filled
                order.log["fees"] += self.actual.fees - fees
                if in_cancel:
                    order.log["fills_during_cancel_shares"] += qty
                if order.filled == order.shares:
                    self._terminate(time, order, "filled")
                else:
                    self._notify(time, order, "partial_fill")

    def _advance_maker(self, now):
        while self.events and self.events[0][0] <= now:
            time, _, _, kind, order, payload = heapq.heappop(self.events)
            if kind == "cancel":
                accepted = order is self.current and order.venue_status == "resting"
                order.log.update(cancel_outcome="accepted" if accepted else "too_late",
                                 cancel_receipt_ns=time + self.receive_delay)
                if accepted:
                    order.log["cancel_effective_ns"] = time
                    self._terminate(time, order, "cancelled")
                continue
            if order is not self.current:
                continue
            if kind == "receipt":
                receipt, self.known.cash, self.known.shares, order.reported_filled = payload
                if receipt == "ack":
                    order.acknowledged = True
                elif receipt == "terminal":
                    self.current = None
            elif kind == "arrive":
                self._arrive(time, order, payload)
            elif order.venue_status == "resting":
                if kind == "halt":
                    order.log["venue_trading_state"] = payload
                    self._terminate(time, order, "status_cancelled")
                elif kind == "invalidate":
                    self._terminate(time, order, "book_invalidated")
                elif kind == "ttl":
                    self._request_cancel(time, order, "ttl")
                else:
                    self._queue(time, order, payload)

    def run(self, expression, signals):
        for i, instant in enumerate(self.clock.decision):
            time = int(instant)
            self._advance_maker(time)
            self._advance(time)  # active IOC used only for risk and close exits
            known_mid = self.known_marks[i]
            drawdown = self.known.mark(known_mid)
            self._mark(self.marks[i])
            if (self.lock_ns is None and time < self.clock.cutoff and math.isfinite(known_mid)
                    and self.config.drawdown_limit_bps is not None and drawdown >= self.config.drawdown_limit_bps):
                self.lock_ns = time

            signal = float(signals[i])
            risk_exit = time >= self.clock.cutoff or self.lock_ns is not None
            fresh_signal = math.isfinite(signal) and math.isfinite(known_mid)
            target = self.known.shares
            if risk_exit:
                target = 0
            elif fresh_signal:
                limit = min(self.config.max_shares, math.floor(self.max_notional / known_mid))
                target = math.trunc(np.clip(signal, -1, 1) * limit)
            trading = self.session.features["trading_state"][i] == TRADING
            order = self.current
            if order is not None:
                if order.acknowledged and not order.cancel_sent and (
                        risk_exit or not fresh_signal or target != order.intent.target_shares):
                    reason = "risk_exit" if risk_exit else "signal_changed"
                    self._request_cancel(time, order, reason)
                    self._advance_maker(time)
            elif (trading and target != self.known.shares and self.pending is None and self.receipt is None):
                if risk_exit and self.clock.arrival[i] < self.clock.close:
                    reason = "session_flatten" if time >= self.clock.cutoff else "drawdown_lock"
                    self.pending = _Intent(time, 0, reason), i
                    self._advance(time)
                elif fresh_signal and self.clock.arrival[i] < self.clock.cutoff:
                    self._submit(time, i, target)
                    self._advance_maker(time)

            if self.trace is not None:
                reserved = (self.current.direction * (self.current.shares - self.current.reported_filled)
                            if self.current is not None else self._taker_reserved_shares())
                self.trace.append(dict(ts_ns=time, signal=signal if math.isfinite(signal) else None,
                                       target_action="set_target" if fresh_signal or risk_exit else "hold",
                                       target_reason=("session_flatten" if time >= self.clock.cutoff else
                                                      "drawdown_lock" if self.lock_ns is not None else "signal"),
                                       decision_mid=float(known_mid) if math.isfinite(known_mid) else None,
                                       target_shares=target, known_shares=self.known.shares,
                                       actual_shares=self.actual.shares, reserved_shares=reserved,
                                       trading_state=STATE_NAMES[self.session.features["trading_state"][i]],
                                       equity=self.actual.equity))

        self._advance_maker(self.clock.close - 1)
        self._advance(self.clock.close - 1)
        if self.current is not None and self.current.venue_status == "resting":
            self._terminate(self.clock.close, self.current, "session_expired")
        self._mark(self.ending_mark)
        report = self._report(expression, signals)
        maker_orders = [order for order in self.orders if order.get("liquidity") == "maker"]
        report.update(execution="passive", maker=asdict(self.maker),
                      maker_orders=len(maker_orders),
                      maker_filled_orders=sum(order["filled_shares"] != 0 for order in maker_orders),
                      maker_partial_orders=sum(0 < abs(order["filled_shares"]) < abs(order["requested_shares"])
                                               for order in maker_orders),
                      maker_cancellations=sum(order["status"] == "cancelled" for order in maker_orders),
                      status_cancellations=sum(order["status"] == "status_cancelled" for order in maker_orders),
                      status_rejections=sum(order["status"] == "status_rejected" for order in maker_orders),
                      fills_during_cancel_shares=sum(order["fills_during_cancel_shares"] for order in maker_orders))
        return report


def replay_passive_session(session: MboSession, expressions: Sequence[str], *,
                           maker: PassiveConfig = PassiveConfig(), include_trace=False,
                           chunk_rows: int = 500_000) -> list[dict]:
    """Replay one displayed post-only order at a time, retiring queue evidence on cancel."""
    if isinstance(expressions, str) or not expressions:
        raise ValueError("expressions must be a non-empty sequence of expression strings")
    evidence = _prepare_evidence(session, maker, chunk_rows)
    values = _evaluate_targets(session.features, session.symbol, expressions)
    return [_PassiveReplay(session, maker, evidence, include_trace).run(expr, series)
            for expr, series in zip(expressions, values)]
