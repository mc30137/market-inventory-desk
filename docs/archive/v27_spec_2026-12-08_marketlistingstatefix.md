# Steam AutoFlip v2.7 挂单状态机与对账修复规格书（2026-12-08）

> **目标读者**：本地开发 Agent（Codex / Antigravity）
> **基线**：`SteamAutoFlip_SourceReview_2026-12-08.zip` + `HANDOFF_2026-12-08_MarketListingStateIncident.md`
> **策略选型**：**方案 A+（最小高危止血 + 轻量 `unverified` 锁态 + 额外发现的 3 处 P0 补洞）**。不重构整套存储层，向后兼容现有 `listed_assets.json` 与单元测试。

---

## 1. 根因复核与额外发现（代码实查补充）

交接报告的核心结论成立（非吞饰品、非成交；本地 30 分钟 TTL 误取消 + 空结果覆盖缓存）。源码实查后补充 **3 个交接报告未覆盖的同源 P0 漏洞**，必须在本次一并修复：

1. **【新 P0-4】`currencyid = 2023` 被误判为非人民币并静默清零**
   - 位置：`src/listing_patrol_mixin.py:386-403` + `src/apple_server.py:1098`
   - 现象：`is_cny = cur_int == 23`。Steam 市场 `currencyid` 实际常返回 `2023`（`2000 + ECurrencyCode`）。返回 `2023` 时 `is_cny=False` -> `buyer_cny=0.0` -> `apple_server.py:1098` 的 `if buyer_cny <= 0: continue` 会直接把所有真实人民币挂单静默丢弃。
   - 伴生缺陷：`inner.get("cTotalListings") > 0` 但 `out` 为空时，未报错也未置 `last_listings_fetch_complete = False`。

2. **【新 P0-5】`reconcile_listed_assets()` 存在与 `sync_my_active_listings` 相同的误杀漏洞**
   - 位置：`src/apple_server.py:1009-1016`（HTTP 入口 `:4087`）
   - 现象：将 `pending_confirmation` 直接塞入 `active`，且调用 `reconcile_active_listings(active)` 时未传 `complete=last_listings_fetch_complete`（默认 `complete=True`），任意残缺拉取都会把台账误改成 `cancelled`。

3. **【新 P0-6】`fetch_my_active_listings()` 三个状态/熔断边界缺陷**
   - 位置：`src/listing_patrol_mixin.py:664-715`
   - `include_secondary_categories=False` 时，`last_listings_fetch_complete` 仍为 `True`（未查 `pendingconfirmation` 却宣称查全）。
   - `pendingconfirmation` 触发 429 后，`break` 只跳出内层 `while`，外层 `for cat in ("pendingconfirmation", "onhold")` 仍会继续请求 `onhold` 撞 429。
   - 分页或次分类解析返回 `(None, False)` 时，`for item in c_items:` 抛 `TypeError`，被外层 `except` 捕获后错误设置 `use_legacy = True` 并回退到已废弃的 `/market/mylistings/render/`。

4. **【根因补充】只读轮询接口触发写盘终态**
   - 位置：`src/apple_server.py:2206`
   - 前端每几秒轮询 `/api/state`，`get_state_payload()` 每次调用 `listed_ledger.get_blocked_asset_ids()`，直接触发 30 分钟 TTL 改写终态并写盘。

---

## 2. 七项架构决策定稿

