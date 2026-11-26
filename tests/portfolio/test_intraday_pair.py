import datetime as dt
import hashlib
import json
import shutil
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest

from assay.data.intraday import UTC_NS
from assay import intraday_pair as paired
from assay.intraday import IntradayConfig
from assay.intraday_details import detail_path
from assay.intraday_mbo import MboConfig
from assay.intraday_study import IntradayStudy


DAYS = ["2025-11-25", "2025-11-26", "2025-11-28"]
CANDIDATES = [paired.Candidate("own", "sign(book_ofi_window)"),
              paired.Candidate("peer", "sign(peer_book_ofi_window)", "own")]


def _session(symbol, values, valid):
    times = np.arange(1, len(values) + 1, dtype=np.int64)
    frame = pl.DataFrame(dict(ts=times, book_ofi_window=values, book_valid=valid))
    frame = frame.with_columns(pl.col("ts").cast(UTC_NS))
    labels = frame.select("ts").with_columns(pl.Series("future_mid_return_bps", np.arange(len(values), dtype=float)))
    return SimpleNamespace(
        day=dt.date.fromisoformat(DAYS[0]), symbol=symbol, config=IntradayConfig(),
        market=MboConfig(), _clock=SimpleNamespace(decision=times, cutoff=len(values)),
        features=frame, labels=labels,
    )


def test_pair_alignment_uses_common_causal_features_and_target_labels(monkeypatch):
    qqq = _session("QQQ", [1., 2., 3., 4., -5.], [True, True, False, True, True])
    spy = _session("SPY", [-1., -2., 3., -4., 5.], [True, True, True, True, True])
    seen = {}

    class Replay:
        def __init__(self, session, trace):
            self.symbol = session.symbol

        def run(self, expression, signals):
            seen[self.symbol, expression] = signals.tolist()
            return dict(return_bps=0., max_drawdown_bps=0., traded_notional=0., fees=0.,
                        ending_shares=0, flat_at_end=True, fills=[], orders=[])

    monkeypatch.setattr(paired, "_MarketReplay", Replay)
    results = paired._day_results(dict(QQQ=qqq, SPY=spy), CANDIDATES, None)
    assert results["QQQ"]["common_signals"] == results["SPY"]["common_signals"] == 3
    peer = np.array(seen["QQQ", CANDIDATES[1].expression])
    own = np.array(seen["SPY", CANDIDATES[0].expression])
    np.testing.assert_array_equal(peer, [-1., -1., np.nan, -1., np.nan])
    np.testing.assert_array_equal(own, peer)
    assert results["QQQ"]["candidates"]["peer"]["labeled_signals"] == 3
    assert "peer_future_mid_return_bps" not in paired._peer_features(qqq, spy).columns

    spy.features = spy.features.with_columns(pl.col("ts") + pl.duration(nanoseconds=1, time_unit="ns"))
    with pytest.raises(ValueError, match="exact session clock"):
        paired._day_results(dict(QQQ=qqq, SPY=spy), CANDIDATES, None)


def _inputs(tmp_path):
    plan = tmp_path / "request.json"
    plan.write_text(json.dumps({"dates": {p: [d] for p, d in zip(paired.PARTITIONS, DAYS)},
                                "candidates": [{"id": c.id, "expression": c.expression, "baseline": c.baseline}
                                               for c in CANDIDATES]}))
    manifest = tmp_path / "inputs.json"
    sessions = []
    for day in DAYS:
        session = {"day": day}
        for symbol in paired.SYMBOLS:
            session[symbol] = {}
            for kind in ["mbo", "bbo-1s"]:
                path = tmp_path / f"{day}-{symbol}-{kind}"
                path.write_text("mock input")
                session[symbol][kind] = path.name
        sessions.append(session)
    manifest.write_text(json.dumps({"venue": paired.XNAS, "sessions": sessions}))
    return manifest, plan


