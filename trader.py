"""MetaApi Cloud RPC adapter. All broker work is scoped to the current Telegram user."""
from __future__ import annotations

import asyncio
import contextvars
import math
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from backend import db

_credential_context: contextvars.ContextVar[dict | None] = contextvars.ContextVar("metaapi_credentials", default=None)
_connection_context: contextvars.ContextVar[object | None] = contextvars.ContextVar("metaapi_connection", default=None)
_apis: dict[str, object] = {}
_accounts: dict[str, object] = {}
_connections: dict[str, object] = {}
_locks: dict[str, asyncio.Lock] = {}


async def active_account_mode() -> str:
    credentials = _credential_context.get() or {}
    return str(credentials.get("mode", "")).upper()


def normalize_account_info(info: dict) -> dict:
    """Expose stable account fields while preserving MetaApi's original response."""
    raw_mode = str(info.get("type") or info.get("tradeMode") or info.get("trade_mode") or "").upper()
    if raw_mode in {"2", "REAL", "TRADE_MODE_REAL", "ACCOUNT_TRADE_MODE_REAL"} or raw_mode.endswith("_TRADE_MODE_REAL"):
        trade_mode, trade_mode_name = 2, "REAL"
    elif raw_mode in {"1", "CONTEST", "TRADE_MODE_CONTEST", "ACCOUNT_TRADE_MODE_CONTEST"} or raw_mode.endswith("_TRADE_MODE_CONTEST"):
        trade_mode, trade_mode_name = 1, "CONTEST"
    elif raw_mode in {"0", "DEMO", "TRADE_MODE_DEMO", "ACCOUNT_TRADE_MODE_DEMO"} or raw_mode.endswith("_TRADE_MODE_DEMO"):
        trade_mode, trade_mode_name = 0, "DEMO"
    else:
        trade_mode, trade_mode_name = None, "UNKNOWN"
    return {**info, "trade_mode": trade_mode, "trade_mode_name": trade_mode_name,
            "trade_allowed": bool(info.get("tradeAllowed", info.get("trade_allowed", False)))}


async def admin_token() -> str:
    return os.getenv("METAAPI_TOKEN", "").strip()


def masked_token(token: str) -> str:
    return f"{token[:4]}{'*' * max(4, len(token) - 8)}{token[-4:]}" if len(token) >= 8 else ("*" * len(token) if token else "Not set")


def _get_api(token: str):
    if token not in _apis:
        try:
            from metaapi_cloud_sdk import MetaApi
        except ImportError as exc:
            raise RuntimeError("MetaApi SDK is unavailable. Install the project requirements first.") from exc
        _apis[token] = MetaApi(token)
    return _apis[token]


async def _make_account(credentials: dict, create: bool = False):
    token = await admin_token()
    if not token:
        raise RuntimeError("MetaApi is not configured. Set METAAPI_TOKEN in Railway Variables and redeploy.")
    account_id = str(credentials.get("metaapi_account_id", ""))
    api = _get_api(token)
    if account_id:
        account = await api.metatrader_account_api.get_account(account_id)
    elif create:
        try:
            login = int(str(credentials["login"]))
        except (KeyError, ValueError) as exc:
            raise ValueError("MT5 login must be a numeric account ID.") from exc
        account = await api.metatrader_account_api.create_account({
            "name": f"HAMZZYFX-{login}", "type": "cloud", "login": login,
            "password": str(credentials["password"]), "server": str(credentials["server"]),
            "platform": "mt5", "application": "MetaApi", "magic": 26061208,
        })
        await account.deploy()
        await account.wait_connected()
        credentials["metaapi_account_id"] = account.id
    else:
        raise RuntimeError("Save your MetaApi Account ID in your account settings first.")
    return token, account


async def _rpc(credentials: dict | None = None):
    credentials = credentials or _credential_context.get()
    if not credentials:
        raise RuntimeError("No user-scoped MetaApi account is active for this request.")
    token, account = await _make_account(credentials)
    key = f"{token[:8]}:{account.id}"
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        connection = _connections.get(key)
        if connection is None:
            connection = account.get_rpc_connection()
            await connection.connect()
            await connection.wait_synchronized()
            _connections[key] = connection
    return connection