| # | 决策问题 | 最终拍板 |
| --- | --- | --- |
| 1 | `pending_confirmation` 本地 TTL | **彻底取消自动改 `cancelled`**。保留 1800s 仅作 UI 过期提醒（“待确认已超 30 分钟，请在手机 Steam 确认或刷新核对”）。`get_blocked_asset_ids()` 改为纯只读，禁止写盘与改状态。 |
| 2 | `active` 成功但 `pending`/`onhold` 失败或未查 | **严禁任何删除/取消对账**。仅当 `active` + `pendingconfirmation` + `onhold` 全部请求成功、无解析异常且 `bMore=False` 时，`last_listings_fetch_complete` 才允许为 `True`。`complete=False` 时只做增量写入，零删除。 |
| 3 | 是否引入 `unverified`（待核对）状态 | **引入 `STATUS_UNVERIFIED = "unverified"`**（UI 显示“待核对”）。`batch_sell_flow` 硬性跳过 `listed`、`pending_confirmation`、`on_hold`、`unverified` 四类状态（宁可少挂，绝不双挂）。 |
| 4 | “定价偏高”基准与大白话文案 | **以 `ref_anchor = max(t1_buyer_cny, ask1)` 为基准**，不再拿 `ask1 + 0.02` 一刀切。落在 `ask1` 到 `ref_anchor * 1.05`（或当前 T+1 金字塔范围内）判为 **策略溢价（`strategy_premium`，不计入 `myOverpricedCount`）**；仅超过 `ref_anchor * 1.05` 且高于 `ask1` 超过 `max(0.05, ask1 * 0.05)` 才判 **明显偏高（`high`，计入 `myOverpricedCount`）**。 |
| 5 | 上架后库存刷新与防双计 | **本地即时扣减 + 延迟 3–5 秒后台异步增量刷新**。不在批量上架结束时同步阻塞拉库存（防 429 与 UI 卡顿）；在 `_item_quantities()` 和前端展示中，将同一 `asset_id` 从可售/背包可用计数中剔除，避免“背包 + 已挂”双计。 |
| 6 | 16:52 误取消的 27 条数据迁移 | **按最新库存快照精准分流**：命中 `message == "待手机确认超时，已释放回可售池"` 的记录中，**在最新背包快照且 `marketable=1` 的（17 件）保持 `cancelled`**；**不在背包快照中的（10 件）自动迁移为 `unverified`**，锁住不重挂，待下次完整 `QueryMyListings` 自动定性为 `listed` 或 `pending_confirmation`。 |
| 7 | `listed_assets.json` 结构调整 | **不拆两层表，向后兼容追加字段**：每条记录新增 `listing_id: str`（拿到后持久化、不被空值覆盖）、`source: str`（`"local_submit"` / `"steam_live"` / `"migration"`）、`last_verified_at: float`。 |

---

## 3. 分模块修改清单（精确到文件与函数）

### 3.1 `src/storage.py` — 台账状态机止血与精准迁移

1. **新增状态与字段**（`ListedAssetLedger`）：
   - 新增常量 `STATUS_UNVERIFIED = "unverified"`，加入 `STATUSES`（同时兼容 `STATUS_ON_HOLD = "on_hold"`）。
   - `_normalise_entry()` 与 `_write()` 支持并保留字段：`listing_id`（已有非空值时不被空字符串覆盖）、`source`、`last_verified_at`。
2. **只读化 `is_blocked()` 与 `get_blocked_asset_ids()`**（`:1058-1091`）：
   - **删除** `:1084-1090` 所有把 `pending_confirmation` 改为 `cancelled` 并 `self.save()` 的代码。
   - `BLOCKED_STATUSES = (STATUS_LISTED, STATUS_PENDING_CONFIRMATION, STATUS_ON_HOLD, STATUS_UNVERIFIED)`。
   - `is_blocked(asset_id)` 和 `get_blocked_asset_ids()` 无条件拦截上述 4 种状态，不再因 `pending_ttl_sec` 放行或改写终态（保留 `pending_ttl_sec` 参数签名以兼容旧测试，但仅提供独立只读方法 `is_pending_stale(asset_id, pending_ttl_sec=1800.0) -> bool` 给 UI 展示提醒）。
