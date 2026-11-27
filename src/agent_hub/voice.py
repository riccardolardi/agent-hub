"""Local speech-to-text for Telegram voice notes (faster-whisper on CPU)."""

import os
import threading

from faster_whisper import WhisperModel

WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "small")
# Empty = auto-detect per message.
WHISPER_LANGUAGE = os.environ.get("WHISPER_LANGUAGE", "") or None

_model: WhisperModel | None = None
_lock = threading.Lock()


def _get_model() -> WhisperModel:
    global _model
    with _lock:
        if _model is None:
            _model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
        return _model


def transcribe(path: str) -> str:
    """Blocking; run it in a thread. Telegram's .ogg/opus is decoded directly (no ffmpeg needed)."""
    segments, _info = _get_model().transcribe(path, language=WHISPER_LANGUAGE, vad_filter=True, beam_size=5)
    return " ".join(s.text.strip() for s in segments).strip()
