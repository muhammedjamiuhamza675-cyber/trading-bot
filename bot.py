from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from datetime import datetime, time as local_time, timezone
from zoneinfo import ZoneInfo

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, Update
from telegram.ext import Application, ApplicationBuilder, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, PreCheckoutQueryHandler, filters

from backend import admin, ai_engine, backtest_engine, db, journal_engine, mt5_engine, news_engine, prop_rules, prop_watchdog, risk_manager, signals, subscriptions, trade_engine
from backend import manual_signal_flow, voice
from backend.leadership import execution_leadership
from backend.config import ADMIN_IDS, BOT_TOKEN, TIMEZONE
from backend.security import is_admin, is_main_admin, safe_error

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("hamzzyfx.bot")
_manual_execution_locks: dict[int, asyncio.Lock] = {}

COMMANDS = [
    ("start", "Start the bot"), ("help", "Show available commands"),
    ("addaccount", "Connect a Demo, Prop, or Real MT5 login"), ("account", "Check or remove a mode account"),
    ("status", "Bot and account status"), ("signal", "Analyze a market pair"),
    ("signals", "Recent signals"), ("positions", "Open trades"), ("execute", "Review a manual signal"),
    ("close", "Close one managed position"), ("breakeven", "Move a stop to entry"), ("halfclose", "Close half of a position"),
    ("trading", "Choose Demo, Prop or Real mode"), ("demo", "Demo account status"),
    ("setprop", "Set Prop account rules"), ("propstatus", "Prop account protection"),
    ("pair", "Choose analysis pair"), ("timeframe", "Choose chart timeframe"),
    ("strategy", "Choose analysis strategies"), ("backtest", "Replay historical candles"),
    ("copytrade", "Review a signal (not account mirroring)"), ("risk", "Calculate trade risk"),
    ("bestpair", "Find the strongest current setup"),
    ("news", "Upcoming market news"), ("teacher", "Ask the AI Teacher"),
    ("newsfilter", "Choose news alert currencies or set Admin filter"), ("proprule", "Edit Prop rules (Admin)"), ("propfirms", "Show configured Prop firm notes"),
    ("checkfirm", "Review configured Prop firm notes"),
    ("journal", "Show trade performance report"), ("weeklyreport", "Show the weekly report"), ("streak", "Show Prop discipline streak"),
    ("payout", "Check or request Prop payout"), ("learn", "Open a trading lesson"), ("quiz", "Take a trading quiz"),
    ("voice", "Set voice alerts on or off"), ("premium", "Premium access and support"),
    ("autotrade", "Enable or disable automatic trading"),
    ("autorisk", "View or set your Auto Trade risk percentage"),
    ("execution", "Set Auto or Signal-only execution (Admin)"),
    ("support", "Contact support"), ("admin", "Main Admin controls"),
    ("grant", "Grant Premium (Admin)"), ("enabletrading", "Enable live orders (Admin)"),
    ("disabletrading", "Emergency stop (Admin)"), ("pause", "Pause scans (Admin)"), ("resume", "Resume scans (Admin)"),
    ("cancel", "Cancel the current setup"),
]


def user_name(update: Update) -> str:
    return update.effective_user.first_name or "Trader"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    await db.upsert_user(user.id, user.username, user.first_name or "")
    welcome = ("<b>━━━━━━━━━━━━━━━━━━</b>\n🟣 <b>HAMZZYFX</b> · <i>MT5 Live Signals</i>\n"
        f"<b>Welcome, {user_name(update)}.</b>\n━━━━━━━━━━━━━━━━━━\n"
        "📊 Market analysis · 🎯 Signal review · 🛡 Risk controls\n"
        "Connect your broker with /addaccount and check it with /account.\n\n"
        "🔐 Never send your MT5 password in a group.\n"
        "<i>Trading can lose money. A score is not a promise of profit.</i>")
    await update.effective_message.reply_text(welcome, parse_mode="HTML")


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("This command is for the Admin only.")
        return
    if not is_main_admin(update.effective_user.id):
        await update.effective_message.reply_text("Sub-admin access is limited to bot status and pause/resume/trading switches.")
        return
    settings = await db.get_settings()
    overview = await admin.get_overview()
    linked = await db.list_user_broker_accounts(update.effective_user.id)
    account_line = "MT5 slots: " + (", ".join(f"{row['mode']} …{str(row['login'])[-4:]} ({row['server']})" for row in linked) if linked else "none · /addaccount DEMO|PROP|REAL")
    await update.effective_message.reply_text(
        "👑 MAIN ADMIN PANEL\n"
        f"Users: {overview['users']} · Signals: {overview['signals']} · Live/Prop records: {overview['real_trades']} · Pending payments: {overview['pending_payments']}\n"
        f"Live trading: {'ENABLED' if settings.get('live_trading_enabled') else 'OFF'} · Auto trade: {'ON' if settings.get('auto_trade_enabled') else 'OFF'}\n"
        f"Scanner: {'PAUSED' if await db.get_setting('bot_paused', False) else 'RUNNING'}\n"
        f"{account_line}\n\n"
        "Admin commands:\n/grant <Telegram ID> [days] — grant Premium\n/enabletrading — enable live orders\n/disabletrading — emergency stop\n/autotrade enable DEMO|PROP|REAL — allow auto mode\n/execution auto|signal — choose auto scanning or manual-only\n/proprule list or /proprule set|json ... — edit Prop templates\n/newsfilter on|off — Admin news gate\n/pause and /resume — scanner control\n/status — bot and account status"
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await db.set_setting(f"teacher_active:{update.effective_user.id}", False)
    lines = [f"/{name} — {description}" for name, description in COMMANDS]
    if is_main_admin(update.effective_user.id):
        lines.extend(["/admin — Main Admin controls", "/execution auto|signal — execution policy", "/proprule list|set|json — edit Prop templates", "/newsfilter on|off — Admin news gate", "/grant — grant Premium", "/enabletrading — allow live execution", "/disabletrading — emergency stop", "/pause or /resume — scanner control"])
    await update.effective_message.reply_text("HAMZZYFX COMMANDS\n" + "\n".join(lines) + "\n\nTrades can lose money. Use Demo first.")


def format_signal(signal: dict) -> str:
    details = signal.get("details", {})
    ai = details.get("ai", {})
    reasons = details.get("reasons", [])
    direction = signal["side"]
    symbol = "🟢" if direction == "BUY" else "🔴" if direction == "SELL" else "⚪"
    parts = [
        f"{symbol} {direction} · {signal['pair']} · {signal['timeframe']}",
        f"Final Score {signal['score']}/100 · CORE {signal['core_score']}/80 · AI {ai.get('status', 'OFF (80% Score)')} +{signal.get('ai_score', 0)}/20",
        f"Entry {signal['entry']:.5f}" if signal.get("entry") is not None else "Entry —",
        f"SL {signal['stop_loss']:.5f} · TP {signal['take_profit']:.5f} · R:R {signal.get('risk_reward') or '—'}" if signal.get("stop_loss") is not None else "SL/TP —",
        f"Reason: {'; '.join(reasons[:4])}" if reasons else details.get("wait_reason", "No confirmed setup."),
    ]
    if details.get("pin_hitted"):
        parts.append("📌 PIN HITTED · rejection confirmed")
    if details.get("news_warning"):
        parts.append(f"⚠️ {details['news_warning']} · {details.get('news_event', {}).get('title', '')}")
    return "\n".join(parts)


def trade_keyboard(signal_id: int, side: str) -> InlineKeyboardMarkup | None:
    if side not in {"BUY", "SELL"}:
        return None
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🎮 Demo trade", callback_data=f"trade:{signal_id}:DEMO"),
        InlineKeyboardButton("🏦 Prop trade", callback_data=f"trade:{signal_id}:PROP"),
        InlineKeyboardButton("💰 Real trade", callback_data=f"trade:{signal_id}:REAL"),
    ]])


async def send_analysis(update: Update, pair: str) -> dict | None:
    settings = await db.get_settings()
    if not settings["features"].get("analysis", True):
        await update.effective_message.reply_text("The Analyzing Engine is switched off by Admin.")
        return None
    premium = is_admin(update.effective_user.id) or await subscriptions.premium_active(update.effective_user.id)
    if not premium and pair not in settings["pairs"][:int(settings["free_pairs_limit"])]:
        await update.effective_message.reply_text("Free plan pair limit reached. Use /premium to see plans.")
        return None
    try:
        ai_allowed = bool(settings["ai_for_premium"] if premium else settings["ai_for_free"])
        prefs = await db.get_user_preferences(update.effective_user.id, settings["pairs"])
        user = await db.get_user(update.effective_user.id) or {}
        mode = str(user.get("preferred_mode", "DEMO")).upper()
        async with mt5_engine.account_session(update.effective_user.id, mode):
            signal = await signals.analyze_pair(
                pair, include_ai=ai_allowed, selected_strategies=prefs.get("strategies"), account_mode=mode, account_user_id=update.effective_user.id,
                timezone_name=await db.get_user_timezone(update.effective_user.id),
            )
        if not ai_allowed:
            signal["score"] = signal["core_score"]
    except (RuntimeError, ValueError) as exc:
        await update.effective_message.reply_text(f"MT5 analysis unavailable: {exc}")
        return None
    text = format_signal(signal)
    keyboard = trade_keyboard(signal["id"], signal["side"]) if settings.get("execution_mode", "AUTO") == "AUTO" else None
    await update.effective_message.reply_text(text, reply_markup=keyboard)
    if signal["details"].get("pin_hitted"):
        for admin_id in ADMIN_IDS:
            if admin_id != update.effective_user.id:
                try:
                    await context_send(update.get_bot(), admin_id, f"📌 PIN HITTED · {pair} · {signal['side']}")
                except Exception:
                    pass
    return signal


async def context_send(bot, chat_id: int, text: str) -> None:
    await bot.send_message(chat_id, text)


async def signal_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    args = context.args
    pair = args[0].upper() if args else (await db.get_user(update.effective_user.id) or {}).get("preferred_pair", settings["pairs"][0])
    await send_analysis(update, pair)


async def strategy_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show or save this user's analysis strategy selection."""
    settings = await db.get_settings()
    prefs = await db.get_user_preferences(update.effective_user.id, settings["pairs"])
    available = [name for name in settings.get("premium_strategies", []) if name in {
        "ict", "trend", "mamba", "price_action", "scalping", "intraday", "swing",
        "gold", "btc", "range", "breakout",
    }]
    if not context.args or context.args[0].lower() in {"list", "show"}:
        current = [name for name in prefs["strategies"] if name != "ftmo_safe"]
        await update.effective_message.reply_text(
            "Available strategies: " + ", ".join(available) +
            "\nYour enabled strategies: " + (", ".join(current) or "none") +
            "\nSet them with /strategy ict trend or /strategy scalping. Multiple enabled strategies must agree."
        )
        return
    selected = list(dict.fromkeys(arg.lower() for arg in context.args))
    unknown = set(selected) - set(available)
    if unknown or not selected:
        await update.effective_message.reply_text("Unknown or disabled strategy: " + ", ".join(sorted(unknown)) + ". Use /strategy to see enabled choices.")
        return
    if "scalping" in selected and "5m" not in settings["timeframes"]:
        await update.effective_message.reply_text("Scalping needs the 5m timeframe enabled by Admin first.")
        return
    if "swing" in selected and "4h" not in settings["timeframes"]:
        await update.effective_message.reply_text("Swing needs the 4h timeframe enabled by Admin first.")
        return
    styles = set(selected) & {"scalping", "intraday", "swing"}
    if len(styles) > 1:
        await update.effective_message.reply_text("Choose one entry style at a time: scalping (5m), intraday (15m), or swing (4h). You can combine it with confirmation strategies such as ICT and Trend.")
        return
    prefs["strategies"] = selected + ["ftmo_safe"]
    await db.save_user_preferences(update.effective_user.id, prefs)
    await update.effective_message.reply_text("Analysis strategies saved: " + ", ".join(selected) + ". Conflicting strategy directions produce WAIT.")


