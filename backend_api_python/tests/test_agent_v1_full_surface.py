"""Focused contracts for the expanded Agent Gateway and safety middleware."""
from __future__ import annotations

from contextlib import contextmanager

import pytest
from flask import g

from app.routes.agent_v1 import markets, quick_trade, research, trading_data
from app.services.market.assets import AssetResolutionError
from app.utils import agent_auth


def _token(scopes: str = "R,W,B,N,T") -> dict:
    return {
        "id": 501,
        "user_id": 7,
        "name": "full-surface-agent",
        "owner_role": "user",
        "scopes": scopes,
        "markets": "*",
        "instruments": "*",
        "paper_only": True,
        "rate_limit_per_min": 100,
        "max_order_notional": 1000,
        "max_daily_notional": 5000,
        "status": "active",
        "expires_at": None,
    }


def _headers(*, key: str | None = None) -> dict:
    headers = {"Authorization": "Bearer qd_agent_FULLSURFACE12345"}
    if key:
        headers["Idempotency-Key"] = key
    return headers


@pytest.fixture(autouse=True)
def _authorized(monkeypatch):
    agent_auth._schema_ready = True
    agent_auth._rate_state.clear()
    monkeypatch.setattr(agent_auth, "_lookup_token", lambda _raw: _token())
    monkeypatch.setattr(agent_auth, "_touch_token_last_used", lambda *_: None)
    monkeypatch.setattr(agent_auth, "_audit", lambda *args, **kwargs: None)
    yield
    agent_auth._rate_state.clear()


def test_universe_members_include_catalog_products_for_current_page(client, monkeypatch):
    import sqlite3
    from app.services.market import assets
    from app.services import universe

    db = sqlite3.connect(":memory:")
    db.row_factory = lambda cursor, values: dict(zip((column[0] for column in cursor.description), values))
    db.executescript("""
        CREATE TABLE qd_market_assets(id, market, symbol, name, product_type, underlying_market,
                                      underlying_symbol, is_active);
        INSERT INTO qd_market_assets VALUES
            (13, 'Crypto', 'BNB/USDT', 'BNB', 'crypto', '', '', 1),
            (7873, 'Crypto', 'BNB/USDT', 'Other BNB', 'tokenized_equity', '', '', 1),
            (12, 'Crypto', 'AAA/USDT', 'AAA', 'crypto', '', '', 1);
        CREATE TABLE qd_watchlist(user_id, asset_id);
        INSERT INTO qd_watchlist VALUES (7, 13), (7, 12), (8, 7873);
        CREATE TABLE qd_market_symbols(asset_id, exchange, market_type, instrument_id,
                                       settle_currency, product_type, api_family, product_meta, is_active);
        INSERT INTO qd_market_symbols VALUES
            (13, 'binance', 'spot', 'BNBUSDT', '', 'crypto', 'spot', '{}', 1),
            (13, 'binance', 'swap', 'BNBUSDT', 'USDT', 'crypto', 'swap', '{}', 1),
            (13, 'gate', 'swap', 'BNB_USDT', 'USDT', 'crypto', 'swap', '{}', 0),
            (7873, 'bybit', 'spot', 'OTHER', '', 'tokenized_equity', 'spot', '{}', 1);
    """)
    monkeypatch.setattr(universe, "get_db_connection", lambda: db)
    monkeypatch.setattr(assets, "get_db_connection", lambda: db)
    monkeypatch.setattr(research._universes, "_get_visible_universe",
                        lambda *_: {"universe_type": "watchlist"})

    def page(cursor):
        response = client.get("/api/agent/v1/research/universes/1/members", headers=_headers(),
                              query_string={"cursor": cursor, "limit": 1})
        assert response.status_code == 200
        return response.get_json()["data"]

    first, second = page(0), page(1)
    assert first["total"] == second["total"] == 2
    assert first["next_cursor"] == 1 and second["next_cursor"] is None
    assert first["items"][0]["asset_id"] == 12
    assert first["items"][0]["products"] == []
    member = second["items"][0]
    assert member["asset_id"] == 13
    assert [member[k] for k in ("exchange_id", "market_type", "instrument_id", "settle_currency")] == [""] * 4
    assert [(p["exchange_id"], p["market_type"], p["instrument_id"], p["settle_currency"])
            for p in member["products"]] == [("binance", "spot", "BNBUSDT", ""), ("binance", "swap", "BNBUSDT", "USDT")]
    db.close()


