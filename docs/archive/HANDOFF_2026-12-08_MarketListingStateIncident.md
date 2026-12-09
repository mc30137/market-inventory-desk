# Steam AutoFlip v2.3 挂单状态事故交接（2026-12-08）

> 用途：交给网页端 Gemini 做根因复核、修复方案决策与代码审查。
> 范围：只包含挂单/待确认/冷却/定价诊断相关源码与脱敏运行证据；不含 Cookie、sessionid、config.json、purchase_ledger 等敏感数据。

## 0. 一句话结论

不是 Steam 吞饰品，也不是饰品被卖掉。程序在 16:52 因 30 分钟 `pending_confirmation` 本地超时，把 27 条新挂单全部改写为 `cancelled`；随后 `QueryMyListings` 返回 0（连续刷新后接口已出现 HTTP 429），前端同时丢失本地台账和实时列表，于是“我挂在市场”显示 0 款 0 件。实际库存侧：27 件中 17 件已回到背包（可售 17 件），另外 10 件不在背包、也不在已售出记录中，大概率仍在 Steam 挂单/待确认托管里，但程序已经无法跟踪它们。

## 1. 事故时间线（Asia/Shanghai）

| 时间 | 事件 |
| --- | --- |
| 16:14:07 | 旧台账 7 条 listing 被同步逻辑标成“远端已下架/撤单” |
| 16:19:20 | 上一份完整库存快照写入 `inventory_cache.json`（25 个品种） |
| 16:21:41–16:22:53 | 批量上架 27 件；Steam `sellitem` 全部返回 `success=true` + `requires_confirmation=true`，台账写 `pending_confirmation` |
| 16:27:52 | 第一次挂单同步；`active_listings_snapshot=0`，但本地台账仍有 27 条 pending |
| 16:47:59–16:49:43 | 全量库存刷新（104.6s）：10 个品种；`removedCount=23`；17 件回到背包 |
| 16:52:24–16:52:54 | `get_blocked_asset_ids()` 触发 30 分钟 pending TTL，27 条全部改成 `cancelled`，备注“待手机确认超时，已释放回可售池” |
| 16:53:47 | `sync_my_active_listings` 成功返回 0 条 active/pending；`myListedTotal=0` |
| 16:56 | 用户截图：我的挂单 0 款 0 件；sellableTotal=17；cooldownTotal=59 |
| 16:57 | 复现脚本只读请求 Steam `QueryMyListings`：HTTP 429（active 与 pendingconfirmation 都 429） |

## 2. 关键证据

### 2.1 27 条新挂单全部被本地取消

`dist/listed_assets.json` 当前共 35 条记录，状态全部为 `cancelled`。其中 27 条的 `listed_at` 在 16:21–16:23，`updated_at` 在 16:52:24–16:52:54，`message` 均为：

```
待手机确认超时，已释放回可售池
```

这不是 Steam 回调，也没有对应 `removelisting` 调用；只是本地 `pending_confirmation` 的 30 分钟 TTL。

### 2.2 27 件的去向拆分

| 品种 | 提交件数 | 提交价（buyer CNY） | 16:49 库存刷新后 |
| --- | ---: | --- | --- |
| 2020 RMR Contenders | 3 | 1.99 / 1.99 / 1.99 | 3 件回到背包，`marketable=1` |
| Anubis Collection Package | 5 | 13.49 / 13.49 / 13.83 / 13.83 / 14.30 | 5 件回到背包，`marketable=1` |
| Austin 2025 Legends Autograph Capsule | 5 | 2.01 / 2.01 / 2.04 / 2.04 / 2.13 | 5 件回到背包，`marketable=1` |
| Dark Maw Inhibitor | 4 | 2.13 / 2.18 / 2.26 / 2.39 | 4 件回到背包，`marketable=1` |
| Antwerp 2022 Contenders Autograph Capsule | 4 | 5.31 / 5.44 / 5.63 / 5.95 | 不在背包，不在已售出 |
| Copenhagen 2024 Legends Autograph Capsule | 6 | 3.57 / 3.57 / 3.65 / 3.65 / 3.77 / 4.00 | 不在背包，不在已售出 |

