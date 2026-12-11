"""Compatibility adapter kept for existing strategy modules; execution is MetaApi only."""
from trader import account_session, calc_profit, close_position, get_account_info, get_candles, get_deal_history, get_market_book, get_positions, get_quote, get_symbol_spec, modify_position, place_order, reconnect, shutdown

__all__ = ["account_session", "calc_profit", "close_position", "get_account_info", "get_candles", "get_deal_history", "get_market_book", "get_positions", "get_quote", "get_symbol_spec", "modify_position", "place_order", "reconnect", "shutdown"]