3. **拆分 `reconcile_active_listings()` 的三集合入参**（`:1103-1163`）：
   - 签名向后兼容扩展：
     ```python
     def reconcile_active_listings(
         self,
         active_asset_ids: set,
         pending_expire_sec: float = 1800.0,
         complete: bool = True,
         pending_asset_ids: Optional[set] = None,
         on_hold_asset_ids: Optional[set] = None,
         inventory_asset_ids: Optional[set] = None,
     ) -> Dict[str, int]:
     ```
   - 规则：
     - `aid in active_asset_ids` -> `STATUS_LISTED`（`source="steam_live"`, `last_verified_at=now`）。
     - `aid in on_hold_asset_ids` -> `STATUS_ON_HOLD`（`source="steam_live"`, `last_verified_at=now`）。
     - `aid in pending_asset_ids` -> `STATUS_PENDING_CONFIRMATION`（**严禁**提升为 `listed`）。
     - 仅当 `complete=True` 时，对于不在 `active | on_hold | pending` 里的本地 `listed` / `on_hold` / `unverified` / 超时 `pending_confirmation`：
       - 若 `inventory_asset_ids` 已提供且 `aid in inventory_asset_ids` -> 改为 `STATUS_CANCELLED`（备注“已退回背包，可重新上架”）。
       - 若 `aid` 不在任何远端挂单且 `complete=True`（且经过空结果防呆保护）-> 改为 `STATUS_CANCELLED`（备注“远端已下架/撤单”）。
     - `complete=False` 时：**零删除、零取消**，只更新本轮实际查到的记录。
4. **一次性事故修复迁移方法 `migrate_false_timeout_cancellations(inventory_asset_ids: set)`**：
   - 扫描 `self.listed`：凡 `status == STATUS_CANCELLED` 且 `message == "待手机确认超时，已释放回可售池"`：
     - 若 `aid not in inventory_asset_ids` -> 恢复为 `STATUS_UNVERIFIED`，`source = "migration"`，`message = "上次确认超时但不在背包中，等待 Steam 挂单接口核对"`。
     - 若 `aid in inventory_asset_ids` -> 保持 `STATUS_CANCELLED`，`message = "已确认回到背包，可重新上架"`。

---

### 3.2 `src/listing_patrol_mixin.py` — 修复币种解析、解析异常与次分类熔断

1. **修复 `currencyid = 2023` 解析**（`:386-403`）：
   - 标准化货币码：
     ```python
     norm_cur = cur_int - 2000 if 2000 < cur_int < 3000 else cur_int
     is_cny = norm_cur == 23
     ```
2. **增加解析漂移防呆**（`:340-455`）：
   - 检查 `raw_rows = inner.get("rgListings") or []` 与 `total_reported = int(inner.get("cTotalListings") or 0)`。
   - 若 `len(raw_rows) > 0` 且解析出有效 `listing_id` 的数量为 0，或 `total_reported > 0` 且首页 `len(raw_rows) == 0` 且无 `app_id` 过滤解释 -> 标记 `self.last_listings_fetch_complete = False` 并记录 `self.last_listings_error = "QueryMyListings 返回结构或币种异常，已跳过对账"`。
3. **修复 `fetch_my_active_listings()` 完整性与熔断**（`:630-734`）：
   - 每次调用记录 `self.last_listings_categories_ok = {"active": False, "pendingconfirmation": False, "onhold": False}`。
   - 若 `not include_secondary_categories` -> 明确置 `self.last_listings_fetch_complete = False`（未查全次分类不能宣称 complete）。
   - 分页或次分类中，若 `_parse_query_action_listings_response` 返回 `(None, _)` -> 置 `self.last_listings_fetch_complete = False` 并 `break`，**绝不**让 `for item in None:` 抛 `TypeError` 落入 `use_legacy = True`。
   - 次分类循环中一旦触发 429 / 熔断 -> 立即 `return out`（跳出外层 `for cat`），不再继续请求下一个分类 `onhold`。

---

### 3.3 `src/apple_server.py` — 禁止空结果覆盖、分离集合对账、修正口径