@asynccontextmanager
async def account_session(user_id: int, mode: str | None = None):
    if mode is None:
        user = await db.get_user(int(user_id)) or {}
        mode = str(user.get("preferred_mode", "DEMO")).upper()
    mode = str(mode).upper()
    if mode not in {"DEMO", "PROP", "REAL"}:
        raise ValueError("Select DEMO, PROP, or REAL before opening an MT5 session.")
    credentials = await db.get_user_broker_credentials(int(user_id), mode)
    if not credentials:
        raise RuntimeError(f"Connect an MT5 {mode} account first with /addaccount {mode}.")
    credentials["mode"] = mode
    token = _credential_context.set(credentials)
    try:
        yield
    finally:
        _credential_context.reset(token)


async def reconnect() -> dict:
    connection = await _rpc()
    info = await connection.get_account_information()
    return {"connected": True, **info}


async def connect_account(credentials: dict[str, str]) -> dict:
    """Provision or attach a MetaApi account, synchronize it and verify the MT5 login."""
    if not str(credentials.get("login", "")).strip().isdigit():
        raise ValueError("MT5 login must contain digits only.")
    if not str(credentials.get("password", "")) or not str(credentials.get("server", "")).strip():
        raise ValueError("MT5 password and exact broker server are required.")
    token, account = await _make_account(credentials, create=not bool(credentials.get("metaapi_account_id")))
    credentials["metaapi_account_id"] = str(account.id)
    key = f"{token[:8]}:{account.id}"
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        connection = _connections.get(key)
        if connection is None:
            connection = account.get_rpc_connection()
            await connection.connect()
            await connection.wait_synchronized()
            _connections[key] = connection
    info = normalize_account_info(await connection.get_account_information())
    mode = str(credentials.get("mode", "")).upper()
    if not mode:
        mode = "DEMO" if info.get("trade_mode") == 0 else "PROP" if info.get("trade_mode") == 1 else "REAL"
        credentials["mode"] = mode
    if mode == "DEMO" and info.get("trade_mode") != 0:
        raise RuntimeError("This login is not an MT5 Demo account. Connect a Demo login with /addaccount DEMO.")
    if mode == "REAL" and info.get("trade_mode") != 2:
        raise RuntimeError("Real mode requires a live MT5 account. Connect it with /addaccount REAL.")
    if mode == "PROP" and info.get("trade_mode") not in {1, 2}:
        raise RuntimeError("Prop mode requires a live or contest MT5 login, not a Demo account.")
    if mode not in {"DEMO", "PROP", "REAL"}:
        raise ValueError("Choose the account mode before connecting: DEMO, PROP, or REAL.")
    actual_login = str(info.get("login", ""))
    if actual_login and actual_login != str(credentials["login"]):
        raise RuntimeError("The MetaApi account ID is linked to a different MT5 login. Check the account ID and try again.")
    actual_server = str(info.get("server", ""))
    if actual_server and actual_server.casefold() != str(credentials["server"]).strip().casefold():
        raise RuntimeError(f"MetaApi connected to server '{actual_server}', not '{credentials['server']}'. Check the exact broker server name.")
    return {**info, "connected": True, "metaapi_account_id": str(account.id)}


async def get_account_info() -> dict:
    connection = await _rpc()
    return normalize_account_info(await connection.get_account_information())


async def get_positions() -> list[dict]:
    connection = await _rpc()
    rows = await connection.get_positions()
    return [{"ticket": int(p.get("id", 0)), "identifier": int(p.get("id", 0)), "symbol": p.get("symbol", ""), "type": str(p.get("type", "POSITION_TYPE_BUY")).replace("POSITION_TYPE_", ""), "volume": float(p.get("volume", 0)), "price_open": float(p.get("openPrice", 0)), "price_current": float(p.get("currentPrice", 0)), "sl": float(p.get("stopLoss", 0) or 0), "tp": float(p.get("takeProfit", 0) or 0), "profit": float(p.get("profit", 0)), "swap": float(p.get("swap", 0)), "magic": int(p.get("magic", 0)), "comment": str(p.get("comment", "")), "time": int(datetime.fromisoformat(p.get("time", datetime.now(timezone.utc).isoformat()).replace("Z", "+00:00")).timestamp())} for p in rows]


