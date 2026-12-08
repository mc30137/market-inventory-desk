# Steam AutoFlip 当前版本状态 (v2.7 — 2026-12-08)

## 版本号：`v2.7`（挂单状态机 + 三集合完整对账 + 不完整零删除；详见 `docs/V2_7_IMPLEMENTATION_NOTES.md`）

### 本次 v2.7 核心修复
1. **pending 不再本地超时自动取消**：`is_blocked/get_blocked_asset_ids` 改为纯读，30 分钟 TTL 只作 UI 提醒；新增 `on_hold` / `unverified` 状态，三者永久阻塞重复上架。
2. **三集合完整对账**：`active → listed`、`onhold → on_hold`、`pendingconfirmation → pending_confirmation`；`complete=False` 零删除，只有完整三分类查询才允许处理远端缺失；`reconcile_listed_assets()` 改为复用安全同步路径。
3. **QueryMyListings 完整性 + 币种**：`currencyid=2023` 归一为 CNY 23；未查次分类/解析失败/429 一律标记不完整并中止后续分类；原始行全无有效人民币价格时不得冒充成功空列表。
4. **空结果防呆 + 增量落盘**：不完整空结果保留上次挂单快照与台账；不完整非空结果增量合并；仅完整结果整体落盘；库存同步后按最新背包分流 2026-12-08 的误取消记录（17 件回背包保持 cancelled，10 件缺失转 unverified）。
5. **T+1 定价口径**：以 `max(T+1, ask1)` 为锚，只有超过锚点 5% 且高于卖一 `max(0.05 元, 5%)` 才判 overpriced；正常策略溢价不再误报“定价偏高”。
6. **数量与 UI 拆分**：ledger 补齐 listed/onHold/pending/unverified 数量与 `backpackQuantity`，同一 asset 不再双算；冷却判定增加 `ledgerOpenCnt === 0`；行/详情/横幅拆分四种状态，待确认/待核对隐藏改挂按钮。
7. **批量上架回调**：成功上架立即重建挂单估值，4 秒后增量刷新库存。

### v2.7 验收
- 新增 `tests/test_v27_listing_state_safety.py` 13 项；**全量 166 项单测通过**。
- `--headless-self-test` 通过；`dist\SteamAutoLister.exe` 重新打包并通过自检。

---

## 历史版本状态 (v2.6 — 2026-12-08)

### 本次 v2.6 核心修复
1. **曲线复用窗口自指续命（主因）**（`src/models.py`、`src/storage.py`）：
   - `ItemValuation` 新增 `history_fetched_at`，只在 `fetch_history()` 真实返回 `len >= 2` 时写 `time.time()`；`to_cache_dict()` 显式落盘且**严禁**回退当前时间，`from_cache_dict()` 读回。
   - `history_is_fresh()` 改读 `history_fetched_at`（缺失/`<=0` 直接判过期），不再读被 `evaluate_item()` 每次重写的 `cached_at`；`sync_from_valuations()` / `upsert_valuation()` 在新值 `<=0` 时继承旧时间戳，Tier-2 补价与改成本/截止日不再抹零。
   - 方案 B 兜底：曲线点数 `>=24` 且末点距 UTC 现在 `>86400s` 时，即使在 TTL 内也判过期（冷门死物不穿透）。`market_cache_ttl_sec` 6h → **12h**，新增 `history_stale_tail_sec=86400`、`history_force_refresh_min_gap_sec=3600`。
2. **图表只有 31 小时 / MA7 实为 7 小时均线**（`src/apple_server.py`）：
   - 删除 UI payload 的 `m.history[-31:]`，新增 `_build_ui_daily_history()`：UTC naive → 本地时区 → 按本地自然日成交量加权聚合 → 最近 30 天日线。前端 `idx-6` 公式不动即恢复真正 7 日均线。
   - `_synthesize_fallback_history()` 同步改为 UTC naive 基准（12:00 UTC = 20:00 北京晚间峰）。