async def backtest_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Run a historical candle replay; never sends broker orders."""
    user_id = update.effective_user.id
    settings = await db.get_settings()
    user = await db.get_user(user_id) or {}
    pair = context.args[0].upper() if context.args else str(user.get("preferred_pair") or settings["pairs"][0]).upper()
    prefs = await db.get_user_preferences(user_id, settings["pairs"])
    selected = set(prefs.get("strategies", []))
    default_tf = "5m" if "scalping" in selected else "4h" if "swing" in selected else "15m"
    timeframe = context.args[1].lower() if len(context.args) > 1 else default_tf
    expected_tf = "5m" if "scalping" in selected else "4h" if "swing" in selected else "15m" if "intraday" in selected else None
    if expected_tf and timeframe != expected_tf:
        await update.effective_message.reply_text(f"Your selected entry strategy uses {expected_tf}. Backtest that timeframe to match live signal analysis.")
        return
    try:
        bars = int(context.args[2]) if len(context.args) > 2 else 500
        await update.effective_message.reply_text(f"Replaying {pair} {timeframe} history. This does not place trades…")
        async with mt5_engine.account_session(user_id, str(user.get("preferred_mode", "DEMO")).upper()):
            result = await backtest_engine.run_backtest(pair, timeframe, bars, settings, selected_strategies=prefs.get("strategies"))
        stats = result["realistic"]
        win_rate = "—" if stats["win_rate"] is None else f"{stats['win_rate']}%"
        profit_factor = stats["profit_factor"] if stats["profit_factor"] is not None else "—"
        strategy_names = result["strategies"]
        if isinstance(strategy_names, dict):
            strategy_names = [name for name, enabled in strategy_names.items() if enabled]
        await update.effective_message.reply_text(
            f"Historical replay · {result['symbol']} · {timeframe} · {result['bars_loaded']} candles\n"
            f"Strategies: {', '.join(name for name in strategy_names if name != 'ftmo_safe') or 'none'}\n"
            f"Realistic trades {stats['trade_count']} · Win rate {win_rate} · Profit factor {profit_factor}\n"
            f"Net result {stats['profit_r']}R · Max drawdown {stats['max_drawdown_r']}R\n"
            f"Spread: {result['spread_mode']} · estimated spread trades {result['estimated_spread_trades']}\n\n"
            "Estimate only: costs, broker fills, and historical conditions may differ. Past results do not predict future results."
        )
    except (ValueError, RuntimeError, PermissionError) as exc:
        await update.effective_message.reply_text(f"Backtest unavailable: {safe_error(exc)}\nUsage: /backtest XAUUSD 15m 500")


def signal_flow_keyboard(flow: dict) -> InlineKeyboardMarkup:
    rows = []
    if flow["stage"] == "accounts":
        selected = set(flow.get("selected_modes", ["DEMO"]))
        rows += [[InlineKeyboardButton(("✅ " if mode in selected else "⬜ ") + label, callback_data=f"flow:toggle:{mode}") for mode, label in (("DEMO", "DEMO"), ("PROP", "PROP FIRM"), ("REAL", "REAL"))]]
        rows += [[InlineKeyboardButton("Continue with selected mode", callback_data="flow:continue")]]
    elif flow["stage"] == "news":
        if flow.get("news", {}).get("mode") == "PROP":
            rows += [[InlineKeyboardButton("Cancel · Firm news rule applies", callback_data="flow:news_no")]]
        else:
            rows += [[InlineKeyboardButton("Yes, run this signal", callback_data="flow:news_yes"), InlineKeyboardButton("No", callback_data="flow:news_no")]]
    elif flow["stage"] == "real_unlock":
        rows += [[InlineKeyboardButton("Unlock and Continue Trading", callback_data="flow:unlock"), InlineKeyboardButton("Keep Locked Until Tomorrow", callback_data="flow:keep_locked")]]
    elif flow["stage"] == "real_unlock_confirm":
        rows += [[InlineKeyboardButton("Yes, unlock REAL today", callback_data="flow:unlock_yes"), InlineKeyboardButton("No", callback_data="flow:unlock_no")]]
    elif flow["stage"] == "review":
        eligible = False
        for mode in flow.get("selected_modes", []):
            item = flow.get("account_settings", {}).get(mode, {})
            if not item.get("blocked"):
                eligible = True
                rows.append([InlineKeyboardButton(f"Edit {mode} settings", callback_data=f"flow:edit:{mode}")])
        if eligible:
            rows += [[InlineKeyboardButton("Continue to Final Confirmation", callback_data="flow:ready")]]
    elif flow["stage"] == "confirm":
        rows += [[InlineKeyboardButton("Yes — Place Selected Trades", callback_data="flow:confirm_yes"), InlineKeyboardButton("No", callback_data="flow:confirm_no")]]
    elif flow["stage"] == "daily_limit":
        rows += [[InlineKeyboardButton("✅ Continue today", callback_data="flow:daily_continue"), InlineKeyboardButton("⏸️ Stop", callback_data="flow:daily_stop")]]
    elif flow["stage"] == "edit":
        mode = flow["edit_mode"]
        rows += [[InlineKeyboardButton(name, callback_data=f"flow:field:{mode}:{field}") for name, field in (("Risk %", "risk"), ("Lot Size", "lot"))]]
        rows += [[InlineKeyboardButton(name, callback_data=f"flow:field:{mode}:{field}") for name, field in (("SL", "sl"), ("TP", "tp"))]]
    rows += [[InlineKeyboardButton("Back", callback_data="flow:back"), InlineKeyboardButton("Cancel Signal", callback_data="flow:cancel")]]
    return InlineKeyboardMarkup(rows)


def signal_review_text(flow: dict) -> str:
    lines = [f"Review signal: {flow['side']} {flow['pair']} · Entry {flow['entry']}"]
    for mode in flow.get("selected_modes", []):
        item = flow.get("account_settings", {}).get(mode, {})
        lines.append(f"\n{mode} · Risk {item.get('risk_pct', 0):.2f}% · Lot {item.get('lot', 0)} · SL {item.get('stop_loss', flow['stop_loss'])} · TP {item.get('take_profit', flow['take_profit'])}")
        if item.get("warning"):
            lines.append(f"⚠️ {item['warning']}")
        if item.get("blocked"):
            lines.append(f"⛔ Not eligible: {item['blocked']}")
    if flow.get("blocked"):
        lines.append("\n" + "\n".join("⛔ " + x for x in flow["blocked"]))
    lines.append("\nEach edit applies to this signal only. Confirm Yes places orders only on eligible selected accounts.")
    return "".join(lines)


def signal_confirmation_text(flow: dict) -> str:
    labels = {"DEMO": "DEMO", "PROP": "PROP FIRM", "REAL": "REAL"}
    accounts = [f"{labels[mode]} (Risk {flow['account_settings'][mode]['risk_pct']:.2f}%, Lot {flow['account_settings'][mode]['lot']})" for mode in flow.get("selected_modes", []) if not flow["account_settings"][mode].get("blocked")]
    if not accounts:
        return signal_review_text(flow) + "\n\nNo selected account is currently eligible."
    run = " and ".join(accounts)
    return f"Run {flow['side']} {flow['pair']} on {run}?\n\nEntry {flow['entry']} · Review the Risk, Lot, SL, and TP for every account before selecting Yes. No places nothing."


async def complete_manual_flow(user_id: int, flow: dict) -> str:
    lock = _manual_execution_locks.setdefault(int(user_id), asyncio.Lock())
    async with lock:
        current = await manual_signal_flow.get_flow(user_id)
        if not current or current.get("stage") not in {"confirm", "daily_limit"}:
            return "This review was already submitted or expired. Check /positions and MT5 before trying again."
        current["stage"] = "executing"
        await manual_signal_flow.save_flow(user_id, current)
        await manual_signal_flow.clear_flow(user_id)
        settings = await db.get_settings()
        mode = current["selected_modes"][0]
        async with mt5_engine.account_session(user_id, mode):
            results = await manual_signal_flow.execute_flow(user_id, current, settings)
        lines = [f"Signal result: {current['side']} {current['pair']} · Entry {current['entry']}"]
        lines.extend(f"✅ {r['mode']} placed · Lot {r['lot']} · Ticket {r['ticket']}" if r["ok"] else f"⛔ {r['mode']} not placed: {r['reason']}" for r in results)
        return "\n".join(lines)


async def begin_signal_flow(update: Update, text: str, selected_mode: str | None = None) -> None:
    user_id = update.effective_user.id
    settings = await db.get_settings()
    try:
        signal = manual_signal_flow.parse_signal(text)
        if signal["pair"] not in settings["pairs"]:
            raise ValueError("That pair is not on the Admin MT5 watchlist.")
        user = await db.get_user(user_id) or {}
        preferred = str(user.get("preferred_mode", "DEMO")).upper()
        selected = selected_mode or (preferred if preferred in {"DEMO", "PROP", "REAL"} else "DEMO")
        flow = {**signal, "stage": "accounts", "selected_modes": [selected], "account_settings": {}, "news_approved": False, "real_daily_unlock_pending": False}
        await manual_signal_flow.save_flow(user_id, flow)
        await update.effective_message.reply_text(f"Signal received: {flow['side']} {flow['pair']} · Entry {flow['entry']} · SL {flow['stop_loss']} · TP {flow['take_profit']}\n\nChoose exactly one account mode. Selected: {selected}.", reply_markup=signal_flow_keyboard(flow))
    except (RuntimeError, ValueError) as exc:
        await update.effective_message.reply_text(f"Signal not started: {exc}\nUse: BUY XAUUSD 2650 SL 2640 TP 2670")


async def execute_signal_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await begin_signal_flow(update, " ".join(context.args))


async def copytrade_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = " ".join(context.args).strip()
    if not text:
        await update.effective_message.reply_text("📋 <b>COPY TRADE REVIEW</b>\n━━━━━━━━━━━━━━━━━━\nSend a signal in this format:\n<code>BUY XAUUSD @ 2650 SL 2640 TP 2670</code>\nThe bot will ask for account, risk and confirmation before placing anything.", parse_mode="HTML")
        return
    await begin_signal_flow(update, text)


async def addaccount_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    mode = context.args[0].upper() if context.args else ""
    if mode not in {"DEMO", "PROP", "REAL"}:
        await update.effective_message.reply_text("Choose the account slot first:\n/addaccount DEMO\n/addaccount PROP\n/addaccount REAL\nEach slot must use the matching MT5 login type.")
        return
    if update.effective_chat.type != "private":
        await update.effective_message.reply_text("For your account security, start /addaccount in a private chat with this bot.")
        return
    if not is_admin(user_id) and not await subscriptions.premium_active(user_id):
        await update.effective_message.reply_text("MT5 account connection requires an active Premium grant. Use /premium to contact the Admin.")
        return
    workspace = await db.get_workspace(user_id)
    if not workspace or workspace.get("status") != "active":
        if is_admin(user_id):
            await db.activate_workspace(user_id)
        else:
            await update.effective_message.reply_text("Your account access is not active yet. Ask the Main Admin to activate Premium, then try again.")
            return
    context.user_data["mt5_setup"] = {"step": "login", "mode": mode}
    await update.effective_message.reply_text(f"Connect MT5 {mode} account (1/4)\nSend your numeric MT5 login. Send /cancel at any time. Use this only in a private chat; the password message will be deleted after receipt when Telegram permits it.")


async def cancel_account_setup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("mt5_setup", None)
    await update.effective_message.reply_text("MT5 setup cancelled. Any unsaved details were cleared.")


async def account_setup_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = context.user_data.get("mt5_setup")
    message = update.effective_message
    if not state or not message or not message.text:
        return
    value = message.text.strip()
    step = state.get("step")
    if step == "login":
        if not value.isdigit():
            await message.reply_text("Login must contain digits only. Send the MT5 login or /cancel.")
            raise ApplicationHandlerStop
        state["login"] = value
        state["step"] = "password"
        await message.reply_text("Connect MT5 (2/4)\nSend the MT5 trading password as a private message.")
    elif step == "password":
        try:
            await message.delete()
        except Exception:
            pass
        if not value:
            await message.reply_text("Password cannot be empty. Send it again privately or /cancel.")
            raise ApplicationHandlerStop
        state["password"] = value
        state["step"] = "server"
        await message.reply_text("Connect MT5 (3/4)\nSend the exact broker server name shown in MT5 (for example BrokerName-Demo).")
    elif step == "server":
        if len(value) < 2 or len(value) > 120:
            await message.reply_text("That server name looks invalid. Send the exact MT5 server name.")
            raise ApplicationHandlerStop
        state["server"] = value
        state["step"] = "metaapi_id"
        await message.reply_text("Connect MT5 (4/4)\nIf you already have a MetaApi account ID, send it. Otherwise send `create` and the bot will create and deploy a MetaApi account using the configured token. Provisioning may take a few minutes.", parse_mode="Markdown")
    elif step == "metaapi_id":
        if value.lower() == "create":
            account_id = ""
        elif len(value) >= 8 and len(value) <= 100 and all(ch.isalnum() or ch in "-_" for ch in value):
            account_id = value
        else:
            await message.reply_text("Send a valid MetaApi account ID, or send `create` to provision one.", parse_mode="Markdown")
            raise ApplicationHandlerStop
        credentials = {k: state[k] for k in ("login", "password", "server")}
        credentials["mode"] = state["mode"]
        credentials["metaapi_account_id"] = account_id
        context.user_data.pop("mt5_setup", None)
        status = await message.reply_text("Connecting to MetaApi and verifying your MT5 account. Please wait…")
        try:
            from trader import connect_account
            try:
                info = await asyncio.wait_for(connect_account(credentials), timeout=180)
            except asyncio.TimeoutError as exc:
                raise RuntimeError("MetaApi did not finish connecting within 3 minutes. Check the account deployment in MetaApi and retry /addaccount.") from exc
            await db.save_user_broker_account(update.effective_user.id, credentials, info, state["mode"])
            await db.activate_workspace(update.effective_user.id)
            await db.audit(update.effective_user.id, "telegram_mt5_account_connected", {"login_last4": credentials["login"][-4:], "server": credentials["server"][:80]})
            await status.edit_text(f"✅ MT5 {state['mode']} account connected and type verified\nLogin: …{str(info.get('login', credentials['login']))[-4:]}\nServer: {info.get('server', credentials['server'])}\nBalance: {float(info.get('balance', 0)):.2f} {info.get('currency', '')}\nEquity: {float(info.get('equity', 0)):.2f} {info.get('currency', '')}\nMetaApi account ID: {credentials['metaapi_account_id']}\nUse /account {state['mode']} to check it.")
        except Exception as exc:
            context.user_data.pop("mt5_setup", None)
            await status.edit_text("❌ MT5 connection failed. No account was saved.\n" + safe_error(exc) + "\nCheck METAAPI_TOKEN, your MT5 login/password, exact server name and MetaApi account setup; then run /addaccount again.")
    raise ApplicationHandlerStop


async def account_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    mode_args = [arg.upper() for arg in context.args]
    if mode_args and mode_args[0] == "REMOVE":
        mode = mode_args[1] if len(mode_args) > 1 else None
        if mode and mode not in {"DEMO", "PROP", "REAL"}:
            await update.effective_message.reply_text("Use /account remove DEMO, PROP, or REAL.")
            return
        open_live = [trade for trade in await db.open_trades(user_id, mode) if not mode or trade["mode"] == mode]
        if open_live:
            await update.effective_message.reply_text("Close or reconcile your open live trades before removing this account.")
            return
        removed = await db.delete_user_broker_account(user_id, mode)
        await update.effective_message.reply_text((f"MT5 {mode} account removed." if mode else "All connected MT5 mode accounts removed.") if removed else "No matching MT5 account is saved.")
        return
    if not mode_args:
        accounts = await db.list_user_broker_accounts(user_id)
        if not accounts:
            await update.effective_message.reply_text("No mode-specific MT5 accounts are connected. Add one with /addaccount DEMO, /addaccount PROP, or /addaccount REAL. Legacy account records must be reconnected to a named mode before trading.")
            return
        await update.effective_message.reply_text("MT5 account slots:\n" + "\n".join(f"{row['mode']} · {row['trade_mode'] or 'type unknown'} · …{str(row['login'])[-4:]} · {row['server']} · {row['balance']:.2f} {row['currency']}" for row in accounts) + "\nRemove with /account remove MODE.")
        return
    mode = mode_args[0]
    if mode not in {"DEMO", "PROP", "REAL"}:
        await update.effective_message.reply_text("Use /account, /account DEMO, /account PROP, or /account REAL.")
        return
    try:
        async with mt5_engine.account_session(user_id, mode):
            info = await mt5_engine.get_account_info()
        await db.update_user_broker_snapshot(user_id, info, mode)
        await update.effective_message.reply_text(f"✅ MT5 {mode} connected · {info.get('trade_mode_name', 'UNKNOWN')} · {info['server']} · login …{str(info['login'])[-4:]}\nBalance {info['balance']:.2f} {info['currency']} · equity {info['equity']:.2f} {info['currency']}\nRemove with /account remove {mode} after closing positions on that login.")
    except Exception as exc:
        await update.effective_message.reply_text("MT5 is not connected: " + safe_error(exc) + "\nUse /addaccount to connect or reconnect.")


async def signal_flow_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    uid = query.from_user.id
    flow = await manual_signal_flow.get_flow(uid)
    if not flow:
        await query.edit_message_text("This signal flow expired. Send the signal again to start over.")
        return
    data = query.data.split(":")
    action = data[1]
    try:
        if action == "cancel":
            await manual_signal_flow.clear_flow(uid)
            await query.edit_message_text("Signal Cancelled. No trade was placed.")
            return
        if action == "back":
            stage = flow["stage"]
            if stage == "accounts":
                await query.edit_message_text("You are at account selection. Choose an account or cancel this signal.", reply_markup=signal_flow_keyboard(flow))
                return
            if stage == "edit":
                flow["stage"] = "review"
            elif stage == "input":
                flow["stage"] = "edit"
            elif stage == "confirm":
                flow["stage"] = "review"
            elif stage == "real_unlock_confirm":
                flow["stage"] = "real_unlock"
            elif stage == "review":
                flow["stage"] = "accounts"
            elif stage in {"news", "real_unlock"}:
                flow["stage"] = "accounts"
            await manual_signal_flow.save_flow(uid, flow)
            text = signal_review_text(flow) if flow["stage"] == "review" else "Which account(s) do you want to run this signal on? Default is DEMO only."
            await query.edit_message_text(text, reply_markup=signal_flow_keyboard(flow))
            return
        if action == "toggle":
            mode = data[2]
            selected = flow.setdefault("selected_modes", ["DEMO"])
            # A manual signal is sent to exactly one mode to prevent duplicate orders.
            selected[:] = [mode]
            await manual_signal_flow.save_flow(uid, flow)
            await query.edit_message_text(f"Selected {mode}. Choose exactly one account mode for this signal, then continue.", reply_markup=signal_flow_keyboard(flow))
            return
        if action == "all":
            flow["selected_modes"] = ["DEMO"]
            await manual_signal_flow.save_flow(uid, flow)
            await query.edit_message_text("Choose one account mode for this signal. Default is DEMO.", reply_markup=signal_flow_keyboard(flow))
            return
        if action == "continue":
            if not flow.get("selected_modes"):
                flow["selected_modes"] = ["DEMO"]
            settings = await db.get_settings()
            mode = flow.get("selected_modes", ["DEMO"])[0]
            async with mt5_engine.account_session(uid, mode):
                flow = await manual_signal_flow.prepare_flow(uid, flow, settings)
            await manual_signal_flow.save_flow(uid, flow)
            if flow["stage"] == "news":
                news = flow["news"]
                if news.get("source") == "calendar-status":
                    prompt = ("⛔ Prop rules require news protection, but the calendar is stale/unavailable. This Prop signal cannot proceed; retry after the calendar refreshes." if mode == "PROP" else "⚠️ Economic calendar is stale/unavailable. News Filter is ON, so the signal is paused. Do you want to review and explicitly override? Yes / No")
                else:
                    when = f"in {news['minutes']} mins" if news["minutes"] >= 0 else f"{abs(news['minutes'])} mins ago"
                    prompt = (f"⛔ Prop rule blocks trading near {news['title']} ({when}). Cancel and wait until outside the firm window." if mode == "PROP" else f"⚠️ News is near {when}: {news['title']}. Do you still want to run this signal? Yes / No")
                await query.edit_message_text(prompt, reply_markup=signal_flow_keyboard(flow))
            elif flow.get("real_daily_unlock_pending"):
                flow["stage"] = "real_unlock"
                await manual_signal_flow.save_flow(uid, flow)
                await query.edit_message_text("Trading Locked - Real Account Protection. Daily Loss Limit Reached. Unlock REAL for today or keep it locked until tomorrow?", reply_markup=signal_flow_keyboard(flow))
            else:
                await query.edit_message_text(signal_review_text(flow), reply_markup=signal_flow_keyboard(flow))
            return
        if action == "news_yes":
            if flow.get("news", {}).get("mode") == "PROP":
                raise PermissionError("Prop firm news restrictions cannot be overridden from the bot.")
            flow["news_approved"] = True
            flow["stage"] = "real_unlock" if flow.get("real_daily_unlock_pending") else "review"
            await manual_signal_flow.save_flow(uid, flow)
            if flow["stage"] == "real_unlock":
                await query.edit_message_text("Trading Locked - Real Account Protection. Daily Loss Limit Reached. Unlock REAL for today or keep it locked until tomorrow?", reply_markup=signal_flow_keyboard(flow))
            else:
                await query.edit_message_text(signal_review_text(flow), reply_markup=signal_flow_keyboard(flow))
            return
        if action == "news_no":
            await manual_signal_flow.clear_flow(uid)
            await query.edit_message_text("Signal Cancelled. No trade was placed.")
            return
        if action == "unlock":
            flow["stage"] = "real_unlock_confirm"
            await manual_signal_flow.save_flow(uid, flow)
            await query.edit_message_text("Are you sure you want to continue trading on REAL after reaching Daily Loss Limit? Yes / No", reply_markup=signal_flow_keyboard(flow))
            return
        if action in {"keep_locked", "unlock_no"}:
            item = flow.get("account_settings", {}).get("REAL", {})
            item["blocked"] = "Real daily-loss protection remains locked until tomorrow."
            flow["stage"] = "review"
            await manual_signal_flow.save_flow(uid, flow)
            await query.edit_message_text(signal_review_text(flow), reply_markup=signal_flow_keyboard(flow))
            return
        if action == "unlock_yes":
            day = datetime.now(ZoneInfo(TIMEZONE)).date().isoformat()
            await db.set_setting(f"real_daily_unlock:{uid}:{day}", True)
            item = flow.get("account_settings", {}).get("REAL", {})
            if item.get("blocked") == "REAL_DAILY_UNLOCK_REQUIRED":
                item["blocked"] = ""
                item["warning"] = "Daily loss cap was passed. You confirmed REAL trading unlock for today."
            flow["stage"] = "review"
            await manual_signal_flow.save_flow(uid, flow)
            await query.edit_message_text(signal_review_text(flow), reply_markup=signal_flow_keyboard(flow))
            return
        if action == "edit":
            mode = data[2]
            flow["edit_mode"] = mode
            flow["stage"] = "edit"
            item = flow["account_settings"][mode]
            text = f"Edit {mode} for this signal only.\nRisk {item['risk_pct']:.2f}% · Lot {item['lot']} · SL {item['stop_loss']} · TP {item['take_profit']}\nChoose one value to edit."
            await manual_signal_flow.save_flow(uid, flow)
            await query.edit_message_text(text, reply_markup=signal_flow_keyboard(flow))
            return
        if action == "field":
            mode, field = data[2], data[3]
            flow.update({"stage": "input", "edit_mode": mode, "edit_field": field})
            labels = {"risk": "Risk percent", "lot": "Lot size", "sl": "Stop Loss price", "tp": "Take Profit price"}
            await manual_signal_flow.save_flow(uid, flow)
            await query.edit_message_text(f"Send the new {labels[field]} for {mode}. This change is temporary for this signal. Use Back or Cancel anytime.", reply_markup=signal_flow_keyboard(flow))
            return
        if action == "ready":
            flow["stage"] = "confirm"
            await manual_signal_flow.save_flow(uid, flow)
            await query.edit_message_text(signal_confirmation_text(flow), reply_markup=signal_flow_keyboard(flow))
            return
        if action == "confirm_no":
            await manual_signal_flow.clear_flow(uid)
            await query.edit_message_text("Signal Cancelled. No trade was placed.")
            return
        if action == "confirm_yes":
            if flow.get("stage") != "confirm":
                raise ValueError("Review the accounts and settings before final confirmation.")
            limit = await risk_manager.daily_trade_limit_state(uid)
            if limit["needs_confirmation"]:
                flow["stage"] = "daily_limit"
                flow["daily_limit_day_key"] = limit["day_key"]
                await manual_signal_flow.save_flow(uid, flow)
                await query.edit_message_text("⚠️ You don reach 2 trades today. Continue or Stop? Continuing applies only until the next 21:00 UTC reset; prop and account loss guards still apply.", reply_markup=signal_flow_keyboard(flow))
                return
            await query.edit_message_text(await complete_manual_flow(uid, flow))
            return
        if action == "daily_continue":
            day_key = flow.get("daily_limit_day_key", "")
            if day_key != risk_manager.user_trade_day_key():
                raise ValueError("This daily trade prompt expired. Review the signal again.")
            await db.set_setting(f"user_trade_limit_override:{uid}:{day_key}", True)
            await db.audit(uid, "daily_trade_limit_continued", {"day_key": day_key, "source": "signal_flow"})
            await query.edit_message_text(await complete_manual_flow(uid, flow))
            return
        if action == "daily_stop":
            day_key = flow.get("daily_limit_day_key", risk_manager.user_trade_day_key())
            await db.set_setting(f"user_auto_trade_paused:{uid}:{day_key}", True)
            await db.set_setting(f"user_auto_trade:{uid}", False)
            await db.audit(uid, "daily_trade_limit_stopped_auto_trade", {"day_key": day_key, "source": "signal_flow"})
            await manual_signal_flow.clear_flow(uid)
            await query.edit_message_text("Auto Trade is paused until the next daily reset at 21:00 UTC. Signal cancelled; no order was placed.")
            return
    except (RuntimeError, ValueError, PermissionError, KeyError) as exc:
        flow["stage"] = "review"
        await manual_signal_flow.save_flow(uid, flow)
        await query.edit_message_text(f"Cannot continue: {exc}\nNo unconfirmed order was placed.", reply_markup=signal_flow_keyboard(flow))


async def signal_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    text = update.effective_message.text.strip()
    if context.user_data.pop("awaiting_premium_grant", False):
        if not is_main_admin(uid):
            await update.effective_message.reply_text("Only the Main Admin can grant Premium.")
            return
        try:
            user_id, days = await _parse_grant_target(text)
            expiry = await subscriptions.grant_premium(user_id, days, uid)
            await update.effective_message.reply_text(f"✅ Premium granted to Telegram ID {user_id} for {days} days. Expires: {expiry[:10]} UTC.", )
        except (ValueError, RuntimeError) as exc:
            await update.effective_message.reply_text(f"Premium grant failed: {safe_error(exc)}")
        return
    flow = await manual_signal_flow.get_flow(uid)
    command = text.upper().lstrip("/").split()[0] if text else ""
    if command == "CANCEL" and flow:
        await manual_signal_flow.clear_flow(uid)
        await update.effective_message.reply_text("Signal Cancelled. No trade was placed. Return to the main menu with /menu.")
        return
    if command == "BACK" and flow:
        stage = flow.get("stage")
        flow["stage"] = {"edit": "review", "input": "edit", "confirm": "review", "real_unlock_confirm": "real_unlock"}.get(stage, "accounts")
        await manual_signal_flow.save_flow(uid, flow)
        text = signal_review_text(flow) if flow["stage"] == "review" else "Back to account selection. Choose one or more accounts or cancel this signal."
        await update.effective_message.reply_text(text, reply_markup=signal_flow_keyboard(flow))
        return
    if flow and command in {"YES", "NO"}:
        yes = command == "YES"
        stage = flow.get("stage")
        if stage == "news":
            if not yes:
                await manual_signal_flow.clear_flow(uid)
                await update.effective_message.reply_text("Signal Cancelled. No trade was placed.")
                return
            flow["news_approved"] = True
            flow["stage"] = "real_unlock" if flow.get("real_daily_unlock_pending") else "review"
            await manual_signal_flow.save_flow(uid, flow)
            prompt = "Trading Locked - Real Account Protection. Daily Loss Limit Reached. Unlock REAL for today or keep it locked until tomorrow?" if flow["stage"] == "real_unlock" else signal_review_text(flow)
            await update.effective_message.reply_text(prompt, reply_markup=signal_flow_keyboard(flow))
            return
        if stage == "real_unlock":
            if yes:
                flow["stage"] = "real_unlock_confirm"
                await manual_signal_flow.save_flow(uid, flow)
                await update.effective_message.reply_text("Are you sure you want to continue trading on REAL after reaching Daily Loss Limit? Yes / No", reply_markup=signal_flow_keyboard(flow))
            else:
                flow["account_settings"].get("REAL", {})["blocked"] = "Real daily-loss protection remains locked until tomorrow."
                flow["stage"] = "review"
                await manual_signal_flow.save_flow(uid, flow)
                await update.effective_message.reply_text(signal_review_text(flow), reply_markup=signal_flow_keyboard(flow))
            return
        if stage == "real_unlock_confirm":
            item = flow["account_settings"].get("REAL", {})
            if yes:
                day = datetime.now(ZoneInfo(TIMEZONE)).date().isoformat()
                await db.set_setting(f"real_daily_unlock:{uid}:{day}", True)
                if item.get("blocked") == "REAL_DAILY_UNLOCK_REQUIRED":
                    item["blocked"] = ""
                    item["warning"] = "Daily loss cap was passed. You confirmed REAL trading unlock for today."
            else:
                item["blocked"] = "Real daily-loss protection remains locked until tomorrow."
            flow["stage"] = "review"
            await manual_signal_flow.save_flow(uid, flow)
            await update.effective_message.reply_text(signal_review_text(flow), reply_markup=signal_flow_keyboard(flow))
            return
        if stage == "confirm":
            if yes:
                await update.effective_message.reply_text(await complete_manual_flow(uid, flow))
            else:
                await manual_signal_flow.clear_flow(uid)
                await update.effective_message.reply_text("Signal Cancelled. No trade was placed.")
            return
    if flow and flow.get("stage") == "input":
        try:
            value = float(text)
            await manual_signal_flow.set_edit_value(uid, flow, flow["edit_mode"], flow["edit_field"], value, await db.get_settings())
            flow = await manual_signal_flow.get_flow(uid)
            flow["stage"] = "edit"
            await manual_signal_flow.save_flow(uid, flow)
            item = flow["account_settings"][flow["edit_mode"]]
            await update.effective_message.reply_text(f"{flow['edit_mode']} updated for this signal only. Risk {item['risk_pct']:.2f}% · Lot {item['lot']} · SL {item['stop_loss']} · TP {item['take_profit']}\nChoose another value or go Back to review.", reply_markup=signal_flow_keyboard(flow))
        except (RuntimeError, ValueError, PermissionError, KeyError) as exc:
            await update.effective_message.reply_text(f"Value not accepted: {exc}\nTry again, or use Back / Cancel Signal.", reply_markup=signal_flow_keyboard(flow))
        return
    if re.match(r"^(?:/execute\s+)?(?:BUY|SELL)\s", text, flags=re.I):
        await begin_manual_signal(update, text)
        return
    await ai_chat_message(update, context)


async def cancel_signal_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await manual_signal_flow.clear_flow(update.effective_user.id)
    await update.effective_message.reply_text("Signal Cancelled. No trade was placed. Return to the main menu with /menu.")


async def back_signal_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    flow = await manual_signal_flow.get_flow(uid)
    if not flow:
        await update.effective_message.reply_text("There is no pending signal to go back to.")
        return
    flow["stage"] = "review" if flow.get("stage") in {"edit", "input", "real_unlock_confirm"} else "accounts"
    await manual_signal_flow.save_flow(uid, flow)
    text = signal_review_text(flow) if flow["stage"] == "review" else "Back to account selection. Choose one or more accounts or cancel this signal."
    await update.effective_message.reply_text(text, reply_markup=signal_flow_keyboard(flow))


async def pair_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    if not context.args:
        rows = [[InlineKeyboardButton(f"💱 {pair}", callback_data=f"userpref:pair:{pair}")] for pair in settings["pairs"]]
        await update.effective_message.reply_text("Choose your default market pair:", reply_markup=InlineKeyboardMarkup(rows))
        return
    pair = context.args[0].upper()
    if pair not in settings["pairs"]:
        await update.effective_message.reply_text("That pair is not on the current Admin watchlist.")
        return
    async with __import__("aiosqlite").connect(db.DB_PATH) as conn:
        await conn.execute("UPDATE users SET preferred_pair=? WHERE user_id=?", (pair, update.effective_user.id))
        await conn.commit()
    await update.effective_message.reply_text(f"Your pair is now {pair}.")


async def timeframe_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    if not context.args:
        labels = {"5m":"M5", "15m":"M15", "30m":"M30", "1h":"H1", "4h":"H4", "1d":"D1"}
        rows = [[InlineKeyboardButton(f"⏱️ {labels.get(tf, tf.upper())}", callback_data=f"userpref:tf:{tf}")] for tf in settings["timeframes"]]
        await update.effective_message.reply_text("Choose your chart timeframe:", reply_markup=InlineKeyboardMarkup(rows))
        return
    tf = context.args[0].lower()
    if tf not in settings["timeframes"]:
        await update.effective_message.reply_text("That timeframe is not enabled by the Admin.")
        return
    async with __import__("aiosqlite").connect(db.DB_PATH) as conn:
        await conn.execute("UPDATE users SET timeframe=? WHERE user_id=?", (tf, update.effective_user.id))
        await conn.commit()
    await update.effective_message.reply_text(f"Your timeframe is now {tf}.")


async def user_preference_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    _, kind, value = query.data.split(":", 2)
    settings = await db.get_settings()
    if kind == "pair" and value in settings["pairs"]:
        column, label = "preferred_pair", f"default pair {value}"
    elif kind == "tf" and value in settings["timeframes"]:
        column, label = "timeframe", f"timeframe {value}"
    else:
        await query.edit_message_text("That choice is no longer available. Open the menu and try again.")
        return
    async with __import__("aiosqlite").connect(db.DB_PATH) as conn:
        await conn.execute(f"UPDATE users SET {column}=? WHERE user_id=?", (value, query.from_user.id))
        await conn.commit()
    await query.edit_message_text(f"✅ Saved your {label}.", )


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    user = await db.get_user(update.effective_user.id) or {}
    mode = str(user.get("preferred_mode", "DEMO")).upper()
    try:
        broker = await db.get_user_broker_summary(update.effective_user.id, mode)
        if not broker:
            state = f"Your MT5 {mode} account is not connected yet. Use /addaccount {mode}."
        else:
            async with mt5_engine.account_session(update.effective_user.id, mode):
                account = await mt5_engine.get_account_info()
            state = f"Your MT5 {mode} account connected · {account['server']} · login {str(account['login'])[-4:]} · balance {account['balance']:.2f} {account['currency']} · equity {account['equity']:.2f}"
    except RuntimeError as exc:
        state = f"MT5 disconnected: {exc}"
    ai_cfg = await ai_engine.settings_for_ai()
    user_auto = bool(await db.get_setting(f"user_auto_trade:{update.effective_user.id}", False))
    user_mode = mode
    await update.effective_message.reply_text(f"{state}\nSelected mode: {user_mode}\nYour Auto Trade: {'ON' if user_auto else 'OFF'}\nAI: {'ON' if ai_cfg['enabled'] and ai_cfg['api_key'] else 'OFF (80% Score)'}\nLive trading: {'Admin enabled' if settings.get('live_trading_enabled') else 'OFF'}\nPairs: {len(settings['pairs'])} · Timeframes: {', '.join(settings['timeframes'])}")


async def signals_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    if not settings["features"].get("signals", True):
        await update.effective_message.reply_text("Signals are switched off by Admin.")
        return
    premium = is_admin(update.effective_user.id) or await subscriptions.premium_active(update.effective_user.id)
    ai_allowed = bool(settings["ai_for_premium"] if premium else settings["ai_for_free"])
    rows = await db.recent_signals(40)
    if not premium:
        allowed = settings["pairs"][:int(settings["free_pairs_limit"])]
        rows = [r for r in rows if r["pair"] in allowed][:12]
        if not ai_allowed:
            for row in rows:
                row["side"] = row["side"] if row["core_score"] >= settings["score_threshold"] else "WAIT"
                row["score"] = row["core_score"]
    if not rows:
        await update.effective_message.reply_text("No signal history yet. Use /signal EURUSD to analyze MT5 data.")
        return
    await update.effective_message.reply_text("Recent MT5 results (newest first):\n\n" + "\n\n".join(f"#{r['id']} {r['side']} {r['pair']} {r['timeframe']} · {r['score']}/100 (CORE {r['core_score']}/80)" for r in rows))


async def callback_trade(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    try:
        _, signal_id, mode = query.data.split(":")
        signal = await db.get_signal(int(signal_id))
        if not signal or signal.get("side") not in {"BUY", "SELL"}:
            raise ValueError("This signal is no longer executable.")
        await begin_signal_flow(update, f"{signal['side']} {signal['pair']} {signal['entry']} SL {signal['stop_loss']} TP {signal['take_profit']}", mode)
    except (ValueError, RuntimeError, PermissionError) as exc:
        await query.message.reply_text(f"Trade review unavailable: {exc}")


async def demo_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    if not settings["features"].get("demo", True):
        await update.effective_message.reply_text("Demo mode is switched off by Admin.")
        return
    try:
        async with mt5_engine.account_session(update.effective_user.id, "DEMO"):
            account = await mt5_engine.get_account_info()
            positions = await mt5_engine.get_positions()
        await db.update_user_broker_snapshot(update.effective_user.id, account, "DEMO")
        await update.effective_message.reply_text(f"MT5 DEMO LOGIN · connected and verified\nLogin …{str(account['login'])[-4:]} · {account['server']}\nBalance {account['balance']:.2f} {account['currency']} · equity {account['equity']:.2f}\nOpen MT5 positions {len(positions)}\nOrders in this mode will be sent to this broker Demo login.")
    except (RuntimeError, ValueError, PermissionError) as exc:
        await update.effective_message.reply_text(f"MT5 Demo account unavailable: {safe_error(exc)}\nConnect one with /addaccount DEMO.")


async def trading_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("🔵 Demo", callback_data="mode:DEMO"),
        InlineKeyboardButton("🟡 Prop", callback_data="mode:PROP"),
        InlineKeyboardButton("🟢 Real", callback_data="mode:REAL"),
    ]])
    await update.effective_message.reply_text("Choose the side you want the bot to use for your next trade action. Each trade record keeps its mode label.", reply_markup=keyboard)


async def callback_mode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    mode = q.data.split(":")[1]
    if not await db.get_user_broker_summary(q.from_user.id, mode):
        await q.edit_message_text(f"No MT5 {mode} login is connected. Connect one with /addaccount {mode}, then choose it again.")
        return
    await db.set_user_mode(q.from_user.id, mode)
    await q.edit_message_text(f"Your selected account is MT5 {mode}. Analysis and orders will use the verified {mode} login. Auto Trade and live permissions remain separately controlled.")


async def setprop_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    allowed = is_admin(update.effective_user.id) or update.effective_user.id in {int(x) for x in settings.get("trade_access_user_ids", [])}
    if not allowed:
        await update.effective_message.reply_text("Prop risk uses the MT5 account connected by the Admin. Ask Admin to grant this Telegram ID trading access first.")
        return
    values = re.findall(r"\d+(?:\.\d+)?", " ".join(context.args))
    if len(values) >= 2:
        daily, maximum = map(float, values[-2:])
        if not (0 < daily <= 100 and 0 < maximum <= 100):
            await update.effective_message.reply_text("Daily and maximum loss percentages must be between 0 and 100.")
            return
        try:
            async with mt5_engine.account_session(update.effective_user.id, "PROP"):
                account = await mt5_engine.get_account_info()
            context.user_data["custom_prop_pending"] = {"daily": daily, "maximum": maximum}
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("YES · Save Custom Rules", callback_data="propset:custom_yes"), InlineKeyboardButton("NO · Cancel", callback_data="propset:cancel")]])
            await update.effective_message.reply_text(f"Custom firm · Phase 1 · Connected MT5 balance ${account['balance']:,.2f} {account['currency']} · Daily loss {daily:g}% · Max loss {maximum:g}% · Hedging OFF. The connected account balance is the rule baseline. Confirm YES to apply.", reply_markup=keyboard)
        except (RuntimeError, ValueError) as exc:
            await update.effective_message.reply_text(f"Cannot read the connected MT5 balance: {safe_error(exc)}. Connect MT5 first.")
        return
    rules = await prop_rules.list_rules()
    firms = list(dict.fromkeys(row["firm"] for row in rules)) + ["Custom"]
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(firm, callback_data=f"propset:firm:{index}") for index, firm in enumerate(firms[index:index+2], start=index)] for index in range(0, len(firms), 2)])
    context.user_data["prop_setup_firms"] = firms
    await update.effective_message.reply_text("Choose your Prop firm first. You will review the plan, phase, size, and exact rules before confirming YES.", reply_markup=keyboard)


async def prop_setup_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    parts = query.data.split(":")
    stage = parts[1]
    if stage == "cancel":
        context.user_data.pop("custom_prop_pending", None)
        context.user_data.pop("prop_setup", None)
        await query.edit_message_text("Prop setup cancelled. No account rules were changed.")
        return
    if stage == "custom_yes":
        pending = context.user_data.pop("custom_prop_pending", None)
        if not pending:
            await query.edit_message_text("That confirmation expired. Run /setprop again.")
            return
        try:
            async with mt5_engine.account_session(query.from_user.id, "PROP"):
                account = await mt5_engine.get_account_info()
                result = await risk_manager.set_prop_rules(query.from_user.id, account["balance"], pending["daily"], pending["maximum"], "Custom", "Phase 1", "Custom")
            await query.edit_message_text(f"Custom rules saved · Connected MT5 balance {result['current_balance']:.2f} {account['currency']} is the baseline · Daily remaining {result['daily_remaining']:.2f}; max remaining {result['max_remaining']:.2f}. Status: {result['health']}.")
        except (RuntimeError, ValueError) as exc:
            await query.edit_message_text(f"Could not set rules: {exc}")
        return
    state = context.user_data.setdefault("prop_setup", {})
    rules = await prop_rules.list_rules()
    if stage == "firm":
        firms = context.user_data.get("prop_setup_firms", list(dict.fromkeys(x["firm"] for x in rules)) + ["Custom"])
        firm = firms[int(parts[2])]
        if firm == "Custom":
            await query.edit_message_text("For a custom firm, connect MT5 and send /setprop <daily-loss-%> <max-loss-%>. The connected MT5 balance is the baseline; you will confirm before saving.")
            return
        state.clear()
        state["firm"] = firm
        plans = list(dict.fromkeys(row["plan"] for row in rules if row["firm"] == firm))
        state["plans"] = plans
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(plan, callback_data=f"propset:plan:{i}")] for i, plan in enumerate(plans)])
        await query.edit_message_text(f"{firm}: choose plan.", reply_markup=keyboard)
    elif stage == "plan":
        state["plan"] = state["plans"][int(parts[2])]
        phases = list(dict.fromkeys(row["phase"] for row in rules if row["firm"] == state["firm"] and row["plan"] == state["plan"]))
        state["phases"] = phases
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(phase, callback_data=f"propset:phase:{i}")] for i, phase in enumerate(phases)])
        await query.edit_message_text(f"{state['firm']} · {state['plan']}: choose phase.", reply_markup=keyboard)
    elif stage == "phase":
        state["phase"] = state["phases"][int(parts[2])]
        try:
            async with mt5_engine.account_session(query.from_user.id, "PROP"):
                account = await mt5_engine.get_account_info()
        except (RuntimeError, ValueError) as exc:
            await query.edit_message_text(f"Cannot read connected MT5 balance: {safe_error(exc)}. Connect the account first.")
            return
        state["size"] = float(account["balance"])
        row = next((x for x in rules if x["firm"] == state["firm"] and x["plan"] == state["plan"] and x["phase"] == state["phase"]), None)
        if not row:
            await query.edit_message_text("No saved rules exist for this choice. Ask Admin to add the exact firm rules first.")
            return
        if not row.get("verified"):
            await query.edit_message_text("These saved Prop rules have not been verified by the Main Admin against a current firm source. Do not attach them to an account yet. Ask Admin to review/update them with /proprule set, including an HTTPS source and the yes verification flag.")
            return
        state["rules"] = row["rules"]
        r = row["rules"]
        summary = f"{state['firm']} · {state['plan']} · {state['phase']} · Connected MT5 balance ${state['size']:,.2f} {account['currency']} (rule baseline)\nTarget {r.get('target_pct') if r.get('target_pct') is not None else 'None'}% · Daily {r.get('daily_loss_pct') if r.get('daily_loss_pct') is not None else 'None'}% · Max {r.get('max_loss_pct') if r.get('max_loss_pct') is not None else 'None'}% ({r.get('max_loss_type')}) · Consistency {r.get('consistency_pct') if r.get('consistency_pct') is not None else 'None'}% · Trade risk cap {r.get('trade_idea_risk_pct') if r.get('trade_idea_risk_pct') is not None else 'None'}% · News {r.get('news_before_minutes', 0)}/{r.get('news_after_minutes', 0)} min · Hedging OFF\nSource: {row.get('source_url') or 'Admin-configured'} · Verify exact purchased rules\n\nConfirm YES to apply these rules to the connected MT5 login?"
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("YES · Start this profile", callback_data="propset:yes"), InlineKeyboardButton("NO · Cancel", callback_data="propset:cancel")]])
        await query.edit_message_text(summary, reply_markup=keyboard)
    elif stage == "yes":
        try:
            async with mt5_engine.account_session(query.from_user.id, "PROP"):
                account = await mt5_engine.get_account_info()
                result = await risk_manager.set_prop_rules(query.from_user.id, account["balance"], 5, 10, state["firm"], state["phase"], state["plan"])
            await query.edit_message_text(f"{result['firm']} · {result['plan']} · {result['phase']} saved for MT5 account ending {result['account_key'][-4:]}. Daily remaining {result['daily_remaining'] if result['daily_remaining'] is not None else 'n/a'} · Max remaining {result['max_remaining'] if result['max_remaining'] is not None else 'n/a'} · {result['health']}.")
        except (RuntimeError, ValueError) as exc:
            await query.edit_message_text(f"Could not save Prop rules: {exc}")
        context.user_data.pop("prop_setup", None)
    try:
        async with mt5_engine.account_session(update.effective_user.id, "PROP"):
            account = await mt5_engine.get_account_info()
            result = await risk_manager.set_prop_rules(update.effective_user.id, account["balance"], float(values[1]), float(values[2]))
        await update.effective_message.reply_text(f"Prop rules saved. Daily remaining {result['daily_remaining']:.2f}; maximum remaining {result['max_remaining']:.2f}. Health: {result['health']}.")
    except (RuntimeError, ValueError) as exc:
        await update.effective_message.reply_text(f"Could not set Prop rules: {exc}")


async def propstatus_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await db.get_user_broker_summary(update.effective_user.id, "PROP"):
        await update.effective_message.reply_text("Connect your MT5 Prop login with /addaccount PROP before checking Prop protection.")
        return
    try:
        async with mt5_engine.account_session(update.effective_user.id, "PROP"):
            account = await mt5_engine.get_account_info()
            result = await risk_manager.get_prop_status(update.effective_user.id)
        if not result:
            await update.effective_message.reply_text(f"Connected MT5 · balance {account['balance']:.2f} {account['currency']} · equity {account['equity']:.2f}. No Prop rules set. Use /setprop <daily-loss-%> <max-loss-%> .")
            return
        daily_line = "Daily loss limit: none" if result["daily_limit"] is None else f"Daily loss {result['daily_loss']:.2f}/{result['daily_limit']:.2f}; remain {result['daily_remaining']:.2f}"
        max_line = "Maximum loss limit: none" if result["max_limit"] is None else f"Max loss {result['max_loss']:.2f}/{result['max_limit']:.2f}; remain {result['max_remaining']:.2f}"
        await update.effective_message.reply_text(f"{result['firm']} · {result.get('plan', 'Legacy')} · {result['phase']} · {result['health']}\nConnected MT5 balance {account['balance']:.2f} {account['currency']} · equity {account['equity']:.2f}\nRules baseline {result['initial_balance']:.2f}\n{daily_line}\n{max_line}\nProfit target remaining {result.get('phase_remaining') or 0:.2f} · consistency {result.get('consistency_pct', 0):.1f}%/{result.get('consistency_limit_pct') or 0}%\nPayout eligibility: {'YES' if result.get('payout_eligible') else 'not yet'} · profitable days remaining {result.get('payout_days_remaining', 0)} · payout gap remaining {result.get('payout_gap_days_remaining', 0)} days")
    except RuntimeError as exc:
        await update.effective_message.reply_text(f"MT5 Prop status unavailable: {safe_error(exc)}")


async def news_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    loading = await update.effective_message.reply_text("🔄 <b>Fetching market news.</b>\n⏳ Please wait…", parse_mode="HTML")
    for dots in ("..", "..."):
        await asyncio.sleep(0.5)
        try:
            await loading.edit_text(f"🔄 <b>Fetching market news{dots}</b>\n⏳ Updating the calendar and headlines…", parse_mode="HTML")
        except Exception:
            pass
    settings = await db.get_settings()
    if not settings["features"].get("news"):
        await loading.edit_text("📰 <b>News Hub</b>\n━━━━━━━━━━━━━━━━━━\nNews is switched off by the Admin.", parse_mode="HTML")
        return
    events = await news_engine.get_events(48, ["USD", "EUR", "GBP", "JPY"])
    calendar_status = news_engine.finnhub_status()
    last_calendar = await db.get_setting("news_calendar_last_success_at", "")
    freshness = "unavailable / stale"
    if last_calendar:
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(str(last_calendar).replace("Z", "+00:00"))
            freshness = f"fresh ({int(age.total_seconds()/60)} min ago)" if age.total_seconds() <= 300 else f"stale ({int(age.total_seconds()/60)} min old)"
        except (TypeError, ValueError):
            pass
    articles = await db.list_news_articles(15)
    user_timezone = await db.get_user_timezone(update.effective_user.id)
    cards = []
    filter_enabled = bool(settings.get("news_filter_enabled", False)) and not await db.get_setting("news_filter_override", False)
    for e in events[:15]:
        when_utc = datetime.fromisoformat(e["event_at"].replace("Z", "+00:00")).astimezone(timezone.utc)
        when_local = when_utc.astimezone(ZoneInfo(user_timezone))
        blocking = f"Blocks matching pairs ±30m while News Filter is ON" if filter_enabled and e["impact"] == "HIGH" else "Not blocking"
        flag = {"USD": "🇺🇸", "EUR": "🇪🇺", "GBP": "🇬🇧", "JPY": "🇯🇵"}.get(e["currency"], "🌐")
        impact = {"HIGH": "🔴", "MEDIUM": "🟡", "LOW": "🟢"}.get(str(e["impact"]).upper(), "⚪")
        cards.append(f"📰 <b>{flag} {e['currency']} · {e['title']}</b>\n🕐 {when_local:%d %b %H:%M} {user_timezone} ({when_utc:%H:%M UTC}) · {impact} {e['impact']}\n💡 {blocking}")
    for article in articles[:8]:
        when_utc = datetime.fromtimestamp(int(article["published_at"]), timezone.utc)
        when_local = when_utc.astimezone(ZoneInfo(user_timezone))
        cards.append(f"📰 <b>{article['headline']}</b>\n🏢 {article['source'] or 'Market News'} · {when_local:%d %b %H:%M} {user_timezone} ({when_utc:%H:%M UTC})\n<i>Impact is unrated. Headlines are for context only.</i>")
    if not cards:
        cards.append("😴 <b>No high impact news today.</b>\n━━━━━━━━━━━━━━━━━━\nMarket calendar: " + freshness + ".")
    summary = await news_engine.english_summary(events[:10])
    await loading.edit_text(f"📰 <b>HAMZZYFX · MARKET NEWS</b>\n━━━━━━━━━━━━━━━━━━\n{cards[0]}\n━━━━━━━━━━━━━━━━━━", parse_mode="HTML")
    for card in cards[1:8]:
        await asyncio.sleep(1)
        await update.effective_message.reply_text(f"━━━━━━━━━━━━━━━━━━\n{card}\n━━━━━━━━━━━━━━━━━━", parse_mode="HTML")
    await update.effective_message.reply_text(f"🧭 <b>Market context</b>\n{summary}\n\nCalendar: {freshness} · headlines: {'configured' if calendar_status.get('configured') else 'Finnhub key not configured'}\nAdmin News Filter: {'ON' if filter_enabled else 'OFF'} · Admin can set with /newsfilter on or /newsfilter off.\n<i>News can change quickly; verify the source before trading.</i>", parse_mode="HTML")


async def propfirms_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not (await db.get_settings())["features"].get("prop_watchdog", True):
        await update.effective_message.reply_text("Prop firm watchdog is switched off by Admin.")
        return
    rows = await prop_watchdog.list_firms()
    await update.effective_message.reply_text("Prop firm status (UNVERIFIED means no Admin-supplied evidence):\n\n" + "\n".join(f"{r['status']} · {r['firm']} — {r['summary']}" for r in rows))


async def checkfirm_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not (await db.get_settings())["features"].get("prop_watchdog", True):
        await update.effective_message.reply_text("Prop firm watchdog is switched off by Admin.")
        return
    if not context.args:
        await update.effective_message.reply_text("Usage: /checkfirm FTMO")
        return
    try:
        result = await prop_watchdog.assess_firm(" ".join(context.args))
        await update.effective_message.reply_text(f"{result['firm']} · {result['status']}\n{result['advice']}\nEvidence URL provided: {'yes' if result.get('evidence_url_provided') else 'no'} · Live complaint/news feed: not connected")
    except (RuntimeError, ValueError) as exc:
        await update.effective_message.reply_text(str(exc))


async def teacher_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    question = " ".join(context.args).strip()
    user_id = update.effective_user.id
    if not is_admin(user_id) and not await subscriptions.premium_active(user_id):
        await update.effective_message.reply_text("🔒 <b>AI Teacher is a Premium feature.</b>\nUse /premium to view plans.", parse_mode="HTML")
        return
    await db.set_setting(f"teacher_active:{user_id}", True)
    if not question:
        await update.effective_message.reply_text("━━━━━━━━━━━━━━━━━━\n🧑‍🏫 <b>AI TEACHER ACTIVATED</b>\n━━━━━━━━━━━━━━━━━━\nAsk a trading question now.\nType /exit or /menu to deactivate AI.\n━━━━━━━━━━━━━━━━━━", parse_mode="HTML")
        return
    settings = await db.get_settings()
    if not await subscriptions.premium_active(update.effective_user.id):
        used = await db.consume_teacher_question(update.effective_user.id, int(settings["free_teacher_questions_per_day"]), datetime.now(timezone.utc).date().isoformat())
        if not used:
            await update.effective_message.reply_text(f"Free plan limit reached ({settings['free_teacher_questions_per_day']} questions/day). Use /premium to see plans.")
            return
    try:
        answer = await ai_engine.ask_teacher(question, "pidgin")
    except RuntimeError as exc:
        answer = f"AI OFF: {exc}\nThe core MT5 signal system still works without AI."
    await update.effective_message.reply_text(answer)


async def exit_teacher_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await db.set_setting(f"teacher_active:{update.effective_user.id}", False)
    await update.effective_message.reply_text("🔕 AI Teacher is now quiet. Tap 🧑‍🏫 AI Teacher or type /teacher to activate it again.", )


LESSONS = {
    "forex": "Forex is a market where currencies are exchanged. EUR/USD compares the euro with the US dollar. If the pair rises, the euro is gaining relative to the dollar. Practice on Demo and remember that prices can move against you.",
    "pin": "A Pin Bar has a long wick and a small body. It may show price rejection. Wait for structure confirmation; one candle does not guarantee a reversal.",
    "bos": "BOS means Break of Structure: price closes beyond a previous swing. CHoCH means Change of Character: structure breaks against its recent direction.",
    "smc": "SMC studies structure, liquidity and imbalances. The bot uses observable candles, not secret access to institutional orders.",
    "martingale": "Martingale raises stake after losses. That can grow losses fast. HamzzyFX does not use Martingale by default.",
    "prop": "Prop protection tracks daily and total loss limits. If a configured limit is reached, new trades stop.",
    "bot": "MT5 candles go to the core scoring engine. Optional AI adds confirmation only. Core WAIT always stays WAIT.",
}


async def learn_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    premium = is_admin(update.effective_user.id) or await subscriptions.premium_active(update.effective_user.id)
    choices = [("forex", "Free · What is Forex?")] if not premium else [("forex", "What is Forex?"), ("pin", "Pin Bar"), ("bos", "BOS / CHoCH"), ("smc", "SMC"), ("martingale", "Martingale"), ("prop", "Prop Protection"), ("bot", "How the Bot Works")]
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"learn:{key}")] for key, label in choices])
    if not premium:
        keyboard.inline_keyboard.append([InlineKeyboardButton("Premium lessons · Subscribe", callback_data="learn:subscribe")])
    await update.effective_message.reply_text("HAMZZYFX BOT School · English lessons. Choose a topic:", reply_markup=keyboard)


async def callback_lesson(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    lesson = q.data.split(":")[1]
    if lesson == "subscribe":
        await q.message.reply_text("Use /premium to review plans and subscription options.")
        return
    if lesson != "forex" and not (is_admin(q.from_user.id) or await subscriptions.premium_active(q.from_user.id)):
        await q.message.reply_text("This lesson is included with Premium. Use /premium to review plans.")
        return
    await q.message.reply_text(LESSONS.get(lesson, "Lesson not found."))


async def quiz_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("A · Trade every Pin Bar", callback_data="quiz:wrong"), InlineKeyboardButton("B · Wait for confirmation", callback_data="quiz:right")]])
    await update.effective_message.reply_text("Quiz: A Pin Bar appears. What should you do?", reply_markup=keyboard)


async def callback_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer("Correct — wait for confirmation." if q.data.endswith("right") else "Not quite. A single candle is not a guarantee.", show_alert=True)


async def bestpair_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    if not settings["features"].get("analysis", True):
        await update.effective_message.reply_text("The Analyzing Engine is switched off by Admin.")
        return
    await update.effective_message.reply_text("Scanning MT5 pairs…")
    premium = is_admin(update.effective_user.id) or await subscriptions.premium_active(update.effective_user.id)
    ai_allowed = bool(settings["ai_for_premium"] if premium else settings["ai_for_free"])
    allowed = settings["pairs"] if premium else settings["pairs"][:int(settings["free_pairs_limit"])]
    user = await db.get_user(update.effective_user.id) or {}
    mode = str(user.get("preferred_mode", "DEMO")).upper()
    prefs = await db.get_user_preferences(update.effective_user.id, settings["pairs"])
    try:
        async with mt5_engine.account_session(update.effective_user.id, mode):
            result = await signals.best_pair(allowed, include_ai=ai_allowed, selected_strategies=prefs.get("strategies"), timezone_name=await db.get_user_timezone(update.effective_user.id), account_mode=mode, account_user_id=update.effective_user.id)
    except (RuntimeError, ValueError, PermissionError) as exc:
        await update.effective_message.reply_text(f"MT5 {mode} scan unavailable: {safe_error(exc)}\nConnect/check the right login with /addaccount {mode} and /account {mode}.")
        return
    if not result:
        await update.effective_message.reply_text("No configured pair currently passes the Admin threshold.")
    else:
        if not ai_allowed:
            result["score"] = result["core_score"]
        keyboard = trade_keyboard(result["id"], result["side"]) if settings.get("execution_mode", "AUTO") == "AUTO" else None
        await update.effective_message.reply_text(format_signal(result), reply_markup=keyboard)


async def risk_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if len(context.args) not in {3, 4}:
        await update.effective_message.reply_text("Give the broker symbol, risk %, and stop distance in MT5 points. Example: /risk EURUSD 0.5 250. Risk uses the connected account balance.")
        return
    settings = await db.get_settings()
    try:
        pair = context.args[0].upper()
        balance_arg, pct_arg, points_arg = (context.args[1], context.args[2], context.args[3]) if len(context.args) == 4 else (None, context.args[1], context.args[2])
        pct, points = float(pct_arg), float(points_arg)
        user = await db.get_user(update.effective_user.id) or {}
        mode = str(user.get("preferred_mode", "DEMO")).upper()
        async with mt5_engine.account_session(update.effective_user.id, mode):
            account = await mt5_engine.get_account_info()
            quote = await mt5_engine.get_quote(pair, settings)
            stop = quote["ask"] - points * quote["point"]
            sizing = await risk_manager.calculate_volume(pair, "BUY", quote["ask"], stop, account["balance"], settings, pct)
        await update.effective_message.reply_text(f"MT5 {mode} · balance {account['balance']:.2f} {account['currency']} · risk budget {sizing['risk_cash']:.2f} · safe size {sizing['volume']} lot · stop {points:g} points. This is a size estimate, not a signal.")
    except (ValueError, RuntimeError, KeyError) as exc:
        await update.effective_message.reply_text(f"Risk calculation unavailable: {exc}")


async def premium_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text("💎 <b>Premium access</b>\n━━━━━━━━━━━━━━━━━━\nThe Main Admin grants Premium access. Use Support to request it. Premium features do not guarantee profit.", parse_mode="HTML", )


async def subscribe_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await premium_command(update, context)


async def callback_plan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    index = int(q.data.split(":")[1])
    settings = await db.get_settings()
    plans = [n for n in settings["plans"] if n != "Free"]
    if index >= len(plans):
        await q.message.reply_text("Plan is no longer available. Run /subscribe again.")
        return
    name = plans[index]
    methods = settings["payment_methods"]
    buttons = []
    if methods.get("telegram_stars") and settings["features"].get("telegram_stars", True) and settings["plans"][name].get("stars_price", 0) > 0:
        buttons.append(InlineKeyboardButton(f"Pay {settings['plans'][name]['stars_price']} Stars", callback_data=f"subpay:{index}:stars"))
    if methods.get("bank_transfer") and settings["features"].get("manual_payments", True):
        buttons.append(InlineKeyboardButton("Bank transfer", callback_data=f"subpay:{index}:bank"))
    if methods.get("crypto") and settings["features"].get("manual_payments", True):
        buttons.append(InlineKeyboardButton("Crypto", callback_data=f"subpay:{index}:crypto"))
    await q.message.reply_text(f"{name} · {settings['plans'][name]['price']} {settings['plans'][name]['currency']} · {settings['plans'][name]['duration_days']} days\nChoose a payment method:", reply_markup=InlineKeyboardMarkup([buttons] if buttons else []))


async def callback_payment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    _, idx, method = q.data.split(":")
    settings = await db.get_settings()
    plans = [n for n in settings["plans"] if n != "Free"]
    name = plans[int(idx)]
    try:
        request_id = await subscriptions.request_plan(q.from_user.id, name, method)
        if method == "stars":
            plan = settings["plans"][name]
            await q.message.reply_invoice(title=f"HamzzyFX {name}", description=f"{name} subscription", payload=str(request_id), provider_token="", currency="XTR", prices=[LabeledPrice(name, int(plan["stars_price"]))])
        else:
            text = f"Payment request #{request_id} created for {name}.\n\n{settings['payment_instructions']}\n\nSend your payment reference to /support for Admin review. Admin review is required before activation."
            await q.message.reply_text(text)
            for admin_id in ADMIN_IDS:
                try:
                    await voice.notify_user(context.bot, admin_id, f"Pending {method} payment #{request_id}: user {q.from_user.id}, plan {name}.", category="payment_admin")
                except Exception:
                    pass
    except (ValueError, RuntimeError) as exc:
        await q.message.reply_text(f"Payment request failed: {exc}")


async def precheckout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.pre_checkout_query
    valid = False
    try:
        payment_id = int(query.invoice_payload)
        async with __import__("aiosqlite").connect(db.DB_PATH) as conn:
            async with conn.execute("SELECT user_id,payment_method,amount,currency,status FROM subscriptions WHERE id=?", (payment_id,)) as cur:
                row = await cur.fetchone()
        valid = bool(row and row[0] == query.from_user.id and row[1] == "stars" and row[3] == "XTR" and row[4] == "PENDING" and int(row[2]) == query.total_amount and query.currency == "XTR")
    except (ValueError, TypeError):
        valid = False
    await query.answer(ok=valid, error_message="This Stars invoice could not be matched to your pending subscription. Start again with /subscribe.")


async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    payment = update.effective_message.successful_payment
    try:
        request_id = int(payment.invoice_payload)
        async with __import__("aiosqlite").connect(db.DB_PATH) as conn:
            async with conn.execute("SELECT user_id,payment_method,amount,currency,status FROM subscriptions WHERE id=?", (request_id,)) as cur:
                row = await cur.fetchone()
        if not row or row[0] != update.effective_user.id or row[1] != "stars" or row[3] != "XTR" or row[4] != "PENDING" or int(row[2]) != payment.total_amount or payment.currency != "XTR":
            raise ValueError("Payment does not match the pending Stars invoice.")
        approved = await subscriptions.approve_payment(request_id, 0, payment.telegram_payment_charge_id)
        message = f"Payment received. {approved['plan']} is active until {approved['expires_at'] or 'lifetime'}. Your MT5 account area is ready."
        await voice.notify_user(context.bot, update.effective_user.id, message, category="payment")
    except (ValueError, RuntimeError) as exc:
        log.error("Telegram Stars payment approval failed: %s", exc)
        await update.effective_message.reply_text("Payment was received, but subscription activation needs Admin review. Your payment is recorded by Telegram.")


async def voice_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    await db.upsert_user(user.id, user.username, user.first_name or "")
    args = [value.lower() for value in context.args]
    action = args[0] if args else "status"
    available = bool((await db.get_settings()).get("features", {}).get("voice", True))
    if action == "on":
        if not available:
            await update.effective_message.reply_text("Voice notifications are currently disabled by the Admin.")
            return
        await db.set_user_voice_enabled(user.id, True)
        await update.effective_message.reply_text("Voice alerts are ON. Trade, payment and admin notifications will include text and a voice note. Use /voice off to mute audio.")
    elif action == "off":
        await db.set_user_voice_enabled(user.id, False)
        await update.effective_message.reply_text("Voice alerts are OFF. Notifications will be text only.")
    elif action == "sample":
        await update.effective_message.reply_text("🎙️ <b>Voice sample</b>\n━━━━━━━━━━━━━━━━━━\nHello, this is HamzzyFX. Your voice alerts are now on. Trading with speed and precision.", parse_mode="HTML")
        if available:
            await voice.send_voice_note(context.bot, user.id, "Hello, this is HamzzyFX. Your voice alerts are now on. Trading with speed and precision.", force=True)
    else:
        state = "ON" if available and await db.get_user_voice_enabled(user.id) else "OFF"
        await update.effective_message.reply_text(f"Voice alerts are {state}. Use /voice on, /voice off, or /voice sample.")


async def mypremium_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await db.get_user(update.effective_user.id)
    if not user:
        await update.effective_message.reply_text("Use /start to activate your Telegram profile.")
        return
    active = await subscriptions.premium_active(update.effective_user.id)
    await update.effective_message.reply_text(f"💎 <b>Your plan</b>\n━━━━━━━━━━━━━━━━━━\nPlan: {user['plan']}\nStatus: {'Active' if active else 'Free/Expired'}\nExpires: {user['premium_until'] or '—'}", parse_mode="HTML", )


async def _parse_grant_target(raw: str) -> tuple[int, int]:
    import aiosqlite
    parts = raw.strip().split()
    if not parts:
        raise ValueError("Enter a Telegram user ID and optional days, for example 123456789 30.")
    target = parts[0].lstrip("@")
    days = int(parts[1]) if len(parts) > 1 else 30
    if target.isdigit():
        user_id = int(target)
    else:
        async with aiosqlite.connect(db.DB_PATH) as conn:
            async with conn.execute("SELECT user_id FROM users WHERE lower(username)=lower(?)", (target,)) as cur:
                row = await cur.fetchone()
        if not row:
            raise ValueError("Username not found. Ask the user to open the bot, then grant by Telegram ID.")
        user_id = int(row[0])
    return user_id, days


async def grant_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_main_admin(update.effective_user.id):
        await update.effective_message.reply_text("Only Admin can grant Premium. Contact Admin.")
        return
    if not context.args:
        context.user_data["awaiting_premium_grant"] = True
        await update.effective_message.reply_text("Send Telegram user ID or @username and optional days. Example: /grant 123456789 30")
        return
    try:
        target, days = await _parse_grant_target(" ".join(context.args))
        expiry = await subscriptions.grant_premium(target, days, update.effective_user.id)
        await update.effective_message.reply_text(f"✅ Premium granted to {target} for {days} days. Expires: {expiry[:10]} UTC.")
    except (ValueError, RuntimeError) as exc:
        await update.effective_message.reply_text(f"Premium grant failed: {safe_error(exc)}")


async def leaderboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    import aiosqlite
    if not (await db.get_settings())["features"].get("leaderboard"):
        await update.effective_message.reply_text("Leaderboard is switched off by the Admin.")
        return
    async with aiosqlite.connect(db.DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT u.first_name,u.username,u.user_id,COUNT(t.id) n,SUM(t.pnl>0) wins,SUM(t.pnl) pnl FROM users u JOIN trades t ON t.user_id=u.user_id WHERE t.status='CLOSED' AND t.mode!='DEMO' GROUP BY u.user_id ORDER BY pnl DESC LIMIT 10")
        rows = [dict(x) async for x in cur]
    if not rows:
        await update.effective_message.reply_text("No verified closed Real/Prop trades yet.")
        return
    text = "Verified completed trades only:\n" + "\n".join(f"{i+1}. {r['first_name'] or r['username'] or r['user_id']} · {100*r['wins']/r['n']:.0f}% wins · P/L {r['pnl']:.2f}" for i, r in enumerate(rows))
    await update.effective_message.reply_text(text)


async def positions_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await trade_engine.sync_user_trades(update.effective_user.id)
    rows = await db.open_trades(update.effective_user.id)
    if not rows:
        await update.effective_message.reply_text("You have no open trades recorded in HamzzyFX.")
        return
    text = "\n".join(f"#{r['id']} {r['mode']} {r['side']} {r['pair']} · {r['volume']} lot · entry {r['entry']} · SL {r['stop_loss']} · TP {r['take_profit']}" for r in rows[:20])
    await update.effective_message.reply_text(text + "\nManage by HamzzyFX trade ID: /close ID · /halfclose ID · /breakeven ID")


async def manage_position_command(update: Update, context: ContextTypes.DEFAULT_TYPE, action: str) -> None:
    if len(context.args) != 1 or not context.args[0].isdigit():
        await update.effective_message.reply_text(f"Usage: /{action} <HamzzyFX trade ID>. Get the ID from /positions.")
        return
    try:
        settings = await db.get_settings()
        result = await trade_engine.manage_trade(update.effective_user.id, int(context.args[0]), {"close": "close", "halfclose": "half", "breakeven": "breakeven"}[action], settings)
        await update.effective_message.reply_text(f"✅ {action} completed for trade #{context.args[0]} · {result.get('retcode', result.get('action', 'MT5 confirmed'))}.")
    except (ValueError, RuntimeError, PermissionError) as exc:
        await update.effective_message.reply_text("Position action failed: " + safe_error(exc))


async def close_position_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await manage_position_command(update, context, "close")


async def halfclose_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await manage_position_command(update, context, "halfclose")


async def breakeven_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await manage_position_command(update, context, "breakeven")


async def enable_trading_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("Admin only.")
        return
    from trader import admin_token
    settings = await db.get_settings()
    if not await admin_token():
        await update.effective_message.reply_text("Cannot enable live trading: set METAAPI_TOKEN in Railway Variables and redeploy first.")
        return
    settings["live_trading_enabled"] = True
    await db.save_settings(settings)
    await db.audit(update.effective_user.id, "live_trading_enabled", {"account_preflight": "per-user MetaApi account is checked before each order"})
    await update.effective_message.reply_text("Live order switch enabled. Each user's own MetaApi account, account type, trade permission, Demo days, Premium access, trade limits, spread guard, Prop limits, and SL/TP are checked before orders.")


async def auto_trade_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    args = [part.upper() for part in context.args]
    action = args[0].lower() if args else "status"
    if action in {"on", "off"}:
        await set_user_auto_trade(update, action == "on")
        return
    if action == "status":
        settings = await db.get_settings()
        personal = bool(await db.get_setting(f"user_auto_trade:{uid}", False))
        allowed = ", ".join(settings.get("auto_trade_modes_session", [])) or "none"
        risk_pct = float(await db.get_setting(f"user_risk_pct:{uid}", settings.get("risk_per_trade_pct", 1.0)))
        await update.effective_message.reply_text(f"Your Auto Trade: {'ON' if personal else 'OFF'}\nYour risk per trade: {risk_pct:g}% · change with /autorisk <percent>\nAdmin Auto Mode: {'ON' if settings.get('auto_trade_enabled') else 'OFF'}\nAllowed modes: {allowed}\nSet your mode with /trading, then use /autotrade on or /autotrade off.")
        return
    if not is_main_admin(uid):
        await update.effective_message.reply_text("Only the Main Admin can configure Auto Mode. Use /autotrade on or /autotrade off to control your own account after Admin enables it.")
        return
    if action == "disable":
        settings = await db.get_settings()
        settings["auto_trade_enabled"] = False
        settings["auto_trade_modes_session"] = []
        settings["features"]["auto_trade"] = False
        await db.save_settings(settings)
        for user in await db.list_users(10000):
            await db.set_setting(f"user_auto_trade:{user['user_id']}", False)
        await db.audit(uid, "auto_mode_disabled", {})
        await update.effective_message.reply_text("Auto Mode is OFF for everyone. User opt-ins were cleared.")
        return
    if action != "enable" or len(args) < 2:
        await update.effective_message.reply_text("Main Admin usage:\n/autotrade enable DEMO\n/autotrade enable DEMO REAL\n/autotrade disable\nUsers opt in separately with /autotrade on. Live modes also require /enabletrading.")
        return
    modes = list(dict.fromkeys(args[1:]))
    if not modes or set(modes) - {"DEMO", "PROP", "REAL"}:
        await update.effective_message.reply_text("Choose one or more valid modes: DEMO, PROP, REAL.")
        return
    if set(modes) & {"REAL", "PROP"} and not (await db.get_settings()).get("live_trading_enabled"):
        await update.effective_message.reply_text("Live trading is OFF. Run /enabletrading first, then configure Auto Mode again.")
        return
    settings = await db.get_settings()
    settings["features"]["auto_trade"] = True
    settings["auto_trade_enabled"] = True
    settings["auto_trade_modes_session"] = modes
    await db.save_settings(settings)
    await db.audit(uid, "auto_mode_started", {"accounts": modes})
    await update.effective_message.reply_text("Auto Mode enabled for: " + ", ".join(modes) + ". Each user must connect MT5, select an allowed mode with /trading, and opt in with /autotrade on. Risk and loss guards still apply.")


async def auto_risk_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show or set this user's risk percentage for future automatic orders."""
    user_id = int(update.effective_user.id)
    settings = await db.get_settings()
    default_risk = float(settings.get("risk_per_trade_pct", 1.0))
    current_risk = float(await db.get_setting(f"user_risk_pct:{user_id}", default_risk))
    maximum = float(settings.get("max_user_risk_pct", 2.0))

    if not context.args:
        await update.effective_message.reply_text(
            f"Your Auto Trade risk is {current_risk:g}% of account balance per trade. "
            f"Admin maximum: {maximum:g}%.\n"
            "Set it with /autorisk 0.5. This changes sizing for future auto orders only; "
            "it does not enable Auto Trade or change existing positions."
        )
        return

    if len(context.args) != 1:
        await update.effective_message.reply_text("Use /autorisk to view your setting or /autorisk 0.5 to set 0.5% risk per trade.")
        return
    if not is_admin(user_id) and not await subscriptions.premium_active(user_id):
        await update.effective_message.reply_text("Auto Trade risk settings require active Premium access. Use /premium for access details.")
        return
    try:
        risk_pct = float(context.args[0].rstrip("%"))
    except ValueError:
        risk_pct = math.nan
    if not math.isfinite(risk_pct) or not 0.01 <= risk_pct <= maximum:
        await update.effective_message.reply_text(f"Risk must be a number from 0.01% through the Admin maximum of {maximum:g}%.")
        return

    await db.set_setting(f"user_risk_pct:{user_id}", risk_pct)
    await db.audit(user_id, "user_auto_trade_risk_updated", {"risk_pct": risk_pct})
    await update.effective_message.reply_text(
        f"Auto Trade risk saved at {risk_pct:g}% per trade. It applies to future automatic orders; "
        "Auto Trade still has to be enabled separately with /autotrade on."
    )