- 回背包合计 **17 件**：与 `/api/state` 的 `sellableTotal = 17` 完全吻合。
- 缺失合计 **10 件**：既不在最新背包快照，也没有售出记录；按库存与市场语义，最可能仍处于 Steam 的 active/pending 托管。
- 用户明确确认：这些饰品没有卖掉。

### 2.3 当前状态（脱敏）

```json
{
  "sellableTotal": 17,
  "cooldownTotal": 59,
  "myListedTotal": 0,
  "myOverpricedTotal": 0,
  "listingSync": {
    "state": "ready",
    "inProgress": false,
    "usingCachedSnapshot": false,
    "phaseText": "当前没有检测到你挂在 Steam 市场上的在售饰品",
    "updatedAt": 1796720027.64
  },
  "inventorySync": {
    "ok": true,
    "phaseText": "✅ 全量行情已刷新 (104.6s)：10 款 · 新增 0 件 · 已售出/减少 23 件 · 9 件盘口降级"
  },
  "lastDiff": {
    "addedCount": 0,
    "removedCount": 23,
    "reusedHashCount": 10,
    "totalHashCount": 10
  },
  "activeListingsSnapshot": 0
}
```

`removedCount=23` 是库存差集，不是成交量；实际成交 0。UI 把它显示成“已售出/减少 23 件”，会直接误导用户。

### 2.4 之前两张截图暴露的三条口径问题

1. **冷却**：Dark Maw 6 件 = 4 件已提交上架 + 2 件背包内 `marketable=0` 的冷却件；整行蓝标签却只显示“❄️ 冷却中”。缓存解冻时间写 `2026-12-08 02:00`、`remaining=0`，但 16:19 拉库存时 Steam 仍返回 `marketable=0`，该时间不是可靠的真实解冻时刻。
2. **定价偏高**：4 条 Dark Maw 挂单价 `2.13/2.18/2.26/2.39` 正好等于 `batches_t1` 的 T+1 金字塔四档；当前卖一跌到 `1.97`，程序自身 T+1 基准价为 `2.13`（`1.97 × 1.08`）。而“偏高”判定使用 `挂单价 > 当前卖一 + 0.02`，所以连程序自己建议的 2.13 也会被判为“定价偏高”；该批挂单价整体被误报，台账被取消后又回落为 0。
3. **待确认**：27 条全部 `pending_confirmation`，但顶部文案写“在售”，`myListedCount` 把 pending 算进去；用户以为已经挂上，实际部分仍在待确认或已回背包。

## 3. 缺陷清单（按严重度）

### P0-1：`pending_confirmation` 30 分钟 TTL 直接改写终态，且不回查 Steam

- `src/storage.py:1058` `is_blocked(..., pending_ttl_sec=1800.0)`
- `src/storage.py:1070` `get_blocked_asset_ids(...)`
- `src/storage.py:1082-1088`：`now - updated > 1800` 时直接
  `entry["status"] = STATUS_CANCELLED`、`message = "待手机确认超时，已释放回可售池"`，并 `save()`。
- `src/storage.py:1103` `reconcile_active_listings(...)`
- `src/storage.py:1129-1135`：`pending + complete + 超过 pending_expire_sec` -> `cancelled`。
- `src/storage.py:1136-1140`：`failed/cancelled + 远端可见` -> 修复为 `listed`。

问题：
1. TTL 是本地时间，不代表 Steam 端已取消；Steam 待确认生命周期可能超过 30 分钟。
2. 一旦写成 `cancelled`，`_collect_my_listings_by_hash()` 只接受 `listed/pending/on_hold`，该资产从“我的挂单”彻底消失。
3. 取消后资产会重新进入可售池；若 Steam 端其实仍在挂单，下一次 batch 可能出现重复上架/失败/账实不符。
4. `reconcile_active_listings` 用同一个 `complete` 布尔值决定是否批量取消；`complete` 的语义没有区分“真的查全了且为空”与“接口限流/解析失败”。

### P0-2：`QueryMyListings` 返回空/429 被当成“0 件在售”，空结果覆盖挂单缓存

