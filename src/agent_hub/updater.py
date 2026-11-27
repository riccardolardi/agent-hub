"""Self-updater for the agent CLIs (agent-update.timer nightly, or /update in Telegram).

For each tool it picks the newest release that is at least UPDATE_MIN_AGE_DAYS old, waits until no worker turn or
brain reply is running, installs it, smoke-tests it through the hub's real worker path (smoke.py) and rolls back to
the previous version if the test fails. Results go to Telegram.

    agent-hub-update            check and apply (quiet when nothing is due)
    agent-hub-update --check    only report what would be updated
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from . import db, workers
from .config import COPILOT_TOKEN_FILE, DEFAULT_COPILOT_MODEL, OLLAMA_URL, ROOT, TELEGRAM_TOKEN, UPDATE_HOLDS, UPDATE_MIN_AGE_DAYS

REPO = Path(__file__).resolve().parents[2]  # the agent-hub checkout (pyproject.toml, uv.lock)
BACKUPS = ROOT / "update-backups"
UV = shutil.which("uv") or str(Path.home() / ".local/bin/uv")
MAX_WAIT = 3 * 3600  # how long to wait for running work to finish before deferring to the next run


def _run(cmd: list[str], timeout: int = 1800, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)


def _vkey(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v))


def _stable(v: str) -> bool:
    return re.fullmatch(r"\d+(\.\d+)+", v) is not None


def _age_days(t: datetime) -> float:
    return (datetime.now(timezone.utc) - t).total_seconds() / 86400


def _newest_old_enough(times: dict[str, datetime]) -> str | None:
    cutoff = datetime.now(timezone.utc) - timedelta(days=UPDATE_MIN_AGE_DAYS)
    ok = [v for v, t in times.items() if t <= cutoff]
    return max(ok, key=_vkey) if ok else None


def _npm_times(pkg: str) -> dict[str, datetime]:
    out = json.loads(_run(["npm", "view", pkg, "time", "--json"], timeout=120).stdout or "{}")
    return {v: datetime.fromisoformat(t.replace("Z", "+00:00")) for v, t in out.items() if _stable(v)}


def _npm_installed(pkg: str) -> str | None:
    deps = json.loads(_run(["npm", "ls", "-g", "--json", "--depth=0"], timeout=120).stdout or "{}").get("dependencies", {})
    return (deps.get(pkg) or {}).get("version")


@dataclass
class Plan:
    tool: "Tool"
    current: str | None
    target: str | None = None
    note: str = ""


@dataclass
class Tool:
    name: str        # key for HOLD_<NAME> and reports
    smoke: list[str] = field(default_factory=list)  # args for `python -m agent_hub.smoke`; [] = custom/none

    def plan(self) -> Plan: ...
    def install(self, version: str) -> None: ...
    def rollback(self, plan: Plan) -> None: ...


class NpmTool(Tool):
    def __init__(self, name: str, pkg: str, smoke: list[str]):
        super().__init__(name, smoke)
        self.pkg = pkg

    def plan(self) -> Plan:
        current = _npm_installed(self.pkg)
        target = _newest_old_enough(_npm_times(self.pkg))
        if current and target and _vkey(target) > _vkey(current):
            return Plan(self, current, target)
        return Plan(self, current, note="up to date")

    def install(self, version: str) -> None:
        r = _run(["npm", "install", "-g", f"{self.pkg}@{version}"])
        if r.returncode:
            raise RuntimeError(r.stderr.strip()[-500:])

    def rollback(self, plan: Plan) -> None:
        self.install(plan.current)


class ClaudeAur(Tool):
    """Claude Code for the workers: the AUR package claude-code (which disables Claude's own updater). The AUR only
    builds its newest version, so that version is installed once its upstream release is old enough."""

    def plan(self) -> Plan:
        current = _run(["pacman", "-Q", "claude-code"]).stdout.split()[1]
        info = httpx.get("https://aur.archlinux.org/rpc/v5/info", params={"arg[]": "claude-code"}, timeout=30).json()
        aur = info["results"][0]["Version"]
        if _vkey(aur) <= _vkey(current):
            return Plan(self, current, note="up to date")
        released = _npm_times("@anthropic-ai/claude-code").get(aur.split("-")[0])
        if released is None or _age_days(released) < UPDATE_MIN_AGE_DAYS:
            age = f"{_age_days(released):.1f}" if released else "?"
            return Plan(self, current, note=f"AUR has {aur}, released {age} days ago; waiting")
        return Plan(self, current, aur)

    def install(self, version: str) -> None:
        current = _run(["pacman", "-Q", "claude-code"]).stdout.split()[1]
        BACKUPS.mkdir(parents=True, exist_ok=True)
        for pkg in (Path.home() / ".cache/yay/claude-code").glob(f"claude-code-{current}-*.pkg.tar.*"):
            shutil.copy2(pkg, BACKUPS / pkg.name)  # pacman -U target for a rollback
        r = _run(["yay", "-S", "--noconfirm", "--needed", "--answerclean", "None", "--answerdiff", "None",
                  "--answeredit", "None", "claude-code"])
        if r.returncode or _run(["pacman", "-Q", "claude-code"]).stdout.split()[1] != version:
            raise RuntimeError((r.stderr or r.stdout).strip()[-500:])

    def rollback(self, plan: Plan) -> None:
        backups = sorted(BACKUPS.glob(f"claude-code-{plan.current}-*.pkg.tar.*"))
        if not backups:
            raise RuntimeError(f"no package for {plan.current} to roll back to")
        r = _run(["sudo", "-n", "pacman", "-U", "--noconfirm", str(backups[-1])])
        if r.returncode:
            raise RuntimeError(r.stderr.strip()[-500:])


class AgentSdk(Tool):
    """claude-agent-sdk in the hub's venv; it bundles the Claude Code the brain runs on."""

    def _installed(self) -> str:
        py = REPO / ".venv/bin/python"
        return _run([str(py), "-c", "import importlib.metadata as m; print(m.version('claude-agent-sdk'))"]).stdout.strip()

    def plan(self) -> Plan:
        current = self._installed()
        rel = httpx.get("https://pypi.org/pypi/claude-agent-sdk/json", timeout=30).json()["releases"]
        times = {v: datetime.fromisoformat(files[0]["upload_time_iso_8601"].replace("Z", "+00:00"))
                 for v, files in rel.items() if files and _stable(v) and not any(f.get("yanked") for f in files)}
        target = _newest_old_enough(times)
        if target and _vkey(target) > _vkey(current):
            return Plan(self, current, target)
        return Plan(self, current, note="up to date")

    def install(self, version: str) -> None:
        self._lock_backup = (REPO / "uv.lock").read_bytes()
        for cmd in ([UV, "lock", "--upgrade-package", f"claude-agent-sdk=={version}"], [UV, "sync"]):
            r = _run(cmd, cwd=REPO)
            if r.returncode:
                raise RuntimeError(r.stderr.strip()[-500:])

    def rollback(self, plan: Plan) -> None:
        (REPO / "uv.lock").write_bytes(self._lock_backup)
        r = _run([UV, "sync"], cwd=REPO)
        if r.returncode:
            raise RuntimeError(r.stderr.strip()[-500:])


class StatusLine(NpmTool):
    """ccstatusline: not an agent, so the smoke test just renders a status line."""

    def check(self) -> tuple[bool, str]:
        sample = json.dumps({"model": {"display_name": "Test"}, "workspace": {"current_dir": str(Path.home())},
                             "cwd": str(Path.home()), "session_id": "x", "transcript_path": "/dev/null"})
        r = _run(["ccstatusline"], input=sample, timeout=60)
        return r.returncode == 0 and "Test" in r.stdout, (r.stdout or r.stderr).strip()[:200]


TOOLS: list[Tool] = [
    ClaudeAur("claude", ["worker", "claude", "haiku"]),
    AgentSdk("sdk", ["brain"]),
    NpmTool("codex", "@openai/codex", ["worker", "codex"]),
    NpmTool("copilot", "@github/copilot", ["worker", "copilot", DEFAULT_COPILOT_MODEL]),
    NpmTool("pi", "@earendil-works/pi-coding-agent", ["worker", "pi"]),
    StatusLine("ccstatusline", "ccstatusline", []),
]


def _ollama_up() -> bool:
    try:
        return httpx.get(f"{OLLAMA_URL}/v1/models", timeout=5).status_code == 200
    except httpx.HTTPError:
        return False


def smoke(tool: Tool) -> tuple[bool, str]:
    """One tiny real turn in a throwaway hub root and tmux server."""
    if isinstance(tool, StatusLine):
        return tool.check()
    with tempfile.TemporaryDirectory(prefix="agent-smoke-") as tmp:
        env = {**os.environ, "HUB_ROOT": tmp, "PROJECTS_DIR": f"{tmp}/projects", "TMUX_SESSION": "smoke",
               "TMUX_SOCKET": f"agents-smoke-{os.getpid()}-{tool.name}",  # own server: never the live one
               "COPILOT_TOKEN_FILE": str(COPILOT_TOKEN_FILE), "COPILOT_AUTO_UPDATE": "false"}
        try:
            r = _run([str(REPO / ".venv/bin/python"), "-m", "agent_hub.smoke", *tool.smoke], timeout=400, env=env)
            last = (r.stdout.strip().splitlines() or ["{}"])[-1]
            res = json.loads(last) if last.startswith("{") else {"ok": False, "detail": (r.stderr or r.stdout)[-300:]}
            return bool(res.get("ok")), res.get("detail", "")
        finally:
            _run(["tmux", "-L", env["TMUX_SOCKET"], "kill-server"], timeout=30)


def notify(text: str) -> None:
    chat = db.kv_get("notify_chat")
    if TELEGRAM_TOKEN and chat:
        try:
            httpx.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                       json={"chat_id": int(chat), "text": text[:4000]}, timeout=30)
        except httpx.HTTPError:
            pass
    print(text)