async def execution_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_main_admin(update.effective_user.id):
        await update.effective_message.reply_text("Only the Main Admin can change execution mode.")
        return
    settings = await db.get_settings()
    if not context.args or context.args[0].lower() == "status":
        await update.effective_message.reply_text(f"Execution mode: {settings.get('execution_mode', 'AUTO')}\nUse /execution auto for reviewed signal buttons, or /execution signal to disable scanner auto-orders and require /execute or /copytrade manual confirmation.")
        return
    mode = context.args[0].upper()
    if mode not in {"AUTO", "SIGNAL"}:
        await update.effective_message.reply_text("Use /execution auto or /execution signal.")
        return
    await admin.update_settings({"execution_mode": mode}, update.effective_user.id)
    if mode == "SIGNAL":
        await update.effective_message.reply_text("Signal-only mode is ON. Background Auto Trade is stopped. Users must use /execute or /copytrade and confirm manually. Live orders still need /enabletrading.")
    else:
        await update.effective_message.reply_text("AUTO execution mode is ON. Signal buttons still require review and final confirmation. Background Auto Trade remains separately OFF until /autotrade enable MODE and each user opts in.")


async def set_user_auto_trade(update: Update, enabled: bool) -> None:
    user_id = int(update.effective_user.id)
    if not enabled:
        await db.set_setting(f"user_auto_trade:{user_id}", False)
        await db.audit(user_id, "user_auto_trade_disabled", {})
        await update.effective_message.reply_text("🔴 <b>Auto Trade is OFF</b> for your account. Your open positions are not changed.", parse_mode="HTML", )
        return
    if not is_admin(user_id) and not await subscriptions.premium_active(user_id):
        await update.effective_message.reply_text("Auto Trade is for Paid users only. Use /premium to subscribe.", )
        return
    settings = await db.get_settings()
    if not settings.get("auto_trade_enabled") or not settings["features"].get("auto_trade", False) or settings.get("execution_mode", "AUTO") != "AUTO":
        await update.effective_message.reply_text("Auto Trade is currently disabled by Admin. Ask Admin to enable Auto Trade mode first.", )
        return
    user = await db.get_user(user_id) or {}
    mode = str(user.get("preferred_mode", "DEMO")).upper()
    if mode not in {"DEMO", "PROP", "REAL"}:
        mode = "DEMO"
    if mode == "DEMO" and not settings["features"].get("demo", True):
        await update.effective_message.reply_text("Demo trading is currently disabled by Admin.", )
        return
    if mode in {"PROP", "REAL"} and not settings.get("live_trading_enabled", False):
        await update.effective_message.reply_text("Live orders are still OFF in Admin settings. Admin must enable them before Prop or Real Auto Trade can run.", )
        return
    if mode not in {str(x).upper() for x in settings.get("auto_trade_modes_session", [])}:
        await update.effective_message.reply_text(f"Admin has not allowed {mode} in Auto Mode yet. Ask the Main Admin to configure it with /autotrade enable {mode}.")
        return
    credentials = await db.get_user_broker_credentials(user_id, mode)
    workspace = await db.get_workspace(user_id)
    if not credentials or (not is_admin(user_id) and (not workspace or workspace.get("status") != "active")):
        await update.effective_message.reply_text("Connect MT5 first with /addaccount, then turn Auto Trade ON.")
        return
    try:
        async with mt5_engine.account_session(user_id, mode):
            account = await mt5_engine.get_account_info()
        if not account:
            raise RuntimeError("MetaApi did not return account information.")
    except (RuntimeError, ValueError, PermissionError) as exc:
        await update.effective_message.reply_text(f"Connect MT5 first. Account check failed: {safe_error(exc)}", )
        return
    limit = await risk_manager.daily_trade_limit_state(user_id)
    if limit["auto_paused"]:
        await update.effective_message.reply_text("Auto Trade is paused until the next daily reset at 21:00 UTC.", )
        return
    await db.set_setting(f"user_auto_trade:{user_id}", True)
    await db.audit(user_id, "user_auto_trade_enabled", {"mode": mode, "risk_pct": await db.get_setting(f"user_risk_pct:{user_id}", settings.get("risk_per_trade_pct", 1.0))})
    await update.effective_message.reply_text(f"🟢 <b>Auto Trade is ON</b> · {mode}\nRisk choice: {float(await db.get_setting(f'user_risk_pct:{user_id}', settings.get('risk_per_trade_pct', 1.0))):.2f}%\nIt follows your selected mode whenever you change it with /trading. Your daily trade limit is {'ON' if limit['enabled'] else 'OFF'}.", parse_mode="HTML", )