def test_rate_limit_headers_are_returned(client):
    response = client.get("/api/agent/v1/whoami", headers=_headers())
    assert response.status_code == 200
    assert response.headers["X-RateLimit-Limit"] == "100"
    assert int(response.headers["X-RateLimit-Remaining"]) == 99


@pytest.mark.parametrize("endpoint,method,first_fields", [
    ("price", "get_realtime_price", {"price": 3793.97, "source": "ticker"}),
    ("klines", "get_kline", [{"time": 1796428800}, {"time": 1796443200}]),
])
def test_agent_market_data_resolves_and_reports_exact_product(client, monkeypatch, endpoint, method, first_fields):
    product = {
        "asset_id": 15562, "exchange_id": "binance", "market_type": "swap",
        "instrument_id": "XAUUSDT", "settle_currency": "USDT", "api_family": "swap",
    }
    def catalog(**kwargs):
        assert kwargs == {
            "market": "Crypto", "symbol": "XAU/USDT", "exchange_id": "binance",
            "market_type": "swap", "asset_id": 15562, "instrument_id": "XAUUSDT",
            "require_unique": True,
        }
        return product

    def fetch(**kwargs):
        assert kwargs["symbol"] == "XAU/USDT"
        assert kwargs["exchange_id"] == "binance" and kwargs["market_type"] == "swap"
        assert kwargs["instrument_id"] == "XAUUSDT" and kwargs["exact_product"] is True
        if endpoint == "klines":
            assert kwargs["timeframe"] == "4H"
        return first_fields

    monkeypatch.setattr(markets, "get_catalog_product", catalog, raising=False)
    monkeypatch.setattr(markets._kline_service, method, fetch)
    response = client.get(
        f"/api/agent/v1/{endpoint}", headers=_headers(),
        query_string={"market": "Crypto", "symbol": "XAU/USDT:USDT", "exchange_id": "binance",
                      "market_type": "swap", "asset_id": 15562, "instrument_id": "XAUUSDT",
                      "timeframe": "4h"},
    )
    assert response.status_code == 200, response.get_json()
    result = response.get_json()["data"]
    assert {key: result[key] for key in product} == product
    assert result["source"] == ("ticker" if endpoint == "price" else "exchange_ohlcv")


@pytest.mark.parametrize("endpoint", ["price", "klines"])
@pytest.mark.parametrize("query", [
    {"exchange_id": "binance"},
    {"exchange_id": "fake", "market_type": "swap"},
    {"exchange_id": "binance", "market_type": "swap", "asset_id": "0"},
    {"exchange_id": "binance", "market_type": "swap", "asset_id": "10474"},
    {"exchange_id": "binance", "market_type": "swap", "instrument_id": "NVDAUSDC"},
])
def test_agent_market_data_rejects_mismatched_product_before_fetch(client, monkeypatch, endpoint, query):
    monkeypatch.setattr(markets, "get_catalog_product", lambda **_: None, raising=False)
    def unexpected(**_):
        pytest.fail("market data must not be fetched for an invalid product")
    monkeypatch.setattr(markets._kline_service, "get_realtime_price", unexpected)
    monkeypatch.setattr(markets._kline_service, "get_kline", unexpected)
    response = client.get(f"/api/agent/v1/{endpoint}", headers=_headers(),
                          query_string={"market": "Crypto", "symbol": "NVDA/USDT", **query})
    assert response.status_code == 400
    assert int(response.headers["X-RateLimit-Reset"]) > 0


def test_mutating_scope_requires_idempotency_key(client):
    response = client.post(
        "/api/agent/v1/research/watchlist",
        headers=_headers(),
        json={"market": "USStock", "symbol": "AAPL"},
    )
    assert response.status_code == 400
    assert "Idempotency-Key" in response.get_json()["message"]


