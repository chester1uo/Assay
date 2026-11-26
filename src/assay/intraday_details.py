"""Persist a paged research replay ledger and explicit execution benchmarks."""

from __future__ import annotations

import hashlib
import math

import numpy as np
import polars as pl

from assay.agent import atomic_json
from assay.data.io_utils import write_parquet_atomic
from assay.data.mbo import _sha256


def detail_path(stage, day, symbol, candidate):
    return stage / "details" / day / symbol / hashlib.sha256(candidate.encode()).hexdigest()


def _cost_rows(report):
    orders = {row["order_id"]: row for row in report["orders"]}
    rows = []
    for fill in report["fills"]:
        order = orders[fill["order_id"]]
        quantity, price = fill["filled_shares"], fill["price"]
        decision, arrival = order["decision_mid"], order["arrival_mid"]
        rows.append({**fill, "notional_dollars": abs(quantity * price),
                     "cash_delta_dollars": -quantity * price - fill["fees"],
                     "decision_mid": decision, "arrival_mid": arrival,
                     "cost_vs_arrival_mid_dollars": quantity * (price - arrival) if arrival is not None else None,
                     "arrival_move_dollars": (quantity * (arrival - decision)
                                              if arrival is not None and decision is not None else None)})
    return rows


def _cost_summary(report, fills):
    initial = report["config"]["initial_cash"]
    net = report["ending_equity"] - initial
    costs = dict(cash_start_dollars=initial, cash_end_dollars=report["ending_cash"],
                 equity_end_dollars=report["ending_equity"], position_end_shares=report["ending_shares"],
                 net_pnl_dollars=net, pnl_before_explicit_fees_dollars=net + report["fees"],
                 explicit_fees_dollars=report["fees"], turnover_dollars=report["traded_notional"],
                 order_count=len(report["orders"]), fill_count=len(fills))
    for name in ("cost_vs_arrival_mid_dollars", "arrival_move_dollars"):
        observed = [fill[name] for fill in fills if fill[name] is not None]
        costs[name] = sum(observed) if observed or not fills else None
        costs[name.removesuffix("_dollars") + "_observed_fills"] = len(observed)
    return costs


def write_details(path, report, raw, labels, decision_mask):
    """Commit per-candidate detail files before publishing the day report."""
    path.mkdir(parents=True, exist_ok=True)
    orders = report["orders"]
    fills = _cost_rows(report)
    submitted = {order["decision_ns"] for order in orders}
    prediction_mask = decision_mask & np.isfinite(labels)
    signals = pl.DataFrame(report["trace"], infer_schema_length=None).with_columns(
        pl.Series("raw_signal", [float(value) if math.isfinite(value) else None for value in raw], dtype=pl.Float64),
        pl.Series("common_support", decision_mask),
        pl.Series("decision_eligible", decision_mask),
        pl.Series("prediction_eligible", prediction_mask),
        pl.Series("prediction_scored", prediction_mask & np.isfinite(raw)),
        pl.Series("future_mid_return_bps", np.where(prediction_mask, labels, np.nan)).fill_nan(None),
        pl.Series("order_submitted", [row["ts_ns"] in submitted for row in report["trace"]]),
    )
    write_parquet_atomic(signals, path / "signals.parquet")
    for name, rows in (("orders", orders), ("fills", fills)):
        table = pl.DataFrame(rows, infer_schema_length=None) if rows else pl.DataFrame(schema={"order_id": pl.Int64})
        write_parquet_atomic(table, path / f"{name}.parquet")
    atomic_json(path / "costs.json", _cost_summary(report, fills))
    return {name: _sha256(path / name) for name in ("signals.parquet", "orders.parquet", "fills.parquet", "costs.json")}
