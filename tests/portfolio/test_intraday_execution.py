import datetime as dt
import json

import pytest

from assay.cli import main
from assay.data.intraday import _bounds, NS_PER_SECOND
from assay.data.mbo import PRICE_SCALE
from assay.intraday_execution import ExecutionConfig, ExecutionRuntime

DAY = "2026-05-20"
OPEN, CLOSE = _bounds(dt.date.fromisoformat(DAY))
BASE = OPEN + NS_PER_SECOND
MS = 1_000_000
PX = PRICE_SCALE


def event(event_id, offset, kind, **kwargs):
    return dict(id=event_id, receive_ns=BASE + offset * MS, kind=kind, **kwargs)


def activate(offset=0, revision=1):
    return event(f"activate-{revision}", offset, "activate", strategy="test-agent", revision=revision)


def phase(offset=0, value="trading", symbol="QQQ"):
    return event(f"phase-{offset}-{symbol}", offset, "phase", symbol=symbol, phase=value)


def quote(offset, symbol="QQQ", bid=100, ask=102, bid_size=5, ask_size=6, **kwargs):
    return event(f"quote-{offset}-{symbol}", offset, "quote", symbol=symbol,
                 bid_nanos=bid * PX, ask_nanos=ask * PX,
                 bid_shares=bid_size, ask_shares=ask_size, **kwargs)


def target(offset, shares, style="ioc", revision=1, symbol="QQQ"):
    return event(f"target-{offset}-{symbol}", offset, "target", revision=revision, symbol=symbol,
                 shares=shares, style=style)


def trade(offset, shares, price=100):
    return event(f"trade-{offset}", offset, "trade", symbol="QQQ", price_nanos=price * PX,
                 shares=shares, aggressor="sell")


def tick(offset):
    return event(f"tick-{offset}", offset, "tick")


def test_paper_staged_partial_ioc_and_restart(tmp_path):
    db = tmp_path / "orders.db"
    config = ExecutionConfig(DAY)
    with ExecutionRuntime(db, config) as engine:
        engine.apply_batch([activate(), phase(), quote(1), target(2, 10)])
        assert engine.apply(tick(21))["state"]["positions"]["QQQ"] == 0
        first = engine.apply(tick(22))
        assert first["state"]["positions"]["QQQ"] == 6
    with ExecutionRuntime(db, config) as engine:
        assert engine.apply(tick(22))["replayed"]
        assert engine.snapshot()["positions"]["QQQ"] == 6
        engine.apply(quote(23, ask_size=10))
        second = engine.apply(tick(43))
        assert second["state"]["positions"]["QQQ"] == 10
        assert second["state"]["cash_nanos"] == config.initial_cash_nanos - 10 * 102 * PX * 10001 // 10000
        with pytest.raises(ValueError, match="reused"):
            engine.apply(dict(tick(22), other=1))


def test_passive_partial_cancel_race_and_exact_time_priority(tmp_path):
    config = ExecutionConfig(DAY)
    with ExecutionRuntime(tmp_path / "orders.db", config) as engine:
        engine.apply_batch([activate(), phase(), quote(1), target(2, 10, "post_only")])
        # A trade at the arrival timestamp precedes the new passive position.
        b = engine.apply(trade(22, 99))
        assert b["state"]["positions"]["QQQ"] == 0
        assert b["state"]["active_orders"][0]["ahead"] == 5
        assert engine.apply(trade(30, 7))["state"]["positions"]["QQQ"] == 2
        engine.apply(event("cancel", 35, "cancel_target", symbol="QQQ", revision=1))
        assert engine.apply(trade(50, 2))["state"]["positions"]["QQQ"] == 4
        r = engine.apply(trade(135, 10))
        assert r["state"]["positions"]["QQQ"] == 4
        assert r["state"]["active_orders"] == []
        assert r["actions"][0]["status"] == "cancelled"


