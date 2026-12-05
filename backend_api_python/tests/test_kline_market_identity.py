from importlib import import_module
from inspect import unwrap
from unittest.mock import Mock
from urllib.parse import urlencode

import pytest
from flask import Flask, g


@pytest.mark.parametrize(
    ("symbol", "product", "bars"),
    [
        ("XAU/USDT", {"exchange_id": "binance", "market_type": "swap"}, [{"time": 3600}, {"time": 7200}]),
        ("XAG/USDT", {"exchange_id": "binance", "market_type": "swap"}, [{"time": 3600}, {"time": 7200}]),
        ("XAG/USDT", {"exchange_id": "binance", "market_type": "swap"}, []),
        ("BTC/USDT", {"exchange_id": "binance", "market_type": "spot"}, [{"time": 3600}]),
        ("BTC/USDT", {}, [{"time": 3600}]),
    ],
)
def test_agent_klines_preserves_explicit_product_and_legacy_routing(monkeypatch, symbol, product, bars):
    from app.routes.agent_v1 import markets

    fetch = Mock(return_value=bars)
    monkeypatch.setattr(markets._kline_service, "get_kline", fetch)
    monkeypatch.setattr(markets, "get_catalog_product", lambda **_: None)
    query = {"market": "Crypto", "symbol": symbol, "timeframe": "1H", "limit": 2, **product}
    with Flask(__name__).test_request_context(
        "/api/agent/v1/klines", query_string={**query, "before_time": 10800}
    ):
        g.agent_token = {"markets": "*", "instruments": "*"}
        response, status = unwrap(markets.klines)()

    assert status == 200
    assert response.get_json()["data"] == {
        "market": "Crypto", "symbol": symbol, "timeframe": "1H", "count": len(bars), "klines": bars,
    }
    fetch.assert_called_once_with(**query, before_time=10800)


@pytest.mark.parametrize(
    ("market", "product"),
    [
        ("Crypto", {"exchange_id": "binance"}),
        ("Crypto", {"market_type": "swap"}),
        ("Crypto", {"exchange_id": ""}),
        ("Crypto", {"exchange_id": "unknown", "market_type": "swap"}),
        ("Crypto", {"exchange_id": "binance", "market_type": "option"}),
        ("USStock", {"exchange_id": "binance", "market_type": "swap"}),
    ],
)
def test_agent_klines_rejects_invalid_product_before_fetch(monkeypatch, market, product):
    from app.routes.agent_v1 import markets

    fetch = Mock()
    monkeypatch.setattr(markets._kline_service, "get_kline", fetch)
    with Flask(__name__).test_request_context(
        "/api/agent/v1/klines", query_string={"market": market, "symbol": "XAU/USDT", **product}
    ):
        g.agent_token = {"markets": "*", "instruments": "*"}
        _, status = unwrap(markets.klines)()

    assert status == 400
    fetch.assert_not_called()


@pytest.mark.parametrize(
    "allowlists",
    [{"markets": "USStock", "instruments": "*"}, {"markets": "*", "instruments": "BTC/USDT"}],
)
def test_agent_klines_keeps_allowlists_for_explicit_products(monkeypatch, allowlists):
    from app.routes.agent_v1 import markets

    fetch = Mock()
    monkeypatch.setattr(markets._kline_service, "get_kline", fetch)
    with Flask(__name__).test_request_context(
        "/api/agent/v1/klines?market=Crypto&symbol=XAU/USDT&exchange_id=binance&market_type=swap"
    ):
        g.agent_token = allowlists
        _, status = unwrap(markets.klines)()

    assert status == 403
    fetch.assert_not_called()


def test_agent_price_falls_back_to_same_binance_contract(monkeypatch):
    from app.data_sources.native_crypto import NativeCryptoPublicClient
    from app.routes.agent_v1 import markets

    monkeypatch.setattr(markets, "get_catalog_product", lambda **_: {
        "asset_id": 15538, "exchange_id": "binance", "market_type": "swap",
        "instrument_id": "XAGUSDT", "settle_currency": "USDT", "api_family": "swap",
    })
    monkeypatch.setattr(markets._kline_service.cache, "get", lambda *_: None)
    monkeypatch.setattr(markets._kline_service.cache, "set", lambda *_: None)
    requests = []

    def get(self, url, params):
        assert self.id == "binance" and self.market_type == "swap"
        requests.append((url.split("/")[-1], params["symbol"]))
        if url.endswith("/ticker/24hr"):
            raise RuntimeError("Ticker unavailable")
        assert params["interval"] == "1m"
        return [[1796457600000, "46.10", "46.27", "46.09", "46.18", "12"]]

    monkeypatch.setattr(NativeCryptoPublicClient, "_get", get)
    with Flask(__name__).test_request_context(
        "/api/agent/v1/price",
        query_string={"market": "Crypto", "symbol": "XAG/USDT", "exchange_id": "binance",
                      "market_type": "swap", "asset_id": 15538},
    ):
        g.agent_token = {"markets": "*", "instruments": "*"}
        response, status = unwrap(markets.price)()

    assert status == 200
    assert requests == [("24hr", "XAGUSDT"), ("klines", "XAGUSDT")]
    quote = response.get_json()["data"]
    assert (quote["price"], quote["source"], quote["timestamp"]) == (46.18, "kline_1m", 1796457600)
    assert (quote["exchange_id"], quote["instrument_id"], quote["settle_currency"]) == (
        "binance", "XAGUSDT", "USDT",
    )


