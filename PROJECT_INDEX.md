# Steam AutoFlip 轻量路由索引

[全局规则](AGENTS.md) · [接续进度](NOW.md) · [发布记录](docs/CURRENT_STATUS.md) · [协作分工](docs/contracts/agent_routing.md) · [记忆维护](docs/MEMORY_PROTOCOL.md)

## 1. 按任务选入口

先在 [AGENTS.md §1](AGENTS.md) 查同编号契约和回归集。下表的后端编号对应第 2 节，界面编号对应第 3 节。只读命中分段，跨域取涉及部分。全域默认禁读 `docs/archive/*`、`.workbuddy/memory/*` 与 `src/tk_legacy_gui.py`。仅整理文档时无需读取业务实现。

| 任务 | 最小读取范围（Python 模块在 `src/`） | 额外禁读 |
|---|---|---|
| 1. 定价与手续费 | `pricing.py`、`models.py` | `ui/*`, `buff_sync.py`, `cdp_auto_auth.py` |
| 2. 库存同步与缓存 | `steam_client.py`、`inventory_sync_flow.py`、`storage.py`、后端 B8 | `ui/*`, `buff_sync.py`, `cdp_auto_auth.py` |
| 3. 挂单巡检与对账 | `listing_patrol_mixin.py`、`storage.py`、后端 B4 | `ui/*`, `buff_sync.py`, `cdp_auto_auth.py` |
| 4. 批量上架 | `batch_sell_flow.py`、`storage.py`、后端 B3 和 B10 的批量路由 | `pricing.py`, `buff_sync.py` |
| 5. Apple 前端与图表 | 界面 U1–U6、U8 按需选段，后端 B1、B5 | `pricing.py`, `steam_client.py`, `buff_sync.py` |
| 6. Steam 登录 | `cdp_auto_auth.py`、后端 B6 的配置与登录、B9 | `ui/*`, `pricing.py` |
| 7. BUFF 买单 | `buff_sync.py`、`storage.py`、后端 B6 的成本与买单 | `ui/*`, `pricing.py` |
| 8. 启动、端口与打包 | 根目录 `steam_autolister_gui.py`、`build_exe.py`、`steam_autolister.spec`、后端 B2 端口与 B10 | `pricing.py` |
| 9. 全局审计 | [进度](NOW.md)、[发布记录](docs/CURRENT_STATUS.md) 与指定脱敏日志，按问题回查对应契约 | `docs/archive/*` |
| 10. 开始屏幕 | `start_menu.py`、后端 B7、B10 固定路由、界面 U7 | `pricing.py`, `steam_client.py`, `buff_sync.py`, `cdp_auto_auth.py` |

当前工作树还有三份未跟踪测试。定价加跑 `test_v29_pricing_calibration.py`，库存加跑 `test_v29_incremental_price_refresh_and_429_guard.py`，库存与巡检均加跑 `test_v29_listing_schema_and_ctx16_fix.py`。合入后移至对应回归集。

跨域定位时先搜索符号。定价缓存恢复见 `models.py` 的 `ItemValuation.from_cache_dict` 与 `build_pyramid_batches`。UU 路由见 `steam_client.py` 的 `_UUFirstHandler`、`steam_route_label`、`_build_opener`。挂单错误分类见 `listing_patrol_mixin.py` 的 `_listing_http_status` 与后端 B4 的 `_sync_listings_once`。配置入口见 B1、B6，界面搜 `setSteamProxyForm` 和 `steamRoute`。

## 2. 后端 `src/apple_server.py`

行号取自 2026-12-12 工作树。切换提交后先搜索符号，按命中位置上下约 50 行取片段，证据足够即停止。

| 编号 | 范围 | 入口与职责 |
|---|---|---|
| B1 | 1–529 | 桌面桥接 `DESKTOP_BRIDGE_JS`、`DEFAULT_APPLE_PORT` |
| B2 | 530–801 | `resolve_resource_path`、`ReusableThreadingHTTPServer`、初始化与快照恢复 |
| B3 | 802–957 | 数量拆分 `_item_quantities`、`start_batch_sell` |
| B4 | 958–2364 | 巡检 958、`reconcile_listed_assets` 1157、汇总 1315、后台同步 1662、补价 1742、`sync_my_active_listings` 1857、改挂或撤单 2226 |
| B5 | 2365–2930 | `search_market_catalog`、`inspect_market_item`、`get_state_payload` 2587 |
| B6 | 2931–3363 | `update_item_cost`、`save_config_dict` 3017、`save_login_session` 3148、`sync_buff_orders` 3200、连通测试 3258 |
| B7 | 3364–3408 | `get_start_pin_status`、`pin_to_start_screen`、`unpin_from_start_screen` |
| B8 | 3409–4080 | `start_inventory_sync`、`_resolve_history` 3452、`_build_ui_daily_history` 3496、`fetch_real_inventory` 3571 |
| B9 | 4081–4327 | `try_sync_cookies_from_cdp`、启动同步 4155、自动登录 4202 |
| B10 | 4328 起 | `create_apple_http_server`，开始屏幕路由 4472、4660 附近，`wait_for_window_lifecycle` 4701 |

## 3. 界面 `ui/apple_stocks_ui.html`

| 编号 | 范围 | 入口与职责 |
|---|---|---|
| U1 | 1–143 | Tailwind、Lucide 与全局样式 |
| U2 | 144–1000 | 静态 DOM、库存栏、详情与弹窗 |
| U3 | 1001–1501 | 状态、API 与初始化 |
| U4 | 1502–2178 | `renderAll`、`renderInventoryList` 1593、`renderMarketExplorerCatalog` 2035 |
| U5 | 2179–2530 | `renderMyActiveListingsCard`、`renderDetailPanel` 2334 |
| U6 | 2531 起 | `renderMarketOrderTiersAndLegend`、30 日图表与交互 |
| U7 | 915–937、3344 附近 | `btnPinToStart`、`renderStartPinState`、`refreshStartPinStatus` 3373、`runStartPinAction` 3382 |
| U8 | 3604 起 | `renderBatchStatus`、`openBatchModal` 3668 与轮询 |
