import asyncio
import os
import sys
from contextlib import asynccontextmanager, suppress
from html import escape
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse

from labfactory import routes
from labfactory.adapters.harness import ClaudeCodeHarness, CodexHarness
from labfactory.adapters.runner import TmuxRunner
from labfactory.api.auth import Tokens
from labfactory.api.previews import FactoryCORS
from labfactory.api.resources import api, module_pages
from labfactory.kernel.scheduler import Scheduler
from labfactory.kernel.store import Store
from labfactory.kernel.tracker import Tracker


def create_app(data_dir, *, api_url="http://127.0.0.1:8765", runner=None, harnesses=None, schedule=True):
    data_dir = Path(data_dir).expanduser()
    if harnesses is None:
        harnesses = {
            "claude": ClaudeCodeHarness(model=os.getenv("LF_CLAUDE_MODEL")),
            "codex": CodexHarness(
                sandbox=os.getenv("LF_CODEX_SANDBOX", "workspace-write"), network_access=True,
                model=os.getenv("LF_CODEX_MODEL"),
            ),
        }

    @asynccontextmanager
    async def lifespan(app):
        store = Store(data_dir)
        try:
            tokens = Tokens(store.data_dir)

            def agent_env(agent):
                return {
                    "LF_TOKEN": tokens.issue_agent(agent["lab_id"], agent["id"]),
                    "LF_API_URL": api_url,
                    "LF_LAB_ID": agent["lab_id"],
                    "LF_AGENT_ID": agent["id"],
                    "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.environ.get("PATH", os.defpath))),
                }

            scheduler = Scheduler(store, runner if runner is not None else TmuxRunner(), harnesses, agent_env=agent_env)
            app.state.store = store
            app.state.tokens = tokens
            app.state.tracker = Tracker(store)
            app.state.scheduler = scheduler
            app.state.harnesses = harnesses
            app.state.api_port = urlsplit(api_url).port
            worker = asyncio.create_task(scheduler.serve()) if schedule else None
            try:
                yield
            finally:
                if worker is not None:
                    worker.cancel()
                    with suppress(asyncio.CancelledError):
                        await worker
                else:
                    await scheduler.shutdown()
        finally:
            store.close()

    app = FastAPI(title="Lab Factory", lifespan=lifespan)
    app.add_middleware(FactoryCORS, allow_origins=["null"], allow_methods=["GET"],
                       allow_headers=["Authorization"])
    app.include_router(api, prefix=routes.API_PREFIX)
    app.include_router(module_pages)

    @app.get("/", include_in_schema=False, response_class=HTMLResponse)
    async def web_index(request: Request):
        if request.url.hostname not in {"127.0.0.1", "::1", "localhost"}:
            raise HTTPException(403, "The Factory UI is available only on loopback")
        if request.headers.get("origin") or request.headers.get("sec-fetch-dest") not in (None, "document"):
            raise HTTPException(403, "Open the Factory UI as a local page")
        html = files("labfactory").joinpath("web", "index.html").read_text(encoding="utf-8")
        token = escape(request.app.state.tokens.factory_token, quote=True)
        return HTMLResponse(html.replace("__LF_FACTORY_TOKEN__", token, 1), headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": (
                "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                "img-src 'self' blob: data:; connect-src 'self'; frame-src 'self' http: https:; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
            ),
        })

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, error: RequestValidationError):
        return JSONResponse(
            {"detail": [{"loc": issue["loc"], "msg": issue["msg"], "type": issue["type"]}
                        for issue in error.errors()]},
            status_code=422,
        )

    return app
