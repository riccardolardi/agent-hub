"""Direct lines to workers, bypassing the brain.

Two ways in: replying to a message the hub sent about a worker (its "finished" notification, or the ack of a direct
message), or /talk <name>, which routes every message to that worker until /talk off.
"""

import time

from . import db, workers

REPLY_KEY = "reply:{chat}:{msg}"  # Telegram message id → worker it was about
TALK_KEY = "talk_to"              # worker the user is currently talking to, if any
PREVIEW = 60


def remember(chat_id: int, message_ids: list[int], name: str) -> None:
    """Note that these hub messages are about worker `name`, so replying to them reaches it."""
    for mid in message_ids:
        db.kv_set(REPLY_KEY.format(chat=chat_id, msg=mid), name)


def worker_for_reply(chat_id: int, message_id: int) -> str | None:
    return db.kv_get(REPLY_KEY.format(chat=chat_id, msg=message_id))


def _alive(name: str) -> bool:
    w = db.get_worker(name)
    return bool(w) and w["status"] != "killed"


def talking_to() -> str | None:
    """The /talk target, dropped automatically once that worker has been killed."""
    name = db.kv_get(TALK_KEY)
    if name and not _alive(name):
        db.kv_set(TALK_KEY, None)
        return None
    return name


def talk(args: list[str]) -> str:
    """/talk <name> starts a direct conversation, /talk off ends it, /talk alone says who you're talking to."""
    if not args:
        name = talking_to()
        return (f"Talking directly to {name}. /talk off to go back to the brain." if name
                else "Messages go to the brain. /talk <worker> to talk to one directly (/workers lists them).")
    if args[0].lower() in ("off", "brain", "stop", "end"):
        name = talking_to()
        db.kv_set(TALK_KEY, None)
        return f"Stopped talking to {name}; messages go to the brain again." if name else "Messages already go to the brain."
    name = args[0]
    if not _alive(name):
        return f"No worker named {name!r}. /workers lists them."
    db.kv_set(TALK_KEY, name)
    w = db.get_worker(name)
    note = " It's still working on its current task; messages sent now will be refused until it's done." \
        if w["status"] == "running" else ""
    return f"Now talking directly to {name} ({w['kind']}, turn {w['turn']}). /talk off to go back to the brain.{note}"


def _age(ts: float | None) -> str:
    if not ts:
        return "?"
    mins = int((time.time() - ts) / 60)
    if mins < 60:
        return f"{mins}m"
    return f"{mins // 60}h" if mins < 48 * 60 else f"{mins // 1440}d"


def list_text() -> str:
    """/workers: every live worker, newest first, with what it last worked on."""
    rows = db.list_workers()
    if not rows:
        return "No workers yet. Ask the brain to start one."
    current = talking_to()
    lines = []
    for w in rows:
        task = " ".join((w["last_task"] or "").split())
        task = task[:PREVIEW] + ("…" if len(task) > PREVIEW else "")
        mark = "👉 " if w["name"] == current else ""
        lines.append(f"{mark}{w['name']} · {w['kind']} · {w['status']} · turn {w['turn']} · {_age(w['updated'])} ago\n   {task}")
    return ("\n".join(lines) + "\n\nReply to a worker's message, or /talk <name>, to continue its session directly.")


def send(name: str, text: str) -> str:
    """Hand a message straight to a worker's session (a new turn that resumes it)."""
    return workers.send(name, text)