- `src/listing_patrol_mixin.py:585` `fetch_my_active_listings()`
- `src/listing_patrol_mixin.py:698-704`：pendingconfirmation/onhold 分类请求异常被吞，只置 `last_listings_fetch_complete=False` 后 `break`，最终仍返回 `out` 空列表。
- `src/listing_patrol_mixin.py:716-733`：429/超时抛 RuntimeError；调用方需正确区分。
- `src/listing_patrol_mixin.py:303` `_parse_query_action_listings_response()`：真实 2026 `rgListings` 结构若字段漂移，会返回 `[]` 而不是 `None`，调用方无法区分“空”与“解析失败”。
- `src/apple_server.py:1713-1760`：`live_fetched=True` 时无条件
  `self.active_market_listings = list(live_listings)`，即使 `live_listings=[]`；
  `save_active_listings([])` 会把上一份带 listing ID 的缓存覆盖为空；
  `active_aids` 只包含 live 结果，空集交给 `reconcile_active_listings()` 做 complete 对账。
- `src/apple_server.py:1815-1821`：`src_tag = "Steam 实时在售接口"`；空结果时仍显示“当前没有检测到…”，不区分限流/解析失败/真实为空。

问题：
1. 用户连续刷新时，第一次/第二次可能成功，后续 429；每次 429 不应破坏已有 listing ID 和台账。
2. 空结果覆盖 `active_listings_snapshot` 是破坏性的；当前快照已经变成 0。
3. `complete` 的判定依赖 `last_listings_fetch_complete`，但分类请求失败时只是 `False`，并不会阻止 `active_market_listings=[]` 覆盖缓存。
4. `sync_my_active_listings` 的最终 `msg` 用 `item_count/total_listings` 来自本地台账+live，但 `phaseText` 写成“Steam 实时”，来源标注不可信。

### P0-3：`active_aids` 把 pending 当 active 参与对账，pending 状态可能被“提升”为 listed

- `src/apple_server.py:1723-1760`
  - 遍历 `live_listings` 时，pending 先 `mark_pending`，但同一轮又把该 `asset_id` 加入 `active_aids`；
  - `reconcile_active_listings(active_aids, complete=...)` 会把 `pending + aid in active` 直接改成 `listed`。
- 结果：只要 pending 分类能读到，未确认的挂单会被误标成“市场在售中”；只要 active 分类读到，pending 会被“提升”；对账语义不成立。
- 另外 `src/apple_server.py:1734-1741` 的 `mark_pending` 参数 `seller_cents` 使用 `buyer_yuan_to_seller(item.buyer_pays_cny)`，随后若 `seller_receives_cny>0` 覆盖；该路径需要对账测试覆盖。

### P1-1：`listed/pending` 只在 `group.asset_ids` 里统计，已挂出资产无法从背包侧计数

- `src/apple_server.py:795-815` `_item_quantities()`：
  - `listed/pending` 只遍历 `group.asset_ids`；
  - 已挂出/托管资产通常已不在 `group.asset_ids`，所以 `listedQuantity/pendingQuantity` 可能为 0；
  - `quantity = group.quantity` 来自缓存，仍可能包含提交前的资产，造成“背包 + 已挂市场”重复计数。
- `src/apple_server.py:2260-2310`：
  - `sellableQuantity > 0` -> sellable；
  - `elif cooldown_qty > 0` -> `trade_cooldown`；
  - `elif listedQuantity/pendingQuantity > 0` -> ledger blocked；
  - 最后才在 `my_listed_cnt > 0 and sellable==0 and cooldown==0` 时改为 `on_market_sale`。
  - 因为冷却优先于台账，Dark Maw 这类“4 件已提交 + 2 件冷却”的品种会显示“处于 7 天冷却期”，详情页完全看不到 4 件挂单。
- `ui/apple_stocks_ui.html:1745`、`2284`：
  `cooldownOnly = cooldownQty > 0 && !(sellableQuantity > 0)`，没有考虑 `myListedCount/pendingCount`；`:1782`、`:2298` 直接显示“❄️ 冷却中”。

### P1-2：`_collect_my_listings_by_hash` 把 pending 计入“已挂市场/在售”

- `src/apple_server.py:1081-1155`：接受 `listed/pending_confirmation/on_hold` 三种状态；pending 只要 `is_blocked()` 就计入。
- `src/apple_server.py:2301-2304`：`my_listed_total += my_listed_cnt`。
- `ui/apple_stocks_ui.html:1819`：显示“🏷️ 已挂市场 N 件”；
- `ui/apple_stocks_ui.html:2143`：显示“已挂市场 N 件”；
- `ui/apple_stocks_ui.html:2292`：显示“已挂市场 N 件”；
- 但卡片 `:2209` 又能显示“待手机确认”。结果是同一笔 pending 同时被叫“在售”和“待确认”。

