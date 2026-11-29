"""Telegram front end: allowlisted chat → brain, plus worker completion notifications."""

import asyncio
import logging
import os
import socket
import sys
import tempfile

from telegram import Update
from telegram.constants import ChatAction
from telegram.error import BadRequest
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from . import artifacts, brain, db, direct, fmt, voice, workers
from .config import ALLOWED_USER_IDS, TELEGRAM_TOKEN

log = logging.getLogger("agent_hub")


async def _reply(bot, chat_id: int, text: str) -> list[int]:
    """Send Markdown text, formatted and in Telegram-sized chunks; returns the ids of the messages sent."""
    ids = []
    for part, entities in fmt.chunks(text):
        try:
            msg = await bot.send_message(chat_id, part, entities=entities)
        except BadRequest as e:  # Telegram rejected the formatting: the text still has to arrive
            log.warning("formatted send failed (%s); sending without formatting", e)
            msg = await bot.send_message(chat_id, part)
        ids.append(msg.message_id)
    return ids


async def _typing(bot, chat_id: int, action: str = ChatAction.TYPING) -> None:
    while True:
        await bot.send_chat_action(chat_id, action)
        await asyncio.sleep(4)


async def _handle(bot, chat_id: int, prompt: str) -> None:
    db.kv_set("notify_chat", str(chat_id))
    t = asyncio.create_task(_typing(bot, chat_id))
    try:
        reply = await brain.ask(prompt)
    except Exception as e:
        log.exception("brain failed")
        reply = f"Brain error: {e}"
    finally:
        t.cancel()
    await _reply(bot, chat_id, reply)


def _target(update: Update) -> str | None:
    """The worker this message should go to directly: the one a replied-to message was about, else the /talk target."""
    replied = update.message.reply_to_message
    if replied:
        name = direct.worker_for_reply(update.effective_chat.id, replied.message_id)
        if name:
            return name
    return direct.talking_to()


async def _route(bot, update: Update, text: str) -> None:
    """Send to a worker's session directly if the message is aimed at one, otherwise to the brain."""
    chat_id = update.effective_chat.id
    name = _target(update)
    if not name:
        await _handle(bot, chat_id, text)
        return
    db.kv_set("notify_chat", str(chat_id))
    ack = await asyncio.to_thread(direct.send, name, text)
    ids = await _reply(bot, chat_id, f"→ {ack}")
    direct.remember(chat_id, ids, name)  # replying to the ack reaches the same worker


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _route(ctx.bot, update, update.message.text)


