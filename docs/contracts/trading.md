# 手续费、自用、定价与挂单安全

[项目规则](../../AGENTS.md) · [任务与回归索引](../../PROJECT_INDEX.md)

## 第 3 条　Steam 15% 复合手续费 & 分值强类型隔离

`src/models.py` → `SteamFeeCalculator`

- `POST /market/sellitem/` 的 `price` 为**卖家税后实收分值（`SellerCents`）**，`/market/mylistings` 及 `QueryMyListings` 返回为**买家支付分值（`BuyerCents`）**；买家价转 API 参数必须经 `SteamFeeCalculator.buyer_yuan_to_seller()`。
- `sellitem` 严格校验结构化返回：拒绝字符串 `"false"`、不重放 POST 写请求。
- 币种强制 CNY 23 校验：`QueryMyListings` 中 `currencyid=2023` 归一为 CNY 23；盘口若返回 USD（`eCurrency=1`）拒绝并回退 CNY overview，历史 USD 须换算且无汇率时丢弃（`test_v24_dota2_support.py`, `test_v27_listing_state_safety.py`）。

- Steam 钱包币种与行情币种是两件事。上架、撤单、重挂和自动巡检只在当前账号和会话明确返回钱包币种 CNY 23 时允许；缺失或其他币种只保留估价，用户可在 Steam 手动处理。重挂在撤旧单前及提交新单前分别校验，不做汇率换算。

## 第 6 条　自用记忆黑名单铁律

`excluded_items.json` `schema_version=3`

- **仅**用户在 UI 拨为「自用保留」的饰品为自用；其余所有未标记饰品 100% 默认可售（`excluded_self_use=False`）。
- 后台库存拉取与 BUFF 同步只允许调用 `PersistenceManager.save_buy_costs()`，**严禁**调用 `save_user_item_prefs()`；前端自用开关必须 `POST /api/toggle_self_use` 并应用后端返回的 `state`。

## 第 7 条　心理底价、缺失盘口与涨跌保护

`src/pricing.py`

- `min_price_cny` / `min_acceptable_price_cny` 只是心理底价拦截阈值（`below_reservation_price=True` → `get_active_batches()` 为空），**绝不得**充当挂单价下限强行抬高市场价。
- 盘口缺失时阻塞上架（严禁伪造 `ask1`）；`pump_halt` 触发时阻塞 `get_active_batches()`；T+1 偏高诊断以 `max(T+1, ask1)` 为锚点，仅超锚点 5% 且高于卖一 `max(0.05 元, 5%)` 才标 `overpriced`（`test_v27_listing_state_safety.py`）。
- 行情窗口以 UTC 当前时间或显式传入的回放时间为准，按时间排序，排除未来成交。异常价格过滤以历史中位数为锚，避免实时卖一暴涨时抹掉熔断基准。阴跌期历史保护价受 T+1 策略上限约束。
- 缓存恢复时，可执行件数变化须按基准价重新分配 T+1 和 T+14 批次，低于阶梯阈值时用基准单档。截止日按本地时间重算。
- 截止日实际买家价低于底价时，单独拦截 DEADLINE，保留参考价。巡检自动重挂按手续费换算后的实际买家价复核底价。回归见 `test_v29_pricing_calibration.py`、`test_v20_deadline_and_ui_metrics.py`。

### v3.4 截止日与低置信度报价

