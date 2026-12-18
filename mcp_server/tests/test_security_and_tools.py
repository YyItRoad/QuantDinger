"""MCP security + tool registry tests."""
from __future__ import annotations

import asyncio
import importlib
import json
import re
import sys
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

pytest.importorskip("mcp")


@pytest.fixture
def fresh_module(monkeypatch):
    monkeypatch.setenv("QUANTDINGER_BASE_URL", "http://localhost:8888")
    monkeypatch.setenv("QUANTDINGER_AGENT_TOKEN", "qd_agent_test_token")
    sys.modules.pop("quantdinger_mcp.server", None)
    sys.modules.pop("quantdinger_mcp.security", None)
    import os
    src_dir = os.path.normpath(
        os.path.join(os.path.dirname(__file__), "..", "src")
    )
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    return importlib.import_module("quantdinger_mcp.server")


def test_mcp_tool_registry_complete(fresh_module):
    assert len(fresh_module.MCP_TOOL_NAMES) == 85
    # Every exported name should correspond to a registered @mcp.tool function.
    for name in fresh_module.MCP_TOOL_NAMES:
        assert hasattr(fresh_module, name), f"missing tool function: {name}"


def test_gateway_tools_do_not_advertise_an_inferred_result_wrapper(fresh_module):
    tools = asyncio.run(fresh_module.mcp.list_tools())
    assert len(tools) == len(fresh_module.MCP_TOOL_NAMES)
    assert all(tool.outputSchema is None for tool in tools)


@pytest.mark.parametrize("product", [
    {},
    {"exchange_id": "binance", "market_type": "swap"},
    {"exchange_id": "binance", "market_type": "swap", "asset_id": 15562, "instrument_id": "XAUUSDT"},
])
def test_get_klines_forwards_optional_product_with_pagination(fresh_module, monkeypatch, product):
    gateway = Mock(return_value={"count": 0, "klines": []})
    monkeypatch.setattr(fresh_module, "_get", gateway)
    args = {
        "market": "Crypto", "symbol": "XAU/USDT", "timeframe": "1H",
        "limit": 3, "before_time": 1800000000, **product,
    }
    result = asyncio.run(fresh_module.mcp.call_tool("get_klines", args))
    gateway.assert_called_once_with("/api/agent/v1/klines", params=args)
    assert json.loads(result[0].text) == {"count": 0, "klines": []}


def test_klines_batch_is_read_only_and_forwards_mixed_queries(fresh_module, monkeypatch):
    gateway = Mock(return_value={"items": [], "coverage": {"requested": 3}})
    monkeypatch.setattr(fresh_module, "_post", gateway)
    args = {"items": [
        {"market": "Crypto", "symbol": "BTC/USDT", "timeframe": "4H"},
        {"market": "Crypto", "symbol": "ETH/USDT", "timeframe": "4H"},
        {"market": "Crypto", "symbol": "BTC/USDT", "timeframe": "1D",
         "before_time": 1796817600, "exchange_id": "binance", "market_type": "swap"},
    ], "bar_format": "compact"}
    tool = next(tool for tool in asyncio.run(fresh_module.mcp.list_tools()) if tool.name == "get_klines_batch")
    assert tool.annotations.readOnlyHint
    result = asyncio.run(fresh_module.mcp.call_tool(tool.name, args))
    gateway.assert_called_once_with("/api/agent/v1/klines/batch", json=args)
    assert json.loads(result[0].text) == gateway.return_value


