# QuantDinger MCP Server

The MCP server is a thin, tenant-scoped wrapper over `/api/agent/v1`. It exposes research universes and factors, market data, chart-indicator authoring, Strategy API V2 deployment and backtesting, broker/execution observations, notification automation, bounded jobs, and safety-gated trading.

## Install and run

```bash
pip install "quantdinger-mcp==0.6.2"
export QUANTDINGER_BASE_URL=http://localhost:8888
export QUANTDINGER_AGENT_TOKEN=qd_agent_xxx
quantdinger-mcp
```

`pipx install quantdinger-mcp` and `uvx quantdinger-mcp` are also supported. Use `pip install -e ./mcp_server` only when developing from a repository checkout.

The default transport is `stdio`. Set `QUANTDINGER_MCP_TRANSPORT` to `sse` or `streamable-http` for a network transport. Optional limits include `QUANTDINGER_TIMEOUT_S`, `QUANTDINGER_MCP_JOB_STREAM_MAX_EVENTS`, `QUANTDINGER_MCP_JOB_STREAM_MAX_SECONDS`, and `QUANTDINGER_MCP_JOB_POLL_MAX_SECONDS`.

Network transports bound to a non-loopback host require a separate inbound bearer token. This token authenticates MCP clients and must not be the Agent Gateway token:

```bash
export QUANTDINGER_MCP_TRANSPORT=streamable-http
export QUANTDINGER_MCP_HOST=0.0.0.0
export QUANTDINGER_MCP_PORT=7800
export QUANTDINGER_MCP_PUBLIC_URL=https://mcp.example.com
export QUANTDINGER_MCP_AUTH_TOKEN=replace-with-a-random-32-plus-character-secret
quantdinger-mcp
```

Clients must send `Authorization: Bearer <QUANTDINGER_MCP_AUTH_TOKEN>` to `/mcp` or `/sse`. Authenticated non-loopback listeners require an HTTPS `QUANTDINGER_MCP_PUBLIC_URL`. `QUANTDINGER_MCP_ALLOW_HTTP=true` is only for a trusted private proxy that terminates TLS. For an unauthenticated private ingress that already authenticates every request, `QUANTDINGER_MCP_ALLOW_INSECURE_HTTP=true` remains a separate escape hatch; never use either setting on a directly reachable public listener.

Docker builds use the official PyPI index by default. In regions where it is slow, override it without editing the image definition: `docker build --build-arg PIP_INDEX_URL=https://your-mirror.example/simple .`.

Never place an agent token in prompts, logs, screenshots, source control, or MCP configuration that will be shared. Responses redact credential fields, and clients must not attempt to recover them.

## Tool surface

| Tool group | Scope | Purpose |
|---|---:|---|
| `whoami`, `check_health` | R/public | Identity, allowlists, and liveness |
| `list_markets`, `search_symbols`, `get_klines`, `get_price` | R | Market discovery and data |
| Universe and factor tools | R | Point-in-time research inputs |
| `list_watchlist`, `add_watchlist`, `remove_watchlist` | R/W | Watchlist workspace |
| Indicator authoring, validation, save, link, and read tools | R/W | Chart-only indicators |
| `list_strategy_templates` | R | Strategy API V2 system templates |
| `compile_strategy_code` | W | Compile Strategy API V2 code to its canonical manifest |
| `list_strategy_sources`, `get_strategy_source`, `save_strategy_source` | R/W | Private Strategy API V2 source library |
| `list_strategy_source_versions`, `restore_strategy_source_version` | R/W | Source history and explicitly confirmed restore |
| `create_strategy`, `update_strategy`, `list_strategies`, `get_strategy` | R/W | Strategy API V2 deployments |
| `submit_backtest` | B | Strategy API V2 backtest job |
| `submit_factor_benchmark` | B | Multi-factor out-of-sample benchmark job with false-discovery control |
| `list_jobs`, `get_job`, `wait_for_job`, `stream_job_until_done`, `cancel_job` | R/B | Bounded jobs and confirmed cancellation |
| `runtime_overview`, `stop_strategy` | R/T | Runtime inspection and confirmed stop |
| Broker account, strategy position/trade, and quick-trade observation tools | R | Secret-free execution observations |
| `list_managed_positions` | R | Whole-position strategy assignments |
| `adopt_position_management` | W | Existing Web whole-position adoption and automatic startup |
| `list_position_management_trade_history`, `get_position_management_trade_history` | R | 按账户读取持仓管理归档列表与详情；[使用说明](../docs/agent/持仓管理交易历史_MCP.md) |
| Signal-alert tools | N | Notification task lifecycle and confirmed delivery evaluation |
| `place_quick_order` | T | Confirmed order with token notional caps |
| `close_position` | T | Confirmed live Quick Trade position close |
| `list_portfolio_positions`, `list_paper_orders` | R | Portfolio and paper-order reads |
| `emergency_stop_trading`, `cancel_open_paper_orders` | T | Emergency cancellation and T-token revocation |

指定交易所和产品类型读取 K 线的参数与示例见 [MCP 查询币安金银永续 K 线](../docs/agent/MCP金银永续行情.md)。

Every mutating W/B/N/T tool requires a caller-generated `idempotency_key`; retries of the same request must reuse it. `stop_strategy` requires `confirm_stop=true`. `place_quick_order` requires `confirm_order=true`; a live-capable token also requires `confirm_live_trading=true`. Optional `tp_price`, `sl_price`, `trailing_stop_pct`, and `trailing_activation_pct` are forwarded to the shared Quick Trade execution path. Trailing fields are decimal ratios (`0.02` = 2%). Unsupported venue/market combinations and protection on paper orders are rejected before entry. `pending_fill` means protection is not active yet; `failed` requires checking exchange orders before any further action, not repeating the entry. Server-side trading flags, allowlists, and per-order/per-day notional caps still apply.

