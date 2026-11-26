"""Persistent development, validation, and one sealed holdout for local MCP."""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import re
from contextlib import contextmanager
from dataclasses import asdict, replace
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

import polars as pl

from assay.agent import atomic_json
from assay.data.mbo import _sha256, _source_identity
from assay.intraday_details import detail_path
from assay.intraday_pair import (
    COHORT_POLICY, PARTITIONS, SYMBOLS, Candidate, _PairProtocol, _aggregate, _candidate_sets, _input_versions,
    _prepare_pair, _read_json,
)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _read_receipt(path, key):
    receipt = _read_json(path)
    if receipt.get(key) != _digest({k: v for k, v in receipt.items() if k != key}):
        raise ValueError(f"published study evidence failed its checksum: {path.name}")
    return receipt


def _stage_request(phase, candidates, metadata, frozen):
    return _digest(dict(phase=phase, metadata=metadata, study_sha256=_digest(frozen),
                        candidates={symbol: [asdict(c) for c in group]
                                    for symbol, group in _candidate_sets(candidates).items()}))


def _publication(path, phase, candidates, frozen, **metadata):
    report = _read_receipt(path, "publication_sha256")
    if (report["phase"] != phase or report["stage_request_sha256"] != _stage_request(phase, candidates, metadata, frozen)
            or any(report.get(key) != value for key, value in metadata.items())):
        raise ValueError("published results belong to a different stage request")
    return report


@lru_cache(maxsize=32)
def _detail_checksum(path, identity):
    checksum = _sha256(path)
    if _source_identity(path) != identity:
        raise ValueError("detail artifact changed while verifying it")
    return checksum


