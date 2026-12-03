# Steam AutoFlip 当前工程状态快照 (v1.9 TradeProtectedInventory)

- **更新时间**：2026-12-03
- **当前版本**：v1.9 TradeProtectedInventory（合并 `730/2` 常规库存 + `730/16` 受到交易保护库存，83 项单元测试全绿）
- **打包产物**：`dist\SteamAutoLister.exe`（v1.9，9,072,217 bytes / 8.65 MB，2026-12-03 23:28 构建；SHA256 `8a4b284f5ac11f238482a2b9603e101523266eae79b19dd52971b9f1b123ae2b`；`--headless-self-test` 退出码 0）

## 1. 已完成里程碑

- [x] **模块化拆分**：`src/models.py`、`src/pricing.py`、`src/storage.py`、`src/steam_client.py`、`src/batch_sell_flow.py`、`src/buff_sync.py`、`src/listing_patrol_mixin.py`、`src/apple_server.py`、`src/tk_legacy_gui.py`，主入口 `steam_autolister_gui.py` 维持 320 行的轻量门面。
- [x] **Apple Cupertino 极简 UI 与三步傻瓜式向导**：单项 `steamLoginSecure` 智能粘贴自动配齐 `SteamID` 与 `sessionid`、加速器端口一键预设及开放平台直达领 Key。
- [x] **Windows 11 窗口生命周期与端口隔离**：修复 Edge 后台驻留进程导致 `proc.wait()` 秒退自杀及 `SO_REUSEADDR` 僵尸端口劫持问题，关闭窗口后 2～14 秒内自动清理进程。
- [x] **高清多尺寸图标**：`assets/app_icon.ico` 与 `/favicon.ico` 路由已就绪。
- [x] **v1.4 零手动 Cookie 全自动登录**：
  - `src/cdp_auto_auth.py`：纯 Python 3.8 标准库 RFC 6455 WebSocket 客户端，调用 `Network.getAllCookies` 读取 `HttpOnly` 的 `steamLoginSecure`，自动填表并串联 BUFF Steam OpenID 授权；
  - `steam_autolister_gui.py`：Edge `--app` 启动时绑定 `28474` 调试端口与独立 profile，端口被占时优先复用存活的 Edge CDP，而不是盲选随机端口；
  - `src/apple_server.py`：`/api/auto_login` 全流程编排、开机 0.8s 后自动拉取（CDP 最多重试 8s）、状态实时回传前端横幅；
  - 密码仅在内存用于当次填表，绝不写入 `config.json`。
- [x] **v1.5 真实批量上架（2026-12-03）**：
  - 新增 `src/batch_sell_flow.py`：`POST /api/batch_sell` + `GET /api/batch_sell/status` + `/api/batch_sell/abort`，真实逐件调用 `SteamClient.sell_item_structured()`；
  - `src/storage.py`：`ListedAssetLedger` 升级为 `pending_confirmation / listed / failed / cancelled` 四态，兼容旧 `listed_assets.json`，支持 30 分钟待确认超时释放与 `/market/mylistings` 对账；
  - `ui/apple_stocks_ui.html`：删除 350ms 假进度条，改为真实队列轮询、逐件结果、手机确认提示与中止按钮；
  - `/api/state` 新增 `sellableQuantity / pendingQuantity / listedQuantity / belowReservation / batchesMatrix`，前端不再用库存总数重算可售数。
- [x] **v1.5 低价物品定价拦截（2026-12-03）**：
  - `src/pricing.py` 删除 `hard_floor = max(min_price_cny=0.50, ...)` 强制抬价；
  - `min_price_cny / min_acceptable_price_cny` 改为纯心理底价：`ask1 < 底价` 时生成 `below_reservation_price=True`，`get_active_batches()` 返回空，UI 显示「市场可成交价 ¥0.21 低于设定底价 ¥0.50，已跳过上架」；
  - 新增 `SellResult`、`sell_item_structured()`，保留 `requires_confirmation / needs_mobile_confirmation / needs_email_confirmation / http_status / session_expired`。
