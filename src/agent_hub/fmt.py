"""Agents answer in Markdown, which Telegram shows literally (**bold**, ## titles). This turns it into plain text plus
Telegram message entities, split into messages that fit, without cutting a formatting span in half."""

import logging

import telegramify_markdown
from telegram import MessageEntity

log = logging.getLogger(__name__)
LIMIT = 4096  # Telegram's maximum message length, in UTF-16 code units


def chunks(markdown: str) -> list[tuple[str, list[MessageEntity]]]:
    """(text, entities) per Telegram message; falls back to the raw text, unformatted, if conversion fails."""
    try:
        text, entities = telegramify_markdown.convert(markdown)
        parts = telegramify_markdown.split_entities(text, entities, LIMIT)
        return [(part, [MessageEntity(**e.to_dict()) for e in ents]) for part, ents in parts] or [(markdown, [])]
    except Exception:
        log.exception("markdown conversion failed; sending unformatted")
        return [(markdown[i:i + 4000], []) for i in range(0, len(markdown), 4000)] or [("(empty)", [])]