1. **`sync_my_active_listings()` 禁止破坏性空覆盖**（`:1713-1760`）：
   - 读取 `fetch_complete = bool(getattr(self.client, "last_listings_fetch_complete", False))`。
   - 计算当前本地非终态记录数 `local_open_cnt`（`listed` / `pending_confirmation` / `on_hold` / `unverified`）。
   - **空结果保护**：当 `len(live_listings) == 0` 且 (`not fetch_complete` 或 `rate_limited` 或 `live_error`) 时：
     - **严禁**覆盖 `self.active_market_listings` 和 `self.snapshot_cache.save_active_listings([])`。
     - 保留上一份 `active_listings_snapshot`，`listingSync` 置为 `state="partial_or_unverified"`、`usingCachedSnapshot=True`，大白话提示：“部分挂单接口限流或未拉全，已保留上次缓存，待核对 N 件”。
   - **三集合分离对账**：
     - 遍历 `live_listings` 时分别收集 `active_aids`（仅 `status == "listed"`）、`on_hold_aids`（`status == "on_hold"`）、`pending_aids`（`status == "pending_confirmation"`）。
     - 绝不把 `pending_aids` 放进 `active_aids`。
     - 同时把 `item.listing_id` 持久化写入 `listed_ledger`。
     - 调用 `reconcile_active_listings(active_aids, pending_asset_ids=pending_aids, on_hold_asset_ids=on_hold_aids, inventory_asset_ids=current_inv_aids, complete=fetch_complete)`。
2. **同步修复 `reconcile_listed_assets()`**（`:1009-1016`）：
   - 改为复用 `sync_my_active_listings()` 或同样分离 `active_aids` / `pending_aids` / `on_hold_aids` 并严格传递 `complete=last_listings_fetch_complete`。
3. **修复 `_collect_my_listings_by_hash()` 与 `_item_quantities()`**（`:795-815`、`:1081-1155`）：
   - `_collect_my_listings_by_hash()` 接纳 `listed`、`pending_confirmation`、`on_hold`、`unverified` 四种状态，但输出拆分为明确计数：
     - `myActiveListedCount`（仅 `listed` + `on_hold`）
     - `myPendingCount`（仅 `pending_confirmation`）
     - `myUnverifiedCount`（仅 `unverified`）
     - `myListedCount`（保留兼容字段，为三者之和或按前端需要展示，顶部总览拆开显示“在售 X · 待确认 Y · 待核对 Z”）。
   - `_item_quantities()` 不再只遍历 `group.asset_ids` 统计 `listed/pending`；同时统计台账中该 `market_hash_name` 下的 `listed/pending/unverified`，并避免把已在台账锁定的 `asset_id` 与背包可用数重复相加。
4. **修复 `notSellableReason` 优先级**（`:2261-2310`）：
   - 将“有市场在售 / 待确认 / 待核对”的判断提到 `cooldown_qty > 0` 之前（或组合展示），解决 Dark Maw “4 件已提交 + 2 件冷却”被整行判成“7 天冷却期”且详情页看不到挂单的问题。
5. **修复定价诊断逻辑 `_build_my_listing_summary()`**（`:1206-1250`）：
   - 引入 `anchor = max(t1, ask1)`，仅对 `status in ("listed", "on_hold")` 统计 `isOverpriced`（`pending_confirmation` / `unverified` 不计入偏高改价建议，也不显示一键撤回改价按钮）：
     - `b_cny <= ask1 + 0.02` -> `optimal` / `low`（大白话：“贴近卖一，排在最前排好出”）。
     - `ask1 + 0.02 < b_cny <= round(anchor * 1.05, 2)` -> `strategy_premium`（`isOverpriced = False`，大白话：“按策略阶梯高挂，比卖一高 +¥X，等波峰消化”）。
     - `b_cny > round(anchor * 1.05, 2)` 且 `diff_ask > max(0.05, round(ask1 * 0.05, 2))` -> `high`（`isOverpriced = True`，大白话：“比当前卖一和建议价都高，市场可能已回落，想快出可一键改挂卖一”）。
6. **修正 `_diff_message()` 文案**（`:3044-3056`）：
   - 把 `已售出/减少 N 件` 改为 `背包减少 N 件（含上架/退回/售出）`，绝不把库存差集说成“已售出”。