def _result(day, partition, inputs, *, unusable=False):
    r = dict(day=day.isoformat(), partition=partition, status="prepared",
             inputs=paired._input_versions(inputs))
    values = {"development": (0, 3), "validation": (2, 1), "holdout": (-5, 5)}[partition]
    r["symbols"] = {symbol: dict(status="ok", decision_support_sha256="market-clock",
                                 candidates={c.id: dict(return_bps=value, intraday_rank_ic=None, fills=0, fees=0,
                                                        status="residual_inventory" if unusable and symbol == "SPY" else "ok",
                                                        labeled_signals=0, prediction_rows=0,
                                                        labeled_support_sha256="empty", prediction_support_sha256="empty")
                                             for c, value in zip(CANDIDATES, values)})
                    for symbol in paired.SYMBOLS}
    return r


def test_validation_seals_before_holdout_and_run_resumes(tmp_path, monkeypatch):
    manifest, plan = _inputs(tmp_path)
    output = tmp_path / "run"
    called = []

    def runner(day, partition, inputs, *args):
        called.append(partition)
        if partition == "holdout":
            selection = json.loads((output / "validation_selection.json").read_text())
            assert selection["choice"] == {"QQQ": "own", "SPY": "own"}
        return _result(day, partition, inputs)

    monkeypatch.setattr(paired, "_run_day", runner)
    first = paired.run_pair_research(manifest, plan, output)
    again = paired.run_pair_research(manifest, plan, output)
    assert called == list(paired.PARTITIONS)
    assert first == again
    assert first["holdout_started"] and first["selected_holdout"]["SPY"]["mean_net_bps"] == -5
    assert first["partitions"]["holdout"]["QQQ"]["candidates"]["peer"]["paired_mean_delta_bps"] == 10

    (tmp_path / f"{DAYS[1]}-QQQ-mbo").write_text("changed")
    with pytest.raises(ValueError, match="different frozen plan"):
        paired.run_pair_research(manifest, plan, output)


def test_pair_validation_exclusion_keeps_holdout_sealed(tmp_path, monkeypatch):
    manifest, plan = _inputs(tmp_path)
    output = tmp_path / "run"
    called = []

    def runner(day, partition, inputs, *args):
        called.append(partition)
        return _result(day, partition, inputs, unusable=partition == "validation")

    monkeypatch.setattr(paired, "_run_day", runner)
    summary = paired.run_pair_research(manifest, plan, output)
    assert called == ["development", "validation"]
    assert not summary["holdout_started"]
    assert summary["validation_choice"] == {"QQQ": "own", "SPY": None}
    assert not (output / "validation_selection.json").exists()
    assert summary["partitions"]["validation"]["QQQ"]["candidates"]["own"]["replay_days"] == [DAYS[1]]
    assert summary["partitions"]["validation"]["SPY"]["candidates"]["own"]["replay_days"] == []

def test_a_missing_expression_holds_only_that_symbol_and_candidate(monkeypatch):
    qqq = _session("QQQ", [1., np.nan, 3., 4., -5.], [True] * 5)
    spy = _session("SPY", [-1., -2., 3., -4., 5.], [True] * 5)
    seen = []

    class Replay:
        def __init__(self, session, trace):
            pass

        def run(self, expression, signals):
            seen.append(np.isfinite(signals))
            return dict(return_bps=0., max_drawdown_bps=0., traded_notional=0., fees=0.,
                        ending_shares=0, flat_at_end=True, fills=[], orders=[])

    monkeypatch.setattr(paired, "_MarketReplay", Replay)
    paired._day_results(dict(QQQ=qqq, SPY=spy), [CANDIDATES[0]], None)
    np.testing.assert_array_equal(seen[0], [True, False, True, True, False])
    np.testing.assert_array_equal(seen[1], [True, True, True, True, False])