3. **新老接口时区打架与双重截断**（`src/steam_client.py`、`src/models.py`）：
   - `QueryPriceHistory` 的 `fromtimestamp()` 补 `tz=utc` 后 `replace(tzinfo=None)`，与老接口 100% 统一 UTC naive，`pricing.py` 的 `(hour+8)%24` 晚间峰谷统计恢复正确。
   - 老接口 `[-400:]` → `[-1200:]`；落盘改为分层抽稀 `decimate_history_for_cache()`（近 7 天全量小时点 + 7~30 天按 6 小时成交量加权桶，硬上限 400），实测每品种 **224~261 点**，比原 400 点更小且完整覆盖 30 天。
4. **四处 history 调用点统一闸门**（`src/apple_server.py`）：
   - 新增 `_resolve_history()`（返回 `history, history_fetched_at, freshly_fetched`）供库存同步 / Tier-2 / 挂单重建 / 看盘共用；失败、空列表、单点、熔断一律**不续命**，回退旧曲线 + 旧时间戳，下次同步仍会重试。
   - 手动全量刷新（`incremental=False`）距上次抓取 `>1h` 时强制重拉（防连点）；看盘/挂单真实抓取成功后 `record_history()` 顺带落盘，不白拉。

### v2.6 验收实测（2026-12-08 16:11，新 EXE + 真号全量刷新）
- 重打包 `dist\SteamAutoLister.exe`（9,147,587 字节，16:10:39），新 EXE `--headless-self-test` 退出码 0。
- 全量刷新 137.3s：25 款估值，其中 **7 款成功落盘**（`history_fetched_at` 全部为抓取当时，滞后 0.03~0.04h），每品种曲线 **209~261 点**，末点 `2026-12-08 06:00 UTC`（北京 14:00，Steam 整点数据）。
- 其余 18 款当次 orderbook / overview 均被限流降级，按契约**不写占位价**，故未落盘；下次启动走增量同步自动补拉。
- `dist\inventory_cache.json`：251,455 → **119,744 字节（-52%）**，单品种体积小于修复前，满足「不超过 1.2 倍」。
- 真实拉取对照（16:06 只读探测）：`2020 RMR Contenders` / `Revolver Case` 各 1200 点，末点滞后 **2.10h**；UI 日线 **30 根**，`11-09 → 12-08`。
- 单测：`tests/test_v26_history_cache_fix.py` 新增 13 项回归（自指续命、失败不续命、1h 防连点、日线与体积、UTC 口径），改造 `test_v18_speed_optimizations.py::TestHistoryReuse`；**全量 153 项单测通过**，`--headless-self-test` 通过。

---

## 历史版本状态 (v2.5 — 2026-12-07)

### 本次 v2.5 核心修复
1. **`QueryMyListings` 429 不再拖垮冷启动**（`src/steam_client.py`、`src/listing_patrol_mixin.py`、`src/models.py`）：
   - `SteamClient` 新增独立会话级熔断 `_listings_available` / `_listings_breaker_until` / `_trip_listings_breaker()`，冷却 `listings_breaker_cooldown_sec=600s`，与 orderbook / history 熔断同构。
   - `fetch_my_active_listings()` 新增 `fast_mode=True`（`max_retries_override=1`、`timeout_override=5.5s`、`backoff_429_override=6s`）与 `force_probe` / `include_secondary_categories`；429/超时立即熔断并抛错，**绝不回退已 404 的 `/market/mylistings/render/`**。
2. **挂单同步移出库存主流程**（`src/apple_server.py`）：
   - `fetch_real_inventory()` 尾部改为零网络的 `_rebuild_my_listing_valuations_from_sources()`，再由守护线程 `SteamAutoFlipListingSync` 异步执行 `sync_my_active_listings()`。
   - 新增 `listingSync` 子状态（`idle/fetching/ready/rate_limited/error`、`rateLimited`、`usingCachedSnapshot`、`phaseText`、`lastError`），前端桥接签名同步更新，UI 挂单横幅显示「🔄 正在后台核对挂单 / ⚠️ 临时限流(展示缓存快照)」。
   - 修复进度谎报：`progress_cb("fetching_market", ...)` 只在 Tier-1 真正发起查价时上报，缓存全命中时 0 次上报，不再出现「正在分析第 23/23 款」假死。
