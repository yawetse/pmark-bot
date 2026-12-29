"""Staged read-only HTTP fixture, not the production backend."""
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import BoundedSemaphore

from fastapi import FastAPI, Header, Request
from fastapi.responses import HTMLResponse, JSONResponse

from app.db import DatabaseState, RepositoryRegistry
from app.domain import Environment
from app.services.auth_service import AuthService
from fixture_store import catalog, revision, display
from scanner_display_staging_mock import Group, validate_projection, render_document, Fixture

HERE = Path(__file__).resolve().parent
USER_PERMISSIONS = {"fixture-owner": {"production"}, "fixture-other": {"production"},
                    "fixture-denied-environment": {"development"}}
DENIED = {"detail": "Historical display unavailable"}


def assert_isolated_imports():
    assert not any(name == "app.main" or name.startswith((
        "app.services.execution", "app.services.exit_service", "app.services.runtime_status",
        "app.services.scanner_service", "app.services.reasoning", "app.services.strategy",
        "boto3", "botocore", "polymarket_us", "alpaca")) for name in sys.modules)


def make_auth(key):
    if len(key) < 32:
        raise ValueError("requires an explicit synthetic test signing key")
    auth = AuthService(allowed_usernames=set(USER_PERMISSIONS), signing_secret=key,
                       registry=RepositoryRegistry(DatabaseState()), token_ttl_seconds=60)
    assert_isolated_imports()
    return auth


class Boundary:
    def __init__(self, root, auth, *, timeout=8):
        self.root, self.auth, self.timeout = Path(root), auth, timeout
        self.slot = BoundedSemaphore(1)
        self.worker_starts = 0

    def read(self, env, label, rev, token):
        # Actual existing AuthService verifies signature, expiry and allowlist.
        result = self.auth.authorize_request(token, environment=Environment.PRODUCTION)
        if not result.authorized:
            return result.status_code, display.unavailable()
        # Only server-owned group scope and revision; no client IDs or object keys.
        group = catalog(self.root).get(label)
        if (group is None or group["owner"] != result.username
                or env != group["environment"]
                or env not in USER_PERMISSIONS.get(result.username, set())
                or rev != revision(label, group)
                or rev != group["revision"]):
            return 403, display.unavailable()
        if not self.slot.acquire(blocking=False):
            return 200, display.unavailable()
        try:
            self.worker_starts += 1
            env_vars = {k: os.environ[k] for k in ("PATH", "PYTHONPATH") if k in os.environ}
            env_vars.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", ARROW_NUM_THREADS="1",
                            PYTHONUNBUFFERED="1")
            try:
                p = subprocess.run([sys.executable, str(HERE / "worker.py"),
                                    str(self.root), label], capture_output=True, text=True,
                                   env=env_vars, timeout=self.timeout)
                if p.returncode or len(p.stdout.encode()) > 2 * 1024 * 1024:
                    return 200, display.unavailable()
                value = json.loads(p.stdout)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                return 200, display.unavailable()
            # Reject expired access or changed linked group after the worker.
            after = self.auth.authorize_request(token, environment=Environment.PRODUCTION)
            if not after.authorized:
                return after.status_code, display.unavailable()
            if catalog(self.root).get(label) != group:
                return 403, display.unavailable()
            g = Group(group["owner"], group["environment"], 1, tuple(group["ids"]), Fixture.COMPLETE)
            return 200, validate_projection(value, g)
        finally:
            self.slot.release()


def create_app(root, key, timeout=8):
    auth = make_auth(key)
    boundary = Boundary(root, auth, timeout=timeout)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.boundary = boundary
    app.state.auth = auth

    def response(environment, label, rev, authorization, kind, request):
        if request.query_params:
            return JSONResponse(DENIED, status_code=403)
        token = authorization.removeprefix("Bearer ") if authorization and authorization.startswith("Bearer ") else None
        status, value = boundary.read(environment, label, rev, token)
        if status != 200:
            return JSONResponse(DENIED, status_code=status)
        if kind == "html":
            return HTMLResponse(render_document([value]).replace("SYNTHETIC STAGING MOCK", "SYNTHETIC HTTP STAGING"),
                                headers={"Cache-Control": "no-store",
                                         "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"})
        return JSONResponse(value, headers={"Cache-Control": "no-store"})

    @app.get("/history/{environment}/{label}/{rev}")
    def history_json(environment: str, label: str, rev: str, request: Request, authorization: str | None = Header(default=None)):
        return response(environment, label, rev, authorization, "json", request)

    @app.get("/view/{environment}/{label}/{rev}")
    def history_view(environment: str, label: str, rev: str, request: Request, authorization: str | None = Header(default=None)):
        return response(environment, label, rev, authorization, "html", request)

    assert len(app.routes) == 2
    return app


if __name__ == "__main__":
    import uvicorn
    root, key_file = sys.argv[1:3]
    # Only a test container's isolated internal interface; never host-published.
    uvicorn.run(create_app(root, Path(key_file).read_text()), host="0.0.0.0", port=8080,
                access_log=False)