def test_completed_idempotent_response_is_replayed(client, monkeypatch):
    monkeypatch.setattr(
        agent_auth,
        "_reserve_idempotency",
        lambda *_: (
            "completed",
            {
                "response_body": {
                    "code": 0,
                    "message": "added",
                    "data": {"market": "USStock", "symbol": "AAPL"},
                },
                "response_status": 200,
            },
        ),
    )
    monkeypatch.setattr(
        research,
        "add_watchlist_item",
        lambda *_args, **_kwargs: pytest.fail("replayed request reached route logic"),
    )
    response = client.post(
        "/api/agent/v1/research/watchlist",
        headers=_headers(key="watchlist-aapl"),
        json={"market": "USStock", "symbol": "AAPL"},
    )
    assert response.status_code == 200
    assert response.headers["Idempotent-Replayed"] == "true"
    assert response.get_json()["data"]["symbol"] == "AAPL"


def test_reused_key_with_different_payload_is_rejected(client, monkeypatch):
    monkeypatch.setattr(
        agent_auth,
        "_reserve_idempotency",
        lambda *_: ("mismatch", {"request_hash": "different"}),
    )
    response = client.post(
        "/api/agent/v1/research/watchlist",
        headers=_headers(key="reused-key"),
        json={"market": "USStock", "symbol": "MSFT"},
    )
    assert response.status_code == 409


def test_agent_asset_search_returns_logical_catalog_ids(client, monkeypatch):
    monkeypatch.setattr(
        research,
        "search_market_assets",
        lambda **kwargs: [{"asset_id": 41, "market": "Crypto", "symbol": "BTC/USDT"}],
    )

    response = client.get(
        "/api/agent/v1/research/assets?market=Crypto&keyword=BTC",
        headers=_headers(),
    )

    assert response.status_code == 200
    assert response.get_json()["data"]["items"][0]["asset_id"] == 41


@pytest.mark.parametrize("keyword", ["INJ", ""])
def test_agent_symbol_search_returns_catalog_products(client, monkeypatch, keyword):
    product = {"exchange_id": "binance", "market_type": "swap",
               "instrument_id": "INJUSDT", "settle_currency": "USDT"}
    item = {"asset_id": 41, "market": "Crypto", "symbol": "INJ/USDT", "products": [product]}

    def search(**kwargs):
        assert kwargs == {"market": "Crypto", "keyword": keyword, "limit": 20,
                          "include_products": True, "hot_only": not keyword}
        return [item, {"asset_id": 42, "market": "Crypto", "symbol": "BTC/USDT"}]

    monkeypatch.setattr(markets, "search_market_assets", search, raising=False)
    monkeypatch.setattr(agent_auth, "_lookup_token",
                        lambda _: {**_token(), "instruments": "INJ/USDT"})
    response = client.get("/api/agent/v1/markets/Crypto/symbols",
                          query_string={"keyword": keyword}, headers=_headers())
    assert response.status_code == 200
    assert response.get_json()["data"] == [item]


@pytest.mark.parametrize("method", ["POST", "DELETE"])
@pytest.mark.parametrize("body", [{"asset_id": 41}, {"market": "Crypto", "symbol": "inj/usdt"}])
def test_watchlist_resolves_asset_id_and_legacy_identity(client, monkeypatch, method, body):
    monkeypatch.setattr(agent_auth, "_reserve_idempotency", lambda *_: ("new", None))
    monkeypatch.setattr(agent_auth, "_complete_idempotency", lambda *_: None)

    def lookup(**kwargs):
        expected = {"asset_id": 41} if "asset_id" in body else {"market": "Crypto", "symbol": "INJ/USDT"}
        assert kwargs == expected
        return {"asset_id": 41, "market": "Crypto", "symbol": "INJ/USDT"}

    monkeypatch.setattr(research, "get_market_asset", lookup, raising=False)
    mutations = []

    def save(user_id, *, asset_id):
        mutations.append((user_id, asset_id))
        return (True, "success") if method == "POST" else True

    monkeypatch.setattr(research, "add_watchlist_item" if method == "POST" else "remove_watchlist_item", save)
    response = client.open("/api/agent/v1/research/watchlist", method=method,
                           json=body, headers=_headers(key="watchlist"))
    assert response.status_code == 200
    assert response.get_json()["data"] == {"asset_id": 41}
    assert mutations == [(7, 41)]


