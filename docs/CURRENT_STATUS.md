# Steam AutoFlip 当前版本状态 (`v2.7` — 2026-12-08)

> **滚动窗口规则**（详见 `docs/MEMORY_PROTOCOL.md`）：本文件只保留**当前版本 + 最近 2 个历史版本**的精炼摘要；更早版本（v2.3 及以前）请勿继续堆叠于此，按需查阅 `docs/archive/` 或 `git log`。

## 当前线上版本：`v2.7`（挂单状态机 + 三集合完整对账 + 不完整零删除）
- **详单**：`docs/V2_7_IMPLEMENTATION_NOTES.md`
- **验收基线**：全量 **166 项单测通过**（21 个测试文件，新增 `tests/test_v27_listing_state_safety.py` 13 项）；`--headless-self-test` 通过；`dist\SteamAutoLister.exe` 重打包并通过自检。

### 核心改动
1. **pending 不再本地超时自动取消**（`src/storage.py`）：`is_blocked` / `get_blocked_asset_ids` 改为纯读，30 分钟 TTL 仅作 UI 提醒；新增 `on_hold` / `unverified`，与 `listed` / `pending_confirmation` 四态永久阻塞重复上架。
2. **三集合完整对账 & 不完整零删除**（`src/storage.py`、`src/apple_server.py`）：`active → listed`、`onhold → on_hold`、`pendingconfirmation → pending_confirmation`；仅 `complete=True` 时处理远端缺失；`reconcile_listed_assets()` 复用安全同步路径。
3. **`QueryMyListings` 完整性与币种修复**（`src/listing_patrol_mixin.py`）：`currencyid=2023` 归一为 CNY 23；未查次分类 / 解析失败 / 429 一律标记不完整并中止后续分类；原始行全无有效人民币价格时绝不冒充空列表。
4. **空结果防呆与误取消数据迁移**（`src/apple_server.py`）：不完整空结果保留上次挂单快照与台账；不完整非空结果增量合并；库存同步后按背包分流历史超时误取消记录（回背包保持 `cancelled`，缺失转 `unverified` 锁仓）。
5. **T+1 偏高诊断口径**（`src/apple_server.py`）：以 `max(T+1, ask1)` 为锚点，仅超锚点 5% 且高于卖一 `max(0.05 元, 5%)` 才判 `overpriced`；`pending` / `unverified` 不参与偏高统计且隐藏改挂按钮。
6. **数量拆分与批量上架回刷**（`src/apple_server.py`、`src/batch_sell_flow.py`、`ui/apple_stocks_ui.html`）：拆分 `backpackQuantity` 与四态挂单数，去重不双算；冷却判定增加 `ledgerOpenCnt === 0`；批量上架成功后立即重建挂单估值并在 4 秒后增量刷新库存。

### 当前待办 / 已知关注点
- `src/apple_server.py`（4,520 行）与 `ui/apple_stocks_ui.html`（3,670 行）体积较大，后续功能扩展前优先评估按领域拆分，操作时务必按 `AGENTS.md` 第 2 节行号分段读取。
- `docs/` 目录下已闭环的历史文档（`V1_6_IMPLEMENTATION_NOTES.md`、`LOCAL_AGENT_HANDOFF_v2.2.md`、`GEMINI_HANDOFF_2026-12-07_inventory_loading_429.md`、`HANDOFF_2026-12-08_MarketListingStateIncident.md`）可按 `docs/MEMORY_PROTOCOL.md` 移入 `docs/archive/`。

---

## 近期历史滚动摘要（仅保留最近 2 版）

### `v2.6`（2026-12-08）— 30 天历史缓存修复与日线重构
- **核心改动**：`ItemValuation.history_fetched_at` 与 `cached_at` 解耦（失败/空/单点/熔断不续命，TTL 12h + 末点 >24h 兜底过期 + 手动全量 1h 防连点）；`QueryPriceHistory` 与旧接口统一 UTC naive；历史拉取 `[-1200:]` + `decimate_history_for_cache()` 分层抽稀（~224–261 点/品种，缓存体积 -52%）；`_build_ui_daily_history()` 聚合 30 天本地自然日日线，修复 MA7 误算为 7 小时均线。
- **验收**：全量 153 项单测通过（新增 `tests/test_v26_history_cache_fix.py` 13 项）。

### `v2.5`（2026-12-07）— 冷启动加速与 429 熔断解耦
- **核心改动**：`QueryMyListings` 增加 600s 会话熔断与 `fast_mode=True`，移除已 404 的 `/market/mylistings/render/` 回退；挂单同步移入后台线程并引入 `active_listings_snapshot` 缓存；查价分 Tier-1（立即可售，阻塞 READY）与 Tier-2（冷却/自用，后台补价），冷启动 297.6s → 21.4s，稳态增量 14.8s。
- **验收**：全量 122 项单测通过（新增 `tests/test_v25_startup_and_429_optimization.py` 5 项）。
