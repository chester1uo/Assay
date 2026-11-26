import datetime as dt
import json
import sys
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest

from assay.cli import main
from assay.data.intraday import MINUTE_NS, UTC_NS, book_session, minute_session, read_book
from assay.engine import FactorEngine, operator_schema
from assay.intraday import IntradayConfig, replay_intraday


DAY = dt.date(2025, 11, 28)  # XNYS half day, 14:30 to 18:00 UTC
OPEN = 1_764_340_200_000_000_000
FLATTEN = OPEN + 209 * MINUTE_NS


def _minutes(indices, opens, closes):
    return pl.DataFrame({"window_start": [OPEN + i * MINUTE_NS for i in indices],
                         "open": opens, "close": closes, "high": opens, "low": closes,
                         "volume": [1] * len(indices), "transactions": [1] * len(indices)})


def _book(times, *, bid=None, ask=None, ask_sizes=None):
    n = len(times)
    return pl.DataFrame({"ts": times, "bid_price": bid or [100.0] * n, "ask_price": ask or [102.0] * n,
                         "bid_size": [4] * n, "ask_size": ask_sizes or [2] * n,
                         "bid_size_2": [2] * n, "ask_size_2": [1] * n})


def test_book_kernels_and_nanosecond_axes():
    times = [OPEN, OPEN + 1, OPEN + 2]
    book = _book(times, bid=[100.0, 101.0, 105.0])
    session = book_session(book, DAY, "XYZ")
    engine = FactorEngine(session.frame.rename({"ts": "date"}).with_columns(pl.lit("XYZ").alias("symbol")))
    names = ["book_mid(bid_price,ask_price)", "book_spread_bps(bid_price,ask_price)",
             "book_microprice(bid_price,ask_price,bid_size,ask_size)",
             "book_imbalance(bid_depth_2,ask_depth_2)", "book_ofi(bid_price,ask_price,bid_size,ask_size)"]
    mid, spread, micro, depth, ofi = engine.evaluate_many(names)
    assert set(name.split("(")[0] for name in names) <= operator_schema().keys()
    assert engine.evaluate(names[0]).to_frame().equals(mid.to_frame())
    assert mid.to_frame()["date"].dtype == UTC_NS
    assert mid.to_frame()["date"].cast(pl.Int64).to_list() == times
    np.testing.assert_allclose(mid.values[:, 0], [101, 101.5, np.nan])
    np.testing.assert_allclose(spread.values[:, 0], [20_000 / 101, 10_000 / 101.5, np.nan])
    np.testing.assert_allclose(micro.values[:, 0], [101 + 1 / 3, 101.5 + 1 / 6, np.nan])
    np.testing.assert_allclose(depth.values[:, 0], [1 / 3, 1 / 3, np.nan])
    np.testing.assert_allclose(ofi.values[:, 0], [np.nan, 4, np.nan])


def test_minute_asof_preserves_missing_bars_and_stale_or_invalid_quotes():
    bars = _minutes([0, 2, 3, 4], [100, 110, 120, 121], [101, 109, 122, 123])
    book = _book([OPEN + MINUTE_NS + 1, OPEN + 2 * MINUTE_NS, OPEN + 4 * MINUTE_NS - 1,
                  OPEN + 4 * MINUTE_NS, OPEN + 210 * MINUTE_NS], bid=[100.0, 101.0, 101.0, 103.0, 102.0])
    session = minute_session(bars, DAY, "XYZ", book=book)
    assert session.frame.height == 210
    assert session.frame["ts"].cast(pl.Int64).head(2).to_list() == [OPEN + MINUTE_NS, OPEN + 2 * MINUTE_NS]
    assert session.frame["bid_price"].head(5).to_list() == [None, 101, None, None, None]
    assert session.frame["bid_price"][-1] == 102
    assert session.frame["close"].head(4).to_list() == [101, None, 109, 122]

    report, = replay_intraday(session, ["ts_delay(close,1)"], include_trace=True)
    assert [row["signal"] for row in report["trace"][:4]] == [None, None, None, 109]
    assert report["fills"][0]["fill_ns"] == OPEN + 4 * MINUTE_NS
    assert report["fills"][0]["price"] == 121
    assert report["ending_shares"] == 1
    assert not report["flat_at_end"]


