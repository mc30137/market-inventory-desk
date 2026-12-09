# Steam AutoFlip — 多 Agent 协作与按需读取总控规范 (`AGENTS.md`)

> **基线版本**：`v2.8`（2026-12-09）｜**技术栈**：Windows 单机 Python 3.8+（核心零外部 pip 依赖）+ Edge `--app` WebView + PyInstaller  
> **唯一事实来源（SSOT）**：所有异构 Agent 入口（`CLAUDE.md`、`.cursor/rules/*`）均只指向本文件。  
> **黄金原则**：读取任何源码前先查本文件第 1 节路由表；**严禁全仓通读**；大文件（`apple_server.py` / `apple_stocks_ui.html`）必须按行号分段读取或先 `grep` 定位。

---

## 1. 任务路由与文件读取预算表（Context Budget）

> 行数、体积与 Token 估算基于 v2.7 源码实测（估算口径：中文 ~1.5 tok/字，ASCII ~0.28 tok/字符）。全仓 `src/` + `ui/` 合计约 **24.6 万 Token**，**禁止** 300K 级 Agent 整仓读入。

| 任务域 | 必读文件（实测行数 / 体积 / 约 Token） | 最小回归单测集（`tests/`） | 严禁读取 | 推荐 Agent |
| :--- | :--- | :--- | :--- | :--- |
| **1. 定价算法 / 行情状态机 / 手续费 / 截止日** | `src/pricing.py` (864 行 / 36 KB / ~11k)<br>`src/models.py` (902 行 / 37 KB / ~11k)<br>*预算合计：~22k tok* | `test_gui_smoke.py`<br>`test_low_price_and_batch_sell.py`<br>`test_v20_deadline_and_ui_metrics.py`<br>`test_v26_audit_fixes.py` | `ui/*`, `tk_legacy_gui.py`, `buff_sync.py`, `cdp_auto_auth.py`, `docs/archive/*` | **Web Gemini**（推导/评审）<br>**DeepSeek 300K**（落地+单测） |
| **2. 库存同步 / 双 Context (730/2+16) / Dota 2 (570) / 429 熔断 / 30 天历史缓存** | `src/steam_client.py` (1,741 行 / 73 KB / ~21k)<br>`src/inventory_sync_flow.py` (246 行 / 9 KB / ~3k)<br>`src/storage.py` (1,349 行 / 53 KB / ~15k)<br>`src/apple_server.py` **仅读 L3219–3850** (~9k)<br>*预算合计：~48k tok* | `test_incremental_sync_and_self_use.py`<br>`test_inventory_loading_and_cooldown.py`<br>`test_v18_speed_optimizations.py`<br>`test_v19_trade_protected_inventory.py`<br>`test_v24_dota2_support.py`<br>`test_v25_startup_and_429_optimization.py`<br>`test_v26_history_cache_fix.py` | `ui/*`, `tk_legacy_gui.py`, `buff_sync.py`, `cdp_auto_auth.py`, `docs/archive/*` | **DeepSeek 300K**（实现）<br>**Web Gemini**（429/状态机设计） |
| **3. 在售挂单巡检 / 三集合对账 / 状态安全 (v2.7)** | `src/listing_patrol_mixin.py` (920 行 / 41 KB / ~12k)<br>`src/storage.py` (1,349 行 / 53 KB / ~15k)<br>`src/apple_server.py` **仅读 L944–2234** (~17k)<br>*预算合计：~44k tok* | `test_listing_patrol.py`<br>`test_v22_my_active_listings_and_cooldown_protection.py`<br>`test_v23_listings_and_session_refresh.py`<br>`test_v25_startup_and_429_optimization.py`<br>`test_v27_listing_state_safety.py` | `ui/*`, `tk_legacy_gui.py`, `buff_sync.py`, `cdp_auto_auth.py`, `docs/archive/*` | **Web Gemini**（状态机方案）<br>**DeepSeek 300K**（实现+回归） |
| **4. 批量上架队列 / 四态台账 / 待确认锁仓** | `src/batch_sell_flow.py` (430 行 / 16 KB / ~5k)<br>`src/storage.py` (1,349 行 / 53 KB / ~15k)<br>`src/apple_server.py` **仅读 L796–941, L4099–4463** (~7k)<br>*预算合计：~27k tok* | `test_low_price_and_batch_sell.py`<br>`test_v26_audit_fixes.py`<br>`test_v27_listing_state_safety.py` | `pricing.py`, `tk_legacy_gui.py`, `buff_sync.py`, `docs/archive/*` | **DeepSeek 300K** |
| **5. Apple 前端界面 / 市场看盘 / 30 日图表 / 向导交互** | `ui/apple_stocks_ui.html` (3,670 行 / 296 KB / ~88k，**按第 2 节分段读**)<br>`src/apple_server.py` **仅读 L61–524, L2255–2770** (~13k)<br>*分段预算：~30k–45k tok* | `test_v21_market_explorer_and_chart.py`<br>`test_v26_history_cache_fix.py`<br>`test_v27_listing_state_safety.py` | `pricing.py`, `steam_client.py`, `buff_sync.py`, `tk_legacy_gui.py`, `docs/archive/*` | **DeepSeek 300K**（常规交互）<br>**Web Gemini / UI 专项 Agent**（视觉重构） |
| **6. CDP 自动登录 / JWT 续期 / Cookie 提取** | `src/cdp_auto_auth.py` (490 行 / 18 KB / ~5k)<br>`src/apple_server.py` **仅读 L2897–3028, L3852–4095** (~5k)<br>*预算合计：~10k tok* | `test_cdp_auto_auth.py`<br>`test_v11_features.py`<br>`test_v23_listings_and_session_refresh.py`<br>`test_v26_audit_fixes.py` | `ui/*`, `pricing.py`, `tk_legacy_gui.py`, `docs/archive/*` | **DeepSeek 300K**（代码）<br>**Antigravity**（真号联调） |
| **7. BUFF 免密握手 / 买单成本账本** | `src/buff_sync.py` (469 行 / 19 KB / ~6k)<br>`src/storage.py` (1,349 行 / 53 KB / ~15k)<br>`src/apple_server.py` **仅读 L2811–2864, L3058–3114** (~2k)<br>*预算合计：~23k tok* | `test_v11_features.py`<br>`test_v24_dota2_support.py`<br>`test_v26_audit_fixes.py` | `ui/*`, `pricing.py`, `tk_legacy_gui.py`, `docs/archive/*` | **DeepSeek 300K** |
| **8. 窗口生命周期 / 端口隔离 / 架构守卫 / 打包** | `steam_autolister_gui.py` (353 行 / ~5k)<br>`src/apple_server.py` **仅读 L525–567, L4099–4575** (~6k)<br>`build_exe.py` (149 行) / `steam_autolister.spec` (89 行)<br>*预算合计：~12k tok* | `test_app_launch.py`<br>`test_port_isolation.py`<br>`test_module_architecture.py` | `pricing.py`, `tk_legacy_gui.py`, `docs/archive/*` | **DeepSeek 300K**（脚本）<br>**Antigravity**（Win11 EXE 实测） |
| **9. 跨模块全局审计 / 实盘长日志诊断** | `AGENTS.md` + `docs/CURRENT_STATUS.md` (100 行 / ~5k) + 指定日志 | 全量 191 项单测 | `docs/archive/*`, `tk_legacy_gui.py` | **DeepSeek 1M** |
| **10. 启动图标固定到开始屏幕 (v2.8)** | `src/start_menu.py` (710 行 / ~9k)<br>`src/apple_server.py` **仅读 L3211–3270（backend 方法）, L4196–4200, L4485–4490** (~2k)<br>`ui/apple_stocks_ui.html` **仅读 L915–937（卡片）, L3309–3400（事件）** (~3k)<br>*预算合计：~14k tok* | `test_v28_start_menu_pin.py`<br>`test_module_architecture.py` | `pricing.py`, `steam_client.py`, `buff_sync.py`, `cdp_auto_auth.py`, `tk_legacy_gui.py`, `docs/archive/*` | **DeepSeek 300K**（实现）<br>**Antigravity**（Win11 真机动词联调） |

