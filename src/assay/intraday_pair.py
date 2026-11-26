"""Chronological, paired QQQ/SPY research on the XNAS receive clock."""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from statistics import mean, median
from time import perf_counter

import numpy as np
import polars as pl

from assay.agent import atomic_json
from assay.data.intraday import NS_PER_SECOND, _bounds
from assay.data.mbo import XNAS, _source_identity
from assay.engine import parse
from assay.evaluator.metrics import rank_ic_series
from assay.intraday import IntradayConfig, _evaluate_targets
from assay.intraday_details import detail_path, write_details
from assay.intraday_mbo import MboConfig, _MarketReplay, prepare_mbo_session
from assay.intraday_passive import PassiveConfig, _PassiveReplay, _prepare_evidence

SYMBOLS = ("QQQ", "SPY")
PARTITIONS = ("development", "validation", "holdout")
COHORT_POLICY = "fixed_market_clock"
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Candidate:
    id: str
    expression: str
    baseline: str | None = None


def _read_json(path):
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


def _partition_days(plan):
    if set(plan["dates"]) != set(PARTITIONS):
        raise ValueError("dates must specify development, validation, and holdout")
    previous = None
    chosen = []
    for partition in PARTITIONS:
        days = [dt.date.fromisoformat(day) for day in plan["dates"][partition]]
        if not days or days != sorted(set(days)) or (previous is not None and days[0] <= previous):
            raise ValueError("date partitions must be nonempty, increasing, unique, and disjoint")
        chosen.extend((day, partition) for day in days)
        previous = days[-1]
    return chosen


def _read_candidates(plan):
    candidates = [Candidate(**entry) for entry in plan["candidates"]]
    ids = {item.id for item in candidates}
    if not candidates or len(ids) != len(candidates) or not all(isinstance(x, str) and x.strip() for x in ids):
        raise ValueError("candidate IDs must be nonempty, unique strings")
    for item in candidates:
        if item.baseline is not None and (item.baseline == item.id or item.baseline not in ids):
            raise ValueError(f"invalid comparison baseline for {item.id!r}")
        parse(item.expression)
    return candidates


def _input_paths(manifest, base):
    if manifest["venue"] != XNAS:
        raise ValueError(f"paired research expects {XNAS}")
    paths = {}
    for entry in manifest["sessions"]:
        day = dt.date.fromisoformat(entry["day"])
        if day in paths:
            raise ValueError(f"duplicate manifest session {day}")
        pair = {}
        for symbol in SYMBOLS:
            values = entry[symbol]
            pair[symbol] = {
                "mbo": (base / values["mbo"]).resolve(),
                "reference": (base / values["bbo-1s"]).resolve(),
            }
            if values.get("status"):
                pair[symbol]["status_path"] = (base / values["status"]).resolve()
        paths[day] = pair
    return paths


def _input_versions(pair):
    versions = {}
    for symbol, files in pair.items():
        versions[symbol] = {}
        for kind, path in files.items():
            try:
                identity = list(_source_identity(path))
            except FileNotFoundError:
                identity = None
            versions[symbol][kind] = {"path": str(path), "identity": identity}
    return versions


def _implementation_digest():
    root = Path(__file__).parent
    files = [root / name for name in ("_native.py", "intraday.py", "intraday_mbo.py",
                                     "intraday_passive.py", "intraday_pair.py", "intraday_details.py",
                                     "evaluator/metrics.py", "data/mbo.py", "data/_xnas_book.cpp",
                                     "data/intraday.py", "data/calendar.py", "data/trading_status.py")]
    files.extend(sorted((root / "engine").rglob("*.py")))
    variations = (np.__version__, pl.__version__)
    digest = hashlib.sha256(repr(variations).encode())
    for file in files:
        digest.update(str(file.relative_to(root)).encode())
        digest.update(hashlib.sha256(file.read_bytes()).digest())
    from assay import _native
    if _native.kernels is not None:
        digest.update(hashlib.sha256(Path(_native.kernels.__file__).read_bytes()).digest())
    return digest.hexdigest()