@pytest.mark.parametrize(
    "body,lookup_result,instruments,status,message",
    [
        ({"asset_id": True}, None, "*", 400, "market.assetIdRequired"),
        ({"asset_id": "bad"}, None, "*", 400, "market.assetIdRequired"),
        ({"asset_id": 2**63}, None, "*", 400, "market.assetIdRequired"),
        ({"asset_id": 41}, None, "*", 400, "market.assetNotFound"),
        ({"market": "Crypto", "symbol": "INJ/USDT"}, "ambiguous", "*", 400, "market.assetAmbiguous"),
        ({"asset_id": 41, "symbol": "BTC/USDT"}, "asset", "*", 400, "market.assetIdentityMismatch"),
        ({"asset_id": 41}, "asset", "BTC/USDT", 403, "Instrument not allowed: INJ/USDT"),
        ({"asset_id": 41, "exchange_id": "binance", "market_type": "swap"},
         "asset", "*", 400, "market.assetProductNotFound"),
    ],
)
def test_watchlist_rejects_bad_identity_before_writing(
    client, monkeypatch, body, lookup_result, instruments, status, message,
):
    monkeypatch.setattr(agent_auth, "_lookup_token", lambda _: {**_token(), "instruments": instruments})
    monkeypatch.setattr(agent_auth, "_reserve_idempotency", lambda *_: ("new", None))
    monkeypatch.setattr(agent_auth, "_complete_idempotency", lambda *_: None)

    def lookup(**_):
        if lookup_result == "ambiguous":
            raise AssetResolutionError("market.assetAmbiguous")
        if lookup_result == "asset":
            return {"asset_id": 41, "market": "Crypto", "symbol": "INJ/USDT"}
        return None

    monkeypatch.setattr(research, "get_market_asset", lookup, raising=False)
    monkeypatch.setattr(research, "get_asset_capabilities", lambda _: {"contexts": [
        {"exchange_id": "binance", "market_type": "spot"},
        {"exchange_id": "okx", "market_type": "swap"},
    ]}, raising=False)
    monkeypatch.setattr(research, "add_watchlist_item", lambda *a, **kw: pytest.fail("invalid request wrote data"))
    response = client.post("/api/agent/v1/research/watchlist", json=body, headers=_headers(key="watchlist"))
    assert response.status_code == status
    assert response.get_json()["message"] == message


def test_factor_registry_is_exposed(client):
    response = client.get(
        "/api/agent/v1/research/factors?category=momentum",
        headers=_headers(),
    )
    assert response.status_code == 200
    items = response.get_json()["data"]["items"]
    assert any(item["factor_id"] == "rsi" for item in items)


def test_safe_account_metadata_never_returns_credential_blob(client, monkeypatch):
    class Cursor:
        def execute(self, _sql, _params=None):
            pass

        def fetchall(self):
            return [{
                "id": 9,
                "name": "main",
                "exchange_id": "binance",
                "api_key_hint": "abcd...wxyz",
                "encrypted_config": "not-a-valid-ciphertext",
                "created_at": None,
                "updated_at": None,
            }]

        def close(self):
            pass

    class Connection:
        def cursor(self):
            return Cursor()

    @contextmanager
    def fake_db():
        yield Connection()

    monkeypatch.setattr(trading_data, "get_db_connection", fake_db)
    response = client.get("/api/agent/v1/trading/accounts", headers=_headers())
    assert response.status_code == 200
    item = response.get_json()["data"][0]
    assert item["api_key_hint"] == "abcd...wxyz"
    assert "encrypted_config" not in item
    assert "api_key" not in item


def test_live_notional_cap_rejects_before_order_and_releases_lock(app, monkeypatch):
    state = {"rolled_back": False}

    class Cursor:
        rowcount = 1

        def execute(self, _sql, _params=None):
            pass

        def fetchone(self):
            return {"max_order_notional": 100, "max_daily_notional": 1000}

        def close(self):
            pass

    class Connection:
        def cursor(self):
            return Cursor()

        def rollback(self):
            state["rolled_back"] = True

    @contextmanager
    def fake_db():
        yield Connection()

    monkeypatch.setattr(quick_trade, "get_db_connection", fake_db)
    with app.test_request_context(
        "/api/agent/v1/quick-trade/orders",
        method="POST",
        headers={"Idempotency-Key": "oversized-order"},
    ):
        g.agent_token = _token()
        g.agent_user_id = 7
        allowed, details = quick_trade._reserve_live_notional(150)

    assert allowed is False
    assert details["reason"] == "max_order_notional"
    assert state["rolled_back"] is True