def test_market_summary_transports_read_batch(fresh_module, monkeypatch):
    gateway = Mock(return_value={"items": []})
    monkeypatch.setattr(fresh_module, "_post", gateway)
    args = {
        "items": [{"symbol": "BTC/USDT", "exchange_id": "binance", "market_type": "swap",
                   "timeframes": ["1W", "4H"], "asset_id": 1},
                  {"symbol": "ETH/USDT", "timeframes": ["1D"]}],
        "as_of": "2026-12-09T12:05:00Z",
        "recent_bars_limit": 20,
        "bar_format": "compact",
    }
    tool = next(tool for tool in asyncio.run(fresh_module.mcp.list_tools()) if tool.name == "get_market_summary")
    assert tool.annotations.readOnlyHint
    assert tool.inputSchema["required"] == ["items"]
    result = asyncio.run(fresh_module.mcp.call_tool(tool.name, args))
    gateway.assert_called_once_with("/api/agent/v1/market-summary", json=args)
    assert json.loads(result[0].text) == gateway.return_value


def test_get_price_advertises_and_forwards_exact_product(fresh_module, monkeypatch):
    gateway = Mock(return_value={"price": 3793.97, "exchange_id": "binance", "instrument_id": "XAUUSDT"})
    monkeypatch.setattr(fresh_module, "_get", gateway)
    args = {
        "market": "Crypto", "symbol": "XAU/USDT", "exchange_id": "binance",
        "market_type": "swap", "asset_id": 15562, "instrument_id": "XAUUSDT",
    }
    tool = next(tool for tool in asyncio.run(fresh_module.mcp.list_tools()) if tool.name == "get_price")
    assert set(tool.inputSchema["properties"]) == set(args)
    assert set(tool.inputSchema["required"]) == {"market", "symbol"}
    result = asyncio.run(fresh_module.mcp.call_tool("get_price", args))
    gateway.assert_called_once_with("/api/agent/v1/price", params=args)
    assert json.loads(result[0].text) == gateway.return_value


@pytest.mark.parametrize("body", [{"strategy_id": 1}, {"items": [], "pagination": {"total": 0}}])
def test_success_payload_is_preserved_without_a_result_wrapper(monkeypatch, fresh_module, body):
    monkeypatch.setattr(fresh_module, '_get', lambda *a, **kw: body)
    result = asyncio.run(fresh_module.mcp.call_tool('get_strategy', {'strategy_id': 1}))
    assert json.loads(result[0].text) == body


@pytest.mark.parametrize("failure", ["http", "json_http", "timeout", "connection", "invalid", "business"])
def test_health_failures_set_protocol_error(fresh_module, monkeypatch, failure):
    from mcp.types import CallToolResult

    def respond(request):
        if failure == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if failure == "connection":
            raise httpx.ConnectError("connection failed", request=request)
        if failure == "json_http":
            return httpx.Response(503, json={"code": 0, "data": {"status": "ok"}})
        if failure == "business":
            return httpx.Response(200, json={"code": 0, "data": {"ok": False}})
        return httpx.Response(503 if failure == "http" else 200, text="<html>unavailable</html>")

    with httpx.Client(base_url="http://fixture.test", transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(fresh_module, "_public_client", client)
        result = asyncio.run(fresh_module.mcp.call_tool("check_health", {}))
    assert isinstance(result, CallToolResult)
    assert result.isError is True


def test_health_success_stays_success(fresh_module, monkeypatch):
    from mcp.types import CallToolResult

    with httpx.Client(base_url="http://fixture.test", transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"code": 0, "data": {"status": "ok"}})
    )) as client:
        monkeypatch.setattr(fresh_module, "_public_client", client)
        result = asyncio.run(fresh_module.mcp.call_tool("check_health", {}))
    assert not isinstance(result, CallToolResult) or result.isError is False


def test_mcp_tools_are_actually_registered(fresh_module):
    registered = set(fresh_module.mcp._tool_manager._tools)
    assert registered == set(fresh_module.MCP_TOOL_NAMES)