def test_halt_fresh_quote_sequence_and_revision_barriers(tmp_path):
    with ExecutionRuntime(tmp_path / "state.db", ExecutionConfig(DAY)) as engine:
        engine.apply_batch([activate(), phase(), quote(1, sequence=1), target(2, 10, "post_only")])
        engine.apply(tick(22))
        engine.apply(phase(23, "halted"))
        engine.apply(quote(24, sequence=2))
        assert engine.apply(trade(25, 100))["state"]["positions"]["QQQ"] == 0
        engine.apply(tick(123))
        engine.apply(phase(125))
        assert engine.apply(tick(126))["state"]["active_orders"] == []
        # A discontinuity requires another phase/snapshot.
        r = engine.apply(quote(127, sequence=4))
        assert r["state"]["phases"]["QQQ"] == "unknown"
        engine.apply(activate(128, revision=2))
        with pytest.raises(ValueError, match="active strategy"):
            engine.apply(target(129, 10))
        engine.apply(phase(130))
        engine.apply(quote(131, sequence=10))
        r = engine.apply(target(132, 5, revision=2))
        assert r["state"]["active_orders"][0]["qty"] == 5


def gateway(offset, connected=True):
    return event(f"gateway-{offset}", offset, "gateway", connected=connected)


def reconcile(offset, cash, positions=None, orders=None, *, epoch=3, **kwargs):
    return event(f"reconcile-{offset}", offset, "reconcile", cash_nanos=cash,
                 positions=positions or {"QQQ": 0, "SPY": 0}, open_orders=orders or {},
                 gateway_id=f"gateway-{epoch}", **kwargs)


def poll(offset):
    return event(f"poll-{offset}", offset, "poll")


def test_bridge_terminal_before_fills_and_reconnect_reconciliation(tmp_path):
    config = ExecutionConfig(DAY, mode="bridge")
    db = tmp_path / "orders.db"
    with ExecutionRuntime(db, config) as engine:
        engine.apply_batch([activate(), phase(), quote(1), target(2, 10), gateway(3)])
        assert not engine.apply(poll(4))["commands"]
        engine.apply(reconcile(5, config.initial_cash_nanos))
        submit, = engine.apply(poll(6))["commands"]
        oid = submit["order_id"]
        duplicate = engine.apply(poll(6))
        assert duplicate["replayed"] and not duplicate["commands"]
        assert not engine.apply(poll(7))["commands"]
        engine.apply(event("cancel-target", 8, "cancel_target", symbol="QQQ", revision=1))
        assert engine.apply(poll(9))["commands"][0]["order_id"] == oid
        late = engine.apply(event("cancel-receipt", 10, "order_status", order_id=oid, status="cancelled",
                                  cumulative_filled=3))
        assert late["state"]["active_orders"][0]["final_filled"] == 3
        assert late["state"]["positions"]["QQQ"] == 0
    with ExecutionRuntime(db, config) as engine:
        assert not engine.snapshot()["reconciled"]
        engine.apply(gateway(11))
        assert not engine.apply(reconcile(12, config.initial_cash_nanos, epoch=11))["state"]["reconciled"]
        fill = event("fill", 13, "fill", order_id=oid, execution_id="exec-1", shares=3, price_nanos=101 * PX,
                     fee_nanos=123, venue_ns=BASE + 5 * MS)
        receipt = engine.apply(fill)
        assert receipt["state"]["positions"]["QQQ"] == 3
        assert not receipt["state"]["active_orders"]
        repeated = engine.apply(dict(fill, id="fill-duplicate", receive_ns=BASE + 14 * MS))
        assert repeated["state"]["positions"]["QQQ"] == 3
        assert engine.apply(reconcile(15, receipt["state"]["cash_nanos"],
                                      {"QQQ": 3, "SPY": 0}, epoch=11))["state"]["reconciled"]