### P1-3：`is_overpriced` 使用当前卖一，和 T+1 策略的“高挂摸顶”天然冲突

- `src/apple_server.py:1215`：`is_overpriced = b_cny > ask1 + 0.02`。
- `src/apple_server.py:1221-1225`：`diff_ask > max(0.05, ask1*3%)` -> “⚠️ 定价偏高”。
- `src/pricing.py:332-333`：`t1_b = min(max(p_w1, min(p65_24h*1.02, ask1*1.05)), ask1*1.08)`；`[反弹跳坑]` 策略本身就是高于当前卖一挂。
- 本次 `ask1=1.97`、`t1=2.13`（=1.97×1.08），程序自己建议的 T+1 价必然被判“偏高”；27/27 命中。
- 这是产品口径冲突，不是用户挂错；需要 Gemini 决策“偏高”基准是当前卖一、T+1、还是挂单时基准。

### P2-1：`removedCount` 被文案写成“已售出/减少”，但它是库存差集

- `src/apple_server.py` 各处 diff message（`last_sync_message`）使用“已售出/减少 N 件”。
- 本次 `removedCount=23`，但实际成交 0；减少包含“上架离开背包、确认后退回、远端撤单、售出”等多种状态。
- 用户会误判为卖了 23 件。

### P2-2：冷却解冻时间展示不可信

- `src/steam_client.py` 的 `parse_cooldown_info()` 使用 `market_tradable_restriction` / `cache_expiration` 估算 `cooldown_until`。
- 本次缓存写 `2026-12-08 02:00`、`remaining_days=0`，但 16:19 库存接口仍返回 `marketable=0`；UI 显示“冷却即将结束”，但实际仍不可售。
- `src/steam_client.py:812-820`：`marketable=0` 且解析不到冷却时直接 `continue`，会静默丢资产；需要和“未知冷却”区分。

### P2-3：上架后没有立即刷新库存/挂单，UI 用旧快照混合台账

- `src/apple_server.py:3440-3472`：库存同步完成后才决定是否后台挂单同步；batch 完成后没有显式触发 inventory refresh。
- 16:21 提交后，16:49 才全量刷新；期间 UI 用 16:19 快照，4 件已提交资产仍算在背包里，造成“背包 6 + 已挂 4”的双重计数。
- `src/batch_sell_flow.py:379-381`：`requires_confirmation` -> `mark_pending`，但状态变更后没有同步联动前端刷新。

## 4. 建议的修复方向（供 Gemini 决策，不建议直接照抄）

### 方案 A：最小热修（低风险，先止血）

1. **停止 30 分钟自动终态**
   - `get_blocked_asset_ids()` 不再把 `pending_confirmation` 改 `cancelled`；只返回 blocked 集合。
   - 增加 `last_verified_at` / `verification_source` 字段；TTL 只用于“提示需要复核”，不做状态迁移。
2. **禁止空结果覆盖**
   - `sync_my_active_listings` 在 `live_listings=[]` 且本地存在 pending/listed 时，保留 `active_market_listings` 上一份快照，只更新 `listingSync.state=unknown/rate_limited`，显示“待核对 N 件”，不调用 `reconcile_active_listings` 做删除。
   - 记录 `last_good_snapshot_at` 与 `last_error`。
3. **对账只在 triple-verified 时执行**
   - 条件：active 查询成功 + pending 查询成功 + 返回 `complete=True` + `last_listings_fetch_complete=True`。
   - `active_aids` 只包含 `status=listed/on_hold`，不包含 pending；pending 单独走 `mark_pending`，绝不提升为 listed。
4. **UI 状态拆分**
   - `在售 X · 待确认 Y · 冷却 Z` 分行显示；
   - `cooldownOnly` 只在 `myListedCount==0 && pendingCount==0 && sellable==0` 时成立；
   - `notSellableReason` 先判 `on_market_sale/ledger_blocked`，再判 `trade_cooldown`。
