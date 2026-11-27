"""Small web dashboard for the hub: list workers, watch output, spawn/send/kill.

Binds to localhost only; it is exposed to the tailnet via `tailscale serve`.
Worker completion notifications stay in the Telegram hub, which polls the same DB.
"""

import os
import time
from pathlib import Path

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from starlette.routing import Route

from . import artifacts, brain, db, workers
from .config import (
    COPILOT_MODELS,
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_CODEX_MODEL,
    DEFAULT_COPILOT_MODEL,
    DEFAULT_PI_MODEL,
    DEFAULT_WORKER_KIND,
    OLLAMA_URL,
    PROJECTS_DIR,
    WORKER_PERMISSION_MODE,
)

PAGE = Path(__file__).with_name("dashboard.html")
CLAUDE_MODELS = ["sonnet", "opus", "haiku"]

_ollama = {"ok": None, "checked": 0.0}


async def _ollama_ok() -> bool:
    if time.time() - _ollama["checked"] > 30:
        try:
            async with httpx.AsyncClient(timeout=3) as c:
                _ollama["ok"] = (await c.get(f"{OLLAMA_URL}/v1/models")).status_code == 200
        except httpx.HTTPError:
            _ollama["ok"] = False
        _ollama["checked"] = time.time()
    return _ollama["ok"]


async def index(request: Request):
    return HTMLResponse(PAGE.read_text())


async def state(request: Request):
    try:
        pi = await run_in_threadpool(workers.pi_models)
    except Exception:
        pi = []
    return JSONResponse({
        "workers": db.list_workers(include_killed=request.query_params.get("all") == "1"),
        "models": {"claude": [{"id": m, "name": ""} for m in CLAUDE_MODELS], "pi": pi, "codex": workers.codex_models(),
                   "copilot": [{"id": m, "name": ""} for m in COPILOT_MODELS]},
        "defaults": {"kind": DEFAULT_WORKER_KIND, "claude": DEFAULT_CLAUDE_MODEL, "pi": DEFAULT_PI_MODEL,
                     "codex": DEFAULT_CODEX_MODEL, "copilot": DEFAULT_COPILOT_MODEL,
                     "permission_mode": WORKER_PERMISSION_MODE, "projects_dir": str(PROJECTS_DIR)},
        "ollama": await _ollama_ok(),
        "brain": brain.describe(),
    })


async def output(request: Request):
    lines = int(request.query_params.get("lines", 200))
    return PlainTextResponse(await run_in_threadpool(workers.output_tail, request.path_params["name"], lines))


async def history(request: Request):
    return JSONResponse(await run_in_threadpool(workers.history, request.path_params["name"]))


async def spawn(request: Request):
    b = await request.json()
    msg = await run_in_threadpool(
        workers.spawn, b.get("name", "").strip(), b.get("task", "").strip(), b.get("kind") or None,
        b.get("model") or None, b.get("cwd") or None, b.get("permission_mode") or None)
    return JSONResponse({"message": msg})


async def send(request: Request):
    b = await request.json()
    msg = await run_in_threadpool(workers.send, request.path_params["name"], b.get("message", "").strip())
    return JSONResponse({"message": msg})


async def retry(request: Request):
    return JSONResponse({"message": await run_in_threadpool(workers.retry, request.path_params["name"])})


async def kill(request: Request):
    return JSONResponse({"message": await run_in_threadpool(workers.kill, request.path_params["name"])})


async def artifact(request: Request):
    path = artifacts.resolve(request.path_params["path"])
    if not path:
        return PlainTextResponse("Not found", status_code=404)
    return FileResponse(path)


app = Starlette(routes=[
    Route("/", index),
    Route("/api/state", state),
    Route("/artifacts/{path:path}", artifact),
    Route("/api/workers", spawn, methods=["POST"]),
    Route("/api/workers/{name}/output", output),
    Route("/api/workers/{name}/history", history),
    Route("/api/workers/{name}/send", send, methods=["POST"]),
    Route("/api/workers/{name}/kill", kill, methods=["POST"]),
    Route("/api/workers/{name}/retry", retry, methods=["POST"]),
])


def main() -> None:
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("DASHBOARD_PORT", 8787)), log_level="warning")
