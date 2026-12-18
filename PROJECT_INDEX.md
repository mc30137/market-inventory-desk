# Steam AutoFlip 轻量路由索引

[全局规则](AGENTS.md) · [接续进度](NOW.md) · [发布记录](docs/CURRENT_STATUS.md) · [协作分工](docs/contracts/agent_routing.md) · [记忆维护](docs/MEMORY_PROTOCOL.md)

## 1. 按任务选入口

先在 [AGENTS.md §1](AGENTS.md) 查同编号契约和回归集。下表的后端编号对应第 2 节，界面编号对应第 3 节。只读命中分段，跨域取涉及部分。全域默认禁读 `docs/archive/*`、`.workbuddy/memory/*` 与 `src/tk_legacy_gui.py`。仅整理文档时无需读取业务实现。

| 任务 | 最小读取范围（Python 模块在 `src/`） | 额外禁读 |
|---|---|---|
| 1. 定价与手续费 | `pricing.py`、`models.py`，盘口与历史来源另走第 2 域 | `ui/*`, `buff_sync.py`, `cdp_auto_auth.py` |
| 2. 库存同步与缓存 | `steam_client.py`、`inventory_sync_flow.py`、`storage.py`、后端 B8 | `ui/*`, `buff_sync.py`, `cdp_auto_auth.py` |
| 3. 挂单巡检与对账 | `listing_patrol_mixin.py`、`storage.py`、后端 B4 | `ui/*`, `buff_sync.py`, `cdp_auto_auth.py` |
| 4. 批量上架 | `batch_sell_flow.py`、`storage.py`、后端 B3 和 B10 的批量路由 | `pricing.py`, `buff_sync.py` |
| 5. Apple 前端与图表 | 界面 U1–U6、U8–U9 按需选段，后端 B1、B5 | `pricing.py`, `steam_client.py`, `buff_sync.py` |
| 6. Steam 登录 | `cdp_auto_auth.py`、后端 B6 的配置与登录、B9 | `ui/*`, `pricing.py` |
| 7. BUFF 买单 | `buff_sync.py`、`storage.py`、后端 B6 的成本与买单 | `ui/*`, `pricing.py` |
| 8. 启动、端口与打包 | 根目录 `steam_autolister_gui.py`、`build_exe.py`、`steam_autolister.spec`、后端 B2 端口与 B10 | `pricing.py` |
| 9. 全局审计 | [进度](NOW.md)、[发布记录](docs/CURRENT_STATUS.md) 与指定脱敏日志，按问题回查对应契约 | `docs/archive/*` |
| 10. 开始屏幕 | `start_menu.py`、后端 B7、B10 固定路由、界面 U7 | `pricing.py`, `steam_client.py`, `buff_sync.py`, `cdp_auto_auth.py` |
| 11. 批量重挂与中断恢复 | `batch_relist_flow.py` 的 `BatchRelistCoordinator`、`_run_plan`，后端 B3、B10，界面 U9，台账见 `storage.py` | `pricing.py`, `buff_sync.py` |

定价后续工作见[开发计划](docs/PRICING_ROADMAP.md)。截止日搜 `SmartPricingEngine.compute_deadline_plan`、`_near_ask_quote`，成交样本搜 `_history_status`，买一数量搜 `SteamClient._best_bid`，可执行批次搜 `ItemValuation.get_active_batches`，缓存恢复搜 `from_cache_dict`、`build_pyramid_batches`。UU 路由搜 `_UUFirstHandler`、`steam_route_label`、`_build_opener`，挂单错误搜 `_listing_http_status`、`_sync_listings_once`，线路表单搜 `setSteamProxyForm`、`steamRoute`。

## 2. 后端 `src/apple_server.py`

下表及界面表列出 v3.4 的定位锚点。先搜索符号，按需读取命中点附近约 50 行，证据足够即停止。

| 编号 | 入口与职责（行号） |
|---|---|
| B1 | 桌面桥接 `DESKTOP_BRIDGE_JS` 80、`DEFAULT_APPLE_PORT` |
| B2 | `resolve_resource_path` 700、`ReusableThreadingHTTPServer` 715、`AppleDesktopBackend` 810 |
| B3 | `_item_quantities` 1101、`_preflight_batch_relist_entry` 1370、`preview_batch_relist` 1485、`start_batch_relist` 1496、`start_batch_sell` 1546 |
| B4 | `_run_patrol` 1591、`reconcile_listed_assets` 1964、`_build_my_listing_summary` 2173、`sync_my_active_listings` 3231、`_sync_listings_once` 3257 |
| B5 | `search_market_catalog` 4086、`inspect_market_item` 4137、`get_state_payload` 4317 |
| B6 | `update_item_cost` 4775、`_clear_account_runtime_state` 4887、`save_config_dict` 4946、`save_login_session` 5075、`sync_buff_orders` 5136 |
| B7 | `get_start_pin_status` 5321、`pin_to_start_screen`、`unpin_from_start_screen` |
| B8 | `start_inventory_sync` 5366、`_resolve_history` 5412、`_build_ui_daily_history` 5458、`fetch_real_inventory` 5574 |
| B9 | `try_sync_cookies_from_cdp` 6257、`start_startup_auto_pull_if_ready` 6355、`start_automated_account_login` 6402 |
| B10 | `create_apple_http_server` 6568、`do_POST` 6765、`wait_for_window_lifecycle` 7060 |

## 3. 界面 `ui/apple_stocks_ui.html`

| 编号 | 入口与职责（行号） |
|---|---|
| U1 | Tailwind、Lucide 与全局样式 1–143 |
| U2 | 静态 DOM、库存栏、详情与弹窗 144–1118 |
| U3 | 状态、API 与初始化脚本 1119 起 |
| U4 | `renderAll` 1705、`renderInventoryList` 1799、`renderMarketExplorerCatalog` 2263 |
| U5 | `renderMyActiveListingsCard` 3096、`renderDetailPanel` 3369 |
| U6 | `renderMarketOrderTiersAndLegend` 3582、30 日图表与交互 |
| U7 | `btnPinToStart` 981、`renderStartPinState` 4446、`refreshStartPinStatus`、`runStartPinAction` |
| U8 | `renderBatchStatus` 4729、`openBatchModal` 4816 |
| U9 | `renderBatchRelistStatus` 2576、`pollBatchRelistStatus` 2741、`startTargetedRelist` 2909 |
