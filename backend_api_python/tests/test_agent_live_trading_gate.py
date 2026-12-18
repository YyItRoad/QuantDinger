from contextlib import nullcontext
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask

from app.routes.agent_v1 import quick_trade


def test_agent_live_trading_requires_global_live_execution(monkeypatch):
    monkeypatch.setenv("AGENT_LIVE_TRADING_ENABLED", "true")
    monkeypatch.setattr(quick_trade, "is_live_trading_enabled", lambda: False)

    assert quick_trade._live_trading_kill_switch() is False


def test_agent_live_trading_requires_agent_switch(monkeypatch):
    monkeypatch.setenv("AGENT_LIVE_TRADING_ENABLED", "false")
    monkeypatch.setattr(quick_trade, "is_live_trading_enabled", lambda: True)

    assert quick_trade._live_trading_kill_switch() is False


def test_agent_live_trading_is_enabled_only_when_both_switches_are_on(monkeypatch):
    monkeypatch.setenv("AGENT_LIVE_TRADING_ENABLED", "true")
    monkeypatch.setattr(quick_trade, "is_live_trading_enabled", lambda: True)

    assert quick_trade._live_trading_kill_switch() is True


@pytest.fixture
def market_order(monkeypatch):
    from app.services.live_trading import execution_lock
    from app.services.quick_trade import credentials

    monkeypatch.setattr(quick_trade, "market_allowed", lambda _: True)
    monkeypatch.setattr(quick_trade, "instrument_allowed", lambda _: True)
    monkeypatch.setattr(quick_trade, "with_idempotency", lambda _: nullcontext(None))
    monkeypatch.setattr(quick_trade, "paper_only", lambda: False)
    monkeypatch.setattr(quick_trade, "_live_trading_kill_switch", lambda: True)
    monkeypatch.setattr(quick_trade, "current_user_id", lambda: 7)
    monkeypatch.setattr(quick_trade, "current_token", lambda: {"id": 2})
    monkeypatch.setattr(quick_trade, "record_completed_job", Mock())
    monkeypatch.setattr(execution_lock, "trade_execution_lock", lambda _: nullcontext())
    mocks = SimpleNamespace()
    mocks.credential = Mock(return_value={"exchange_id": "binance"})
    mocks.submit = Mock(return_value={"status": "filled"})
    mocks.quote = Mock(return_value={"price": 3732.99, "source": "ticker"})
    mocks.candles = Mock(return_value=[])
    mocks.reserve = Mock(return_value=(True, {}))
    mocks.finish = Mock()
    monkeypatch.setattr(credentials, "build_exchange_config", mocks.credential)
    monkeypatch.setattr(quick_trade._kline, "get_realtime_price", mocks.quote)
    monkeypatch.setattr(quick_trade._kline, "get_kline", mocks.candles)
    monkeypatch.setattr(quick_trade, "_place_live_order", mocks.submit)
    monkeypatch.setattr(quick_trade, "_reserve_live_notional", mocks.reserve)
    monkeypatch.setattr(quick_trade, "_finish_live_notional", mocks.finish)

    def place(**overrides):
        body = {
            "market": "Crypto", "symbol": "XAU/USDT", "side": "sell",
            "market_type": "swap", "order_type": "market", "qty": 0.0026788,
            "credential_id": 1, "leverage": 1, "entry_reason": "Simulated setup",
        }
        body.update(overrides)
        app = Flask(__name__)
        with app.test_request_context(method="POST", json=body):
            return app.make_response(unwrap(quick_trade.place_order)())

    return place, mocks


@pytest.mark.parametrize("symbol", ["XAU/USDT", "XAG/USDT"])
def test_live_market_order_uses_actual_perpetual_price(market_order, symbol):
    place, mocks = market_order
    instrument_id = symbol.replace("/", "")

    response = place(symbol=symbol)

    assert response.status_code == 200, response.get_json()
    mocks.credential.assert_called_once_with(1, 7)
    mocks.quote.assert_called_once_with(
        market="Crypto", symbol=symbol, exchange_id="binance", market_type="swap",
        instrument_id=instrument_id, exact_product=True, force_refresh=True,
    )
    mocks.candles.assert_not_called()
    mocks.reserve.assert_called_once_with(pytest.approx(0.0026788 * 3732.99))
    mocks.finish.assert_called_once_with("executed")
    mocks.submit.assert_called_once()
    assert mocks.submit.call_args.kwargs["body"]["symbol"] == symbol
    assert mocks.submit.call_args.kwargs["body"]["market_type"] == "swap"
    assert mocks.submit.call_args.kwargs["credential_config"] is mocks.credential.return_value