def daily_trade_limit_keyboard(user_id: int, day_key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("✅ Continue today", callback_data=f"autolimit:continue:{user_id}:{day_key}"), InlineKeyboardButton("⏸️ Stop Auto Trade", callback_data=f"autolimit:stop:{user_id}:{day_key}")]])


async def daily_trade_limit_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    _, action, owner_id, day_key = query.data.split(":", 3)
    user_id = int(query.from_user.id)
    if user_id != int(owner_id) or day_key != risk_manager.user_trade_day_key():
        await query.edit_message_text("This daily-limit prompt expired or belongs to another user.")
        return
    if action == "continue":
        await db.set_setting(f"user_trade_limit_override:{user_id}:{day_key}", True)
        await db.set_setting(f"user_trade_limit_prompted:{user_id}:{day_key}", False)
        await db.audit(user_id, "daily_trade_limit_continued", {"day_key": day_key})
        await query.edit_message_text("Daily trade limit continued for today. Prop and account loss guards still apply.")
    elif action == "stop":
        await db.set_setting(f"user_auto_trade_paused:{user_id}:{day_key}", True)
        await db.set_setting(f"user_trade_limit_prompted:{user_id}:{day_key}", True)
        await db.audit(user_id, "daily_trade_limit_stopped_auto_trade", {"day_key": day_key})
        await query.edit_message_text("Auto Trade is paused until the next daily reset at 21:00 UTC. Your open positions are unchanged.")


