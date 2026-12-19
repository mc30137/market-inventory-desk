# 库存、限流与历史缓存

[项目规则](../../AGENTS.md) · [任务与回归索引](../../PROJECT_INDEX.md)

## 第 9 条　双 Context（730/2 + 730/16）与 Dota 2（570/2）隔离

`src/steam_client.py`

- CS2 必须合并 `730/2` 与 `730/16`（交易保护），`730/16` 资产归入 `cooldown_asset_ids` + `trade_protected_asset_ids`，绝不进入可售 `asset_ids`；`730/16` 瞬时失败或 401 时必须保留缓存中的冷却资产，严禁清空。
- Dota 2 资产必须透传 `appid=570` 至查价、上架与改价。
- 快照启动时仅恢复明确校验为人民币的报价和历史。无币种证明时保留资产与用户设置，等待重新查价。快照中冷却或交易保护标记优先于可售标记，缺少有效普通库存 Context 的资产不得进入上架预览。
- 库存快照用 `(app_id, market_hash_name)` 隔离估值、盘口和历史，资产索引也区分游戏。旧版纯名称快照只恢复带明确且受支持的 `app_id` 的估值；无法识别游戏时按缺失处理，不猜成 CS2、不借用另一游戏的报价。新版格式只影响可重建的本地缓存，回退旧应用时可重新同步库存；台账和用户设置无需迁移。

## 第 10 条　单飞协调器、三级独立熔断与分域节流

`src/inventory_sync_flow.py`, `src/steam_client.py`, `src/apple_server.py`

 - 所有真实库存拉取必须经 `InventorySyncCoordinator` 异步单飞；启动优先挂载 `inventory_cache.json`（`SCHEMA_VERSION=2`），冷启动仅同步查 Tier-1（立即可售新品），纯冷却/自用交后台 Tier-2 补价；挂单同步在后台线程异步执行，不阻塞库存 READY。
 - 三条独立会话级熔断：`orderbook` / `QueryPriceHistory` / `QueryMyListings`（冷却 600s，`fast_mode=True` 快速降级，**绝不回退已 404 的 `/market/mylistings/render/`**）。当 `QueryMyListings` 返回 HTTP 429 或处于冷却期时，自动回退至 `/market/activelistings` SSR 页面（`valve-ssr-data` 中 `bGetAllData=true` 的 `active` / `pendingconfirmation` / `onhold` 三分类）并设独立 SSR 429 熔断；仅当两通道均熔断时跳过请求。SSR 校验登录态与同账号后复用 `QueryMyListings` 解析口径，超过首屏 50 件时标记不完整并零删除。
 - 节流按域名隔离：仅 `steamcommunity.com` / `steampowered.com` 走令牌桶，写操作固定 1.5~2.2s，外部比价 API 0ms 直发。

### Steam 社区线路与挂单错误分类

- 无显式代理的新配置默认 UU 优先。仅对 `steamcommunity.com` 无请求体的 HTTPS GET，在发出 HTTP 请求前发生连接重置、超时或域名解析失败且系统代理可用时，允许暂用系统代理 300 秒。证书校验异常、HTTP 响应、写请求和其他域名不触发切换；但当先前安全的 GET 已证明直连失败且后续 GET 尚未恢复直连前，写请求直接复用该系统代理首跳（零直连重试、零重放）。仅直连模式禁用回退。
- 手动与后台同步合并重复请求。挂单通道仅在 HTTP 429 时限流，手动刷新和单独切换线路不解除有效冷却。网络错误与超时显示原始原因并保留快照，禁止当作实时成功。挂单只读请求遇到本地 `FileNotFoundError` 可额外尝试一次。
- 回归见 `test_v25_startup_and_429_optimization.py`、`test_v27_listing_state_safety.py` 与 `test_v29_incremental_price_refresh_and_429_guard.py`。

## 第 11 条　30 天历史时间戳解耦与 UTC 统一

`src/models.py`, `src/storage.py`, `src/apple_server.py`

 - `history_fetched_at` 与 `cached_at` 严格分离：仅 `fetch_history()` 真实返回 `len >= 2` 时更新；失败/空/单点/熔断**绝不续命**；`market_cache_ttl_sec=12h` + 末点滞后超限则过期（默认按缓存点数区分，至少 24 点允许 24h，少于 24 点允许 168h） + 手动全量刷新 `1h` 防连点。
 - 内部时间统一 UTC naive；落盘经 `decimate_history_for_cache()` 分层抽稀（上限 400 点）；前端图表经 `_build_ui_daily_history()` 聚合为 30 天本地自然日日线（严禁切片 `m.history[-31:]`）。

### v3.4 盘口与历史证据

- 买一价格或数量缺失时显示未知，不再由卖一反推。只有同次订单簿首档买单可提供深度。汇总价与首档冲突、只给汇总价、旧缓存恢复均不得假设数量。买单量不落盘，旧版未标来源的买一不复用。
- `history_status` 区分 `unavailable`（未取得有效响应）、`no_trades`（接口成功且明确返回空记录）、`sparse`（稀疏）和 `sufficient`（充分）。失败、空响应和单点均不续期，可保留原曲线；不得因回退曲线而提升本次证据等级。
- 单项查价和整批快照写回时，同一游戏、同名物品的较新历史曲线与采集时间必须一起保留。回归见 `test_v18_speed_optimizations.py`。
- 充分样本要求最近 7 天内至少 3 个有成交的滚动日、日均至少 5 件、最近成交不超过 `history_stale_tail_sec`（默认 24h）。稀疏曲线允许缓存复用的时间与定价置信度分开判断。看盘示意曲线仅在显示时生成并标注，不能参与定价、上架和缓存。
