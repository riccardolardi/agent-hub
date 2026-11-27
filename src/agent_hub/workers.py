"""Worker sessions: each turn is a headless claude/codex/copilot/pi run inside a tmux window."""

import fnmatch
import json
import os
import re
import shlex
import signal
import subprocess
import time
import uuid
from pathlib import Path

from . import artifacts, db
from .config import (
    CLAUDE_BIN,
    CODEX_BIN,
    CODEX_SANDBOX,
    COPILOT_BIN,
    COPILOT_MODELS,
    COPILOT_TOKEN_FILE,
    AUTO_RESUME_MAX,
    STALL_KILL_MIN,
    STALL_WARN_MIN,
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_CODEX_MODEL,
    DEFAULT_COPILOT_MODEL,
    DEFAULT_PI_MODEL,
    DEFAULT_WORKER_KIND,
    LOGS,
    PI_BIN,
    PI_MODEL_ALLOW,
    PROJECTS_DIR,
    SESSIONS,
    TMUX_SESSION,
    TMUX_SOCKET,
    WORKER_PERMISSION_MODE,
)

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
KINDS = ("claude", "codex", "copilot", "pi")
PASS_ENV = {"PATH", "HOME", "LANG", "TMPDIR", "CLAUDE_CODE_OAUTH_TOKEN"}
PI_MODELS = Path.home() / ".pi/agent/models.json"
CODEX_MODELS_CACHE = Path.home() / ".codex/models_cache.json"