@pytest.mark.parametrize("lost", ["submit", "cancel"])
def test_bridge_lost_response_recovered_by_authoritative_snapshot(tmp_path, lost):
    config = ExecutionConfig(DAY, mode="bridge")
    db = tmp_path / "orders.db"
    with ExecutionRuntime(db, config) as engine:
        engine.apply_batch([activate(), phase(), quote(1), target(2, 10), gateway(3),
                            reconcile(4, config.initial_cash_nanos)])
        oid = engine.apply(poll(5))["commands"][0]["order_id"]
        if lost == "cancel":
            engine.apply(event("accepted", 6, "order_status", order_id=oid, status="accepted"))
            engine.apply(event("cancel-target", 7, "cancel_target", symbol="QQQ", revision=1))
            first, = engine.apply(poll(8))["commands"]
    with ExecutionRuntime(db, config) as engine:
        engine.apply(gateway(9))
        assert not engine.apply(reconcile(10, config.initial_cash_nanos))["state"]["reconciled"]
        if lost == "cancel":
            assert engine.apply(reconcile(11, config.initial_cash_nanos, orders={oid: 10},
                                          epoch=9))["state"]["reconciled"]
            assert engine.apply(poll(12))["commands"] == [first]
            assert not engine.apply(poll(13))["commands"]
            engine.apply(event("cancel-rejected", 14, "cancel_rejected", order_id=oid))
            engine.apply(reconcile(15, config.initial_cash_nanos, orders={oid: 10}, epoch=9))
            assert engine.apply(poll(16))["commands"] == [first]
        else:
            assert not engine.apply(reconcile(11, config.initial_cash_nanos, epoch=9))["state"]["reconciled"]
            result = engine.apply(reconcile(12, config.initial_cash_nanos, epoch=9, not_accepted=[oid]))
            assert result["state"]["reconciled"] and not result["state"]["active_orders"]
            assert not engine.apply(poll(13))["commands"]
            conflict = engine.apply(event("late-accepted", 14, "order_status", order_id=oid, status="accepted"))
            assert not conflict["state"]["reconciled"]


def test_bridge_reconcile_cannot_erase_an_order_previously_seen_open(tmp_path):
    config = ExecutionConfig(DAY, mode="bridge")
    with ExecutionRuntime(tmp_path / "orders.db", config) as engine:
        engine.apply_batch([activate(), phase(), quote(1), target(2, 10), gateway(3),
                            reconcile(4, config.initial_cash_nanos)])
        oid = engine.apply(poll(5))["commands"][0]["order_id"]
        observed = engine.apply(reconcile(6, config.initial_cash_nanos, orders={oid: 10}))
        assert observed["state"]["active_orders"][0]["state"] == "working"
        conflict = engine.apply(reconcile(7, config.initial_cash_nanos, not_accepted=[oid]))
        assert not conflict["state"]["reconciled"] and conflict["state"]["active_orders"]


def test_bridge_full_fill_without_terminal_update_and_carry_in(tmp_path):
    config = ExecutionConfig(DAY, mode="bridge", opening_positions={"QQQ": -5}, opening_marks_nanos={"QQQ": 101 * PX})
    with ExecutionRuntime(tmp_path / "orders.db", config) as engine:
        assert engine.snapshot()["positions"] == {"QQQ": -5, "SPY": 0}
        assert engine.snapshot()["equity_nanos"] == config.initial_cash_nanos - 505 * PX
        engine.apply_batch([activate(), phase(), quote(1), target(2, 0), gateway(3),
                            reconcile(4, config.initial_cash_nanos, {"QQQ": -5, "SPY": 0})])
        oid = engine.apply(poll(5))["commands"][0]["order_id"]
        result = engine.apply(event("fully-filled", 6, "fill", order_id=oid, execution_id="fill-all", shares=5,
                                    price_nanos=102 * PX, fee_nanos=0))
        assert result["state"]["positions"]["QQQ"] == 0 and not result["state"]["active_orders"]
        assert engine.apply(reconcile(7, result["state"]["cash_nanos"]))["state"]["reconciled"]


def test_cash_across_symbols_and_drawdown_fence(tmp_path):
    cfg = ExecutionConfig(DAY, initial_cash_nanos=1000 * PX, max_gross_nanos=1000 * PX,
                          tx_latency_ns=0, drawdown_bps=100)
    with ExecutionRuntime(tmp_path / "account.db", cfg) as engine:
        engine.apply_batch([activate(), phase(), phase(symbol="SPY"), quote(1), quote(1, symbol="SPY")])
        engine.apply(target(2, 10))
        engine.apply(target(3, 10, symbol="SPY"))
        assert engine.snapshot()["cash_nanos"] >= 0
        r = engine.apply(quote(4, bid=50, ask=52))
        assert r["state"]["stopped"] == "drawdown"
        assert engine.apply(target(5, 10))["state"]["stopped"] == "drawdown"


def test_batch_is_atomic_and_cli_normal_entry(tmp_path, monkeypatch, capsys):
    config = ExecutionConfig(DAY)
    with ExecutionRuntime(tmp_path / "rollback.db", config) as engine:
        with pytest.raises(ValueError, match="active strategy"):
            engine.apply_batch([activate(), target(1, 1, revision=2)])
        assert engine.snapshot()["revision"] == 0
        assert not engine.apply(activate()).get("replayed")
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"day": DAY}))
    from io import StringIO
    monkeypatch.setattr("sys.stdin", StringIO(json.dumps(activate()) + "\n"))
    assert main(["intraday-execute", "--settings", str(path), "--journal", str(tmp_path / "cli.db")]) == 0
    assert json.loads(capsys.readouterr().out)["state"]["strategy"] == "test-agent"


