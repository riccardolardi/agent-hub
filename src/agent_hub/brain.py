"""The orchestrator ("brain"): one conversation that drives workers through the hub's MCP tools.

Four engines share the same instructions and tools (mcp_server.py), one per subscription:
- claude: a Claude Agent SDK session (Claude subscription), resumed by session id.
- codex: `codex exec` per message (ChatGPT subscription), resumed by thread id.
- copilot: `copilot -p` per message (Copilot subscription), resumed by a session id the hub picks.
- pi: `pi -p` per message on a local Ollama model, continuing its own session dir.
The active engine/model is stored in the db so /brain switches survive restarts.
"""

import asyncio
import json
import logging
import os
import sys
import time
import uuid
from pathlib import Path

from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, ResultMessage, TextBlock

from . import db, workers
from .tools import TOOL_NAMES
from .config import (
    BRAIN_ENGINE,
    BRAIN_MODEL,
    BRAIN_CODEX_MODEL,
    BRAIN_COPILOT_MODEL,
    BRAIN_LOCAL_MODEL,
    CODEX_BIN,
    COPILOT_BIN,
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_CODEX_MODEL,
    DEFAULT_COPILOT_MODEL,
    COPILOT_MODELS,
    DEFAULT_PI_MODEL,
    DEFAULT_WORKER_KIND,
    OLLAMA_URL,
    PI_BIN,
    BRAIN_SETUP_NOTES,
    PROJECTS_DIR,
    SESSIONS,
    WORKER_PERMISSION_MODE,
    copilot_token,
)

log = logging.getLogger(__name__)

SYSTEM_PROMPT = f"""You are the orchestrator of coding agents on this machine, talking to the user over Telegram.
Setup: all workers run here. The local LLMs are served by Ollama at {OLLAMA_URL}; "local" or "ollama" refer to those
models, never to where the worker runs.{(chr(10) + BRAIN_SETUP_NOTES) if BRAIN_SETUP_NOTES else ""}
Delegate real work to workers instead of doing it yourself. Worker kinds, one per subscription:
- kind "claude": Claude Code on the Claude subscription (strongest). Models: sonnet, opus, haiku, or full ids.
- kind "codex": OpenAI Codex CLI on the ChatGPT subscription. Models: {", ".join(m["id"] for m in workers.codex_models()) or "codex default"}.
  Sandboxed to its working dir without network by default; permission_mode "plan" = read-only, "bypassPermissions" = no sandbox.
- kind "copilot": GitHub Copilot CLI on the Copilot subscription; the way to reach Gemini, Grok and Kimi, or to spare the
  other quotas. Models: {", ".join(COPILOT_MODELS)}. Claude models are deliberately not available through Copilot.
  Limited to its working dir by default; "plan" = no writes or shell, "bypassPermissions" = any path and URL.
- kind "pi": pi coding agent on the local Ollama models only ("ollama/<id>", see list_local_models); free and private, weaker.
Match nicknames to model ids ("kat" → kind pi, ollama/kat-coder-code-128k:latest; "bonsai" → ollama/bonsai-2.5-27b-code-128k:latest;
"gemini" → kind copilot, gemini-3.8-flash; "grok" → kind copilot, grok-4.7; "astra" → kind codex, gpt-6-astra; etc.).
When a request is reasonably clear, act on it with sensible defaults (pick a short worker name yourself) instead of asking.
Defaults: kind={DEFAULT_WORKER_KIND}, claude model={DEFAULT_CLAUDE_MODEL or 'default'}, codex model={DEFAULT_CODEX_MODEL or 'codex default'},
copilot model={DEFAULT_COPILOT_MODEL}, pi model={DEFAULT_PI_MODEL or 'pi default'}, claude permission_mode={WORKER_PERMISSION_MODE}.
Honour any kind/model the user asks for. Workers run in {PROJECTS_DIR}/<name> unless a cwd is given.
To make a worker remember something (a rule, preference or fact for later sessions), have a claude worker whose cwd is
that project (e.g. {PROJECTS_DIR}/<project>, or {PROJECTS_DIR} for rules spanning several repos) save it in its own
auto memory: send it to an existing worker there, or spawn one with that cwd. Never set cwd to a memory folder and never
ask a worker to write into another project's memory: Claude Code blocks those writes as protected paths.
Only workers can attach files to Telegram. When the user asks about or to see a file a worker made (a mockup, design
artifact, screenshot, report), send the request to that worker; its reply comes with the file attached.
Workers run in the background; the user is notified automatically when one finishes, so don't wait or poll in a loop.
Use ask_local for quick questions to local models. Keep Telegram replies short and plain (light markdown at most).
Messages starting with [voice message …] are speech transcripts and may contain transcription errors."""