async def disable_trading_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("Admin only.")
        return
    settings = await db.get_settings()
    settings["live_trading_enabled"] = False
    settings["auto_trade_enabled"] = False
    settings["auto_trade_modes_session"] = []
    await db.save_settings(settings)
    await db.set_setting("bot_paused", True)
    try:
        result = await trade_engine.close_all_positions(update.effective_user.id)
        for trader in await db.list_users(10000):
            await trade_engine.sync_user_trades(trader["user_id"])
        await db.audit(update.effective_user.id, "emergency_stop", {"source": "telegram", **result})
        await update.effective_message.reply_text(f"Emergency stop active. Scanning and new orders are paused. Closed {result['closed']} MT5 account positions; {result['failed']} failed. Review failed tickets in the Admin audit log and MT5.")
    except (RuntimeError, ValueError, PermissionError) as exc:
        await update.effective_message.reply_text(f"Emergency stop is active and new orders are blocked, but position closure needs review: {safe_error(exc)}")


async def pause_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("Admin only.")
        return
    await db.set_setting("bot_paused", True)
    await update.effective_message.reply_text("Signal scanning paused.")


async def resume_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("Admin only.")
        return
    await db.set_setting("bot_paused", False)
    await update.effective_message.reply_text("Signal scanning resumed.")