def _validate_pair(sessions):
    first, second = [sessions[symbol] for symbol in SYMBOLS]
    if first.symbol != SYMBOLS[0] or second.symbol != SYMBOLS[1] or first.day != second.day:
        raise ValueError("the two prepared symbols must be QQQ and SPY from the same session")
    if first.market != second.market or first.config != second.config:
        raise ValueError("the two prepared symbols must use the same research and execution clocks")
    for session in (first, second):
        if (not session.features["ts"].equals(session.labels["ts"])
                or not np.array_equal(session.features["ts"].dt.epoch("ns").to_numpy(), session._clock.decision)):
            raise ValueError("features, labels, and decisions must share the exact session clock")
    if not first.features["ts"].equals(second.features["ts"]):
        raise ValueError("QQQ and SPY must share the exact decision timestamps")


def _peer_features(session, peer):
    # Only feed-lagged features from the same decision clock enter the expression frame.
    columns = [pl.Series(f"peer_{name}", peer.features[name]) for name in peer.features.columns if name != "ts"]
    return session.features.with_columns(columns)


def _clock_digest(times, mask):
    return hashlib.sha256(np.asarray(times[mask], dtype="<i8").tobytes()).hexdigest()


def _diagnostics(values, labels, times, prediction_mask, prediction_sha):
    mask = np.isfinite(values) & prediction_mask
    n = int(mask.sum())
    ic = rank_ic_series(values[mask][None, :], labels[mask][None, :])[0] if n >= 3 else np.nan
    return dict(labeled_signals=n, labeled_support_sha256=_clock_digest(times, mask),
                prediction_rows=int(prediction_mask.sum()), prediction_support_sha256=prediction_sha,
                intraday_rank_ic=float(ic) if np.isfinite(ic) else None)


def _candidate_sets(candidates):
    return candidates if isinstance(candidates, dict) else dict.fromkeys(SYMBOLS, candidates)


def _day_results(sessions, candidates, maker, details=None):
    _validate_pair(sessions)
    candidate_sets = _candidate_sets(candidates)
    first, second = [sessions[symbol] for symbol in SYMBOLS]
    valid_books = first.features["book_valid"].to_numpy() & second.features["book_valid"].to_numpy()
    times = first._clock.decision
    decision_mask = valid_books & (times < first._clock.cutoff)
    decision_rows = int(decision_mask.sum())
    decision_sha = _clock_digest(times, decision_mask)
    results = {}
    for session, peer in ((first, second), (second, first)):
        candidates = candidate_sets[session.symbol]
        if not decision_rows:
            results[session.symbol] = dict(status="no_eligible_decisions", common_signals=0, decision_rows=0,
                                           decision_support_sha256=decision_sha,
                                           unavailable_candidates=[c.id for c in candidates], candidates={})
            continue
        expressions = [candidate.expression for candidate in candidates]
        values = _evaluate_targets(_peer_features(session, peer), session.symbol, expressions)
        evidence = _prepare_evidence(session, maker, 500_000) if maker is not None else None
        labels = session.labels["future_mid_return_bps"].to_numpy()
        prediction_mask = decision_mask & np.isfinite(labels)
        prediction_sha = _clock_digest(times, prediction_mask)
        day = {}
        missing = []
        for candidate, value in zip(candidates, values):
            # Missing inputs hold only this candidate. Labels are never a trading gate.
            signal_mask = decision_mask & np.isfinite(value)
            signal = np.where(signal_mask, value, np.nan)
            signal_rows = int(signal_mask.sum())
            runner = (_MarketReplay(session, details is not None) if maker is None
                      else _PassiveReplay(session, maker, evidence, details is not None))
            report = runner.run(candidate.expression, signal)
            keys = ("return_bps", "max_drawdown_bps", "traded_notional", "fees", "ending_shares", "flat_at_end")
            day[candidate.id] = {key: report[key] for key in keys}
            status = "ok" if report["flat_at_end"] else "residual_inventory"
            if not signal_rows:
                status = "no_signals"
                missing.append(candidate.id)
            day[candidate.id].update(
                status=status, fills=len(report["fills"]), orders=len(report["orders"]), signal_rows=signal_rows,
                decision_rows=decision_rows, decision_support_sha256=decision_sha,
                signal_support_sha256=_clock_digest(times, signal_mask),
                **_diagnostics(signal, labels, times, prediction_mask, prediction_sha),
            )
            if details is not None:
                location = detail_path(details, session.day.isoformat(), session.symbol, candidate.id)
                day[candidate.id]["detail_artifacts"] = write_details(location, report, value, labels, decision_mask)
        results[session.symbol] = dict(status="ok", common_signals=decision_rows, decision_rows=decision_rows,
                                       decision_support_sha256=decision_sha, unavailable_candidates=missing,
                                       candidates=day)
    return results