@pytest.mark.parametrize("tool,params,method", [
    ("add_watchlist", {}, "POST"),
    ("remove_watchlist", {"confirm_remove": True}, "DELETE"),
])
def test_mcp_watchlist_accepts_asset_id_and_preserves_legacy_calls(fresh_module, monkeypatch, tool, params, method):
    requests = []

    def respond(req):
        requests.append((req.method, req.url.path, req.headers["Idempotency-Key"], json.loads(req.content)))
        return httpx.Response(200, json={"code": 0, "data": {"asset_id": 41}})

    with httpx.Client(base_url="http://fixture.test", transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(fresh_module, "_client", client)
        for identity in ({"asset_id": 41}, {"market": "Crypto", "symbol": "INJ/USDT"}):
            result = asyncio.run(fresh_module.mcp.call_tool(tool, {**params, **identity, "idempotency_key": "watchlist"}))
            assert json.loads(result[0].text) == {"asset_id": 41}

    legacy = {"market": "Crypto", "symbol": "INJ/USDT"}
    if method == "POST":
        legacy.update(name="", exchange_id="", market_type="")
    assert requests == [
        (method, "/api/agent/v1/research/watchlist", "watchlist", {"asset_id": 41}),
        (method, "/api/agent/v1/research/watchlist", "watchlist", legacy),
    ]


def test_mcp_remove_watchlist_does_not_send_unconfirmed_request(fresh_module, monkeypatch):
    monkeypatch.setattr(fresh_module, "_delete", lambda *a, **kw: pytest.fail("unconfirmed removal sent"))
    result = fresh_module.remove_watchlist(asset_id=41, idempotency_key="watchlist")
    assert result["body"]["message"] == "confirm_remove=true is required"


def test_every_tool_has_explicit_risk_annotations(fresh_module):
    from quantdinger_mcp.tool_contract import WRITE_TOOLS, PLAN_WRITE_TOOLS

    tools = asyncio.run(fresh_module.mcp.list_tools())
    assert set(WRITE_TOOLS).issubset({tool.name for tool in tools})
    for tool in tools:
        hints = tool.annotations
        assert hints is not None
        assert hints.readOnlyHint is (tool.name not in WRITE_TOOLS)
        assert hints.destructiveHint is WRITE_TOOLS.get(tool.name, False)
        assert hints.idempotentHint is (tool.name not in WRITE_TOOLS or tool.name in PLAN_WRITE_TOOLS)
        assert hints.openWorldHint is True


@pytest.mark.parametrize('status,body', [
    (402, {'code': 402, 'message': 'INSUFFICIENT_CREDITS', 'details': {'current': 12, 'required': 30, 'shortage': 18}}),
    (404, {'code': 404, 'message': 'Strategy not found', 'data': None}),
    (200, {'code': 400, 'message': 'Rejected', 'data': None}),
    (200, {'code': 0, 'data': {'error': 'UNSUPPORTED_TRADING_ENVIRONMENT', 'spot_positions': []}}),
    (200, {'code': 0, 'data': {'success': False, 'error_type': 'SecurityError'}}),
])
def test_protocol_marks_gateway_and_business_failures(monkeypatch, fresh_module, status, body):
    from mcp.types import CallToolResult

    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(status, json=body)),
                      base_url='https://example.test') as client:
        monkeypatch.setattr(fresh_module, '_client', client)
        result = asyncio.run(fresh_module.mcp.call_tool('get_strategy', {'strategy_id': 1}))
    assert isinstance(result, CallToolResult)
    assert result.isError is True
    assert json.loads(result.content[0].text) == result.structuredContent


@pytest.mark.parametrize('exception_type', [httpx.ConnectError, httpx.ReadTimeout])
def test_protocol_marks_transport_failures(monkeypatch, fresh_module, exception_type):
    def failed(request):
        raise exception_type('fixture transport failure', request=request)

    with httpx.Client(transport=httpx.MockTransport(failed), base_url='https://example.test') as client:
        monkeypatch.setattr(fresh_module, '_client', client)
        result = asyncio.run(fresh_module.mcp.call_tool('get_strategy', {'strategy_id': 1}))
    assert result.isError is True
    assert result.structuredContent['body']['retriable'] is True


