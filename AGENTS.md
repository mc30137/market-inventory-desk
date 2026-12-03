# Steam AutoFlip — 多 Agent 协同开发与上下文管理规范 (`AGENTS.md`)

> **致所有接入本仓库的 AI Agent（Web Gemini / DeepSeek 300K / DeepSeek 1M / Antigravity）**：
> 在读取任何源码文件前，**必须先阅读本索引文件**。本项目已从原本 3,297 行的单文件拆分为职责单一的模块化架构（`src/*` + `ui/*`）。为节省上下文 Token 并避免 `git worktree` 并行开发冲突，**严禁一次性全量读取整个仓库或读取无关模块**。

## 1. 上下文卫生与按需加载路由表（Context Hygiene）

接到任务后，请根据任务类型**仅加载下表对应的 1～2 个源码文件**（切勿读取 `src/tk_legacy_gui.py` 或 `docs/archive/*` 归档文件，除非用户明确要求修改旧版 Tkinter 界面）：

| 任务领域 | 仅需读取的目标文件 | 严禁无关读取的文件 | 推荐分配的 Agent |
| :--- | :--- | :--- | :--- |
| **定价算法 / 行情状态机 / 手续费公式** | `src/pricing.py` (636 行)<br>`src/models.py` (613 行，含快照序列化) | `ui/*`, `src/tk_legacy_gui.py`, `src/buff_sync.py` | **Web Gemini**（推导算法）<br>**DeepSeek 300K**（落地单测） |
| **Apple 极简前端界面 / 样式 / 向导交互** | `ui/apple_stocks_ui.html`<br>`src/apple_server.py` (2062 行) | `src/pricing.py`, `src/steam_client.py`, `src/tk_legacy_gui.py` | **DeepSeek 300K** |
| **CDP 自动登录 / Cookie 提取 / Edge 调试端口** | `src/cdp_auto_auth.py` (374 行)<br>`src/apple_server.py` (2062 行) | `ui/*`, `src/pricing.py`, `src/tk_legacy_gui.py` | **DeepSeek 300K** |
| **BUFF 免密登录 / 买单账本 / 加权成本** | `src/buff_sync.py` (409 行)<br>`src/storage.py` (847 行，含 InventorySnapshotCache) | `ui/*`, `src/pricing.py`, `src/tk_legacy_gui.py` | **DeepSeek 300K** |
| **Steam 库存拉取 / 盘口接口 / 批量上架队列** | `src/steam_client.py` (1147 行)<br>`src/inventory_sync_flow.py` (246 行)<br>`src/listing_patrol_mixin.py` (220 行) | `ui/*`, `src/tk_legacy_gui.py` | **DeepSeek 300K** |
| **批量上架 / 四态台账 / 待确认对账** | `src/batch_sell_flow.py` (387 行)<br>`src/storage.py` (847 行)<br>`src/apple_server.py` (2062 行) | `src/pricing.py`, `src/tk_legacy_gui.py` | **DeepSeek 300K** |
| **窗口生命周期 / 端口隔离 / PyInstaller 打包** | `src/apple_server.py` (2062 行)<br>`steam_autolister_gui.py` (320 行)<br>`build_exe.py` / `steam_autolister.spec` | `src/pricing.py`, `src/tk_legacy_gui.py` | **DeepSeek 300K**（脚本修改）<br>**Antigravity**（Windows 11 实机验收） |
| **全库依赖扫描 / 实盘长日志诊断** | `AGENTS.md` + `docs/CURRENT_STATUS.md` + 运行日志 | `docs/archive/*` | **DeepSeek 1M** |

## 2. 四大 Agent 角色分工与工作流准则

1. **Web Gemini（配额充足 — 架构师与算法引擎）**：
   * 负责复杂定价数学模型推导、棘手 Bug 根因定位与跨模块接口设计；
   * 输出代码片段时，必须在每个 Markdown 代码块上方明确标注完整项目相对路径（如 `src/pricing.py`）。
