# 批量 K 线接口 get_klines_batch 设计

状态：已确认实施。落在现有 `backend_api_python/app/market/` 模块，面向需要一次读取多个标的或周期的 Agent。

## 一、需求与验收

- 新增只读 MCP 工具 `get_klines_batch` 和 HTTP `POST /api/agent/v1/klines/batch`，沿用 `R` 权限。单个请求项等价于一次现有 `get_klines`。
- `items[]` 每项必填 `market` 和 `symbol`。可填 `timeframe`（默认 `1D`）、`limit`（默认 300，范围 1～2000）、`before_time`（可选 Unix 秒）、`exchange_id`、`market_type`、`asset_id`、`instrument_id`。同一批次支持多个标的查同一个周期，也支持同一个标的查不同周期，可以混合提交。每项对应一个标的和一个周期。产品参数缺省和 Crypto 精确产品配对规则与现有接口一致。
- 首版建议最多 20 项，每批请求的 `limit` 总和不超过 10,000。批次复用调用权限和相同取数项，按原始请求顺序返回。超过容量和无效外层结构返回 HTTP 400。单项参数、权限、上游失败通过项目状态表达。权限拒绝项不查目录、不取行情。
- 返回标准 K 线的 `time/open/high/low/close/volume`，保留现有历史分页、最新 K 线、来源和成交量口径。默认对象数组，可用 `bar_format="compact"` 返回固定列与数组行。首版不增加指标、收盘过滤选项或数据库写入。
- 有效批次 HTTP 200，返回 `items` 与 `coverage`。每项有 `request_index` 和 `status`，成功有现有单项的市场、标的、周期、条数、K 线及已有的身份字段。现有 K 线服务返回空序列时标记 `empty`，沿用单查空结果语义。可观察到的取数异常或权限拒绝标记 `error`，保留稳定错误码及空 K 线。批次统计为 `requested / ok / empty / error`。

默认查询和指定产品可放入同一批次。

```json
{
  "items": [
    {"market": "Crypto", "symbol": "BTC/USDT", "timeframe": "4H", "limit": 120},
    {"market": "Crypto", "symbol": "BTC/USDT", "timeframe": "1D", "exchange_id": "binance", "market_type": "swap"},
    {"market": "USStock", "symbol": "AAPL", "timeframe": "1D", "limit": 60}
  ],
  "bar_format": "compact"
}
```

## 二、调用流程

```mermaid
flowchart TD
    M["MCP get_klines_batch"] --> H["Agent Gateway POST · Flask API 进程"]
    H --> A["R 鉴权与批次校验"]
    A --> P["逐项核验市场、标的及精确产品"]
    P -->|权限或参数失败| O["按请求顺序组装结果"]
    P -->|有效项| B["market 批量协调和相同请求复用"]
    B --> K["KlineService.get_kline"]
    K --> D["现有市场路由、缓存及数据源"]
    D -->|K 线、空序列或异常| O
```

行情读取沿用现有服务及其缓存。网关的限流、权限与审计沿用现有 R 工具。该接口没有业务写入、下单、计划变更或后台任务。并发上限建议沿用已有行情摘要的 4 个工作线程，等候上限 45 秒。超时或异常只影响未完成的项。限流和上游重试按现有服务执行，批量层不叠加重试。

## 三、复用与实施步骤

1. **固定接口契约。** 在 `docs/agent/agent-openapi.json` 增加路由。MCP 的单项模型使用现有 `get_klines` 字段、类型和默认参数。核对 R 只读注册，检查提交了 21 项或申请超过 10,000 根时不会触发行情请求。
2. **复用参数与产品路由。** 将 Agent 行情入口现有的精确产品解读改为接受显式参数映射的共享逻辑。单查继续传原 Query 参数，批查传本项 JSON 参数。保持原单查在目录缺失、标的冲突和周期规范上的约定。现有市场和标的权限校验在 Flask 请求线程完成。
3. **接批量服务与传输。** 在 `app/market/klines_batch.py` 处理批次、重复项、响应顺序及失败汇总。每个已核验项直接调用 `KlineService.get_kline()`。新增 Agent 路由和 MCP 转发。复用现有取数、限流、缓存和分页，摘要与批量 K 线各自成入口。
4. **回归单查与批查。** 对同样的参数、同一模拟行情比较单查和批查。检查默认现货路由、指定同名永续、已有股票市场读取，以及查询较早页面。测试重复项只触发一次取数，同时保留两个结果位。覆盖无权限、输入无效、空序列、超时、一项失败但其他成功、紧凑格式和 MCP 转发。真实验收使用公开行情读取，发布另行授权。

## 四、关键流程伪代码

```text
验证 R 权限，校验 items 结构、条数和总量预算
逐项归一参数，校验市场与标的权限，复用现有产品解析
拒绝项记录错误，其余按完整取数参数去重
通过 KlineService 执行已核验的读取项
已完成返回 K 线或空状态，异常及未完成项返回对应错误
按请求顺序展开结果，可选压缩为固定列数组，生成覆盖统计
```