def test_protocol_guard_denial_and_error_redaction(monkeypatch, fresh_module):
    monkeypatch.setattr(fresh_module, '_post', lambda *a, **k: pytest.fail('denied operation reached gateway'))
    denied = asyncio.run(fresh_module.mcp.call_tool('stop_strategy', {'strategy_id': 1}))
    assert denied.isError is True
    monkeypatch.setattr(fresh_module, '_get', lambda *a, **k: {'error': True, 'secret_key': 'fixture-secret'})
    failed = asyncio.run(fresh_module.mcp.call_tool('get_strategy', {'strategy_id': 1}))
    assert failed.structuredContent['secret_key'] == '***'
    assert 'fixture-secret' not in failed.content[0].text


def test_successful_empty_snapshot_is_not_an_error(monkeypatch, fresh_module):
    from mcp.types import CallToolResult

    monkeypatch.setattr(fresh_module, '_get', lambda *a, **k: {'error': '', 'spot_positions': [], 'warnings': []})
    result = asyncio.run(fresh_module.mcp.call_tool('get_account_snapshot', {'credential_id': 1}))
    assert not isinstance(result, CallToolResult) or result.isError is False


def test_strategy_authoring_contract_uses_agent_gateway(monkeypatch, fresh_module):
    monkeypatch.setattr(
        fresh_module,
        "_get",
        lambda path, params=None: {"path": path, "params": params},
    )

    result = fresh_module.get_strategy_authoring_contract()

    assert result["path"] == "/api/agent/v1/strategy-sources/authoring-contract"


def test_package_version_matches_pyproject():
    from quantdinger_mcp import __version__

    root = Path(__file__).resolve().parents[1]
    project = (root / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version = "([^"]+)"$', project, re.MULTILINE)
    assert match
    assert __version__ == match.group(1)


def test_protocol_server_version_matches_package(fresh_module):
    from quantdinger_mcp import __version__

    assert fresh_module.mcp._mcp_server.version == __version__


def test_create_strategy_uses_canonical_deployment_payload(monkeypatch, fresh_module):
    captured = {}

    def fake_post(path, json=None, headers=None):
        captured.update(path=path, json=json, headers=headers)
        return {"strategy_id": 7}

    monkeypatch.setattr(fresh_module, "_post", fake_post)
    out = fresh_module.create_strategy(
        "BTC momentum",
        12,
        25000,
        execution_mode="live",
        credential_id=5,
        leverage_enabled=True,
        leverage=2,
        params={"lookback": 40},
        position_side="long",
        account_risk={"maxDrawdownPct": 10},
        idempotency_key="strategy-create-7",
    )

    assert out == {"strategy_id": 7}
    assert captured["path"] == "/api/agent/v1/strategies"
    assert captured["json"] == {
        "name": "BTC momentum",
        "sourceId": 12,
        "initialCapital": 25000.0,
        "executionMode": "live",
        "credentialId": 5,
        "leverageEnabled": True,
        "leverage": 2.0,
        "params": {"lookback": 40},
        "positionSide": "long",
        "accountRisk": {"maxDrawdownPct": 10},
    }
    assert captured["headers"] == {"Idempotency-Key": "strategy-create-7"}


def test_quick_order_forwards_native_protection(monkeypatch, fresh_module):
    captured = {}

    monkeypatch.setattr(fresh_module, "_get", lambda path, params=None: {"paper_only": True})

    def fake_post(path, json=None, headers=None):
        captured.update(path=path, json=json, headers=headers)
        return {"status": "filled"}

    monkeypatch.setattr(fresh_module, "_post", fake_post)
    out = fresh_module.place_quick_order(
        "Crypto",
        "BTC/USDT",
        "buy",
        0.01,
        tp_price=70000,
        sl_price=60000,
        trailing_stop_pct=0.02,
        trailing_activation_pct=0.05,
        idempotency_key="order-7",
        confirm_order=True,
    )

    assert out == {"status": "filled"}
    assert captured["json"]["tp_price"] == 70000.0
    assert captured["json"]["sl_price"] == 60000.0
    assert captured["json"]["trailing_stop_pct"] == 0.02
    assert captured["json"]["trailing_activation_pct"] == 0.05