3. **挂单快照落盘（方案 C）**（`src/storage.py`、`src/listing_patrol_mixin.py`）：
   - `InventorySnapshotCache` 新增 `active_listings_snapshot` / `active_listings_updated_at`，按 `steam_id` 强隔离；`ActiveListing` 增加 `to_cache_dict()` / `from_cache_dict()`。
   - 启动时优先恢复上次挂单快照；429 时保留缓存并在 `listingSync` 标记 `rateLimited`，不再把挂单区清空为 0。
4. **Tier-1 / Tier-2 分级查价**（`src/apple_server.py`、`src/models.py`）：
   - 冷启动仅对「立即可售（`asset_ids>0` 且非自用）」的新饰品同步查价；纯 7 天冷却与自用饰品先合成占位估值让界面立即 READY，再由 `SteamAutoFlipTier2Pricing` 后台补价并 `upsert_valuation`（`defer_cooldown_pricing_on_startup=True`）。
   - 验收实测：冷启动 297.6s → **21.4s**（首次含 UI 启动）；稳态增量同步 **14.8s** 进入 `ready`，挂单 429 在后台 10s 内熔断，不阻塞库存。
5. **手动接口与测试**（`src/apple_server.py`、`tests/test_v25_startup_and_429_optimization.py`）：
   - `POST /api/sync_my_listings` 支持 `forceProbe`（默认 true）；新增 5 项验收单测，全量 **122 项单测通过**。

---

## 历史版本状态 (v2.3 — 2026-12-04)

### 本次 v2.3 核心修复
1. **修复「无法查看我挂在市场的饰品」**（`src/listing_patrol_mixin.py`、`src/steam_client.py`）：
   - Steam 2026 社区市场已下线 `/market/mylistings/render/`（返回 HTTP 404），改为 SSR `queryAction` 接口 `GET /market/actions?q=QueryMyListings`。
   - `fetch_my_active_listings()` 已升级优先调用 `QueryMyListings`（覆盖 `active`、`pendingconfirmation`、`onhold` 三个分类并支持 `bMore` 分页与 `market_low` 提取），保留对旧格式/单测夹具的向后兼容。
   - `cancel_market_listing()` 在旧 `/market/removelisting/` 返回 404/405/400 时自动回退至 `POST /market/actions` 的 `CancelSellListing` `mutationAction`。
2. **修复「无法查看处于 7 天 CD 的饰品」与 24 小时 JWT 静默失效**（`src/cdp_auto_auth.py`、`src/steam_client.py`、`src/models.py`、`src/apple_server.py`、`ui/apple_stocks_ui.html`）：
   - 新增 `parse_steam_jwt_expiry()`、`is_steam_cookie_expired()` 与 `refresh_steam_session_via_cdp()`：当 `steamLoginSecure`（24 小时 JWT）过期时，自动利用 Edge `edge-app-profile` 中长效 `steamRefresh_steam` 静默访问 `login.steampowered.com/jwt/refresh` 续期（不落盘 `steamRefresh_steam`），且严格校验同账号 `steam_id` 防止跨号覆盖。
   - 修复 `fetch_inventory_groups()` 在 Cookie 过期时 Steam 对 `contextid=2` 仅返回公开物品（`total_inventory_count > len(assets)`）且 `contextid=16` 返回空对象（`{"success": 1, "rwgrsn": -2}`）导致 7 天冷却饰品被误清空的静默失败；现在会自动触发续期并保留缓存保底。
   - 修复 `parse_cooldown_info(..., ignore_marketable_flag=True)` 对 `contextid=16` 物品解析解冻日期、按 `(contextid, classid, instanceid)` 隔离描述字典、以及 `ItemValuation.from_cache_dict()` 不覆盖新鲜 `trade_protected_asset_ids` 的问题。
   - 前端新增 `sessionExpired` / `protectedContextError` 状态感知，在「我挂在市场」与「7天冷却」空列表及顶部状态条给出明确提示与一键操作入口。

---

## 历史版本状态 (v2.2 — 2026-12-04)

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