def plan_all() -> list[Plan]:
    plans = []
    for tool in TOOLS:
        if tool.name in UPDATE_HOLDS:
            plans.append(Plan(tool, None, note="held (HOLD_" + tool.name.upper() + ")"))
            continue
        try:
            plans.append(tool.plan())
        except Exception as e:
            plans.append(Plan(tool, None, note=f"check failed: {e}"))
    return plans


def _busy() -> bool:
    since = db.kv_get("brain_busy")
    brain = bool(since) and time.time() - float(since) < 1800
    return brain or bool(workers.running())


def _wait_idle() -> bool:
    deadline = time.time() + MAX_WAIT
    while _busy():
        if time.time() > deadline:
            return False
        time.sleep(120)
    return True


def apply(plans: list[Plan]) -> tuple[list[str], bool]:
    """Install, smoke-test and (on failure) roll back each plan. Returns report lines and whether the SDK changed."""
    lines, sdk_updated = [], False
    db.kv_set("updating", str(time.time()))
    try:
        for p in plans:
            name = f"{p.tool.name} {p.current} → {p.target}"
            if p.tool.name == "pi" and not _ollama_up():
                lines.append(f"⏸ {name}: skipped, Ollama unreachable for the smoke test")
                continue
            try:
                p.tool.install(p.target)
            except Exception as e:
                lines.append(f"❌ {name}: install failed ({str(e)[:200]})" + _try_rollback(p))
                continue
            ok, detail = smoke(p.tool)
            if ok:
                lines.append(f"✅ {name}")
                if isinstance(p.tool, AgentSdk):
                    sdk_updated = True
                    _run(["git", "commit", "-q", "-m", f"Update claude-agent-sdk to {p.target}", "uv.lock"], cwd=REPO)
            else:
                lines.append(f"↩️ {name}: smoke test failed ({detail[:200]})" + _try_rollback(p))
    finally:
        db.kv_set("updating", None)
    return lines, sdk_updated


