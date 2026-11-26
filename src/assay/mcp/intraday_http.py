"""Authenticated HTTP transport for the fixed QQQ/SPY replay protocol."""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict
import fcntl
from hashlib import sha256
import os
from pathlib import Path
from shutil import disk_usage

import anyio
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse

from assay.api.auth import _presented, auth_enabled, resolve_user
from assay.api.deployment import DeploymentSettings
from assay.intraday_study import IntradayStudy, _digest
from assay.mcp.intraday import build_server
from assay.research_tenant import UNAUTHENTICATED, current_tenant, tenant_for_user

GIB = 1024**3
DEVELOPMENT_STORAGE_LIMIT = 4 * GIB
PUBLISHED_STORAGE_LIMIT = 6 * GIB
MIN_FREE_STORAGE = 10 * GIB


def _check_storage(root: Path, phase: str) -> None:
    if disk_usage(root).free < MIN_FREE_STORAGE:
        raise ValueError("The replay disk needs more free space before starting another run.")
    limit = DEVELOPMENT_STORAGE_LIMIT if phase == "development" else PUBLISHED_STORAGE_LIMIT
    used = 0
    for path in root.rglob("*"):
        try:
            used += path.stat().st_blocks * 512
        except FileNotFoundError:
            continue
    if used >= limit:
        raise ValueError("This replay deployment has reached its result storage limit.")


def _authorize(request: Request):
    presented = _presented(request.headers.get("x-api-key"), request.headers.get("authorization"))
    user = resolve_user(request, presented) if presented else None
    if user is None:
        raise HTTPException(401, "Send an Assay API key as Bearer or X-API-Key.", {"WWW-Authenticate": "Bearer"})
    if os.environ.get("ASSAY_AUTH_MODE", "").lower() == "portalq":
        from assay.api.portal import require

        profile = request.state.portalq_profile
        require(profile, "assay:read")
        require(profile, "assay:run")
        if "minute" not in profile["data_access"].get("market.equity", []):
            raise HTTPException(403, "Intraday equity data access is required.")
    return tenant_for_user(user) or "service"


def create_app() -> Starlette:
    if not auth_enabled():
        raise RuntimeError("the intraday HTTP endpoint requires Assay authentication")
    root = Path(os.environ["ASSAY_INTRADAY_STATE_DIR"]).resolve()
    manifest = Path(os.environ["ASSAY_INTRADAY_MANIFEST"])
    protocol = Path(os.environ["ASSAY_INTRADAY_PROTOCOL"])

    def account_output() -> Path:
        tenant = current_tenant.get()
        if tenant in (None, UNAUTHENTICATED):
            raise RuntimeError("intraday study requires an authenticated account")
        return root / sha256(tenant.encode()).hexdigest()

    @contextmanager
    def admit(phase, directory):
        root.mkdir(parents=True, exist_ok=True)
        with (root / ".replay.lock").open("a") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError("Another replay is running on this deployment.") from exc
            if not (directory / "summary.json").is_file():
                _check_storage(root, phase)
            yield

    class HostedStudy(IntradayStudy):
        def develop(self, candidates):
            experiment_id = _digest([asdict(candidate) for candidate in candidates])
            with admit("development", self._development(experiment_id)):
                return super().develop(candidates)

        def validate(self, experiment_id):
            with admit("validation", self.validation):
                return super().validate(experiment_id)

        def reveal(self):
            with admit("holdout", self.holdout):
                return super().reveal()

    server = build_server(manifest, protocol, root, output_for_request=account_output, study_factory=HostedStudy)
    server.settings.streamable_http_path = "/"
    server.settings.stateless_http = True
    server.settings.transport_security = DeploymentSettings.from_env().mcp_security()
    transport = server.streamable_http_app()

    @asynccontextmanager
    async def lifespan(_app):
        async with server.session_manager.run():
            yield

    async def authenticated(scope, receive, send):
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        request = Request(scope, receive)
        try:
            tenant = await anyio.to_thread.run_sync(_authorize, request)
        except HTTPException as exc:
            response = JSONResponse({"error": exc.detail}, status_code=exc.status_code, headers=exc.headers)
            await response(scope, receive, send)
            return
        token = current_tenant.set(tenant)
        try:
            await transport(scope, receive, send)
        finally:
            current_tenant.reset(token)

    app = Starlette(lifespan=lifespan)
    app.mount("/", authenticated)
    return app
