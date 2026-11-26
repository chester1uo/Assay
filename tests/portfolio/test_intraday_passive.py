import datetime as dt
import json
import shutil

import numpy as np
import polars as pl
import pytest

from assay.data.mbo import MBO_DTYPE, _run_xnas
from assay.data.trading_status import HALTED, QUOTE_ONLY, TRADING, UNKNOWN, _dbn_transitions, read_xnas_status
from assay.intraday import IntradayConfig
from assay.intraday_mbo import MboConfig, MboSession, _ReplayClock, _features, replay_mbo_session
from assay.intraday_passive import PassiveConfig, _organize_evidence, _PassiveReplay, _probe_requests

from tests.portfolio.test_intraday_mbo import CLOSE, DAY, NS, OPEN, _row

pytestmark = pytest.mark.skipif(shutil.which("c++") is None, reason="XNAS replay needs C++17")


def _regular_book():
    return [_row(OPEN - 3, "R", seq=0, flags=8),
            _row(OPEN - 2, "A", "B", 1, 100, 10),
            _row(OPEN - 1, "A", "A", 2, 102, 50)]


def _f(offset, order, shares, seq):
    time = OPEN + offset
    return [_row(time, "F", "B", order, 100, shares, seq=seq),
            _row(time, "C", "B", order, 100, shares, seq=seq)]


def _queue_fixture():
    return (_regular_book()
            + [_row(OPEN + 1_200_000_000, "A", "B", 3, 100, 50, seq=11),
               _row(OPEN + 1_300_000_000, "C", "B", 1, 100, 4, seq=12)]
            + _f(1_400_000_000, 1, 2, 13)
            + [_row(OPEN + 1_500_000_000, "C", "B", 3, 100, 2, seq=14)]
            + _f(1_600_000_000, 3, 1, 15)
            + [_row(OPEN + 1_700_000_000, "C", "B", 1, 100, 4, seq=16)]
            + _f(1_800_000_000, 3, 2, 17)
            + _f(2_200_000_000, 3, 1, 18)
            + _f(2_400_000_000, 3, 1, 19)
            + [_row(OPEN + 4_200_000_000, "A", "B", 4, 100, 50, seq=21),
               _row(OPEN + 4_300_000_000, "C", "B", 3, 100, 43, seq=22)]
            + _f(4_400_000_000, 4, 5, 23))


def _replay(rows, monkeypatch, *, status=None):
    monkeypatch.setattr("assay.intraday_mbo._bounds", lambda _: (OPEN, CLOSE))
    config = IntradayConfig(max_shares=5, latency_ms=100, flatten_seconds=2, cost_bps=1)
    market = MboConfig(depth=2, max_book_age_ms=60_000, receipt_latency_ms=200, horizon_ms=3000)
    maker = PassiveConfig(ttl_ms=1000, cancel_latency_ms=300)
    clock = _ReplayClock.for_session(DAY, config, market)
    tape = np.array(rows + [_row(CLOSE + 1, "N")], dtype=MBO_DTYPE)
    market_data = _run_xnas(np.array_split(tape, len(tape)), clock.query_times(None), OPEN, CLOSE, 2)
    features, labels = _features(market_data, clock, market, OPEN, status)
    session = MboSession(DAY, "QQQ", config, market, features, labels, market_data.trades,
                         market_data.quality, clock, market_data, status)
    requests, indices, prices = _probe_requests(session, maker)
    data = _run_xnas(np.array_split(tape, len(tape)), np.array([], dtype=np.int64), OPEN, CLOSE, 1,
                     queue_requests=requests, max_queue_age_ns=60 * NS)
    evidence = _organize_evidence(indices, prices, data.queue_events)
    runner = _PassiveReplay(session, maker, evidence, True)
    return session, runner.run("1", np.ones(features.height))


def test_fifo_trade_evidence_and_cancel_race(monkeypatch):
    _, report = _replay(_queue_fixture(), monkeypatch)
    first = report["orders"][0]
    assert first["queue_ahead_at_entry"] == 10
    assert first["ahead_cancelled_shares"] == 8
    assert first["ahead_executed_shares"] == 2
    assert first["filled_shares"] == 3 and first["remaining_shares"] == 2
    assert first["cancel_sent_ns"] == OPEN + 2_100_000_000
    assert first["cancel_effective_ns"] == OPEN + 2_400_000_000
    assert first["terminal_receipt_ns"] == OPEN + 2_600_000_000
    assert first["fills_during_cancel_shares"] == 1
    fills = [f for f in report["fills"] if f.get("order_id") == first["order_id"]]
    assert [(f["fill_ns"] - OPEN, f["filled_shares"], f["cancel_in_flight"]) for f in fills] == [
        (1_800_000_000, 2, False), (2_200_000_000, 1, True)]
    assert report["trace"][0]["known_shares"] == 0
    assert report["trace"][1]["known_shares"] == 2
    assert report["trace"][1]["reserved_shares"] == 3
    assert report["flat_at_end"]
    net_cash = 10_000 - sum(fill["filled_shares"] * fill["price"] + fill["fees"] for fill in report["fills"])
    assert report["ending_cash"] == pytest.approx(net_cash)
    json.dumps(report, allow_nan=False)


