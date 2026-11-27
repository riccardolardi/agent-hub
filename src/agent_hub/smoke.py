"""Smoke test used by the updater: `python -m agent_hub.smoke worker <kind> [model]` or `... brain`.

Runs one tiny turn through the real code path (tmux window, CLI flags, JSON log parsing) and prints
{"ok": bool, "detail": str}. The updater runs it with HUB_ROOT/PROJECTS_DIR/TMUX_SOCKET pointing at a throwaway
location, so it never touches the live hub's state or tmux server.
"""

import asyncio
import json
import sys
import time

PROMPT = "Reply with exactly: pong"
TIMEOUT = 240


def _worker(kind: str, model: str | None) -> tuple[bool, str]:
    from . import workers

    name = f"smoke-{kind}"
    msg = workers.spawn(name, PROMPT, kind=kind, model=model)
    if not msg.startswith("Spawned"):
        return False, msg
    try:
        deadline = time.time() + TIMEOUT
        while time.time() < deadline:
            res = workers.collect(name)
            if res:
                ok, text = res
                return ok and "pong" in text.lower(), text[:300]
            time.sleep(2)
        return False, f"no result within {TIMEOUT}s: {workers.output_tail(name, 5)[:300]}"
    finally:
        workers.kill(name)


def _brain() -> tuple[bool, str]:
    from . import brain

    brain.switch("claude")
    reply = asyncio.run(asyncio.wait_for(brain.ask(PROMPT), TIMEOUT))
    return "pong" in reply.lower(), reply[:300]


def main() -> None:
    try:
        if sys.argv[1] == "brain":
            ok, detail = _brain()
        else:
            ok, detail = _worker(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None)
    except Exception as e:  # report, don't crash: the updater decides what to do
        ok, detail = False, f"{type(e).__name__}: {e}"
    print(json.dumps({"ok": ok, "detail": detail}))


if __name__ == "__main__":
    main()
