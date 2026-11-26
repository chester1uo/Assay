"""Durable order execution for agent-supplied QQQ/SPY position targets.

The bridge exposes transport-neutral commands. The paper venue uses recorded
quotes and same-price trades on the input clock.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import sqlite3
from dataclasses import asdict, dataclass, field
from pathlib import Path

from assay.data.intraday import NS_PER_SECOND, _bounds
from assay.data.mbo import PRICE_SCALE

SYMBOLS = ("QQQ", "SPY")
PHASES = {"unknown", "trading", "halted", "quote_only", "closed"}


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _integer(value, name, minimum=0):
    if type(value) is not int or value < minimum or value >= 2**63:
        raise ValueError(f"{name} must be an integer at least {minimum}")
    return value


def _identifier(value, name):
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise ValueError(f"{name} must be a nonempty string of at most 200 characters")
    return value


@dataclass(frozen=True)
class ExecutionConfig:
    day: str
    mode: str = "paper"
    initial_cash_nanos: int = 100_000 * PRICE_SCALE
    max_gross_nanos: int = 100_000 * PRICE_SCALE
    max_position_shares: int = 100
    max_quote_age_ns: int = 2 * NS_PER_SECOND
    max_orders_per_second: int = 50
    flatten_seconds: int = 60
    drawdown_bps: int = 100
    tx_latency_ns: int = 20_000_000
    cancel_latency_ns: int = 100_000_000
    fee_ppm: int = 100
    opening_positions: dict[str, int] = field(default_factory=dict)
    opening_marks_nanos: dict[str, int] = field(default_factory=dict)

    def __post_init__(self):
        dt.date.fromisoformat(self.day)
        if self.mode not in {"paper", "bridge"}:
            raise ValueError("execution mode must be paper or bridge")
        for name in ("initial_cash_nanos", "max_gross_nanos", "max_position_shares",
                     "max_quote_age_ns", "max_orders_per_second", "flatten_seconds", "drawdown_bps"):
            _integer(getattr(self, name), name, 1)
        for name in ("tx_latency_ns", "cancel_latency_ns", "fee_ppm"):
            _integer(getattr(self, name), name)
        if self.fee_ppm > 1_000_000 or self.drawdown_bps > 10_000:
            raise ValueError("fee_ppm must be <= 1000000 and drawdown_bps must be <= 10000")
        if (not isinstance(self.opening_positions, dict) or not isinstance(self.opening_marks_nanos, dict)
                or set(self.opening_positions) - set(SYMBOLS) or set(self.opening_marks_nanos) - set(SYMBOLS)):
            raise ValueError("opening inventory must use QQQ and SPY")
        for sym, shares in self.opening_positions.items():
            if type(shares) is not int:
                raise ValueError("opening position must be an integer")
            if shares and sym not in self.opening_marks_nanos:
                raise ValueError("opening inventory requires a reference mark")
        for mark in self.opening_marks_nanos.values():
            _integer(mark, "opening mark", 1)
        if self.initial_cash_nanos + sum(shares * self.opening_marks_nanos.get(sym, 0)
                                         for sym, shares in self.opening_positions.items()) <= 0:
            raise ValueError("opening equity must be positive")


class ExecutionRuntime:
    """Process chronological input events, committing each batch before returning commands."""

    def __init__(self, path: str | Path, config: ExecutionConfig):
        self.config = config
        self.open_ns, self.close_ns = _bounds(dt.date.fromisoformat(config.day))
        self.cutoff_ns = self.close_ns - config.flatten_seconds * NS_PER_SECOND
        if self.cutoff_ns <= self.open_ns:
            raise ValueError("flatten_seconds must fit the regular session")
        path = Path(path).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = path.with_name(path.name + ".writer.lock").open("a")
        try:
            fcntl.flock(self.lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.lock.close()
            raise ValueError("an execution runtime already owns this journal") from exc
        try:
            self.db = sqlite3.connect(path)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS runtime (id INTEGER PRIMARY KEY, config TEXT NOT NULL, state TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, payload TEXT NOT NULL, reply TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS executions (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
            """)
            with self.db:
                row = self.db.execute("SELECT config, state FROM runtime WHERE id=1").fetchone()
                config_json = _json(asdict(config))
                if row is None:
                    namespace = hashlib.sha256(f"{path}|{config.day}|{config.mode}".encode()).hexdigest()[:12]
                    state = dict(namespace=namespace, now=0, next_order=1, cash=config.initial_cash_nanos,
                                 peak=config.initial_cash_nanos, positions=dict.fromkeys(SYMBOLS, 0),
                                 quotes=dict.fromkeys(SYMBOLS), marks=dict.fromkeys(SYMBOLS),
                                 phase=dict.fromkeys(SYMBOLS, "unknown"), quote_sequences=dict.fromkeys(SYMBOLS),
                                 active=dict.fromkeys(SYMBOLS), targets=dict.fromkeys(SYMBOLS),
                                 last_attempt=dict.fromkeys(SYMBOLS), sent_times=[], revision=0, strategy=None,
                                 stopped=None, connected=config.mode == "paper", gateway_id=None,
                                 reconciled=config.mode == "paper")
                    state["positions"].update(config.opening_positions)
                    state["marks"].update(config.opening_marks_nanos)
                    state["peak"] = self._equity(state)
                    self.db.execute("INSERT INTO runtime VALUES (1, ?, ?)", (config_json, _json(state)))
                elif row[0] != config_json:
                    raise ValueError("journal execution config differs from the requested config")
                elif config.mode == "bridge":
                    state = json.loads(row[1])
                    state.update(connected=False, gateway_id=None, reconciled=False,
                                 targets=dict.fromkeys(SYMBOLS), quotes=dict.fromkeys(SYMBOLS),
                                 phase=dict.fromkeys(SYMBOLS, "unknown"), quote_sequences=dict.fromkeys(SYMBOLS))
                    self._save(state)
        except BaseException:
            if hasattr(self, "db"):
                self.db.close()
            self.lock.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()
        self.lock.close()

    def _save(self, state):
        self.db.execute("UPDATE runtime SET state=? WHERE id=1", (_json(state),))

    def _state(self):
        return json.loads(self.db.execute("SELECT state FROM runtime WHERE id=1").fetchone()[0])

    def _order(self, order_id):
        row = self.db.execute("SELECT body FROM orders WHERE id=?", (order_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def _put(self, order):
        self.db.execute("INSERT OR REPLACE INTO orders VALUES (?,?)", (order["id"], _json(order)))

    def _active(self, state):
        return [self._order(oid) for oid in state["active"].values() if oid is not None]

    def _equity(self, state):
        return state["cash"] + sum(state["positions"][s] * (state["marks"][s] or 0) for s in SYMBOLS)

    def _snapshot(self, state):
        return dict(mode=self.config.mode, now_ns=state["now"], revision=state["revision"],
                    strategy=state["strategy"], stopped=state["stopped"], cash_nanos=state["cash"],
                    equity_nanos=self._equity(state), positions=state["positions"].copy(),
                    gateway_connected=state["connected"], gateway_id=state["gateway_id"], reconciled=state["reconciled"],
                    phases=state["phase"].copy(), active_orders=self._active(state))

    def snapshot(self):
        return self._snapshot(self._state())

    def apply(self, event):
        return self.apply_batch([event])[0]

    def apply_batch(self, events):
        replies = []
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            state = self._state()
            for event in events:
                event_id = _identifier(event["id"], "event id")
                stored = self.db.execute("SELECT payload, reply FROM events WHERE id=?", (event_id,)).fetchone()
                payload = _json(event)
                if stored is not None:
                    if stored[0] != payload:
                        raise ValueError(f"event ID {event_id!r} was reused with different data")
                    reply = json.loads(stored[1])
                    reply["replayed"] = True
                    reply["commands"] = []  # never redispatch a command on an event retry
                    replies.append(reply)
                    continue
                now = _integer(event["receive_ns"], "receive_ns")
                if now < state["now"]:
                    raise ValueError("event receive time moved backwards")
                actions = []
                if self.config.mode == "paper":
                    self._advance_paper(state, now - 1, actions)
                state["now"] = now
                kind = event["kind"]
                commands = self._dispatch(state, kind, event, actions)
                self._policy(state, now, actions)
                if self.config.mode == "paper":
                    self._advance_paper(state, now, actions)
                    self._risk(state, actions)
                reply = dict(id=event_id, actions=actions, commands=commands, state=self._snapshot(state))
                self.db.execute("INSERT INTO events VALUES (?,?,?)", (event_id, payload, _json(reply)))
                replies.append(reply)
            self._save(state)
        return replies

    def _dispatch(self, state, kind, event, actions):
        now = state["now"]
        if kind == "activate":
            revision = _integer(event["revision"], "strategy revision", 1)
            if revision <= state["revision"]:
                raise ValueError("strategy revision must increase")
            state.update(revision=revision, strategy=_identifier(event["strategy"], "strategy"),
                         targets=dict.fromkeys(SYMBOLS))
        elif kind == "target":
            sym = self._symbol(event)
            if _integer(event["revision"], "target revision", 1) != state["revision"]:
                raise ValueError("target does not belong to the active strategy revision")
            shares = event["shares"]
            if type(shares) is not int or abs(shares) > self.config.max_position_shares:
                raise ValueError("target exceeds the integer position limit")
            style = event.get("style", "ioc")
            if style not in {"ioc", "post_only"}:
                raise ValueError("style must be ioc or post_only")
            limit = event.get("limit_nanos")
            if limit is not None:
                _integer(limit, "limit_nanos", 1)
            expires = event.get("valid_until_ns")
            if expires is not None:
                _integer(expires, "valid_until_ns", now + 1)
            target = dict(shares=shares, style=style, limit_nanos=limit, revision=state["revision"],
                          valid_until_ns=expires)
            if target != state["targets"][sym]:
                state["targets"][sym] = target
                state["last_attempt"][sym] = None
        elif kind == "cancel_target":
            sym = self._symbol(event)
            if _integer(event["revision"], "target revision", 1) != state["revision"]:
                raise ValueError("cancel target does not belong to the active strategy revision")
            state["targets"][sym] = None
            state["last_attempt"][sym] = None
        elif kind == "quote":
            self._quote(state, event, actions)
        elif kind == "phase":
            sym = self._symbol(event)
            if event["phase"] not in PHASES:
                raise ValueError("unknown market phase")
            previous = state["phase"][sym]
            state["phase"][sym] = event["phase"]
            if event["phase"] != "trading" or previous != "trading":
                state["quotes"][sym] = None
        elif kind == "feed_gap":
            sym = self._symbol(event)
            state["phase"][sym], state["quotes"][sym], state["quote_sequences"][sym] = "unknown", None, None
        elif kind == "trade":
            self._symbol(event)
            _integer(event["price_nanos"], "price_nanos", 1)
            _integer(event["shares"], "trade shares", 1)
            if event["aggressor"] not in {"buy", "sell", "unknown"}:
                raise ValueError("invalid aggressor")
            if self.config.mode == "paper":
                self._paper_trade(state, event, actions)
        elif kind == "kill":
            state["stopped"] = state["stopped"] or _identifier(event["reason"], "kill reason")
        elif kind == "tick":
            pass
        elif self.config.mode == "bridge":
            if kind == "gateway":
                if type(event["connected"]) is not bool:
                    raise ValueError("connected must be a boolean")
                state.update(connected=event["connected"], reconciled=False,
                             gateway_id=event["id"] if event["connected"] else None)
                if not event["connected"]:
                    state.update(targets=dict.fromkeys(SYMBOLS), quotes=dict.fromkeys(SYMBOLS),
                                 phase=dict.fromkeys(SYMBOLS, "unknown"), quote_sequences=dict.fromkeys(SYMBOLS))
            elif kind == "reconcile":
                self._reconcile(state, event, actions)
            elif kind in {"fill", "order_status", "cancel_rejected"}:
                self._broker(state, event, actions)
            elif kind == "poll":
                # Apply staleness and risk before releasing any durable command.
                self._policy(state, now, actions)
                return self._poll(state)
            else:
                raise ValueError(f"unsupported bridge event {kind!r}")
        else:
            raise ValueError(f"unsupported paper event {kind!r}")
        return []

    @staticmethod
    def _symbol(event):
        sym = event["symbol"]
        if sym not in SYMBOLS:
            raise ValueError("execution runtime supports QQQ and SPY")
        return sym

    def _quote(self, state, event, actions):
        sym = self._symbol(event)
        bid, ask = [_integer(event[side + "_nanos"], side, 1) for side in ("bid", "ask")]
        sizes = [_integer(event[side + "_shares"], side + " shares", 1) for side in ("bid", "ask")]
        sequence = event.get("sequence")
        previous = state["quote_sequences"][sym]
        if sequence is not None:
            _integer(sequence, "quote sequence", 1)
            if previous is not None and sequence != previous + 1:
                state["phase"][sym] = "unknown"
                state["quotes"][sym] = None
                state["quote_sequences"][sym] = None
                return
            state["quote_sequences"][sym] = sequence
        if bid > ask:
            state["quotes"][sym] = None
            return
        old = state["quotes"][sym]
        if (self.config.mode == "bridge" and old is not None and state["active"][sym] is not None
                and state["now"] - old["ns"] > self.config.max_quote_age_ns + 1):
            self._cancel(state, self._order(state["active"][sym]), state["now"], actions)
        used = [min(old["used"][i], sizes[i]) if old is not None and old["price"][i] == price else 0
                for i, price in enumerate((bid, ask))]
        state["quotes"][sym] = dict(ns=state["now"], id=event["id"], price=[bid, ask], size=sizes, used=used)
        if state["phase"][sym] == "trading":
            state["marks"][sym] = (bid + ask) // 2

    def _fresh(self, state, sym, now):
        quote = state["quotes"][sym]
        return (self.open_ns <= now < self.close_ns and state["phase"][sym] == "trading"
                and quote is not None and 0 <= now - quote["ns"] <= self.config.max_quote_age_ns)

    def _risk(self, state, actions):
        equity = self._equity(state)
        state["peak"] = max(state["peak"], equity)
        if (state["peak"] - equity) * 10_000 >= state["peak"] * self.config.drawdown_bps:
            if state["stopped"] is None:
                state["stopped"] = "drawdown"
                actions.append(dict(kind="risk_stop", reason="drawdown", equity_nanos=equity))

    def _wanted(self, state, sym, now):
        if now >= self.cutoff_ns:
            return dict(shares=0, style="ioc", revision=state["revision"], limit_nanos=None)
        target = state["targets"][sym]
        if target and target["valid_until_ns"] is not None and now >= target["valid_until_ns"]:
            return None
        return target

    def _policy(self, state, now, actions):
        self._risk(state, actions)
        ready = state["connected"] and state["reconciled"] and state["stopped"] is None
        for sym in SYMBOLS:
            wanted = self._wanted(state, sym, now)
            fresh = self._fresh(state, sym, now)
            oid = state["active"][sym]
            if oid:
                order = self._order(oid)
                capacity_changed = (self.config.mode == "bridge" and not order["dispatched"]
                                    and self._capacity(state, sym, order["side"], order["limit_nanos"]) < order["qty"])
                if not ready or not fresh or order["target"] != wanted or capacity_changed:
                    self._cancel(state, order, now, actions)
            elif ready and fresh and wanted and wanted["shares"] != state["positions"][sym]:
                self._submit(state, sym, wanted, now, actions)

    def _submit(self, state, sym, target, now, actions):
        quote = state["quotes"][sym]
        attempt = [quote["id"], target]
        if state["last_attempt"][sym] == attempt:
            return
        state["sent_times"] = [t for t in state["sent_times"] if t > now - NS_PER_SECOND]
        if len(state["sent_times"]) >= self.config.max_orders_per_second:
            return
        delta = target["shares"] - state["positions"][sym]
        side = 1 if delta > 0 else -1
        level = int((side > 0) == (target["style"] == "ioc"))
        limit = target["limit_nanos"] or quote["price"][level]
        qty = min(abs(delta), self._capacity(state, sym, side, limit))
        if not qty:
            return
        ident = f'{state["namespace"]}-{state["next_order"]}'
        state["next_order"] += 1
        state["active"][sym] = ident
        state["last_attempt"][sym] = attempt
        state["sent_times"].append(now)
        order = dict(id=ident, symbol=sym, target=target, side=side, qty=qty, filled=0,
                     limit_nanos=limit, style=target["style"], state="queued", decision_ns=now,
                     arrival_due=now + self.config.tx_latency_ns, arrived_ns=None, dispatched=False,
                     cancel_due=None, cancel_dispatched=False, final_filled=None, ahead=0)
        self._put(order)
        actions.append(dict(kind="intent", order_id=ident, symbol=sym, shares=side * qty))

    def _capacity(self, state, sym, side, price):
        peer_gross = 0
        reserved_cash = 0
        for peer in SYMBOLS:
            if peer == sym:
                continue
            position = state["positions"][peer]
            oid = state["active"][peer]
            order = self._order(oid) if oid else None
            after = position
            reference = state["marks"][peer] or 0
            if order:
                remaining = order["qty"] - order["filled"]
                if order["final_filled"] is not None:
                    remaining = order["final_filled"] - order["filled"]
                after += order["side"] * remaining
                reference = max(reference, order["limit_nanos"])
                if order["side"] > 0:
                    reserved_cash += remaining * self._buy_cost(order["limit_nanos"])
            peer_gross += max(abs(position), abs(after)) * reference
        # A sell limit can be executed at a higher price. The latest midpoint
        # also contributes to the mark-based exposure cap at submission.
        mark = max(price, state["marks"][sym] or 0)
        cap = min(self.config.max_position_shares,
                  max(0, self.config.max_gross_nanos - peer_gross) // mark)
        shares = state["positions"][sym]
        qty = cap - side * shares
        if side > 0:
            affordable = max(0, state["cash"] - reserved_cash) // self._buy_cost(price)
            qty = min(qty, max(affordable, -shares))
        return max(0, qty)

    def _buy_cost(self, price):
        return price + (price * self.config.fee_ppm + 999_999) // 1_000_000

    def _cancel(self, state, order, now, actions):
        if order["final_filled"] is not None or order["cancel_due"] is not None:
            return
        if self.config.mode == "bridge" and not order["dispatched"]:
            self._terminal(state, order, "void", order["filled"], actions)
            return
        order["cancel_due"] = now + self.config.cancel_latency_ns
        self._put(order)
        actions.append(dict(kind="cancel_requested", order_id=order["id"]))

    def _terminal(self, state, order, status, filled, actions):
        order.update(state=status, final_filled=filled)
        self._release(state, order)
        self._put(order)
        actions.append(dict(kind="terminal", order_id=order["id"], status=status, filled=filled))

    @staticmethod
    def _release(state, order):
        if order["final_filled"] == order["filled"] and state["active"][order["symbol"]] == order["id"]:
            state["active"][order["symbol"]] = None

    def _record_fill(self, state, order, qty, price, fee, now, actions):
        order["filled"] += qty
        state["positions"][order["symbol"]] += order["side"] * qty
        state["cash"] -= order["side"] * qty * price + fee
        self._release(state, order)
        self._put(order)
        actions.append(dict(kind="fill", order_id=order["id"], symbol=order["symbol"],
                            shares=order["side"] * qty, price_nanos=price, fee_nanos=fee, fill_ns=now))

    def _paper_fill(self, state, order, qty, price, now, actions):
        if qty:
            fee = qty * price * self.config.fee_ppm // 1_000_000
            self._record_fill(state, order, qty, price, fee, now, actions)

    def _advance_paper(self, state, until, actions):
        while True:
            due = []
            for order in self._active(state):
                cancel = order["cancel_due"]
                deadline = self._paper_cancel_trigger(state, order)
                if cancel is not None:
                    due.append((cancel, 0, order["id"], order))
                elif deadline is not None:
                    due.append((deadline, 1, order["id"], order))
                if order["arrived_ns"] is None:
                    due.append((order["arrival_due"], 2, order["id"], order))
            if not due or min(due)[0] > until:
                return
            time, priority, _, order = min(due)
            if priority == 0:
                self._terminal(state, order, "cancelled", order["filled"], actions)
            elif priority == 1:
                self._cancel(state, order, time, actions)
            elif ((deadline := self._entry_deadline(order)) is not None and time >= deadline
                  or not self._fresh(state, order["symbol"], time)):
                self._terminal(state, order, "rejected", 0, actions)
            else:
                self._paper_arrive(state, order, time, actions)
                self._risk(state, actions)
                if state["stopped"] is not None:
                    for remaining in self._active(state):
                        self._cancel(state, remaining, time, actions)

    def _entry_deadline(self, order):
        if order["decision_ns"] >= self.cutoff_ns:
            return None
        expires = order["target"].get("valid_until_ns")
        return self.cutoff_ns if expires is None else min(expires, self.cutoff_ns)

    def _paper_cancel_trigger(self, state, order):
        quote = state["quotes"][order["symbol"]]
        deadline = self._entry_deadline(order)
        if quote is None:
            return deadline
        stale = quote["ns"] + self.config.max_quote_age_ns + 1
        return stale if deadline is None else min(stale, deadline)

    def _paper_arrive(self, state, order, time, actions):
        sym, side, limit = order["symbol"], order["side"], order["limit_nanos"]
        quote = state["quotes"][sym]
        opposite, own = int(side > 0), int(side < 0)
        would_cross = side * (limit - quote["price"][opposite]) >= 0
        qty = min(order["qty"], self._capacity(state, sym, side, limit))
        if order["style"] == "ioc":
            fillable = max(0, quote["size"][opposite] - quote["used"][opposite]) if would_cross else 0
            filled = min(qty, fillable)
            self._paper_fill(state, order, filled, quote["price"][opposite], time, actions)
            quote["used"][opposite] += filled
            self._terminal(state, order, "filled" if filled == order["qty"] else "ioc_expired", filled, actions)
        elif would_cross or side * (limit - quote["price"][own]) < 0 or not qty:
            self._terminal(state, order, "rejected", 0, actions)
        else:
            order.update(arrived_ns=time, state="working",
                         ahead=quote["size"][own] if limit == quote["price"][own] else 0)
            self._put(order)
            actions.append(dict(kind="accepted", order_id=order["id"], queue_ahead=order["ahead"]))

    def _paper_trade(self, state, event, actions):
        sym, now = event["symbol"], state["now"]
        oid = state["active"][sym]
        order = self._order(oid) if oid else None
        if (not order or order["state"] != "working" or order["arrived_ns"] >= now
                or not self._fresh(state, sym, now)):
            return
        cancel = order["cancel_due"]
        if cancel is None and (deadline := self._paper_cancel_trigger(state, order)) is not None:
            cancel = deadline + self.config.cancel_latency_ns
        if cancel is not None and cancel <= now:
            return
        opposite = "sell" if order["side"] > 0 else "buy"
        if event["price_nanos"] != order["limit_nanos"] or event["aggressor"] != opposite:
            return
        shares = event["shares"]
        qty = min(max(0, shares - order["ahead"]), order["qty"] - order["filled"],
                  self._capacity(state, sym, order["side"], order["limit_nanos"]))
        order["ahead"] = max(0, order["ahead"] - shares)
        self._put(order)
        self._paper_fill(state, order, qty, order["limit_nanos"], now, actions)
        if order["filled"] == order["qty"]:
            self._terminal(state, order, "filled", order["filled"], actions)

    def _poll(self, state):
        commands = []
        if not state["connected"]:
            return commands
        for order in self._active(state):
            if order["final_filled"] is not None:
                continue
            if order["cancel_due"] is not None and order["dispatched"] and not order["cancel_dispatched"]:
                commands.append(dict(id=order["id"] + ":cancel", kind="cancel", order_id=order["id"]))
                order["cancel_dispatched"] = True
                self._put(order)
            elif state["reconciled"] and not order["dispatched"] and order["cancel_due"] is None:
                quote = state["quotes"][order["symbol"]]
                deadline = min(self.close_ns, quote["ns"] + self.config.max_quote_age_ns + 1,
                               self._entry_deadline(order) or self.close_ns)
                commands.append(dict(id=order["id"] + ":submit", kind="submit",
                                     order_id=order["id"], symbol=order["symbol"], side=order["side"],
                                     shares=order["qty"], limit_nanos=order["limit_nanos"], style=order["style"],
                                     send_before_ns=deadline))
                order["dispatched"] = True
                order["state"] = "sent"
                self._put(order)
        return commands

    def _reconcile(self, state, event, actions):
        positions = event["positions"]
        if (not isinstance(positions, dict) or set(positions) != set(SYMBOLS)
                or any(type(qty) is not int for qty in positions.values())):
            raise ValueError("reconciliation must provide integer QQQ and SPY positions")
        open_orders = event["open_orders"]
        absent = event.get("not_accepted", [])
        if (not isinstance(open_orders, dict) or any(type(qty) is not int or qty < 0 for qty in open_orders.values())
                or not isinstance(absent, list) or any(not isinstance(oid, str) for oid in absent)
                or len(set(absent)) != len(absent) or type(event["cash_nanos"]) is not int):
            raise ValueError("invalid reconciliation snapshot")
        active = self._active(state)
        unresolved = {o["id"]: o for o in active if o["dispatched"] and o["final_filled"] is None}
        verified_absent = all(oid in unresolved and unresolved[oid]["state"] == "sent"
                              and unresolved[oid]["filled"] == 0 for oid in absent)
        expected = {oid: order["qty"] - order["filled"] for oid, order in unresolved.items() if oid not in absent}
        missing_fills = any(o["final_filled"] is not None and o["final_filled"] != o["filled"] for o in active)
        recovering = not state["reconciled"]
        state["reconciled"] = (state["connected"] and event["gateway_id"] == state["gateway_id"]
                               and not missing_fills and verified_absent
                               and positions == state["positions"] and event["cash_nanos"] == state["cash"]
                               and open_orders == expected)
        if state["reconciled"]:
            for oid in absent:
                self._terminal(state, unresolved[oid], "void", 0, actions)
            for oid in expected:
                order = unresolved[oid]
                if order["state"] == "sent" or (recovering and order["cancel_dispatched"]):
                    order["state"] = "working"
                    if recovering:
                        order["cancel_dispatched"] = False
                    self._put(order)
        actions.append(dict(kind="reconciled" if state["reconciled"] else "reconciliation_required"))

    def _broker(self, state, event, actions):
        order = self._order(event["order_id"])
        if order is None or not order["dispatched"]:
            self._mismatch(state, actions, "unrecognized_order")
            return
        if event["kind"] == "fill":
            self._broker_fill(state, order, event, actions)
            return
        if event["kind"] == "cancel_rejected":
            if order["final_filled"] is None:
                self._mismatch(state, actions, "cancel_not_confirmed")
            return
        status = event["status"]
        if status == "accepted":
            if order["final_filled"] is None:
                order["state"] = "working"
                self._put(order)
            elif order["state"] == "void":
                self._mismatch(state, actions, "acceptance_after_verified_absence")
            return
        if status not in {"filled", "cancelled", "rejected", "expired"}:
            raise ValueError("unsupported terminal order status")
        final = _integer(event["cumulative_filled"], "cumulative_filled")
        if (not order["filled"] <= final <= order["qty"]
                or (order["final_filled"] is not None and
                    (final != order["final_filled"] or status != order["state"]))
                or (status == "filled" and final != order["qty"])
                or (status == "rejected" and final)):
            self._mismatch(state, actions, "terminal_quantity_conflict")
            return
        self._terminal(state, order, status, final, actions)

    def _broker_fill(self, state, order, event, actions):
        identifier = _identifier(event["execution_id"], "execution ID")
        qty = _integer(event["shares"], "filled shares", 1)
        price = _integer(event["price_nanos"], "price_nanos", 1)
        fee = event["fee_nanos"]
        if type(fee) is not int:
            raise ValueError("fee_nanos must be an integer (negative for rebate)")
        fill_time = _integer(event.get("venue_ns", state["now"]), "venue_ns")
        payload = _json([order["id"], qty, price, fee, event.get("venue_ns")])
        prior = self.db.execute("SELECT payload FROM executions WHERE id=?", (identifier,)).fetchone()
        if prior:
            if prior[0] != payload:
                self._mismatch(state, actions, "execution_id_conflict")
            return
        cap = order["qty"] if order["final_filled"] is None else order["final_filled"]
        if order["filled"] + qty > cap:
            self._mismatch(state, actions, "execution_quantity_conflict")
            return
        self.db.execute("INSERT INTO executions VALUES (?,?)", (identifier, payload))
        self._record_fill(state, order, qty, price, fee, fill_time, actions)
        if order["filled"] == order["qty"] and order["final_filled"] is None:
            self._terminal(state, order, "filled", order["qty"], actions)
        if order["side"] * (price - order["limit_nanos"]) > 0:
            self._mismatch(state, actions, "execution_outside_limit")

    @staticmethod
    def _mismatch(state, actions, reason):
        state["reconciled"] = False
        actions.append(dict(kind="reconciliation_required", reason=reason))
