# 手续费、自用、定价与挂单安全

[项目规则](../../AGENTS.md) · [任务与回归索引](../../PROJECT_INDEX.md)

## 第 3 条　Steam 15% 复合手续费 & 分值强类型隔离

`src/models.py` → `SteamFeeCalculator`

- `POST /market/sellitem/` 的 `price` 为**卖家税后实收分值（`SellerCents`）**，`/market/mylistings` 及 `QueryMyListings` 返回为**买家支付分值（`BuyerCents`）**；买家价转 API 参数必须经 `SteamFeeCalculator.buyer_yuan_to_seller()`。
- `sellitem` 严格校验结构化返回：拒绝字符串 `"false"`、不重放 POST 写请求。
- 币种强制 CNY 23 校验：`QueryMyListings` 中 `currencyid=2023` 归一为 CNY 23；盘口若返回 USD（`eCurrency=1`）拒绝并回退 CNY overview，历史 USD 须换算且无汇率时丢弃（`test_v24_dota2_support.py`, `test_v27_listing_state_safety.py`）。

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

## 第 8 条　四态台账、三集合对账与不完整零删除（v2.7 核心）

`src/storage.py`, `src/listing_patrol_mixin.py`, `src/apple_server.py`

- 真实 `POST /market/sellitem/` 返回 `success=true` 后才写台账；`requires_confirmation=true` 写 `pending_confirmation`，绝不提前写 `listed`。
- `is_blocked()` / `get_blocked_asset_ids()` 必须为**纯读**，绝不再因 30 分钟超时自动取消 `pending_confirmation`；`listed` / `on_hold` / `pending_confirmation` / `unverified` 四态均永久阻塞重复上架。
- `reconcile_active_listings()` 仅当 `complete=True`（`active` + `pendingconfirmation` + `onhold` 三分类全成功且 `bMore=False`）时才允许处理远端缺失；`complete=False` 或 429/空结果异常时**零删除**并保留上次快照。
- 批量上架严禁前端 `setInterval` 伪造进度，必须走 `POST /api/batch_sell` + `GET /api/batch_sell/status`。