- [x] **v1.5.1 验收热修（2026-12-03）**：
  - **0 元显示根因**：真实库存 14 件武器皮全部被 Q1 三态白名单默认判为 `excluded_self_use=True`；用户在界面把 G18 切成「参与出售」时，前端 `change` 事件 `stopPropagation()` 阻止了注入桥接层的 `/api/toggle_self_use` 调用，后端仍是 excluded，`sellableQuantity=0`、`batches=[]`，详情页用 0 做分母显示 `¥0.00 / 0.00 折`；「参与出售 (1)」只是本地 UI 状态，重开页面即丢失。
  - **修复**：前端 toggle 直接 `POST /api/toggle_self_use` 并应用返回的权威 `state`；后端 toggle 路由返回完整 state；1.5s 轮询签名纳入 excluded / pending / listed / sellableTotal；`sellableQuantity<=0` 时详情页显示「暂无可售数量（台账/锁仓）」而不是 0 元。
  - **演示模式移除**：`AppleDesktopBackend` 启动为空库存，删除 `build_demo_valuations` 运行时调用、`/api/switch_demo` 与 `switch_to_demo_data()`；前端删除 6 款硬编码 demo 数据，空状态引导连接真实账号；标题更新为 v1.5 Real-only。
  - **登录状态持久化**：`AppConfig` 新增 `remember_login=True`、`login_session_saved_at`；`PersistenceManager.save_config(include_secrets=False)` 支持关闭记住登录时磁盘不落 Cookie；新增 `POST /api/save_login_session`、`POST /api/clear_login_session`；设置页新增「记住登录状态」勾选、保存/清除按钮与保存时间/SteamID 状态；Steam 库存 401/403 时先尝试 Edge CDP 静默刷新一次，避免频繁手输密码。
- [x] **v1.6 库存加载与冷却预估（2026-12-03）**：
  - 新增 `src/inventory_sync_flow.py`：启动自动同步、手动「拉取真实库存」、向导拉取统一走 `InventorySyncCoordinator` 单飞状态机；`/api/fetch_inventory` 默认异步，`/api/state` 暴露 `inventorySync`（state / inProgress / phaseText / currentIndex / totalGroups / elapsedSec）。
  - `fetch_real_inventory()` 支持 `progress_cb` 与 `cancel_event`，每完成一个品种即发布部分 `valuations`；UI 空状态/KPI/详情页在同步期间显示「正在加载真实库存…」、阶段进度与耗时，拉取按钮禁用，失败/429 显示明确错误与重试。
  - `fetch_inventory_groups()` 不再丢弃 `marketable=0` 的 7 天冷却饰品：进入 `InventoryGroup.cooldown_asset_ids`，保留 `asset_ids` 仅用于可立即出售资产；`quantity = marketable + cooldown`，`marketableQuantity` 只统计可售。
  - `ItemValuation.get_forecast_summary()` 提供 T+1/T+14 单件与冷却合计税后到手；`/api/state` 新增 `cooldownQuantity / cooldownUntil / cooldownRemainingDays / tradeLocked / forecastUnitT1Net / forecastUnitT14Net / forecastCooldownT1Net / forecastCooldownT14Net`。
  - Apple UI 列表/详情新增「❄️ 冷却中」与 T+1/T+14 预估卡片；顶部 KPI 单独显示冷却中预估，不计入「当前可售」；批量上架 plan 只包含 `asset_ids`，冷却资产永不推送。
  - 同步阶段盘口请求启用 `fast_mode=True`（2 次重试 / 8s 429 退避 / 12s 超时），价格概览降级同样走快速模式（1 次 / 5s / 8s），避免单个 429 把 14 个品种的启动同步拖到几十分钟。
  - 永久不可售过滤：服役勋章 / 徽章 / 硬币 / 储物组件 / 默认音乐盒即使带 `market_tradable_restriction=7` 也不进入冷却行；真实账号 18 个 asset 最终解析为 14 个 marketable 品种、0 个冷却误报。
  - 启动顺序安全：`sync_buff_orders()` 在首次库存拉取前运行时不再用空估值列表覆盖 `excluded_items.json`；`save_user_item_prefs([])` 直接返回，避免三态白名单被清空后全部饰品回落到 Q1 默认自用。