async def payout_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text("HamzzyFX does not pay trading profits. Withdraw through your broker or Prop firm using its official process. HamzzyFX subscriptions are separate from trading withdrawals.")


async def support_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    question = " ".join(context.args).strip()
    if not question:
        await update.effective_message.reply_text("Describe the issue after /support. The Main Admin can help with account access.")
        return
    try:
        answer = await ai_engine.ask_teacher("Support question: " + question, "english")
    except RuntimeError as exc:
        answer = f"AI support is off: {exc}. Ask the Admin for help."
    await update.effective_message.reply_text(answer)


async def journal_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not (await db.get_settings())["features"].get("journal", True):
        await update.effective_message.reply_text("Trade Journal is switched off by Admin.")
        return
    period = "weekly" if context.args and context.args[0].lower() == "weekly" else "daily"
    try:
        report = await journal_engine.build_journal(update.effective_user.id, period)
        win_rate = f"{report['win_rate']}%" if report['win_rate'] is not None else "—"
        await update.effective_message.reply_text(f"{period.title()} verified trade report · {report['trades']} trades · {win_rate} wins · Net P/L {report['net_pnl']:.2f}\nBest pair: {report['best_pair'] or '—'} · Weakest pair: {report['worst_pair'] or '—'}\n\n{report['advice']}")
    except RuntimeError as exc:
        await update.effective_message.reply_text(f"Journal unavailable: {safe_error(exc)}")


