from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from backend import db, voice


@pytest.fixture
def isolated_store(tmp_path, monkeypatch):
    from backend import security
    path = tmp_path / "voice.sqlite3"
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(security, "_KEY_PATH", tmp_path / ".voice.key")
    return path


def test_voice_preference_defaults_off_and_persists(isolated_store):
    async def run():
        await db.init_db()
        await db.upsert_user(1201, "voice_user", "Voice User")
        assert await db.get_user_voice_enabled(1201) is False
        assert await db.set_user_voice_enabled(1201, True) is True
        assert await db.get_user_voice_enabled(1201) is True
        await db.set_user_voice_enabled(1201, False)
        assert await db.get_user_voice_enabled(1201) is False
    asyncio.run(run())


def test_notification_sends_text_always_and_voice_only_when_enabled(isolated_store, monkeypatch):
    class FakeBot:
        def __init__(self):
            self.texts = []
            self.voices = []

        async def send_message(self, **kwargs):
            self.texts.append(kwargs)

        async def send_voice(self, **kwargs):
            self.voices.append(kwargs)

    async def run():
        await db.init_db()
        await db.upsert_user(1202, "alerts", "Alerts")
        async def fake_synthesize(_text):
            return b"fake-mp3"
        import voice as voice_runtime
        monkeypatch.setattr(voice_runtime, "synthesize_ogg", fake_synthesize)
        bot = FakeBot()
        await voice.notify_user(bot, 1202, "Trade signal ready", category="trade_signal")
        assert len(bot.texts) == 1 and not bot.voices
        await db.set_user_voice_enabled(1202, True)
        await voice.notify_user(bot, 1202, "Payment received", category="payment")
        assert len(bot.texts) == 2
        assert len(bot.voices) == 1
        assert bot.texts[-1]["text"] == "Payment received"
    asyncio.run(run())


def test_sample_voice_files_are_included_and_valid_mp3():
    root = Path(__file__).resolve().parents[1] / "assets" / "voice_samples"
    for filename in ("welcome.mp3", "payment_received.mp3"):
        payload = (root / filename).read_bytes()
        assert len(payload) > 1000
        assert payload.startswith(b"ID3") or payload[:1] == b"\xff"