## 自选管理

自选管理先通过 `search_symbols` 查询资产和产品，取返回的 `asset_id` 调用 `add_watchlist` 或 `remove_watchlist`。删除需要 `confirm_remove=true`。旧版 `market + symbol` 仍可用，必须精确匹配唯一资产。传入交易所和产品类型时会校验可用性，自选只保存资产。详见 [MCP 自选资产兼容修复](../docs/agent/MCP自选资产兼容修复.md)。

## 查询指定交易产品的行情

`get_klines` 和 `get_price` 共用产品参数。查币安 U 本位合约时传 `market=Crypto`、`symbol=NVDA/USDT`、`exchange_id=binance`、`market_type=swap`。可从搜索结果附带 `asset_id` 和交易所的 `instrument_id`，系统会拒绝不一致或有歧义的查询。响应中的 `exchange_id`、`market_type`、`instrument_id`、`settle_currency` 和 `source` 可用于回查来源。报价回退可能使用同合约的分钟线或日线，以 `source` 和 `quote_type` 为准。旧方式继续走默认行情路由。

## 批量读取 K 线

`get_klines_batch` 使用 R 权限。每个 `items` 项沿用 `get_klines` 的参数，对应一个标的和一个周期。同一批可以混查不同标的及周期，最多 20 项、合计请求 10,000 根。默认返回标准 K 线对象，也可传 `bar_format="compact"`。详见[批量 K 线接口](../docs/agent/批量K线MCP接口设计.md)。

## 批量读取行情摘要

`get_market_summary` 使用 R 权限。`items` 每项可只传 `symbol` 和 `timeframes`，默认市场为 `Crypto`。指定产品时沿用 `get_klines` 的参数，成对传 `exchange_id`、`market_type`，可附带目录中的 `asset_id` 或 `instrument_id`。同批共享 `as_of`，每个产品周期独立返回质量结果。使用 `bar_format="compact"` 获取紧凑 K 线。参见 [M01 行情摘要接口](../docs/agent/行情事实摘要MCP接口设计.md)。

## Strategy API V2 workflow

整仓接管工具要求 `confirm_adoption=true`，复用页面的整仓登记及自动启动；使用 W / `quantdinger.write`，不套用快捷开仓的 T、模拟模式或额度开关。参数与恢复边界见 [MCP 整仓接管](../docs/agent/MCP_POSITION_MANAGEMENT_CN.md)。

Executable strategy code must define `initialize(context)` and declare its universe and subscriptions. It must provide `handle_data`, `on_rebalance`, or a scheduled callback. The manifest owns instruments, markets, frequencies, factor dependencies, warmup, and leverage policy.

Compile and save a source before creating a stopped deployment:

```text
compile_strategy_code(code="...Strategy API V2 Python...", idempotency_key="compile-btc-momentum-v1")
save_strategy_source(name="btc-momentum", code="...Strategy API V2 Python...", idempotency_key="save-btc-momentum-v1")
```

Use the returned source id:

```text
create_strategy(
  name="btc-momentum",
  source_id=12,
  initial_capital=10000,
  execution_mode="signal",
  params={"lookback": 40},
  idempotency_key="deploy-btc-momentum-v1"
)
```

Run a backtest directly from V2 code:

```text
submit_backtest(
  code="...Strategy API V2 Python...",
  start_date="2025-01-01",
  end_date="2025-12-31",
  initial_capital=10000,
  params={"lookback": 40},
  idempotency_key="btc-momentum-2025"
)
```

Market, symbol, and timeframe are not backtest parameters. They come from the compiled strategy manifest. Use `wait_for_job` or `stream_job_until_done` to obtain the result.

Indicators are chart-only. Validate and save them through the indicator tools, then convert the idea into Strategy API V2 code before using `submit_backtest` or `create_strategy`.

Restoring a source snapshot requires `confirm_restore=true`. The emergency stop requires confirmation, attempts to cancel agent-originated live orders, cancels paper orders, revokes every active tenant T token, and reports exchange cancellations needing human follow-up.

The optional Docker network service is enabled explicitly:

```bash
QUANTDINGER_AGENT_TOKEN=qd_agent_xxx \
QUANTDINGER_MCP_AUTH_TOKEN="$(openssl rand -hex 32)" \
docker compose --profile mcp up -d --build mcp
```

## Development

```bash
pip install -e './mcp_server[dev]'
pytest mcp_server/tests
```

## Notifications

`send_notification(title, message, idempotency_key, level="info")` uses existing
Agent scope `N` and hybrid OAuth `quantdinger.write`, like the alert tools.
The key is required and forwarded as `Idempotency-Key`; the Agent Gateway
replays the original response for retries. Only the saved, enabled user Webhook
is used, with the existing sender's timeout and retry behavior. No notification
schema migration or additional permission is needed. See
[configuration and testing](../docs/agent/MCP_NOTIFICATIONS.md) and
[中文说明](../docs/agent/MCP_NOTIFICATIONS_CN.md).

## 计划模块

新增 18 个计划读写工具，使用 R/W 权限保存草稿、修订、分析引用、信号判断、已有交易关联和复盘，不调用交易执行。详情见[计划管理](../docs/trading/计划/MCP接入.md)。数字货币实盘快捷开仓需填写 `entry_reason`，沿用开仓原因保存市场状态和想法；现货卖出、平仓和撤单规则不变。