- 按本地解冻时刻计算剩余售期。只有充分样本才按日成交量的 25% 估算整批消化时间。历史不可用、无成交记录或稀疏时不虚设日成交量。低置信度的上涨和反弹保留行情分类，T+14 沿用 T+1 基准，取消这两种行情的额外阶梯溢价，恢复缓存同样处理。
- 有效窗口不超过 1.8 天时单档贴卖一，默认最多让 1 分。仅当历史充分、同次盘口买一数量覆盖本批时，才将上限按剩余 12 小时或有效窗口 6 小时的紧迫程度从 1 分插至 2 分，按分取整。价差更窄时不穿过买一。禁止以未知深度视作整批成交保证。
- 1.8–3 天从临期价过渡到 T+1，3–11 天向 T+14 插值，之后使用 T+14。最小可挂价与让价边界按手续费可达档向上取整，卖一附近无合适档位时提示上方相邻可挂价。心理底价仍只拦截，严禁用于抬价。
- 自动巡检复用该保护。截止日计划在发单前按当前可售 ID、买家底价和卖家实收分复核，价格变化跳过。旧版截止日批次重算前不可自动执行。手动指定价仍受缺盘口、资产状态、熔断和底价约束。
- 回归见 `test_v34_pricing_quality.py`、`test_v29_pricing_calibration.py`、`test_v20_deadline_and_ui_metrics.py`。上述阈值是保守规则，尚未通过实际成交校准。

### v3.5 离线回放与成交反馈

- `PricingBaselineV34` 固定 v3.4 共同计算规则，生产入口仍为 `SmartPricingEngine`。旧版未限幅的 T+14 只在内存中用于对照，不进库存缓存、执行批次或重挂。仅回放代码保留旧版临期规则。新增策略须保留历史对照及已写入的价格，不得回写过去的估值。
- `pricing_replay.py` 按估值时可见的信息独立计算基准单价。自用、全锁仓、缓存恢复、占位及纯展示估值不得进入真实采样。价格概览仅作报价。保护触发、可见深度不足或后续行情未覆盖整个窗口时，不计入排队情景。区间不代表成交概率。
- `pricing_feedback.py` 只在本账号明确开启后写入独立 SQLite 库。关联键按本机、账号和游戏隔离。禁止记录原始凭据、账号、名称、资产和挂单编号。行情仅取有效的新鲜响应，采样与存储故障不能改变交易结果或触发重试。
- `feedback_orders.py` 只消费保存成功的台账变更和同账号 Steam 正向售出证据。优先匹配挂单编号，回退资产匹配须名称一致且唯一。跨游戏、冲突编号、时间不符或已被新挂单替代时拒绝匹配。无人民币实收证据时仅确认成交，不用预估金额填补。远端消失、手工清理与未知提交均不证明成交。
- `classify_offer(row, now)` 只按快照和报告时刻分类，不写回状态。待确认、暂挂或在售距最后观察满 24 小时优先归未知。仍新鲜的在售记录从首次记录（含待确认）计时，满 24 小时须有达到该时点的在售证据才能计入未售，否则归未知。售出和撤单不随观察时间过期。
- 入口和统计口径见[使用说明](../PRICING_REPLAY.md)。回归见 `test_v35_pricing_replay.py`、`test_v35_pricing_feedback.py`。

### v3.6 流动性分组与候选规则

- `liquidity_review.py` 只供复盘使用。估值时冻结游戏、品类、近七个滚动日中的有效天数、成交量、相对价差和最近成交时距。仅保留分档及有变化的候选报价，不写入完整盘口或买单数量。旧记录单列，禁止用后续行情补标签。
- 各候选独立以 v3.4 为基准，只收缩 T+14 超出 T+1 的溢价，截止日按原溢价比例调整。禁止降低短期报价、穿透心理底价或使用低置信度数据。候选不进入上架、缓存恢复或重挂。参数和分组结果见[复盘说明](../PRICING_REPLAY.md)，回归见 `test_v36_liquidity_review.py`。

### v3.7 实际挂单证据