2. **DeepSeek 300K（配额充足 — 本地主力开发）**：
   * 负责本地模块代码集成、前端 HTML/JS 交互实现与单元测试补齐；
   * 并行开发多个特性时，在完成单次规划后使用独立的 `git worktree` 分支隔离改动，由于各子系统已拆分至 `src/*.py` 独立文件，不同 worktree 修改不同模块可实现**零合并冲突**；
   * 连续完成 2～3 个功能点或触发上下文压缩后，应基于 `docs/CURRENT_STATUS.md` 开启新窗口交接。
3. **DeepSeek 1M（中等配额 — 全局审计与日志分析）**：
   * 仅在需要跨模块全局依赖检查或分析大体积运行/网络日志时调用。
4. **Antigravity（配额稀缺 — 实机验收与高价值把关）**：
   * **严禁**消耗 Antigravity 配额编写样板代码或阅读历史归档；
   * 仅用于 Windows 11 实机环境下的真号 Cookie 联调、`dist\SteamAutoLister.exe` 启动验收以及合并前的阻塞级（Blocking Issues Only）Code Review。

## 3. 工程目录结构与模块职责总览

```text
Steam AutoFlip/
├── AGENTS.md                     # [必读] 多 Agent 协作路由总索引与模块契约
├── README.md                     # 项目快速上手与构建说明
├── .gitignore                    # 本地敏感配置与构建产物忽略规则
├── steam_autolister_gui.py       # 轻量级主入口与向后兼容 Facade (320 行，严禁在此堆砌业务逻辑)
├── steam_autolister.spec         # PyInstaller 打包配置 (含 src/*, ui/*, assets/*)
├── build_exe.py                  # 自动探测带 Tkinter 的 Python 3.8+ 解释器并驱动打包
├── build_exe.bat                 # Windows 双击一键测试 + 打包批处理
├── assets/
│   ├── app_icon.ico              # 多尺寸 (256/128/64/48/32/16) 高清透明圆角 Windows 图标
│   └── app_icon.png              # 256x256 高清 PNG 图标
├── ui/
│   └── apple_stocks_ui.html      # Apple Cupertino 浅色极简前端 (Stocks 左右分栏 + 三步傻瓜向导)
├── src/
│   ├── __init__.py
│   ├── models.py                 # (613 行) 数据结构、快照序列化、SellResult、SellerCents/BuyerCents 强类型与 SteamFeeCalculator
│   ├── pricing.py                # (636 行) 四态行情识别、T+1/T+14 动态墙、市场可成交价 + 心理底价拦截
│   ├── storage.py                # (847 行) PersistenceManager(自用 schema v2) + InventorySnapshotCache(增量快照 Diff) + 四态 ListedAssetLedger
│   ├── steam_client.py           # (1147 行) SteamClient (库存归并、730/2+730/16 双 Context、自用判定、orderbook/历史双熔断、自适应节流、结构化 sellitem)
│   ├── batch_sell_flow.py        # (387 行) 真实批量上架队列、防重推、待确认台账、异步状态与中止
│   ├── inventory_sync_flow.py    # (246 行) 单飞库存同步状态机（启动/增量/全量/向导共用）
│   ├── buff_sync.py              # (409 行) BuffOrderSyncClient (Steam OpenID 免密握手与增量买单账本)
│   ├── listing_patrol_mixin.py   # (220 行) 在售挂单巡检与防卖飞/滞销自动撤单 Mixin
│   ├── cdp_auto_auth.py          # (374 行) 标准库 RFC 6455 WebSocket CDP 客户端、自动填表与 Cookie 内存级提取
│   ├── apple_server.py           # (2062 行) 多线程 HTTP 服务、快照挂载/增量 Diff、REST API、库存同步编排、端口隔离、Web Worker 心跳看门狗与 REST API
│   └── tk_legacy_gui.py          # (1165 行) 经典深色 Tkinter 备用界面 (--ui tk，平时无需读取)
├── tests/
│   ├── test_app_launch.py        # Edge --app 独立 profile 与启动器秒退存活看门狗测试
│   ├── test_cdp_auto_auth.py     # CDP 端口复用、自动填表脚本与 Cookie 解析单测
│   ├── test_gui_smoke.py         # 15% 手续费正反推对拍、持久化与 Tkinter 冒烟测试
│   ├── test_listing_patrol.py    # 在售巡检与撤单决策单测
│   ├── test_low_price_and_batch_sell.py # 低价不高于 ask1、心理底价拦截、批量上架四态与 HTTP 路由
│   ├── test_port_isolation.py    # Windows SO_REUSEADDR 僵尸端口隔离单测
│   ├── test_v11_features.py      # Q1 三态白名单、BUFF 增量账本、智能 Cookie 解析与图标路由测试
│   └── test_module_architecture.py # 模块化架构守卫测试 (防止主入口文件再次膨胀)
├── inventory_cache.json         # 运行时生成的本地库存/估值快照（已在 .gitignore，禁提交）
└── docs/
    ├── CURRENT_STATUS.md         # 当前版本状态快照与待办真机联调项
    ├── V1_5_IMPLEMENTATION_NOTES.md # v1.5 实际落地、与 Gemini 规划差异与验收清单
    ├── GEMINI_HANDOFF_2026-12-03.md # 两个首发问题的根因与原始方案（背景资料）
    └── archive/                  # 历史版本交接记录归档 (日常开发请勿读取)
```

