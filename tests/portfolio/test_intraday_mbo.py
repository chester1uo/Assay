import datetime as dt
import json
import shutil

import numpy as np
import polars as pl
import pytest

from assay.data.mbo import MBO_DTYPE, PRICE_SCALE, _run_xnas, compare_xnas_bbo
from assay.intraday import IntradayConfig, _evaluate_targets
from assay.intraday_details import write_details
from assay.intraday_mbo import MboConfig, MboSession, _MarketReplay, _ReplayClock, _features, mbo_feature_fields, replay_mbo_session


pytestmark = pytest.mark.skipif(shutil.which("c++") is None, reason="XNAS replay requires a C++17 compiler")
DAY = dt.date(2025, 11, 28)
NS = 1_000_000_000
OPEN = 100 * NS
CLOSE = OPEN + 10 * NS
FLATTEN = OPEN + 8 * NS


def _row(ns, action, side="N", order=0, price=0, shares=0, *, seq=1, flags=128):
    price_int = price * PRICE_SCALE if price else np.iinfo(np.int64).max
    return (14, 160, 1, 42, ns, order, price_int, shares, flags, 0,
            action.encode(), side.encode(), ns, 0, seq)


def _opening():
    return [_row(OPEN - 4, "R", seq=0, flags=8),
            _row(OPEN - 3, "A", "B", 1, 100, 100),
            _row(OPEN - 2, "A", "A", 2, 102, 3),
            _row(OPEN - 1, "A", "A", 3, 103, 5)]


def _replay(rows, monkeypatch, config, market, reference=None):
    monkeypatch.setattr("assay.intraday_mbo._bounds", lambda _: (OPEN, CLOSE))
    clock = _ReplayClock.for_session(DAY, config, market)
    data = np.array(rows + [_row(CLOSE + 1, "N")], dtype=MBO_DTYPE)
    samples = _run_xnas(np.array_split(data, len(data)), clock.query_times(reference),
                        OPEN, CLOSE, market.depth)
    features, labels = _features(samples, clock, market, OPEN)
    return MboSession(DAY, "QQQ", config, market, features, labels, samples.trades,
                      samples.quality, clock, samples)


def test_mbo_publication_and_wall_clock_ofi_with_trade_groups(monkeypatch):
    rows = _opening() + [
        _row(OPEN + 200, "A", "B", 4, 101, 70, seq=10),
        _row(OPEN + 400, "C", "B", 4, 101, 70, seq=11, flags=0),
        _row(OPEN + 400, "A", "B", 5, 100, 10, seq=12),
        _row(OPEN + 600, "T", "B", 0, 102, 2, seq=13, flags=0),
        # Databento can append the synthetic book decrement after Fill's F_LAST.
        _row(OPEN + 600, "F", "A", 2, 102, 2, seq=13),
        _row(OPEN + 600, "C", "A", 2, 102, 2, seq=13),
        _row(OPEN + 700, "T", "N", 0, 102, 2, seq=14),
        _row(OPEN + 800, "A", "B", 8, 99, 20, seq=17),
        _row(OPEN + 801, "C", "B", 8, 99, 20, seq=18),
        # Exactly on the right endpoint is visible to the decision, but belongs
        # to the next Databento BBO interval.
        _row(OPEN + NS, "A", "A", 6, 102, 2, seq=15),
        # Just after the 1s label horizon for the first decision.
        _row(OPEN + 2 * NS + 1, "A", "B", 7, 101, 3, seq=16),
    ]
    reference = np.array([[OPEN + NS, 100 * PRICE_SCALE, 110, 102 * PRICE_SCALE, 1, 0]])
    market = MboConfig(depth=2, window_ms=1000, horizon_ms=1000, max_book_age_ms=60_000)
    session = _replay(rows, monkeypatch, IntradayConfig(flatten_seconds=2), market, reference)

    first = session.features.row(0, named=True)
    assert list(session.features.columns) == ["ts", *mbo_feature_fields(market.depth)]
    assert first["bid_price"] == 100 and first["bid_size"] == 110
    assert first["ask_size"] == 3 and first["ask_depth_2"] == 8
    assert first["book_ofi_window"] == 0  # +70 −70 +2 −2, while endpoint bid size increased by ten
    assert first["quote_updates_per_sec"] == 4
    assert first["trade_imbalance_window"] == 1
    assert first["trade_direction_coverage"] == 0.5
    assert [first[name + "_shares_window"] for name in ("bid_add", "ask_add", "bid_cancel", "ask_cancel")] == [80, 2, 70, 0]
    flow, = _evaluate_targets(session.features, "QQQ", [
        "book_passive_flow(bid_add_shares_window,ask_add_shares_window,bid_cancel_shares_window,ask_cancel_shares_window)"
    ])
    assert flow[0] == pytest.approx(8 / 152)
    assert session.trades.select("side", "shares").rows() == [("buy", 2), ("unknown", 2)]
    assert session.quality["invalid_groups"] == 0
    assert compare_xnas_bbo(session._samples, reference)["exact_fraction"] == 1
    assert session.labels["future_mid_return_bps"][0] == 0
    assert "future_mid_return_bps" not in session.features.columns


def test_bad_group_invalidates_windows_until_verified_clear(monkeypatch):
    rows = _opening() + [
        _row(OPEN + 2 * NS, "C", "A", 2, 102, 1, flags=128 | 4),
        _row(OPEN + 4 * NS, "R", seq=20),
        _row(OPEN + 4 * NS + 1, "A", "B", 8, 100, 3, seq=21),
        _row(OPEN + 4 * NS + 2, "A", "A", 9, 102, 4, seq=22),
    ]
    market = MboConfig(depth=1, window_ms=2000, horizon_ms=2000, max_book_age_ms=60_000)
    s = _replay(rows, monkeypatch, IntradayConfig(flatten_seconds=2), market)
    assert s.features["book_valid"].head(7).to_list() == [True, False, False, False, True, True, True]
    assert np.isnan(s.features["book_ofi_window"][4])
    assert s.features["book_ofi_window"][6] == 0
    assert np.isnan(s.labels["future_mid_return_bps"][0])
    assert s.quality["invalid_groups"] == 1


