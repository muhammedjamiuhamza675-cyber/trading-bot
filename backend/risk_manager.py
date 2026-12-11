from __future__ import annotations

import math
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import aiosqlite

from . import db, mt5_engine, prop_rules
from .config import DB_PATH, TIMEZONE


def user_risk_limits(user: dict | None, settings: dict) -> dict:
    profile = str((user or {}).get("risk_profile", "SAFE")).upper()
    safe = profile != "NORMAL"
    return {"profile": "SAFE" if safe else "NORMAL", "risk_pct": 1.0, "max_trades_per_day": 2, "min_score": max(float(settings.get("score_threshold", 0)), 80 if safe else 75), "daily_profit_lock_pct": float(settings.get("daily_profit_lock_pct", 2)) if safe else 0.0}


async def configured_user_risk_limits(user_id: int, user: dict | None, settings: dict) -> dict:
    base = user_risk_limits(user, settings)
    selected = await db.selected_trading_mode(user_id)
    rules = selected.get("rules", {})
    base["profile"] = selected.get("name", base["profile"])
    base["risk_pct"] = float(await db.get_setting(f"user_risk_pct:{int(user_id)}", 1.0))
    base["max_trades_per_day"] = 2
    base["daily_loss_pct"] = float(rules.get("daily_loss_pct", settings.get("daily_loss_limit_pct", 3)))
    base["max_loss_pct"] = float(rules.get("max_loss_pct", settings.get("max_drawdown_pct", 10)))
    base["profit_target_pct"] = float(rules.get("profit_target_pct", 0))
    base["mode_name"] = selected.get("name", "SAFE")
    return base


def user_trade_day_key(now: datetime | None = None) -> str:
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    day_start = current if current.hour >= 21 else current - timedelta(days=1)
    return day_start.date().isoformat()