---

## 2. 两大超长文件的分段导航锚点（严禁整文件读入）

### `src/apple_server.py`（4,575 行 / ~209 KB / ~60k tok）
| 行号区间 | 职责分段 | 关键符号 |
| :--- | :--- | :--- |
| `L1–524` | 常量与注入前端的桌面桥接 JS | `DEFAULT_APPLE_PORT`, `DESKTOP_BRIDGE_JS` |
| `L525–795` | 资源路径、端口服务基类、Backend 初始化与快照恢复 | `resolve_resource_path`, `ReusableThreadingHTTPServer`, `AppleDesktopBackend.__init__`, `_restore_snapshot_on_startup` |
| `L796–1104` | 数量拆分、批量上架入口、巡检与台账对账 | `_item_quantities`, `start_batch_sell`, `run_deadline_and_pump_patrol`, `reconcile_listed_assets` |
| `L1133–2234` | 挂单汇总、后台挂单同步、Tier-2 补价、改挂/撤单 | `_build_my_listing_summary`, `_rebuild_my_listing_valuations_from_sources`, `_start_background_listing_sync`, `_start_background_tier2_pricing`, `sync_my_active_listings`, `reprice_or_cancel_my_listings` |
| `L2255–2770` | 市场看盘搜索/详情、`/api/state` 完整载荷构建 | `search_market_catalog`, `inspect_market_item`, `get_state_payload` |
| `L2811–3209` | 成本编辑、配置白名单保存、登录态、BUFF 同步、连通测试 | `update_item_cost`, `save_config_dict`, `save_login_session`, `sync_buff_orders`, `test_all_connections` |
| `L3211–3270` | **开始屏幕固定（v2.8）** | `get_start_pin_status`, `pin_to_start_screen`, `unpin_from_start_screen` |
| `L3272–3905` | 库存单飞同步、`_resolve_history` 闸门、30 日日线聚合、`fetch_real_inventory` | `start_inventory_sync`, `_resolve_history`, `_build_ui_daily_history`, `fetch_real_inventory` |
| `L3907–4150` | CDP Cookie 同步、开机自动同步、自动填表登录 | `try_sync_cookies_from_cdp`, `start_startup_auto_pull_if_ready`, `start_automated_account_login` |
| `L4154–4575` | HTTP 路由分发与 Edge 窗口生命周期看门狗 | `create_apple_http_server`, `wait_for_window_lifecycle`, `_is_steam_autoflip_alive` |