7. **修正冷却时间兜底文案 `_cooldown_remaining_text()`**（`:1026-1041`）：
   - 当 `days <= 0` 但 Steam 仍返回 `marketable=0` 时，显示 `冷却时间已到但 Steam 尚未解冻（以 Steam 背包实际可售为准）`，不再误导为“冷却即将结束”。

---

### 3.4 `src/batch_sell_flow.py` & `ui/apple_stocks_ui.html` — 上架联动与前端拆分

1. **`src/batch_sell_flow.py`**：
   - 上架批次结束后，如果本批有 `success=True` 的记录，回调通知 `AppleServer`：立刻触发 `_rebuild_my_listing_valuations_from_sources(fetch_market_metrics=False)`，并安排一个 **延迟 4 秒的后台异步增量库存刷新**（防抖合并，且 429 保护期内跳过）。
2. **`ui/apple_stocks_ui.html`**：
   - `cooldownOnly` 判定（`:1745`、`:2284`）改为：
     ```js
     const cooldownOnly = cooldownQty > 0
       && !(Number(item.sellableQuantity) > 0)
       && !(myListedCnt > 0)
       && !(Number(item.myPendingCount) > 0)
       && !(Number(item.myUnverifiedCount) > 0);
     ```
   - 顶部统计栏、列表行标签、详情页标题拆分为大白话分项展示：
     - 市场在售：`🏷️ 在售 X 件`
     - 待手机确认：`📱 待确认 Y 件`
     - 待核对：`⚠️ 待核对 Z 件`
     - 冷却：`❄️ 冷却 W 件`
   - 挂单档位卡片（`:2209`）：对 `strategy_premium` 使用温和蓝/橙色样式（非红框告警）；对 `pending_confirmation` / `unverified` 隐藏“一键改挂卖一”按钮，提示用户先在手机 Steam 确认或等待接口恢复核对。

---

## 4. 必补自动化验收测试（新增 `tests/test_v27_listing_state_safety.py`）

1. `test_pending_over_30min_never_auto_cancels_and_stays_blocked`：超过 1800s 调用 `get_blocked_asset_ids()` 10 次，状态仍为 `pending_confirmation`，不写盘改 `cancelled`，batch 仍跳过。
2. `test_pending_from_query_never_promoted_to_listed`：`pendingconfirmation` 返回的 `asset_id` 经 `sync_my_active_listings` 后只能是 `pending_confirmation`，绝不变成 `listed`。
3. `test_partial_429_on_pending_sets_incomplete_and_zero_deletes`：`active` 返回空、`pendingconfirmation` 触发 429 -> `onhold` 不再发起请求、`last_listings_fetch_complete=False`、本地台账零删除、`active_listings_snapshot` 保留上一份。
4. `test_currencyid_2023_parsed_as_cny`：`QueryMyListings` 返回 `"currencyid": 2023` 时正常解析人民币价格，不被清零丢弃。
5. `test_reconcile_listed_assets_respects_incomplete_flag`：直接调用 `reconcile_listed_assets()` 时同样不把 `pending` 混入 `active`，且 `complete=False` 时零删除。
6. `test_mixed_listed_and_cooldown_not_cooldown_only`：4 件已提交 + 2 件冷却时，`notSellableReason` 不是 `trade_cooldown`，前端 `cooldownOnly` 为 `false`。
7. `test_t1_pyramid_not_marked_overpriced`：Dark Maw `ask1=1.97`、`t1=2.13`，挂单 `2.13/2.18` 判为 `strategy_premium`（`isOverpriced=False`）；仅明显高于 `max(t1, ask1) * 1.05` 才标 `isOverpriced=True`。
8. `test_diff_message_no_sold_wording`：`_diff_message` 不再包含“已售出”。
9. `test_migration_splits_17_returned_vs_10_missing`：模拟 27 条误超时取消记录 + 17 件在背包快照 -> 17 条保持 `cancelled`，10 条恢复为 `unverified` 且被 batch 硬性拦截。

---

## 5. 验证命令（修复完成后必跑）

```bat
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe -m unittest discover -s tests -v
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe steam_autolister_gui.py --headless-self-test
build_exe.bat
```
