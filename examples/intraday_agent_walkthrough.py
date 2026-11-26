"""Connect a scripted external agent to real-data QQQ/SPY Assay tools over MCP."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import timedelta
from pathlib import Path
from time import perf_counter

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from assay.agent import atomic_json
from mcp_research_walkthrough import unpack


DEMO_DATES = {
    "development": ["2025-01-06", "2025-03-05", "2025-05-05", "2025-07-03", "2025-09-04"],
    "validation": ["2025-10-03", "2025-11-05", "2025-12-03", "2026-01-06", "2026-02-04", "2026-03-04"],
    "holdout": ["2026-04-06", "2026-04-17", "2026-05-05", "2026-05-18", "2026-06-03", "2026-06-16", "2026-07-06"],
}


def prepare_demo(data, output):
    roots = {"mbo": data / "mbo", "bbo-1s": data / "equity" / "XNAS.ITCH" / "bbo-1s"}
    sessions = []
    for dates in DEMO_DATES.values():
        for day in dates:
            session = {"day": day}
            for symbol in ("QQQ", "SPY"):
                files = {schema: (root / symbol / f"{day}.dbn.zst").resolve() for schema, root in roots.items()}
                for path in files.values():
                    if not path.is_file():
                        raise FileNotFoundError(path)
                session[symbol] = {schema: str(path) for schema, path in files.items()}
            sessions.append(session)
    protocol = dict(dates=DEMO_DATES, mode="active", min_joint_fraction=0.98, min_exact_fraction=0.995,
                    execution=dict(initial_cash=10_000, max_shares=10, cost_bps=1, latency_ms=20),
                    market=dict(grid_ms=1000, window_ms=5000, horizon_ms=5000, depth=5,
                                feed_latency_ms=5, receipt_latency_ms=25))
    output.mkdir(parents=True, exist_ok=True)
    manifest_path, protocol_path = output / "inputs.json", output / "protocol.json"
    for path, contents in ((manifest_path, dict(venue="XNAS.ITCH", sessions=sessions)), (protocol_path, protocol)):
        if path.exists():
            if json.loads(path.read_text(encoding="utf-8")) != contents:
                raise ValueError(f"demo configuration changed, use a different output directory: {path}")
        else:
            atomic_json(path, contents)
    return manifest_path, protocol_path


def proposal_batch():
    sizes = "bid_size+ask_size"
    passive = "book_passive_flow(bid_add_shares_window,ask_add_shares_window,bid_cancel_shares_window,ask_cancel_shares_window)"
    peer = "book_passive_flow(peer_bid_add_shares_window,peer_ask_add_shares_window,peer_bid_cancel_shares_window,peer_ask_cancel_shares_window)"
    trade = "where(buy_shares_window+sell_shares_window>0,trade_imbalance_window,0)"
    return [
        {"id": "flat", "expression": "0"},
        {"id": "l1_depth", "expression": "book_imbalance(bid_size,ask_size)"},
        {"id": "own_ofi", "expression": f"safe_div(book_ofi_window,abs(book_ofi_window)+{sizes})"},
        {"id": "own_passive_flow", "expression": passive, "baseline": "own_ofi"},
        {"id": "peer_confirmed_passive_flow", "expression": f"where(({passive})*({peer})>0,{passive},0)",
         "baseline": "own_passive_flow"},
        {"id": "passive_absorption", "expression": f"where(({passive})*({trade})<0,({passive})*abs({trade}),0)",
         "baseline": "own_passive_flow"},
    ]


async def run(manifest, protocol, output, proposals=None, *, development_only=False):
    output.mkdir(parents=True, exist_ok=True)
    params = StdioServerParameters(command=sys.executable, args=[
        "-m", "assay.mcp.intraday", "--manifest", str(manifest.resolve()),
        "--protocol", str(protocol.resolve()), "--output", str(output.resolve() / "study"),
    ], env={name: os.environ[name] for name in ("PYTHONPATH", "LD_PRELOAD", "POLARS_MAX_THREADS")
            if name in os.environ})
    path = output / "agent-trace.json"
    trace = ({"proposal_source": "scripted external MCP client", "candidates": proposal_batch()}
             if proposals is None else {"proposal_source": "external candidate file", "candidates": proposals})
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            trace["tools"] = [tool.name for tool in (await session.list_tools()).tools]
            trace["schema"] = unpack(await session.call_tool("assay_intraday_schema", {}))
            trace["future_field_check"] = unpack(await session.call_tool("assay_intraday_validate", {
                "expression": "future_mid_return_bps",
            }))
            if trace["future_field_check"]["valid"]:
                raise RuntimeError("a future return was admitted as a factor input")
            atomic_json(path, trace)
            started = perf_counter()
            timeout = timedelta(hours=1)
            development = unpack(await session.call_tool("assay_intraday_evaluate", {"candidates": trace["candidates"]},
                                                         read_timeout_seconds=timeout))
            trace["development"] = development
            atomic_json(path, trace)
            if not development_only:
                trace["validation"] = unpack(await session.call_tool("assay_intraday_validate_batch", {
                    "experiment_id": development["experiment_id"],
                }, read_timeout_seconds=timeout))
                trace["selection"] = unpack(await session.call_tool("assay_intraday_lock", {}))
                atomic_json(path, trace)
                trace["holdout"] = unpack(await session.call_tool("assay_intraday_reveal", {},
                                                                  read_timeout_seconds=timeout))
            trace["mcp_evaluation_seconds"] = perf_counter() - started
            atomic_json(path, trace)
    return trace


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, help="prepare the fixed demo from an archive with mbo/ and equity/")
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--protocol", type=Path)
    parser.add_argument("--candidates", type=Path, help="candidate list from an external agent")
    parser.add_argument("--development-only", action="store_true", help="leave validation and holdout closed")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.data_root is not None and args.manifest is None and args.protocol is None:
        args.manifest, args.protocol = prepare_demo(args.data_root, args.output)
    elif args.data_root is not None or args.manifest is None or args.protocol is None:
        parser.error("use either --data-root or both --manifest and --protocol")
    proposals = json.loads(args.candidates.read_text(encoding="utf-8")) if args.candidates is not None else None
    result = asyncio.run(run(args.manifest, args.protocol, args.output, proposals,
                             development_only=args.development_only))
    count = sum(result[phase]["daily_reports"] for phase in ("development", "validation", "holdout") if phase in result)
    print(f"Evaluated {count} paired sessions. Results are under {args.output / 'study'}.")
