from __future__ import annotations

import asyncio

import pytest

from backend import db


@pytest.fixture
def isolated_store(tmp_path, monkeypatch):
    path = tmp_path / "user-settings.sqlite3"
    monkeypatch.setattr(db, "DB_PATH", path)
    return path


def test_telegram_user_controls_are_saved_per_user(isolated_store):
    async def run():
        await db.init_db()
        await db.upsert_user(404, "trader", "Trader")
        saved = await db.update_user_controls(404, timezone_name="Africa/Lagos", risk_profile="SAFE")
        assert saved["timezone"] == "Africa/Lagos"
        assert saved["risk_profile"] == "SAFE"
        assert (await db.get_user(404))["risk_profile"] == "SAFE"
        with pytest.raises(ValueError, match="IANA timezone"):
            await db.update_user_controls(404, timezone_name="not-a-timezone")

    asyncio.run(run())
