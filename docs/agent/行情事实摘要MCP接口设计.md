# M01 标准化行情摘要需求与接口设计

本设计已进入开发分支实现。后端与 MCP 使用同一接口口径，线上尚未部署。

## 一、需求与验收边界

- 保留九个数据域 `instrument`、`price`、`moving_average`、`momentum`、`volatility`、`range`、`volume`、`recent_bars`、`quality`。M01 负责取数、标准化计算和质量校验。研究判断继续由 M02 机会雷达和 M05 计划跟踪负责，原规则及权限沿用。
- 支持多标的、多周期批量查询，周期为 `1W / 1D / 4H / 1H`。同一批次共用一个 `as_of`，各产品、各周期独立返回成功、部分成功或失败。产品身份只返回一次，公共计算配置只返回一次。
- `price`、`momentum`、`volume`、`recent_bars` 沿用原定数据范围。仅新增产品分类和实际行情接口、ATR 配置以及区间百分比距离。支持紧凑 K 线。数据不足的指标给出 `null`，保留真实的零值。
- 服务端完整校验，精简正常输出，异常时报告缺口或来源问题。用同一行情服务返回的标准 OHLCV 对照独立复算，并以全部自选标的验收批量耗时和传输体积。
- 当前目录可提供 `product_type` 和 `api_family`。具体产品的周期支持、源时间边界与成交量语义要逐项验收。已找到 M05 的操作规则，M02 的实际流程入口未在本仓库定位，联调时以用户正在使用的 M02/M05 版本和基线输入为准。

### market 行情读取模块

在 `backend_api_python/app/market/` 下集中实现行情读取能力。首个入口是 M01 行情摘要，接收调用者范围和批量请求，返回各产品周期的摘要与批次统计。未来的批量 K 线入口可在同级新增，复用精确产品解析、原生周期边界和同源 K 线读取；批量 K 线的时间窗、条数、分页和响应契约届时独立设计。

| 文件 | 职责 |
| --- | --- |
| `source.py` | 确认精确产品及实际源，处理各周期的收盘边界、取数窗口、原始量及数据质量证据 |
| `summary_calculation.py` | 接收已核验的 K 线，复用指标函数，计算摘要的数值和可计算性 |
| `summary.py` | 行情摘要的批量入口，负责统一 `as_of`、单项失败隔离、摘要响应和覆盖统计 |

本次实施范围为行情摘要。HTTP 路由和 MCP 工具在各自现有注册目录接线，承担鉴权、参数转发和协议封装。未来批量 K 线可使用独立 MCP 工具，避免把摘要字段附加到 K 线响应。产品目录、行情、日历、TA-Lib 继续通过现有入口调用。现有 `app/market_state/` 保有 LLM 分析和定时任务，M02 和 M05 通过只读接口消费 M01 的事实输出。

## 二、接口与质量契约

### 请求及默认值

建议 MCP 工具与 HTTP 都采用批量契约。工具名为 `get_market_summary`，HTTP 为 `POST /api/agent/v1/market-summary`，走 R 权限。Agent Gateway 的现有幂等要求只适用于 W/B/N/T 非查询请求，R 类 POST 无需 `Idempotency-Key`。

```json
{
  "as_of": "2026-12-09T12:05:00Z",
  "items": [
    { "symbol": "BTC/USDT", "exchange_id": "binance", "market_type": "swap", "timeframes": ["1W", "1D", "4H", "1H"] },
    { "symbol": "XAU/USDT", "exchange_id": "binance", "market_type": "swap", "timeframes": ["4H", "1H"] }
  ],
  "recent_bars_limit": 5,
  "bar_format": "compact"
}
```

产品参数沿用 `get_klines` 的约定。每项可只传 `symbol` 和 `timeframes`，`market` 可省略且默认 `Crypto`，当前仅支持此市场。省略产品定位参数时走现有默认行情，`quality.source` 返回 `default_kline_route`，未经返回值确认的目录身份为 `null`。显式定位时成对传 `exchange_id`、`market_type`，还可传 `asset_id` 和 `instrument_id` 并核验一致。周期大小写归一，输出用大写。单产品就是长度为 1 的数组。请求不传 `as_of` 时只读一次 UTC 时钟；传入时须带时区，范围为 Unix 纪元起至服务器当前时间。最近 K 线默认 5 根，允许 1～60 根，默认对象格式，也可传 `compact`。单次最多 20 个产品项和 80 个产品周期组合。超过上限的自选名单分批复用同一 `as_of`。

### 成功响应

外层复用 `{code,message,data}`。 `data` 含根级 `schema_version:1`、`as_of`、`calculation_config`、`coverage` 和 `items[]`。