def test_sweep_receipts_cash_and_no_reuse_of_cancelled_depth(monkeypatch, tmp_path):
    rows = _opening() + [
        _row(OPEN + 2 * NS, "C", "A", 3, 103, 1, seq=10),
        _row(OPEN + 4 * NS, "A", "A", 5, 103, 3, seq=11),
    ]
    config = IntradayConfig(initial_cash=10_000, max_shares=10, cost_bps=1, latency_ms=100,
                            flatten_seconds=2)
    market = MboConfig(depth=2, window_ms=1000, max_book_age_ms=60_000, receipt_latency_ms=1500)
    session = _replay(rows, monkeypatch, config, market)
    result, = replay_mbo_session(session, ["1"], include_trace=True)

    first, no_refill, replenished, exit_ = result["orders"]
    assert first["arrival_ns"] == OPEN + NS + 100_000_000
    assert first["receipt_ns"] == OPEN + 2 * NS + 600_000_000
    assert (first["filled_shares"], first["unfilled_shares"]) == (8, 2)
    assert [(f["price"], f["filled_shares"]) for f in result["fills"][:2]] == [(102, 3), (103, 5)]
    assert result["trace"][1]["actual_shares"] == 8
    assert result["trace"][1]["known_shares"] == 0
    assert result["trace"][1]["reserved_shares"] == 10
    assert no_refill["filled_shares"] == 0 and no_refill["requested_shares"] == 2
    assert replenished["filled_shares"] == 2
    assert exit_["decision_ns"] == FLATTEN and exit_["filled_shares"] == -10
    assert result["flat_at_end"]
    cost = (3 * 102 + 7 * 103 + 10 * 100) / 10_000
    assert result["fees"] == pytest.approx(cost)
    assert result["ending_cash"] == pytest.approx(10_000 + 10 * 100 - (3 * 102 + 7 * 103) - cost)
    count = session.features.height
    support = np.arange(count) != 1
    write_details(tmp_path, result, np.ones(count), session.labels["future_mid_return_bps"].to_numpy(), support)
    traces = pl.read_parquet(tmp_path / "signals.parquet")
    fills = pl.read_parquet(tmp_path / "fills.parquet")
    costs = json.loads((tmp_path / "costs.json").read_text())
    assert traces["future_mid_return_bps"][1] is None and traces["common_support"][1] is False
    assert fills["order_id"].head(2).to_list() == [first["order_id"]] * 2
    assert fills["cost_vs_arrival_mid_dollars"].sum() == pytest.approx(27.0)
    assert config.initial_cash + fills["cash_delta_dollars"].sum() == pytest.approx(result["ending_cash"])
    assert fills["fees"].sum() == pytest.approx(costs["explicit_fees_dollars"])

    signals = np.ones(count)
    signals[2:4] = [np.nan, 0.0]
    actions = _MarketReplay(session, True).run("test signals", signals)["trace"]
    assert (actions[2]["target_action"], actions[2]["known_shares"], actions[2]["target_shares"]) == ("hold", 8, 8)
    assert (actions[3]["target_action"], actions[3]["target_shares"]) == ("set_target", 0)


def test_arrival_price_can_reduce_fill_under_notional_cap(monkeypatch):
    rows = _opening() + [
        _row(OPEN + NS + 1, "C", "A", 2, 102, 3, seq=21, flags=0),
        _row(OPEN + NS + 1, "C", "A", 3, 103, 5, seq=22, flags=0),
        _row(OPEN + NS + 1, "A", "A", 4, 105, 10, seq=23),
    ]
    config = IntradayConfig(max_shares=10, latency_ms=100, flatten_seconds=2)
    market = MboConfig(depth=2, max_book_age_ms=60_000, max_notional=205)
    session = _replay(rows, monkeypatch, config, market)
    result, = replay_mbo_session(session, ["1"])
    first = result["orders"][0]
    assert first["requested_shares"] == 2
    assert first["filled_shares"] == 1
    assert first["average_price"] == 105
    assert result["flat_at_end"]


def test_same_level_add_counts_new_shares_only_once(monkeypatch):
    rows = _opening() + [_row(OPEN + 2 * NS, "A", "A", 4, 103, 3, seq=10)]
    config = IntradayConfig(max_shares=20, latency_ms=100, flatten_seconds=2)
    market = MboConfig(depth=2, max_book_age_ms=60_000)
    session = _replay(rows, monkeypatch, config, market)
    result, = replay_mbo_session(session, ["1"])
    assert [order["filled_shares"] for order in result["orders"][:2]] == [8, 3]


def test_long_entry_reserves_cash_for_fees(monkeypatch):
    config = IntradayConfig(initial_cash=204, max_shares=10, cost_bps=1, flatten_seconds=2)
    market = MboConfig(depth=2, max_book_age_ms=60_000)
    session = _replay(_opening(), monkeypatch, config, market)
    result, = replay_mbo_session(session, ["1"], include_trace=True)
    assert result["orders"][0]["requested_shares"] == 2
    assert result["orders"][0]["filled_shares"] == 1
    assert sum(f["price"] * f["filled_shares"] + f["fees"] for f in result["fills"] if f["filled_shares"] > 0) < 204
    assert result["flat_at_end"]
