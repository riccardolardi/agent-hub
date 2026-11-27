"""The orchestrator's tools, shared by every brain engine through the MCP server in mcp_server.py."""

import json

import httpx

from . import db, workers
from .config import OLLAMA_URL


def spawn_worker(name: str, task: str, kind: str | None = None, model: str | None = None,
                 cwd: str | None = None, permission_mode: str | None = None) -> str:
    """Start a new worker session with an initial task.

    name: short id, lowercase, e.g. 'blog-fix'. kind: claude | codex | pi.
    cwd: working dir; relative paths are under the projects dir.
    permission_mode: default | acceptEdits | bypassPermissions | plan (claude; for codex only plan = read-only
    and bypassPermissions = no sandbox matter).
    """
    return workers.spawn(name, task, kind, model, cwd, permission_mode)


def send_to_worker(name: str, message: str) -> str:
    """Send a follow-up message to an existing idle worker (resumes its session)."""
    return workers.send(name, message)


def worker_output(name: str, lines: int = 40) -> str:
    """Show a worker's latest result, or live progress if it is running."""
    return workers.output_tail(name, lines or 40)


def list_workers() -> str:
    """List workers and their status."""
    rows = [{k: w[k] for k in ("name", "kind", "model", "status", "turn", "cwd", "last_task")}
            for w in db.list_workers()]
    return json.dumps(rows, indent=1) if rows else "No workers."


def kill_worker(name: str) -> str:
    """Stop and forget a worker."""
    return workers.kill(name)


def list_local_models() -> str:
    """List the models pi workers can use (ollama/*, ChatGPT openai/*, github-copilot/*), with notes.
    ask_local only works with the ollama ones."""
    try:
        models = workers.pi_models()
    except Exception as e:
        return f"Could not list pi models: {e}"
    return "\n".join(f"{m['id']} — {m['name']}" for m in models) + "\n(pi default: see ~/.pi/agent/settings.json)"


async def ask_local(model: str, prompt: str) -> str:
    """Ask a local Ollama model (id from list_local_models, with or without 'ollama/') a one-shot question."""
    try:
        async with httpx.AsyncClient(timeout=300) as c:
            r = await c.post(f"{OLLAMA_URL}/v1/chat/completions", json={
                "model": model.removeprefix("ollama/"), "messages": [{"role": "user", "content": prompt}]})
            r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]
    except Exception as e:
        return f"Ollama request failed: {e}"


TOOLS = [spawn_worker, send_to_worker, worker_output, list_workers, kill_worker, list_local_models, ask_local]
TOOL_NAMES = [f"mcp__hub__{t.__name__}" for t in TOOLS]