- [x] **v1.7 秒级增量同步 + 自用记忆反转 + 查价提速（2026-12-03）**：
  - **增量快照引擎**：`src/storage.py` 新增 `InventorySnapshotCache`（`inventory_cache.json`，已在 `.gitignore`）；启动 `__init__` 先挂载上次快照（`dataSource="cache"`，0 次网络请求），随后 1 次 `/inventory` 与 `asset_index` 做 `assetid` 差集：已卖出直接剔除、未变化复用缓存、冷却到期自动解冻、仅新增品种查价。
  - `fetch_real_inventory(incremental=True)` 默认只对 `newHashNames` 请求盘口；`incremental=False` 为「全量刷新行情」，6 小时内复用 30 天 `history`。
  - `/api/fetch_inventory` 支持 `mode="incremental"|"full"`；UI 顶部与状态条区分「⚡ 增量同步库存」与「🔄 全量刷新行情」，状态条展示 `✅ 库存已同步：新增 X 件 · 已售出/减少 Y 件 · 复用缓存 Z 款`。
  - **自用记忆 schema v2**：`excluded_items.json` 只记录 `user_excluded_hashes`；旧版被程序批量写入的 `excluded` 列表在读取时自动丢弃（保留 `buy_costs`），未标记枪皮全部恢复「参与出售」。只有 `POST /api/toggle_self_use` 会调用 `set_item_self_use()`；后台库存同步/BUFF 仅调用 `save_buy_costs()`，绝不覆盖自用记忆。
  - **查价提速**：`/market/orderbook` 增加会话级熔断（探测失败后 10 分钟内 0 秒降级 `priceoverview`）；只读请求超时 5.5s / 1 次重试、节流 0.85~1.25s，写操作维持 1.5~2.2s；修复盘口降级分支重复调用 `fetch_history()` 的 Bug（单件最多 1 次历史请求）。
  - 自用/冷却饰品在列表与详情页显示浅灰「参考买家价 / 参考折数」，不再出现 `¥0.00 / 0.00 折`。
  - 新增 `tests/test_incremental_sync_and_self_use.py` 7 项单测（自用记忆、v1→v2 迁移、快照秒开、零请求卖出 diff、仅新购查价、冷却解冻、orderbook 熔断）。
- [x] **v1.8 TurboSync 极速加载（2026-12-03）**：
  - **历史接口熔断**：`QueryPriceHistory` 新增 `_history_channel_open / _trip_history_breaker`，首个品种探测失败后后续品种 0 秒直切旧版 `/market/pricehistory/`；`fetch_orderbook()` 在 HTTP 200 + `success=false` 或结构异常时也触发熔断。
  - **历史缓存复用修正**：增量模式重新查价时同样优先复用 `inventory_cache.json` 中 6 小时内的 30 天曲线（原实现增量模式恒为 `[]`）；`skip_history_for_excluded_items=True` 时自用饰品跳过历史拉取，只取参考挂单价。
  - **逐件实时落盘**：新增 `InventorySnapshotCache.upsert_valuation()`，每查完 1 款立即写入 `inventory_cache.json`，中途关窗下次从剩余饰品继续。
  - **自适应突发节流**：仅 Steam 域名走令牌桶（前 8 次只读 0.35~0.50s，之后 0.65~0.95s），SteamDT/CSQAQ 外部接口 0 毫秒直发；写操作 `sellitem` 仍 1.5~2.2s；请求默认 `Connection: keep-alive`。
  - **开机零阻塞**：已有 Cookie 时 0.1s 内启动增量 Diff，BUFF Cookie 的 CDP 嗅探移至独立后台线程，删除原 0.8s + 1.2s 无条件睡眠。
  - 新增 `tests/test_v18_speed_optimizations.py` 6 项专项提速回归（历史熔断、历史复用、自用跳过历史、逐件落盘、节流窗口/外部直发、开机零阻塞）。
- [x] **v1.9 受到交易保护库存补抓（2026-12-03）**：
  - 根因：CS2 把 7 天交易保护（`🛡️ 受到交易保护`）的饰品单独存放在 `contextid=16`，v1.0~v1.8 只请求 `730/2`，因此整批受保护胶囊/武器箱不可见。
  - `AppConfig.trade_protected_context_id=16`；`SteamClient` 新增 `_fetch_context_assets()`，先拉 `730/2` 再拉 `730/16`（携带 Cookie 与 inventory Referer），按 `assetid` 去重合并；`730/16` 失败仅降级为空，不阻断同步。
  - `InventoryGroup` 新增 `trade_protected_asset_ids`：来自 `730/16` 的资产强制 `marketable=False`，归入 `cooldown_asset_ids`，并可在详情/列表显示 `🛡️ 受到交易保护`；永久非卖品（勋章/硬币/储物组件/默认音乐盒）统一由 `is_permanent_non_marketable()` 过滤。
  - 快照缓存同步持久化 `trade_protected_assets`，重启后盾牌标记与冷却预估保持一致。
  - `excluded_items.json` schema 升至 **3**：一次性清空 v2 残留的旧自动排除列表并归档到 `legacy_cleared_hashes`，保留 `buy_costs`。
  - 新增 `tests/test_v19_trade_protected_inventory.py`（双 Context 合并 + v3 迁移）。