def _prepare_pair(day, pair, market, execution):
    return {symbol: prepare_mbo_session(paths["mbo"], day, symbol, config=execution, market=market,
                                         reference=paths["reference"], status_path=paths.get("status_path"))
            for symbol, paths in pair.items()}


def _run_day(day, partition, pair, candidates, market, execution, maker, quality_floor, match_floor,
             *, details=None, prepare=_prepare_pair):
    started = perf_counter()
    versions = _input_versions(pair)
    report = dict(day=day.isoformat(), partition=partition, inputs=versions)
    try:
        sessions = prepare(day, pair, market, execution)
    except (ValueError, FileNotFoundError) as exc:
        report.update(status="session_input_error", reason=str(exc))
        return report
    if versions != _input_versions(pair):
        raise ValueError(f"inputs changed while preparing paired session {day}")
    loaded = perf_counter()
    report["quality"] = {symbol: session.quality for symbol, session in sessions.items()}
    opened, closed = _bounds(day)
    seconds = (closed - opened) // NS_PER_SECOND
    failures = {}
    for symbol, session in sessions.items():
        reconciliation = session.quality["bbo_reconciliation"]
        joint_fraction = reconciliation["joint_valid_rows"] / seconds
        match = reconciliation["exact_fraction"]
        if joint_fraction < quality_floor or match is None or match < match_floor:
            failures[symbol] = dict(joint_fraction=joint_fraction, match=match)
    if failures:
        report.update(status="book_reconciliation_failed", reason=failures)
    else:
        report.update(status="prepared", symbols=_day_results(sessions, candidates, maker, details))
    if versions != _input_versions(pair):
        raise ValueError(f"inputs changed while evaluating paired session {day}")
    report["timing_seconds"] = {"prepare": loaded - started, "evaluate": perf_counter() - loaded}
    return report