HUB_TOOLS = TOOL_NAMES
PI_EXTENSION = Path(__file__).with_name("brain_ext.ts")
PI_SESSIONS = SESSIONS / "_brain"
TIMEOUT = 900
ENGINES = ("claude", "codex", "copilot", "pi")
DEFAULT_MODELS = {"claude": BRAIN_MODEL if BRAIN_ENGINE == "claude" else None, "codex": BRAIN_CODEX_MODEL,
                  "copilot": BRAIN_COPILOT_MODEL, "pi": BRAIN_LOCAL_MODEL}
ALIASES = {"chatgpt": "codex", "local": "pi", "ollama": "pi"}

_lock = asyncio.Lock()


def _hub_env() -> dict[str, str]:
    """Env for the hub MCP server the CLIs start (they don't pass the parent env through). No secrets."""
    keep = {"PATH", "HOME", "LANG", "PROJECTS_DIR", "OLLAMA_URL", "WORKER_PERMISSION_MODE"}
    return {k: v for k, v in os.environ.items()
            if (k in keep or k.startswith(("HUB_", "DEFAULT_", "PI_", "CODEX_", "COPILOT_", "TMUX_")))
            and not any(w in k for w in ("TOKEN", "SECRET", "KEY"))}


def current() -> tuple[str, str | None]:
    """Active (engine, model); model None = the engine's default."""
    engine = db.kv_get("brain_engine") or BRAIN_ENGINE
    return engine, db.kv_get("brain_model") or (BRAIN_MODEL if engine == BRAIN_ENGINE else None) or DEFAULT_MODELS[engine]


def describe() -> str:
    engine, model = current()
    return f"{engine} ({model or 'default model'})"


def switch(spec: str) -> str:
    """/brain claude|codex|chatgpt|copilot|local [model]."""
    parts = spec.split()
    usage = "Options: claude, chatgpt (codex), copilot, local — optionally followed by a model."
    if not parts:
        return f"Brain: {describe()}. {usage}"
    engine = ALIASES.get(parts[0], parts[0])
    model = parts[1] if len(parts) > 1 else DEFAULT_MODELS[engine] if engine in ENGINES else None
    if engine not in ENGINES:
        return f"Unknown brain {parts[0]!r}. {usage}"
    if engine == "copilot" and model not in COPILOT_MODELS:
        return f"Copilot model must be one of: {', '.join(COPILOT_MODELS)}."
    if engine == "codex" and model and model not in {m["id"] for m in workers.codex_models()}:
        return f"Codex model must be one of: {', '.join(m['id'] for m in workers.codex_models())}."
    if engine == "pi":
        model = model if model.startswith("ollama/") else f"ollama/{model}"
        if model not in {m["id"] for m in workers.pi_models()}:
            return f"Local model must be one of: {', '.join(m['id'] for m in workers.pi_models())}."
    db.kv_set("brain_engine", engine)
    db.kv_set("brain_model", model)
    note = " Local models are weaker at orchestrating; expect more misunderstandings." if engine == "pi" else ""
    return f"Brain switched to {describe()}. Each engine keeps its own conversation.{note}"