async def _symbol(pair: str, settings: dict) -> str:
    return str(settings.get("symbol_map", {}).get(pair, pair)).strip()


async def get_quote(pair: str, settings: dict) -> dict:
    connection = await _rpc()
    symbol = await _symbol(pair, settings)
    quote = await connection.get_symbol_price(symbol)
    bid, ask = float(quote.get("bid", 0)), float(quote.get("ask", 0))
    return {"symbol": symbol, "bid": bid, "ask": ask, "time": int(datetime.now(timezone.utc).timestamp()), "digits": int(quote.get("digits", 5)), "point": 10 ** -int(quote.get("digits", 5)), "spread_points": (ask - bid) / (10 ** -int(quote.get("digits", 5)))}


async def get_candles(pair: str, timeframe: str, count: int, settings: dict) -> list[dict]:
    connection = await _rpc()
    symbol = await _symbol(pair, settings)
    tf = {"1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "1h", "4h": "4h", "1d": "1d"}.get(timeframe.lower())
    if not tf:
        raise ValueError(f"Unsupported timeframe: {timeframe}")
    start = datetime.now(timezone.utc) - timedelta(minutes=max(60, int(count) * {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240, "1d": 1440}[tf]))
    rows = await connection.get_historical_candles(symbol, tf, start, min(1000, max(50, int(count))))
    return [{"time": int(datetime.fromisoformat(str(c.get("time")).replace("Z", "+00:00")).timestamp()), "open": float(c["open"]), "high": float(c["high"]), "low": float(c["low"]), "close": float(c["close"]), "volume": float(c.get("tickVolume", c.get("volume", 0))), **({"spread_points": float(c.get("spreadPoints", c.get("spread")))} if c.get("spreadPoints", c.get("spread")) is not None else {}), **({"spread_price": float(c["spreadPrice"])} if c.get("spreadPrice") is not None else {})} for c in rows]


async def get_symbol_spec(pair: str, settings: dict) -> dict:
    connection = await _rpc()
    symbol = await _symbol(pair, settings)
    spec = await connection.get_symbol_specification(symbol)
    digits = int(spec.get("digits", 5))
    return {"symbol": symbol, "digits": digits, "point": 10 ** -digits, "volume_min": float(spec.get("minVolume", .01)), "volume_max": float(spec.get("maxVolume", 100)), "volume_step": float(spec.get("volumeStep", .01)), "trade_stops_level": int(spec.get("stopsLevel", 0)), "trade_tick_value": float(spec.get("tickValue", 0)), "trade_tick_size": float(spec.get("tickSize", 10 ** -digits)), "swap_long": float(spec.get("swapLong", spec.get("swapLongRate", 0)) or 0), "swap_short": float(spec.get("swapShort", spec.get("swapShortRate", 0)) or 0)}


async def get_market_book(pair: str, settings: dict) -> dict:
    symbol = await _symbol(pair, settings)
    return {"available": False, "symbol": symbol, "reason": "MetaApi broker depth is not enabled for this account; no synthetic order book is shown.", "bids": [], "asks": []}


async def get_deal_history(days: int = 90) -> list[dict]:
    connection = await _rpc()
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=max(1, min(int(days), 365)))
    rows = await connection.get_history_deals_by_time_range(start, end)
    return [{"ticket": int(d.get("id", 0)), "order": int(d.get("orderId", 0)), "position_id": int(d.get("positionId", 0)), "symbol": str(d.get("symbol", "")), "type": d.get("type", ""), "entry": d.get("entryType", ""), "volume": float(d.get("volume", 0)), "price": float(d.get("price", 0)), "profit": float(d.get("profit", 0)), "commission": float(d.get("commission", 0)), "swap": float(d.get("swap", 0)), "time": int(datetime.fromisoformat(str(d.get("time", end.isoformat())).replace("Z", "+00:00")).timestamp()), "magic": int(d.get("magic", 0)), "comment": str(d.get("comment", ""))} for d in rows]


