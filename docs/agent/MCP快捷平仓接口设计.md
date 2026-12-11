# M07 MCP 快捷平仓接口设计

状态：待审查。调研基线为 `26a6e746`。本文只确认设计，业务实现待需求方审查。

## 1. 需求与复用边界

用户明确要求对指定账户、交易产品和仓位执行平仓时，MCP 调用 `close_position`。它与 `place_quick_order` 同属 M07 交易执行，使用现有 Quick Trade 的产品解析、仓位核对、市价与限价执行、成交记录和费用核验。

| 能力 | 已核对的实现 | MCP 接入方式 |
| --- | --- | --- |
| 产品与账户 | 网页平仓通过凭证定位交易所，经 `build_product_aware_config` 校验精确目录产品和账户环境 | 复用解析和账户能力；从凭证得出交易所，选填 `asset_id` 消解同名产品 |
| 现货与永续 | 网页入口支持 `spot` 和 `swap`；现货走可卖余额限制，只能平多；永续按仓位腿和账户模式执行 | 支持现有 Quick Trade 可执行组合，沿用精度、合约乘数、逐仓或全仓及适配器语义 |
| 市价与限价 | 市价使用 `submit_market_close`；限价使用 `place_live_limit_order`，合约带平仓方向与只减仓意图 | 两种订单类型均接入，限价继续沿用既有 GTC 和限价保护 |
| 交易所 | 客户端工厂、仓位读取和下单分支中有 Binance、OKX、Bitget、Bybit、Gate、HTX 的现有实现 | 对三段路径均可用且通过隔离用例的实际组合承诺支持；沿用已启用场所和账户限制，未覆盖的组合在验收中列明 |
| 券商 | 网页平仓入口有桌面券商拒绝逻辑，产品解析以 Crypto 目录为基础 | 复用现有拒绝边界；独立券商平仓能力不纳入本次 |
| 仓位范围 | 网页已有账户仓位和 `system_tracked` 两种范围 | 账户级平仓继续按指定仓位执行；复用 Quick Trade 成交净量，不新增策略归属识别或禁止受管理仓位的规则 |

适配器存在不等于该交易所的每种产品、账户模式和订单类型均可用。实现验收以 `产品解析 → 仓位读取 → 平仓下单` 三段路径及已有场所限制为准，不按交易所写第二份业务规则。

复用依据：[网页平仓入口](../../backend_api_python/app/routes/quick_trade.py)、[网页请求 schema](../../backend_api_python/app/openapi/schemas/high_risk.py)、[产品解析](../../backend_api_python/app/services/quick_trade/products.py)、[客户端工厂](../../backend_api_python/app/services/live_trading/factory.py)、[市价平仓](../../backend_api_python/app/services/quick_trade/orders.py)、[限价执行](../../backend_api_python/app/services/pending_orders/live_order_phases.py)。

### 最小代码接入点

`routes/quick_trade.py::close_position` 已经包含完整的平仓编排和现有支持范围。本次优先在同文件中把该路由拆成薄的网页适配层和一个可调用函数，例如 `execute_quick_trade_close(body, *, user_id, ...)`。保留原有校验顺序和业务分支，不整段迁移到新目录。执行函数显式接收账户所属用户并返回普通结果；网页适配层从 `g.user_id` 取用户，保留已有装饰器及网页响应，Agent 适配层使用 `current_user_id()`、同一把执行锁及 Agent 响应包络。

两条入口继续使用原有的产品解析、实时仓位匹配、数量和精度计算、现货余额、市价或限价下单、成交和费用处理。同一个函数只在 Agent 请求具备稳定提交标识时接入提交前台账写入和原单回查，网页继续使用原有记录时机。底层适配器、持仓管理和策略执行均无需为接入新增业务路径。

## 2. 调用契约

