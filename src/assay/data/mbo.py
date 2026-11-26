"""Streaming single-instrument XNAS.ITCH MBO ingestion and book sampling."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import shutil
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import polars as pl

from assay.data.intraday import NS_PER_SECOND, _bounds


PRICE_SCALE = 1_000_000_000
XNAS = "XNAS.ITCH"
MBO_DTYPE = np.dtype([
    ("length", "u1"), ("rtype", "u1"), ("publisher_id", "<u2"), ("instrument_id", "<u4"),
    ("ts_event", "<u8"), ("order_id", "<u8"), ("price", "<i8"), ("size", "<u4"),
    ("flags", "u1"), ("channel_id", "u1"), ("action", "S1"), ("side", "S1"),
    ("ts_recv", "<u8"), ("ts_in_delta", "<i4"), ("sequence", "<u4"),
])
TRADE_FIELDS = ["event_ns", "receive_ns", "sequence", "price_int", "shares", "side", "flags"]
SAMPLE_FIELDS = ["sample_ns", "valid", "quote_ns", "epoch", "ofi", "updates", "buy", "sell", "unknown",
                 "bid_add", "ask_add", "bid_cancel", "ask_cancel"]


@dataclass(frozen=True)
class BookSamples:
    time_ns: np.ndarray
    state: np.ndarray  # (sample, SAMPLE_FIELDS)
    levels: np.ndarray  # (sample, side [bid, ask], level, [price_int, shares, orders, generation])
    trades: pl.DataFrame
    quality: dict
    queue_events: np.ndarray | None = None


@lru_cache(maxsize=1)
def _compiled_xnas(compiler: str, source: bytes):
    workspace = TemporaryDirectory(prefix="assay-xnas-kernel-")
    compilation_input = Path(workspace.name) / "xnas_book.cpp"
    executable = compilation_input.with_name("replay")
    try:
        compilation_input.write_bytes(source)
        build = subprocess.run([compiler, "-O3", "-std=c++17", str(compilation_input), "-o", str(executable)],
                               capture_output=True, text=True)
        if build.returncode:
            raise ValueError(f"could not build XNAS replay: {build.stderr.strip()}")
    except BaseException:
        workspace.cleanup()
        raise
    return workspace, executable


def _run_xnas(chunks: Iterable[np.ndarray], query_ns: np.ndarray, open_ns: int, close_ns: int,
              depth: int, *, queue_requests: np.ndarray | None = None,
              max_queue_age_ns: int = 0) -> BookSamples:
    """Decode and reconstruct one input stream without materializing the event tape in RAM."""
    if sys.byteorder != "little":
        raise ValueError("XNAS MBO replay requires a little-endian host")
    compiler = shutil.which("c++")
    if compiler is None:
        raise ValueError("XNAS MBO replay requires a C++17 compiler available as c++")
    source = Path(__file__).with_name("_xnas_book.cpp").read_bytes()
    _workspace, executable = _compiled_xnas(compiler, source)  # keep the compiled file alive through replay
    query_ns = np.unique(np.asarray(query_ns, dtype="<i8"))
    with TemporaryDirectory(prefix="assay-xnas-") as directory:
        temp = Path(directory)
        query = temp / "query"
        trades_path = temp / "trades"
        queue_path = temp / "queue-events"
        query_ns.tofile(query)
        with (temp / "samples").open("w+b") as samples, (temp / "stderr").open("w+b") as errors:
            command = [str(executable), str(query), str(len(query_ns)), str(open_ns), str(close_ns),
                       str(depth), str(trades_path)]
            if queue_requests is not None:
                requests_path = temp / "queue-requests"
                np.asarray(queue_requests, dtype="<i8").reshape(-1, 4).tofile(requests_path)
                command += [str(requests_path), str(len(queue_requests)), str(queue_path), str(max_queue_age_ns)]
            instrument = None
            with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=samples, stderr=errors) as worker:
                try:
                    for chunk in chunks:
                        if chunk.dtype != MBO_DTYPE:
                            raise ValueError(f"unexpected Databento MBO layout: {chunk.dtype}")
                        if chunk.size and instrument is None:
                            instrument = int(chunk["instrument_id"][0])
                        worker.stdin.write(memoryview(np.ascontiguousarray(chunk)).cast("B"))
                    worker.stdin.close()
                except BrokenPipeError:
                    pass
                except BaseException:
                    worker.kill()
                    raise
                status = worker.wait()
            errors.seek(0)
            diagnostic = errors.read().decode().strip()
            if status:
                raise ValueError(f"XNAS book reconstruction failed: {diagnostic}")
            quality = json.loads(diagnostic)
            quality.update(instrument_id=instrument, dataset=XNAS, kernel_sha256=hashlib.sha256(source).hexdigest())
            samples.seek(0)
            header = len(SAMPLE_FIELDS)
            sampled = np.fromfile(samples, dtype="<i8").reshape(len(query_ns), header + 8 * depth)
            trades = np.fromfile(trades_path, dtype="<i8").reshape(-1, len(TRADE_FIELDS))
            queue_events = None if queue_requests is None else np.fromfile(queue_path, dtype="<i8").reshape(-1, 6)

    if not np.array_equal(sampled[:, 0], query_ns):
        raise ValueError("XNAS replay emitted an unexpected sample clock")
    tape = pl.DataFrame(trades, schema=TRADE_FIELDS, orient="row").with_columns(
        (pl.col("price_int") / PRICE_SCALE).alias("price"),
        pl.col("side").replace_strict({ord("B"): "buy", ord("A"): "sell", ord("N"): "unknown"}),
    )
    return BookSamples(query_ns, sampled[:, :header], sampled[:, header:].reshape(-1, 2, depth, 4),
                       tape, quality, queue_events)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(8 * 2**20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_identity(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _unchanged_source_digest(path, identity):
    digest = _sha256(path)
    if _source_identity(path) != identity:
        raise ValueError(f"DBN file changed during reconstruction: {path}")
    return digest


def _open_dbn(path, symbol, schema, day):
    try:
        import databento
    except ImportError as exc:
        raise ValueError("install assay[intraday] to read Databento DBN files") from exc

    store = databento.DBNStore.from_file(path)
    md = store.metadata
    if md.dataset != XNAS or str(md.schema) != schema:
        raise ValueError(f"expected {XNAS} {schema}, got {md.dataset} {md.schema}")
    if list(md.symbols) != [symbol] or str(md.stype_in) != "raw_symbol":
        raise ValueError(f"DBN metadata must bind the single raw symbol {symbol!r}")
    open_ns, close_ns = _bounds(day)
    if md.start > open_ns or (md.end is not None and md.end < close_ns):
        raise ValueError("DBN request metadata does not cover the regular session")
    return store


def reconstruct_xnas(path: str | Path, day: dt.date, symbol: str, query_ns: np.ndarray,
                     *, depth: int = 5, chunk_rows: int = 500_000,
                     queue_requests: np.ndarray | None = None, max_queue_age_ns: int = 0) -> BookSamples:
    """Replay a local single-symbol XNAS MBO archive at sorted unique receive-time cutoffs."""
    if not 1 <= depth <= 10 or chunk_rows < 1:
        raise ValueError("depth must be 1–10 and chunk_rows must be positive")
    path = Path(path)
    stat = _source_identity(path)
    store = _open_dbn(path, symbol, "mbo", day)
    open_ns, close_ns = _bounds(day)
    output = _run_xnas(store.to_ndarray(count=chunk_rows), query_ns, open_ns, close_ns, depth,
                       queue_requests=queue_requests, max_queue_age_ns=max_queue_age_ns)
    output.quality.update(path=str(path), sha256=_unchanged_source_digest(path, stat))
    return output


def read_xnas_reference(path: str | Path, day: dt.date, symbol: str) -> tuple[np.ndarray, dict]:
    """Load same-venue reference quotes, preserving provider quality and integer prices."""
    path = Path(path)
    stat = _source_identity(path)
    store = _open_dbn(path, symbol, "bbo-1s", day)
    records = store.to_ndarray()
    open_ns, close_ns = _bounds(day)
    mask = (records["ts_recv"] > open_ns) & (records["ts_recv"] <= close_ns)
    records = records[mask]
    if not records.size:
        raise ValueError("XNAS BBO reference has no regular-session intervals")
    ids = np.unique(records["instrument_id"])
    if len(ids) != 1:
        raise ValueError("XNAS BBO reference has multiple instruments")
    times = records["ts_recv"].astype(np.int64)
    if (np.any(np.diff(times) <= 0) or np.any(times % NS_PER_SECOND)):
        raise ValueError("expected increasing second endpoints in XNAS BBO reference")
    cols = ["ts_recv", "bid_px_00", "bid_sz_00", "ask_px_00", "ask_sz_00", "flags"]
    values = np.column_stack([records[name].astype(np.int64) for name in cols])
    return values, {"path": str(path), "sha256": _unchanged_source_digest(path, stat), "instrument_id": int(ids[0])}


def compare_xnas_bbo(samples: BookSamples, reference: np.ndarray) -> dict:
    """Compare end-of-interval venue price and displayed size, with counts by mismatch reason."""
    idx = np.searchsorted(samples.time_ns, reference[:, 0] - 1)
    present = (idx < len(samples.time_ns)) & (
        samples.time_ns[np.minimum(idx, len(samples.time_ns) - 1)] == reference[:, 0] - 1
    )
    if not np.all(present):
        raise ValueError("reconstruction is missing reference interval endpoints")
    prices = reference[:, [1, 3]]
    sizes = reference[:, [2, 4]]
    provider_valid = ((reference[:, 5] & (4 | 8)) == 0) & (
        (prices > 0) & (prices != np.iinfo(np.int64).max) & (sizes > 0)
    ).all(axis=1) & (prices[:, 0] <= prices[:, 1])
    replay_valid = samples.state[idx, 1].astype(bool)
    joint = provider_valid & replay_valid
    price_match = (samples.levels[idx, :, 0, 0] == prices).all(axis=1)
    size_match = (samples.levels[idx, :, 0, 1] == sizes).all(axis=1)
    valid_count, joint_count = int(provider_valid.sum()), int(joint.sum())
    exact = int(np.sum(joint & price_match & size_match))
    return dict(reference_rows=len(reference), valid_reference_rows=valid_count,
                invalid_reference_rows=len(reference) - valid_count, joint_valid_rows=joint_count,
                missing_replay_rows=valid_count - joint_count, exact_rows=exact,
                price_mismatch_rows=int(np.sum(joint & ~price_match)),
                size_only_mismatch_rows=int(np.sum(joint & price_match & ~size_match)),
                coverage=joint_count / valid_count if valid_count else None,
                exact_fraction=exact / joint_count if joint_count else None)
