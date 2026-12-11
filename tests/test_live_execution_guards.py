import asyncio

import pytest


def test_metaapi_account_type_is_normalized():
    from trader import normalize_account_info

    real = normalize_account_info({"type": "ACCOUNT_TRADE_MODE_REAL", "tradeAllowed": True})
    demo = normalize_account_info({"type": "ACCOUNT_TRADE_MODE_DEMO", "tradeAllowed": True})
    assert real["trade_mode"] == 2
    assert real["trade_mode_name"] == "REAL"
    assert real["trade_allowed"] is True
    assert demo["trade_mode"] == 0


def test_real_order_refuses_demo_account_before_sending(monkeypatch):
    from trader import place_order

    class FakeConnection:
        def __init__(self):
            self.sent = False

        async def get_account_information(self):
            return {"type": "ACCOUNT_TRADE_MODE_DEMO", "tradeAllowed": True}

        async def create_market_buy_order(self, *args):
            self.sent = True

    connection = FakeConnection()

    async def fake_rpc():
        return connection

    monkeypatch.setattr("trader._rpc", fake_rpc)
    with pytest.raises(RuntimeError, match="live MetaApi account"):
        asyncio.run(place_order("EURUSD", "BUY", 0.01, 1.0, 1.1, "REAL", {}))
    assert connection.sent is False


def test_order_requires_confirmed_position_with_requested_protection(monkeypatch):
    from trader import place_order

    class FakeConnection:
        async def get_account_information(self):
            return {"type": "ACCOUNT_TRADE_MODE_REAL", "tradeAllowed": True}

        async def create_market_buy_order(self, symbol, volume, sl, tp, options):
            self.client_id = options["clientId"]
            return {"numericCode": 10009, "stringCode": "TRADE_RETCODE_DONE", "orderId": "88", "positionId": "88"}

        async def get_positions(self):
            return [{"id": 88, "clientId": self.client_id, "volume": 0.01, "openPrice": 1.05, "stopLoss": 1.0, "takeProfit": 1.1}]

        async def get_symbol_specification(self, symbol):
            return {"digits": 5}

    connection = FakeConnection()

    async def fake_rpc():
        return connection

    monkeypatch.setattr("trader._rpc", fake_rpc)
    result = asyncio.run(place_order("EURUSD", "BUY", 0.01, 1.0, 1.1, "REAL", {}))
    assert result["verified"] is True
    assert result["ticket"] == "88"
    assert result["sl"] == 1.0
    assert result["tp"] == 1.1


def test_order_without_sl_tp_is_closed_and_not_reported_success(monkeypatch):
    from trader import place_order

    class FakeConnection:
        def __init__(self):
            self.closed = []

        async def get_account_information(self):
            return {"type": "ACCOUNT_TRADE_MODE_REAL", "tradeAllowed": True}

        async def create_market_buy_order(self, symbol, volume, sl, tp, options):
            self.client_id = options["clientId"]
            return {"numericCode": 10009, "stringCode": "TRADE_RETCODE_DONE", "positionId": "89"}

        async def get_positions(self):
            return [{"id": 89, "clientId": self.client_id, "volume": 0.01, "openPrice": 1.05, "stopLoss": 0, "takeProfit": 0}]

        async def get_symbol_specification(self, symbol):
            return {"digits": 5}

        async def close_position(self, ticket):
            self.closed.append(ticket)

    connection = FakeConnection()

    async def fake_rpc():
        return connection

    async def fake_audit(*args, **kwargs):
        return None

    monkeypatch.setattr("trader._rpc", fake_rpc)
    monkeypatch.setattr("trader.db.audit", fake_audit)
    with pytest.raises(RuntimeError, match="sent a close request"):
        asyncio.run(place_order("EURUSD", "BUY", 0.01, 1.0, 1.1, "REAL", {}))
    assert connection.closed == ["89"]


def test_telegram_manual_flow_honors_daily_unlock(tmp_path, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from backend import db, manual_signal_flow
    from backend.config import TIMEZONE

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "manual-flow.sqlite3")

    async def fake_quote(pair, settings):
        return {"ask": 1.10005, "bid": 1.1}

    async def fake_spec(pair, settings):
        return {"digits": 5, "point": 0.00001}

    def fake_validate(*args, **kwargs):
        return None

    async def fake_open(*args, **kwargs):
        return {"volume": 0.01, "ticket": "confirmed-ticket"}

    monkeypatch.setattr(manual_signal_flow.mt5_engine, "get_quote", fake_quote)
    monkeypatch.setattr(manual_signal_flow.mt5_engine, "get_symbol_spec", fake_spec)
    monkeypatch.setattr(manual_signal_flow, "validate_fresh_price", fake_validate)
    monkeypatch.setattr(manual_signal_flow.trade_engine, "open_trade", fake_open)

    async def run():
        await db.init_db()
        await db.upsert_user(901, "manual", "Manual")
        today = datetime.now(ZoneInfo(TIMEZONE)).date().isoformat()
        await db.set_setting(f"real_daily_unlock:901:{today}", True)
        result = await manual_signal_flow.execute_flow(901, {
            "pair": "EURUSD", "side": "BUY", "entry": 1.1, "stop_loss": 1.09, "take_profit": 1.12,
            "selected_modes": ["REAL"], "account_settings": {"REAL": {
                "blocked": "REAL_DAILY_UNLOCK_REQUIRED", "risk_pct": 1.0, "lot": 0.01,
                "stop_loss": 1.09, "take_profit": 1.12,
            }},
        }, {"manual_entry_deviation_pips": 5, "max_trades_per_day": 3, "max_open_trades": 1})
        assert result == [{"mode": "REAL", "ok": True, "lot": 0.01, "ticket": "confirmed-ticket"}]

    asyncio.run(run())