## 4. 六条不可破坏的核心工程契约（Hard Invariants）

任何 Agent 修改代码时，必须确保以下 6 条红线不被破坏（由 `tests/` 下 83 项单测强制守卫）：

1. **自用记忆黑名单铁律（`src/steam_client.py` → `is_item_marked_self_use`，v1.7 反转）**：
   * `excluded_items.json` 采用 `schema_version: 3`（v1.9 起；v2→v3 一次性清理旧自动排除列表），只维护 `user_excluded_hashes`（用户亲手拨为自用的饰品）与 `buy_costs`；
   * **只有** 用户在 UI 上把开关拨为「自用保留」的饰品才算自用；**其余未标记饰品（含新买进的枪皮、刀、手套、箱子、贴纸）必须 100% 默认可售**（`excluded_self_use=False`）。旧版 `resolve_tri_state_exclusion()` 仅保留给旧单测与 `default_unmarked_weapons_to_self_use=True` 的显式选择，**不得**再在库存解析主路径调用它；
   * 后台库存拉取 / BUFF 买单同步只允许调用 `PersistenceManager.save_buy_costs()`，**严禁**调用 `save_user_item_prefs()` 重写自用记忆（否则会再次把程序判断写死成用户选择）。
2. **Steam 15% 复合手续费与分值类型隔离（`src/models.py` → `SteamFeeCalculator`）**：
   * `POST /market/sellitem/` 的 `price` 参数接收的是**卖家税后实收分值（`SellerCents`）**，而 `/market/mylistings` 返回的是**买家支付分值（`BuyerCents`）**；所有买家价转 API 参数必须经过 `SteamFeeCalculator.buyer_yuan_to_seller()`。
