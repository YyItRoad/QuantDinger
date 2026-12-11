"""Quick Trade close integration with an explicitly provisioned, local test database."""
from __future__ import annotations

import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.routes import quick_trade
from app.services.live_trading import execution
from app.services.pending_orders import live_order_phases
from app.utils.db import get_db_connection

PATH = "/api/agent/v1/quick-trade/close-position"
BODY = {
    "credential_id": 23, "symbol": "ZEC/USDT", "market_type": "swap",
    "position_side": "short", "size": 0.02, "confirm_order": True, "confirm_live_trading": True,
}


@pytest.fixture
def close_case(monkeypatch):
    if os.environ.get("QD_CLOSE_ISOLATED_PG") != "1":
        pytest.skip("requires the dedicated socket-only Quick Trade PostgreSQL fixture")
    url = os.environ.get("DATABASE_URL", "")
    assert url == "postgresql://qd_close_test@:55471/qd_close_suite"
    token = f"qd_agent_{uuid4().hex}"
    with get_db_connection() as db, closing(db.cursor()) as cur:
        cur.execute(
            """SELECT current_database() AS name, inet_server_addr() IS NULL AS local_socket,
                      current_setting('data_directory') AS data_dir"""
        )
        identity = cur.fetchone()
        assert identity["name"] == "qd_close_suite" and identity["local_socket"]
        assert identity["data_dir"].startswith("/private/tmp/qd-close-pg.")
        cur.execute(
            "INSERT INTO qd_users (username, password_hash) VALUES (%s, 'unused') RETURNING id",
            (f"close-{uuid4().hex}",),
        )
        user_id = cur.fetchone()["id"]
        cur.execute(
            """INSERT INTO qd_agent_tokens (user_id, name, token_prefix, token_hash, scopes, paper_only)
               VALUES (%s, 'close-fixture', %s, %s, 'R,T', false) RETURNING id""",
            (user_id, token[:18], hashlib.sha256(token.encode()).hexdigest()),
        )
        token_id = cur.fetchone()["id"]
        db.commit()

    monkeypatch.setenv("LIVE_TRADING_ENABLED", "true")
    monkeypatch.setenv("AGENT_LIVE_TRADING_ENABLED", "true")
    monkeypatch.setattr(quick_trade, "create_exchange_client", lambda *_a, **_k: object())
    monkeypatch.setattr(quick_trade, "normalized_submission_quantity",
                        lambda *a, requested, **kw: (requested, {}))
    monkeypatch.setattr(quick_trade, "enrich_fill", lambda *a, **kw: {"filled": 0, "status": "open"})

    def product(credential_id, owner, **kwargs):
        assert owner == user_id and credential_id == BODY["credential_id"]
        return {"exchange_id": "okx"}, {"instrument_id": "ZEC-USDT-SWAP"}

    monkeypatch.setattr(quick_trade, "_build_product_aware_config", product)
    monkeypatch.setattr(quick_trade, "_fetch_exchange_positions_raw", lambda *a, **kw: [
        {"symbol": "ZEC/USDT", "size": 0.013, "side": "sell", "entry_price": 742,
         "marginMode": "isolated"},
    ])
    yield {"Authorization": f"Bearer {token}"}, user_id, token_id
    with get_db_connection() as db, closing(db.cursor()) as cur:
        cur.execute("DELETE FROM qd_users WHERE id = %s", (user_id,))
        db.commit()


def _post(client, headers, key="case", **changes):
    return client.post(PATH, json={**BODY, **changes}, headers={**headers, "Idempotency-Key": key})


def test_market_and_limit_share_web_trade_and_replay(client, monkeypatch, close_case):
    headers, user_id, _ = close_case
    calls = []

    def submit(**kwargs):
        with get_db_connection() as db, closing(db.cursor()) as cur:
            cur.execute(
                "SELECT status FROM qd_quick_trades WHERE user_id = %s AND client_order_id = %s",
                (user_id, kwargs["client_order_id"]),
            )
            assert cur.fetchone()["status"] == "submission_unknown"
        calls.append(kwargs)
        return SimpleNamespace(exchange_order_id=str(uuid4()), filled=0, avg_price=0, raw={})

    monkeypatch.setattr(execution, "place_order_from_signal", submit)
    monkeypatch.setattr(live_order_phases, "place_live_limit_order", submit)
    first = _post(client, headers)
    replay = _post(client, headers)
    assert first.status_code == 200
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert first.get_json() == replay.get_json()
    assert _post(client, headers, size=0.01).status_code == 409
    data = first.get_json()["data"]
    assert data["requested_size"] == 0.02 and data["submitted_size"] == 0.013
    assert data["exchange_id"] == "okx" and data["status"] == "submitted"
    assert calls[0]["signal_type"] == "close_short"
    assert calls[0]["exchange_config"]["margin_mode"] == "isolated"

    limit = _post(client, headers, key="limit", order_type="limit", price=742)
    assert limit.status_code == 200
    assert calls[1]["side"] == "buy" and calls[1]["reduce_only"] is True
    assert calls[1]["price"] == 742
    assert len(calls) == 2


