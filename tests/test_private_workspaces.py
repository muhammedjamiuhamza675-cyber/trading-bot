from __future__ import annotations

import asyncio

import pytest

from backend import db, security


@pytest.fixture
def isolated_store(tmp_path, monkeypatch):
    path = tmp_path / "workspaces.sqlite3"
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(security, "_KEY_PATH", tmp_path / ".secret.key")
    return path


def test_workspace_credentials_are_isolated_and_encrypted(isolated_store):
    async def run():
        await db.init_db()
        await db.upsert_user(101, "one", "User One")
        await db.upsert_user(202, "two", "User Two")
        await db.activate_workspace(101)
        await db.activate_workspace(202)
        await db.save_user_broker_account(101, {"login": "111111", "server": "Broker-Demo", "password": "secret-one", "metaapi_account_id": "acct-1"}, {"currency": "USD", "balance": 5000, "equity": 4990})
        await db.save_user_broker_account(202, {"login": "222222", "server": "Broker-Demo", "password": "secret-two", "metaapi_account_id": "acct-2"}, {"currency": "EUR", "balance": 12000, "equity": 12020})
        assert (await db.get_user_broker_credentials(101))["login"] == "111111"
        assert (await db.get_user_broker_credentials(202))["login"] == "222222"
        assert (await db.get_user_broker_summary(101))["balance"] == 5000
        assert (await db.get_user_broker_summary(202))["balance"] == 12000
        import aiosqlite
        async with aiosqlite.connect(isolated_store) as conn:
            async with conn.execute("SELECT password_enc FROM user_broker_accounts WHERE user_id=101") as cur:
                stored = (await cur.fetchone())[0]
        assert stored != "secret-one"
        with pytest.raises(ValueError, match="already linked"):
            await db.save_user_broker_account(303, {"login": "111111", "server": "Broker-Demo", "password": "other"}, {"currency": "USD", "balance": 1, "equity": 1})
    asyncio.run(run())


def test_mode_percentages_use_initial_balance_and_21_utc_equity(isolated_store):
    async def run():
        await db.init_db()
        await db.upsert_user(77, None, "Trader")
        rows = await db.list_trading_modes()
        safe = next(row for row in rows if row["name"] == "SAFE")
        assert safe["rules"]["daily_loss_baseline"] == "day_start_equity_21_utc"
        assert safe["rules"]["max_loss_baseline"] == "initial_balance"
        assert safe["rules"]["target_baseline"] == "initial_balance"
        mode_id = await db.save_trading_mode("CUSTOM", {"risk_pct": 0.25, "daily_loss_pct": 2, "max_loss_pct": 5, "profit_target_pct": 4}, actor=99)
        await db.set_user_mode(77, "CUSTOM")
        with pytest.raises(ValueError, match="selected by 1"):
            await db.delete_trading_mode(mode_id)
    asyncio.run(run())


def test_voice_preferences_default_off_and_persist(isolated_store):
    async def run():
        await db.init_db()
        await db.upsert_user(17, None, "Voice User")
        assert await db.get_user_voice_enabled(17) is False
        assert await db.set_user_voice_enabled(17, True) is True
        assert await db.get_user_voice_enabled(17) is True
        assert await db.set_user_voice_enabled(17, False) is False
    asyncio.run(run())


def test_admin_metaapi_token_comes_from_environment_and_is_masked(isolated_store, monkeypatch):
    from trader import admin_token, masked_token

    async def run():
        await db.init_db()
        monkeypatch.setenv("METAAPI_TOKEN", "env-token-secret-1234")
        assert await admin_token() == "env-token-secret-1234"
        assert "env-token-secret-1234" not in masked_token(await admin_token())
        assert "1234" in masked_token(await admin_token())
        assert await db.get_setting("metaapi_token_enc", "") == ""
    asyncio.run(run())


def test_metaapi_account_connection_is_verified_before_storage(isolated_store, monkeypatch):
    import trader

    class FakeConnection:
        async def connect(self):
            pass
        async def wait_synchronized(self):
            pass
        async def get_account_information(self):
            return {"login": 12345678, "server": "Broker-Demo", "currency": "USD", "balance": 1000, "equity": 995, "tradeAllowed": True, "type": "DEMO"}

    class FakeAccount:
        id = "meta-account-created"
        def get_rpc_connection(self):
            return FakeConnection()

    async def fake_make_account(credentials, create=False):
        assert create is True
        return "token", FakeAccount()

    monkeypatch.setattr(trader, "_make_account", fake_make_account)

    async def run():
        await db.init_db()
        await db.upsert_user(909, None, "Account Owner")
        await db.activate_workspace(909)
        credentials = {"login": "12345678", "password": "secret", "server": "Broker-Demo", "metaapi_account_id": ""}
        info = await trader.connect_account(credentials)
        await db.save_user_broker_account(909, credentials, info)
        saved = await db.get_user_broker_credentials(909)
        assert info["connected"] is True
        assert info["balance"] == 1000
        assert saved["metaapi_account_id"] == "meta-account-created"
        assert saved["password"] == "secret"

    asyncio.run(run())