3. **零 BUFF 封号风险红线（`src/buff_sync.py`）**：
   * **严禁**使用用户的 BUFF 会话请求 `/api/market/goods` 等公共市场商品查价接口；
   * BUFF 会话仅允许低频请求个人历史买单 `/api/market/buy_order/history`（前 1～3 页，遇 `purchase_ledger.json` 已有订单号立即停止翻页）。跨平台公共行情比价一律走物理隔离的 [SteamDT 开放平台接口](https://doc.steamdt.com/278832830e0) 或 [CSQAQ 数据开放 API](https://docs.csqaq.com/)。
4. **Windows 11 端口隔离与心跳看门狗（`src/apple_server.py`）**：
   * 绑定 `DEFAULT_APPLE_PORT (28473)` 前必须先执行 TCP 探活，防止 Windows `SO_REUSEADDR` 劫持已有僵尸实例端口；
   * `launch_apple_webview_window` 在 `proc.wait()` 返回后必须进入 `wait_for_window_lifecycle()` 看门狗循环，绝不能在 `msedge.exe` 启动器 0.1s 交接退出时误杀本地 HTTP 服务。
5. **主入口 Facade 向后兼容与行数上限（`steam_autolister_gui.py`）**：
   * `steam_autolister_gui.py` 必须保持在 **400 行以内**（由 `tests/test_module_architecture.py` 强制校验），所有新增业务逻辑必须写入 `src/` 对应子模块，并在主入口 re-export 以兼容现有单测。
6. **Steam 密码绝不落盘（`src/apple_server.py` → `/api/auto_login`）**：
   * 向导输入的 Steam 密码与 5 位令牌码只允许在内存中传给 CDP 填表脚本，**严禁**写入 `config.json`、日志或任何持久化文件；
   * `save_config_dict()` 只接受白名单字段，新增配置项时必须显式加入白名单，不得整包 `setattr` 用户提交的 JSON。

**v1.5 补充契约（不替代上述六条）**：

* `min_price_cny` / `min_acceptable_price_cny` 只代表用户心理底价，**不得**再作为挂单价下限；当 `ask1 < 心理底价` 时必须生成 `below_reservation_price=True` 并让 `get_active_batches()` 返回空，绝不能把 0.21 元市场价强行写成 0.50 元挂单。
* 批量上架只有在真实 `POST /market/sellitem/` 返回 `success=true` 后才能写台账；`requires_confirmation=true` 只能写 `pending_confirmation`，**不得**提前写 `listed`，否则用户不确认就会永久漏卖。
* Apple UI 不得再用 `setInterval` 模拟进度；必须调用 `POST /api/batch_sell` 并轮询 `GET /api/batch_sell/status`，前端价格/件数以 `/api/state` 的 `batches`、`batchesMatrix`、`sellableQuantity` 为准。

**v1.5.1 补充契约（不替代上述六条）**：

* 运行时不得再注入演示库存：`AppleDesktopBackend` 默认 `valuations=[]`、`data_source="empty"`；`/api/switch_demo` 与 `switch_to_demo_data()` 已删除。`build_demo_valuations()` 仅允许作为 `--headless-self-test` / 单测夹具使用。
* 自用/出售开关必须落库：前端 toggle 必须 `POST /api/toggle_self_use` 并应用返回的 `state`，不得只改本地 `item.excludedSelfUse`；`stopPropagation()` 后必须自行发请求，不能依赖 document 事件委托。`sellableQuantity=0` 时详情页必须显示拦截原因，不得用 0 当分母显示 `¥0.00 / 0.00 折`。
* `remember_login=False` 时只允许内存保留 Cookie，`PersistenceManager.save_config(..., include_secrets=False)` 必须把 `steam_login_secure` / `session_id` / `buff_session` / `buff_device_id` 写空；开启时保存 `login_session_saved_at`，启动自动恢复。

**v1.6 补充契约（不替代上述六条）**：

* 所有真实库存拉取入口（启动自动同步、手动按钮、向导）必须经过 `src/inventory_sync_flow.py` 的 `InventorySyncCoordinator` 单飞协调器；`/api/fetch_inventory` 默认异步返回，不得在 HTTP 线程同步阻塞。`/api/state` 必须同时提供 `inventorySync.state / inProgress / phaseText / currentIndex / totalGroups / elapsedSec`，`lastSyncMessage` 在 fetching 阶段不得继续显示「尚未加载」。
* `InventoryGroup.asset_ids` 只允许包含当前 `marketable=1`、可立即调用 `sellitem` 的资产；7 天冷却资产必须进入独立的 `cooldown_asset_ids`，`quantity` 为两者总和，`marketableQuantity` 只统计前者。冷却资产必须能被估值并显示 `forecastUnitT1Net / forecastUnitT14Net / forecastCooldownT1Net / forecastCooldownT14Net`，但 `sellableQuantity=0` 且绝不进入批量上架 plan。
* 库存同步盘口请求必须在同步阶段启用快速降级（`fast_mode=True`：最多 1 次重试、429 退避 6s、单请求超时 5.5s），不得让单个 429 把 14 个品种的启动同步拖到几十分钟。

**v1.7 补充契约（不替代上述六条）**：

* **快照优先**：`AppleDesktopBackend.__init__` 必须先挂载 `inventory_cache.json`（`InventorySnapshotCache`）再联网；启动时 `data_source="cache"` 且列表非空，禁止出现空白等待。
* **增量 Diff**：常规同步只允许 1 次 `/inventory` 请求 + 仅对 `newHashNames`（本地无估值的新品种）查价；已卖出资产直接从快照剔除，未变化品种复用缓存（含自动冷却解冻）。强制全量刷新必须走 `incremental=False`，且 6 小时内的 30 天 `history` 必须复用、不重复请求。
* `fetch_real_inventory()` 中每件饰品只允许发起 **1 次** `fetch_history()`：盘口失败降级的 `except` 分支不得再调用一次历史接口。
* `/market/orderbook` 必须带会话级熔断（`_query_action_available` + 10 分钟冷却），熔断后所有品种 0 秒降级到 `fetch_price_overview`；写操作 `sellitem` 维持 1.5~2.2s（只读节流参数见 v1.8 契约）。

**v1.8 补充契约（不替代上述六条）**：

* `QueryPriceHistory`（`/market/actions`）必须有独立的会话级熔断（`_history_channel_open / _trip_history_breaker`）：首个品种探测失败后，后续品种直接走旧版 `/market/pricehistory/`，不得每件都付 5.5s 超时。`fetch_orderbook()` 遇到 HTTP 200 + `success=false` 或结构异常时同样要熔断。
* 批量同步必须逐件实时落盘：每查完 1 款就调用 `InventorySnapshotCache.upsert_valuation()`，中途关窗不得丢失已查价结果；同时只允许改动该 `market_hash_name` 的 `asset_index` 条目，不得整体重写其他品种。
* 节流器必须按域名隔离：仅 `steamcommunity.com` / `steampowered.com` 走 Steam 令牌桶（前 `read_burst_count=8` 次 0.35~0.50s，之后 0.65~0.95s），SteamDT / CSQAQ 等外部接口 0 毫秒直发；写操作永远 1.5~2.2s。所有请求默认 `Connection: keep-alive`。
* 历史曲线一律优先复用 `inventory_cache.json` 中 6 小时内的数据（增量与全量模式相同）；`skip_history_for_excluded_items=True` 时自用饰品只取参考挂单价、不拉 30 天历史。
* 开机自动同步：已有 `steam_login_secure + steam_id` 时须在 ~0.1s 内启动增量 Diff，BUFF Cookie 的 CDP 嗅探放独立后台线程；不得再出现 0.8s + 1.2s 的无条件阻塞。

**v1.9 补充契约（不替代上述六条）**：

* **双 Context 库存合并**：CS2 的 7 天交易保护饰品存放在 `730/16`，不得只拉 `730/2`。`fetch_inventory_groups()` 必须先拉 `context_id` 再拉 `trade_protected_context_id=16`（带 Cookie + inventory Referer），按 `assetid` 去重后合并；`730/16` 请求失败只能降级为空列表，绝不能中断整个库存同步。
* `730/16` 的资产一律 `marketable=False` 并归入 `cooldown_asset_ids` + `trade_protected_asset_ids`，UI 必须显示 `🛡️ 受到交易保护`；勋章/硬币/储物组件等永久非卖品必须过滤，不得因“受保护”而误入冷却行。
* `excluded_items.json` 自用记忆 schema 升至 **3**：一次性清空 v2 残留的旧自动排除列表（保留 `buy_costs`，并把被清项归档到 `legacy_cleared_hashes`）；此后仍只由 `set_item_self_use()` 写入。

## 5. 本地验证与一键打包标准命令

每次修改完成后，本地 Agent 必须按顺序跑通以下 3 条命令方可提交或打包：

```bat
:: 1. 运行全量 83 项单元测试（必须 0 failures, 0 errors）
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe -m unittest discover -s tests -v

:: 2. 运行无头数据与估值自检基线
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe steam_autolister_gui.py --headless-self-test

:: 3. 一键打包 dist\SteamAutoLister.exe
build_exe.bat
```






