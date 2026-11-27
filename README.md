# agent-hub

A Telegram-driven orchestrator that runs coding-agent sessions on the ThinkPad, plus a small web dashboard.

You chat with the orchestrator ("brain") on Telegram, by text or voice note. It runs on Claude (Claude Agent SDK)
by default; `/brain chatgpt|copilot|local [model]` switches it to Codex CLI, Copilot CLI or pi on a local Ollama model,
and `/brain claude` switches back. All engines use the same tools via the hub's MCP server.
It spawns and drives persistent **workers**, one kind per subscription:

| kind      | runs                             | models                                                        |
|-----------|----------------------------------|---------------------------------------------------------------|
| `claude`  | Claude Code (`claude -p`)        | sonnet / opus / haiku (Claude subscription)                   |
| `codex`   | OpenAI Codex CLI (`codex exec`)  | ChatGPT subscription models                                   |
| `copilot` | GitHub Copilot CLI (`copilot -p`)| Copilot subscription: GPT, Gemini, Grok, Kimi (no Claude, see `COPILOT_MODELS`) |
| `pi`      | pi coding agent                  | local `ollama/*` models on the Ubuntu box only (`PI_MODEL_ALLOW`) |

Each worker turn is a headless run that resumes the worker's session, inside a window of a dedicated
tmux server, so workers survive hub restarts and can be watched live. You get a Telegram message when a
worker finishes.

## Self-healing

- The hub's supervisor (every 30s and at startup) checks every running turn against reality. A turn whose process
  ended without finishing (window closed or Ctrl-C'd, tmux restarted, reboot) is marked `interrupted` and resumed in
  the same agent session with a recovery prompt, up to `AUTO_RESUME_MAX` times per task; you get a Telegram message.
- A turn with no new output and no CPU activity in its process tree for `STALL_WARN_MIN` minutes triggers a warning;
  after `STALL_KILL_MIN` it is stopped and resumed the same way. Long-but-busy commands (builds, installs) don't count.
- Headless turns run with git/ssh/apt/npm set to fail instead of prompting for input.
- `agent-tmux` always restarts and keeps the server up with no sessions; the hub only starts tmux through systemd and
  recreates the `agents` session if it was closed.
- `agent-hub` has a systemd watchdog (restarted if its event loop hangs); brain calls time out after 15 minutes.
- Telegram: `/retry <worker>` resumes an interrupted or failed task, `/heal` runs the check now. The dashboard shows
  `interrupted` workers with a Retry button.

## CLI updates

`agent-update.timer` runs `agent-hub-update` nightly (04:00); `/update` runs it now and `/update check` lists what's due.
For each tool (Claude Code from the AUR, the claude-agent-sdk the brain bundles, Codex, Copilot, pi, ccstatusline) it
picks the newest release at least `UPDATE_MIN_AGE_DAYS` old, waits until no turn or brain reply is running (new ones
are refused meanwhile), installs it, runs a one-turn smoke test through the real worker path (`smoke.py`, on a
throwaway hub root and tmux server) and rolls back to the previous version if that fails. Results go to Telegram;
nightly runs stay quiet when nothing changed. `HOLD_<TOOL>=1` skips a tool. Copilot's own auto-update is disabled
(`COPILOT_AUTO_UPDATE=false`) so the updater controls its version. An SDK update commits `uv.lock` locally and
restarts the hub.

## Layout

- `src/agent_hub/__init__.py`: Telegram bot (allowlist, voice notes, `/status`, `/new`, `/stop <worker>`)
- `src/agent_hub/brain.py`: orchestrator engines (claude / codex / copilot / pi), switching, sessions
- `src/agent_hub/tools.py`, `mcp_server.py`: the orchestrator's tools (spawn/send/kill workers, list models, ask local LLM) as a stdio MCP server
- `src/agent_hub/brain_ext.ts`: pi extension that gives only the orchestrator's pi runs the hub tools
- `src/agent_hub/workers.py`: worker lifecycle, tmux, log parsing, history
- `src/agent_hub/dashboard.py`, `dashboard.html`: web dashboard (workers, full per-turn history, spawn/send/kill)
- `src/agent_hub/voice.py`: voice-note transcription (faster-whisper, local CPU)
- `src/agent_hub/updater.py`, `smoke.py`: CLI self-updates with smoke tests and rollback
- `deploy/systemd/`: user units (`agent-hub`, `agent-dashboard`, `agent-tmux`, `agent-update` + timer)

Runtime state (gitignored): `.env`, `state.db`, `logs/<worker>/turnN.*`, `sessions/`.

## Setup

```sh
cp .env.example .env          # fill in TELEGRAM_TOKEN
uv sync
cp deploy/systemd/*.service deploy/systemd/*.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agent-tmux agent-hub agent-dashboard agent-update.timer
sudo loginctl enable-linger $USER   # keep running without a login session
tailscale serve --bg --https=443 http://127.0.0.1:8787   # dashboard on the tailnet only
```

Prerequisites: `claude` (logged in), `codex` (`codex login --device-auth`), `copilot` (`copilot login`),
`pi` with `~/.pi/agent/models.json` pointing at Ollama, `tmux`, `uv`.
Copilot CLI keeps its token in the GNOME keyring, which stays locked after a reboot until a desktop login. So the
hub passes `COPILOT_GITHUB_TOKEN` to copilot processes from `copilot-token` (0600, gitignored; `COPILOT_TOKEN_FILE`),
the OAuth token from `copilot login`. Refresh the file after logging Copilot in again:
`secret-tool lookup service copilot-cli username https://github.com:<user>:github > copilot-token`.

## Using it

- Telegram: "spawn a codex worker on gpt-6-astra to …", "ask kat to review that", voice notes work too.
- Dashboard: `https://<host>.<tailnet>.ts.net` (tailnet only; there is no app-level auth).
- Watch workers live: `ssh <host> -t tmux -L agents attach`