async def weeklyreport_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not (await db.get_settings())["features"].get("journal", True):
        await update.effective_message.reply_text("Trade Journal is switched off by Admin.")
        return
    report = await journal_engine.build_journal(update.effective_user.id, "weekly")
    win_rate = f"{report['win_rate']}%" if report['win_rate'] is not None else "—"
    await update.effective_message.reply_text(f"Weekly verified trade report · {report['trades']} trades · {win_rate} wins · Net P/L {report['net_pnl']:.2f}\nBest pair: {report['best_pair'] or '—'} · Weakest pair: {report['worst_pair'] or '—'}\n\n{report['advice']}")


async def streak_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not (await db.get_settings())["features"].get("journal", True):
        await update.effective_message.reply_text("Trade Journal is switched off by Admin.")
        return
    result = await journal_engine.discipline_streak(update.effective_user.id)
    await update.effective_message.reply_text(f"Discipline streak: {result['days']} day(s) · {result['badge']}\nStreaks use recorded Prop protection snapshots, not profits.")


async def newsfilter_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = [x.strip() for x in context.args]
    if is_main_admin(update.effective_user.id) and args and args[0].lower() in {"on", "off"}:
        settings = await db.get_settings()
        settings["news_filter_enabled"] = args[0].lower() == "on"
        await db.save_settings(settings)
        await db.set_setting("news_filter_override", False)
        await db.audit(update.effective_user.id, "admin_news_filter_changed", {"enabled": settings["news_filter_enabled"]})
        await update.effective_message.reply_text(f"Admin News Filter is {'ON' if settings['news_filter_enabled'] else 'OFF'}. Check /news for calendar freshness. Use /newsfilter USD EUR GBP to set personal alert currencies.")
        return
    key = f"news_filter:{update.effective_user.id}"
    currencies = [x.upper() for x in context.args]
    if currencies:
        allowed = {"USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD"}
        if set(currencies) - allowed:
            await update.effective_message.reply_text("Use currency codes such as /newsfilter USD EUR GBP.")
            return
        await db.set_setting(key, list(dict.fromkeys(currencies)))
    active = await db.get_setting(key, ["USD", "EUR", "GBP"])
    await update.effective_message.reply_text("News alert currencies: " + ", ".join(active) + "\nSet with /newsfilter USD EUR GBP.")


async def proprule_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_main_admin(update.effective_user.id):
        await update.effective_message.reply_text("Only the Main Admin can edit Prop rule templates.")
        return
    action = context.args[0].lower() if context.args else "list"
    if action == "list":
        rows = await prop_rules.list_rules()
        text = "Prop templates (values require checking against the purchased firm's rules):\n" + "\n".join(f"{r['firm']} | {r['plan']} | {r['phase']} · daily {r['rules'].get('daily_loss_pct')}% · max {r['rules'].get('max_loss_pct')}% · target {r['rules'].get('target_pct')}% · {'verified' if r.get('verified') else 'unverified'}" for r in rows[:60])
        await update.effective_message.reply_text(text + "\nEdit common fields with /proprule set firm|plan|phase|daily%|max%|target%|static/trailing/eod_trailing|news-before-min|news-after-min|risk-cap%|https-source|yes/no. Use /proprule json firm|plan|phase|{JSON}|https-source|yes/no to edit all rule fields; use null for no limit.")
        return
    if action == "json":
        fields = " ".join(context.args[1:]).split("|", 5)
        if len(fields) != 6:
            await update.effective_message.reply_text("Use /proprule json firm|plan|phase|{JSON}|https-source|yes/no")
            return
        try:
            firm, plan, phase = (x.strip() for x in fields[:3])
            rules = json.loads(fields[3].strip())
            if not isinstance(rules, dict):
                raise ValueError("Rules must be a JSON object.")
            verified = fields[5].strip().lower() == "yes"
            await prop_rules.save_rule(update.effective_user.id, firm, plan, phase, rules, fields[4].strip(), verified)
            await update.effective_message.reply_text(f"Saved full rule set for {firm} · {plan} · {phase}; existing account profiles will read it on their next Prop check. Verified: {'yes' if verified else 'no'}.")
        except (ValueError, TypeError) as exc:
            await update.effective_message.reply_text("Prop rule not saved: " + str(exc))
        return
    if action != "set":
        await update.effective_message.reply_text("Use /proprule list or /proprule set with pipe-separated fields.")
        return
    fields = " ".join(context.args[1:]).split("|")
    if len(fields) != 12:
        await update.effective_message.reply_text("Use /proprule set firm|plan|phase|daily%|max%|target%|static/trailing/eod_trailing|news-before-min|news-after-min|risk-cap%|https-source|yes/no")
        return
    try:
        firm, plan, phase = (x.strip() for x in fields[:3])
        def pct(value): return None if value.strip().lower() in {"none", "-"} else float(value)
        rules = {"daily_loss_pct": pct(fields[3]), "max_loss_pct": pct(fields[4]), "target_pct": pct(fields[5]), "max_loss_type": fields[6].strip().lower(), "news_before_minutes": int(fields[7]), "news_after_minutes": int(fields[8]), "trade_idea_risk_pct": pct(fields[9]), "news_action": "block", "hedging_allowed": False}
        source_url, verified = fields[10].strip(), fields[11].strip().lower() == "yes"
        if rules["news_before_minutes"] < 0 or rules["news_after_minutes"] < 0 or rules["news_before_minutes"] > 1440 or rules["news_after_minutes"] > 1440:
            raise ValueError("News pause minutes must be from 0 to 1440.")
        await prop_rules.save_rule(update.effective_user.id, firm, plan, phase, rules, source_url, verified)
        await update.effective_message.reply_text(f"Saved Prop template: {firm} · {plan} · {phase}. It will be read the next time linked accounts check Prop rules. Verification flag: {'yes' if verified else 'no'}.")
    except (ValueError, TypeError) as exc:
        await update.effective_message.reply_text("Prop rule not saved: " + str(exc))


async def scan_markets(context: ContextTypes.DEFAULT_TYPE) -> None:
    async with execution_leadership() as leader:
        if not leader:
            log.warning("Market scanner skipped: this process does not hold the Redis execution-leader lease.")
            return
        await _scan_markets_inner(context)


async def _scan_markets_inner(context: ContextTypes.DEFAULT_TYPE) -> None:
    app = context.application
    if app.bot_data.get("scan_lock"):
        return
    settings = await db.get_settings()
    if await db.get_setting("bot_paused", False) or not settings["features"].get("analysis", True):
        return
    now = time.monotonic()
    if now - app.bot_data.get("last_scan", 0) < int(settings.get("scan_interval_seconds", 60)):
        return
    app.bot_data["scan_lock"] = True
    app.bot_data["last_scan"] = now
    try:
        for user in await db.list_users(10000):
            user_id = int(user["user_id"])
            workspace = await db.get_workspace(user_id)
            if (not is_admin(user_id) and not await subscriptions.premium_active(user_id)) or (not workspace or workspace.get("status") != "active"):
                continue
            mode = str(user.get("preferred_mode", "DEMO")).upper()
            account = await db.get_user_broker_summary(user_id, mode)
            if not account:
                continue
            prefs = await db.get_user_preferences(user_id, settings["pairs"])
            for pair in prefs["active_pairs"]:
                try:
                    async with mt5_engine.account_session(user_id, mode):
                        result = await signals.analyze_pair(pair, include_ai=bool(settings["ai_for_free"] or settings["ai_for_premium"]), selected_strategies=prefs.get("strategies"), timezone_name=await db.get_user_timezone(user_id), account_mode=mode, account_user_id=user_id)
                except (RuntimeError, ValueError) as exc:
                    log.warning("MetaApi scan failed for workspace %s pair %s: %s", user_id, pair, safe_error(exc))
                    continue
                if result["side"] not in {"BUY", "SELL"} or result["core_score"] < float(settings["score_threshold"]):
                    continue
                signature = f"{user_id}:{result['side']}:{result['timeframe']}:{result['details'].get('patterns',{}).get(result['timeframe'],{}).get('as_of','')}"
                last_key = f"scan_notice_{user_id}_{pair}"
                if await db.get_setting(last_key, "") == signature:
                    continue
                await db.set_setting(last_key, signature)
                await voice.notify_user(app.bot, user_id, format_signal(result), category="trade_signal")
                if not await db.get_setting(f"user_auto_trade:{user_id}", False):
                    continue
                if settings.get("execution_mode") != "AUTO" or not settings.get("auto_trade_enabled") or not settings["features"].get("auto_trade"):
                    continue
                daily = await risk_manager.daily_trade_limit_state(user_id)
                if daily["auto_paused"]:
                    continue
                if daily["needs_confirmation"]:
                    prompt_key = f"user_trade_limit_prompted:{user_id}:{daily['day_key']}"
                    if not await db.get_setting(prompt_key, False):
                        await db.set_setting(prompt_key, True)
                        await voice.notify_user(app.bot, user_id, "⚠️ You don reach 2 trades today. Continue or Stop? Prop and account loss limits still apply.", category="trade_limit", reply_markup=daily_trade_limit_keyboard(user_id, daily["day_key"]))
                    continue
                mode = str(user.get("preferred_mode", "DEMO")).upper()
                if mode not in {"DEMO", "PROP", "REAL"}:
                    mode = "DEMO"
                allowed_modes = {str(x).upper() for x in settings.get("auto_trade_modes_session", [])}
                if mode not in allowed_modes:
                    continue
                if mode in {"PROP", "REAL"} and not settings.get("live_trading_enabled"):
                    continue
                try:
                    user_risk = float(await db.get_setting(f"user_risk_pct:{user_id}", settings.get("risk_per_trade_pct", 1.0)))
                    order = await trade_engine.open_trade(user_id, result["id"], mode, settings, risk_pct=user_risk, is_auto=True)
                    await voice.notify_user(app.bot, user_id, f"✅ AUTO-TRADE · {mode} · {result['pair']} {result['side']} · risk {user_risk:g}% · {order['volume']} lot · Ticket {order.get('ticket', order.get('trade_id'))}", category="trade_opened")
                except (RuntimeError, ValueError, PermissionError) as exc:
                    log.info("Auto %s blocked for workspace %s %s: %s", mode, user_id, pair, safe_error(exc))
    except Exception:
        log.exception("MetaApi scan cycle failed")
    finally:
        app.bot_data["scan_lock"] = False