async def daily_trade_limit_state(user_id: int) -> dict:
    day_key = user_trade_day_key()
    now = datetime.now(timezone.utc)
    start = now.replace(hour=21, minute=0, second=0, microsecond=0)
    if now.hour < 21:
        start -= timedelta(days=1)
    end = start + timedelta(days=1)
    async with aiosqlite.connect(DB_PATH) as conn:
        async with conn.execute("SELECT COUNT(*) FROM trades WHERE user_id=? AND opened_at>=? AND opened_at<? AND status!='FAILED'", (int(user_id), start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S"))) as cur:
            count = int((await cur.fetchone())[0])
    enabled = bool(await db.get_setting(f"user_trade_limit_enabled:{int(user_id)}", True))
    continued = bool(await db.get_setting(f"user_trade_limit_override:{int(user_id)}:{day_key}", False))
    auto_paused = bool(await db.get_setting(f"user_auto_trade_paused:{int(user_id)}:{day_key}", False))
    return {"day_key": day_key, "count": count, "limit": 2, "enabled": enabled, "continued": continued, "auto_paused": auto_paused, "needs_confirmation": enabled and count >= 2 and not continued}


async def calculate_volume(pair: str, side: str, entry: float, stop_loss: float, balance: float, settings: dict, risk_pct: float | None = None) -> dict:
    risk_pct = float(risk_pct if risk_pct is not None else settings["risk_per_trade_pct"])
    risk_cap = float(settings.get("max_user_risk_pct", 2.0))
    if not math.isfinite(risk_pct) or risk_pct <= 0 or risk_pct > risk_cap:
        raise ValueError(f"Risk must be from 0.01% to {risk_cap:g}%.")
    risk_cash = balance * risk_pct / 100
    if risk_cash <= 0 or entry <= 0 or stop_loss <= 0 or entry == stop_loss:
        raise ValueError("Balance, entry, and stop loss must define a positive risk amount.")
    one_lot_pnl = await mt5_engine.calc_profit(side, pair, 1.0, entry, stop_loss, settings)
    per_lot_risk = abs(one_lot_pnl)
    if per_lot_risk <= 0:
        raise ValueError("MT5 could not calculate risk for this symbol and stop distance.")
    spec = await mt5_engine.get_symbol_spec(pair, settings)
    raw = risk_cash / per_lot_risk
    step = spec["volume_step"]
    volume = math.floor(raw / step + 1e-10) * step
    volume = round(volume, 8)
    if volume < spec["volume_min"]:
        raise ValueError(f"Safe size {volume} lot is below the broker minimum {spec['volume_min']}; lower risk or widen account balance.")
    volume = min(volume, spec["volume_max"])
    return {"volume": volume, "risk_cash": risk_cash, "risk_pct": risk_pct, "per_lot_risk": per_lot_risk, "spec": spec}


async def set_prop_rules(user_id: int, initial_balance: float, daily_limit_pct: float, max_drawdown_pct: float, firm: str = "Custom", phase: str = "Phase 1", plan: str = "Custom") -> dict:
    if initial_balance <= 0 or phase not in {"Phase 1", "Phase 2", "Funded"}:
        raise ValueError("Account size and phase must be valid.")
    if firm == "Custom":
        if not (0 < daily_limit_pct <= 100) or not (0 < max_drawdown_pct <= 100):
            raise ValueError("Custom daily and maximum loss limits must be positive percentages.")
        rules = {"target_pct": None, "daily_loss_pct": daily_limit_pct, "max_loss_pct": max_drawdown_pct, "max_loss_type": "static", "consistency_pct": None, "news_before_minutes": 30 if phase == "Funded" else 0, "news_after_minutes": 30 if phase == "Funded" else 0, "news_action": "block", "trade_idea_risk_pct": None, "payout_gap_days": 0, "payout_profitable_days": 0, "payout_minimum": 0, "daily_reset_hour": 21, "daily_reset_timezone": "UTC", "hedging_allowed": False}
    else:
        rules = await prop_rules.get_rule(firm, plan, phase)
        if not rules:
            raise ValueError("No rule template exists for that firm, plan, and phase. Ask Admin to configure it first.")
        if not rules.get("verified"):
            raise ValueError("The Main Admin must verify this Prop rule template against a current firm source before it can be applied.")
    account = await mt5_engine.get_account_info()
    initial_balance = float(account["balance"])
    account_key = f"{account.get('login', '')}@{account.get('server', '')}".strip("@ ")
    if not account_key:
        raise ValueError("MT5 did not provide an account login; cannot attach rules to a specific account.")
    zone = ZoneInfo(str(rules.get("daily_reset_timezone", "UTC")))
    reset_day = (datetime.now(zone) - timedelta(hours=int(rules.get("daily_reset_hour", 0)))).date().isoformat()
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute("INSERT INTO prop_account_profiles(account_key,owner_user_id,firm,plan,phase,initial_balance,day_start_equity,day_key,peak_equity,breached,rules) VALUES(?,?,?,?,?,?,?,?,?,0,?) ON CONFLICT(account_key) DO UPDATE SET owner_user_id=excluded.owner_user_id,firm=excluded.firm,plan=excluded.plan,phase=excluded.phase,initial_balance=excluded.initial_balance,day_start_equity=excluded.day_start_equity,day_key=excluded.day_key,peak_equity=excluded.peak_equity,breached=0,rules=excluded.rules,updated_at=CURRENT_TIMESTAMP", (account_key, user_id, firm, plan, phase, initial_balance, account["equity"], reset_day, account["equity"], json.dumps(rules)))
        await conn.commit()
    await db.audit(user_id, "prop_account_rules_saved", {"account_key_last4": account_key[-4:], "firm": firm, "plan": plan, "phase": phase})
    return await get_prop_status(user_id)


async def _profile_status(status: dict, account: dict) -> dict:
    rules = json.loads(status["rules"])
    template = await prop_rules.get_rule(status["firm"], status["plan"], status["phase"])
    verified = bool(template.get("verified")) if template else status["firm"] == "Custom"
    if template:
        rules = {**rules, **{k: v for k, v in template.items() if k not in {"source_url", "verified", "firm", "plan", "phase"}}}
    zone = ZoneInfo(str(rules.get("daily_reset_timezone", "UTC")))
    now = datetime.now(zone)
    reset_hour = int(rules.get("daily_reset_hour", 0))
    day_key = (now - timedelta(hours=reset_hour)).date().isoformat()
    equity = float(account["equity"])
    old_day_key = status["day_key"]
    if old_day_key != day_key:
        async with aiosqlite.connect(DB_PATH) as conn:
            await conn.execute("UPDATE prop_profile_daily_snapshots SET profitable=CASE WHEN equity>day_start_equity THEN 1 ELSE 0 END WHERE account_key=? AND day_key=?", (status["account_key"], old_day_key))
            await conn.execute("INSERT INTO prop_profile_daily_snapshots(account_key,day_key,equity,daily_loss,breached,day_start_equity) VALUES(?,?,?,?,0,?) ON CONFLICT(account_key,day_key) DO UPDATE SET equity=excluded.equity,day_start_equity=excluded.day_start_equity", (status["account_key"], day_key, equity, 0, equity))
            await conn.execute("UPDATE prop_account_profiles SET day_start_equity=?,day_key=?,peak_equity=MAX(peak_equity,?),updated_at=CURRENT_TIMESTAMP WHERE account_key=?", (equity, day_key, equity, status["account_key"]))
            await conn.commit()
        status["day_start_equity"], status["day_key"] = equity, day_key
        if rules.get("max_loss_type") == "eod_trailing":
            status["peak_equity"] = max(float(status["peak_equity"]), equity)
    daily_pct = rules.get("daily_loss_pct")
    daily_limit = float(status["day_start_equity"]) * float(daily_pct) / 100 if daily_pct is not None else None
    daily_loss = max(0.0, float(status["day_start_equity"]) - equity)
    initial = float(status["initial_balance"])
    max_pct = rules.get("max_loss_pct")
    static_floor = initial * (1 - float(max_pct) / 100) if max_pct is not None else None
    if rules.get("max_loss_type") == "trailing":
        status["peak_equity"] = max(float(status["peak_equity"]), equity)
    max_floor = max(static_floor, float(status["peak_equity"]) - initial * float(max_pct) / 100) if static_floor is not None and rules.get("max_loss_type") in {"trailing", "eod_trailing"} else static_floor
    max_loss = max(0.0, initial - equity)
    daily_remaining = max(0.0, daily_limit - daily_loss) if daily_limit is not None else None
    max_remaining = max(0.0, equity - max_floor) if max_floor is not None else None
    daily_breached = daily_limit is not None and daily_loss >= daily_limit
    max_breached = max_floor is not None and equity <= max_floor
    breached = bool(status["breached"] or max_breached)
    await db.set_setting(f"prop_profile_peak:{status['account_key']}", float(status["peak_equity"]))
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute("UPDATE prop_account_profiles SET peak_equity=?,breached=?,updated_at=CURRENT_TIMESTAMP WHERE account_key=?", (status["peak_equity"], int(breached), status["account_key"]))
        await conn.execute("INSERT INTO prop_profile_daily_snapshots(account_key,day_key,equity,daily_loss,breached,day_start_equity) VALUES(?,?,?,?,?,?) ON CONFLICT(account_key,day_key) DO UPDATE SET equity=excluded.equity,daily_loss=MAX(daily_loss,excluded.daily_loss),breached=MAX(breached,excluded.breached)", (status["account_key"], day_key, equity, daily_loss, int(daily_breached), status["day_start_equity"]))
        async with conn.execute("SELECT COUNT(*) FROM prop_profile_daily_snapshots WHERE account_key=? AND profitable=1", (status["account_key"],)) as cur:
            profitable_days = int((await cur.fetchone())[0])
        await conn.commit()
    target_pct = rules.get("target_pct")
    phase_progress = max(0.0, equity - initial)
    target_amount = initial * float(target_pct) / 100 if target_pct is not None else None
    warning_pct = float((await db.get_settings()).get("prop_warning_pct", 80))
    warning = (daily_limit is not None and daily_loss >= daily_limit * warning_pct / 100) or (max_floor is not None and equity <= max_floor + (initial * float(max_pct) / 100) * (1 - warning_pct / 100))
    total_profit = max(0.0, equity - initial)
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT day_key,equity,day_start_equity,profitable FROM prop_profile_daily_snapshots WHERE account_key=?", (status["account_key"],)) as cur:
            daily_rows = [dict(row) async for row in cur]
        async with conn.execute("SELECT pnl FROM trades WHERE user_id=? AND mode='PROP' AND status='CLOSED' ORDER BY closed_at DESC,id DESC LIMIT 1", (int(status["owner_user_id"]),)) as cur:
            latest_trade = await cur.fetchone()
        async with conn.execute("SELECT requested_at FROM prop_payout_requests WHERE account_key=? AND status='REQUESTED' ORDER BY id DESC LIMIT 1", (status["account_key"],)) as cur:
            last_payout = await cur.fetchone()
    best_day_profit = max([max(0.0, float(r["equity"])-float(r["day_start_equity"])) for r in daily_rows] + [max(0.0, equity-float(status["day_start_equity"]))])
    consistency_limit = rules.get("consistency_pct")
    consistency_used = best_day_profit / total_profit * 100 if total_profit > 0 else 0.0
    consistency_ok = consistency_limit is None or (total_profit > 0 and consistency_used <= float(consistency_limit))
    completed_profitable_days = profitable_days + int(equity > float(status["day_start_equity"]))
    profitable_days_required = int(rules.get("payout_profitable_days", 0))
    payout_days_remaining = max(0, profitable_days_required-completed_profitable_days)
    payout_gap_remaining = 0
    if last_payout and int(rules.get("payout_gap_days", 0)) > 0:
        try:
            last_requested = datetime.fromisoformat(str(last_payout["requested_at"]).replace("Z", "+00:00"))
            if last_requested.tzinfo is None: last_requested = last_requested.replace(tzinfo=timezone.utc)
            payout_gap_remaining = max(0, int(math.ceil((last_requested + timedelta(days=int(rules["payout_gap_days"])) - datetime.now(timezone.utc)).total_seconds()/86400)))
        except (ValueError, TypeError):
            payout_gap_remaining = int(rules["payout_gap_days"])
    minimum_payout = float(rules.get("payout_minimum") or 0)
    funded = "funded" in str(status["phase"]).lower()
    completed_days = [r for r in daily_rows if str(r["day_key"]) != day_key]
    last_completed_day = max(completed_days, key=lambda r: str(r["day_key"])) if completed_days else None
    last_day_profit = bool(last_completed_day and float(last_completed_day["equity"]) > float(last_completed_day["day_start_equity"]))
    last_trade_profit = bool(latest_trade and float(latest_trade["pnl"]) > 0)
    payout_checks = {
        "funded": funded,
        "minimum_profit_met": total_profit >= minimum_payout,
        "profitable_days_met": completed_profitable_days >= profitable_days_required,
        "consistency_met": consistency_ok,
        "payout_gap_met": payout_gap_remaining == 0,
        "last_day_profit_met": not rules.get("payout_require_last_day_profit", False) or last_day_profit,
        "last_trade_profit_met": not rules.get("payout_require_last_trade_profit", False) or last_trade_profit,
    }
    payout_eligible = all(payout_checks.values()) and total_profit > 0
    return {**status, "rules": rules, "verified": verified, "account_key": status["account_key"], "current_balance": float(account["balance"]), "current_equity": equity, "daily_limit_pct": daily_pct, "daily_loss": daily_loss, "daily_limit": daily_limit, "daily_remaining": daily_remaining, "max_drawdown_pct": max_pct, "max_loss": max_loss, "max_limit": initial * float(max_pct) / 100 if max_pct is not None else None, "max_floor": max_floor, "max_remaining": max_remaining, "warning_pct": warning_pct, "breached": breached, "daily_locked": bool(daily_breached), "phase_target_pct": target_pct, "phase_target_amount": target_amount, "phase_progress": phase_progress, "phase_remaining": max(0.0, target_amount - phase_progress) if target_amount is not None else None, "phase_target_reached": bool(target_amount is not None and phase_progress >= target_amount), "profitable_days": completed_profitable_days, "funded_payout_days_required": profitable_days_required, "payout_days_remaining": payout_days_remaining, "total_profit": total_profit, "best_day_profit": best_day_profit, "consistency_pct": consistency_used, "consistency_limit_pct": consistency_limit, "consistency_ok": consistency_ok, "payout_gap_days_remaining": payout_gap_remaining, "payout_minimum": minimum_payout, "payout_eligible": payout_eligible, "payout_checks": payout_checks, "last_day_profit": last_day_profit, "last_trade_profit": last_trade_profit, "health": "BREACHED" if breached else "STOPPED" if daily_breached else "WARNING" if warning else "HEALTHY" if verified else "UNVERIFIED"}


async def get_prop_status(user_id: int) -> dict | None:
    account = await mt5_engine.get_account_info()
    account_key = f"{account.get('login', '')}@{account.get('server', '')}".strip("@ ")
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT * FROM prop_account_profiles WHERE account_key=?", (account_key,)) as cur:
            row = await cur.fetchone()
        if not row:
            legacy_key = str(account.get("login", "")).strip()
            async with conn.execute("SELECT * FROM prop_account_profiles WHERE account_key=? AND owner_user_id=?", (legacy_key, int(user_id))) as cur:
                row = await cur.fetchone()
            if row:
                await conn.execute("UPDATE prop_account_profiles SET account_key=?,updated_at=CURRENT_TIMESTAMP WHERE account_key=? AND owner_user_id=?", (account_key, legacy_key, int(user_id)))
                await conn.commit()
                async with conn.execute("SELECT * FROM prop_account_profiles WHERE account_key=? AND owner_user_id=?", (account_key, int(user_id))) as cur:
                    row = await cur.fetchone()
    if row:
        return await _profile_status(dict(row), account)
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT * FROM prop_accounts WHERE user_id=?", (user_id,)) as cur:
            row = await cur.fetchone()
    if not row:
        return None
    status = dict(row)
    admin_rules = await db.get_settings()
    personal_goals = await db.get_setting(f"user_risk_goals:{user_id}", {})
    status["daily_limit_pct"] = min(float(admin_rules.get("prop_daily_loss_limit_pct", status["daily_limit_pct"])), float(personal_goals.get("daily_loss_pct", 100)))
    status["max_drawdown_pct"] = min(float(admin_rules.get("prop_max_loss_pct", status["max_drawdown_pct"])), float(personal_goals.get("max_loss_pct", 100)))
    warning_pct = float(admin_rules.get("prop_warning_pct", 80.0))
    account = account or await mt5_engine.get_account_info()
    today = (datetime.now(timezone.utc) - timedelta(hours=21)).date().isoformat()
    equity = account["equity"]
    if status["day_key"] != today:
        async with aiosqlite.connect(DB_PATH) as conn:
            await conn.execute("UPDATE prop_daily_snapshots SET profitable=CASE WHEN equity>day_start_equity THEN 1 ELSE 0 END WHERE user_id=? AND day_key=?", (user_id, status["day_key"]))
            await conn.commit()
        status["day_key"] = today
        status["day_start_equity"] = equity
        status["breached"] = 0
        async with aiosqlite.connect(DB_PATH) as conn:
            await conn.execute("UPDATE prop_accounts SET day_start_equity=?,day_key=?,peak_equity=MAX(peak_equity,?),updated_at=CURRENT_TIMESTAMP WHERE user_id=?", (equity, today, equity, user_id))
            await conn.commit()
    daily_loss = max(0.0, status["day_start_equity"] - equity)
    max_loss = max(0.0, status["initial_balance"] - equity)
    daily_limit = status["day_start_equity"] * status["daily_limit_pct"] / 100
    max_limit = status["initial_balance"] * status["max_drawdown_pct"] / 100
    daily_remaining = max(0.0, daily_limit - daily_loss)
    max_remaining = max(0.0, max_limit - max_loss)
    breached = daily_loss >= daily_limit or max_loss >= max_limit
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute("UPDATE prop_accounts SET peak_equity=MAX(peak_equity,?),breached=?,updated_at=CURRENT_TIMESTAMP WHERE user_id=?", (equity, int(breached), user_id))
        await conn.execute("INSERT INTO prop_daily_snapshots(user_id,day_key,equity,daily_loss,breached,day_start_equity) VALUES(?,?,?,?,?,?) ON CONFLICT(user_id,day_key) DO UPDATE SET equity=excluded.equity,daily_loss=MAX(daily_loss,excluded.daily_loss),breached=MAX(breached,excluded.breached)", (user_id, today, equity, daily_loss, int(breached), status["day_start_equity"]))
        async with conn.execute("SELECT COUNT(*) FROM (SELECT date(closed_at,'localtime') AS d FROM trades WHERE user_id=? AND mode='PROP' AND status='CLOSED' AND closed_at IS NOT NULL GROUP BY date(closed_at,'localtime') HAVING SUM(pnl)>0)", (user_id,)) as cur:
            profitable_days = int((await cur.fetchone())[0])
        await conn.commit()
    phase_key = str(status["phase"]).lower()
    target_pct = float(personal_goals.get("profit_goal_pct", 0)) or (float(admin_rules.get("prop_phase2_target_pct", 5.0)) if "phase 2" in phase_key else float(admin_rules.get("prop_phase1_target_pct", 8.0)) if "phase 1" in phase_key else 0.0)
    target_amount = status["initial_balance"] * target_pct / 100
    profit_progress = max(0.0, equity - status["initial_balance"])
    target_reached = bool(target_pct and profit_progress >= target_amount)
    warning = daily_loss >= daily_limit * warning_pct / 100 or max_loss >= max_limit * warning_pct / 100
    return {**status, "current_balance": float(account["balance"]), "current_equity": equity, "daily_loss": daily_loss, "daily_limit": daily_limit, "daily_remaining": daily_remaining, "max_loss": max_loss, "max_limit": max_limit, "max_remaining": max_remaining, "warning_pct": warning_pct, "breached": breached, "phase_target_pct": target_pct, "phase_target_amount": target_amount, "phase_progress": profit_progress, "phase_remaining": max(0.0, target_amount-profit_progress), "phase_target_reached": target_reached, "personal_goals": personal_goals, "profitable_days": profitable_days, "funded_payout_days_required": 5 if "funded" in phase_key else 0, "health": "BREACHED" if breached else "WARNING" if warning else "HEALTHY"}


async def account_risk_status(settings: dict, user_id: int | None = None) -> dict:
    account = await mt5_engine.get_account_info()
    now = datetime.now(timezone.utc)
    day_key = (now - timedelta(hours=21)).date().isoformat()
    account_key = f"{account.get('login', '')}@{account.get('server', '')}".strip("@ ") if user_id is not None else "legacy"
    if not account_key:
        account_key = str(user_id) if user_id is not None else "legacy"
    state = await db.get_setting(f"account_risk:{account_key}", None)
    if not isinstance(state, dict):
        mode = await mt5_engine.active_account_mode() if user_id is not None else None
        summary = await db.get_user_broker_summary(user_id, mode) if user_id is not None and mode else None
        initial = float((summary or {}).get("initial_balance") or account["balance"])
        state = {"initial_balance": initial, "day_start_equity": account["equity"], "day_key": day_key, "peak_equity": account["equity"], "breached": False}
    if state.get("day_key") != day_key:
        state.update({"day_key": day_key, "day_start_equity": account["equity"], "breached": False})
    state["peak_equity"] = max(float(state.get("peak_equity", account["equity"])), account["equity"])
    daily_loss = max(0.0, float(state["day_start_equity"]) - account["equity"])
    drawdown = max(0.0, float(state["initial_balance"]) - account["equity"])
    configured = await configured_user_risk_limits(user_id, await db.get_user(user_id), settings) if user_id is not None else {}
    daily_limit = float(state["day_start_equity"]) * float(configured.get("daily_loss_pct", settings["daily_loss_limit_pct"])) / 100
    max_limit = float(state["initial_balance"]) * float(configured.get("max_loss_pct", settings["max_drawdown_pct"])) / 100
    if daily_loss >= daily_limit or drawdown >= max_limit:
        state["breached"] = True
    await db.set_setting(f"account_risk:{account_key}", state)
    health = "BREACHED" if state["breached"] else "WARNING" if daily_loss >= daily_limit * 0.8 or drawdown >= max_limit * 0.8 else "HEALTHY"
    target_pct = float(configured.get("profit_target_pct", 0))
    target_amount = float(state["initial_balance"]) * target_pct / 100 if target_pct else None
    return {"health": health, "daily_loss": daily_loss, "daily_limit": daily_limit, "day_start_equity": state["day_start_equity"], "day_reset_utc": "21:00", "drawdown": drawdown, "max_drawdown_limit": max_limit, "initial_balance": state["initial_balance"], "profit_target_pct": target_pct, "profit_target_amount": target_amount, "equity": account["equity"]}


async def enforce_trade_limits(user_id: int, mode: str, settings: dict, real_daily_unlock: bool = False, risk_pct: float | None = None) -> None:
    timezone_name = await db.get_user_timezone(user_id)
    local_now = datetime.now(ZoneInfo(timezone_name))
    if local_now.weekday() == 6 or local_now.hour >= 23 or local_now.hour < 1:
        raise PermissionError("Trading is blocked on Sunday and from 23:00 to 01:00 in your selected timezone.")
    if local_now.weekday() not in settings.get("allowed_weekdays", [0, 1, 2, 3, 4]):
        raise PermissionError("Trading is blocked on this weekday by the Admin schedule.")
    sessions = settings.get("sessions", {})
    hours = settings.get("session_hours", {})
    active_windows = [hours[name] for name, enabled in sessions.items() if enabled and name in hours]
    if not active_windows or not any(int(start) <= local_now.hour < int(end) for start, end in active_windows):
        raise PermissionError("Outside the enabled trading sessions. Trading is allowed only during the Admin's selected market hours.")
    account = await mt5_engine.get_account_info()
    if mode == "REAL" and account.get("trade_mode") != 2:
        raise PermissionError("MT5 is not connected to a real account. Use Demo mode or connect the correct live account.")
    if mode == "PROP" and account.get("trade_mode") not in {1, 2}:
        raise PermissionError("MT5 is not connected to a live or contest account for Prop mode.")
    if mode == "DEMO" and account.get("trade_mode") != 0:
        raise PermissionError("MT5 is not connected to a Demo login. Use /addaccount DEMO.")
    user_record = await db.get_user(user_id) or {}
    limits = await configured_user_risk_limits(user_id, user_record, settings)
    safe_mode = limits["profile"] == "SAFE"
    reset_now = datetime.now(timezone.utc)
    day_start = reset_now.replace(hour=21, minute=0, second=0, microsecond=0)
    if reset_now.hour < 21:
        day_start -= timedelta(days=1)
    day_end = day_start + timedelta(days=1)
    async with aiosqlite.connect(DB_PATH) as conn:
        async with conn.execute("SELECT COUNT(*) FROM trades WHERE status='OPEN' AND user_id=? AND mode=?", (user_id, mode)) as cur:
            open_count = (await cur.fetchone())[0]
    if open_count >= int(settings["max_open_trades"]):
        raise PermissionError("Admin maximum open trade limit has been reached.")
    limit_state = await daily_trade_limit_state(user_id)
    if limit_state["needs_confirmation"]:
        raise PermissionError("DAILY_TRADE_LIMIT_CONFIRM")
    if mode == "PROP":
        prop = await get_prop_status(user_id)
        if not prop:
            raise PermissionError("Set your Prop account rules first with /setprop or in the Prop page.")
        if not prop.get("verified", prop.get("firm") == "Custom"):
            raise PermissionError("Prop rule template is unverified. Ask the Main Admin to verify its current source before trading.")
        if prop["breached"]:
            raise PermissionError("Prop account limit is breached. New trades are blocked until the Admin or user reviews the rules.")
        if prop.get("phase_target_reached"):
            raise PermissionError("Prop phase profit target has been reached. New entries are paused; confirm the phase with your prop firm before continuing.")
        if ((prop.get("daily_remaining") is not None and prop["daily_remaining"] <= 0)
                or (prop.get("max_remaining") is not None and prop["max_remaining"] <= 0)):
            raise PermissionError("Prop loss limit reached. Trading is paused to protect the account.")

    # Prop limits are evaluated against the account-keyed firm profile above; a separate
    # global guard must not stop unrelated Prop profiles. Personal/Real modes retain the
    # terminal-level guard because this deployment currently has one active MT5 session.
    if mode != "PROP":
        global_risk = await account_risk_status(settings, user_id)
        if global_risk["drawdown"] >= global_risk["max_drawdown_limit"]:
            raise PermissionError(f"Maximum loss limit reached. Trading is stopped for this connected MT5 account. Drawdown {global_risk['drawdown']:.2f}/{global_risk['max_drawdown_limit']:.2f}.")
        if safe_mode:
            account_state = await db.get_setting(f"account_risk:{account.get('login', '')}@{account.get('server', '')}", {})
            daily_start = float(account_state.get("day_start_equity", 0))
            lock_pct = float(settings.get("daily_profit_lock_pct", 2))
            local_day = datetime.now(ZoneInfo(await db.get_user_timezone(user_id))).date().isoformat()
            unlocked = await db.get_setting(f"profit_lock_override:{user_id}:{local_day}", False)
            if daily_start > 0 and global_risk["equity"] >= daily_start * (1 + lock_pct / 100) and lock_pct > 0 and not unlocked:
                raise PermissionError(f"SAFE mode daily profit lock reached {lock_pct:g}%. Confirm UNLOCK FOR TODAY to continue.")
        if mode == "REAL" and global_risk["daily_loss"] >= global_risk["daily_limit"] and not real_daily_unlock:
            raise PermissionError("REAL_DAILY_UNLOCK_REQUIRED")

    async with aiosqlite.connect(DB_PATH) as conn:
        async with conn.execute("SELECT closed_at,pnl FROM trades WHERE user_id=? AND mode=? AND status='CLOSED' AND pnl<0 AND closed_at>=? AND closed_at<?", (user_id, mode, day_start.strftime("%Y-%m-%d %H:%M:%S"), day_end.strftime("%Y-%m-%d %H:%M:%S"))) as cur:
            losses_today = len(await cur.fetchall())
    if losses_today >= 2:
        raise PermissionError("Daily loss protection stopped this account after two losing trades today.")