def test_stop_strategy_requires_confirmation(fresh_module):
    out = fresh_module.stop_strategy(1)
    assert out.get("error") is True
    assert out.get("status") == 400


def test_place_quick_order_requires_confirmation(fresh_module):
    out = fresh_module.place_quick_order("Crypto", "BTC/USDT", "buy", 0.001)
    assert out.get("error") is True
    assert out.get("status") == 400


def test_close_position_requires_scope_and_confirmation(monkeypatch, fresh_module):
    from mcp.server.auth.provider import AccessToken
    from quantdinger_mcp import oauth_auth

    monkeypatch.setenv("QUANTDINGER_MCP_AUTH_MODE", "hybrid")
    token = AccessToken(token="test", client_id="fixture", scopes=[oauth_auth.READ_SCOPE])
    monkeypatch.setattr(oauth_auth, "get_access_token", lambda: token)
    gateway = Mock(return_value={"status": "submitted"})
    monkeypatch.setattr(fresh_module, "_post", gateway)
    args = dict(credential_id=2, symbol="ZEC/USDT", market_type="swap", position_side="short",
                size=0.013, idempotency_key="fixture-close")

    denied = asyncio.run(fresh_module.mcp.call_tool("close_position", args))
    assert denied.structuredContent["status"] == 403
    assert 'scope="quantdinger.read quantdinger.trade"' in denied.meta["mcp/www_authenticate"][0]
    token.scopes.append(oauth_auth.TRADE_SCOPE)
    unconfirmed = asyncio.run(fresh_module.mcp.call_tool("close_position", args))
    assert unconfirmed.structuredContent["status"] == 400
    with pytest.raises(Exception, match="valid boolean"):
        asyncio.run(fresh_module.mcp.call_tool("close_position", {
            **args, "confirm_order": "yes", "confirm_live_trading": True,
        }))
    gateway.assert_not_called()

    fresh_module.close_position(**args, confirm_order=True, confirm_live_trading=True)
    gateway.assert_called_once_with("/api/agent/v1/quick-trade/close-position", json={
        "credential_id": 2, "symbol": "ZEC/USDT", "market_type": "swap",
        "position_side": "short", "size": 0.013, "order_type": "market",
        "confirm_order": True, "confirm_live_trading": True,
    }, headers={"Idempotency-Key": "fixture-close"})


def test_quick_order_oauth_step_up_reaches_confirmation_without_gateway(monkeypatch, fresh_module):
    from mcp.server.auth.provider import AccessToken
    from mcp.types import CallToolResult
    from quantdinger_mcp import oauth_auth

    monkeypatch.setenv("QUANTDINGER_MCP_AUTH_MODE", "hybrid")
    monkeypatch.setenv("QUANTDINGER_MCP_OAUTH_AUDIENCE", "https://trade.example.com/mcp")
    token = AccessToken(token="test", client_id="fixture", scopes=[oauth_auth.READ_SCOPE])
    monkeypatch.setattr(oauth_auth, "get_access_token", lambda: token)
    gateway = Mock(side_effect=AssertionError("Gateway called before order confirmation"))
    monkeypatch.setattr(fresh_module, "_request", gateway)
    args = dict(market="Crypto", symbol="ZEC/USDT", market_type="swap", side="sell",
                qty=0.013, confirm_order=False)

    denied = asyncio.run(fresh_module.mcp.call_tool("place_quick_order", args))
    assert isinstance(denied, CallToolResult)
    assert denied.isError and denied.structuredContent["status"] == 403
    challenge, = denied.meta["mcp/www_authenticate"]
    assert 'error="insufficient_scope"' in challenge
    assert 'resource_metadata="https://trade.example.com/.well-known/oauth-protected-resource/mcp"' in challenge
    assert 'scope="quantdinger.read quantdinger.trade"' in challenge

    token.scopes.append(oauth_auth.TRADE_SCOPE)
    unconfirmed = asyncio.run(fresh_module.mcp.call_tool("place_quick_order", args))
    assert isinstance(unconfirmed, CallToolResult)
    assert unconfirmed.isError and unconfirmed.structuredContent["status"] == 400
    assert "confirm_order=true" in unconfirmed.structuredContent["body"]["message"]
    assert not unconfirmed.meta
    gateway.assert_not_called()