async def notify_signal(app: Application, signal: dict) -> None:
    users = await db.list_users(10000)
    settings = await db.get_settings()
    if not settings["features"].get("push_alerts", True):
        return
    for user in users:
        user_id = user["user_id"]
        if not bool(await db.get_setting(f"user_notifications_enabled:{user_id}", True)):
            continue
        prefs = await db.get_user_preferences(user_id, settings["pairs"])
        if signal["pair"] not in prefs["active_pairs"]:
            continue
        currency_filter = await db.get_setting(f"news_filter:{user_id}", ["USD", "EUR", "GBP"])
        pair_currencies = {signal["pair"][:3], signal["pair"][3:6]} if len(signal["pair"]) >= 6 else set()
        if pair_currencies and not pair_currencies.intersection(currency_filter):
            continue
        premium = await subscriptions.premium_active(user_id)
        ai_allowed = bool(settings["ai_for_premium"] if premium else settings["ai_for_free"])
        outgoing = signal
        if premium and not ai_allowed:
            outgoing = {**signal, "score": signal["core_score"], "ai_score": 0, "details": {**signal["details"], "ai": {"status": "OFF (80% Score)", "score": 0, "out_of": 20}}}
        if premium and outgoing["score"] < float(settings.get("premium_signal_threshold", 85) if ai_allowed else settings["score_threshold"]):
            continue
        if not premium and user_id not in ADMIN_IDS:
            allowed = settings["pairs"][:int(settings["free_pairs_limit"])]
            if signal["pair"] not in allowed:
                continue
            if (signal["score"] if ai_allowed else signal["core_score"]) < float(settings["score_threshold"]):
                continue
            # Free signal access is delayed and then checked again against a fresh MT5 analysis.
            app.job_queue.run_once(delayed_signal, when=int(settings["free_signal_delay_minutes"] * 60), data={"user_id": user_id, "pair": signal["pair"], "signal_id": signal["id"]}, name=f"free-signal-{user_id}-{signal['id']}")
            continue
        try:
            keyboard = trade_keyboard(outgoing["id"], outgoing["side"]) if (premium or user_id in ADMIN_IDS) and settings.get("execution_mode", "AUTO") == "AUTO" else None
            await voice.notify_user(app.bot, user_id, format_signal(outgoing), category="trade_signal", reply_markup=keyboard)
        except Exception as exc:
            log.info("Signal notification failed for Telegram user %s: %s", user_id, safe_error(exc))


async def ai_chat_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if not message or not user or not message.text or message.text.startswith("/"):
        return
    chat = update.effective_chat
    if chat and chat.type not in {"private"}:
        return
    question = message.text.strip()
    if not question:
        return
    await db.upsert_user(user.id, user.username, user.first_name or "")
    if not await db.get_setting(f"teacher_active:{user.id}", False):
        await message.reply_text("Use /help for commands. To speak with AI, use /teacher.", )
        return
    if not is_admin(user.id) and not await subscriptions.premium_active(user.id):
        await db.set_setting(f"teacher_active:{user.id}", False)
        await message.reply_text("🔒 AI Teacher requires Premium. Use /premium to review plans.")
        return
    try:
        answer = await ai_engine.ask_teacher(question, "pidgin")
        await message.reply_text(answer)
    except RuntimeError:
        await message.reply_text("AI OFF for now. HamzzyFX core analysis remains available.")


async def delayed_signal(context: ContextTypes.DEFAULT_TYPE) -> None:
    data = context.job.data
    try:
        settings = await db.get_settings()
        mode = str((await db.get_user(data["user_id"]) or {}).get("preferred_mode", "DEMO")).upper()
        async with mt5_engine.account_session(data["user_id"], mode):
            result = await signals.analyze_pair(data["pair"], save=False, include_ai=bool(settings["ai_for_free"]), account_mode=mode, account_user_id=data["user_id"])
        result_score = result["score"] if settings["ai_for_free"] else result["core_score"]
        if result["side"] != "WAIT" and result_score >= float(settings["score_threshold"]):
            await voice.notify_user(context.bot, data["user_id"], f"Delayed free signal ({settings['free_signal_delay_minutes']}-minute refresh):\n" + format_signal(result), category="trade_signal")
    except (RuntimeError, ValueError):
        return


async def daily_news(context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    channel = __import__("os").getenv("NEWS_CHAT_ID", "").strip()
    if not settings["features"].get("news") or not channel:
        return
    events = await news_engine.get_events(24, ["USD", "EUR", "GBP"])
    text = "Daily economic news: " + ("\n".join(f"{x['currency']} · {x['impact']} · {x['title']} · {x['event_at']}" for x in events[:20]) if events else "No high-impact events are configured for today.")
    await context.bot.send_message(channel, text)


async def refresh_news_feed(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        finnhub = await news_engine.refresh_finnhub_news()
        if finnhub.get("error"):
            log.warning("Finnhub news update: %s", finnhub["error"])
        if finnhub.get("backup_active"):
            if not await db.get_setting("news_backup_alert_active", False):
                for admin_id in ADMIN_IDS:
                    try:
                        await voice.notify_user(context.bot, admin_id, "Finnhub primary key failed three or more times. News headlines are using the encrypted backup key; the calendar remains fail-open.", category="admin_alert")
                    except Exception as exc:
                        log.warning("Could not deliver news backup alert: %s", safe_error(exc))
                await db.set_setting("news_backup_alert_active", True)
        elif await db.get_setting("news_backup_alert_active", False):
            await db.set_setting("news_backup_alert_active", False)
        await news_engine.import_configured_feed()
    except Exception as exc:
        log.warning("Configured news feed refresh failed: %s", safe_error(exc))


async def weekly_reports(context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    if not settings["features"].get("journal", True):
        return
    for user in await db.list_users(10000):
        if not await subscriptions.premium_active(user["user_id"]):
            continue
        timezone_name = await db.get_user_timezone(user["user_id"])
        local_now = datetime.now(ZoneInfo(timezone_name))
        if local_now.weekday() != 6 or local_now.hour != 20:
            continue
        sent_key = f"weekly_report_sent:{user['user_id']}:{local_now.date().isoformat()}"
        if await db.get_setting(sent_key, False):
            continue
        try:
            report = await journal_engine.build_journal(user["user_id"], "weekly")
            await context.bot.send_message(user["user_id"], f"Your weekly HamzzyFX review · {report['trades']} completed trades · {report['win_rate'] if report['win_rate'] is not None else '—'}% wins · Net {report['net_pnl']:.2f}\nBest pair: {report['best_pair'] or '—'}\n\n{report['advice']}\n\nReport time: {local_now:%Y-%m-%d %H:%M} {timezone_name} ({local_now.astimezone(timezone.utc):%H:%M UTC})")
            await db.set_setting(sent_key, True)
        except Exception as exc:
            log.info("Weekly report failed for user %s: %s", user["user_id"], safe_error(exc))


async def risk_watchdog(context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    try:
        await trade_engine.manage_positions(settings)
    except Exception as exc:
        log.info("MetaApi position maintenance waiting: %s", safe_error(exc))
    for account_user in await db.list_users(10000):
        owner_id = int(account_user["user_id"])
        for linked in await db.list_user_broker_accounts(owner_id):
            mode = linked["mode"]
            try:
                async with mt5_engine.account_session(owner_id, mode):
                    status = await risk_manager.account_risk_status(settings, owner_id) if mode != "PROP" else None
                    prop = await risk_manager.get_prop_status(owner_id) if mode == "PROP" else None
                if status and status.get("health") != "HEALTHY":
                    key = f"risk_notice:{owner_id}:{mode}:{datetime.now(timezone.utc).date().isoformat()}:{status['health']}"
                    if not await db.get_setting(key, False):
                        await voice.notify_user(context.bot, owner_id, f"🛡 {mode} account protection {status['health']} · Daily loss {status['daily_loss']:.2f}/{status['daily_limit']:.2f} · Drawdown {status['drawdown']:.2f}/{status['max_drawdown_limit']:.2f}. New orders stop at configured limits.", category="risk_alert")
                        await db.set_setting(key, True)
                if prop and prop.get("health") in {"WARNING", "BREACHED", "STOPPED"}:
                    key = f"prop_notice:{owner_id}:{datetime.now(timezone.utc).date().isoformat()}:{prop['health']}"
                    if not await db.get_setting(key, False):
                        await voice.notify_user(context.bot, owner_id, f"⚠️ Prop protection {prop['health']} · Daily remaining {prop['daily_remaining']} · Max-loss remaining {prop['max_remaining']}.", category="risk_alert")
                        await db.set_setting(key, True)
            except Exception as exc:
                log.info("Workspace risk check failed for user %s mode %s: %s", owner_id, mode, safe_error(exc))


async def post_init(application: Application) -> None:
    await db.init_db()
    application.bot_data["bot_username"] = (await application.bot.get_me()).username
    await application.bot.set_my_commands([BotCommand(command=name, description=description) for name, description in COMMANDS])
    news_status = await news_engine.refresh_finnhub_news(force=True)
    if news_status.get("error"):
        log.info("Finnhub startup refresh: %s", news_status["error"])
    if application.job_queue:
        application.job_queue.run_repeating(scan_markets, interval=15, first=10, name="metaapi-market-scanner")
        application.job_queue.run_repeating(risk_watchdog, interval=30, first=25, name="metaapi-risk-watchdog")
        application.job_queue.run_repeating(refresh_news_feed, interval=120, first=0, name="news-feed-refresh")
        app_tz = ZoneInfo(TIMEZONE)
        application.job_queue.run_daily(daily_news, time=local_time(hour=7, minute=0, tzinfo=app_tz), name="daily-news")
        application.job_queue.run_repeating(weekly_reports, interval=60, first=5, name="weekly-user-reports")


async def post_shutdown(application: Application) -> None:
    await mt5_engine.shutdown()


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Telegram update failed", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        await update.effective_message.reply_text("The request failed. Your MT5 account was not changed unless an order confirmation was returned.")


def build_application(token: str | None = None) -> Application:
    token = token or BOT_TOKEN
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing. Copy .env.example and set the token from BotFather.")
    app = ApplicationBuilder().token(token).post_init(post_init).post_shutdown(post_shutdown).build()
    handlers = {
        "start": start, "help": help_command, "menu": help_command,
        "addaccount": addaccount_command, "account": account_command,
        "status": status_command, "signal": signal_command, "signals": signals_command,
        "pair": pair_command, "timeframe": timeframe_command, "strategy": strategy_command,
        "backtest": backtest_command, "copytrade": copytrade_command,
        "demo": demo_command, "setprop": setprop_command, "propstatus": propstatus_command,
        "propfirms": propfirms_command, "checkfirm": checkfirm_command,
        "bestpair": bestpair_command, "journal": journal_command,
        "weeklyreport": weeklyreport_command, "streak": streak_command,
        "payout": payout_command, "newsfilter": newsfilter_command, "proprule": proprule_command, "execution": execution_command,
        "learn": learn_command, "quiz": quiz_command,
        "positions": positions_command, "execute": execute_signal_command,
        "close": close_position_command, "halfclose": halfclose_command, "breakeven": breakeven_command,
        "trading": trading_command, "risk": risk_command, "news": news_command, "autotrade": auto_trade_command,
        "teacher": teacher_command, "exit": exit_teacher_command, "voice": voice_command,
        "autorisk": auto_risk_command,
        "premium": premium_command, "support": support_command,
        "admin": admin_command, "grant": grant_command, "enabletrading": enable_trading_command,
        "disabletrading": disable_trading_command, "pause": pause_command, "resume": resume_command,
        "cancel": cancel_account_setup,
    }
    for name, handler in handlers.items():
        app.add_handler(CommandHandler(name, handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, account_setup_text), group=-1)
    app.add_handler(CallbackQueryHandler(user_preference_callback, pattern=r"^userpref:(pair|tf):"))
    app.add_handler(CallbackQueryHandler(signal_flow_callback, pattern=r"^flow:"))
    app.add_handler(CallbackQueryHandler(prop_setup_callback, pattern=r"^propset:"))
    app.add_handler(CallbackQueryHandler(daily_trade_limit_callback, pattern=r"^autolimit:"))
    app.add_handler(CallbackQueryHandler(callback_trade, pattern=r"^trade:\d+:(DEMO|REAL|PROP)$"))
    app.add_handler(CallbackQueryHandler(callback_mode, pattern=r"^mode:(DEMO|REAL|PROP)$"))
    app.add_handler(CallbackQueryHandler(callback_lesson, pattern=r"^learn:"))
    app.add_handler(CallbackQueryHandler(callback_quiz, pattern=r"^quiz:"))
    app.add_handler(MessageHandler(filters.TEXT, subscription_gate), group=-2)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, signal_text_handler), group=0)
    app.add_error_handler(error_handler)
    return app


async def subscription_gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if not message or not user or not message.text:
        return
    if is_admin(user.id):
        return
    text = message.text.strip()
    if text.startswith("/"):
        command = text[1:].split()[0].split("@")[0].lower()
        if command in {"start", "menu", "premium", "subscribe", "mypremium", "help", "support", "app", "cancel", "autotrade", "autorisk"}:
            return
    elif text in {"🟣 Premium", "🟢 Subscribe", "❓ Help", "🟢 Auto Trade ON", "🔴 Auto Trade OFF"}:
        return
    elif await subscriptions.premium_active(user.id):
        return
    await message.reply_text("🔒 <b>You are not subscribed yet.</b>\n━━━━━━━━━━━━━━━━━━\nUse /premium to view plans, /subscribe to request access, or /help for support.", parse_mode="HTML")
    raise ApplicationHandlerStop


def main() -> None:
    application = build_application()
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()