- `calculation_config` 保留窗口 120、前置 1、SMA 7/20/90、均线变化窗口 5、动能 3/5/10/20、涨跌平窗口 10、ATR 周期 14、区间 10/20/60、前置均量 5/20 及单位。新增 `atr_smoothing:"wilder"`、`atr_change_window:5`。每周期的 `period_config` 单独放 `period_seconds`、`candle_origin_seconds` 和 `atr_seeded_at`。
- `coverage` 分 `products` 与 `series` 两组，均为 `requested / ok / partial / error`。全部周期 `ok` 的产品计作 `ok`，全部周期 `error` 计作 `error`，其余计作 `partial`。按请求产品和其唯一周期统计，组内后三项之和等于 `requested`。
- `items[]` 按输入顺序返回。单项包含 `request_index`、`status`、`instrument`、`periods`。产品身份为 `asset_id,market,symbol,exchange_id,instrument_id,market_type,base_currency,settle_currency,product_type,api_family`。产品分类来自目录，实际行情 API 族须与取数路径核验一致。 `periods` 按周期键返回 `period_config` 和除产品身份之外的八个数据域。
- 批次格式、全局权限或容量不合法时沿用 HTTP 请求错误。已接受的批次返回 HTTP 200，单项无权限、身份冲突或行情源失败单独记录。无权限项目直接拒绝上游查询，`instrument=null`，通过 `request_index` 关联。按原输入回显结果，重复周期计算一次，同批完全相同的产品周期共享一次取数和计算。批次取数与计算阶段最多等待 45 秒，已完成的周期正常返回，未完成的项标记 `batch_timeout`。

### 质量结构

正常项只包含 `status`、`source`、`valid_count`、`actual_close_at`。 `source` 使用简短的实际提供方和接口标识，聚合来源也应可识别。 `actual_close_at` 表示最新参与计算的 K 线结束时间。

异常时按证据增加 `contiguous_count`、`expected_close_at`、`lag_periods`、`duplicates`、`gaps`、`anomalies`、`missing_fields`、`reasons`；诊断取数时效且掌握实际时间时增加 `fetched_at`。 有有效 K 线时，`missing_fields` 列出 `volume.relative_to_prev_20` 等具体路径。没有有效 K 线时，该字段列出无法计算的数据域，并省略逐槽缺口。原因代码例如 `latest_bar_missing`、`product_identity_conflict`、`timeframe_mismatch`。 `requested_count`、`coverage_pct`、`window_start_at`、`input_sha256` 默认仅保留在服务端内部。

状态口径建议为：完整且可核验是 `ok`；落后或有缺口但部分数据可信是 `partial`；无有效 K 线、产品冲突或周期无法核验是 `error`。保留固定指标键，不可计算填 `null`；无可用 K 线时返回空数组。

## 三、取数、计算与复用

用 `get_catalog_product()` 获取产品并核对精确路由。用 `candle_origin()` 和 `completed_candle_open()` 处理交易所原生周线和其他周期。固定 `as_of` 后，取最近应收盘时点及之前的 119 个槽位，再取紧邻前置 1 根供 TR 使用。数据源可能带回正在形成的 K 线时多取一根。按时间槽核对周期、价格、缺口和重复，缺口不拼接为连续历史。UTC ISO 8601 用于截止时间、收盘和极值时刻，K 线开盘时间用 Unix 秒。百分点用数值表达，2.5 表示 2.5%；相对成交量等比率用倍数表达。 [行情工厂](../../backend_api_python/app/data_sources/factory.py) · [产品目录](../../backend_api_python/app/services/market/product_catalog.py) · [K 线日历](../../backend_api_python/app/data_sources/candle_calendar.py)

M01 直接调用项目现有的 `KlineService.get_kline()`，采用标准 K 线的成交量数值。计算配置用 `volume_basis=provider_reported`。接口有已知单位时返回具体单位，未知时单位为 `null`，有效成交量、均量和量比仍然计算。该口径沿用标准行情可能存在的舍入、去重及历史覆盖处理。与产品类型不匹配的特殊 API 接口族返回 `unsupported_api_family`。 [K 线服务](../../backend_api_python/app/services/kline.py) · [K 线格式化](../../backend_api_python/app/data_sources/base.py)

令 t 是最新有效的已收盘 K 线。零分母或必要数据缺失时返回 `null`。

