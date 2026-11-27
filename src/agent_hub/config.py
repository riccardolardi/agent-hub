import os
from pathlib import Path

HOME = Path.home()
ROOT = Path(os.environ.get("HUB_ROOT", HOME / "agent-hub"))
LOGS = ROOT / "logs"
SESSIONS = ROOT / "sessions"
DB_PATH = ROOT / "state.db"
ARTIFACTS = ROOT / "artifacts"  # files workers make for the user; served by the dashboard
# Where the dashboard is reachable (e.g. https://<host>.<tailnet>.ts.net via tailscale serve); artifact links in
# Telegram point here. Empty = files are attached without a link.
DASHBOARD_URL = os.environ.get("DASHBOARD_URL", "").rstrip("/")

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
ALLOWED_USER_IDS = {int(x) for x in os.environ.get("ALLOWED_USER_IDS", "").split(",") if x.strip()}

# Where workers may run; relative cwds resolve under here.
PROJECTS_DIR = Path(os.environ.get("PROJECTS_DIR", HOME / "projects")).expanduser()

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/")
# Free text appended to the brain's description of the setup (machine names, nicknames you use for them).
BRAIN_SETUP_NOTES = os.environ.get("BRAIN_SETUP_NOTES", "").strip()

# Brain (the agent you chat with on Telegram): engine claude | codex | copilot | pi (local Ollama models).
# /brain in Telegram switches at runtime.
BRAIN_ENGINE = os.environ.get("BRAIN_ENGINE", "claude")
# Model for BRAIN_ENGINE; empty = that engine's default below (claude: Claude Code's default).
BRAIN_MODEL = os.environ.get("BRAIN_MODEL", "") or None
BRAIN_CODEX_MODEL = os.environ.get("BRAIN_CODEX_MODEL", "") or None
BRAIN_COPILOT_MODEL = os.environ.get("BRAIN_COPILOT_MODEL", "gpt-6-luna")
BRAIN_LOCAL_MODEL = os.environ.get("BRAIN_LOCAL_MODEL", "ollama/qwen3.6-code-128k:latest")

# Worker defaults; every spawn can override kind/model/permission_mode.
DEFAULT_WORKER_KIND = os.environ.get("DEFAULT_WORKER_KIND", "claude")
DEFAULT_CLAUDE_MODEL = os.environ.get("DEFAULT_CLAUDE_MODEL", "")
DEFAULT_PI_MODEL = os.environ.get("DEFAULT_PI_MODEL", "")
DEFAULT_CODEX_MODEL = os.environ.get("DEFAULT_CODEX_MODEL", "")
# Comma-separated glob patterns of the only pi models offered (dashboard, orchestrator, spawn).
# pi is for the local Ollama models; ChatGPT and Copilot go through the codex and copilot CLIs.
PI_MODEL_ALLOW = [x.strip() for x in os.environ.get("PI_MODEL_ALLOW", "ollama/*").split(",") if x.strip()]
# Copilot CLI models offered (verified in Copilot CLI against the subscription, 2026-11-06; Claude models deliberately
# left out). Copilot retires models over time: the updater's smoke test runs DEFAULT_COPILOT_MODEL to catch that.
COPILOT_MODELS = [x.strip() for x in os.environ.get("COPILOT_MODELS", ",".join([
    "gpt-6-luna", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.3-codex",
    "gemini-3.8-flash", "grok-4.7", "grok-4.6", "kimi-k3", "mai-code-1.1-flash",
])).split(",") if x.strip()]
# Always passed explicitly: Copilot CLI's own default model is a Claude one.
DEFAULT_COPILOT_MODEL = os.environ.get("DEFAULT_COPILOT_MODEL", "gpt-5.3-codex")
# Codex sandbox: read-only | workspace-write | danger-full-access (workspace-write blocks network access).
CODEX_SANDBOX = os.environ.get("CODEX_SANDBOX", "workspace-write")
WORKER_PERMISSION_MODE = os.environ.get("WORKER_PERMISSION_MODE", "acceptEdits")

# Self-healing: interrupted or stalled turns are resumed automatically this many times per task (0 = only notify).
AUTO_RESUME_MAX = int(os.environ.get("AUTO_RESUME_MAX", 2))
# A running turn with no new output and no CPU activity is reported after STALL_WARN_MIN and stopped (then resumed)
# after STALL_KILL_MIN minutes.
STALL_WARN_MIN = float(os.environ.get("STALL_WARN_MIN", 10))
STALL_KILL_MIN = float(os.environ.get("STALL_KILL_MIN", 45))

# CLI self-updates (agent-update.timer, /update): only releases at least this many days old are installed.
UPDATE_MIN_AGE_DAYS = float(os.environ.get("UPDATE_MIN_AGE_DAYS", 3))
# HOLD_<TOOL>=1 skips a tool (CLAUDE, CODEX, COPILOT, PI, SDK, CCSTATUSLINE), e.g. HOLD_CODEX=1.
UPDATE_HOLDS = {k.removeprefix("HOLD_").lower() for k, v in os.environ.items() if k.startswith("HOLD_") and v}

TMUX_SESSION = os.environ.get("TMUX_SESSION", "agents")
# Dedicated tmux server (tmux -L agents) so workers outlive hub restarts and stay out of personal tmux.
TMUX_SOCKET = os.environ.get("TMUX_SOCKET", "agents")
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
PI_BIN = os.environ.get("PI_BIN", "pi")
CODEX_BIN = os.environ.get("CODEX_BIN", "codex")
COPILOT_BIN = os.environ.get("COPILOT_BIN", "copilot")
# GitHub OAuth token for Copilot CLI (COPILOT_GITHUB_TOKEN), so it works when the GNOME keyring is locked after a
# reboot. Kept in its own 0600 file and only exported to copilot processes, never put on a command line.
COPILOT_TOKEN_FILE = Path(os.environ.get("COPILOT_TOKEN_FILE", ROOT / "copilot-token")).expanduser()


def copilot_token() -> str | None:
    try:
        return COPILOT_TOKEN_FILE.read_text().strip() or None
    except OSError:
        return None

for d in (LOGS, SESSIONS, PROJECTS_DIR):
    d.mkdir(parents=True, exist_ok=True)