- MCP 工具 `close_position`。Agent API 为 `POST /api/agent/v1/quick-trade/close-position`。
- 账户和产品由 `credential_id`、`symbol`、`market_type` 标识。凭证和标的必填，`market_type` 显式传 `spot` 或 `swap`。`asset_id` 可选。现有精确产品校验保持生效。
- `position_side` 取 `long` 或 `short`，沿用网页单一匹配时可省略的规则。双向都有仓位时明确指定方向；同方向仍匹配多条仓位时沿用现有冲突处理。
- `order_type` 默认 `market`，限价必填有限、正数 `price`。下单方向由已有仓位推导，保证金模式与杠杆沿用仓位数据。

| 数量方式 | 输入 | 处理 |
| --- | --- | --- |
| 指定数量 | `size > 0`，可省略 `close_scope` | 单位为基础资产数量，沿用网页的仓位及可卖余额上限和交易所精度；返回请求量、实际送单量 |
| 平掉所选仓位 | 显式 `close_scope="full"`，省略 `size` | 使用执行时交易所返回的最新仓位数量 |
| 平 Quick Trade 净仓 | `close_scope="system_tracked"`，省略 `size` | 仅用于永续，取实时仓位和现有 Quick Trade 同方向净量的较小值 |

MCP 和 Agent API 显式要求选择数量方式。网页已有 `size=0` 和省略参数的默认全平语义由原入口保持。现有网页在同时传入正数 `size` 和 `system_tracked` 时，显式数量分支先执行，只按账户仓位限量。本次 Agent 契约拒绝同时传 `size` 和 `close_scope`，避免调用方误解系统净量限制。网页仍按原有契约走原分支，不在此需求中调整。

- MCP 写操作沿用 `confirm_order`、`confirm_live_trading` 和 `idempotency_key`。Agent API 请求体显式校验两项确认，幂等键经 `Idempotency-Key` 请求头传递。来源由服务端设为 `agent_mcp`。
- 使用现有 Agent 响应包络。返回 `trade_id`、`client_order_id`、交易所订单号、产品和方向、`requested_size`、`submitted_size`、`filled_size`、`avg_price`、订单状态。数量按基础资产口径给出。全平和系统净量模式的 `requested_size` 使用解析出的目标数量。
- 区分已提交、部分成交、已成交、已撤销、明确拒绝、结果未知。订单已成交表示该订单成交；`close_complete` 和 `remaining_size` 仅在现有仓位核验能证实时提供，其余返回 `null`。限价已挂出和部分成交均不能当作平仓完成。
- 入参及未确认返回 400，缺少权限返回 403，无匹配仓位或凭证不可见返回 404，仓位歧义或执行锁冲突返回对应的校验错误或 409。提交结果未知返回 202，携带本地记录和订单标识，禁止 MCP 引导自动换键重发。确切错误码及响应示例随实现同步到 Agent OpenAPI。

## 3. 权限与进程边界

| 入口 | 权限与校验 |
| --- | --- |
| 网页 | 保留用户登录、交易角色、网页 schema、现有响应与执行锁 |
| MCP | 工具在交易权限表和写工具表登记，要求 OAuth `quantdinger.trade`，在进入 Gateway 之前检查用户确认 |
| Agent API | `agent_required(SCOPE_T)`，保留交易角色、限流、租户审计和幂等。校验账户归属、市场及标的范围、两项实盘开关与确认；`paper_only` 拒绝实盘平仓，不模拟平仓 |
| Quick Trade | 用凭证归属和产品目录确定执行身份；沿用实时仓位、方向、精度和账户现有保证金配置。开仓纪律、开仓理由、开仓额度及保护单配置不接入平仓路径 |

真正缺少 OAuth 权限时，使用同批补丁的 scope challenge。Agent Token 不足、交易业务拒绝与提交结果未知保持各自错误语义。审计只包含必要的租户、请求关联、交易记录和结果，凭证与令牌不进入记录。