async def calc_profit(side: str, pair: str, volume: float, entry: float, close: float, settings: dict) -> float:
    spec = await get_symbol_spec(pair, settings)
    ticks = (close - entry) / spec["trade_tick_size"] if side == "BUY" else (entry - close) / spec["trade_tick_size"]
    return ticks * spec["trade_tick_value"] * volume


async def place_order(pair: str, side: str, volume: float, sl: float, tp: float, mode: str, settings: dict) -> dict:
    if not sl or not tp:
        raise ValueError("Every order requires both Stop Loss and Take Profit.")
    connection = await _rpc()
    info = normalize_account_info(await connection.get_account_information())
    if not info["trade_allowed"]:
        raise RuntimeError("The connected MT5 account has trading disabled or is connected with investor-only access.")
    account_mode = str(mode).upper()
    if account_mode == "DEMO" and info["trade_mode"] != 0:
        raise RuntimeError("Demo trades require an MT5 Demo account connected in Demo mode.")
    if account_mode == "PROP" and info["trade_mode"] not in {1, 2}:
        raise RuntimeError("Prop trades require a live or contest MT5 login; Demo accounts cannot be used as Prop accounts.")
    if account_mode == "REAL" and info["trade_mode"] != 2:
        raise RuntimeError("Real mode requires a live MetaApi account.")
    symbol = await _symbol(pair, settings)
    action = str(side).upper()
    client_id = "hz" + uuid.uuid4().hex[:18]
    options = {"clientId": client_id, "magic": "26061208", "comment": "HamzzyFX"}
    result = await (connection.create_market_buy_order(symbol, volume, sl, tp, options) if action == "BUY" else connection.create_market_sell_order(symbol, volume, sl, tp, options))
    numeric_code = result.get("numericCode")
    string_code = str(result.get("stringCode", "")).upper()
    if numeric_code is not None and int(numeric_code) not in {0, 10008, 10009, 10010, 10025}:
        raise RuntimeError(f"MetaApi rejected the order ({string_code or numeric_code}): {str(result.get('message', ''))[:180]}")
    if numeric_code is None and string_code not in {"ERR_NO_ERROR", "TRADE_RETCODE_PLACED", "TRADE_RETCODE_DONE", "TRADE_RETCODE_DONE_PARTIAL", "TRADE_RETCODE_NO_CHANGES"}:
        raise RuntimeError(f"MetaApi did not confirm order acceptance ({string_code or 'no result code'}).")
    returned_position_id = str(result.get("positionId", ""))
    deadline = time.monotonic() + 5.0
    position = None
    while time.monotonic() < deadline:
        positions = await connection.get_positions()
        position = next((p for p in positions if str(p.get("clientId", "")) == client_id), None)
        if position is None and returned_position_id:
            position = next((p for p in positions if str(p.get("id", "")) == returned_position_id), None)
        if position is not None:
            break
        await asyncio.sleep(0.25)
    if position is None:
        order_id = str(result.get("orderId", "unknown"))
        await db.audit(0, "order_confirmation_missing", {"symbol": symbol, "order_id": order_id, "client_id": client_id})
        raise RuntimeError(f"MetaApi accepted the request but did not confirm an open position within 5 seconds (order {order_id}). Check MT5 before retrying to avoid a duplicate trade.")
    digits = int((await connection.get_symbol_specification(symbol)).get("digits", 5))
    tolerance = max(1e-8, 10 ** -digits / 2)
    actual_sl, actual_tp = float(position.get("stopLoss") or 0), float(position.get("takeProfit") or 0)
    protected = math.isclose(actual_sl, float(sl), rel_tol=0, abs_tol=tolerance) and math.isclose(actual_tp, float(tp), rel_tol=0, abs_tol=tolerance)
    if not protected:
        try:
            await connection.close_position(str(position["id"]))
        except Exception as exc:
            await db.audit(0, "unprotected_order_close_failed", {"symbol": symbol, "position_id": str(position.get("id", "")), "error": type(exc).__name__})
            raise RuntimeError(f"Position {position.get('id')} opened without the requested SL/TP and the emergency close failed. Check MT5 immediately.") from exc
        await db.audit(0, "unprotected_order_closed", {"symbol": symbol, "position_id": str(position["id"]), "sl_present": actual_sl > 0, "tp_present": actual_tp > 0})
        raise RuntimeError(f"Position {position.get('id')} did not retain the requested SL/TP; the bot sent a close request. Check MT5 before retrying.")
    return {"ok": True, "verified": True, "ticket": str(position.get("id", returned_position_id or result.get("orderId", ""))), "order_id": str(result.get("orderId", "")), "client_id": client_id, "symbol": symbol, "volume": float(position.get("volume", volume)), "price": position.get("openPrice", result.get("price")), "sl": actual_sl, "tp": actual_tp, "retcode": string_code or "OK", "comment": "MetaApi order opened and SL/TP verified"}