### `ui/apple_stocks_ui.html`（3,769 行 / ~306 KB / ~88k tok）
| 行号区间 | 职责分段 | 关键入口 |
| :--- | :--- | :--- |
| `L1–142` | CDN 依赖（Tailwind / Lucide）与全局 CSS | `<style>...</style>` |
| `L144–973` | 页面静态 DOM 骨架（顶栏、左侧库存栏、详情区、弹窗） | `<body>` |
| `L915–937` | **开始屏幕固定卡片（v2.8）** | `#btnPinToStart`, `#btnUnpinFromStart`, `#btnRefreshStartPin`, `#startPinBadge` |
| `L974–1474` | 状态变量、API 封装、工具函数与事件初始化 | `<script>` 头部 |
| `L1475–2150` | 主渲染管线、左侧库存列表、市场看盘目录 | `renderAll`, `renderInventoryList`, `renderMarketExplorerCatalog` |
| `L2151–2502` | 我的挂单诊断卡片与右侧详情主面板 | `renderMyActiveListingsCard`, `renderDetailPanel` |
| `L2503–3490` | 盘口阶梯、30 日走势图/红线/标尺与交互控制 | `renderMarketOrderTiersAndLegend` 及图表逻辑 |
| `L3309–3400` | **开始屏幕固定事件绑定（v2.8）** | `renderStartPinState`, `refreshStartPinStatus`, `runStartPinAction` |
| `L3491–3769` | 批量上架弹窗与状态轮询 | `renderBatchStatus`, `openBatchModal` |

> `src/tk_legacy_gui.py`（1,157 行 / 46 KB）为 `--ui tk` 备用旧界面，除非用户点名修改，一律不读不改。

---

## 3. 不可破坏的核心工程契约（Hard Invariants — 由 22 文件 / 191 项单测守卫）

> 以下条款均直接对应 `tests/` 中的强制断言；修改任意相关模块后必须跑通对应回归单测与全量 191 项单测。