def test_position_management_confirmation_and_write_oauth_scope(monkeypatch, fresh_module):
    from quantdinger_mcp import oauth_auth
    from quantdinger_mcp.tool_contract import WRITE_TOOLS
    from mcp.server.auth.provider import AccessToken

    name = "adopt_position_management"
    assert oauth_auth.required_scope_for_tool(name, WRITE_TOOLS) == oauth_auth.WRITE_SCOPE
    assert oauth_auth.required_scope_for_tool("list_managed_positions", WRITE_TOOLS) == oauth_auth.READ_SCOPE
    monkeypatch.setenv("QUANTDINGER_MCP_AUTH_MODE", "hybrid")
    token = AccessToken(token="test", client_id="fixture", scopes=[oauth_auth.WRITE_SCOPE])
    monkeypatch.setattr(oauth_auth, "get_access_token", lambda: token)
    assert oauth_auth.authorize_tool_call(name, WRITE_TOOLS) is None
    token.scopes = [oauth_auth.TRADE_SCOPE]
    assert oauth_auth.authorize_tool_call(name, WRITE_TOOLS).isError
    tools = {tool.name: tool for tool in asyncio.run(fresh_module.mcp.list_tools())}
    assert tools[name].annotations.readOnlyHint is False
    assert tools[name].annotations.destructiveHint is True
    assert tools["list_managed_positions"].annotations.readOnlyHint is True
    assert tools[name].inputSchema["required"] == [
        "credential_id", "symbol", "market_type", "side", "source_id", "name",
        "initial_capital", "idempotency_key",
    ]
    assert oauth_auth.tool_security_meta(name, WRITE_TOOLS)["securitySchemes"][0]["scopes"] == [oauth_auth.WRITE_SCOPE]
    monkeypatch.setattr(fresh_module, "_post", lambda *a, **kw: pytest.fail("No request before confirmation"))
    args = dict(credential_id=2, symbol="BTC/USDT", market_type="swap", side="long",
                source_id=9, name="Manage BTC", initial_capital=100, idempotency_key="adopt-1")
    assert fresh_module.adopt_position_management(**args)["error"] is True


@pytest.mark.parametrize("patch", [
    {"credential_id": 0}, {"source_id": True}, {"initial_capital": -1},
    {"confirm_adoption": "true"}, {"side": "buy"}, {"idempotency_key": ""},
])
def test_adoption_schema_rejects_bad_arguments(monkeypatch, fresh_module, patch):
    monkeypatch.setenv("QUANTDINGER_MCP_AUTH_MODE", "static")
    monkeypatch.setattr(fresh_module, "_post", lambda *a, **kw: pytest.fail("Invalid schema reached Gateway"))
    args = dict(credential_id=2, symbol="BTC/USDT", market_type="swap", side="long",
                source_id=9, name="Manage BTC", initial_capital=100, idempotency_key="adopt-1",
                confirm_adoption=True)
    with pytest.raises(Exception, match="validation error|Input validation"):
        asyncio.run(fresh_module.mcp.call_tool("adopt_position_management", {**args, **patch}))


def test_indicator_code_size_rejected_in_mcp(monkeypatch, fresh_module):
    from quantdinger_mcp import security as sec

    huge = "x" * (sec.MAX_INDICATOR_CODE_BYTES + 1)
    with pytest.raises(ValueError, match="KiB"):
        fresh_module.validate_indicator_code(huge)