def test_expired_agent_target_requests_cancel_and_does_not_reenter(tmp_path):
    with ExecutionRuntime(tmp_path / "expiry.db", ExecutionConfig(DAY)) as engine:
        limit = dict(target(2, 10, "post_only"), valid_until_ns=BASE + 50 * MS)
        engine.apply_batch([activate(), phase(), quote(1), limit, tick(22)])
        out = engine.apply(tick(50))
        assert out["state"]["active_orders"][0]["cancel_due"] == BASE + 150 * MS
        engine.apply(tick(150))
        assert engine.apply(quote(151))["state"]["active_orders"] == []


def test_paper_deadlines_apply_without_boundary_heartbeat(tmp_path):
    config = ExecutionConfig(DAY)
    with ExecutionRuntime(tmp_path / "deadlines.db", config) as engine:
        expiry = dict(target(2, 10), valid_until_ns=BASE + 10 * MS)
        engine.apply_batch([activate(), phase(), quote(1), expiry])
        rejected = engine.apply(tick(30))
        assert rejected["state"]["positions"]["QQQ"] == 0
        assert [e["kind"] for e in rejected["actions"]] == ["cancel_requested", "terminal"]
        before = (engine.cutoff_ns - BASE) // MS - 15
        engine.apply_batch([quote(before), target(before + 2, 10)])
        assert engine.apply(tick(before + 30))["state"]["positions"]["QQQ"] == 0


def test_paper_risk_stop_precedes_later_scheduled_orders(tmp_path):
    config = ExecutionConfig(DAY, cancel_latency_ns=0, drawdown_bps=1, fee_ppm=100_000)
    with ExecutionRuntime(tmp_path / "risk.db", config) as engine:
        engine.apply_batch([activate(), phase(), phase(symbol="SPY"), quote(1), quote(1, symbol="SPY"),
                            target(2, 10), target(7, 10, symbol="SPY")])
        result = engine.apply(tick(40))
        assert result["state"]["stopped"] == "drawdown"
        assert result["state"]["positions"] == {"QQQ": 6, "SPY": 0}


def test_same_price_quote_only_refills_observed_excess_size(tmp_path):
    with ExecutionRuntime(tmp_path / "sizes.db", ExecutionConfig(DAY, tx_latency_ns=0)) as engine:
        engine.apply_batch([activate(), phase(), quote(1), target(2, 15)])
        assert engine.apply(quote(3))["state"]["positions"]["QQQ"] == 6
        assert engine.apply(quote(4, ask_size=1))["state"]["positions"]["QQQ"] == 6
        assert engine.apply(quote(5))["state"]["positions"]["QQQ"] == 11


def test_stale_paper_quote_clears_queue_before_refresh_without_heartbeat(tmp_path):
    config = ExecutionConfig(DAY, cancel_latency_ns=0, max_quote_age_ns=50 * MS)
    with ExecutionRuntime(tmp_path / "stale.db", config) as engine:
        engine.apply_batch([activate(), phase(), quote(1), target(2, 10, "post_only")])
        refreshed = engine.apply(quote(80))
        assert any(e.get("status") == "cancelled" for e in refreshed["actions"])
        assert engine.apply(trade(81, 15))["state"]["positions"]["QQQ"] == 0


def test_bridge_cli_rejects_bad_agent_events_and_keeps_running(tmp_path, monkeypatch, capsys):
    from io import StringIO

    settings = tmp_path / "bridge.json"
    settings.write_text(json.dumps({"day": DAY, "mode": "bridge"}))
    monkeypatch.setattr("sys.stdin", StringIO("\n".join(map(json.dumps, [activate(), target(1, 5, revision=2), tick(2)]))))
    assert main(["intraday-execute", "--settings", str(settings), "--journal", str(tmp_path / "bridge.db")]) == 0
    first, rejected, final = map(json.loads, capsys.readouterr().out.splitlines())
    assert first["state"]["revision"] == final["state"]["revision"] == 1
    assert "active strategy" in rejected["error"] and not rejected["commands"]