def test_batch_independent_baseline_with_missing_scores_and_residual_peer(monkeypatch):
    qqq = _session("QQQ", [1., 2., 3., 4., 5., 6., 7.], [True] * 7)
    spy = _session("SPY", [1., 2., 3., 4., 5., 6., 7.], [True] * 7)
    qqq.labels = qqq.labels.with_columns(pl.Series("future_mid_return_bps", [0., 1., np.nan, 3., 4., 5., 6.]))
    baseline = paired.Candidate("base", "book_ofi_window")
    sparse = paired.Candidate("sparse", "ts_delay(book_ofi_window,1)", "base")
    shifted = paired.Candidate("shifted", "where(book_ofi_window>5,0/0,book_ofi_window)", "sparse")
    residual = paired.Candidate("residual", "-1", "base")

    class Replay:
        def __init__(self, session, trace):
            self.symbol = session.symbol

        def run(self, expression, signals):
            is_flat = expression != "-1" or self.symbol != "QQQ"
            if self.symbol == "QQQ" and expression == baseline.expression:
                assert signals[2] == 3  # Missing future label is not a trading gate.
            return dict(return_bps=float(np.nansum(signals)), max_drawdown_bps=0., traded_notional=0., fees=0.,
                        ending_shares=0 if is_flat else 1, flat_at_end=is_flat, fills=[], orders=[])

    monkeypatch.setattr(paired, "_MarketReplay", Replay)
    batches = ([baseline], [baseline, sparse, shifted, residual, paired.Candidate("empty", "0/0")])
    outputs = [paired._day_results(dict(QQQ=qqq, SPY=spy), batch, None) for batch in batches]
    comparisons = []
    for symbols, batch in zip(outputs, batches):
        report = dict(day=DAYS[0], partition="validation", symbols=symbols, status="prepared")
        comparisons.append(paired._aggregate([report], batch))
    for symbol in paired.SYMBOLS:
        assert outputs[0][symbol]["candidates"]["base"] == outputs[1][symbol]["candidates"]["base"]
        one, two = [comparison["partitions"]["validation"][symbol] for comparison in comparisons]
        assert one["candidates"]["base"] == two["candidates"]["base"]
        assert one["decision_support_by_day"] == two["decision_support_by_day"]
        assert two["candidates"]["sparse"]["paired_mean_rank_ic_delta"] is None
        assert two["candidates"]["sparse"]["paired_net_days"] == 1
        assert two["candidates"]["shifted"]["labeled_signals"] == two["candidates"]["sparse"]["labeled_signals"]
        assert two["candidates"]["shifted"]["labeled_support_by_day"] != two["candidates"]["sparse"]["labeled_support_by_day"]
        assert two["candidates"]["shifted"]["paired_rank_ic_days"] == 0
        assert two["candidates"]["empty"]["replay_days"] == []
        assert comparisons[1]["validation_rank_ic_choice"][symbol] == "base"
    assert comparisons[1]["partitions"]["validation"]["QQQ"]["candidates"]["residual"]["replay_days"] == []
    # An incomplete candidate cannot become Rank IC eligible by being alone.
    only_sparse = paired.Candidate("sparse", sparse.expression)
    partial = paired._day_results(dict(QQQ=qqq, SPY=spy), [only_sparse], None)
    report = dict(day=DAYS[0], partition="validation", status="prepared", symbols=partial)
    assert paired._aggregate([report], [only_sparse])["validation_rank_ic_choice"] == {"QQQ": None, "SPY": None}


def test_pending_holdout_inputs_cannot_change_after_freeze(tmp_path, monkeypatch):
    manifest, plan = _inputs(tmp_path)
    output = tmp_path / "run"
    called = []

    def runner(day, partition, inputs, *args):
        called.append(partition)
        if partition == "validation":
            (tmp_path / f"{DAYS[2]}-SPY-mbo").write_text("substituted holdout")
        return _result(day, partition, inputs)

    monkeypatch.setattr(paired, "_run_day", runner)
    with pytest.raises(ValueError, match="changed after freezing"):
        paired.run_pair_research(manifest, plan, output)
    assert called == ["development", "validation"]
    assert not (output / "days" / f"{DAYS[2]}.json").exists()