def _call_route(monkeypatch, query):
    route = import_module("app.routes.kline")
    app = Flask(__name__)
    captured = {}
    rows = [{"time": 60, "open": 1, "high": 2, "low": 1, "close": 2, "volume": 3}]
    monkeypatch.setattr(route, "guarded_cached", lambda _key, loader, **_kwargs: loader())
    monkeypatch.setattr(route, "validate_watchlist_pair", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        route.kline_service,
        "get_kline",
        lambda **kwargs: captured.update(kwargs) or rows,
    )

    with app.test_request_context(f"/api/indicator/kline?{urlencode(query)}"):
        response = route.get_kline()

    return response, captured


def test_kline_route_preserves_explicit_perpetual_venue(monkeypatch):
    response, captured = _call_route(
        monkeypatch,
        {
            "market": "Crypto",
            "symbol": "Crypto:XAUT/USDT:USDT@binance:swap",
            "timeframe": "1m",
            "limit": 1,
        },
    )

    payload = response.get_json()
    assert payload["code"] == 1
    assert captured["symbol"] == "XAUT/USDT"
    assert captured["exchange_id"] == "binance"
    assert captured["market_type"] == "swap"
    assert payload["meta"]["market_context"]["exchange_id"] == "binance"


def test_kline_route_preserves_stock_perpetual_native_identity(monkeypatch):
    response, captured = _call_route(
        monkeypatch,
        {
            "market": "Crypto",
            "symbol": "QQQ/USDT",
            "exchange_id": "binance",
            "market_type": "swap",
            "instrument_id": "QQQUSDT",
            "timeframe": "1m",
            "limit": 1,
        },
    )

    assert response.get_json()["code"] == 1
    assert captured["symbol"] == "QQQ/USDT"
    assert captured["exchange_id"] == "binance"
    assert captured["market_type"] == "swap"
    assert captured["instrument_id"] == "QQQUSDT"


def test_kline_route_keeps_unqualified_research_request_unpinned(monkeypatch):
    response, captured = _call_route(
        monkeypatch,
        {
            "market": "Crypto",
            "symbol": "Crypto:XAUT/USDT@swap",
            "timeframe": "1m",
            "limit": 1,
        },
    )

    payload = response.get_json()
    assert payload["code"] == 1
    assert captured["symbol"] == "XAUT/USDT"
    assert captured["exchange_id"] is None
    assert captured["market_type"] == "swap"
    assert payload["meta"]["market_context"]["exchange_id"] == ""


def test_kline_route_rejects_conflicting_identity_before_fetch(monkeypatch):
    route = import_module("app.routes.kline")
    app = Flask(__name__)
    calls = []
    monkeypatch.setattr(
        route.kline_service,
        "get_kline",
        lambda **kwargs: calls.append(kwargs),
    )
    query = urlencode({
        "market": "Crypto",
        "symbol": "Crypto:BTC/USDT@binance:swap",
        "exchange_id": "okx",
    })

    with app.test_request_context(f"/api/indicator/kline?{query}"):
        result = route.get_kline()

    if isinstance(result, tuple):
        response, status = result
    else:
        response, status = result, result.status_code

    assert status == 400
    assert response.get_json()["msg"] == "marketData.cryptoExchangeConflict"
    assert calls == []


def _call_multi_kline_error(monkeypatch, error):
    route = import_module("app.routes.kline")
    app = Flask(__name__)
    monkeypatch.setattr(route, "validate_watchlist_pair", lambda *_args: None)

    def fail_context(**_kwargs):
        raise error

    monkeypatch.setattr(
        route.indicator_market_data_service,
        "build_context",
        fail_context,
    )
    payload = {
        "market": "USStock",
        "symbol": "AAPL",
        "timeframe": "1D",
        "requests": [{"timeframe": "1W", "mode": "series"}],
    }
    with app.test_request_context("/api/indicator/multi-kline", method="POST", json=payload):
        result = unwrap(route.get_multi_kline_context)()

    if isinstance(result, tuple):
        return result
    return result, result.status_code


def test_multi_kline_route_does_not_expose_validation_exception(monkeypatch):
    response, status = _call_multi_kline_error(
        monkeypatch,
        ValueError("sensitive validation detail"),
    )

    assert status == 400
    assert response.get_json()["msg"] == "marketData.invalidRequest"
    assert "sensitive" not in response.get_data(as_text=True)


def test_multi_kline_route_does_not_expose_internal_exception(monkeypatch):
    response, status = _call_multi_kline_error(
        monkeypatch,
        RuntimeError("internal provider traceback detail"),
    )

    assert status == 500
    assert response.get_json()["msg"] == "marketData.requestFailed"
    assert "internal provider" not in response.get_data(as_text=True)
