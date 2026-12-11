from backend.backtest_engine import (
    adverse_fill_price,
    commission_cost,
    estimate_spread_points,
    spread_for_candle,
    swap_cost,
)


def test_commission_is_charged_per_lot_round_turn():
    assert commission_cost(7.0, 0.5) == 3.5
    assert commission_cost(7.0, 1.0) == 7.0


def test_swap_is_directional_and_only_for_overnights():
    assert swap_cost(-2.5, 1.25, "BUY", 2, 0.5) == -2.5
    assert swap_cost(-2.5, 1.25, "SELL", 2, 0.5) == 1.25
    assert swap_cost(-2.5, 1.25, "BUY", 0, 1.0) == 0


def test_slippage_is_adverse_for_entries_and_exits():
    assert adverse_fill_price("BUY", 1.1, "entry", 0.0002, 0.0001) == 1.1003
    assert adverse_fill_price("SELL", 1.1, "entry", 0.0002, 0.0001) == 1.0999
    assert adverse_fill_price("BUY", 1.1, "exit", 0.0002, 0.0001) == 1.0999
    assert adverse_fill_price("SELL", 1.1, "exit", 0.0002, 0.0001) == 1.1003


def test_historical_spread_preferred_and_estimate_is_labeled():
    candle = {"time": 1_796_000_000, "open": 1.1, "high": 1.1002, "low": 1.0999, "close": 1.1001}
    spread, source = spread_for_candle("EURUSD", {**candle, "spread_points": 18}, 0.00001, "15m")
    assert spread == 0.00018 and source == "HISTORICAL"
    estimated, source = spread_for_candle("EURUSD", candle, 0.00001, "15m")
    assert estimated > 0 and source == "ESTIMATED"


def test_session_and_volatility_change_estimated_spread():
    calm_london = {"time": 1_796_000_000, "close": 1.1, "high": 1.1001, "low": 1.0999}
    volatile_asia = {"time": 1_796_010_800, "close": 1.1, "high": 1.102, "low": 1.098}
    assert estimate_spread_points("EURUSD", volatile_asia, 0.00001, "15m") > estimate_spread_points("EURUSD", calm_london, 0.00001, "15m")