def test_minute_drawdown_locks_until_end_with_next_open_fills_and_cost():
    bars = _minutes([0, 1, 2, 3, 209], [100, 101, 85, 98, 103], [100, 90, 94, 102, 105])
    session = minute_session(bars, DAY, "XYZ")
    config = IntradayConfig(initial_cash=1000, cost_bps=1, drawdown_limit_bps=50)
    result, = replay_intraday(session, ["1"], config=config)
    entry, exit_ = result["fills"]
    assert (entry["decision_ns"], entry["fill_ns"], entry["price"]) == (OPEN + MINUTE_NS, OPEN + MINUTE_NS, 101)
    assert exit_["decision_ns"] == exit_["fill_ns"] == OPEN + 2 * MINUTE_NS
    assert exit_["reason"] == "drawdown_lock"
    assert exit_["price"] == 85
    assert result["fees"] == pytest.approx((101 + 85) / 10_000)
    assert result["ending_cash"] == pytest.approx(1000 - 16 - result["fees"])
    assert result["flat_at_end"]


def test_book_latency_side_prices_partial_fills_and_scheduled_exit(tmp_path, capsys):
    book = _book([OPEN, OPEN + 500_000, OPEN + 1_000_000, FLATTEN, FLATTEN + 1_000_000])
    input_path = tmp_path / "book.parquet"
    book.write_parquet(input_path)
    assert main(["intraday", "1", "--date", DAY.isoformat(), "--symbol", "XYZ", "--mode", "book",
                 "--book", str(input_path), "--latency-ms", "1", "--max-shares", "3", "--cost-bps", "1"]) == 0
    report, = json.loads(capsys.readouterr().out)["results"]
    entry, exit_ = report["fills"]
    assert (entry["decision_ns"], entry["fill_ns"], entry["price"]) == (OPEN, OPEN + 1_000_000, 102)
    assert (entry["requested_shares"], entry["filled_shares"]) == (3, 2)
    assert (exit_["decision_ns"], exit_["fill_ns"], exit_["price"]) == (FLATTEN, FLATTEN + 1_000_000, 100)
    assert exit_["reason"] == "session_flatten"
    assert report["flat_at_end"]
    assert report["return_bps"] == pytest.approx(-4.0404)


def test_book_replay_is_prefix_invariant_and_exposes_residual_risk():
    times = [OPEN, OPEN + 1, OPEN + 2, FLATTEN + 1]
    signals = ["sign(book_imbalance(bid_size,ask_size))"]
    config = IntradayConfig(max_shares=9)
    prefix, = replay_intraday(book_session(_book(times[:3]), DAY, "XYZ"), signals,
                              config=config, include_trace=True)
    complete, = replay_intraday(book_session(_book(times, ask_sizes=[2, 2, 3, 3]), DAY, "XYZ"), signals,
                                config=config, include_trace=True)
    matching, = replay_intraday(book_session(_book(times[:3], ask_sizes=[2, 2, 3]), DAY, "XYZ"),
                                signals, config=config, include_trace=True)
    assert prefix["trace"][:2] == complete["trace"][:2]
    assert matching["trace"] == complete["trace"][:3]
    assert matching["fills"] == complete["fills"][:2]
    assert complete["ending_shares"] == 1
    assert not complete["flat_at_end"]
    with pytest.raises(ValueError, match="duplicate ts"):
        book_session(_book([OPEN, OPEN]), DAY, "XYZ")


def test_dbn_quality_flags_are_applied_before_factors_and_fills(monkeypatch):
    records = np.array([(1, OPEN, 0, 100_000_000_000, 102_000_000_000, 4, 2),
                        (1, OPEN + 1, 128 | 4, 100_000_000_000, 101_000_000_000, 4, 2),
                        (1, OPEN + 2, 0, 100_000_000_000, 102_000_000_000, 4, 2)],
                       dtype=[("instrument_id", "u4"), ("ts_recv", "u8"), ("flags", "u1"),
                              ("bid_px_00", "i8"), ("ask_px_00", "i8"),
                              ("bid_sz_00", "u4"), ("ask_sz_00", "u4")])
    store = SimpleNamespace(metadata=SimpleNamespace(schema="bbo-1s", symbols=["XYZ"], stype_in="raw_symbol"),
                            to_ndarray=lambda: records)
    monkeypatch.setitem(sys.modules, "databento", SimpleNamespace(
        DBNStore=SimpleNamespace(from_file=lambda _: store)))

    session = book_session(read_book("quotes.dbn.zst", "XYZ"), DAY, "XYZ")
    assert session.frame["ask_price"].to_list() == [102, None, 102]
    report, = replay_intraday(session, ["1"])
    assert report["unfilled_attempts"] == 1
    assert report["fills"] == []

    records["flags"][1] |= 8
    with pytest.raises(ValueError, match="F_BAD_TS_RECV"):
        read_book("quotes.dbn.zst", "XYZ")