@pytest.mark.parametrize("recoverable", [False, True])
def test_unknown_submission_after_gateway_reclaim_never_submits_twice(client, monkeypatch, close_case, recoverable):
    from app.services.grid import exchange_orders
    from app.services.quick_trade import credentials, products
    headers, user_id, token_id = close_case
    calls = []

    def submit(**kwargs):
        calls.append(kwargs)
        raise TimeoutError("exchange accepted the order but returned no response")

    monkeypatch.setattr(execution, "place_order_from_signal", submit)
    first = _post(client, headers)
    assert first.status_code == 202
    data = first.get_json()["data"]
    assert data["status"] == "submission_unknown"
    assert _post(client, headers).get_json() == first.get_json()
    history = client.get("/api/agent/v1/trading/quick-trades", headers=headers).get_json()["data"]["items"]
    assert history[0]["client_order_id"] == data["client_order_id"] and history[0]["is_close"]
    with get_db_connection() as db, closing(db.cursor()) as cur:
        cur.execute(
            """UPDATE qd_agent_idempotency SET status = 'started', updated_at = NOW() - INTERVAL '2 days'
               WHERE agent_token_id = %s""",
            (token_id,),
        )
        db.commit()
    monkeypatch.setattr(products, "build_product_aware_config", lambda *a, **kw: ({"exchange_id": "okx"}, {"instrument_id": "ZEC-USDT-SWAP"}))
    monkeypatch.setattr(credentials, "create_exchange_client", lambda *a, **kw: object())

    def lookup(client, *, client_order_id, details, **kwargs):
        assert client_order_id == data["client_order_id"]
        if recoverable:
            details.update(exchange_order_id="recovered-order", status_reported=True)
            return 0.013, 742, "filled"
        return 0, 0, "unknown"

    monkeypatch.setattr(exchange_orders, "query_grid_order_fill", lookup)
    replay = _post(client, headers)
    assert replay.status_code == (200 if recoverable else 202)
    result = replay.get_json()["data"]
    assert result["trade_id"] == data["trade_id"]
    if recoverable:
        assert result["status"] == "filled" and result["filled_size"] == 0.013
        assert result["exchange_order_id"] == "recovered-order"
    assert len(calls) == 1


def test_concurrent_same_key_and_unconfirmed_produce_only_one_submit(app, monkeypatch, close_case):
    headers, _, _ = close_case
    sent = Event()
    finish = Event()
    calls = []

    def submit(**kwargs):
        calls.append(kwargs)
        sent.set()
        assert finish.wait(10)
        return SimpleNamespace(exchange_order_id=str(uuid4()), filled=0, avg_price=0, raw={})

    monkeypatch.setattr(execution, "place_order_from_signal", submit)
    assert _post(app.test_client(), headers, key="unconfirmed", confirm_order=False).status_code == 400
    assert calls == []
    with ThreadPoolExecutor() as executor:
        first = executor.submit(_post, app.test_client(), headers)
        try:
            assert sent.wait(10)
            assert _post(app.test_client(), headers).status_code == 409
        finally:
            finish.set()
        assert first.result().status_code == 200
    assert len(calls) == 1


def test_persistence_failure_and_missing_live_permission_do_not_submit(client, monkeypatch, close_case):
    headers, _, token_id = close_case
    monkeypatch.setattr(execution, "place_order_from_signal", lambda **kw: pytest.fail("Unexpected order"))
    monkeypatch.setattr(quick_trade, "_record_quick_trade", lambda **kw: None)
    assert _post(client, headers).status_code == 503
    with get_db_connection() as db, closing(db.cursor()) as cur:
        cur.execute("UPDATE qd_agent_tokens SET paper_only = true WHERE id = %s", (token_id,))
        db.commit()
    assert _post(client, headers, key="paper").status_code == 403


def test_mismatched_catalog_asset_and_missing_credential_do_not_submit(client, monkeypatch, close_case):
    headers, _, _ = close_case
    monkeypatch.setattr(quick_trade, "create_exchange_client", lambda *a, **kw: pytest.fail("Unexpected client"))
    monkeypatch.setattr(
        quick_trade, "_build_product_aware_config",
        lambda *a, **kw: ({"exchange_id": "bitget"}, {"asset": {"market": "Crypto", "symbol": "BTC/USDT"}}),
    )
    mismatch = _post(client, headers, asset_id=123)
    assert mismatch.status_code == 400
    assert "does not match" in mismatch.get_json()["message"]

    def no_access(*args, **kwargs):
        raise ValueError("Credential not found or access denied")

    monkeypatch.setattr(quick_trade, "_build_product_aware_config", no_access)
    assert _post(client, headers, key="credential").status_code == 404


def test_ack_is_kept_if_fill_enrichment_fails(client, monkeypatch, close_case):
    headers, _, _ = close_case
    monkeypatch.setattr(
        execution, "place_order_from_signal",
        lambda **kw: SimpleNamespace(exchange_order_id="fixture-ack", filled=0, avg_price=0, raw={}),
    )

    def unavailable(*args, **kwargs):
        raise TimeoutError("fill lookup timed out")

    monkeypatch.setattr(quick_trade, "enrich_fill", unavailable)
    response = _post(client, headers)
    assert response.status_code == 202 and response.get_json()["data"]["exchange_order_id"] == "fixture-ack"
    history = client.get("/api/agent/v1/trading/quick-trades", headers=headers).get_json()["data"]["items"]
    assert history[0]["exchange_order_id"] == "fixture-ack" and history[0]["status"] == "submitted"



def test_close_requires_t_scope_and_live_switch(client, monkeypatch, close_case):
    headers, _, token_id = close_case
    monkeypatch.setattr(execution, "place_order_from_signal", lambda **kw: pytest.fail("Unexpected order"))
    monkeypatch.setenv("AGENT_LIVE_TRADING_ENABLED", "false")
    assert _post(client, headers, key="switch").status_code == 501
    with get_db_connection() as db, closing(db.cursor()) as cur:
        cur.execute("UPDATE qd_agent_tokens SET scopes = 'R' WHERE id = %s", (token_id,))
        db.commit()
    assert _post(client, headers, key="read-only").status_code == 403