def _try_rollback(p: Plan) -> str:
    try:
        p.tool.rollback(p)
    except Exception as e:
        return f"; ROLLBACK FAILED: {str(e)[:200]}"
    ok, detail = smoke(p.tool)
    return f"; rolled back to {p.current}" + ("" if ok else f", but the old version fails its smoke test too: {detail[:150]}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="only report what would be updated")
    args = ap.parse_args()

    plans = plan_all()
    due = [p for p in plans if p.target]
    if args.check:
        rows = [f"{'⬆️' if p.target else '·'} {p.tool.name}: {p.current or '?'}"
                + (f" → {p.target}" if p.target else f" ({p.note})") for p in plans]
        print(f"CLI updates (releases ≥ {UPDATE_MIN_AGE_DAYS:g} days old):\n" + "\n".join(rows))
        return
    manual = db.kv_get("update_requested") is not None  # set by /update: always report back
    db.kv_set("update_requested", None)
    if not due:
        (notify if manual else print)("🔄 CLI updates: everything is up to date.")
        return
    if not _wait_idle():
        notify("⏸ CLI updates deferred: workers were busy for 3 hours. Will try again at the next run.")
        return
    lines, sdk_updated = apply(due)
    if sdk_updated:
        _run(["systemctl", "--user", "restart", "agent-hub", "agent-dashboard"])  # load the new SDK
        lines.append("Restarted the hub to load the new SDK.")
    # Nightly runs stay quiet when they only skipped tools (e.g. pi while the Ollama box is off).
    report = notify if manual or any(not l.startswith("⏸") for l in lines) else print
    report("🔄 CLI updates\n" + "\n".join(lines))
    sys.exit(1 if any(l.startswith(("❌", "↩️")) for l in lines) else 0)


if __name__ == "__main__":
    main()
