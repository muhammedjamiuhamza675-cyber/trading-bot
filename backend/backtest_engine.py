from __future__ import annotations

from datetime import datetime, timezone
import math

from . import analysis_engine, mt5_engine, strategy_engine

TIMEFRAME_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400}


def pip_size_for(pair: str, point: float, digits: int) -> float:
    return point * (10 if digits in {3, 5} else 1) if point > 0 else (0.01 if "JPY" in pair or "XAU" in pair else 0.0001)


def estimate_spread_points(pair: str, candle: dict, point: float, timeframe: str) -> float:
    """Session/volatility estimate for feeds that don't include historical spread."""
    base = {"XAU": 28.0, "BTC": 180.0, "ETH": 120.0}.get(pair[:3], 12.0)
    stamp = int(candle.get("time", 0))
    hour = datetime.fromtimestamp(stamp, timezone.utc).hour if stamp else 12
    # Wider around rollover/quiet Asia; tighter through London/New York overlap.
    session_factor = 1.45 if hour in {21, 22, 23, 0, 1, 2, 3, 4, 5} else 0.88 if 12 <= hour <= 16 else 1.0
    close = max(abs(float(candle.get("close", 0))), point)
    candle_range = max(0.0, float(candle.get("high", close)) - float(candle.get("low", close)))
    volatility_factor = max(0.75, min(2.5, 0.85 + (candle_range / close) * 250))
    return round(max(1.0, base * session_factor * volatility_factor), 2)


def spread_for_candle(pair: str, candle: dict, point: float, timeframe: str) -> tuple[float, str]:
    for key in ("spread_points", "spreadPoints", "spread"):
        value = candle.get(key)
        if value is None:
            continue
        try:
            value = float(value)
            if value >= 0:
                # `spread` is conventionally points in MT5 rate records; explicit price fields are handled below.
                return value * point, "HISTORICAL"
        except (TypeError, ValueError):
            continue
    for key in ("spread_price", "spreadPrice"):
        try:
            value = float(candle[key])
            if value >= 0:
                return value, "HISTORICAL"
        except (KeyError, TypeError, ValueError):
            pass
    return estimate_spread_points(pair, candle, point, timeframe) * point, "ESTIMATED"


def adverse_fill_price(side: str, price: float, action: str, spread: float, slippage: float) -> float:
    """Prices are treated as bid OHLC: buys enter at ask; sells exit at ask."""
    if action == "entry":
        return price + spread + slippage if side == "BUY" else price - slippage
    return price - slippage if side == "BUY" else price + spread + slippage


def swap_cost(swap_long: float, swap_short: float, side: str, overnight_count: int, volume: float = 1.0) -> float:
    return (swap_long if side == "BUY" else swap_short) * overnight_count * volume


def commission_cost(commission_per_lot: float, volume: float = 1.0) -> float:
    """Configured commission is round-turn account currency per lot."""
    return max(0.0, float(commission_per_lot)) * max(0.0, float(volume))


def _metrics(trades: list[dict]) -> dict:
    equity = peak = max_dd = 0.0
    for trade in trades:
        equity += trade["r"]
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    wins = sum(t["r"] > 0 for t in trades)
    gross_profit = sum(t["r"] for t in trades if t["r"] > 0)
    gross_loss = -sum(t["r"] for t in trades if t["r"] < 0)
    return {
        "trade_count": len(trades), "wins": wins, "losses": len(trades) - wins,
        "win_rate": round(100 * wins / len(trades), 1) if trades else None,
        "profit_r": round(sum(t["r"] for t in trades), 2),
        "max_drawdown_r": round(max_dd, 2),
        "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss else (None if not gross_profit else "∞"),
        "trades": trades[-100:],
    }


