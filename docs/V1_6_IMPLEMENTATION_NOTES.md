# Steam AutoFlip v1.6.0 — 库存加载状态机与 7 天冷却预估

- 日期：2026-12-03
- 基线：v1.5.1 Real-only
- 测试：68 项单元测试全绿（新增 13 项 `tests/test_inventory_loading_and_cooldown.py`）

## 1. 库存加载状态机

新增 `src/inventory_sync_flow.py`：

- `InventorySyncCoordinator` 单飞管理启动自动同步、手动拉取、向导拉取；
- 状态：`idle / restoring_session / syncing_buff / fetching_inventory / fetching_market / ready / rate_limited / error`；
- `/api/state` 返回 `inventorySync`，包含 `inProgress / phaseText / currentIndex / totalGroups / elapsedSec / error`；
- `/api/fetch_inventory` 默认 `async_mode=true`，立即返回任务状态，HTTP 线程不再同步阻塞；
- `fetch_real_inventory(progress_cb, cancel_event)` 每完成一个品种发布部分估值，并在品种之间响应取消；
- 同步阶段盘口请求使用 `fast_mode=True`：2 次重试、429 退避 8s、12s 超时；
- 启动时 `sync_buff_orders()` 可能早于首次库存拉取，`save_user_item_prefs([])` 现在直接返回，避免清空已有三态白名单；新增回归测试 `test_empty_valuation_list_does_not_wipe_tri_state_prefs`。

UI：

- 同步中空状态显示旋转指示 + 阶段 + 进度 + 耗时，不再显示「尚未加载」；
- 顶部状态条/Steam pill 显示「正在加载真实库存」；
- 拉取按钮禁用，防止重复请求；
- 错误/429 显示明确原因与重试按钮。

## 2. 7 天冷却饰品

数据模型：

- `InventoryGroup.asset_ids`：仅 `marketable=1`，可立即 `sellitem`；
- `InventoryGroup.cooldown_asset_ids`：7 天冷却资产；
- `quantity` = 两者之和；`marketable_quantity` / `cooldown_quantity` 分开口径；
- 冷却信息：`cooldown_until`、`cooldown_remaining_days`、`cooldown_is_estimated`。

解析优先级：

1. `cache_expiration` ISO 时间；
2. `owner_descriptions` / `descriptions` 中的「后可交易 / Tradable After」日期；
3. BUFF 买单账本最新购买时间 + 7 天（标记估算）；
4. 只有 `market_tradable_restriction` 或冷却文案但无日期时，保留为可见冷却行，不伪造精确时间。

永久不可售过滤：服役勋章 / 徽章 / 硬币 / 储物组件 / 默认音乐盒等即使带 `market_tradable_restriction=7` 也不进入冷却行。真实账号验证时发现 Steam 对 `2026 Service Medal`、`Global Offensive Badge`、`5 Year Veteran Coin`、默认 `Music Kit | Valve, CS:GO` 都返回 `marketable=0` 和 `market_tradable_restriction=7`，但 `cache_expiration` 为 `null`；上述过滤保证不会把账号自带内容误标成 7 天冷却。

估值与 UI：

- `ItemValuation.get_forecast_summary()` 输出 T+1/T+14 单件税后与冷却合计；
- 冷却资产 `sellableQuantity=0`、`batches=[]`，但列表和详情显示「❄️ 冷却中」及 T+1/T+14 预估；
- 顶部 KPI 单独一行「冷却中预估」，不并入当前可售总净余额；
- 批量上架 `BatchSellCoordinator.build_plan()` 只遍历 `asset_ids`，冷却资产永不进入 plan。

## 3. 验收命令

```bat
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe -m unittest discover -s tests -v
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe steam_autolister_gui.py --headless-self-test
```

2026-12-03 实机验收记录：

- 真实账号 18 个 asset / 14 个 marketable 品种，自动同步状态从 `fetching_inventory` 进入 `fetching_market` 并逐品种推进；UI 显示「正在加载真实库存」、阶段、`N/14` 与耗时，主 KPI 显示「加载中…」，不再显示 `¥0.00` 空库存。
- 永久物品过滤后 `totalGroups=14`，没有把服役勋章 / 徽章 / 老兵硬币 / 默认音乐盒误标成冷却。
- `dist\SteamAutoLister.exe` 重新构建并通过 `--headless-self-test`（T+1 ¥585.28 / T+14 ¥595.67）。
- 真实账号当前没有 7 天冷却样本，冷却 UI 由 `tests/test_inventory_loading_and_cooldown.py` 的构造数据覆盖；仍需用当天新买入账号做最终真机确认。

## 4. 仍需真实账号验收

- 登录真实账号，确认空库存启动时先显示「正在加载」而不是「尚未加载」；
- 确认 14 件库存逐品种出现，且同步完成后状态变为 `ready`；
- 若账号内有 7 天冷却饰品，确认列表出现 ❄️ 冷却中、T+1/T+14 预估，且批量上架 plan 不包含它们；
- 若 Steam 返回 429，确认错误态可重试，不再无限停在「正在加载」。



