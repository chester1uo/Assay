"""Local stdio MCP tools for a configured QQQ/SPY research study."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Literal

import anyio
from mcp.server.fastmcp import FastMCP

from assay.engine import ParseError, iter_fields, iter_ops, operator_schema, operators, parse
from assay.engine.ast import LitNode, OpNode
from assay.intraday_mbo import mbo_feature_fields
from assay.intraday_pair import COHORT_POLICY, Candidate, SYMBOLS, _read_candidates
from assay.intraday_study import IntradayStudy

HTTP_EXPRESSION_LIMITS = dict(max_chars=2048, max_nodes=128, max_window_rows=1200)


def _check_http_expression(node):
    pending = [node]
    count = 0
    while pending:
        item = pending.pop()
        count += 1
        if count > HTTP_EXPRESSION_LIMITS["max_nodes"]:
            raise ValueError(f"factor expressions must have at most {HTTP_EXPRESSION_LIMITS['max_nodes']} nodes")
        if not isinstance(item, OpNode):
            continue
        pending.extend(item.children)
        if item.op.startswith("ts_"):
            window = item.children[1 if item.op == "ts_quantile" else -1]
            value = window.value if isinstance(window, LitNode) else None
            limit = HTTP_EXPRESSION_LIMITS["max_window_rows"]
            if not isinstance(value, (int, float)) or not 0 <= value <= limit:
                raise ValueError(f"{item.op} requires a literal window of at most {limit} decision rows")


def build_server(manifest: Path, protocol: Path, output: Path, *,
                 output_for_request: Callable[[], Path] | None = None,
                 study_factory: type[IntradayStudy] = IntradayStudy) -> FastMCP:
    """Bind the data, clocks and one chronological study to operator-chosen paths."""
    manifest, protocol, output = (Path(path).resolve() for path in (manifest, protocol, output))
    settings = json.loads(protocol.read_text(encoding="utf-8"))
    if "candidates" in settings:
        raise ValueError("the intraday agent protocol must leave candidates to the caller")
    @lru_cache(maxsize=1)
    def study_for_path(path: Path) -> IntradayStudy:
        return study_factory(manifest, settings, path)

    own = mbo_feature_fields(study_for_path(output).protocol.market.depth)
    fields = frozenset((*own, *(f"peer_{name}" for name in own)))
    schema = {name: spec for name, spec in operator_schema().items()
              if operators.get(name).fn.__module__.startswith("assay.engine.operators.")}
    app = FastMCP("assay-intraday")
    replay_slot = anyio.CapacityLimiter(1)

    async def run_study(method, *args):
        path = output_for_request() if output_for_request else output

        def invoke():
            return method(study_for_path(path), *args)

        return await anyio.to_thread.run_sync(invoke, limiter=replay_slot)

    @app.tool()
    def assay_intraday_schema() -> dict[str, Any]:
        """Discover causal DSL inputs, venue clock and frozen experiment design."""
        return dict(symbols=SYMBOLS, venue="XNAS.ITCH", fields=sorted(fields), operators=schema,
                    protocol=settings, workflow_version=3, cohort_policy=COHORT_POLICY,
                    expression_limits=HTTP_EXPRESSION_LIMITS if output_for_request else None,
                    workflow=["assay_intraday_evaluate", "assay_intraday_validate_batch",
                              "assay_intraday_lock", "assay_intraday_reveal"],
                    logical_syntax="Comparisons bind before &&, then ||. Use !(...) to negate a comparison.",
                    factor_target="Scores in [-1,1] scale the position cap in replay.",
                    cohort="Decision times depend only on the clock and valid books from both ETFs. Missing scores hold. "
                           "Finite future labels define prediction eligibility, never trade eligibility. A paired Rank IC "
                           "delta requires identical scored prediction times.",
                    window="Window columns use window_ms. ts_* uses decision rows.",
                    peer="peer_ fields refer to the other ETF at the same decision time.")

    @app.tool()
    def assay_intraday_validate(expression: str) -> dict[str, Any]:
        """Check field and operator availability without reading any outcomes."""
        try:
            if output_for_request and len(expression) > HTTP_EXPRESSION_LIMITS["max_chars"]:
                raise ValueError(f"factor expressions must have at most {HTTP_EXPRESSION_LIMITS['max_chars']} characters")
            parsed = parse(expression)
            if output_for_request:
                _check_http_expression(parsed)
        except ParseError as exc:
            return dict(valid=False, error=exc.message, code=exc.code, span=exc.span)
        except (ValueError, OverflowError, RecursionError) as exc:
            return dict(valid=False, error=str(exc))
        unknown = iter_fields(parsed) - fields
        unsupported = iter_ops(parsed) - schema.keys()
        return dict(valid=not (unknown or unsupported), unknown_fields=sorted(unknown),
                    unsupported_operators=sorted(unsupported), expression_hash=parsed.struct_hash())

    @app.tool()
    async def assay_intraday_evaluate(candidates: list[Candidate]) -> dict[str, Any]:
        """Evaluate a candidate batch on development only. Repeat with revised candidates before validation."""
        if not 1 <= len(candidates) <= 32:
            raise ValueError("submit between 1 and 32 candidates in one batch")
        for candidate in candidates:
            if output_for_request and len(candidate.id) > 128:
                raise ValueError("candidate IDs must have at most 128 characters")
            validation = assay_intraday_validate(candidate.expression)
            if not validation["valid"]:
                raise ValueError(f"candidate {candidate.id!r}: {validation}")
        return await run_study(study_factory.develop, _read_candidates({"candidates": [asdict(c) for c in candidates]}))

    @app.tool()
    async def assay_intraday_validate_batch(experiment_id: str) -> dict[str, Any]:
        """Commit one completed development batch to validation and close development for this study."""
        return await run_study(study_factory.validate, experiment_id)

    @app.tool()
    async def assay_intraday_lock(objective: Literal["net_return", "rank_ic"] = "net_return") -> dict[str, Any]:
        """Lock each ETF's validation winner and any direct baseline under one selection objective."""
        return await run_study(IntradayStudy.lock, objective)

    @app.tool()
    async def assay_intraday_reveal() -> dict[str, Any]:
        """Reveal the fixed holdout once. A retry returns the existing publication instead of rerunning it."""
        return await run_study(study_factory.reveal)

    @app.tool()
    async def assay_intraday_status() -> dict[str, Any]:
        """Inspect the current study phase and locked selection."""
        return await run_study(IntradayStudy.status)

    @app.tool()
    async def assay_intraday_details(phase: Literal["development", "validation", "holdout"], day: str,
                               symbol: Literal["QQQ", "SPY"], candidate_id: str,
                               kind: Literal["signals", "orders", "fills", "costs"],
                               experiment_id: str | None = None, offset: int = 0, limit: int = 100,
                               start_ns: int | None = None, end_ns: int | None = None) -> dict[str, Any]:
        """Page through released details. Optional time bounds in UTC ns apply before pagination."""
        return await run_study(IntradayStudy.details, phase, day, symbol, candidate_id, kind, experiment_id,
                               offset, limit, start_ns, end_ns)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--protocol", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build_server(args.manifest, args.protocol, args.output).run(transport="stdio")


if __name__ == "__main__":
    main()