def _aggregate(days, candidates):
    candidate_sets = _candidate_sets(candidates)
    tables, choices, rank_choices = {}, {}, {}
    for partition in PARTITIONS:
        rows = [day for day in days if day["partition"] == partition]
        tables[partition] = {}
        usable = [day for day in rows if all(side.get("status") == "ok" for side in
                                           (day.get("symbols", {}).get(symbol, {}) for symbol in SYMBOLS))]
        for symbol in SYMBOLS:
            candidates_summary = {}
            candidates_for_symbol = candidate_sets[symbol]
            by_candidate = {}
            for candidate in candidates_for_symbol:
                points = {day["day"]: day["symbols"][symbol]["candidates"][candidate.id] for day in usable}
                by_candidate[candidate.id] = {date: point for date, point in points.items() if point["status"] == "ok"}
            for candidate in candidates_for_symbol:
                by_date = by_candidate[candidate.id]
                points = list(by_date.values())
                returns = [point["return_bps"] for point in points]
                ranks = [point["intraday_rank_ic"] for point in points if point["intraday_rank_ic"] is not None]
                metric = dict(mean_net_bps=mean(returns) if returns else None,
                              worst_day_net_bps=min(returns) if returns else None,
                              mean_intraday_rank_ic=mean(ranks) if ranks else None, rank_ic_days=len(ranks),
                              median_intraday_rank_ic=median(ranks) if ranks else None,
                              positive_rank_ic_days=sum(value > 0 for value in ranks),
                              replay_days=list(by_date), labeled_signals=sum(p["labeled_signals"] for p in points),
                              prediction_rows=sum(p["prediction_rows"] for p in points),
                              full_prediction_days=sum(p["labeled_support_sha256"] == p["prediction_support_sha256"]
                                                       for p in points),
                              labeled_support_by_day={date: p["labeled_support_sha256"] for date, p in by_date.items()},
                              fills=sum(point["fills"] for point in points),
                              fees=sum(point["fees"] for point in points))
                if candidate.baseline is not None:
                    reference = by_candidate[candidate.baseline]
                    comparisons = [(point, reference[date]) for date, point in by_date.items() if date in reference]
                    diff = [point["return_bps"] - base["return_bps"] for point, base in comparisons]
                    ic_diff = [point["intraday_rank_ic"] - base["intraday_rank_ic"]
                               for point, base in comparisons
                               if (point["labeled_support_sha256"] == base["labeled_support_sha256"]
                                   and point["intraday_rank_ic"] is not None and base["intraday_rank_ic"] is not None)]
                    metric.update(baseline=candidate.baseline, paired_mean_delta_bps=mean(diff) if diff else None,
                                  paired_net_days=len(diff), positive_delta_days=sum(value > 0 for value in diff),
                                  paired_mean_rank_ic_delta=mean(ic_diff) if ic_diff else None,
                                  paired_rank_ic_days=len(ic_diff),
                                  positive_rank_ic_delta_days=sum(value > 0 for value in ic_diff))
                candidates_summary[candidate.id] = metric
            excluded = {}
            for day in rows:
                if day not in usable:
                    reason = day.get("symbols", {}).get(symbol, {}).get("status", day["status"])
                    excluded[day["day"]] = "peer_session_incomplete" if reason == "ok" else reason
            tables[partition][symbol] = dict(
                days=[day["day"] for day in usable], excluded_days=excluded, candidates=candidates_summary,
                decision_support_by_day={day["day"]: day["symbols"][symbol]["decision_support_sha256"] for day in usable},
            )
            if partition == "validation":
                usable_net = {key: metric["mean_net_bps"] for key, metric in candidates_summary.items()
                              if usable and len(metric["replay_days"]) == len(usable)}
                choices[symbol] = max(usable_net, key=usable_net.get) if usable_net else None
                usable_ranks = {key: metric["mean_intraday_rank_ic"] for key, metric in candidates_summary.items()
                                if usable and metric["rank_ic_days"] == metric["full_prediction_days"] == len(usable)}
                rank_choices[symbol] = max(usable_ranks, key=usable_ranks.get) if usable_ranks else None
    selected = {symbol: tables["holdout"][symbol]["candidates"].get(choice)
                for symbol, choice in choices.items()}
    selected_rank = {symbol: tables["holdout"][symbol]["candidates"].get(choice)
                     for symbol, choice in rank_choices.items()}
    return {"partitions": tables, "validation_choice": choices, "selected_holdout": selected,
            "validation_rank_ic_choice": rank_choices, "rank_ic_selected_holdout": selected_rank}


def _seal_validation(path, reports, candidates):
    metrics = _aggregate(reports, candidates)
    choices = metrics["validation_choice"]
    if any(choice is None for choice in choices.values()):
        if path.exists():
            raise ValueError("sealed validation evidence is no longer eligible")
        return False
    snapshots = [day for day in reports if day["partition"] == "validation"]
    frozen = dict(choice=choices, rank_ic_choice=metrics["validation_rank_ic_choice"],
                  dates={symbol: metrics["partitions"]["validation"][symbol]["days"]
                                        for symbol in SYMBOLS},
                  evidence_sha256=hashlib.sha256(json.dumps(snapshots, sort_keys=True).encode()).hexdigest())
    if path.exists():
        if _read_json(path) != frozen:
            raise ValueError("sealed validation evidence changed; choose a new output directory")
    else:
        atomic_json(path, frozen)
    return True


