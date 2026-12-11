"""Compatibility exports for Telegram voice notifications."""
from voice import clear_voice_cache, notify_user, send_voice_note, synthesize_ogg, voice_is_enabled

synthesize_mp3 = synthesize_ogg

__all__ = ["clear_voice_cache", "notify_user", "send_voice_note", "synthesize_ogg", "synthesize_mp3", "voice_is_enabled"]