```mermaid
flowchart TD
  W["网页平仓"] --> WA["用户登录、交易权限及执行锁"]
  M["MCP close_position"] --> MA["OAuth 交易权限和明确确认"]
  MA --> A["Agent Gateway<br/>T 权限、实盘开关、账户、幂等及执行锁"]
  WA --> Q["API 进程内复用现有 Quick Trade 平仓函数<br/>产品解析、实时仓位、数量计算"]
  A --> Q
  Q --> D{"订单类型"}
  D -->|市价| E["submit_market_close"]
  D -->|限价| L["place_live_limit_order"]
  E --> V["现有交易所适配器"]
  L --> V
  V -->|确认受理或拒绝| R["Quick Trade 台账和响应"]
  V -->|提交结果未知| U["保留本地记录和客户端订单号<br/>回查原单"]
  R --> S["现有成交和费用对账"]
```

## 4. 幂等与中断处理

复用 `qd_agent_idempotency` 的请求指纹和应答重放、Quick Trade 执行锁及 `qd_quick_trades` 台账。现有 Gateway 的 `started` 记录超时后可被重新占用，且网页平仓运行时随机生成客户端订单号、ACK 后落账，因此只把现有网页函数包进 Agent 路由会留下重复提交窗口。

1. 同一 Agent Token、方法、路由和幂等键复用 Gateway 的请求指纹。同键不同请求为 409。并发进行中的请求沿用现有 409。同一已完成响应按现有 Gateway 重放。
2. Agent 平仓使用在该幂等命名空间内稳定且符合适配器约束的 `client_order_id`。在同一个账户、产品执行锁内先按租户、凭证、客户端订单号检查旧记录。随后完成实时仓位与数量准备，以 `source=agent_mcp` 写入唯一一次提交意图，使用现有 `persist_quick_trade` 持久化；写入失败时不调用交易所。意图存在时本请求不能再次提交。
3. 订单受理时按原记录 ID 更新订单号、成交、费用等，继续使用既有对账与订单绑定。明确拒单写明失败原因。若交易所中断、响应无法确认，或受理后写回失败，持久意图仍可关联原请求。即使 Gateway 的过期占用允许进入处理器，也只根据旧记录与可用的交易所查单能力回查，结果未确认时保持未知。交易所是否支持按客户端订单号直接查单逐适配器核对；现有能力不足或单次未查到时保留未知，供账户侧核验。
4. 复用 `list_agent_quick_trades` 读取后续台账。确保客户端订单号、平仓标记、方向和可核实成交量经过现有历史字段映射返回。已受理订单沿用现有对账；本次不新增后台循环、单独交易队列或自动补平。幂等默认不跨 Agent Token，重新授权或换 Token 后仍须按原订单标识核验旧请求。

是否可完全复用已部署的台账字段、查询映射与订单对账，需要由第 2 阶段的崩溃恢复用例确认。在覆盖之前不承诺全部适配器都可以自动找回未应答订单。设计起点不新增表或迁移。

参考：[Gateway 幂等和审计](../../backend_api_python/app/utils/agent_auth.py)、[Quick Trade 台账](../../backend_api_python/app/services/quick_trade/history.py)、[Agent 历史查询](../../backend_api_python/app/routes/agent_v1/trading_data.py)、[已有对账](../../backend_api_python/app/services/pending_order_worker.py)。

## 5. 关键流程伪代码

```text
MCP close_position(args)
  检查 OAuth 交易 scope 和明确确认
  调用 Agent POST，透传 Idempotency-Key
  业务失败返回普通工具错误；网络超时提示回查原请求

Agent POST
  Gateway 校验 T、角色、限流、审计并占用幂等键
  校验确认、paper_only、实盘开关和允许的市场标的
  规范化请求，从幂等命名空间计算稳定 client_order_id
  获取现有执行锁，调用同文件抽出的 Quick Trade 平仓函数

Quick Trade 共用平仓函数
  Agent 请求若已有提交意图，则只读取旧记录或查询原单
  根据凭证解析精确产品，从交易所读取实时仓位
  沿用网页规则匹配仓位、限量、换算及取仓位已有模式
  Agent 请求先保存提交意图，失败即返回
  市价调用 submit_market_close；限价调用 place_live_limit_order
  用现有核验处理成交、剩余量及费用，更新同一台账
  遇到发送结果不明，返回 submission_unknown 与原记录标识
```

