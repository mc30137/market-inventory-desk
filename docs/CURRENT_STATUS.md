# Steam AutoFlip 当前版本状态 (v2.2 — 2026-12-04)

## 版本号：`v2.2`（查我挂在市场上的饰品与挂单价偏高诊断 + 7天冷却 `contextid=16` 防丢强化）

### 本次 v2.2 核心修复与新增功能
1. **7天冷却 / 交易保护饰品（`contextid=16`）防丢与点击崩溃修复**：
   - **修复 `contextid=16` 单次重试即静默丢弃 Bug**（`src/steam_client.py`）：将 `_fetch_context_assets(16, strict=False)` 的 `max_retries_override` 从 `1` 提升至 `2`（遇到 429 冷却 3 秒后自动重试一次），并携带 `X-Requested-With: XMLHttpRequest` 与 `Referer: https://steamcommunity.com/profiles/{steam_id}/inventory`，同时记录 `last_protected_context_error`。
   - **增量缓存保底防清空**（`src/apple_server.py`）：当 `contextid=16` 因网络抖动或 429 临时拉取失败时，自动从 `inventory_cache.json` 保留上次已缓存的 78 件 7 天冷却饰品（`cooldown_asset_ids` / `trade_protected_asset_ids`），严禁把冷却饰品覆盖清空。
   - **修复 v2.1 点击饰品查看盘口时的 Tuple 解包崩溃**（`src/apple_server.py`）：修复 `inspect_market_item` 中 `fetch_orderbook`（返回 2 元组 `(tiers, bid1)`）与 `fetch_price_overview`（返回 `float`）的解包错误，消除点击 7 天冷却饰品或市场饰品时的 `ValueError: not enough values to unpack`。
   - **新增独立「❄️ 7天冷却」筛选标签**（`ui/apple_stocks_ui.html`）：左侧库存栏顶部一键筛选所有处于 7 天冷却期/交易保护的饰品，并同步显示 T+1 / T+14 预估到手价与预计倒余额折数。

2. **查我挂到市场上的饰品 + 显示我挂上去的价格 + 算法定价偏高诊断**：
   - **真实 Steam `/market/mylistings/render/?query=&start=0&count=100&norender=1` 字典结构解析**（`src/listing_patrol_mixin.py`）：完整支持 Steam 社区市场返回的 `dict` 格式 `listings` 与 `listings_to_confirm`（待手机令牌确认），结合顶层 `assets["730"]["2"][assetid]` 自动提取 `market_hash_name` 与中文名，并通过 `(converted_price + converted_fee) / 100.0` 精确还原**我挂上去的买家展示价**与**税后实收价**（含 HTML 回退解析器 `_parse_mylistings_html`）。
   - **全量挂单独立成项（即使背包已 0 件也能查）**（`src/apple_server.py`）：已 100% 挂到市场上、背包里剩余 0 件的饰品，会自动通过 `self.my_listing_valuations`（`isMyListedOnly: True`）合并进列表，并对比当前市场实时卖一价与算法 T+1/T+14 建议价。
   - **图表红线叠加 + 偏高诊断卡片 + 一键改挂卖一/撤单**（`ui/apple_stocks_ui.html`）：
     - 顶部与列表新增 **「🏷️ 查我在售挂单」** 按钮与 **「🏷️ 我挂在市场」** 筛选标签；列表行直接显示 `🏷️ 我挂在市场 X 件 @ ¥Y.YY` 及 `⚠️ 比卖一高 +¥Z.ZZ` 醒目徽章。
     - 30 天价格走势图上用**粗红实线（`#D70015`）**直接画出 `我挂(N件) ¥X.XX`，与 `卖一 ¥X.XX`（灰虚线）、`T+1卖价`（蓝虚线）、`T+14卖价`（紫虚线）同屏对比，一眼看出算法定价是否偏高。
     - 图表下方新增 **「🏷️ 我挂在市场上的价格明细与偏高诊断」** 面板，按每个挂单价位列出件数、与当前市场卖一价差（`+¥X.XX / +P.P%`）、偏高原因诊断，并提供 **「⚡ 改挂卖一」** 与 **「❌ 撤回回库存」** 一键操作按钮。
