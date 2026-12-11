from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import aiosqlite

from .config import DB_PATH, DEFAULT_SETTINGS

_write_lock = asyncio.Lock()

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS users(
  user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT NOT NULL DEFAULT '',
  language TEXT NOT NULL DEFAULT 'english', plan TEXT NOT NULL DEFAULT 'Free', preferred_mode TEXT NOT NULL DEFAULT 'DEMO',
  timezone TEXT NOT NULL DEFAULT 'Africa/Lagos', risk_profile TEXT NOT NULL DEFAULT 'SAFE', selected_mode TEXT NOT NULL DEFAULT 'SAFE',
  experience_level TEXT NOT NULL DEFAULT 'beginner',
  premium_until TEXT, preferred_pair TEXT NOT NULL DEFAULT 'EURUSD',
  timeframe TEXT NOT NULL DEFAULT '15m', teacher_day TEXT, teacher_count INTEGER NOT NULL DEFAULT 0,
  voice_enabled INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS user_workspaces(
  user_id INTEGER PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','active','suspended')),
  activated_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS user_broker_accounts(
  user_id INTEGER PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
  login TEXT NOT NULL, server TEXT NOT NULL, password_enc TEXT NOT NULL, metaapi_account_id TEXT NOT NULL DEFAULT '',
  currency TEXT NOT NULL DEFAULT '', balance REAL NOT NULL DEFAULT 0, equity REAL NOT NULL DEFAULT 0, initial_balance REAL NOT NULL DEFAULT 0,
  connected INTEGER NOT NULL DEFAULT 0, verified_at TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(login,server)
);
CREATE TABLE IF NOT EXISTS user_mode_broker_accounts(
  user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  mode TEXT NOT NULL CHECK(mode IN ('DEMO','PROP','REAL')),
  login TEXT NOT NULL, server TEXT NOT NULL, password_enc TEXT NOT NULL,
  metaapi_account_id TEXT NOT NULL DEFAULT '', currency TEXT NOT NULL DEFAULT '',
  balance REAL NOT NULL DEFAULT 0, equity REAL NOT NULL DEFAULT 0,
  initial_balance REAL NOT NULL DEFAULT 0, connected INTEGER NOT NULL DEFAULT 0,
  trade_mode INTEGER, verified_at TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(user_id,mode), UNIQUE(login,server)
);
CREATE TABLE IF NOT EXISTS trading_modes(
  mode_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
  active INTEGER NOT NULL DEFAULT 1, rules TEXT NOT NULL DEFAULT '{}',
  created_by INTEGER NOT NULL DEFAULT 0, updated_by INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS signals(
  id INTEGER PRIMARY KEY AUTOINCREMENT, pair TEXT NOT NULL, timeframe TEXT NOT NULL,
  side TEXT NOT NULL CHECK(side IN ('BUY','SELL','WAIT')), score REAL NOT NULL,
  core_score REAL NOT NULL, ai_score REAL NOT NULL DEFAULT 0, entry REAL, stop_loss REAL, take_profit REAL,
  risk_reward REAL, details TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS signal_executions(
  user_id INTEGER NOT NULL, signal_id INTEGER NOT NULL REFERENCES signals(id),
  mode TEXT NOT NULL CHECK(mode IN ('DEMO','PROP','REAL')),
  state TEXT NOT NULL DEFAULT 'PENDING', broker_ticket TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(user_id,signal_id,mode)
);
CREATE INDEX IF NOT EXISTS idx_signals_recent ON signals(created_at DESC);
CREATE TABLE IF NOT EXISTS trades(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ticket TEXT UNIQUE, user_id INTEGER NOT NULL,
  mode TEXT NOT NULL CHECK(mode IN ('REAL','PROP','DEMO')), pair TEXT NOT NULL,
  side TEXT NOT NULL CHECK(side IN ('BUY','SELL')), volume REAL NOT NULL,
  entry REAL, stop_loss REAL, take_profit REAL, pnl REAL NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'OPEN' CHECK(status IN ('OPEN','CLOSED','FAILED')),
  opened_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, closed_at TEXT, meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_trades_user_status ON trades(user_id,status,opened_at DESC);
CREATE TABLE IF NOT EXISTS demo_accounts(user_id INTEGER PRIMARY KEY, balance REAL NOT NULL, equity REAL NOT NULL, started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS prop_accounts(
  user_id INTEGER PRIMARY KEY, firm TEXT NOT NULL DEFAULT 'Custom', initial_balance REAL NOT NULL,
  daily_limit_pct REAL NOT NULL, max_drawdown_pct REAL NOT NULL, phase TEXT NOT NULL DEFAULT 'Phase 1',
  day_start_equity REAL NOT NULL, day_key TEXT NOT NULL, peak_equity REAL NOT NULL,
  breached INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS prop_daily_snapshots(
  user_id INTEGER NOT NULL, day_key TEXT NOT NULL, equity REAL NOT NULL,
  daily_loss REAL NOT NULL DEFAULT 0, breached INTEGER NOT NULL DEFAULT 0,
  day_start_equity REAL NOT NULL DEFAULT 0, profitable INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(user_id,day_key)
);
CREATE TABLE IF NOT EXISTS prop_rule_templates(
  firm TEXT NOT NULL, plan TEXT NOT NULL, phase TEXT NOT NULL, rules TEXT NOT NULL,
  source_url TEXT NOT NULL DEFAULT '', verified INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(firm,plan,phase)
);
CREATE TABLE IF NOT EXISTS prop_account_profiles(
  account_key TEXT PRIMARY KEY, owner_user_id INTEGER NOT NULL, firm TEXT NOT NULL, plan TEXT NOT NULL,
  phase TEXT NOT NULL, initial_balance REAL NOT NULL, day_start_equity REAL NOT NULL,
  day_key TEXT NOT NULL, peak_equity REAL NOT NULL, breached INTEGER NOT NULL DEFAULT 0,
  rules TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS prop_profile_daily_snapshots(
  account_key TEXT NOT NULL, day_key TEXT NOT NULL, equity REAL NOT NULL,
  daily_loss REAL NOT NULL DEFAULT 0, breached INTEGER NOT NULL DEFAULT 0,
  day_start_equity REAL NOT NULL DEFAULT 0, profitable INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(account_key,day_key)
);
CREATE TABLE IF NOT EXISTS prop_payout_requests(
  id INTEGER PRIMARY KEY AUTOINCREMENT, account_key TEXT NOT NULL, owner_user_id INTEGER NOT NULL,
  amount REAL NOT NULL, requested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, status TEXT NOT NULL DEFAULT 'REQUESTED'
);
CREATE TABLE IF NOT EXISTS subscriptions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, plan TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'PENDING', payment_method TEXT NOT NULL, amount REAL NOT NULL,
  currency TEXT NOT NULL, provider_ref TEXT, starts_at TEXT, expires_at TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, reviewed_by INTEGER
);
CREATE TABLE IF NOT EXISTS news_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, currency TEXT NOT NULL,
  impact TEXT NOT NULL, event_at TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'admin', actual TEXT,
  forecast TEXT, created_by INTEGER, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS news_articles(
  article_id TEXT PRIMARY KEY, headline TEXT NOT NULL, source TEXT NOT NULL DEFAULT '',
  published_at INTEGER NOT NULL, summary TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT 'general', fetched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_news_articles_published ON news_articles(published_at DESC);
CREATE TABLE IF NOT EXISTS firm_status(
  firm TEXT PRIMARY KEY, status TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '', source_url TEXT,
  updated_by INTEGER, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS journal(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, period TEXT NOT NULL,
  content TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, actor_id INTEGER NOT NULL, action TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS teacher_usage(user_id INTEGER NOT NULL, day_key TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(user_id,day_key));
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA)
        async with db.execute("PRAGMA table_info(users)") as cur:
            columns = {row[1] async for row in cur}
        for name, declaration in (("experience_level", "TEXT NOT NULL DEFAULT 'beginner'"), ("timezone", "TEXT NOT NULL DEFAULT 'Africa/Lagos'"), ("risk_profile", "TEXT NOT NULL DEFAULT 'SAFE'"), ("selected_mode", "TEXT NOT NULL DEFAULT 'SAFE'"), ("voice_enabled", "INTEGER NOT NULL DEFAULT 0")):
            if name not in columns:
                await db.execute(f"ALTER TABLE users ADD COLUMN {name} {declaration}")
        async with db.execute("PRAGMA table_info(user_broker_accounts)") as cur:
            broker_columns = {row[1] async for row in cur}
        if "initial_balance" not in broker_columns:
            await db.execute("ALTER TABLE user_broker_accounts ADD COLUMN initial_balance REAL NOT NULL DEFAULT 0")
        if "metaapi_account_id" not in broker_columns:
            await db.execute("ALTER TABLE user_broker_accounts ADD COLUMN metaapi_account_id TEXT NOT NULL DEFAULT ''")
        async with db.execute("PRAGMA table_info(prop_daily_snapshots)") as cur:
            snapshot_columns = {row[1] async for row in cur}
        for name, declaration in (("day_start_equity", "REAL NOT NULL DEFAULT 0"), ("profitable", "INTEGER NOT NULL DEFAULT 0")):
            if name not in snapshot_columns:
                await db.execute(f"ALTER TABLE prop_daily_snapshots ADD COLUMN {name} {declaration}")
        await db.commit()
    current = await get_setting("all_settings")
    if not isinstance(current, dict):
        await set_setting("all_settings", DEFAULT_SETTINGS)
    else:
        merged = merge_settings(DEFAULT_SETTINGS, current)
        if merged.get("news_filter_enabled") is True:
            async with aiosqlite.connect(DB_PATH) as conn:
                async with conn.execute("SELECT 1 FROM audit_log WHERE action='news_filter_toggled' OR (action='admin_settings_saved' AND detail LIKE '%news_filter_enabled%') LIMIT 1") as cur:
                    explicitly_configured = await cur.fetchone()
            if not explicitly_configured:
                merged["news_filter_enabled"] = False
        allowed_payment_methods = set(DEFAULT_SETTINGS["payment_methods"])
        merged["payment_methods"] = {name: flag for name, flag in merged.get("payment_methods", {}).items() if name in allowed_payment_methods}
        if merged != current:
            await set_setting("all_settings", merged)
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute("UPDATE subscriptions SET status='FAILED' WHERE payment_method NOT IN ('stars','bank','crypto') AND status='PENDING'")
        await conn.commit()
    await ensure_default_trading_modes()
    from . import prop_rules
    await prop_rules.ensure_seed_rules()


def merge_settings(defaults: dict[str, Any], stored: dict[str, Any]) -> dict[str, Any]:
    result = dict(defaults)
    for key, value in stored.items():
        if key not in defaults:
            continue
        if isinstance(value, dict) and isinstance(defaults.get(key), dict):
            result[key] = merge_settings(defaults[key], value)
        else:
            result[key] = value
    return result


async def get_setting(key: str, default: Any = None) -> Any:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT value FROM settings WHERE key=?", (key,)) as cur:
            row = await cur.fetchone()
    return json.loads(row[0]) if row else default


async def set_setting(key: str, value: Any) -> None:
    async with _write_lock, aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at", (key, json.dumps(value, ensure_ascii=False), _now()))
        await db.commit()


async def get_settings() -> dict[str, Any]:
    return merge_settings(DEFAULT_SETTINGS, await get_setting("all_settings", {}))


async def upsert_news_articles(articles: list[dict[str, Any]]) -> int:
    if not articles:
        return 0
    async with _write_lock, aiosqlite.connect(DB_PATH) as conn:
        before = conn.total_changes
        await conn.executemany(
            "INSERT INTO news_articles(article_id,headline,source,published_at,summary,url,category) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(article_id) DO UPDATE SET headline=excluded.headline,source=excluded.source,published_at=excluded.published_at,summary=excluded.summary,url=excluded.url,category=excluded.category,fetched_at=CURRENT_TIMESTAMP",
            [(str(a["article_id"]), str(a["headline"])[:500], str(a.get("source", ""))[:160], int(a["published_at"]), str(a.get("summary", ""))[:4000], str(a.get("url", ""))[:2000], str(a.get("category", "general"))[:40]) for a in articles],
        )
        await conn.execute("DELETE FROM news_articles WHERE published_at < strftime('%s','now') - 2592000")
        await conn.commit()
        return conn.total_changes - before


async def list_news_articles(limit: int = 100) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT article_id,headline,source,published_at,summary,url,category FROM news_articles ORDER BY published_at DESC LIMIT ?", (max(1, min(int(limit), 200)),)) as cur:
            return [dict(row) async for row in cur]


async def get_news_article(article_id: str) -> dict[str, Any] | None:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT article_id,headline,source,published_at,summary,url,category FROM news_articles WHERE article_id=?", (str(article_id),)) as cur:
            row = await cur.fetchone()
    return dict(row) if row else None


async def save_settings(settings: dict[str, Any]) -> dict[str, Any]:
    merged = merge_settings(DEFAULT_SETTINGS, settings)
    await set_setting("all_settings", merged)
    return merged


async def upsert_user(user_id: int, username: str | None, first_name: str) -> None:
    async with _write_lock, aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT INTO users(user_id,username,first_name,language) VALUES(?,?,?,'english') ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,first_name=excluded.first_name,language='english',last_seen=CURRENT_TIMESTAMP", (user_id, username, first_name))
        await db.commit()


async def ensure_workspace(user_id: int, active: bool = False) -> dict[str, Any]:
    status = "active" if active else "pending"
    async with _write_lock, aiosqlite.connect(DB_PATH) as conn:
        await conn.execute("INSERT INTO user_workspaces(user_id,status,activated_at) VALUES(?,?,CASE WHEN ?='active' THEN CURRENT_TIMESTAMP ELSE NULL END) ON CONFLICT(user_id) DO NOTHING", (int(user_id), status, status))
        async with conn.execute("SELECT user_id,status,activated_at,created_at FROM user_workspaces WHERE user_id=?", (int(user_id),)) as cur:
            row = await cur.fetchone()
        await conn.commit()
    return dict(zip(("user_id", "status", "activated_at", "created_at"), row)) if row else {}


async def activate_workspace(user_id: int) -> dict[str, Any]:
    async with _write_lock, aiosqlite.connect(DB_PATH) as conn:
        await conn.execute("INSERT INTO user_workspaces(user_id,status,activated_at) VALUES(?,'active',CURRENT_TIMESTAMP) ON CONFLICT(user_id) DO UPDATE SET status='active',activated_at=COALESCE(user_workspaces.activated_at,CURRENT_TIMESTAMP),updated_at=CURRENT_TIMESTAMP", (int(user_id),))
        await conn.commit()
    return await ensure_workspace(user_id)


async def get_workspace(user_id: int) -> dict[str, Any] | None:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT * FROM user_workspaces WHERE user_id=?", (int(user_id),)) as cur:
            row = await cur.fetchone()
    return dict(row) if row else None


async def set_workspace_status(user_id: int, status: str) -> None:
    if status not in {"pending", "active", "suspended"}:
        raise ValueError("Invalid workspace status.")
    async with _write_lock, aiosqlite.connect(DB_PATH) as conn:
        await conn.execute("INSERT INTO user_workspaces(user_id,status,activated_at) VALUES(?,?,CASE WHEN ?='active' THEN CURRENT_TIMESTAMP ELSE NULL END) ON CONFLICT(user_id) DO UPDATE SET status=excluded.status,updated_at=CURRENT_TIMESTAMP", (int(user_id), status, status))
        await conn.commit()


async def save_user_broker_account(user_id: int, credentials: dict[str, str], info: dict[str, Any], mode: str | None = None) -> None:
    from .security import encrypt_secret
    raw_trade_mode = info.get("trade_mode")
    if mode is None:
        mode = "DEMO" if raw_trade_mode == 0 else "PROP" if raw_trade_mode == 1 else "REAL"
    mode = str(mode).upper()
    if mode not in {"DEMO", "PROP", "REAL"}:
        raise ValueError("Account mode must be DEMO, PROP, or REAL.")
    login, server = str(credentials["login"]).strip(), str(credentials["server"]).strip()
    password_enc = encrypt_secret(str(credentials["password"]))
    async with _write_lock, aiosqlite.connect(DB_PATH) as conn:
        async with conn.execute("SELECT login,server FROM user_mode_broker_accounts WHERE user_id=? AND mode=?", (int(user_id), mode)) as cur:
            previous = await cur.fetchone()
        if previous and (str(previous[0]) != login or str(previous[1]).casefold() != server.casefold()):
            async with conn.execute("SELECT COUNT(*) FROM trades WHERE user_id=? AND mode=? AND status='OPEN'", (int(user_id), mode)) as cur:
                has_open = int((await cur.fetchone())[0]) > 0
            if has_open:
                raise ValueError(f"Close or reconcile open {mode} trades before replacing that MT5 login.")
        owner = await conn.execute("SELECT user_id,mode FROM user_mode_broker_accounts WHERE login=? AND server=? AND NOT(user_id=? AND mode=?)", (login, server, int(user_id), mode))
        if await owner.fetchone():
            raise ValueError("This MT5 account is already linked to another workspace.")
        await conn.execute("INSERT INTO user_mode_broker_accounts(user_id,mode,login,server,password_enc,metaapi_account_id,currency,balance,equity,initial_balance,connected,trade_mode,verified_at) VALUES(?,?,?,?,?,?,?,?,?,?,1,?,CURRENT_TIMESTAMP) ON CONFLICT(user_id,mode) DO UPDATE SET login=excluded.login,server=excluded.server,password_enc=excluded.password_enc,metaapi_account_id=excluded.metaapi_account_id,currency=excluded.currency,balance=excluded.balance,equity=excluded.equity,initial_balance=CASE WHEN user_mode_broker_accounts.login=excluded.login AND user_mode_broker_accounts.server=excluded.server THEN user_mode_broker_accounts.initial_balance ELSE excluded.initial_balance END,connected=1,trade_mode=excluded.trade_mode,verified_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP", (int(user_id), mode, login, server, password_enc, str(info.get("metaapi_account_id", "")), str(info.get("currency", "")), float(info.get("balance", 0)), float(info.get("equity", 0)), float(info.get("balance", 0)), info.get("trade_mode")))
        # Keep the old one-account table populated for non-trading legacy readers; all
        # execution and connection selection uses the mode-scoped table above.
        async with conn.execute("SELECT user_id FROM user_broker_accounts WHERE login=? AND server=?", (login, server)) as cur:
            legacy_owner = await cur.fetchone()
        if not legacy_owner or int(legacy_owner[0]) == int(user_id):
            await conn.execute("INSERT INTO user_broker_accounts(user_id,login,server,password_enc,metaapi_account_id,currency,balance,equity,initial_balance,connected,verified_at) VALUES(?,?,?,?,?,?,?,?,?,1,CURRENT_TIMESTAMP) ON CONFLICT(user_id) DO UPDATE SET login=excluded.login,server=excluded.server,password_enc=excluded.password_enc,metaapi_account_id=excluded.metaapi_account_id,currency=excluded.currency,balance=excluded.balance,equity=excluded.equity,initial_balance=CASE WHEN user_broker_accounts.login=excluded.login AND user_broker_accounts.server=excluded.server THEN user_broker_accounts.initial_balance ELSE excluded.initial_balance END,connected=1,verified_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP", (int(user_id), login, server, password_enc, str(info.get("metaapi_account_id", "")), str(info.get("currency", "")), float(info.get("balance", 0)), float(info.get("equity", 0)), float(info.get("balance", 0))))
        await conn.commit()


async def get_user_broker_credentials(user_id: int, mode: str | None = None) -> dict[str, str] | None:
    from .security import decrypt_secret
    mode = str(mode).upper() if mode else None
    async with aiosqlite.connect(DB_PATH) as conn:
        if mode:
            async with conn.execute("SELECT mode,login,server,password_enc,metaapi_account_id,trade_mode FROM user_mode_broker_accounts WHERE user_id=? AND mode=? AND connected=1", (int(user_id), mode)) as cur:
                row = await cur.fetchone()
        else:
            async with conn.execute("SELECT mode,login,server,password_enc,metaapi_account_id,trade_mode FROM user_mode_broker_accounts WHERE user_id=? AND connected=1 ORDER BY CASE mode WHEN 'DEMO' THEN 0 WHEN 'PROP' THEN 1 ELSE 2 END LIMIT 1", (int(user_id),)) as cur:
                row = await cur.fetchone()
    if not row:
        return None
    password = decrypt_secret(str(row[3]))
    if not password:
        raise RuntimeError("Saved MT5 password could not be decrypted. Reconnect that mode with /addaccount.")
    return {"mode": str(row[0]), "login": str(row[1]), "server": str(row[2]), "password": password, "metaapi_account_id": str(row[4]), "trade_mode": row[5]}


async def get_user_broker_summary(user_id: int, mode: str | None = None) -> dict[str, Any] | None:
    mode = str(mode).upper() if mode else None
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        if mode:
            async with conn.execute("SELECT mode,login,server,currency,balance,equity,initial_balance,connected,trade_mode,verified_at,metaapi_account_id FROM user_mode_broker_accounts WHERE user_id=? AND mode=?", (int(user_id), mode)) as cur:
                row = await cur.fetchone()
        else:
            async with conn.execute("SELECT mode,login,server,currency,balance,equity,initial_balance,connected,trade_mode,verified_at,metaapi_account_id FROM user_mode_broker_accounts WHERE user_id=? ORDER BY CASE mode WHEN 'DEMO' THEN 0 WHEN 'PROP' THEN 1 ELSE 2 END LIMIT 1", (int(user_id),)) as cur:
                row = await cur.fetchone()
    return dict(row) if row else None


async def list_user_broker_accounts(user_id: int) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT mode,login,server,currency,balance,equity,initial_balance,connected,trade_mode,verified_at,metaapi_account_id FROM user_mode_broker_accounts WHERE user_id=? ORDER BY CASE mode WHEN 'DEMO' THEN 0 WHEN 'PROP' THEN 1 ELSE 2 END", (int(user_id),)) as cur:
            return [dict(row) async for row in cur]


async def update_user_broker_snapshot(user_id: int, info: dict[str, Any], mode: str | None = None) -> None:
    mode = str(mode or info.get("mode", "")).upper()
    if mode not in {"DEMO", "PROP", "REAL"}:
        raise ValueError("Specify the account mode when updating an MT5 snapshot.")
    async with _write_lock, aiosqlite.connect(DB_PATH) as conn:
        await conn.execute("UPDATE user_mode_broker_accounts SET currency=?,balance=?,equity=?,trade_mode=?,connected=1,verified_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP WHERE user_id=? AND mode=? AND login=? AND server=?", (str(info.get("currency", "")), float(info.get("balance", 0)), float(info.get("equity", 0)), info.get("trade_mode"), int(user_id), mode, str(info.get("login", "")), str(info.get("server", ""))))
        await conn.commit()


async def delete_user_broker_account(user_id: int, mode: str | None = None) -> bool:
    async with _write_lock, aiosqlite.connect(DB_PATH) as conn:
        cur = await conn.execute("DELETE FROM user_mode_broker_accounts WHERE user_id=? AND mode=?", (int(user_id), str(mode).upper())) if mode else await conn.execute("DELETE FROM user_mode_broker_accounts WHERE user_id=?", (int(user_id),))
        async with conn.execute("SELECT login,server,password_enc,metaapi_account_id,currency,balance,equity,initial_balance FROM user_mode_broker_accounts WHERE user_id=? ORDER BY CASE mode WHEN 'DEMO' THEN 0 WHEN 'PROP' THEN 1 ELSE 2 END LIMIT 1", (int(user_id),)) as lookup:
            remaining = await lookup.fetchone()
        if remaining:
            await conn.execute("UPDATE user_broker_accounts SET login=?,server=?,password_enc=?,metaapi_account_id=?,currency=?,balance=?,equity=?,initial_balance=?,connected=1,updated_at=CURRENT_TIMESTAMP WHERE user_id=?", (*remaining, int(user_id)))
        else:
            await conn.execute("DELETE FROM user_broker_accounts WHERE user_id=?", (int(user_id),))
        await conn.commit()
    return cur.rowcount > 0


async def ensure_default_trading_modes() -> None:
    defaults = {
        "SAFE": {"risk_pct": 0.5, "daily_loss_pct": 3, "max_loss_pct": 10, "profit_target_pct": 8, "daily_loss_baseline": "day_start_equity_21_utc", "max_loss_baseline": "initial_balance", "target_baseline": "initial_balance", "max_trades_per_day": 2},
        "NORMAL": {"risk_pct": 1, "daily_loss_pct": 5, "max_loss_pct": 10, "profit_target_pct": 8, "daily_loss_baseline": "day_start_equity_21_utc", "max_loss_baseline": "initial_balance", "target_baseline": "initial_balance", "max_trades_per_day": 5},
    }
    async with _write_lock, aiosqlite.connect(DB_PATH) as conn:
        for name, rules in defaults.items():
            await conn.execute("INSERT OR IGNORE INTO trading_modes(name,active,rules) VALUES(?,1,?)", (name, json.dumps(rules)))
        await conn.commit()


async def list_trading_modes() -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT * FROM trading_modes ORDER BY mode_id") as cur:
            rows = [dict(row) async for row in cur]
    for row in rows:
        row["rules"] = json.loads(row["rules"] or "{}")
    return rows


async def save_trading_mode(name: str, rules: dict[str, Any], mode_id: int | None = None, actor: int = 0) -> int:
    name = str(name).strip()
    if not name or len(name) > 40 or not name.replace(" ", "").replace("-", "").replace("_", "").isalnum():
        raise ValueError("Mode name must be 1-40 letters/numbers/spaces/dashes/underscores.")
    pct_fields = ("risk_pct", "daily_loss_pct", "max_loss_pct", "profit_target_pct")
    for field in pct_fields:
        value = rules.get(field)
        if value is not None and (not isinstance(value, (int, float)) or value < 0 or value > 100):
            raise ValueError(f"{field} must be between 0 and 100.")
    if "max_trades_per_day" in rules:
        try:
            trades_per_day = int(rules["max_trades_per_day"])
        except (TypeError, ValueError) as exc:
            raise ValueError("max_trades_per_day must be a whole number from 1 to 1000.") from exc
        if trades_per_day < 1 or trades_per_day > 1000:
            raise ValueError("max_trades_per_day must be a whole number from 1 to 1000.")
        rules["max_trades_per_day"] = trades_per_day
    rules = {**rules, "daily_loss_baseline": "day_start_equity_21_utc", "max_loss_baseline": "initial_balance", "target_baseline": "initial_balance"}
    async with _write_lock, aiosqlite.connect(DB_PATH) as conn:
        if mode_id is None:
            active = bool(rules.pop("active", True))
            cur = await conn.execute("INSERT INTO trading_modes(name,active,rules,created_by,updated_by) VALUES(?,?,?,?,?)", (name, int(active), json.dumps(rules), int(actor), int(actor)))
            result = int(cur.lastrowid)
        else:
            async with conn.execute("SELECT name FROM trading_modes WHERE mode_id=?", (int(mode_id),)) as cur:
                existing = await cur.fetchone()
            if not existing:
                raise ValueError("Trading mode not found.")
            old_name = str(existing[0])
            active = bool(rules.pop("active", True))
            if not active:
                async with conn.execute("SELECT COUNT(*) FROM users WHERE selected_mode=?", (old_name,)) as cur:
                    assigned = int((await cur.fetchone())[0])
                if assigned:
                    raise ValueError(f"This mode is selected by {assigned} user(s). Move them to another mode before deactivating it.")
            cur = await conn.execute("UPDATE trading_modes SET name=?,active=?,rules=?,updated_by=?,updated_at=CURRENT_TIMESTAMP WHERE mode_id=?", (name, int(active), json.dumps(rules), int(actor), int(mode_id)))
            if cur.rowcount != 1:
                raise ValueError("Trading mode not found.")
            if old_name != name:
                await conn.execute("UPDATE users SET selected_mode=? WHERE selected_mode=?", (name, old_name))
            result = int(mode_id)
        await conn.commit()
    return result


async def delete_trading_mode(mode_id: int) -> None:
    async with _write_lock, aiosqlite.connect(DB_PATH) as conn:
        async with conn.execute("SELECT name FROM trading_modes WHERE mode_id=?", (int(mode_id),)) as cur:
            row = await cur.fetchone()
        if not row:
            raise ValueError("Trading mode not found.")
        async with conn.execute("SELECT COUNT(*) FROM users WHERE selected_mode=?", (row[0],)) as cur:
            selected = int((await cur.fetchone())[0])
        if selected:
            raise ValueError(f"This mode is selected by {selected} user(s). Move them to another mode before deleting it.")
        cur = await conn.execute("DELETE FROM trading_modes WHERE mode_id=?", (int(mode_id),))
        await conn.commit()
    if cur.rowcount != 1:
        raise ValueError("Trading mode not found.")


async def get_user(user_id: int) -> dict[str, Any] | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE user_id=?", (user_id,)) as cur:
            row = await cur.fetchone()
    return dict(row) if row else None


async def get_user_voice_enabled(user_id: int) -> bool:
    user = await get_user(user_id)
    return bool(user and user.get("voice_enabled", 0))


async def set_user_voice_enabled(user_id: int, enabled: bool) -> bool:
    async with _write_lock, aiosqlite.connect(DB_PATH) as conn:
        cur = await conn.execute("UPDATE users SET voice_enabled=? WHERE user_id=?", (int(bool(enabled)), int(user_id)))
        await conn.commit()
        if cur.rowcount != 1:
            raise ValueError("Start the bot with /start before changing voice settings.")
    return bool(enabled)


async def get_user_timezone(user_id: int) -> str:
    user = await get_user(user_id)
    value = str(user.get("timezone", "Africa/Lagos") if user else "Africa/Lagos")
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        ZoneInfo(value)
        return value
    except (ZoneInfoNotFoundError, ValueError):
        return "Africa/Lagos"


async def update_user_controls(user_id: int, *, timezone_name: str | None = None, risk_profile: str | None = None) -> dict[str, Any]:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    updates, values = [], []
    if timezone_name is not None:
        try:
            ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("Enter a valid IANA timezone, such as Africa/Lagos.") from exc
        updates.append("timezone=?")
        values.append(timezone_name[:80])
    if risk_profile is not None:
        risk_profile = risk_profile.upper()
        if risk_profile not in {"SAFE", "NORMAL"}:
            raise ValueError("Risk profile must be SAFE or NORMAL.")
        updates.append("risk_profile=?")
        values.append(risk_profile)
    if updates:
        async with _write_lock, aiosqlite.connect(DB_PATH) as conn:
            await conn.execute(f"UPDATE users SET {','.join(updates)} WHERE user_id=?", (*values, int(user_id)))
            await conn.commit()
    return await get_user(user_id) or {}


async def get_user_preferences(user_id: int, available_pairs: list[str]) -> dict[str, Any]:
    allowed = list(dict.fromkeys(str(pair).upper() for pair in available_pairs))
    stored = await get_setting(f"user_preferences:{int(user_id)}", {})
    starter_pairs = [p for p in ("EURUSD", "XAUUSD") if p in allowed]
    defaults = {"active_pairs": allowed, "favorite_pairs": [], "strategies": ["ict", "trend", "ftmo_safe"], "experience_level": "beginner"}
    if not isinstance(stored, dict):
        stored = {}
    prefs = {**defaults, **stored}
    prefs["active_pairs"] = [p for p in dict.fromkeys(prefs.get("active_pairs", [])) if p in allowed]
    prefs["favorite_pairs"] = [p for p in dict.fromkeys(prefs.get("favorite_pairs", [])) if p in allowed]
    known_strategies = {"ict", "trend", "mamba", "price_action", "scalping", "intraday", "swing", "gold", "btc", "range", "breakout", "ftmo_safe"}
    prefs["strategies"] = [s for s in dict.fromkeys(prefs.get("strategies", [])) if s in known_strategies]
    prefs["strategies"] = list(dict.fromkeys(prefs["strategies"] + ["ftmo_safe"]))
    prefs["experience_level"] = prefs.get("experience_level") if prefs.get("experience_level") in {"beginner", "pro"} else "beginner"
    return prefs


async def save_user_preferences(user_id: int, prefs: dict[str, Any]) -> None:
    await set_setting(f"user_preferences:{int(user_id)}", prefs)


async def set_user_mode(user_id: int, mode: str) -> None:
    mode = mode.upper()
    if mode in {"DEMO", "PROP", "REAL"}:
        async with _write_lock, aiosqlite.connect(DB_PATH) as conn:
            await conn.execute("UPDATE users SET preferred_mode=? WHERE user_id=?", (mode, int(user_id)))
            await conn.commit()
        return
    modes = await list_trading_modes()
    valid = {str(row["name"]).upper() for row in modes if row["active"]}
    if mode not in valid:
        raise ValueError("Choose an active Admin-configured workspace trading mode.")
    async with _write_lock, aiosqlite.connect(DB_PATH) as conn:
        await conn.execute("UPDATE users SET selected_mode=?,risk_profile=? WHERE user_id=?", (mode, "NORMAL" if mode == "NORMAL" else "SAFE", user_id))
        await conn.commit()


async def selected_trading_mode(user_id: int) -> dict[str, Any]:
    user = await get_user(user_id) or {}
    name = str(user.get("selected_mode") or user.get("risk_profile") or "SAFE")
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT * FROM trading_modes WHERE name=? COLLATE NOCASE AND active=1", (name,)) as cur:
            row = await cur.fetchone()
    if row:
        result = dict(row)
        result["rules"] = json.loads(result["rules"] or "{}")
        return result
    modes = await list_trading_modes()
    return next((mode for mode in modes if mode["active"]), {})


async def list_users(limit: int = 500) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT u.user_id,u.username,u.first_name,u.plan,u.premium_until,u.experience_level,u.timezone,u.risk_profile,u.selected_mode,u.preferred_mode,u.created_at,u.last_seen,w.status AS workspace_status,b.login AS broker_login,b.server AS broker_server,b.currency AS broker_currency,b.balance AS broker_balance,b.equity AS broker_equity FROM users u LEFT JOIN user_workspaces w ON w.user_id=u.user_id LEFT JOIN user_broker_accounts b ON b.user_id=u.user_id ORDER BY u.last_seen DESC LIMIT ?", (limit,)) as cur:
            return [dict(row) async for row in cur]


async def insert_signal(signal: dict[str, Any]) -> int:
    async with _write_lock, aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("INSERT INTO signals(pair,timeframe,side,score,core_score,ai_score,entry,stop_loss,take_profit,risk_reward,details) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (signal["pair"], signal["timeframe"], signal["side"], signal["score"], signal["core_score"], signal.get("ai_score", 0), signal.get("entry"), signal.get("stop_loss"), signal.get("take_profit"), signal.get("risk_reward"), json.dumps(signal.get("details", {}), ensure_ascii=False)))
        await db.commit()
        return int(cur.lastrowid)


async def recent_signals(limit: int = 50, pair: str | None = None) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if pair:
            cur = await db.execute("SELECT * FROM signals WHERE pair=? ORDER BY id DESC LIMIT ?", (pair, limit))
        else:
            cur = await db.execute("SELECT * FROM signals ORDER BY id DESC LIMIT ?", (limit,))
        rows = [dict(row) async for row in cur]
    for row in rows:
        row["details"] = json.loads(row["details"] or "{}")
    return rows


async def get_signal(signal_id: int) -> dict[str, Any] | None:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT * FROM signals WHERE id=?", (signal_id,)) as cur:
            row = await cur.fetchone()
    if not row:
        return None
    result = dict(row)
    result["details"] = json.loads(result["details"] or "{}")
    return result


async def user_trades(user_id: int, mode: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        if mode:
            cur = await conn.execute("SELECT * FROM trades WHERE user_id=? AND mode=? ORDER BY id DESC LIMIT ?", (user_id, mode, limit))
        else:
            cur = await conn.execute("SELECT * FROM trades WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit))
        return [dict(row) async for row in cur]


async def open_trades(user_id: int | None = None, mode: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM trades WHERE status='OPEN'"
    args: list[Any] = []
    if user_id is not None:
        sql += " AND user_id=?"
        args.append(user_id)
    if mode:
        sql += " AND mode=?"
        args.append(mode)
    sql += " ORDER BY id DESC"
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute(sql, args)
        return [dict(row) async for row in cur]


async def create_trade(trade: dict[str, Any]) -> int:
    async with _write_lock, aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("INSERT INTO trades(ticket,user_id,mode,pair,side,volume,entry,stop_loss,take_profit,status,meta) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (trade.get("ticket"), trade["user_id"], trade["mode"], trade["pair"], trade["side"], trade["volume"], trade.get("entry"), trade.get("stop_loss"), trade.get("take_profit"), trade.get("status", "OPEN"), json.dumps(trade.get("meta", {}))))
        await db.commit()
        return int(cur.lastrowid)


async def reserve_signal_execution(user_id: int, signal_id: int, mode: str) -> bool:
    async with _write_lock, aiosqlite.connect(DB_PATH) as conn:
        cur = await conn.execute("INSERT OR IGNORE INTO signal_executions(user_id,signal_id,mode,state) VALUES(?,?,?,'PENDING')", (int(user_id), int(signal_id), str(mode).upper()))
        await conn.commit()
    return cur.rowcount == 1


async def finish_signal_execution(user_id: int, signal_id: int, mode: str, broker_ticket: str) -> None:
    async with _write_lock, aiosqlite.connect(DB_PATH) as conn:
        await conn.execute("UPDATE signal_executions SET state='CONFIRMED',broker_ticket=? WHERE user_id=? AND signal_id=? AND mode=?", (str(broker_ticket), int(user_id), int(signal_id), str(mode).upper()))
        await conn.commit()


async def audit(actor_id: int, action: str, detail: dict[str, Any] | None = None) -> None:
    async with _write_lock, aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT INTO audit_log(actor_id,action,detail) VALUES(?,?,?)", (actor_id, action, json.dumps(detail or {}, ensure_ascii=False)))
        await db.commit()


async def consume_teacher_question(user_id: int, limit: int, day_key: str) -> bool:
    if limit <= 0:
        return False
    async with _write_lock, aiosqlite.connect(DB_PATH) as conn:
        await conn.execute("INSERT OR IGNORE INTO teacher_usage(user_id,day_key,count) VALUES(?,?,0)", (user_id, day_key))
        cur = await conn.execute("UPDATE teacher_usage SET count=count+1 WHERE user_id=? AND day_key=? AND count<?", (user_id, day_key, limit))
        await conn.commit()
        return cur.rowcount == 1

