"""Optional neural voice delivery using free Edge TTS and ffmpeg."""
from __future__ import annotations

import asyncio
import hashlib
import logging
from io import BytesIO

from telegram import InputFile

from backend import db

log = logging.getLogger("hamzzyfx.voice")
_cache: dict[str, bytes] = {}
_cache_lock = asyncio.Lock()
_limit = asyncio.Semaphore(3)
VOICE = "en-US-ChristopherNeural"
RATE = "+20%"


async def synthesize_ogg(text: str) -> bytes:
    clean = " ".join(str(text).split())[:900]
    if not clean:
        raise ValueError("Voice text cannot be empty.")
    key = hashlib.sha256((VOICE + RATE + clean).encode()).hexdigest()
    async with _cache_lock:
        if key in _cache:
            return _cache[key]
    async with _limit:
        try:
            import edge_tts
            from pydub import AudioSegment
        except ImportError as exc:
            raise RuntimeError("Voice dependencies are not installed. Install Edge TTS and ffmpeg.") from exc
        mp3 = BytesIO()
        communicate = edge_tts.Communicate(clean, VOICE, rate=RATE, pitch="+0Hz")
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                mp3.write(chunk["data"])
        if not mp3.getbuffer().nbytes:
            raise RuntimeError("Neural voice service returned no audio.")
        mp3.seek(0)
        ogg = BytesIO()
        AudioSegment.from_file(mp3, format="mp3").export(ogg, format="ogg", codec="libopus")
        audio = ogg.getvalue()
    async with _cache_lock:
        _cache[key] = audio
        if len(_cache) > 256:
            _cache.pop(next(iter(_cache)))
    return audio


async def voice_is_enabled(user_id: int) -> bool:
    settings = await db.get_settings()
    return bool(settings.get("features", {}).get("voice", True) and await db.get_user_voice_enabled(user_id))


async def send_voice_note(bot, user_id: int, text: str, *, force: bool = False) -> bool:
    if not force and not await voice_is_enabled(user_id):
        return False
    try:
        audio = await synthesize_ogg(text)
        stream = BytesIO(audio)
        stream.name = "hamzzyfx-voice.ogg"
        await bot.send_voice(chat_id=int(user_id), voice=InputFile(stream, filename=stream.name))
        return True
    except Exception as exc:
        log.warning("Voice delivery failed for Telegram user %s: %s", user_id, str(exc)[:180])
        return False


async def notify_user(bot, user_id: int, text: str, *, category: str = "notification", force_voice: bool = False, reply_markup=None) -> None:
    await bot.send_message(chat_id=int(user_id), text=str(text)[:4000], reply_markup=reply_markup)
    enabled = force_voice or await voice_is_enabled(user_id)
    if enabled:
        await send_voice_note(bot, user_id, text, force=True)


def clear_voice_cache() -> None:
    _cache.clear()