5. **文案修正**
   - `removedCount` -> “库存减少（含上架/退回/售出）”，不再写“已售出”；
   - “在售”只统计 `status=listed`，pending 单独显示。
6. **定价诊断**
   - 保留 `diffVsAsk1` 作为“相对卖一溢价”展示；
   - `定价偏高` 只在 `b_cny > max(t1, ask1) + 阈值` 时提示，或改为“策略溢价/市场已回落”；
   - 对 T+1 金字塔档位显示“阶梯摸高”而非“定价偏高”。

### 方案 B：完整状态机（推荐但要更多测试）

定义 `MarketListingState = unknown | pending_confirmation | listed | on_hold | cancelled | sold`，每个状态带：

- `source`: `steam_live` / `local_submit` / `migration`
- `last_verified_at`
- `listing_id`（可空）
- `asset_id`（可空）
- `buyer_cny` / `seller_cents`
- `confidence`: `verified` / `stale` / `unknown`

状态迁移规则：

1. `local_submit` 只能产生 `pending_confirmation`（或 `submitted_unknown`），不能产生终态。
2. `steam_live` 的 active 列表只能产生 `listed/on_hold`；pending 分类只能产生 `pending_confirmation`。
3. `cancelled/sold` 必须由 `steam_live` 验证或用户显式操作产生；本地 TTL 不得产生。
4. 任意查询失败/429/解析异常 -> `unknown`，保留最后一份带 listing ID 的快照；UI 显示“待核对”，batch 必须跳过 `unknown`。
5. 对账使用“差集”而不是“清空覆盖”：只对本次成功返回的分类做增量更新；未返回的资产保持原状态。
6. 所有 `listing_id` 一旦拿到就持久化，不因一次空查询丢失。

## 5. 必补测试（建议 Gemini 直接写进修复 PR 的验收）

1. `pending_confirmation` 超过 30 分钟 + Steam 查询 429/空 -> 台账不得变 `cancelled`，仍 blocked，UI 显示“待核对”。
2. `pending_confirmation` 在 pending 分类成功返回且 listing_id 可见 -> 只能 `pending_confirmation`，不能 `listed`。
3. `active` 分类成功返回但 `pending` 分类 429 -> `last_listings_fetch_complete=False`，不得执行任何 cancel/reconcile。
4. `active_market_listings=[]` 且本地有 10 条 pending -> 不能用空列表覆盖 `active_listings_snapshot`；必须保留 last-good。
5. `active` 返回 10 条 + 本地台账 27 条 -> UI “在售 10、待核对 17”，而不是 0；`myListedTotal` 不等于 `myListedCount` 的旧口径。
6. 已挂 4 件 + 背包 2 件冷却 -> `cooldownOnly=False`；行状态显示“在售 4 · 冷却 2”，详情页不优先显示“冷却期”。
7. T+1 金字塔 2.13/2.18/2.26/2.39 对 `ask1=1.97` -> 不得全部标记 `isOverpriced`；基准档 2.13 应显示“策略溢价”而非“定价偏高”。
8. `removedCount` 文案不包含“已售出”；成交数只来自 `sold` ledger。
9. 上架完成后立即刷新 inventory -> `group.asset_ids` 不含已提交资产，`quantity` 不双计。
10. 迁移：把 16:52 被误取消的 27 条中，远端仍可见的 10 条恢复为 `listed/pending_confirmation`（取决于真实状态），其余 17 条保持 `cancelled` 或 `returned`。

## 6. 复现/验证命令（按 AGENTS.md）

```bat
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe -m unittest discover -s tests -v
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe steam_autolister_gui.py --headless-self-test
build_exe.bat
```

本次未修改源码，未执行上述命令；当前运行的是 `dist\SteamAutoLister.exe`（v2.3），其 `dist\config.json` 含登录 Cookie，未打包。

## 7. 交给 Gemini 的决策问题