def test_halt_and_quote_only_cancel_without_fills_then_requeue(monkeypatch, tmp_path):
    file = tmp_path / "scenario.parquet"
    pl.DataFrame({"ts": [OPEN, OPEN + 1_750_000_000, OPEN + 2_250_000_000, OPEN + 3_300_000_000],
                  "state": ["trading", "halted", "quote_only", "trading"],
                  "provenance": ["synthetic_scenario"] * 4}).write_parquet(file)
    monkeypatch.setattr("assay.data.trading_status._session_day_bounds", lambda _: (OPEN, CLOSE))
    status = read_xnas_status(file, DAY, "QQQ", 42)
    session, report = _replay(_queue_fixture(), monkeypatch, status=status)
    first = report["orders"][0]
    assert first["status"] == "status_cancelled" and first["filled_shares"] == 0
    assert first["terminal_ns"] == OPEN + 1_750_000_000
    assert first["venue_trading_state"] == "halted"
    assert session.features["trading_state"].head(4).to_list() == [TRADING, HALTED, QUOTE_ONLY, TRADING]
    assert np.isnan(session.labels["future_mid_return_bps"][0])
    assert not any(OPEN + 1_750_000_000 <= f["fill_ns"] < OPEN + 3_300_000_000
                   for f in report["fills"])
    assert any(f.get("liquidity") == "maker" and f["fill_ns"] == OPEN + 4_400_000_000
               for f in report["fills"])
    active, = replay_mbo_session(session, ["1"])
    assert not any(OPEN + 1_750_000_000 <= f["fill_ns"] < OPEN + 3_300_000_000
                   for f in active["fills"])


def test_post_only_order_rejects_when_limit_would_cross_at_arrival(monkeypatch):
    rows = _regular_book() + [
        _row(OPEN + 1_050_000_000, "C", "B", 1, 100, 10, seq=15, flags=0),
        _row(OPEN + 1_050_000_000, "A", "B", 4, 99, 10, seq=16, flags=0),
        _row(OPEN + 1_050_000_000, "A", "A", 5, 100, 5, seq=17),
    ]
    _, report = _replay(rows, monkeypatch)
    assert report["orders"][0]["status"] == "post_only_rejected"
    assert report["orders"][0]["filled_shares"] == 0
    assert report["fills"] == []


def test_databento_status_distinguishes_quote_only_and_resume():
    rows = np.array([(OPEN, 7, b"Y"), (OPEN + 1, 8, b"N"), (OPEN + 2, 3, b"Y"),
                     (OPEN + 3, 14, b"Y"), (OPEN + 4, 7, b"Y")],
                    dtype=[("ts_recv", "u8"), ("action", "u2"), ("is_trading", "S1")])
    times, states = _dbn_transitions(rows)
    assert times.tolist() == [OPEN + i for i in range(5)]
    assert states.tolist() == [TRADING, HALTED, QUOTE_ONLY, QUOTE_ONLY, TRADING]

def test_status_never_carries_trading_from_previous_date(tmp_path):
    path = tmp_path / "status.parquet"
    yesterday = int(dt.datetime(2025, 11, 27, 15, tzinfo=dt.timezone.utc).timestamp()) * NS
    today = yesterday + 24 * 3600 * NS
    pl.DataFrame({"ts": [yesterday], "state": ["trading"]}).write_parquet(path)
    with pytest.raises(ValueError, match="no trading status updates"):
        read_xnas_status(path, DAY, "QQQ", 42)
    pl.DataFrame({"ts": [yesterday, today], "state": ["trading", "quote_only"]}).write_parquet(path)
    status = read_xnas_status(path, DAY, "QQQ", 42)
    assert status.at(today - 1) == UNKNOWN
    assert status.at(today) == QUOTE_ONLY


def test_maker_fill_revalues_equity_before_halt_with_no_new_marks(monkeypatch, tmp_path):
    file = tmp_path / "scenario.parquet"
    halt = OPEN + 1_850_000_000
    pl.DataFrame({"ts": [OPEN, halt], "state": ["trading", "halted"]}).write_parquet(file)
    monkeypatch.setattr("assay.data.trading_status._session_day_bounds", lambda _: (OPEN, CLOSE))
    status = read_xnas_status(file, DAY, "QQQ", 42)
    _, report = _replay(_queue_fixture(), monkeypatch, status=status)
    assert report["ending_shares"] == 2
    assert report["status_cancellations"] == 1
    assert report["last_mark_ns"] == OPEN + NS
    equity = report["ending_cash"] + 2 * 101
    assert report["ending_equity"] == pytest.approx(equity)
    assert report["return_bps"] == pytest.approx((equity / 10_000 - 1) * 10_000)

def test_fill_which_consumes_last_historical_bid_preserves_maker_evidence(monkeypatch):
    rows = _regular_book() + [
        _row(OPEN + 1_200_000_000, "A", "B", 3, 100, 1, seq=11),
        _row(OPEN + 1_300_000_000, "C", "B", 1, 100, 10, seq=12),
    ] + _f(1_400_000_000, 3, 1, 13)
    _, report = _replay(rows, monkeypatch)
    first = report["orders"][0]
    assert first["filled_shares"] == 1
    assert first["ahead_cancelled_shares"] == 10
    assert first["status"] == "cancelled"
    assert report["ending_shares"] == 1


def test_same_timestamp_halt_is_barrier_for_existing_orders(monkeypatch, tmp_path):
    file = tmp_path / "scenario.parquet"
    halt = OPEN + 1_800_000_000
    pl.DataFrame({"ts": [OPEN, halt, halt],
                  "state": ["trading", "halted", "trading"]}).write_parquet(file)
    monkeypatch.setattr("assay.data.trading_status._session_day_bounds", lambda _: (OPEN, CLOSE))
    status = read_xnas_status(file, DAY, "QQQ", 42)
    assert status.at(halt) == TRADING
    assert not status.continuous(halt - 1, halt)
    _, report = _replay(_queue_fixture(), monkeypatch, status=status)
    assert report["orders"][0]["status"] == "status_cancelled"
    assert report["orders"][0]["filled_shares"] == 0
