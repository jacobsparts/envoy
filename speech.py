"""Speech synthesis helpers."""

from __future__ import annotations

from contextlib import closing
import json
import re
import threading

from env_config import get_phonon_setting, load_app_env


load_app_env()

DEFAULT_PHONON_VOICE = "Juniper"


def strip_markdown(text: str) -> str:
    text = re.sub(r"```[\s\S]*?```", "", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.M)
    text = re.sub(r"(\*\*|__)(.*?)\1", r"\2", text)
    text = re.sub(r"(\*|_)(.*?)\1", r"\2", text)
    text = re.sub(r"~~(.*?)~~", r"\1", text)
    text = re.sub(r"^>\s?", "", text, flags=re.M)
    text = re.sub(r"^[-*+]\s+", "", text, flags=re.M)
    text = re.sub(r"^\d+\.\s+", "", text, flags=re.M)
    return text.strip()



def stream_speech_ws(client_conn, text: str, voice: str = ""):
    """Stream Phonon TTS PCM over an open WebSocket client connection."""
    return stream_phonon_speech_ws(client_conn, text, voice=voice)


_phonon_lock = threading.Lock()
_phonon_tts = None
_phonon_key = None


def resolve_phonon_voice(voice: str | None = None) -> str:
    return (voice or "").strip() or get_phonon_setting("PHONON_VOICE") or DEFAULT_PHONON_VOICE


def _register_phonon_voice(model, voice: str) -> None:
    """Register a catalog voice; the caller must hold `_phonon_lock`.

    ptts registers the voice while opening the stream and then rejects the empty
    text, so an empty stream plus closing it is enough to warm the voice in.
    """
    if voice in model.voices:
        return
    try:
        stream = model.stream("", voice=voice)
    except LookupError as exc:
        raise RuntimeError(f"Phonon voice {voice!r} is not in the voice catalog") from exc
    except ValueError:
        return
    stream.close()


def _phonon_model(voice: str):
    """Return the shared Phonon model with `voice` registered, constructing it once.

    A catalog voice is downloaded from Hugging Face the first time it is used, so the
    configured default voice is registered at construction instead of mid-sentence.
    """
    global _phonon_tts, _phonon_key
    key = get_phonon_setting("PHONON_TTS_MODEL") or None
    if _phonon_tts is None or _phonon_key != key:
        with _phonon_lock:
            if _phonon_tts is None or _phonon_key != key:
                try:
                    import ptts
                except ImportError as exc:
                    raise RuntimeError("Phonon requires: uv pip install --python .venv/bin/python ptts==0.4.0") from exc
                model = ptts.TTS(model=key, lang="en", quant="q8", device="cpu")
                _phonon_tts, _phonon_key = model, key
                _register_phonon_voice(model, resolve_phonon_voice())
    if voice not in _phonon_tts.voices:
        with _phonon_lock:
            _register_phonon_voice(_phonon_tts, voice)
    return _phonon_tts


def _phonon_pcm(text: str, voice: str):
    # Only model construction and voice registration are serialized; streams run
    # concurrently (verified: parallel streams neither error nor truncate, and run at
    # single-stream speed).
    if not text:
        return
    tts = _phonon_model(voice)
    import numpy as np
    with tts.stream(text, voice=voice) as audio:
        sample_rate = tts.sample_rate
        for chunk in audio:
            pcm = (np.clip(chunk, -1, 1) * 32767).astype("<i2").tobytes()
            if pcm:
                yield pcm, sample_rate


def stream_phonon_speech_ws(client_conn, text: str, voice: str = ""):
    """Stream Phonon PCM audio chunks to a WebSocket client connection."""
    try:
        clean = strip_markdown(text[:12000])
        if not clean:
            client_conn.send(json.dumps({"done": True}))
            return
        sent_rate = False
        with closing(_phonon_pcm(clean, resolve_phonon_voice(voice))) as audio:
            for pcm, sample_rate in audio:
                if not sent_rate:
                    client_conn.send(json.dumps({"sample_rate": sample_rate}))
                    sent_rate = True
                client_conn.send(pcm)
        client_conn.send(json.dumps({"done": True}))
    except Exception as exc:
        try:
            client_conn.send(json.dumps({"error": str(exc)}))
        except Exception:
            pass
    finally:
        try:
            client_conn.close()
        except Exception:
            pass