def test_submit_backtest_uses_strategy_v2_payload(monkeypatch, fresh_module):
    captured = {}

    def fake_post(path, json=None, headers=None):
        captured["path"] = path
        captured["json"] = json
        captured["headers"] = headers
        return {"job_id": "job-test"}

    monkeypatch.setattr(fresh_module, "_post", fake_post)
    out = fresh_module.submit_backtest(
        "def initialize(context):\n    context.set_universe(['USStock:SPY'])\n\ndef handle_data(context, data):\n    pass\n",
        "2024-01-01",
        "2024-06-30",
        params={"fast": 10},
        idempotency_key="same-key",
    )

    assert out == {"job_id": "job-test"}
    assert captured["path"] == "/api/agent/v1/backtest/run"
    assert captured["json"]["params"] == {"fast": 10}
    assert set(captured["json"]) == {
        "code", "startDate", "endDate", "initialCapital", "commission",
        "leverageEnabled", "leverage", "params",
    }
    assert captured["headers"] == {"Idempotency-Key": "same-key"}


def test_compile_strategy_code_forwards_idempotency_key(monkeypatch, fresh_module):
    captured = {}

    def fake_post(path, json=None, headers=None):
        captured.update(path=path, json=json, headers=headers)
        return {"manifest": {"strategyType": "cta"}}

    monkeypatch.setattr(fresh_module, "_post", fake_post)
    out = fresh_module.compile_strategy_code(code="def initialize(context):\n    pass\n", idempotency_key="compile-1")

    assert out == {"manifest": {"strategyType": "cta"}}
    assert captured["path"] == "/api/agent/v1/strategy-sources/compile"
    assert captured["headers"] == {"Idempotency-Key": "compile-1"}


def test_strategy_source_workspace_payloads(monkeypatch, fresh_module):
    calls = []

    monkeypatch.setattr(
        fresh_module,
        "_post",
        lambda path, json=None, headers=None: calls.append(("POST", path, json)) or {"ok": True},
    )
    monkeypatch.setattr(
        fresh_module,
        "_patch_with_headers",
        lambda path, json=None, headers=None: calls.append(("PATCH", path, json)) or {"ok": True},
    )

    fresh_module.save_strategy_source(
        "SPY trend",
        "def initialize(context):\n    pass\n",
        param_schema={"lookback": {"type": "integer"}},
        idempotency_key="source-create",
    )
    fresh_module.save_strategy_source(
        "SPY trend v2",
        "def initialize(context):\n    pass\n",
        source_id=12,
        idempotency_key="source-update",
    )
    fresh_module.restore_strategy_source_version(
        12,
        44,
        idempotency_key="source-restore",
        confirm_restore=True,
    )

    assert calls[0][0:2] == ("POST", "/api/agent/v1/strategy-sources")
    assert calls[0][2]["param_schema"]["lookback"]["type"] == "integer"
    assert calls[1][0:2] == ("PATCH", "/api/agent/v1/strategy-sources/12")
    assert calls[2] == (
        "POST",
        "/api/agent/v1/strategy-sources/12/versions/44/restore",
        {"confirm": True},
    )


def test_source_restore_and_paper_cancel_require_confirmation(fresh_module):
    assert fresh_module.restore_strategy_source_version(1, 2)["error"] is True
    assert fresh_module.cancel_open_paper_orders()["error"] is True


def test_parse_sse_chunk():
    from quantdinger_mcp.security import parse_sse_chunk

    text = (
        'event: snapshot\n'
        'data: {"status":"running"}\n\n'
        'event: result\n'
        'data: {"status":"succeeded"}\n\n'
    )
    frames = parse_sse_chunk(text)
    assert frames[0][0] == "snapshot"
    assert frames[1][0] == "result"
    assert frames[1][1]["status"] == "succeeded"


def test_redaction_handles_camel_case_and_deep_values():
    from quantdinger_mcp.security import redact_secrets

    assert redact_secrets({"clientSecret": "hidden"})["clientSecret"] == "***"
    deep = {"a": {"b": {"c": {"d": {"e": {"f": {"g": {"value": "hidden"}}}}}}}}
    assert "hidden" not in repr(redact_secrets(deep))