def test_mcp_study_iterates_then_publishes_only_locked_holdout(tmp_path, monkeypatch):
    manifest, plan = _inputs(tmp_path)
    protocol = json.loads(plan.read_text())
    output = tmp_path / "study"
    study = IntradayStudy(manifest, protocol, output)
    calls = []
    abort_holdout = True

    def run(day, phase, inputs, candidates, *args, details, **kwargs):
        nonlocal abort_holdout
        calls.append(phase)
        if phase == "holdout" and abort_holdout:
            abort_holdout = False
            raise RuntimeError("interrupted")
        groups = paired._candidate_sets(candidates)
        report = dict(day=day.isoformat(), partition=phase, status="prepared", inputs=paired._input_versions(inputs))
        report["symbols"] = {}
        for symbol, group in groups.items():
            scores = {"own": 2, "peer": 1, "third": 0} if symbol == "QQQ" else {"own": 1, "peer": 2, "third": 0}
            report["symbols"][symbol] = dict(status="ok", decision_support_sha256="market-clock", candidates={
                c.id: dict(status="ok", return_bps=scores[c.id], intraday_rank_ic=None, fills=0, fees=0,
                           labeled_signals=0, prediction_rows=0, labeled_support_sha256="empty",
                           prediction_support_sha256="empty") for c in group})
            for c in group:
                path = detail_path(details, report["day"], symbol, c.id)
                path.mkdir(parents=True, exist_ok=True)
                signals = path / "signals.parquet"
                pl.DataFrame({"ts_ns": [10, 20, 30], "signal": [1., 0., -1.]}).write_parquet(signals)
                report["symbols"][symbol]["candidates"][c.id]["detail_artifacts"] = {
                    signals.name: hashlib.sha256(signals.read_bytes()).hexdigest(),
                }
        return report

    monkeypatch.setattr(paired, "_run_day", run)
    first = study.develop(CANDIDATES)
    second = study.develop([*CANDIDATES, paired.Candidate("third", "0")])
    assert first["experiment_id"] != second["experiment_id"] and calls == ["development"] * 2
    assert study.develop(CANDIDATES) == first
    page = study.details("development", DAYS[0], "QQQ", "own", "signals", first["experiment_id"], limit=2)
    assert page == {"rows": [{"ts_ns": 10, "signal": 1.}, {"ts_ns": 20, "signal": 0.}], "next_offset": 2}
    with pytest.raises(ValueError, match="lock"):
        study.reveal()
    with pytest.raises(ValueError, match="published"):
        study.details("holdout", DAYS[2], "QQQ", "own", "signals")
    assert study.validate(second["experiment_id"])["daily_reports"] == 1
    with pytest.raises(ValueError, match="different batch"):
        study.validate(first["experiment_id"])
    with pytest.raises(ValueError, match="development is closed"):
        study.develop([paired.Candidate("own", "0")])
    locked = study.lock("net_return")
    assert locked["choices"] == {"QQQ": "own", "SPY": "peer"}
    with pytest.raises(RuntimeError, match="interrupted"):
        study.reveal()
    assert study.status()["phase"] == "locked"
    with pytest.raises(ValueError, match="published"):
        study.details("holdout", DAYS[2], "QQQ", "own", "signals")
    restarted = IntradayStudy(manifest, protocol, output)
    revealed = restarted.reveal()
    assert list(revealed["symbols"]["QQQ"]["candidates"]) == ["own"]
    assert list(revealed["symbols"]["SPY"]["candidates"]) == ["peer", "own"]
    result_path = output / "holdout" / "summary.json"
    timestamp = result_path.stat().st_mtime_ns
    assert restarted.reveal() == revealed and result_path.stat().st_mtime_ns == timestamp
    assert calls == ["development", "development", "validation", "holdout", "holdout"]
    assert restarted.details("holdout", DAYS[2], "SPY", "peer", "signals", start_ns=20, end_ns=30) == {
        "rows": [{"ts_ns": 20, "signal": 0.}], "next_offset": None,
    }
    with pytest.raises(ValueError, match="no released details"):
        restarted.details("holdout", DAYS[2], "QQQ", "peer", "signals")
    detail = detail_path(output / "holdout", DAYS[2], "SPY", "peer") / "signals.parquet"
    pl.DataFrame({"ts_ns": [10], "signal": [999.]}).write_parquet(detail)
    with pytest.raises(ValueError, match="detail artifact.*checksum"):
        restarted.details("holdout", DAYS[2], "SPY", "peer", "signals")
    result_path.write_text(json.dumps({**revealed, "selection": {}}))
    with pytest.raises(ValueError, match="checksum"):
        restarted.reveal()
    other_output = tmp_path / "other-study"
    other = IntradayStudy(manifest, protocol, other_output)
    other.status()
    shutil.copytree(output / "development", other_output / "development")
    with pytest.raises(ValueError, match="different stage request"):
        other.develop(CANDIDATES)