async def on_voice(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    media = update.message.voice or update.message.audio
    t = asyncio.create_task(_typing(ctx.bot, chat_id, ChatAction.RECORD_VOICE))
    try:
        with tempfile.NamedTemporaryFile(suffix=".ogg") as f:
            await (await media.get_file()).download_to_drive(f.name)
            text = await asyncio.to_thread(voice.transcribe, f.name)
    except Exception as e:
        log.exception("transcription failed")
        await update.message.reply_text(f"Couldn't transcribe that: {e}")
        return
    finally:
        t.cancel()
    if not text:
        await update.message.reply_text("I couldn't make out any speech in that.")
        return
    await update.message.reply_text(f"🎙 {text}")
    await _route(ctx.bot, update, f"[voice message, transcribed; may contain transcription errors]\n{text}")


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    rows = db.list_workers()
    text = "\n".join(f"{w['name']}: {w['kind']}/{w['model'] or 'default'} {w['status']} (turn {w['turn']})"
                     for w in rows) or "No workers."
    talk = direct.talking_to()
    line = f"Talking directly to: {talk} (/talk off to stop)\n" if talk else ""
    await update.message.reply_text(f"Brain: {brain.describe()}\n{line}\n{text}")


async def cmd_talk(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(direct.talk(ctx.args))


async def cmd_workers(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _reply(ctx.bot, update.effective_chat.id, direct.list_text())


async def cmd_new(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    brain.reset()
    await update.message.reply_text(f"Brain conversation reset ({brain.describe()}). Workers untouched.")


async def cmd_brain(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(brain.switch(" ".join(ctx.args)))


async def cmd_stop(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not ctx.args:
        await update.message.reply_text("Usage: /stop <worker>")
        return
    await update.message.reply_text(workers.kill(ctx.args[0]))


def _sd_notify(state: str) -> None:
    """Tell systemd we're alive (WatchdogSec in agent-hub.service restarts the hub if these stop)."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        s.connect("\0" + addr[1:] if addr.startswith("@") else addr)
        s.send(state.encode())


async def _notify(bot, text: str, worker: str | None = None) -> None:
    """Message the user; if it's about a worker, replying to it later goes straight to that worker."""
    chat = db.kv_get("notify_chat")
    if chat:
        ids = await _reply(bot, int(chat), text)
        if worker:
            direct.remember(int(chat), ids, worker)


async def _send_files(bot, name: str, files: list) -> None:
    """Attach a finished turn's artifacts; replying to one continues with the worker, like its message."""
    chat = db.kv_get("notify_chat")
    if not chat:
        return
    for path in files[:artifacts.MAX_FILES]:
        caption = f"{name}: {path.name}\n{artifacts.url(path)}".strip()
        try:
            if path.stat().st_size > artifacts.MAX_SEND:
                msg = await bot.send_message(int(chat), f"{caption}\n(too big to attach; open the link)")
            elif artifacts.is_photo(path):
                with path.open("rb") as f:
                    msg = await bot.send_photo(int(chat), f, caption=caption)
            else:
                with path.open("rb") as f:
                    msg = await bot.send_document(int(chat), f, filename=path.name, caption=caption)
        except Exception as e:
            log.exception("sending artifact %s failed", path)
            msg = await bot.send_message(int(chat), f"{caption}\n(couldn't attach it: {e})")
        direct.remember(int(chat), [msg.message_id], name)


_heal_lock = asyncio.Lock()


async def heal(bot) -> int:
    """Run the self-healing supervisor once; returns how many problems it reported."""
    async with _heal_lock:  # the periodic run and /heal must not both resume the same turn
        events = await asyncio.to_thread(workers.supervise)
    for _level, text in events:
        log.warning(text)
        await _notify(bot, text)
    return len(events)


async def watch_workers(app: Application) -> None:
    failures: dict[str, int] = {}
    tick = 0
    while True:
        _sd_notify("WATCHDOG=1")
        if tick % 10 == 0:  # every 30s, and right at startup (catches turns cut off by a reboot or crash)
            try:
                await heal(app.bot)
            except Exception:
                log.exception("supervisor failed")
        tick += 1
        for name in workers.running():
            try:
                res = workers.collect(name)
                failures.pop(name, None)
            except Exception as e:
                log.exception("collect %s failed", name)
                failures[name] = failures.get(name, 0) + 1
                if failures[name] >= 5:  # don't retry an unreadable result forever
                    failures.pop(name)
                    workers.mark_error(name, f"Could not read the turn's result: {e}")
                    await _notify(app.bot, f"❌ {name}: could not read the turn's result ({e}).", worker=name)
                continue
            if res:
                ok, text = res
                files = artifacts.new_since(name, workers.turn_started(name))
                files += [p for p in artifacts.mentioned(name, text) if p not in files]
                extra = f"\n\n📎 {len(files)} file(s) attached below." if files else ""
                await _notify(app.bot, f"{'✅' if ok else '❌'} {name} finished:\n\n" + text[:3500] + extra
                              + "\n\n↩️ Reply to this message to continue with this worker.", worker=name)
                await _send_files(app.bot, name, files)
        await asyncio.sleep(3)


async def cmd_retry(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not ctx.args:
        await update.message.reply_text("Usage: /retry <worker>")
        return
    await update.message.reply_text(workers.retry(ctx.args[0]))


async def cmd_update(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/update check: list due updates. /update: run the updater now (report arrives when it's done)."""
    if ctx.args[:1] == ["check"]:
        await update.message.reply_text("Checking for CLI updates…")
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "agent_hub.updater", "--check",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await proc.communicate()
        await update.message.reply_text(out.decode(errors="replace")[-3500:] or "(no output)")
        return
    db.kv_set("update_requested", "1")
    proc = await asyncio.create_subprocess_exec("systemctl", "--user", "start", "--no-block", "agent-update.service")
    await proc.wait()
    await update.message.reply_text("Updating the agent CLIs: it waits for running work to finish, then installs, "
                                    "smoke-tests and reports here. /update check lists what's due.")


async def cmd_heal(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    n = await heal(ctx.bot)
    await update.message.reply_text("Health check done: all workers look fine." if not n else f"Health check done: {n} issue(s) reported above.")


async def post_init(app: Application) -> None:
    workers.ensure_tmux()
    app.bot_data["watcher"] = asyncio.create_task(watch_workers(app))


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if not TELEGRAM_TOKEN or not ALLOWED_USER_IDS:
        raise SystemExit("Set TELEGRAM_TOKEN and ALLOWED_USER_IDS in ~/agent-hub/.env")
    allowed = filters.User(user_id=ALLOWED_USER_IDS)
    app = Application.builder().token(TELEGRAM_TOKEN).post_init(post_init).concurrent_updates(True).build()
    app.add_handler(CommandHandler("status", cmd_status, filters=allowed))
    app.add_handler(CommandHandler("talk", cmd_talk, filters=allowed))
    app.add_handler(CommandHandler("workers", cmd_workers, filters=allowed))
    app.add_handler(CommandHandler("new", cmd_new, filters=allowed))
    app.add_handler(CommandHandler("stop", cmd_stop, filters=allowed))
    app.add_handler(CommandHandler("brain", cmd_brain, filters=allowed))
    app.add_handler(CommandHandler("retry", cmd_retry, filters=allowed))
    app.add_handler(CommandHandler("heal", cmd_heal, filters=allowed))
    app.add_handler(CommandHandler("update", cmd_update, filters=allowed))
    app.add_handler(MessageHandler(allowed & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(allowed & (filters.VOICE | filters.AUDIO), on_voice))
    # bootstrap_retries=-1: keep retrying at boot until the network is up instead of crashing.
    app.run_polling(allowed_updates=Update.ALL_TYPES, bootstrap_retries=-1)