def _resolve_trade(candles: list[dict], start: int, side: str, signal_analysis: dict, pip_size: float,
                   settings: dict, pair: str, timeframe: str, point: float, realistic: bool,
                   costs: dict, pip_value: float) -> dict | None:
    # Candle timestamps mark candle open. Use the first candle open after signal close + latency.
    signal_close_time = int(candles[start]["time"]) + TIMEFRAME_SECONDS[timeframe]
    delay_ms = int(costs.get("latency_ms", 1000)) if realistic else 0
    desired_time = signal_close_time + (delay_ms + 999) // 1000
    entry_index = next((i for i in range(start + 1, len(candles)) if int(candles[i]["time"]) >= desired_time), None)
    if entry_index is None:
        return None
    entry_bar = candles[entry_index]
    spread_entry, source = spread_for_candle(pair, entry_bar, point, timeframe) if realistic else (0.0, "IDEAL")
    slip = max(0.0, float(costs.get("slippage_pips", 0))) * pip_size if realistic else 0.0
    raw_entry = float(entry_bar["open"])
    entry = adverse_fill_price(side, raw_entry, "entry", spread_entry, slip)
    levels = analysis_engine.build_levels(side, entry, signal_analysis, pip_size=pip_size, settings=settings)
    stop, target = float(levels["stop_loss"]), float(levels["take_profit"])
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    exit_index = min(entry_index + 50, len(candles) - 1)
    raw_exit = float(candles[exit_index]["close"])
    exit_reason = "time"
    for future_index in range(entry_index, min(entry_index + 51, len(candles))):
        candle = candles[future_index]
        spread_exit, exit_source = spread_for_candle(pair, candle, point, timeframe) if realistic else (0.0, "IDEAL")
        low, high = float(candle["low"]), float(candle["high"])
        if side == "BUY":
            if low <= stop:
                raw_exit, exit_index, exit_reason = stop, future_index, "stop"
                break
            if high >= target:
                raw_exit, exit_index, exit_reason = target, future_index, "target"
                break
        else:
            # Short exit is an ask; spread can trigger the stop/target before bid OHLC reaches the level.
            if high + spread_exit >= stop:
                raw_exit, exit_index, exit_reason = stop, future_index, "stop"
                break
            if low + spread_exit <= target:
                raw_exit, exit_index, exit_reason = target, future_index, "target"
                break
    spread_exit, exit_source = spread_for_candle(pair, candles[exit_index], point, timeframe) if realistic else (0.0, "IDEAL")
    # Triggered stop/target levels already represent the executable quote side;
    # only market-close fills need to add the ask spread for a short position.
    exit_price = raw_exit + slip if side == "SELL" and exit_reason in {"stop", "target"} else adverse_fill_price(side, raw_exit, "exit", spread_exit, slip)
    gross_cash = ((exit_price - entry) if side == "BUY" else (entry - exit_price)) / pip_size * pip_value
    risk_cash = risk / pip_size * pip_value
    overnight = max(0, (datetime.fromtimestamp(int(candles[exit_index]["time"]), timezone.utc).date() - datetime.fromtimestamp(int(entry_bar["time"]), timezone.utc).date()).days)
    commission = commission_cost(float(costs.get("commission_per_lot", 0))) if realistic else 0.0
    swap = swap_cost(float(costs.get("swap_long_per_lot", 0)), float(costs.get("swap_short_per_lot", 0)), side, overnight) if realistic else 0.0
    net_cash = gross_cash - commission + swap
    net_r = net_cash / risk_cash if risk_cash else 0.0
    return {
        "side": side, "entry_time": entry_bar["time"], "exit_time": candles[exit_index]["time"],
        "entry": round(entry, 8), "exit": round(exit_price, 8), "exit_reason": exit_reason,
        "gross_r": round(gross_cash / risk_cash, 4) if risk_cash else 0,
        "commission": round(commission, 4), "swap": round(swap, 4),
        "overnight_nights": overnight, "net_profit_per_lot": round(net_cash, 4), "r": round(net_r, 4),
        "spread_source": source if source == "ESTIMATED" or exit_source == "ESTIMATED" else "HISTORICAL",
        "core_score": round(float(costs.get("core_score", 0)), 1),
    }