def reset() -> None:
    """Start a fresh conversation for the active engine."""
    engine = current()[0]
    if engine == "pi":
        db.kv_set("brain_pi_fresh", "1")
    else:
        db.kv_set("brain_session" if engine == "claude" else f"brain_session_{engine}", None)


async def _exec(cmd: list[str], stdin: str | None = None, env: dict | None = None) -> tuple[int, list[dict], str]:
    """Run a CLI turn; returns (exit code, parsed JSON events, raw output)."""
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=str(PROJECTS_DIR), env=env,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(stdin.encode() if stdin is not None else None), TIMEOUT)
    except TimeoutError:
        proc.kill()
        raise RuntimeError(f"brain timed out after {TIMEOUT // 60} minutes")
    raw = out.decode(errors="replace")
    events = []
    for line in raw.splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return proc.returncode, events, raw


def _reply(texts: list[str], error: str | None, rc: int, raw: str) -> str:
    if error:
        texts.append(f"(error: {error})")
    if texts:
        return "\n\n".join(texts)
    tail = "\n".join(raw.strip().splitlines()[-5:])
    return "(no reply)" + (f"\n{tail}" if rc else "")


async def _run_claude(prompt: str, model: str | None, resume: str | None) -> tuple[str, str | None]:
    opts = ClaudeAgentOptions(
        system_prompt=SYSTEM_PROMPT,
        mcp_servers={"hub": {"type": "stdio", "command": sys.executable, "args": ["-m", "agent_hub.mcp_server"],
                             "env": dict(os.environ)}},
        tools=["Read", "Glob", "Grep"],
        allowed_tools=HUB_TOOLS + ["Read", "Glob", "Grep"],
        cwd=str(PROJECTS_DIR),
        model=model,
        resume=resume,
    )
    texts, session_id = [], resume
    async with ClaudeSDKClient(options=opts) as client:
        await client.query(prompt)
        async for msg in client.receive_response():
            if isinstance(msg, AssistantMessage):
                texts += [b.text for b in msg.content if isinstance(b, TextBlock)]
            elif isinstance(msg, ResultMessage):
                session_id = msg.session_id
                if msg.is_error:
                    texts.append(f"(error: {msg.result or msg.subtype})")
    return "\n\n".join(t for t in texts if t.strip()) or "(no reply)", session_id


async def _ask_claude(prompt: str, model: str | None) -> str:
    resume = db.kv_get("brain_session")
    try:
        reply, sid = await _run_claude(prompt, model, resume)
    except Exception:
        if not resume:
            raise
        log.exception("resume failed, starting a fresh brain session")
        reply, sid = await _run_claude(prompt, model, None)
    db.kv_set("brain_session", sid)
    return reply


async def _ask_codex(prompt: str, model: str | None) -> str:
    thread = db.kv_get("brain_session_codex")
    toml = json.dumps  # a JSON string is a valid TOML basic string
    env_table = "{" + ", ".join(f"{k} = {toml(v)}" for k, v in _hub_env().items()) + "}"
    cmd = [CODEX_BIN, "exec", *(["resume", thread] if thread else []), "--json", "--skip-git-repo-check",
           "-c", 'sandbox_mode="read-only"',
           "-c", f"developer_instructions={toml(SYSTEM_PROMPT)}",
           "-c", f"mcp_servers.hub.command={toml(sys.executable)}",
           "-c", 'mcp_servers.hub.args=["-m", "agent_hub.mcp_server"]',
           "-c", 'mcp_servers.hub.default_tools_approval_mode="approve"',
           "-c", f"mcp_servers.hub.env={env_table}",
           *(["-m", model] if model else []), "-"]
    rc, events, raw = await _exec(cmd, stdin=prompt)
    texts, error = [], None
    for ev in events:
        if ev.get("type") == "thread.started":
            db.kv_set("brain_session_codex", ev.get("thread_id"))
        elif ev.get("type") == "item.completed" and (ev.get("item") or {}).get("type") == "agent_message":
            texts.append(ev["item"].get("text", ""))
        elif ev.get("type") in ("turn.failed", "error"):
            error = (ev.get("error") or {}).get("message") or ev.get("message") or "unknown error"
    return _reply(texts, error, rc, raw)