- [x] **Steam 2026 新版市场接口适配（2026-12-03）**：
  - `Market_LoadOrderSpread` 已从新版市场页移除，改用 `GET /market/orderbook?q=Load&qp=[730,"<hash>"]`
    与 `GET /market/actions?q=QueryPriceHistory`（`x-valve-request-type: queryAction`）；
  - 新增 `priceoverview` 真实最低价降级、历史离群成交过滤（`ask1 × 20` 上限）；
  - 估算成本改为展示字段 `effective_cost_cny`，不再写回 `excluded_items.json`。

## 2. 下一阶段待办事项

0. **v1.9 双 Context 库存真机验收（最高优先）**：
   - 打开 `dist\SteamAutoLister.exe`，确认 `730/16` 里带黄色盾牌的 `2024年哥本哈根锦标赛竞争组印花胶囊` 与武器箱全部出现，列表标签为 `❄️ 冷却中` + `🛡️ 受保护`，详情显示 T+1 / T+14 预估到手。
   - 确认 `excluded_items.json` 升级为 `schema_version: 3`，旧的 13 件自动排除记录被清空（`legacy_cleared_hashes` 留档），所有未手动勾选的饰品恢复「参与出售」。
   - 若 `730/16` 请求被 Steam 拒绝（403/404），同步不应中断：只应少这一批受保护资产，日志无阻塞重试。
   - 关闭再打开：盾牌标记与冷却预估值应保持不变（快照缓存已持久化 `trade_protected_assets`）。
1. **v1.7 / v1.8 真机验收**：
   - 首次启动后确认 `excluded_items.json` 自动升级为 `schema_version: 3`，旧自动排除列表被清空、饰品全部恢复「参与出售」；手动勾选 1~2 款为自用后重启，确认只有它们被记住。
   - 关闭再打开 `SteamAutoLister.exe`：应在 0.1s 内显示上次库存，约 0.8~1s 后状态条出现「✅ 库存已同步」，不再等待数分钟，也不再有无条件 2s 启动等待。
   - 卖出 1 件 / 从 BUFF 买入 1 件后点击「⚡ 增量同步库存」：前者只减数量不查价，后者只查新增品种。
   - 观察首次全量加载：第 1 款饰品探测失败后，其后品种应立即跳过 `QueryPriceHistory` 与 `orderbook`（日志无重复超时），14 款总耗时预期 12~18s。
   - 中途关窗验证：加载到一半关闭窗口，重开应只补查剩余品种（`inventory_cache.json` 已逐件落盘）。

2. **v1.6 冷却饰品真机验收（需有 7 天冷却样本）**：
   - 本机真实账号当前 18 个 asset 中 14 个可售、4 个为永久不可售（服役勋章 / 徽章 / 老兵硬币 / 默认音乐盒），没有真实 7 天冷却样本；
   - 需用当天新买入饰品的账号确认：UI 出现「❄️ 冷却中」、T+1/T+14 预估，且批量上架 plan 不包含该资产；同时确认 `cache_expiration` 在实际返回中是否为有效的解冻时间。
3. **真实账号批量上架端到端联调（需本人操作）**：
   - 双击 `dist\SteamAutoLister.exe` → 拉取真实库存 → 点击「一键批量上架」；
   - 确认后端日志出现真实 `POST /market/sellitem/`，手机 Steam App「确认」页出现待确认挂单；
   - 确认 `listed_assets.json` 中状态为 `pending_confirmation`，手机确认后通过 `/api/reconcile_listings` 或重新拉取库存对账为 `listed`。
4. **真实低价物品验证**：
   - 找一件市场最低价 ¥0.21 的枪皮，确认 UI 不再显示 ¥0.50 可卖，而是「低于底价，已跳过」；
   - 若愿意按 ¥0.21 出售，把 `min_acceptable_price_cny` 调到 0.20~0.21 后重新拉取，确认 T1 价格不高于 ask1、税后约 ¥0.19。
5. **在售巡检 UI 日志抽屉接线（目标模块：`src/apple_server.py` + `ui/apple_stocks_ui.html`）**：
   - 将 `ListingPatrolMixin.cancel_stale_or_pumped()` 绑定到后端 `/api/run_patrol` 路由，并在顶部「防卖飞巡检」按钮点击时展示最近巡检撤单日志。
6. **`src/apple_server.py` 体量治理**：已 2062 行（交接文档上限 850），若继续加功能应先拆出 `auto_login_flow` / `inventory_sync_flow` 子模块（后者已拆出）。