def test_position_management_history_transports_account_and_filters(fresh_module, monkeypatch):
    from quantdinger_mcp.oauth_auth import required_scope_for_tool
    from quantdinger_mcp.tool_contract import WRITE_TOOLS
    from unittest.mock import Mock
    get = Mock(return_value={'items': [], 'total': 0})
    monkeypatch.setattr(fresh_module, '_get', get)
    params = {'credential_id': 2, 'symbol': 'BTC/USDT', 'market_type': 'swap', 'position_side': 'long',
        'source_strategy_id': 5, 'start_time': '2026-10-01T00:00:00Z',
        'end_time': '2026-10-02T00:00:00Z', 'page': 2, 'page_size': 10}
    result = asyncio.run(fresh_module.mcp.call_tool('list_position_management_trade_history', params))
    get.assert_called_once_with('/api/agent/v1/trading/position-management/trade-history', params=params)
    assert json.loads(result[0].text)['total'] == 0
    asyncio.run(fresh_module.mcp.call_tool('get_position_management_trade_history', {'credential_id': 2, 'history_id': 11}))
    assert get.call_args.args == ('/api/agent/v1/trading/position-management/trade-history/11',)
    assert get.call_args.kwargs == {'params': {'credential_id': 2}}
    for name in ('list_position_management_trade_history', 'get_position_management_trade_history'):
        assert required_scope_for_tool(name, WRITE_TOOLS) == 'quantdinger.read'


@pytest.mark.parametrize('tool,args', [
    ('list_position_management_trade_history', {}),
    ('list_position_management_trade_history', {'credential_id': 0}),
    ('list_position_management_trade_history', {'credential_id': True}),
    ('list_position_management_trade_history', {'credential_id': 2, 'page_size': 101}),
    ('list_position_management_trade_history', {'credential_id': 2, 'position_side': 'both'}),
    ('get_position_management_trade_history', {'credential_id': 2}),
    ('get_position_management_trade_history', {'credential_id': 2, 'history_id': -1}),
])
def test_archive_tool_schema_rejects_bad_input(fresh_module, monkeypatch, tool, args):
    from unittest.mock import Mock
    get = Mock()
    monkeypatch.setattr(fresh_module, '_get', get)
    from mcp.server.fastmcp.exceptions import ToolError
    with pytest.raises(ToolError, match='validation error'):
        asyncio.run(fresh_module.mcp.call_tool(tool, args))
    get.assert_not_called()
def test_redaction_masks_notification_credentials_and_auth_headers():
    from quantdinger_mcp.security import redact_secrets

    payload = {
        "telegram_bot_token": "telegram-secret",
        "telegramToken": "telegram-alias",
        "webhook.token": "webhook-secret",
        "webhookSigningSecret": "signing-secret",
        "webhook_headers": {
            "Authorization": "Bearer private",
            "X-Api-Key": "header-secret",
            "Content-Type": "application/json",
        },
        "telegram_chat_id": "12345",
        "webhook_url": "https://example.com/hook",
    }

    out = redact_secrets(payload)

    assert out["telegram_bot_token"] == "***"
    assert out["telegramToken"] == "***"
    assert out["webhook.token"] == "***"
    assert out["webhookSigningSecret"] == "***"
    assert out["webhook_headers"]["Authorization"] == "***"
    assert out["webhook_headers"]["X-Api-Key"] == "***"
    assert out["webhook_headers"]["Content-Type"] == "application/json"
    assert out["telegram_chat_id"] == "12345"
    assert out["webhook_url"] == "https://example.com/hook"


def test_redaction_masks_json_encoded_webhook_headers():
    from quantdinger_mcp.security import redact_secrets

    out = redact_secrets({
        "webhook_headers": '{"Authorization":"Bearer private","Content-Type":"application/json"}',
    })

    assert "Bearer private" not in out["webhook_headers"]
    assert '"Authorization":"***"' in out["webhook_headers"]
    assert '"Content-Type":"application/json"' in out["webhook_headers"]