### A. 安全、凭据与外部平台红线
1. **Steam 密码绝不落盘 & 配置白名单**（`src/apple_server.py` → `/api/auto_login`, `save_config_dict`）：
   - 向导输入的 Steam 密码与 5 位令牌码只允许在内存中传给 CDP 填表脚本，**严禁**写入 `config.json`、日志或任何持久化文件。
   - `save_config_dict()` 仅接受白名单字段，新增配置项必须显式加白名单，不得整包 `setattr`；HTTP 层保留 Host/CSRF 与坏数值/非布尔参数校验（`test_v26_audit_fixes.py`）。
   - `remember_login=False` 时 `PersistenceManager.save_config(..., include_secrets=False)` 必须将 `steam_login_secure` / `session_id` / `buff_session` / `buff_device_id` 写空；JWT 续期严禁落盘 `steamRefresh_steam`，且必须校验同账号 `steam_id` 前缀防止跨号覆盖。
2. **零 BUFF 封号风险 & Cookie 域隔离**（`src/buff_sync.py`）：
   - **严禁**携带用户 BUFF 会话请求 `/api/market/goods` 等公共市场查价接口；仅允许低频拉取个人买单 `/api/market/buy_order/history`（遇 `purchase_ledger.json` 已有订单号即止）。
   - Steam OpenID 握手过程**严禁**向 BUFF 域名发送任何 Steam Cookie；买单成本匹配不得跨磨损/StatTrak 错配（`test_v26_audit_fixes.py`）。
3. **Steam 15% 复合手续费 & 分值强类型隔离**（`src/models.py` → `SteamFeeCalculator`）：
   - `POST /market/sellitem/` 的 `price` 为**卖家税后实收分值（`SellerCents`）**，`/market/mylistings` 及 `QueryMyListings` 返回为**买家支付分值（`BuyerCents`）**；买家价转 API 参数必须经 `SteamFeeCalculator.buyer_yuan_to_seller()`。
   - `sellitem` 严格校验结构化返回：拒绝字符串 `"false"`、不重放 POST 写请求。
   - 币种强制 CNY 23 校验：`QueryMyListings` 中 `currencyid=2023` 归一为 CNY 23；盘口若返回 USD（`eCurrency=1`）拒绝并回退 CNY overview，历史 USD 须换算且无汇率时丢弃（`test_v24_dota2_support.py`, `test_v27_listing_state_safety.py`）。

### B. 架构、端口与生命周期守卫
4. **主入口 Facade 行数与 Re-export 守卫**（`tests/test_module_architecture.py`）：
   - `steam_autolister_gui.py` 行数必须严格 **< 400 行**（当前 353 行），业务逻辑一律放 `src/*.py`。
   - 必须保持 10 个核心符号的恒等 re-export：`AppConfig`, `SteamFeeCalculator`, `SmartPricingEngine`, `PersistenceManager`, `ListedAssetLedger`, `SteamClient`, `BuffOrderSyncClient`, `ListingPatrolMixin`, `AppleDesktopBackend`, `SteamAutoListerApp`。
   - `AGENTS.md`、`README.md`、`.gitignore`、`docs/CURRENT_STATUS.md` 四个根目录/文档文件必须存在。
5. **Windows 端口隔离与窗口看门狗**（`src/apple_server.py`）：
   - 绑定 `DEFAULT_APPLE_PORT (28473)` 前必须 TCP 探活，防 Windows `SO_REUSEADDR` 劫持僵尸实例端口。
   - `launch_apple_webview_window` 在 `proc.wait()` 后必须进入 `wait_for_window_lifecycle()` 看门狗循环，防止 `msedge.exe` 启动器秒退误杀本地 HTTP 服务。
   - 运行时严禁注入演示库存（`AppleDesktopBackend` 默认 `valuations=[]`, `data_source="empty"`）；`build_demo_valuations()` 仅用于 `--headless-self-test` 和单测。

