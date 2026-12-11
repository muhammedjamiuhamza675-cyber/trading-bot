from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from backend import db, security, subscriptions


@pytest.fixture
def grant_store(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "grant.sqlite3")
    monkeypatch.setattr(security, "_KEY_PATH", tmp_path / ".grant.key")


def test_admin_grant_premium_saves_expiry_and_activates_account(grant_store):
    async def run():
        await db.init_db()
        await db.upsert_user(345, "trader", "Trader")
        expiry = await subscriptions.grant_premium(345, 30, 1)
        user = await db.get_user(345)
        assert user["plan"] == "Pro"
        assert user["premium_until"] == expiry
        assert await subscriptions.premium_active(345)
        assert (await db.get_workspace(345))["status"] == "active"
        assert datetime.fromisoformat(expiry).tzinfo == timezone.utc
    asyncio.run(run())


def test_grant_rejects_unknown_user_and_invalid_duration(grant_store):
    async def run():
        await db.init_db()
        with pytest.raises(ValueError, match="must open the bot"):
            await subscriptions.grant_premium(999, 7, 1)
        await db.upsert_user(999, None, "Trader")
        with pytest.raises(ValueError, match="between 1 and 36500"):
            await subscriptions.grant_premium(999, 0, 1)
    asyncio.run(run())