def _tmux(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", "-L", TMUX_SOCKET, *args], capture_output=True, text=True)


def ensure_tmux() -> None:
    """Make sure the workers' tmux server and session exist. The server is started through agent-tmux.service so it
    never ends up in the cgroup of whoever called this (a hub restart would otherwise kill every worker)."""
    if _tmux("has-session", "-t", TMUX_SESSION).returncode == 0:
        return
    if _tmux("list-sessions").returncode != 0:  # no server at all
        subprocess.run(["systemctl", "--user", "start", "agent-tmux.service"], capture_output=True)
        if _tmux("has-session", "-t", TMUX_SESSION).returncode == 0:
            return
    # Server is up (exit-empty off keeps it alive) but the session was closed, or systemd is unavailable.
    _tmux("new-session", "-d", "-s", TMUX_SESSION, "-n", "hub")


def _dir(name: str) -> Path:
    d = LOGS / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def _resolve_cwd(cwd: str | None, name: str) -> Path:
    p = Path(cwd).expanduser() if cwd else PROJECTS_DIR / name
    if not p.is_absolute():
        p = PROJECTS_DIR / p
    p.mkdir(parents=True, exist_ok=True)
    return p


def _command(w: dict) -> list[str]:
    if w["kind"] == "claude":
        cmd = [CLAUDE_BIN, "-p", "--output-format", "stream-json", "--verbose"]
        cmd += ["--permission-mode", w["permission_mode"] or WORKER_PERMISSION_MODE]
        if w["session_id"]:
            cmd += ["--resume", w["session_id"]]
        if w["model"]:
            cmd += ["--model", w["model"]]
        return cmd + ["--append-system-prompt", artifacts.instructions(w["name"])]
    if w["kind"] == "codex":
        cmd = [CODEX_BIN, "exec"]
        if w["session_id"]:
            cmd += ["resume", w["session_id"]]
        cmd += ["--json", "--skip-git-repo-check"]
        # permission_mode maps onto codex's sandbox; bypassPermissions = no sandbox at all.
        mode = w["permission_mode"]
        if mode == "bypassPermissions":
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        else:
            sandbox = "read-only" if mode == "plan" else CODEX_SANDBOX
            cmd += ["-c", f'sandbox_mode="{sandbox}"']
        if w["model"]:
            cmd += ["-m", w["model"]]
        return cmd + ["-"]
    if w["kind"] == "copilot":
        # The hub picks the session id at spawn; the same --session-id resumes it on later turns.
        cmd = [COPILOT_BIN, "--output-format", "json", "--no-ask-user", "--session-id", w["session_id"],
               "--model", w["model"] or DEFAULT_COPILOT_MODEL]
        mode = w["permission_mode"]
        if mode == "bypassPermissions":
            cmd.append("--allow-all")  # tools, paths outside the cwd and URLs
        else:
            cmd.append("--allow-all-tools")  # required headless; file access stays within the cwd
            if mode == "plan":
                cmd += ["--deny-tool", "write", "--deny-tool", "shell"]
        return cmd + ["-p"]  # prompt appended by _launch
    # pi: one session dir per worker, --continue picks up the latest session in it.
    cmd = [PI_BIN, "-p", "--mode", "json", "--session-dir", str(SESSIONS / w["name"])]
    if w["turn"] > 1:
        cmd.append("--continue")
    if w["model"]:
        cmd += ["--model", w["model"]]
    return cmd


# Headless turns must never wait for input: make git, ssh, apt and npm fail instead of prompting.
NONINTERACTIVE = ("export GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND='ssh -o BatchMode=yes' "
                  "DEBIAN_FRONTEND=noninteractive npm_config_yes=true")


def _launch(name: str, task: str, recovery: bool = False) -> None:
    w = db.get_worker(name)
    turn = w["turn"] + 1
    fields = {"turn": turn, "status": "running", "last_task": task, "last_result": None}
    if not recovery:
        fields["recoveries"] = 0
    db.upsert_worker(name, **fields)
    w = db.get_worker(name)
    d = _dir(name)
    prompt = d / f"turn{turn}.prompt"
    if w["kind"] != "claude" and turn == 1:  # claude gets this as a system prompt on every turn
        task = f"[agent hub] {artifacts.instructions(name)}\n\n{task}"
    prompt.write_text(task)
    out, done, pid = d / f"turn{turn}.jsonl", d / f"turn{turn}.exit", d / f"turn{turn}.pid"
    q = shlex.quote
    cmd = " ".join(q(c) for c in _command(w))
    if w["kind"] in ("pi", "copilot"):  # prompt as argument
        cmd += f' "$(cat {q(str(prompt))})" </dev/null'
    else:  # claude, codex: prompt on stdin
        cmd += f" < {q(str(prompt))}"
    if w["kind"] == "copilot" and COPILOT_TOKEN_FILE.exists():
        cmd = f'COPILOT_GITHUB_TOKEN="$(cat {q(str(COPILOT_TOKEN_FILE))})" {cmd}'
    script = d / f"turn{turn}.sh"
    script.write_text(
        "#!/usr/bin/env bash\n"
        f"echo $$ > {q(str(pid))}\n"  # lets the supervisor tell a live turn from a dead one
        f"{NONINTERACTIVE}\n"
        f"cd {q(w['cwd'])}\n"
        f"{cmd} 2>&1 | tee {q(str(out))}\n"
        f"echo ${{PIPESTATUS[0]}} > {q(str(done))}\n"
    )
    script.chmod(0o755)
    ensure_tmux()
    _tmux("kill-window", "-t", f"{TMUX_SESSION}:{name}")
    # An already-running tmux server would otherwise give the window its own (stale) environment.
    env = [f"-e{k}={v}" for k, v in os.environ.items() if k in PASS_ENV or k.startswith(("ANTHROPIC_", "PI_", "CODEX_", "OPENAI_", "COPILOT_", "GH_", "GITHUB_", "DBUS_", "XDG_"))]
    # A claude turn ends when its main loop does, so a background subagent would die with it and its result would
    # never reach Telegram. This makes Agent/Bash run in the foreground; the turn waits for them.
    env.append("-eCLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1")
    _tmux("new-window", "-d", "-t", TMUX_SESSION, "-n", name, *env, str(script))


UPDATING_MSG = "The agent CLIs are being updated right now; try again in a few minutes."


def updating() -> bool:
    """True while agent-update is installing CLI updates (flag older than 2h counts as stale)."""
    since = db.kv_get("updating")
    return bool(since) and time.time() - float(since) < 7200


def spawn(name: str, task: str, kind: str | None = None, model: str | None = None,
          cwd: str | None = None, permission_mode: str | None = None) -> str:
    if updating():
        return UPDATING_MSG
    if not NAME_RE.match(name):
        return "Invalid name: use lowercase letters, digits, - or _ (max 32)."
    existing = db.get_worker(name)
    if existing and existing["status"] != "killed":
        return f"Worker {name!r} already exists ({existing['status']}). Use send_to_worker or kill it first."
    kind = kind or DEFAULT_WORKER_KIND
    if kind not in KINDS:
        return f"kind must be one of {', '.join(KINDS)}."
    if kind == "pi" and model and not _pi_allowed(model):
        return f"Model {model!r} is not allowed for pi workers (PI_MODEL_ALLOW: {', '.join(PI_MODEL_ALLOW)})."
    if kind == "copilot" and model and model not in COPILOT_MODELS:
        return f"Model {model!r} is not offered for copilot workers. Options: {', '.join(COPILOT_MODELS)}."
    if model is None:
        model = {"claude": DEFAULT_CLAUDE_MODEL, "pi": DEFAULT_PI_MODEL, "codex": DEFAULT_CODEX_MODEL,
                 "copilot": DEFAULT_COPILOT_MODEL}[kind]
    db.upsert_worker(name, kind=kind, model=model or None, cwd=str(_resolve_cwd(cwd, name)),
                     permission_mode=permission_mode, status="idle", turn=0,
                     session_id=str(uuid.uuid4()) if kind == "copilot" else None)
    _launch(name, task)
    w = db.get_worker(name)
    return f"Spawned {kind} worker {name!r} (model={w['model'] or 'default'}) in {w['cwd']}."


def send(name: str, message: str) -> str:
    w = db.get_worker(name)
    if not w or w["status"] == "killed":
        return f"No worker named {name!r}."
    if w["status"] == "running":
        return f"Worker {name!r} is still running; wait for it to finish."
    if updating():
        return UPDATING_MSG
    _launch(name, message)
    return f"Sent to {name!r} (turn {w['turn'] + 1})."


def kill(name: str) -> str:
    w = db.get_worker(name)
    if not w:
        return f"No worker named {name!r}."
    _tmux("kill-window", "-t", f"{TMUX_SESSION}:{name}")
    db.upsert_worker(name, status="killed")
    return f"Killed {name!r}."


def output_tail(name: str, lines: int = 40) -> str:
    w = db.get_worker(name)
    if not w:
        return f"No worker named {name!r}."
    if w["status"] != "running" and w["last_result"]:
        return w["last_result"]
    out = LOGS / name / f"turn{w['turn']}.jsonl"
    if not out.exists():
        return "(no output yet)"
    progress = [f"[tool {s['name']}] {s['text'][:160]}" if s["type"] == "tool" else s["text"]
                for s in _steps(out.read_text().splitlines()) if s["type"] in ("text", "tool")]
    progress = "\n".join(progress).splitlines()
    return "\n".join(progress[-lines:]) or "(running, no output yet)"


def _block_text(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def _steps(lines: list[str], limit: int = 4000) -> list[dict]:
    """Parse claude stream-json / pi json events into steps: text, thinking, tool (call), tool_result."""
    steps = []
    for line in lines:
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            if line.strip():
                steps.append({"type": "text", "text": line})
            continue
        t, msg = ev.get("type"), ev.get("message") or {}
        if t in ("assistant", "message_end") and msg.get("role", "assistant") == "assistant":
            for b in msg.get("content") or []:
                bt = b.get("type")
                if bt == "text" and b.get("text", "").strip():
                    steps.append({"type": "text", "text": b["text"]})
                elif bt == "thinking" and b.get("thinking", "").strip():
                    steps.append({"type": "thinking", "text": b["thinking"][:limit]})
                elif bt in ("tool_use", "toolCall"):
                    args = b.get("input") or b.get("arguments") or {}
                    steps.append({"type": "tool", "name": b.get("name"), "text": json.dumps(args, indent=1)[:limit]})
        elif t == "user":  # claude tool results
            for b in msg.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    steps.append({"type": "tool_result", "error": bool(b.get("is_error")),
                                  "text": _block_text(b.get("content"))[:limit]})
        elif t == "item.completed":  # codex
            steps += _codex_item(ev.get("item") or {}, limit)
        elif t in ("turn.failed", "error"):  # codex
            err = (ev.get("error") or {}).get("message") or ev.get("message") or "error"
            steps.append({"type": "tool_result", "error": True, "text": str(err)[:limit]})
        elif t == "assistant.message":  # copilot
            data = ev.get("data") or {}
            if (data.get("content") or "").strip():
                steps.append({"type": "text", "text": data["content"]})
            for r in data.get("toolRequests") or []:
                steps.append({"type": "tool", "name": r.get("name"), "text": json.dumps(r.get("arguments") or {}, indent=1)[:limit]})
        elif t == "assistant.reasoning":  # copilot
            if ((ev.get("data") or {}).get("content") or "").strip():
                steps.append({"type": "thinking", "text": ev["data"]["content"][:limit]})
        elif t == "tool.execution_complete":  # copilot
            data = ev.get("data") or {}
            res = data.get("result") or {}
            text = res.get("content") if isinstance(res, dict) else str(res)
            steps.append({"type": "tool_result", "error": not data.get("success", True),
                          "text": str(text or data.get("error") or "")[:limit]})
        elif t and t.endswith(".error"):  # copilot, e.g. session.error
            steps.append({"type": "tool_result", "error": True, "text": str((ev.get("data") or {}).get("message") or ev)[:limit]})
        elif t == "tool_execution_end":  # pi tool results
            steps.append({"type": "tool_result", "error": bool(ev.get("isError")),
                          "text": _block_text((ev.get("result") or {}).get("content"))[:limit]})
    return steps


def _codex_item(item: dict, limit: int) -> list[dict]:
    it = item.get("type")
    if it == "agent_message":
        return [{"type": "text", "text": item.get("text", "")}]
    if it == "reasoning":
        return [{"type": "thinking", "text": item.get("text", "")[:limit]}]
    if it == "command_execution":
        return [{"type": "tool", "name": "shell", "text": item.get("command", "")[:limit]},
                {"type": "tool_result", "error": item.get("exit_code") not in (0, None),
                 "text": (item.get("aggregated_output") or "")[:limit]}]
    if it == "file_change":
        changes = "\n".join(f"{c.get('kind')} {c.get('path')}" for c in item.get("changes") or [])
        return [{"type": "tool", "name": "edit", "text": changes[:limit]},
                {"type": "tool_result", "error": item.get("status") == "failed", "text": item.get("status", "")}]
    if it == "mcp_tool_call":
        return [{"type": "tool", "name": f"{item.get('server')}.{item.get('tool')}",
                 "text": json.dumps(item.get("arguments") or {}, indent=1)[:limit]},
                {"type": "tool_result", "error": bool(item.get("error")),
                 "text": json.dumps(item.get("error") or item.get("result") or "")[:limit]}]
    if it == "web_search":
        return [{"type": "tool", "name": "web_search", "text": item.get("query", "")}]
    if it == "todo_list":
        todo = "\n".join(f"[{'x' if i.get('completed') else ' '}] {i.get('text')}" for i in item.get("items") or [])
        return [{"type": "thinking", "text": todo}]
    if it == "error":
        return [{"type": "tool_result", "error": True, "text": item.get("message", "")[:limit]}]
    return []


def history(name: str) -> list[dict]:
    """Every turn of a worker: the prompt it got, the steps it took, and how it ended."""
    w = db.get_worker(name)
    if not w:
        return []
    d, turns = LOGS / name, []
    for n in range(1, w["turn"] + 1):
        prompt, out, done = d / f"turn{n}.prompt", d / f"turn{n}.jsonl", d / f"turn{n}.exit"
        if not prompt.exists():
            continue
        status, finished = "running", None
        if done.exists():
            status = "ok" if done.read_text().strip() == "0" else "error"
            finished = done.stat().st_mtime
        turns.append({"turn": n, "prompt": prompt.read_text(), "status": status,
                      "started": prompt.stat().st_mtime, "finished": finished,
                      "steps": _steps(out.read_text().splitlines()) if out.exists() else []})
    return turns


def _session_from_log(lines: list[str], current: str | None) -> str | None:
    """The agent session id announced in a (possibly partial) turn log, so an interrupted turn can still be resumed."""
    for line in lines:
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        current = (ev.get("session_id") or ev.get("sessionId")  # claude / copilot
                   or (ev.get("thread_id") if ev.get("type") == "thread.started" else None)  # codex
                   or current)
    return current


def collect(name: str) -> tuple[bool, str] | None:
    """If the worker's current turn has finished, record the result and return (ok, text)."""
    w = db.get_worker(name)
    d = LOGS / name
    done = d / f"turn{w['turn']}.exit"
    if not done.exists():
        return None
    code = int(done.read_text().strip() or 1)
    lines = (d / f"turn{w['turn']}.jsonl").read_text().splitlines()
    result, session_id, is_error = None, w["session_id"], code != 0
    for line in lines:
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("session_id"):
            session_id = ev["session_id"]
        if ev.get("type") == "result":
            if isinstance(ev.get("result"), str):  # claude
                result = ev["result"]
            is_error = is_error or ev.get("is_error", False) or ev.get("exitCode", 0) != 0  # exitCode: copilot
            session_id = ev.get("sessionId") or session_id  # copilot
        if ev.get("type") == "assistant.message" and ((ev.get("data") or {}).get("content") or "").strip():  # copilot
            result = ev["data"]["content"]
        if (ev.get("type") or "").endswith(".error"):  # copilot
            is_error = True
            result = (ev.get("data") or {}).get("message") or result
        msg = ev.get("message") or {}
        if ev.get("type") == "message_end" and msg.get("role") == "assistant":  # pi
            text = "".join(b.get("text", "") for b in msg.get("content") or [] if b.get("type") == "text")
            if text:
                result = text
            if msg.get("stopReason") == "error":
                is_error = True
                result = msg.get("errorMessage") or result
        t = ev.get("type")  # codex
        if t == "thread.started":
            session_id = ev.get("thread_id") or session_id
        elif t == "item.completed" and (ev.get("item") or {}).get("type") == "agent_message":
            result = ev["item"].get("text") or result
        elif t in ("turn.failed", "error"):
            is_error = True
            result = (ev.get("error") or {}).get("message") or ev.get("message") or result
    if not result:
        result = "\n".join(lines[-15:]) or "(no output)"
    db.upsert_worker(name, status="error" if is_error else "idle", session_id=session_id, last_result=result)
    return not is_error, result


def turn_started(name: str) -> float:
    """When the worker's current turn was launched (its prompt file's mtime); 0 if unknown."""
    w = db.get_worker(name)
    p = LOGS / name / f"turn{w['turn']}.prompt"
    return p.stat().st_mtime if p.exists() else 0.0


def mark_error(name: str, message: str) -> None:
    db.upsert_worker(name, status="error", last_result=message)


RECOVERY_PROMPT = ("[agent hub] Your previous turn was interrupted ({reason}) before it finished. Check the current "
                   "state of the work (files, processes, git) and continue the task. Avoid commands that wait for "
                   "interactive input. The interrupted turn's instructions were:\n\n{task}")


def _turn_task(name: str, turn: int) -> str:
    """The instructions of a turn, unwrapped from any recovery prompts around them."""
    prompt = LOGS / name / f"turn{turn}.prompt"
    task = prompt.read_text() if prompt.exists() else ""
    marker = "The interrupted turn's instructions were:\n\n"
    while task.startswith("[agent hub] Your previous turn") and marker in task:
        task = task.split(marker, 1)[1]
    return task


def retry(name: str, reason: str = "the user asked to retry it") -> str:
    """Resume a worker's last task in a new turn (its agent session keeps the context)."""
    w = db.get_worker(name)
    if not w or w["status"] == "killed":
        return f"No worker named {name!r}."
    if w["status"] == "running":
        return f"Worker {name!r} is running; nothing to retry."
    if updating():
        return UPDATING_MSG
    _launch(name, RECOVERY_PROMPT.format(reason=reason, task=_turn_task(name, w["turn"]) or w["last_task"] or ""))
    return f"Retrying {name!r} (turn {w['turn'] + 1})."


def _pid_alive(pid_file: Path) -> bool:
    try:
        pid = int(pid_file.read_text().strip())
        # Guard against pid reuse: the process must still be this turn's script.
        return pid_file.with_suffix(".sh").name in Path(f"/proc/{pid}/cmdline").read_text()
    except (OSError, ValueError):
        return False


def _window_pid(name: str) -> int | None:
    """Pid of the worker window's live process (fallback for turns started before pid files existed)."""
    r = _tmux("list-panes", "-t", f"{TMUX_SESSION}:{name}", "-F", "#{pane_pid} #{pane_dead}")
    try:
        pid, dead = r.stdout.split()[:2]
        return int(pid) if r.returncode == 0 and dead == "0" else None
    except ValueError:
        return None


def _tree(pid: int) -> list[int]:
    """pid and all its descendants."""
    children: dict[int, list[int]] = {}
    for st in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = st.read_text().rsplit(")", 1)[1].split()
            children.setdefault(int(fields[1]), []).append(int(st.parent.name))
        except (OSError, IndexError, ValueError):
            continue
    out, todo = [], [pid]
    while todo:
        p = todo.pop()
        out.append(p)
        todo += children.get(p, [])
    return out


def _cpu_seconds(pids: list[int]) -> float:
    ticks = 0
    for p in pids:
        try:
            fields = Path(f"/proc/{p}/stat").read_text().rsplit(")", 1)[1].split()
            ticks += int(fields[11]) + int(fields[12])  # utime + stime
        except (OSError, IndexError, ValueError):
            continue
    return ticks / os.sysconf("SC_CLK_TCK")


def _kill_turn(name: str, pid: int) -> None:
    for p in reversed(_tree(pid)):
        try:
            os.kill(p, signal.SIGTERM)
        except OSError:
            pass
    _tmux("kill-window", "-t", f"{TMUX_SESSION}:{name}")


# name -> {"cpu": last cpu seconds, "active": last time output or cpu moved, "warned": bool}
_activity: dict[str, dict] = {}


def _interrupt(name: str, reason: str) -> tuple[str, str]:
    """Mark the current turn interrupted and resume it if allowed. Returns a (level, message) event."""
    w = db.get_worker(name)
    out = LOGS / name / f"turn{w['turn']}.jsonl"
    lines = out.read_text().splitlines() if out.exists() else []
    db.upsert_worker(name, status="interrupted", session_id=_session_from_log(lines, w["session_id"]),
                     last_result=f"Interrupted: {reason}")
    _activity.pop(name, None)
    if w["recoveries"] < AUTO_RESUME_MAX:
        db.upsert_worker(name, recoveries=w["recoveries"] + 1)
        _launch(name, RECOVERY_PROMPT.format(reason=reason, task=_turn_task(name, w["turn"])), recovery=True)
        return "warn", (f"⚠️ {name}: turn {w['turn']} was interrupted ({reason}). "
                        f"Resuming automatically (attempt {w['recoveries'] + 1}/{AUTO_RESUME_MAX}).")
    return "error", (f"❌ {name}: turn {w['turn']} was interrupted ({reason}) and the auto-resume limit is reached. "
                     f"Send /retry {name} to continue it.")


def supervise() -> list[tuple[str, str]]:
    """Reconcile running workers with reality; returns (level, message) events to report.
    Detects turns whose process is gone without finishing (tmux crash, closed window, Ctrl-C, reboot) and turns that
    stall (no output and no CPU for STALL_WARN_MIN; stopped after STALL_KILL_MIN), and resumes them."""
    ensure_tmux()
    if updating():  # the updater waits for idle; don't start recovery turns under it
        return []
    events, now = [], time.time()
    for name in running():
        w = db.get_worker(name)
        d = LOGS / name
        done, pid_file = d / f"turn{w['turn']}.exit", d / f"turn{w['turn']}.pid"
        prompt, out = d / f"turn{w['turn']}.prompt", d / f"turn{w['turn']}.jsonl"
        if done.exists():
            continue  # finished; collect() reports it
        started = prompt.stat().st_mtime if prompt.exists() else now
        pid = int(pid_file.read_text().strip()) if _pid_alive(pid_file) else None
        if pid is None and not pid_file.exists():
            pid = _window_pid(name)  # turn started before pid files existed
        if pid is None:
            if now - started < 30 and not pid_file.exists():
                continue  # still starting up
            time.sleep(0.5)
            if not done.exists():  # it may have finished in between
                events.append(_interrupt(name, "its process ended without finishing: tmux window closed or killed, "
                                               "tmux restarted, or the machine rebooted"))
            continue
        # Stall detection: output growth or CPU use in the turn's process tree both count as activity.
        cpu = _cpu_seconds(_tree(pid))
        a = _activity.setdefault(name, {"cpu": cpu, "active": started, "warned": False})
        if cpu - a["cpu"] > 1.0:
            a["active"] = now
        a["cpu"] = cpu
        if out.exists():
            a["active"] = max(a["active"], out.stat().st_mtime)
        quiet = (now - a["active"]) / 60
        if quiet >= STALL_KILL_MIN:
            _kill_turn(name, pid)
            events.append(_interrupt(name, f"stalled: no output or CPU activity for {quiet:.0f} minutes, probably "
                                           "waiting for input"))
        elif quiet >= STALL_WARN_MIN and not a["warned"]:
            a["warned"] = True
            last = output_tail(name, 3).replace("\n", " ")[:300]
            events.append(("warn", f"⏳ {name} looks stalled: no output or CPU activity for {quiet:.0f} minutes. "
                                   f"Last step: {last}\nIt will be stopped and resumed after {STALL_KILL_MIN:.0f} "
                                   f"minutes; /stop {name} kills it now."))
        elif quiet < STALL_WARN_MIN:
            a["warned"] = False
    return events


def running() -> list[str]:
    return [w["name"] for w in db.list_workers() if w["status"] == "running"]


_pi_cache: dict = {"at": 0.0, "models": []}


def _pi_allowed(model: str) -> bool:
    return any(fnmatch.fnmatch(model, pat) for pat in PI_MODEL_ALLOW)


def pi_models() -> list[dict]:
    """Models pi workers may use: what `pi --list-models` offers, filtered by PI_MODEL_ALLOW,
    as {"id": "provider/model", "name": notes from models.json}. Cached for two minutes."""
    if time.time() - _pi_cache["at"] < 120:
        return _pi_cache["models"]
    notes = {}
    try:
        for p, cfg in json.loads(PI_MODELS.read_text())["providers"].items():
            notes |= {f"{p}/{m['id']}": m.get("name", "") for m in cfg.get("models", [])}
    except (OSError, ValueError, KeyError):
        pass
    out = subprocess.run([PI_BIN, "--list-models", "--offline"], capture_output=True, text=True, timeout=30).stdout
    ids = [f"{c[0]}/{c[1]}" for c in (line.split() for line in out.splitlines()[1:]) if len(c) >= 2] or list(notes)
    models = [{"id": mid, "name": notes.get(mid, "")} for mid in ids if _pi_allowed(mid)]
    _pi_cache.update(at=time.time(), models=models)
    return models


def codex_models() -> list[dict]:
    """Pickable codex models, from codex's own cache (filled once codex has talked to the backend)."""
    try:
        items = json.loads(CODEX_MODELS_CACHE.read_text())["models"]
    except (OSError, ValueError, KeyError):
        return []
    return [{"id": m["slug"], "name": m.get("description") or m.get("display_name") or ""}
            for m in items if m.get("slug") and m.get("visibility") != "hide"]