async def modify_position(ticket: int, sl: float, tp: float) -> dict:
    result = await (await _rpc()).modify_position(str(ticket), stop_loss=sl, take_profit=tp)
    code = result.get("numericCode")
    string_code = str(result.get("stringCode", "")).upper()
    if code is not None and int(code) not in {0, 10008, 10009, 10010, 10025}:
        raise RuntimeError(f"MetaApi position modification failed ({string_code or code}).")
    if code is None and string_code not in {"ERR_NO_ERROR", "TRADE_RETCODE_DONE", "TRADE_RETCODE_NO_CHANGES"}:
        raise RuntimeError(f"MetaApi position modification failed ({string_code}).")
    return {"ok": True, "ticket": str(ticket), "retcode": result.get("stringCode", "OK")}


async def close_position(ticket: int, volume: float | None = None) -> dict:
    connection = await _rpc()
    positions = await connection.get_positions()
    position = next((p for p in positions if str(p.get("id", "")) == str(ticket)), None)
    if position is None:
        raise ValueError(f"MT5 position {ticket} is no longer open.")
    closed_volume = float(volume if volume is not None else position.get("volume", 0))
    result = await connection.close_position(str(ticket)) if volume is None else await connection.close_position_partially(str(ticket), float(volume))
    code = result.get("numericCode")
    string_code = str(result.get("stringCode", "")).upper()
    if code is not None and int(code) not in {0, 10008, 10009, 10010, 10025}:
        raise RuntimeError(f"MetaApi close request failed ({string_code or code}).")
    if code is None and string_code not in {"ERR_NO_ERROR", "TRADE_RETCODE_DONE", "TRADE_RETCODE_DONE_PARTIAL", "TRADE_RETCODE_PLACED"}:
        raise RuntimeError(f"MetaApi close request failed ({string_code}).")
    expected_remaining = max(0.0, float(position.get("volume", 0)) - closed_volume)
    deadline = time.monotonic() + 5.0
    confirmed = False
    while time.monotonic() < deadline:
        after = await connection.get_positions()
        remaining = next((p for p in after if str(p.get("id", "")) == str(ticket)), None)
        if volume is None and remaining is None:
            confirmed = True
            break
        if volume is not None and remaining is not None and math.isclose(float(remaining.get("volume", 0)), expected_remaining, rel_tol=0, abs_tol=1e-8):
            confirmed = True
            break
        await asyncio.sleep(0.25)
    if not confirmed:
        raise RuntimeError(f"MetaApi accepted the close request but could not confirm the expected position state for ticket {ticket}. Check MT5 before retrying.")
    return {"ok": True, "ticket": str(ticket), "volume": closed_volume, "retcode": result.get("stringCode", "OK")}


async def shutdown() -> None:
    for connection in list(_connections.values()):
        try:
            await connection.close()
        except Exception:
            pass
    _connections.clear()
    _accounts.clear()
    _apis.clear()
