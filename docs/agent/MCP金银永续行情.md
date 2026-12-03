# MCP 查询币安金银永续 K 线

## 已确认的问题与验收

截至 2026-12-03，官方后端 [v6.0.7](https://github.com/OpenByteInc/QuantDinger/releases/tag/v6.0.7) 与 `main` 同指向 `c791a9c`，官方 MCP 包版本为 0.6.2。网页 K 线接口支持选择交易所和产品类型，但官方 MCP `get_klines` 与 Agent Gateway 的 `GET /api/agent/v1/klines` 都缺少这两个参数。服务收到的是未指定行情来源的查询，因而可能使用默认交易所或现货路径，币安金银永续就可能返回零根 K 线。相关的[官方 PR #296](https://github.com/OpenByteInc/QuantDinger/pull/296) 已关闭且未合并，改动也未涉及 MCP 或 Agent K 线路由。

| 验收场景 | 应看到的结果 |
| --- | --- |
| 分别查询 `XAU/USDT` 和 `XAG/USDT`，同时传 `exchange_id=binance` 和 `market_type=swap` | 行情服务收到 Binance swap，按请求返回 K 线。1H 样本相邻时间戳间隔 3600 秒。 |
| 两项均省略 | 保留原参数、默认行情路径和响应格式，历史分页继续使用 `before_time`。 |
| 只给一项、值为空或无效，或用于非 Crypto 市场 | Agent 返回 HTTP 400，行情服务不被调用。 |
| Token 缺少 R 权限，或市场、品种超出白名单 | 沿用现有权限拒绝，行情服务不被调用。 |
| 明确指定币安永续但无数据 | 继续返回 `count=0` 和空列表，不切换到现货或其他交易所。 |

## 调用与复用

```mermaid
flowchart TD
    A["MCP 进程 get_klines"] --> B["后端 Agent Gateway 检查 R 权限和白名单"]
    B -->|拒绝| C["现有权限错误"]
    B -->|通过| D{"交易所和产品参数"}
    D -->|都省略| E["KlineService 原默认路径"]
    D -->|配对且合法| F["KlineService 使用指定的交易所和产品"]
    D -->|缺项或非法| G["HTTP 400"]
    F --> H["现有行情源和按交易所、产品隔离的缓存"]
```

MCP 只转发同名参数，Agent 在原鉴权之后复用支持的交易所列表和 `spot`、`swap` 类型集合。底层复用 `KlineService.get_kline`。新增参数仅作用于 Crypto K 线读取。沿用现有 Token、部署配置和缓存机制，无需迁移数据库。网页自选已由官方前端提供。

## 关键伪代码

```text
MCP get_klines(原参数, exchange_id=None, market_type=None):
  仅转发调用方提供的字段，继续通过原 Agent HTTP 客户端读取

Agent GET /klines:
  检查 R 权限、市场及品种白名单
  都省略 → 按原参数读取 K 线
  有传入 → 核对 Crypto、两项非空、支持的交易所及 spot/swap
  校验失败 → 返回 400，不调用行情服务
  校验通过 → 把交易所和产品传入原行情服务，返回原格式
```

## 调用示例

```json
{"market":"Crypto","symbol":"XAU/USDT","timeframe":"1H","limit":3,"exchange_id":"binance","market_type":"swap"}
```

用 MCP 工具 `get_klines` 提交这组参数，查询白银时把 `symbol` 换成 `XAG/USDT`。自托管 HTTP 模式需要配套更新后端和 MCP 服务。
