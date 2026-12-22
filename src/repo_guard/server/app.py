"""Puts the server together: the two APIs, the web app's files and the clock."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from repo_guard import __version__
from repo_guard.server import api, local_runner, runner_api, runs_api
from repo_guard.server.auth import LoginGuard
from repo_guard.server.pipeline import Pipeline
from repo_guard.server.setup_code import SetupCode
from repo_guard.server.state import AppState
from repo_guard.wire import Authority

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
MAX_BODY_BYTES = 8_000_000
_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


def create_app(
    state: AppState,
    *,
    pipeline: Pipeline | None = None,
    tick_seconds: float = 10.0,
    static_dir: Path = STATIC_DIR,
    setup_code: SetupCode | None = None,
    authority: Authority | None = None,
) -> FastAPI:
    """``tick_seconds`` of 0 leaves the clock off; tests then call ``tick`` themselves.

    ``authority`` is handed to a runner that shares a token with this server."""
    flow = pipeline or Pipeline(state)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(_clock(flow, tick_seconds)) if tick_seconds else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(
        title="repo-guard",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.state.app = state
    app.state.pipeline = flow
    app.state.login_guard = LoginGuard(state.clock)
    app.state.setup_code = setup_code
    app.state.authority = authority

    @app.middleware("http")
    async def guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        length = request.headers.get("content-length", "0")
        if not length.isdigit() or int(length) > MAX_BODY_BYTES:
            return JSONResponse({"detail": "the request is too large"}, status_code=413)
        response = await call_next(request)
        for name, value in _HEADERS.items():
            response.headers.setdefault(name, value)
        if request.url.path.startswith(("/api/", "/runner/")):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    app.include_router(api.public)
    app.include_router(api.router)
    app.include_router(runs_api.router)
    app.include_router(runner_api.router)
    app.include_router(local_runner.router)
    if (static_dir / "index.html").is_file():
        _serve_web_app(app, static_dir)
    return app


def _serve_web_app(app: FastAPI, static_dir: Path) -> None:
    app.mount("/assets", StaticFiles(directory=static_dir / "assets"), name="assets")
    index = static_dir / "index.html"
    top_level = {path.name for path in static_dir.iterdir() if path.is_file()}

    @app.get("/{path:path}", include_in_schema=False)
    async def web_app(path: str) -> Response:
        if path.startswith(("api/", "runner/")):
            return JSONResponse({"detail": "there is no such address"}, status_code=404)
        # Only names found in the directory are served; anything else is the app itself,
        # which shows the page for that address.
        if path in top_level:
            return FileResponse(static_dir / path)
        return FileResponse(index, headers={"Cache-Control": "no-cache"})


async def _clock(pipeline: Pipeline, seconds: float) -> None:
    while True:
        try:
            await pipeline.tick()
        except Exception:
            # The clock must not stop because one round failed; the next one may work.
            log.exception("a round of the pipeline failed")
        await asyncio.sleep(seconds)