### C. 自用记忆、定价与批量上架安全
6. **自用记忆黑名单铁律**（`excluded_items.json` `schema_version=3`）：
   - **仅**用户在 UI 拨为「自用保留」的饰品为自用；其余所有未标记饰品 100% 默认可售（`excluded_self_use=False`）。
   - 后台库存拉取与 BUFF 同步只允许调用 `PersistenceManager.save_buy_costs()`，**严禁**调用 `save_user_item_prefs()`；前端自用开关必须 `POST /api/toggle_self_use` 并应用后端返回的 `state`。
7. **心理底价、缺失盘口与涨跌保护**（`src/pricing.py`）：
   - `min_price_cny` / `min_acceptable_price_cny` 只是心理底价拦截阈值（`below_reservation_price=True` → `get_active_batches()` 为空），**绝不得**充当挂单价下限强行抬高市场价。
   - 盘口缺失时阻塞上架（严禁伪造 `ask1`）；`pump_halt` 触发时阻塞 `get_active_batches()`；T+1 偏高诊断以 `max(T+1, ask1)` 为锚点，仅超锚点 5% 且高于卖一 `max(0.05 元, 5%)` 才标 `overpriced`（`test_v27_listing_state_safety.py`）。
8. **四态台账、三集合对账与不完整零删除（v2.7 核心）**（`src/storage.py`, `src/listing_patrol_mixin.py`, `src/apple_server.py`）：
   - 真实 `POST /market/sellitem/` 返回 `success=true` 后才写台账；`requires_confirmation=true` 写 `pending_confirmation`，绝不提前写 `listed`。
   - `is_blocked()` / `get_blocked_asset_ids()` 必须为**纯读**，绝不再因 30 分钟超时自动取消 `pending_confirmation`；`listed` / `on_hold` / `pending_confirmation` / `unverified` 四态均永久阻塞重复上架。
   - `reconcile_active_listings()` 仅当 `complete=True`（`active` + `pendingconfirmation` + `onhold` 三分类全成功且 `bMore=False`）时才允许处理远端缺失；`complete=False` 或 429/空结果异常时**零删除**并保留上次快照。
   - 批量上架严禁前端 `setInterval` 伪造进度，必须走 `POST /api/batch_sell` + `GET /api/batch_sell/status`。

### D. 库存同步、429 熔断与 30 天历史缓存（v2.5–v2.6）
9. **双 Context（730/2 + 730/16）与 Dota 2（570/2）隔离**（`src/steam_client.py`）：
   - CS2 必须合并 `730/2` 与 `730/16`（交易保护），`730/16` 资产归入 `cooldown_asset_ids` + `trade_protected_asset_ids`，绝不进入可售 `asset_ids`；`730/16` 瞬时失败或 401 时必须保留缓存中的冷却资产，严禁清空。
   - Dota 2 资产必须透传 `appid=570` 至查价、上架与改价。
10. **单飞协调器、三级独立熔断与分域节流**（`src/inventory_sync_flow.py`, `src/steam_client.py`, `src/apple_server.py`）：
    - 所有真实库存拉取必须经 `InventorySyncCoordinator` 异步单飞；启动优先挂载 `inventory_cache.json`（`SCHEMA_VERSION=2`），冷启动仅同步查 Tier-1（立即可售新品），纯冷却/自用交后台 Tier-2 补价；挂单同步在后台线程异步执行，不阻塞库存 READY。
    - 三条独立会话级熔断：`orderbook` / `QueryPriceHistory` / `QueryMyListings`（冷却 600s，`fast_mode=True` 快速降级，**绝不回退已 404 的 `/market/mylistings/render/`**）。
    - 节流按域名隔离：仅 `steamcommunity.com` / `steampowered.com` 走令牌桶，写操作固定 1.5~2.2s，外部比价 API 0ms 直发。
11. **30 天历史时间戳解耦与 UTC 统一**（`src/models.py`, `src/storage.py`, `src/apple_server.py`）：
    - `history_fetched_at` 与 `cached_at` 严格分离：仅 `fetch_history()` 真实返回 `len >= 2` 时更新；失败/空/单点/熔断**绝不续命**；`market_cache_ttl_sec=12h` + 末点滞后 `>24h` 兜底过期 + 手动全量刷新 `1h` 防连点。
    - 内部时间统一 UTC naive；落盘经 `decimate_history_for_cache()` 分层抽稀（上限 400 点）；前端图表经 `_build_ui_daily_history()` 聚合为 30 天本地自然日日线（严禁切片 `m.history[-31:]`）。