def test_http_mcp_requires_auth_and_isolates_study_state(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    from starlette.testclient import TestClient

    from assay.accounts import User
    from assay.mcp import intraday_http

    manifest, plan = _inputs(tmp_path)
    protocol = json.loads(plan.read_text())
    protocol.pop("candidates")
    plan.write_text(json.dumps(protocol))
    monkeypatch.setenv("ASSAY_INTRADAY_MANIFEST", str(manifest))
    monkeypatch.setenv("ASSAY_INTRADAY_PROTOCOL", str(plan))
    monkeypatch.setenv("ASSAY_INTRADAY_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ASSAY_DEPLOYMENT", "development")
    monkeypatch.delenv("ASSAY_AUTH_MODE", raising=False)
    monkeypatch.setenv("ASSAY_API_KEYS", "enabled")
    users = {name: User(index, name, role="researcher", workspace_id=name)
             for index, name in enumerate(("alpha", "beta"), 1)}
    monkeypatch.setattr(intraday_http, "resolve_user", lambda _request, key: users.get(key))
    monkeypatch.setattr(intraday_http, "disk_usage", lambda _path: SimpleNamespace(free=64 * intraday_http.GIB))
    monkeypatch.setattr(paired, "_run_day", lambda day, phase, inputs, *_args, **_kwargs: _result(day, phase, inputs))

    def call(client, key, tool, arguments=None):
        headers = {"Accept": "application/json, text/event-stream"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return client.post("/", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": f"assay_intraday_{tool}", "arguments": arguments or {}},
        })

    def result(response):
        assert response.status_code == 200
        event = next(line[6:] for line in response.text.splitlines() if line.startswith("data: "))
        return json.loads(event)["result"]

    with TestClient(intraday_http.create_app()) as client:
        assert call(client, None, "status").status_code == 401
        assert call(client, "wrong", "status").status_code == 401
        for expression in ("ts_decay_linear(book_ofi_window,1201)", "Quantile(book_ofi_window,1201,0.5)",
                           "+".join(["1"] * 80), "1" + " " * 2048):
            assert not result(call(client, "alpha", "validate", {"expression": expression}))["structuredContent"]["valid"]
        expression = "ts_delay(book_ofi_window,0)"
        assert result(call(client, "alpha", "validate", {"expression": expression}))["structuredContent"]["valid"]
        candidates = [dict(id=item.id, expression=item.expression, baseline=item.baseline) for item in CANDIDATES]
        response = result(call(client, "alpha", "evaluate", {"candidates": candidates}))
        experiment_id = response["structuredContent"]["experiment_id"]
        args = {"experiment_id": experiment_id}
        assert result(call(client, "beta", "validate_batch", args))["isError"]
        with monkeypatch.context() as quota:
            quota.setattr(intraday_http, "PUBLISHED_STORAGE_LIMIT", 0)
            assert result(call(client, "alpha", "validate_batch", args))["isError"]
            assert result(call(client, "alpha", "status"))["structuredContent"]["phase"] == "development"
            assert not list((tmp_path / "state").glob("*/validation/request.json"))
        assert not result(call(client, "alpha", "validate_batch", args))["isError"]
        assert result(call(client, "alpha", "status"))["structuredContent"]["phase"] == "validated"
        assert result(call(client, "beta", "status"))["structuredContent"]["phase"] == "development"
        monkeypatch.setattr(intraday_http, "DEVELOPMENT_STORAGE_LIMIT", 0)
        assert not result(call(client, "alpha", "evaluate", {"candidates": candidates}))["isError"]
        existing = set((tmp_path / "state").glob("*/development/*/candidates.json"))
        assert result(call(client, "beta", "evaluate", {"candidates": candidates}))["isError"]
        assert set((tmp_path / "state").glob("*/development/*/candidates.json")) == existing