1. `pending_confirmation` 的本地 TTL 是否应该彻底取消？如果保留，是否只作为“提示复核”而不是状态迁移？
2. 当 `active` 成功但 `pending` 分类 429/解析失败时，是否允许任何 `reconcile`？是否应该把整轮对账标记为 incomplete，零删除？
3. `market_listing_state` 是否引入 `unknown` 状态？batch 是否必须硬性跳过 `unknown`？
4. “定价偏高”的基准应该是当前 `ask1`、`T+1`、挂单时 `T+1`，还是“T+1 金字塔上沿”？产品文案怎么改？
5. 上架完成后的库存刷新是同步等待还是后台异步？如何避免 429 和 UI 双计？
6. 对于 16:52 的 27 条误取消，迁移策略是“按 Steam 真实状态逐条恢复”，还是“全部恢复为 unknown 等待复核”？哪种更安全？
7. 是否需要把 `listed_assets.json` 的 `pending_confirmation` 拆成 `submitted` + `remote_verified` 两层，避免本地时间直接决定终态？

## 8. 附件与源码清单

压缩包 `SteamAutoFlip_SourceReview_2026-12-08.zip` 包含：

- `AGENTS.md`、`README.md`、`config.example.json`
- `steam_autolister_gui.py`、`build_exe.py`、`steam_autolister.spec`
- `src/` 下除 `tk_legacy_gui.py` 外的全部模块（含 `apple_server.py`、`storage.py`、`listing_patrol_mixin.py`、`steam_client.py`、`pricing.py`、`batch_sell_flow.py`、`models.py`、`inventory_sync_flow.py`、`buff_sync.py`、`cdp_auto_auth.py`）
- `ui/apple_stocks_ui.html`
- `tests/` 全部单测
- `docs/CURRENT_STATUS.md`、`docs/LOCAL_AGENT_HANDOFF_v2.2.md`
- `review/HANDOFF_2026-12-08_MarketListingStateIncident.md`
- `review/evidence_2026-12-08.json`
- `review/state_snapshot_2026-12-08.json`

排除：`config.json`、Cookie/session、`inventory_cache.json`、`listed_assets.json` 原始文件、`purchase_ledger.json`、`excluded_items.json`、`dist/`、`build/`、`__pycache__/`。运行证据已脱敏为汇总数据。

## 9. 补充实查：3 个同源 P0（2026-12-08 交接后补）

### P0-4：`currencyid=2023` 被当成非人民币，真实挂单被静默丢弃

- 位置：`src/listing_patrol_mixin.py:386-403`，下游 `src/apple_server.py:1097-1099`。
- 代码只认 `cur_int == 23`；Steam `QueryMyListings` 可能返回 `currencyid=2023`（`2000 + ECurrencyCode`，CNY 仍为 23）。一旦返回 2023，`is_cny=False` → `buyer_cents=0` → `buyer_cny=0`；`_collect_my_listings_by_hash()` 的 `if buyer_cny <= 0: continue` 会丢弃全部真实人民币挂单。
- 这是“刷新几次后我的挂单直接消失”的**独立于 429 的第二条路径**：即使接口成功返回，只要币种编码是 2023，前端仍显示 0 款 0 件。

### P0-5：`reconcile_listed_assets()` 仍会把 pending 混入 active 并默认 `complete=True`

- 位置：`src/apple_server.py:1009-1016`，HTTP 入口在 `:4087`。
- `active` 集合直接取 `fetch_my_active_listings()` 的全部 asset_id（未区分 pending/onhold），且调用 `reconcile_active_listings(active)` 时没有传 `complete=last_listings_fetch_complete`，默认 `True`。
- 任意一次残缺/次分类失败的拉取，都可能把本地台账批量改成 `cancelled`；与 `sync_my_active_listings()` 的空结果覆盖问题同源。

### P0-6：`fetch_my_active_listings()` 完整性标志与分类熔断失效

- 位置：`src/listing_patrol_mixin.py:630-715`。
- `include_secondary_categories=False` 时未查 `pendingconfirmation`/`onhold`，但 `last_listings_fetch_complete` 仍保持 `True`。
- 次分类某页解析返回 `(None, False)` 时，`for item in c_items:` 会对 `None` 迭代并抛 `TypeError`，被外层 `except` 误判为“旧接口”，回退到已废弃的 `/market/mylistings/render/`。
- `pendingconfirmation` 触发 429 时只 `break` 内层 `while`，外层 `for cat` 仍会继续请求 `onhold`，重复撞限流。
- 结果：`complete` 的语义不可信，后续对账无法区分“真实为空”“没查全”“解析失败”，空结果会继续覆盖挂单缓存。