class _PairProtocol:
    def __init__(self, manifest_path, plan):
        self.dates = plan["dates"]
        self.days = _partition_days(plan)
        self.inputs = _input_paths(_read_json(manifest_path), manifest_path.parent)
        missing = [day.isoformat() for day, _ in self.days if day not in self.inputs]
        if missing:
            raise ValueError(f"plan dates absent from paired manifest: {missing}")
        self.market = MboConfig(**plan.get("market", {}))
        self.execution = IntradayConfig(**plan.get("execution", {}))
        self.mode = plan.get("mode", "active")
        if self.mode not in {"active", "passive"}:
            raise ValueError("mode must be active or passive")
        self.maker = PassiveConfig(**plan.get("maker", {})) if self.mode == "passive" else None
        self.quality_floor = float(plan.get("min_joint_fraction", 0.98))
        self.match_floor = float(plan.get("min_exact_fraction", 0.995))
        if not 0 <= self.quality_floor <= 1 or not 0 <= self.match_floor <= 1:
            raise ValueError("reconciliation thresholds must be between zero and one")

    def provenance(self):
        return dict(venue=XNAS, implementation_sha256=_implementation_digest(), mode=self.mode, cohort_policy=COHORT_POLICY,
                    market=asdict(self.market), execution=asdict(self.execution),
                    maker=asdict(self.maker) if self.maker else None,
                    min_joint_fraction=self.quality_floor, min_exact_fraction=self.match_floor, dates=self.dates,
                    inputs={day.isoformat(): _input_versions(self.inputs[day]) for day, _ in self.days})

    def run_day(self, day, partition, candidates, **kwargs):
        return _run_day(day, partition, self.inputs[day], candidates, self.market, self.execution, self.maker,
                        self.quality_floor, self.match_floor, **kwargs)


def run_pair_research(manifest_path, plan_path, output_path):
    """Run or resume a frozen paired study; choose candidates only on validation dates."""
    manifest_path, plan_path, output = map(Path, (manifest_path, plan_path, output_path))
    plan = _read_json(plan_path)
    protocol = _PairProtocol(manifest_path, plan)
    candidates = _read_candidates(plan)
    frozen = dict(protocol.provenance(), candidates=[asdict(candidate) for candidate in candidates])
    input_versions = frozen["inputs"]
    output.mkdir(parents=True, exist_ok=True)
    with (output / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(f"a paired run already owns {output}") from exc
        if (output / "protocol.json").exists():
            raise ValueError("this directory contains a staged MCP study; use a separate one-shot output directory")
        run_plan = output / "plan.json"
        if run_plan.exists():
            if _read_json(run_plan) != frozen:
                raise ValueError("output contains a different frozen plan; choose a new output directory")
        else:
            atomic_json(run_plan, frozen)
        daily = output / "days"
        daily.mkdir(exist_ok=True)
        reports = []
        selection_path = output / "validation_selection.json"
        holdout_started = False
        for day, partition in protocol.days:
            if _implementation_digest() != frozen["implementation_sha256"]:
                raise ValueError("research implementation changed after freezing the plan")
            if partition == "holdout" and not holdout_started:
                if not _seal_validation(selection_path, reports, candidates):
                    break
                holdout_started = True
            expected_inputs = input_versions[day.isoformat()]
            if _input_versions(protocol.inputs[day]) != expected_inputs:
                raise ValueError(f"source inputs for {day} changed after freezing the plan")
            path = daily / f"{day}.json"
            report = _read_json(path) if path.is_file() else None
            sealed = selection_path.exists() and partition != "holdout"
            if report is None and sealed:
                raise ValueError(f"sealed research evidence for {day} is missing")
            if report is None or (report["status"] == "session_input_error" and not sealed):
                log.info("paired session %s (%s)", day, partition)
                report = protocol.run_day(day, partition, candidates)
                if report["inputs"] != expected_inputs:
                    raise ValueError(f"source inputs for {day} changed during evaluation")
                if _implementation_digest() != frozen["implementation_sha256"]:
                    raise ValueError("research implementation changed during evaluation")
                atomic_json(path, report)
            elif report["inputs"] != expected_inputs:
                raise ValueError(f"daily report for {day} has different frozen inputs")
            if report["day"] != day.isoformat() or report["partition"] != partition:
                raise ValueError(f"daily report does not match the plan for {day}")
            reports.append(report)
        result = _aggregate(reports, candidates)
        result.update(venue=XNAS, mode=protocol.mode, cohort_policy=COHORT_POLICY,
                      daily_reports=len(reports), holdout_started=holdout_started)
        atomic_json(output / "summary.json", result)
        return result
