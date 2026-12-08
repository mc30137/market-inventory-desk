# v2.7 挂单状态机与对账安全修复（2026-12-08）

## 云决策：方案 A+（分类状态机 + 三集合完整对账 + 不完整零删除）

### 已落地

1. **pending 不再本地超时自动取消**（`src/storage.py`）
   - `is_blocked()` / `get_blocked_asset_ids()` 改为纯读，删除 30 分钟后改 `cancelled` 的写操作。
   - 新增 `is_pending_stale()`，超时只作为 UI 提醒；`pending_confirmation` 永远阻塞重复上架。
   - 新增 `unverified`、`on_hold` 状态，均进入 `BLOCKED_STATUSES`。

2. **三集合对账，不完整零删除**（`src/storage.py`、`src/apple_server.py`）
   - `reconcile_active_listings()` 新增 `pending_asset_ids` / `on_hold_asset_ids` / `inventory_asset_ids` / `complete`。
   - `active → listed`、`onhold → on_hold`、`pendingconfirmation → pending_confirmation`；pending 与 active 混排时保留 pending。
   - `complete=False` 不允许任何删除/取消；只有完整三分类查询才处理“远端缺失”。
   - 远端缺失且背包也无此资产：pending 转 `unverified` 并继续阻塞，listed/on_hold 才取消。
   - `reconcile_listed_assets()` 改为复用 `sync_my_active_listings(force_probe=True)`，不再直接拿未分类的 active 集合默认 `complete=True`。

3. **`QueryMyListings` 完整性与币种修复**（`src/listing_patrol_mixin.py`）
   - `currencyid` 同时接受 `23` 与 `2000 + 23 = 2023`，不再把真实人民币挂单价格归零后静默丢弃。
   - 未查 `pendingconfirmation` / `onhold` 时 `last_listings_fetch_complete=False`；旧接口一律不完整。
   - 次分类解析 `None` 不再迭代抛 `TypeError`；429/解析失败立即中止整个次分类流程，不再继续请求 `onhold`。
   - 原始 `rgListings` 非空但全部无法得到有效人民币价格时，标记本轮不完整，绝不冒充“成功空列表”。

4. **空结果防呆 + 增量落盘**（`src/apple_server.py`）
   - 空结果且本地仍有挂单、或本轮不完整/限流/解析异常时，保留 `active_market_listings` 与 `active_listings_snapshot`，状态置 `partial_or_unverified`，零删除。
   - 不完整但非空的返回采用增量合并，不丢上次见过的挂单；只有 `complete=True` 才整体落盘。
   - `listed/assets` 写入 `listing_id`、`source`、`last_verified_at`；`mark_on_hold` / `mark_unverified` 同步落库。
   - 库存同步完成后执行一次性 `migrate_false_timeout_cancellations(inventory_asset_ids)`：旧超时取消记录 17 件回到背包的保持 cancelled，10 件不在背包的转 `unverified` 并重新锁仓。

5. **定价诊断与 T+1 口径统一**（`src/apple_server.py`）
   - 判断锚点改为 `max(T+1, ask1)`；只有超过锚点 5% 且高于卖一 `max(0.05 元, 5%)` 才标 `isOverpriced/high`。
   - T+1 正常阶梯溢价（≤ 锚点 5%）标 `strategy_premium`，不再误报“定价偏高”。
   - pending/unverified 档位不再参与 overpriced 统计，不显示“一键改挂”操作。

6. **数量与前端状态拆分**（`src/apple_server.py`、`ui/apple_stocks_ui.html`）
   - `_item_quantities` 由 ledger 补齐 `listedQuantity / onHoldQuantity / pendingQuantity / unverifiedQuantity`，并按 asset_id 去重；新增 `backpackQuantity`，同一资产不再同时算“背包”和“已挂”。
   - `notSellableReason` 优先输出 `ledger_blocked`，文案拼接“在售 X · 暂挂 Y · 待确认 Z · 待核对 W · 冷却 N”；不再先判冷却就覆盖挂单状态。
   - 前端 `cooldownOnly` 增加 `ledgerOpenCnt === 0`；行卡片/详情/横幅拆分为在售、暂挂、待确认、待核对；`notSellableText` 直接渲染后端原因，删除“暂无可售数量（可能已被台账标记…）”。
   - 待确认/待核对档位隐藏“改挂/撤回”按钮，避免对没有 listing_id 的挂单发操作。

7. **批量上架后即时入账 + 4 秒后刷新库存**（`src/batch_sell_flow.py`、`src/apple_server.py`）
   - `BatchSellCoordinator.on_batch_complete` 回调；有成功上架时立即重建 `my_listing_valuations`，4 秒后启动一次增量库存同步（带凭证守卫，测试环境不触发）。

### 验证

- 新增 `tests/test_v27_listing_state_safety.py`（13 项）：TTL 不改状态、不完整零删除、pending/active 混排不提升、三集合完整空结果分流、迁移分流、2023 币种、次分类不完整、429 中止、空结果保留快照、T+1 锚点不误报、pending 不参与 overpriced、前端文案守卫。
- 全量单测：**166 项通过**（`python -m unittest discover -s tests -v`）。
- `steam_autolister_gui.py --headless-self-test`：通过。
- `build_exe.bat`：`dist\SteamAutoLister.exe` 构建成功，打包产物 `--headless-self-test` 退出码 0。