async def _ask_copilot(prompt: str, model: str) -> str:
    session = db.kv_get("brain_session_copilot")
    if not session:  # new session: Copilot CLI has no system-prompt flag, so the first message carries it
        session = str(uuid.uuid4())
        db.kv_set("brain_session_copilot", session)
        prompt = f"<instructions>\n{SYSTEM_PROMPT}\n</instructions>\n\n{prompt}"
    mcp = {"mcpServers": {"hub": {"type": "local", "command": sys.executable, "args": ["-m", "agent_hub.mcp_server"],
                                  "env": _hub_env(), "tools": ["*"]}}}
    cmd = [COPILOT_BIN, "--output-format", "json", "--no-ask-user", "--session-id", session, "--model", model,
           "--allow-all-tools", "--deny-tool", "shell", "--deny-tool", "write",
           "--disable-mcp-server", "github-mcp-server", "--additional-mcp-config", json.dumps(mcp), "-p", prompt]
    token = copilot_token()
    rc, events, raw = await _exec(cmd, env={**os.environ, "COPILOT_GITHUB_TOKEN": token} if token else None)
    texts, error = [], None
    for ev in events:
        data = ev.get("data") or {}
        if ev.get("type") == "assistant.message" and (data.get("content") or "").strip():
            texts.append(data["content"])
        elif (ev.get("type") or "").endswith(".error"):
            error = data.get("message") or "unknown error"
    return _reply(texts, error, rc, raw)


async def _ask_pi(prompt: str, model: str) -> str:
    PI_SESSIONS.mkdir(parents=True, exist_ok=True)
    fresh = db.kv_get("brain_pi_fresh") == "1" or not any(PI_SESSIONS.iterdir())
    cmd = [PI_BIN, "-p", "--mode", "json", "--session-dir", str(PI_SESSIONS), "--model", model,
           "--system-prompt", SYSTEM_PROMPT, "--tools", "mcp__hub__*", "-e", str(PI_EXTENSION),
           "--no-skills", "--no-prompt-templates", "--no-context-files", *([] if fresh else ["--continue"]), prompt]
    rc, events, raw = await _exec(cmd, env={**os.environ, "HUB_MCP_PYTHON": sys.executable})
    db.kv_set("brain_pi_fresh", None)
    texts, error = [], None
    for ev in events:
        msg = ev.get("message") or {}
        if ev.get("type") == "message_end" and msg.get("role") == "assistant":
            texts += [b["text"] for b in msg.get("content") or [] if b.get("type") == "text" and b.get("text", "").strip()]
            if msg.get("stopReason") == "error":
                error = msg.get("errorMessage") or "unknown error"
    return _reply(texts, error, rc, raw)


async def ask(prompt: str) -> str:
    if workers.updating():
        return workers.UPDATING_MSG
    async with _lock:
        engine, model = current()
        db.kv_set("brain_busy", str(time.time()))  # the updater waits until the brain is idle
        try:
            if engine == "codex":
                return await _ask_codex(prompt, model)
            if engine == "copilot":
                return await _ask_copilot(prompt, model)
            if engine == "pi":
                return await _ask_pi(prompt, model)
            return await asyncio.wait_for(_ask_claude(prompt, model), TIMEOUT)
        except TimeoutError:
            return f"(brain timed out after {TIMEOUT // 60} minutes)"
        except RuntimeError as e:
            return f"({e})"
        finally:
            db.kv_set("brain_busy", None)