class IntradayStudy:
    """Lock writes across servers and publish results only for a completed stage."""

    def __init__(self, manifest, settings, output):
        self.protocol = _PairProtocol(manifest, settings)
        self.output = output
        self.validation = output / "validation"
        self.holdout = output / "holdout"
        self.selection_path = output / "selection.json"
        self._cached_development = None

    def _provenance(self):
        return dict(self.protocol.provenance(), workflow_version=3,
                    workflow_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())

    @contextmanager
    def _locked(self):
        self.output.mkdir(parents=True, exist_ok=True)
        with (self.output / ".lock").open("a") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError("another operation is running for this study") from exc
            if (self.output / "plan.json").exists():
                raise ValueError("this directory already contains a one-shot study; use a new study directory")
            current = self._provenance()
            frozen = self.output / "protocol.json"
            if frozen.exists():
                saved = _read_json(frozen)
                study_id = saved.get("study_id", "")
                current["study_id"] = study_id
                if not isinstance(study_id, str) or not re.fullmatch(r"[0-9a-f]{32}", study_id) or saved != current:
                    raise ValueError("study protocol, implementation, or source file identities changed")
            else:
                current["study_id"] = uuid4().hex
                atomic_json(frozen, current)
            yield current

    def _development(self, experiment_id):
        if re.fullmatch(r"[0-9a-f]{64}", experiment_id) is None:
            raise ValueError("invalid development experiment ID")
        return self.output / "development" / experiment_id

    def _prepare_development(self, day, pair, market, execution):
        # Bound retained native samples to one paired day per server.
        identity = (day, _input_versions(pair))
        if self._cached_development is None or self._cached_development[0] != identity:
            self._cached_development = (identity, _prepare_pair(day, pair, market, execution))
        return self._cached_development[1]

    def _run_stage(self, phase, directory, candidates, frozen, **metadata):
        summary = directory / "summary.json"
        if summary.is_file():
            return _publication(summary, phase, candidates, frozen, **metadata)
        request_sha = _stage_request(phase, candidates, metadata, frozen)
        daily = directory / "days"
        daily.mkdir(parents=True, exist_ok=True)
        reports = []
        for day, partition in self.protocol.days:
            if partition != phase:
                continue
            key = day.isoformat()
            expected = frozen["inputs"][key]
            if _input_versions(self.protocol.inputs[day]) != expected:
                raise ValueError(f"source inputs for {key} changed during the study")
            path = daily / f"{key}.json"
            checkpoint = path.exists()
            if checkpoint:
                report = _read_receipt(path, "report_sha256")
                if report["stage_request_sha256"] != request_sha:
                    raise ValueError(f"checkpoint belongs to a different stage request for {key}")
            else:
                kwargs = {"details": directory}
                if phase == "development":
                    kwargs["prepare"] = self._prepare_development
                report = self.protocol.run_day(day, phase, candidates, **kwargs)
                # Do not publish an incomplete attempt. Already committed days
                # can be resumed by the identical request after recovery.
                if report["status"] == "session_input_error":
                    raise ValueError(f"{phase} session {key} could not be prepared: {report['reason']}")
            if (report["day"], report["partition"], report["inputs"]) != (key, phase, expected):
                raise ValueError(f"checkpoint inputs do not match the study for {key}")
            if report["status"] == "prepared":
                for symbol, group in _candidate_sets(candidates).items():
                    row = report["symbols"][symbol]
                    required = set() if row["status"] == "no_eligible_decisions" else {c.id for c in group}
                    if set(row["candidates"]) != required:
                        raise ValueError(f"checkpoint candidates do not match the study for {key} {symbol}")
            if not checkpoint:
                if dict(self._provenance(), study_id=frozen["study_id"]) != frozen:
                    raise ValueError("research implementation or inputs changed while evaluating the stage")
                report["stage_request_sha256"] = request_sha
                report["report_sha256"] = _digest(report)
                atomic_json(path, report)
            reports.append(report)
        if dict(self._provenance(), study_id=frozen["study_id"]) != frozen:
            raise ValueError("research implementation or inputs changed while evaluating the stage")
        metrics = _aggregate(reports, candidates)
        result = dict(phase=phase, cohort_policy=COHORT_POLICY, daily_reports=len(reports),
                      symbols=metrics["partitions"][phase],
                      daily_status={r["day"]: r["status"] for r in reports},
                      daily_evidence={r["day"]: r["report_sha256"] for r in reports},
                      stage_request_sha256=request_sha, **metadata)
        if phase == "validation":
            result["validation_choices"] = {"net_return": metrics["validation_choice"],
                                            "rank_ic": metrics["validation_rank_ic_choice"]}
        result["publication_sha256"] = _digest(result)
        atomic_json(summary, result)
        return result

    def develop(self, candidates):
        request = [asdict(candidate) for candidate in candidates]
        experiment_id = _digest(request)
        directory = self._development(experiment_id)
        with self._locked() as frozen:
            if (directory / "summary.json").is_file():
                return _publication(directory / "summary.json", "development", candidates, frozen,
                                    experiment_id=experiment_id)
            if (self.validation / "request.json").exists():
                raise ValueError("development is closed because a batch entered validation")
            directory.mkdir(parents=True, exist_ok=True)
            atomic_json(directory / "candidates.json", request)
            return self._run_stage("development", directory, candidates, frozen, experiment_id=experiment_id)

    def validate(self, experiment_id):
        directory = self._development(experiment_id)
        with self._locked() as frozen:
            if not (directory / "summary.json").is_file():
                raise ValueError("complete this development experiment before validating it")
            candidates = _read_json(directory / "candidates.json")
            if _digest(candidates) != experiment_id:
                raise ValueError("development candidate receipt does not match its experiment ID")
            items = [Candidate(**c) for c in candidates]
            _publication(directory / "summary.json", "development", items, frozen, experiment_id=experiment_id)
            request = {"experiment_id": experiment_id, "candidates": candidates}
            path = self.validation / "request.json"
            if path.exists():
                if _read_json(path) != request:
                    raise ValueError("this study has already committed a different batch to validation")
            else:
                self.validation.mkdir(parents=True, exist_ok=True)
                atomic_json(path, request)
            self._cached_development = None
            return self._run_stage("validation", self.validation, items, frozen, experiment_id=experiment_id)

    def _validation_evidence(self, frozen):
        path = self.validation / "summary.json"
        if not path.is_file():
            raise ValueError("validation must complete before candidates can be locked")
        request = _read_json(self.validation / "request.json")
        summary = _publication(path, "validation", [Candidate(**c) for c in request["candidates"]], frozen,
                               experiment_id=request["experiment_id"])
        days = [_read_receipt(self.validation / "days" / f"{date}.json", "report_sha256")
                for date in self.protocol.dates["validation"]]
        if (_digest(request["candidates"]) != request["experiment_id"] or
                summary["daily_evidence"] != {r["day"]: r["report_sha256"] for r in days}):
            raise ValueError("validation evidence does not match its candidate receipt")
        return request, summary, _digest([request, summary, days])

    def lock(self, objective):
        with self._locked() as frozen:
            request, summary, evidence = self._validation_evidence(frozen)
            choices = summary["validation_choices"].get(objective)
            if not choices or any(choices[symbol] is None for symbol in SYMBOLS):
                raise ValueError("validation has no eligible choice for this objective")
            candidates = {c["id"]: Candidate(**c) for c in request["candidates"]}
            held = {}
            for symbol in SYMBOLS:
                winner = candidates[choices[symbol]]
                held[symbol] = [asdict(winner)]
                if winner.baseline is not None:
                    # Only the winner and its direct comparison enter this ETF's holdout.
                    held[symbol].append(asdict(replace(candidates[winner.baseline], baseline=None)))
            selection = dict(experiment_id=request["experiment_id"], objective=objective, choices=choices,
                             validation_evidence_sha256=evidence, candidates_by_symbol=held)
            selection["selection_id"] = _digest(selection)
            if self.selection_path.exists():
                if _read_json(self.selection_path) != selection:
                    raise ValueError("the holdout selection is already locked")
            else:
                atomic_json(self.selection_path, selection)
            return selection

    def reveal(self):
        with self._locked() as frozen:
            if not self.selection_path.exists():
                raise ValueError("lock the validation selection before revealing the holdout")
            selection = _read_receipt(self.selection_path, "selection_id")
            if selection["validation_evidence_sha256"] != self._validation_evidence(frozen)[2]:
                raise ValueError("validation evidence changed after the selection was locked")
            candidates = {symbol: [Candidate(**c) for c in entries]
                          for symbol, entries in selection["candidates_by_symbol"].items()}
            return self._run_stage("holdout", self.holdout, candidates, frozen, selection=selection)

    def status(self):
        with self._locked():
            checked = (self.validation / "summary.json").is_file()
            validating = (self.validation / "request.json").is_file()
            locked = self.selection_path.is_file()
            revealed = (self.holdout / "summary.json").is_file()
            phase = ("revealed" if revealed else "locked" if locked else "validated" if checked
                     else "validating" if validating else "development")
            return dict(phase=phase, selection=_read_receipt(self.selection_path, "selection_id") if locked else None)

    def details(self, phase, day, symbol, candidate_id, kind, experiment_id=None, offset=0, limit=100,
                start_ns=None, end_ns=None):
        if phase not in PARTITIONS or symbol not in SYMBOLS or day not in self.protocol.dates[phase]:
            raise ValueError("date and symbol must belong to the requested study phase")
        if kind not in {"signals", "orders", "fills", "costs"} or offset < 0 or not 1 <= limit <= 200:
            raise ValueError("invalid detail kind or pagination (limit 1–200)")
        has_range = start_ns is not None or end_ns is not None
        if has_range and (kind == "costs" or not 0 <= (start_ns or 0) <
                          (end_ns if end_ns is not None else 2**63) <= 2**63):
            raise ValueError("invalid UTC nanosecond range; cost totals are available per day")
        if (phase == "development" and experiment_id is None) or (phase != "development" and experiment_id is not None):
            raise ValueError("provide an experiment ID only for development details")
        directory = self._development(experiment_id) if phase == "development" else self.output / phase
        with self._locked() as frozen:
            published = directory / "summary.json"
            if not published.is_file():
                raise ValueError(f"{phase} results have not been published")
            if phase == "holdout":
                selection = _read_receipt(self.selection_path, "selection_id")
                candidates = {s: [Candidate(**c) for c in group] for s, group in selection["candidates_by_symbol"].items()}
                summary = _publication(published, phase, candidates, frozen, selection=selection)
            else:
                request = (_read_json(directory / "request.json") if phase == "validation" else
                           {"experiment_id": experiment_id, "candidates": _read_json(directory / "candidates.json")})
                candidates = [Candidate(**c) for c in request["candidates"]]
                summary = _publication(published, phase, candidates, frozen, experiment_id=request["experiment_id"])
            report = _read_receipt(directory / "days" / f"{day}.json", "report_sha256")
            if (summary["daily_evidence"].get(day) != report["report_sha256"] or
                    summary["stage_request_sha256"] != report["stage_request_sha256"]):
                raise ValueError("daily details do not belong to the published stage")
            candidate = report.get("symbols", {}).get(symbol, {}).get("candidates", {}).get(candidate_id)
            if candidate is None or candidate_id not in {c.id for c in _candidate_sets(candidates)[symbol]}:
                raise ValueError("this candidate has no released details for the selected date and symbol")
            filename = "costs.json" if kind == "costs" else f"{kind}.parquet"
            path = detail_path(directory, day, symbol, candidate_id) / filename
            if _detail_checksum(path, _source_identity(path)) != candidate["detail_artifacts"].get(filename):
                raise ValueError("detail artifact does not match the published study checksum")
            if kind == "costs":
                return dict(rows=[_read_json(path)] if offset == 0 else [], next_offset=None)
            table = pl.scan_parquet(path)
            clock = {"signals": "ts_ns", "orders": "decision_ns", "fills": "fill_ns"}[kind]
            # Empty tables may contain only the stable order ID column.
            if has_range and clock in table.collect_schema():
                column = pl.col(clock)
                if start_ns is not None:
                    table = table.filter(column >= start_ns)
                if end_ns is not None and end_ns < 2**63:
                    table = table.filter(column < end_ns)
            rows = table.slice(offset, limit + 1).collect().to_dicts()
            return dict(rows=rows[:limit], next_offset=offset + limit if len(rows) > limit else None)