@pytest.mark.parametrize("price, source", [(0, "unknown"), (float("nan"), "ticker"), (3732.99, "kline_1d")])
def test_live_market_order_rejects_unusable_price(market_order, price, source):
    place, mocks = market_order
    mocks.quote.return_value = {"price": price, "source": source}

    response = place()

    assert response.status_code == 400
    assert "A current market price is required" in response.get_json()["message"]
    mocks.quote.assert_called_once()
    mocks.candles.assert_not_called()
    mocks.reserve.assert_not_called()
    mocks.submit.assert_not_called()


def test_live_market_order_rejects_conflicting_symbol_before_price(market_order):
    place, mocks = market_order

    assert place(symbol="XAU/USDT@binance:spot").status_code == 400
    for operation in (mocks.quote, mocks.candles, mocks.reserve, mocks.submit):
        operation.assert_not_called()


def test_live_market_order_rejects_unowned_credential_before_price(market_order):
    place, mocks = market_order
    mocks.credential.side_effect = ValueError("Credential not found or access denied")

    assert place().status_code == 400
    for operation in (mocks.quote, mocks.candles, mocks.reserve, mocks.submit):
        operation.assert_not_called()


def test_live_market_order_still_rejects_notional_cap(market_order):
    place, mocks = market_order
    mocks.reserve.return_value = (False, {"reason": "max_order_notional"})

    assert place().status_code == 403
    mocks.quote.assert_called_once()
    mocks.candles.assert_not_called()
    mocks.reserve.assert_called_once_with(pytest.approx(0.0026788 * 3732.99))
    mocks.finish.assert_not_called()
    mocks.submit.assert_not_called()


def test_live_limit_order_uses_limit_price_without_quote(market_order):
    place, mocks = market_order

    assert place(order_type="limit", limit_price=3700).status_code == 200
    mocks.reserve.assert_called_once_with(pytest.approx(0.0026788 * 3700))
    for operation in (mocks.credential, mocks.quote, mocks.candles):
        operation.assert_not_called()
    mocks.submit.assert_called_once()


@pytest.mark.parametrize(
    "min_qty, expected",
    [("0.003", "below step/minQty"), ("0.001", "below MIN_NOTIONAL")],
)
def test_binance_xau_market_order_checks_normalized_quantity(min_qty, expected):
    from app.services.live_trading.binance import BinanceFuturesClient, LiveTradingError

    client = BinanceFuturesClient.__new__(BinanceFuturesClient)
    client.strict_market_close_guard = None
    client.get_symbol_filters = Mock(return_value={
        "MARKET_LOT_SIZE": {"stepSize": "0.001", "minQty": min_qty},
        "MIN_NOTIONAL": {"notional": "10"},
    })
    client.get_mark_price = Mock(return_value=3732.99)
    client._signed_request = Mock(side_effect=AssertionError("Exchange submission is forbidden in this test"))

    with pytest.raises(LiveTradingError, match=expected):
        client.place_market_order(symbol="XAU/USDT", side="SELL", quantity=0.0026788)

    client._signed_request.assert_not_called()


def test_live_market_order_rejects_non_native_product_family(market_order):
    place, mocks = market_order
    mocks.credential.return_value = {"exchange_id": "bitget", "api_family": "reality"}

    response = place(market_type="spot")

    assert response.status_code == 400
    mocks.quote.assert_not_called()
    mocks.reserve.assert_not_called()
    mocks.submit.assert_not_called()


def test_live_market_order_rejects_invalid_optional_limit_price(market_order):
    place, mocks = market_order

    assert place(limit_price="invalid").status_code == 400
    mocks.credential.assert_not_called()
    mocks.reserve.assert_not_called()
    mocks.submit.assert_not_called()