async def run_backtest(pair: str, timeframe: str, bars: int, settings: dict, costs: dict | None = None, selected_strategies: list[str] | None = None) -> dict:
    pair, timeframe = pair.strip().upper(), timeframe.lower()
    if pair not in settings["pairs"] or timeframe not in settings["timeframes"]:
        raise ValueError("Choose an enabled MT5 pair and timeframe.")
    bars = max(100, min(int(bars), 1000))
    candles = await mt5_engine.get_candles(pair, timeframe, bars, settings)
    if len(candles) < 100:
        raise ValueError("At least 100 historical candles are required for a replay.")
    spec = await mt5_engine.get_symbol_spec(pair, settings)
    quote = await mt5_engine.get_quote(pair, settings)
    point, digits = float(spec.get("point", quote.get("point", 0))), int(spec.get("digits", quote.get("digits", 5)))
    pip_size = pip_size_for(pair, point, digits)
    cfg = costs or {}
    defaults = settings.get("backtest_costs", {})
    symbol_cfg = defaults.get(pair, {})
    cfg = {**defaults.get("default", {}), **symbol_cfg, **cfg}
    cfg.setdefault("commission_per_lot", 7.0)
    cfg.setdefault("swap_long_per_lot", float(spec.get("swap_long", 0) or 0))
    cfg.setdefault("swap_short_per_lot", float(spec.get("swap_short", 0) or 0))
    cfg.setdefault("slippage_pips", 1.5 if pair.startswith("XAU") else 0.75 if pair.startswith("EURUSD") else 1.0)
    cfg.setdefault("latency_ms", 1000)
    cfg.setdefault("pip_value_per_lot", 0.0)
    cfg["commission_per_lot"] = max(0.0, min(10000.0, float(cfg["commission_per_lot"])))
    cfg["slippage_pips"] = max(0.0, min(100.0, float(cfg["slippage_pips"])))
    cfg["latency_ms"] = max(500, min(2000, int(cfg["latency_ms"])))
    pip_value = float(cfg["pip_value_per_lot"])
    if pip_value <= 0:
        tick_size, tick_value = float(spec.get("trade_tick_size", point)), float(spec.get("trade_tick_value", 0))
        pip_value = tick_value * pip_size / tick_size if tick_size > 0 and tick_value > 0 else (1.0 if pair.startswith("XAU") else 10.0 if pair.startswith("EURUSD") else 1.0)
    pip_value = max(0.0001, min(1000000.0, pip_value))
    cfg["pip_value_per_lot"] = pip_value

    htf_name = "1h" if timeframe in {"5m", "15m", "30m", "4h"} else None
    htf_candles = await mt5_engine.get_candles(pair, htf_name, min(1000, max(120, bars // max(1, 3600 // TIMEFRAME_SECONDS[timeframe]) + 120)), settings) if htf_name else []
    if htf_name and len(htf_candles) < 60:
        raise ValueError("Multi-timeframe replay needs at least 60 closed H1 candles.")
    trades = {"ideal": [], "realistic": []}
    index = 60
    while index < len(candles) - 2:
        window = candles[index - 59:index + 1]
        try:
            technical = analysis_engine.analyze_timeframe(window)
            analysis_set = {timeframe: technical}
            signal_close = int(candles[index]["time"]) + TIMEFRAME_SECONDS[timeframe]
            if htf_name:
                closed = [c for c in htf_candles if int(c["time"]) + TIMEFRAME_SECONDS[htf_name] <= signal_close]
                if len(closed) >= 60:
                    analysis_set[htf_name] = analysis_engine.analyze_timeframe(closed[-200:])
                else:
                    index += 1
                    continue
            core = analysis_engine.score_multi_timeframe(analysis_set, settings["core_weights"])
            strategy_candles = {timeframe: window}
            if htf_name and analysis_set.get(htf_name):
                strategy_candles[htf_name] = closed[-200:]
            active_strategies = selected_strategies if selected_strategies is not None else settings.get("strategy_defaults", {})
            strategy_result = strategy_engine.evaluate(analysis_set, strategy_candles, active_strategies, pair)
        except ValueError:
            index += 1
            continue
        side = core["side"]
        if side == "WAIT" or strategy_result["side"] != side or core["core_score"] < float(settings["score_threshold"]):
            index += 1
            continue
        cfg["core_score"] = core["core_score"]
        ideal = _resolve_trade(candles, index, side, technical, pip_size, settings, pair, timeframe, point, False, cfg, pip_value)
        realistic = _resolve_trade(candles, index, side, technical, pip_size, settings, pair, timeframe, point, True, cfg, pip_value)
        if ideal and realistic:
            trades["ideal"].append(ideal)
            trades["realistic"].append(realistic)
            index = max(candles.index(next(c for c in candles if c["time"] == realistic["exit_time"])) + 1, index + 1)
        else:
            index += 1
    ideal_metrics, real_metrics = _metrics(trades["ideal"]), _metrics(trades["realistic"])
    estimated = sum(t["spread_source"] == "ESTIMATED" for t in trades["realistic"])
    return {
        "pair": pair, "symbol": quote["symbol"], "timeframe": timeframe,
        "multi_timeframe": {"entry": timeframe, "confirmation": htf_name or "none", "lookahead": False},
        "bars_loaded": len(candles), "spread_mode": "estimated" if estimated else "historical",
        "strategies": selected_strategies if selected_strategies is not None else settings.get("strategy_defaults", {}),
        "estimated_spread_trades": estimated,
        "cost_assumptions": {k: cfg[k] for k in ("commission_per_lot", "swap_long_per_lot", "swap_short_per_lot", "slippage_pips", "latency_ms")},
        "pip_value_per_lot": round(pip_value, 4),
        "ideal": ideal_metrics, "realistic": real_metrics,
        "trade_count": real_metrics["trade_count"], "trades": real_metrics["trades"],
        "limitations": "Backtest is estimate, not guarantee. Realistic mode includes costs. Historical spread is used when present; otherwise spread is estimated by UTC session and candle volatility. Latency is approximated with candle resolution, so a 500–2000 ms delay may fill at a later candle open. Swap/commission depend on configured broker rates. Past results do not predict live outcomes.",
    }