## 6. 实施步骤与逐阶段验收

| 阶段 | 计划调整 | 可独立验证的完成条件 |
| --- | --- | --- |
| 1. 复用原平仓流程 | 在 `routes/quick_trade.py` 同文件抽出可调用函数，只分离网页身份、装饰器和响应包装。产品、仓位、数量、执行与历史沿用原路径 | 网页现货、市价及限价、平多平空、余额不足、OKX 合约换算、币安余量和旧默认参数全部回归通过 |
| 2. Agent 入口和幂等 | 更新 `routes/agent_v1/quick_trade.py` 与必要的台账、执行锁接入；需要时补现有 Agent 历史映射 | 隔离 PostgreSQL 验证同键并发、不同请求碰撞、缓存重放、超时占用恢复及提交前写入失败。用模拟交易所验证退出点和实盘调用次数 |
| 3. MCP 和契约 | 在 `server.py` 增加薄工具，登记 `tool_contract.py`、`oauth_auth.py`；更新 `docs/agent/agent-openapi.json`、接口使用说明和对齐测试 | 测试交易 scope 缺失、Agent T 缺失、确认缺失、正常参数转发、业务拒绝与未知结果。全量 MCP 和相关后端测试通过 |
| 4. 联合发布 | OAuth 补丁与平仓同一批合并，加验后端 API 先上线、MCP 随后上线。依据最终差异复核运行进程，计划仅滚动后端 API 与 MCP | 线上调用 `place_quick_order(confirm_order=false)` 和 `close_position(confirm_order=false)`，均在追加授权后进入工具确认检查；只读工具仍可用；无真实下单、撤单或 Token 撤销 |

关键验收用例：

| 输入或故障 | 预期证据 |
| --- | --- |
| Binance 单向或双向，现存空仓或多仓 | 对应平仓方向和正确适配器参数，单向只减仓，双向指定对应仓位腿 |
| OKX 非单位合约、逐仓，或已有非 Binance 配置 | 数量换算与网页相同；使用凭证交易所和仓位已有模式，验证限价挂出仍是已提交 |
| 其余已有适配器 | 按工厂和仓位链路枚举实际组合，在隔离 fixture 捕获市价或限价请求；记录每个已验组合 |
| 现货余额部分锁定、双向未指定方向、实时仓位读取失败 | 余额按现有口径裁剪或拒单；歧义与读仓失败均不下单 |
| 正数 `size` 超当前仓位；全平；仅 Quick Trade 净量 | 分别验证裁剪、实时全量和净量口径，响应分别呈现授权目标和实际送单量 |
| 交易所已受理后断连接；ACK 后台账写回失败；进程中断并跨过保留时间 | 同一请求始终最多一次交易所提交；台账存在原客户端订单号；能确认则回查，不能确认则保留未知 |
| 受管理仓位被用户显式选中 | 与网页同等的账户级平仓路径；平仓入口不调用策略停用、接管或保护单配置 |
| 部分成交或后续撤销 | 成交量和状态准确记录，余额未知时返回 `null`，不报告已平仓 |
| OAuth scope 缺失、上游 T 缺失、跨租户、实盘开关关闭、未确认 | 各自可辨别的响应，模拟交易所调用次数为零 |

测试入口包括 `test_quick_trade_account_safety.py`、`test_quick_trade_position_workflow.py`、`test_quick_trade_product_routing.py`、`test_trade_execution_lock.py`、`test_ai_agent_contract_alignment.py` 和 `mcp_server/tests/`。Agent 新增平仓场景补到既有 Agent 交易测试组织中。测试只使用隔离 PostgreSQL、模拟适配器或明确的线上未确认路径。

生产发布失败时先回退 MCP，避免旧 API 收到新工具请求；根据验证和镜像差异决定是否回退 API。审计、幂等记录和原单查询信息保留。本批功能上线后仍以用户明确指令为前提，线上验收不操作真实订单、仓位或策略。