| 数据域 | 计算规则 |
| --- | --- |
| `price` | 开高低收及前收。涨跌幅为 100 × (本收÷前收−1)，振幅为 100 × (高−低)÷前收。实体、上影和下影分别除以当根高低差再乘 100。 |
| `moving_average` | SMA7、SMA20、SMA90 为连续 N 根收盘价算术平均。 `avg_change_5_pct` 用连续 6 个 SMA 点计算 5 个相邻环比的算术平均再乘 100。`price_distance_pct` 为 100 × (收盘÷当前 SMA−1)。仓库已支持 SMA 序列计算，M01 变化率当前属于实施契约。 |
| `momentum` | 3/5/10/20 周期累计涨跌幅为 100 × (本收÷N 根前收盘−1)。最近 10 根逐根和各自前收比较，计涨、跌、平。 |
| `volatility` | TR 取高低差、最高与前收差绝对值和最低与前收差绝对值中的最大值。连续首 14 个有效 TR 平均初始化 ATR，后续为 (13×上一根 ATR＋当前 TR)÷14，遇缺口重新初始化。`atr_seeded_at` 为用于最新 ATR 的初始化段中第 14 个有效 TR 所对应的 K 线**收盘时刻**。ATR 百分比为 100×ATR÷收盘，TR 比率为当前 TR÷前一根 ATR。建议 `atr_change_pct` 为 100×(当前 ATR÷5 根前 ATR−1)，分母来自同一连续段。 |
| `range` | 最近 10/20/60 根分别返回高、低和对应开盘时刻，极值并列取最近。宽度为高−低，宽度百分比为 100×宽度÷低，价格位置为 100×(收盘−低)÷宽度。保留到边界的价格距离，增加 `distance_to_high_pct=100×(高−收盘)÷收盘` 和 `distance_to_low_pct=100×(收盘−低)÷收盘`。另给排除当前 K 线的前 N 根历史高低及时间。 |
| `volume` | 标准 K 线当前成交量、已知单位、前 5/20 根均量和当前量÷前置均量的倍数。保留行情服务返回的零值，缺失量返回 `null`。 |
| `recent_bars` | 实际已收盘 K 线从旧到新。对象为 `open_time,open,high,low,close,volume`；紧凑格式带固定 `columns` 与 `rows`。长度参数只影响输出。 |

指标调用复用 `compute_talib_indicator("SMA"/"TRANGE"/"ATR")`。把已核验的连续窗口交给指标函数，M01 层负责区间、平均变化率、比值和质量组装。原市场状态分析的 MA25、提示词、存储与调度延续原流程。 [指标适配器](../../backend_api_python/app/services/factors/talib_adapter.py)

## 四、调用流程与验收

```mermaid
flowchart TD
    M["MCP get_market_summary"] --> R["HTTP Agent Gateway · R"]
    R --> B["校验批次 · 固定一个 as_of"]
    B --> I["逐项确认权限与精确产品"]
    I -->|通过| K["每周期按日历取得同源 K 线"]
    I -->|拒绝| E["记录单项 error"]
    K --> S["校验槽位 · 计算指标并标记质量"]
    S --> O["聚合覆盖 · 组装紧凑响应"]
    E --> O
```

```text
批量摘要(调用者, 请求):
    校验 R、批次结构和上限，固定一个 UTC as_of
    每项先校验市场和标的权限，再查唯一产品
    对合法产品的每个周期按日历读同源目标窗口及前置点
    根据返回的标准 K 线核对时间、OHLC、成交量及缺口
    用连续数据计算指标；不足的字段给出 null
    单项失败则供应对应质量状态，继续其余项目
    按输入顺序组装身份、周期数据和汇总覆盖
```

数值、异常和契约必须先用合成样本验证，再用只读真实行情独立复算。按同一时点验证全部自选的四周期覆盖及耗时、字节数。M02、M05 以固定行情和原规则前后对照进行只读联调，记录初筛和计划跟踪所需证据、工具次数、响应体积和耗时。

[分步实现计划](../superpowers/plans/2026-12-10-m01-market-summary.md)

## 五、KlineService 接入

M01 每个标的周期调用一次现有 `KlineService.get_kline()`。显式指定产品时沿用 Agent 精确 K 线调用，传原生编号、交易所、产品类型和按 `as_of` 算出的收盘边界。默认行情把 `as_of` 和 `closed_only` 交给行情服务。底层用交易所日历校验历史右边界，摘要再按返回的开盘时间核对窗口，并保留结束时间恰好等于截止边界的 K 线。底层行情服务继续负责路由、原生分页、限流和适配。M01 使用返回的标准 K 线直接计算，兼容该服务现有的单位和精度。

统一保留九个数据域。M01 在已有 K 线内核对缺口、重复、过期和异常值。如果现有行情服务因上游错误或历史覆盖要求返回空序列，摘要报告 `no_valid_bars` 和空指标。对源接口未给出的成交量单位使用 `null`，同一序列的有效成交量仍参与计算。

未来的批量 K 线也可复用同一服务。本次对外市场范围保持已验收的 Crypto 现货和永续，市场扩展需核验相应产品路由及交易日历。