- `feedback_readiness` 仅经离线评估调用。按相同日期和参数版本匹配留出后的新执行，未覆盖的合格挂单保留在分母。跨期资产重复、同品重叠、缺少比较组或误差未改善均不得通过。[全窗口检查](../PRICING_REPLAY.md#v38-评审条件)只读，禁止注册、联网或修改交易策略。回归见 `test_v37_forward_review.py` 和 `test_v37_offline_calibration.py`。

- 仅已开启记录的账号可在采样写入事务中升级复盘库。格式 1 至 4 只读兼容，既有行不补证据。挂单结果仅通过台账保存后的回调传递。格式 3 在固定队列执行前独立记录匿名计划，计划不证明已发单。格式 4 记录首次核销时间及各窗口到期在售证据的首次观察时间，重复核销不改原时间。不写交易台账，不触发网络请求或交易重试。
- 任务随机值按本机、账号、游戏、饰品派生匿名批次键，不回传明细。执行策略来自发单路径，`execution_quote_at` 仅关联当前估值的同秒本地样本，禁止用最近报价推断。卖家提交价、首次在售买家价、实际成交实收分开记录。首次在售缺价或仅有手续费估算时留空。
- `feedback_evidence.classify_window` 独立于原有 `classify_offer`。窗口及局限见[复盘说明](../PRICING_REPLAY.md#v37-首次在售与实际窗口)。回归见 `test_v37_execution_evidence.py`、`test_v32_batch_relist_progress.py` 和 `test_v29_listing_schema_and_ctx16_fix.py`。
- `feedback_quality.SampleQuality` 只汇总当前账号，计划按账号、游戏、饰品与任务隔离，成员摘要由去标识后的资产键排序生成。无计划、重复、漏件、错件、未知提交均不得证明齐全。只对已到期窗口做校准初筛，保留未知与撤单。按[质量口径](../PRICING_REPLAY.md#校准样本质量)用原始计数比较，禁止用显示百分比决定是否通过。回归见 `test_v37_sample_quality.py`。
- `feedback_cohorts` 只使用冻结标签和已执行的基准档，按结果无关的顺序去重。不得对同一资产、同批代表和同品重叠窗口重复计数。成交时间判定结果，凭据可见时间限定可用时段。跨界和迟到样本不进入该段拟合或评分。仅显式调用 `offline_calibration` 才能进行[离线评估](../PRICING_REPLAY.md#离线校准命令)，不交易、不联网，默认只读。训练、校准、留出各自独立，任一门槛未通过不输出评估概率。回归见 `test_v37_offline_calibration.py`。
- 格式 5 的 `forward_review` 仅接受显式 `--register-shadow` 且通过门槛的参数。首次发单前冻结预测，写入失败保留计划，不影响交易。按账号、窗口、类别和参数版本隔离验证，禁止回填、反向驱动价格或重试。复盘额外查询须单独授权，仅完整同步成功后对失联记录执行，最多一次只读请求，复用账号校验、锁和冷却。回归见 `test_v37_forward_review.py`。

## 第 8 条　四态台账、三集合对账与不完整零删除（v2.7 核心）

`src/storage.py`, `src/listing_patrol_mixin.py`, `src/apple_server.py`

- 真实 `POST /market/sellitem/` 返回 `success=true` 后才写台账；`requires_confirmation=true` 写 `pending_confirmation`，绝不提前写 `listed`。
- 上架仅允许普通库存 `730/2` 与 `570/2`，底层提交再次核对。批量重挂接受预览方案时，在队列锁内使该方案失效，重试须重新预览。回归见 `test_market_write_confirmation.py` 与 `test_v32_batch_relist_progress.py`。
- `is_blocked()` / `get_blocked_asset_ids()` 必须为**纯读**，绝不再因 30 分钟超时自动取消 `pending_confirmation`；`listed` / `on_hold` / `pending_confirmation` / `unverified` 四态均永久阻塞重复上架。
- `reconcile_active_listings()` 仅当 `complete=True`（`active` + `pendingconfirmation` + `onhold` 三分类全成功且 `bMore=False`）时才允许处理远端缺失；`complete=False` 或 429/空结果异常时**零删除**并保留上次快照。
- 批量上架用 `POST /api/batch_sell/preview` 生成 5 分钟内的一次性方案，再用 `POST /api/batch_sell` 确认。方案绑定账号、游戏与 Context、资产 ID、件数、策略和每件买家/卖家整数分值。按下确认时以最新库存重算并逐项比较，变化时整批拒绝，发送各件前再次复核。进度用 `GET /api/batch_sell/status`，不模拟。旧 Tk 界面仅能查看库存与估价，上架走默认桌面。回归见 `test_market_write_confirmation.py`。