### E. 开始屏幕固定安全边界（v2.8）
12. **开始屏幕固定零副作用**（`src/start_menu.py`）：
    - 快捷方式只允许写入**当前用户** `%APPDATA%\Microsoft\Windows\Start Menu\Programs`，严禁写 `ProgramData` 全局目录、严禁提权、严禁触碰注册表。
    - `unpin_launch_icon()` **只移除开始屏幕图钉，绝不删除 `.lnk` 文件**（`test_v28_start_menu_pin.py` 强制断言文件仍存在）。
    - 所有 COM 调用必须走独立 `powershell.exe -EncodedCommand` 子进程并带硬超时（创建 25s / 枚举 20s / 动词 15s）；**严禁**在主进程内同步调用 shell 动词（已知部分 Win11 版本 `DoIt()` 会永久阻塞）。
    - `classify_start_verb()` 必须只认「开始 / Start」相关动词，**「固定到任务栏 / Pin to Taskbar」必须返回空**；固定状态一律以「重新枚举动词是否出现 unpin 动词」为准，不得凭 `DoIt()` 返回就宣称成功。

---

## 4. 多 Agent 分工与协作流

1. **Web Gemini（配额充足 — 架构师与算法/根因引擎）**：负责定价模型、状态机设计、复杂 Bug 根因定位与规格书（Markdown）；输出代码片段必须在代码块上方标注完整相对路径（如 `src/pricing.py`）。
2. **DeepSeek 300K（配额充足 — 本地主力开发）**：负责模块代码落地、常规前端交互与单测补齐；并行特性使用独立 `git worktree` 隔离；每完成 2~3 个功能点或触发上下文压缩前，须按 `docs/HANDOFF_TEMPLATE.md` 交接并开新窗口。
3. **DeepSeek 1M（中等配额 — 全局审计与日志分析）**：仅用于跨模块依赖扫描、大体积实盘日志分析或全仓一致性审计。
4. **Antigravity（配额稀缺 — 实机验收与高价值把关）**：**严禁**用于写样板代码或读历史归档；仅用于 Windows 11 真号 Cookie 联调、`dist\SteamAutoLister.exe` 实机验收与合并前阻塞级 Code Review。

---

## 5. 本地验证、回滚与打包标准命令

每次改动后必须按顺序通过以下 3 步（版本升级前先确认 `git status` 干净，**用 git commit 作回滚点，不再复制目录备份**）：

```bat
:: 1. 运行全量 191 项单元测试（必须 0 failures, 0 errors；支持先跑第 1 节最小回归集再跑全量）
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe -m unittest discover -s tests -v

:: 2. 运行无头估值与架构自检基线
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe steam_autolister_gui.py --headless-self-test

:: 3. 打包 dist\SteamAutoLister.exe（Agent 后台执行推荐直调 build_exe.py，避免 build_exe.bat 交互 pause）
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe build_exe.py
```

---

## 6. 记忆体系索引与交接规则

详细更新时机、失效判定与归档策略见 **`docs/MEMORY_PROTOCOL.md`**，跨 Agent 交接统一使用 **`docs/HANDOFF_TEMPLATE.md`**：

| 文件 | 层级与职责 | 何时必须更新 |
| :--- | :--- | :--- |
| `AGENTS.md`（本文件） | **L1 长期契约与路由总控** | 仅在硬约束变化、新增/拆分模块、测试总数或大文件行数漂移 >15% 时更新 |
| `docs/CURRENT_STATUS.md` | **L2 当前版本快照（滚动 3 版）** | 每次发版或主干功能合入后**必须**更新；旧版本摘要滚动移入 `docs/archive/` |
| `docs/HANDOFF_*.md` / `docs/V*_IMPLEMENTATION_NOTES.md` | **L3 任务交接与单版验收单** | 跨 Agent 交接或发版时创建；闭环合入并同步至 L2 后移入 `docs/archive/`（永不删除） |
| `.workbuddy/memory/YYYY-MM-DD.md` | **L4 本地执行流水账**（`.gitignore` 已忽略） | 本地 Agent 实机部署、SHA256、git 哈希记录；不替代 L1–L3 |
