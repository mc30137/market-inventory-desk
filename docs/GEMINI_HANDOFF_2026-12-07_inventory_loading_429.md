# GEMINI HANDOFF — 库存加载慢（297s）根因分析与修复方案决策

> **日期**：2026-12-07
> **代码基线**：`v2.3` 工作区（最后一次提交 `39736c5` = v2.2，当前 12 个文件未提交，见文末「代码基线说明」）
> **环境**：Windows 11 / `dist\SteamAutoLister.exe`（PyInstaller 打包，2026-12-04 17:50 构建）/ Python 3.8.2
> **网络**：系统代理 `127.0.0.1:7897`（Clash），`config.json` 的 `proxy_url` 为空，`urllib` 走 Windows 系统代理
> **结论一句话**：**库存本身不慢（23/23 全部命中缓存、0 次网络查价），慢的是库存加载完之后「同步我在市场的挂单」，Steam 对该接口返回 429，而该调用没有 fast_mode / 熔断，默认 4 次重试 × 32/64/90s 退避，白等约 190 秒；同时进度回调不更新，UI 停在「正在分析第 23/23 款」。**

---

## 一、实测现象

对运行中的进程直接读 `GET http://127.0.0.1:28473/api/state`：

| 指标 | 实测值 |
| :--- | :--- |
| `inventorySync.state` | `fetching_market`（持续约 5 分钟） |
| `phaseText` | `正在分析第 23/23 款：Tec-9 | 蓝爆 (久经沙场)` |
| `currentIndex / totalGroups` | `23 / 23`（从 21:50 到 21:53 一直不变） |
| `elapsedSec` | 99.6s → 190.3s → 254s → 最终 **297.6s** |
| `lastDiff` | `addedCount=0, removedCount=0, unfrozenCount=0, reusedHashCount=23, totalHashCount=23` |
| 最终 `lastSyncMessage` | `✅ 库存已同步 (297.6s)：新增 0 件 · 已售出/减少 0 件 · 复用缓存 23 款` |

`inventory_cache.json` 中 23 个品种全部 `currency_verified=True`、`currency=23`，即 `fetch_targets` 为空、`fetched_groups=0`：**定价循环一次 Steam 请求都没发**，却在「23/23」上停了近 5 分钟。

## 二、线程栈证据（py-spy dump，卡死当时）

```
Thread 20028 (idle): "SteamAutoFlipInventorySync"
    request_text (src\steam_client.py:281)
        url: "https://steamcommunity.com/market/actions?q=QueryMyListings&qp=%5B0%2C50%2C..."
        retries: 4
        timeout_sec: 20
        attempt: 4
        e: <HTTPError ...>
        base_backoff: 32
        wait_s: 90
    request_json (src\steam_client.py:292)
    fetch_my_active_listings (src\listing_patrol_mixin.py:508)
        start: 0, count: 100, max_pages: 20
        out: []
    sync_my_active_listings (src\apple_server.py:1361)
        fetch_market_metrics: False
    fetch_real_inventory (src\apple_server.py:2888)
        fetched_groups: 0
        total: 23, index: 23
        real_vals: [...23 个缓存 Valuation...]
```

栈停在 `src/steam_client.py:281` 的 `time.sleep(wait_s)`，`attempt=4/4`，`wait_s=90`：**第 4 次重试前的 90 秒退避**。

## 三、根因链路（4 步）

### 1. 定价循环瞬间走完，不是卡在最后一件饰品

`src/apple_server.py:2704-2713`：

```python
if incremental:
    fetch_targets = set(new_hashes) | stale_currency_hashes
```

23 款全部在 `snapshot_cache.valuations` 中且 `currency_verified=True`，`new_hashes` 与 `stale_currency_hashes` 均为空 → `fetch_targets` 为空 → `2749` 行 `if g.market_hash_name not in fetch_targets and cached_entry:` 全部命中缓存分支，`fetched_groups` 保持 0。

`progress_cb` 在循环体最前面（`2724-2733`）无条件上报，所以进度会一路刷到 `23/23` 然后**再也不更新**——这就是 UI 看起来卡在最后一件饰品的假象。

### 2. 循环之后无条件同步挂单（每次启动必触发）

`src/apple_server.py:2886-2890`：

```python
if diff.get("removedCount") or not incremental or not self.active_market_listings:
    try:
        self.sync_my_active_listings(fetch_market_metrics=not incremental)
    except Exception:
        pass
```

`self.active_market_listings` 只存在内存、启动时恒为空 → **每次冷启动都会进入这个分支**。

### 3. 该请求走默认重试策略（没有 fast_mode）

`src/listing_patrol_mixin.py:506-510` 首次探测：

```python
first_url = self._query_my_listings_url(cursor, page_size, "active")
first_data = self.request_json(
    first_url, extra_headers=query_headers
)          # ← 未传 max_retries_override / timeout_override / backoff_429_override
```

`src/steam_client.py:263-289` 的默认值来自 `models.AppConfig`：

| 参数 | 默认值 | 实际后果 |
| :--- | :--- | :--- |
| `max_retries` | 4 | 最多 4 次 |
| `backoff_429_sec` | 32.0 | `wait_s = min(90, 32 × attempt)` = **32s / 64s / 90s** |
| `read_timeout_sec` | 5.5 | **这里没生效**，因为未传 override，实际用 `timeout_sec = 20.0` |

纯等待 = 32 + 64 + 90 = **186 秒**，加上 4 次请求耗时与其余流程 ≈ **297.6 秒**，与实测完全吻合。

### 4. 失败后不留任何状态 → 下一次启动原样重来

`sync_my_active_listings()`（`apple_server.py:1361-1382`）里 429 不属于 `401/403/过期/login` 分支，走 `else`：`live_listings = []`、`live_error = err_txt`，`active_market_listings` 仍为空 → 下次启动 `2886` 的条件继续成立 → **固定 5 分钟罚时，永久复现**。

## 四、429 的服务端确认（排除网络/代理整站故障）

同一时间、同一 Cookie、同一代理下逐个探测：

| 请求 | 结果 |
| :--- | :--- |
| `GET /market/actions?q=QueryMyListings&qp=[0,50,{"bGetAllData":true,"category":"active"}]` | **429 Too Many Requests**（响应 1.37s，无 `Retry-After` 头） |
| 同上，去掉 `bGetAllData` / 换 `search` 参数 / 换 `Origin+Referer+x-valve-request-type` 全套请求头 | 依旧 **429** |
| `GET /market/priceoverview/?appid=730&currency=23&market_hash_name=Tec-9...` | **200** |
| `GET /market/mylistings/render/?query=&start=0&count=10` | **404**（v2.3 已记录该旧接口下线） |

结论：**代理出口未整站被封，Steam 只对 `QueryMyListings` 这个重查询接口返回 429**；换参数、补请求头都不能绕过，属于账号/IP 维度的临时限流。`priceoverview` 正常说明 Cookie 与网络链路可用。

## 五、影响面

1. **每次冷启动 +5 分钟**：`active_market_listings` 不落盘，失败后仍为空，条件 `2886` 永远成立。
2. **阻塞 READY**：`fetch_real_inventory` 不返回，`InventorySyncCoordinator` 的 `inProgress` 一直是 `true`，UI 无法进入 ready。
3. **进度误导**：`phaseText` 停在「正在分析第 23/23 款」，用户会误判为库存拉取/最后一件饰品卡死。
4. **手动入口同病**：`POST /api/sync_my_listings`（「🏷️ 查我在售挂单」按钮）走同一条 `fetch_my_active_listings`，同样会静默等待 ~3 分钟以上。
5. **数据正确性风险**：挂单长期拉不到时，`my_listing_valuations` 为空，已 100% 挂在市场、背包 0 件的饰品不会并入列表，`myListedTotal` 显示 0（本次实测 `myListedTotal: 6` 是上一轮内存残留）。

## 六、候选修复方案（请 Gemini 决策）

### 方案 A（最小改动，止血）— 推荐先做

给 `fetch_my_active_listings` 的首次探测加 `fast_mode` 并引入**会话级熔断**（复用 `fetch_history` / `fetch_orderbook` 已有的 `_history_channel_open` / `_trip_history_breaker` 同款模式）：

```python
# listing_patrol_mixin.py
first_data = self.request_json(
    first_url,
    extra_headers=query_headers,
    max_retries_override=1,       # 只打 1 次
    timeout_override=5.5,         # 用 read_timeout_sec
    backoff_429_override=6.0,     # 429 也只等 6s
)
```

再加 `_listings_breaker_until`：429 后 10 分钟内直接返回缓存/空列表并带 `listingRateLimited=True` 状态，不再发请求。

- 收益：最坏耗时从 297s → **≤ 8s**。
- 风险：`myListedTotal` 在熔断窗口内不可信，需要 UI 明示。
- 工作量：约 30 行 + 2 个单测。

### 方案 B（结构性解耦，治本）— 建议与 A 同批

`fetch_real_inventory` 不再等挂单：价格循环结束就先 `READY`，挂单同步丢到独立后台线程（新增 `listing_sync` 子状态，`/api/state` 增加 `listingSync.state/phaseText/lastError`），UI 显示「正在核对在售挂单…」而不是复用「23/23」。

- 收益：库存就绪时间与挂单接口彻底解耦，429 不再拖住主流程。
- 风险：`sellableTotal` / 批量上架在挂单未核对完时可能与实际有偏差，需要确认业务上是否允许。
- 工作量：约 80~120 行（含前端状态条）。

### 方案 C（缓存兜底，可选）

把 `fetch_my_active_listings` 的结果按 `(steam_id, listings)` 落盘（TTL 10 分钟），启动先读缓存渲染，后台再刷新。可复用 `listed_assets.json` 的 `ListedAssetLedger`。

- 收益：即便 Steam 长时间 429，挂单区也有上一次的真实数据。
- 风险：多一份缓存一致性问题，需要版本号/账号隔离。
- 工作量：约 60 行。

**我的建议**：A 必做（止血 + 熔断），B 紧随（进度与就绪解耦），C 看是否接受多一层缓存。三者互不冲突。

## 七、验收标准（建议写进单测）

1. **缓存全命中的冷启动**：`addedCount=0` 时，从 `start()` 到 `state=ready` **≤ 15s**（当前 297.6s）。
2. **429 场景**：mock 返回 429 时，`fetch_my_active_listings` 最多发起 **2 次**请求（1 次正式 + 1 次熔断前探测），总耗时 **≤ 10s**，且不抛异常。
3. **熔断生效**：连续两次同步，第二次在 10 分钟窗口内**零请求** `QueryMyListings`。
4. **就绪不被阻塞**（若采纳 B）：`/api/state` 在挂单仍 `fetching` 时即返回 `inventorySync.state=ready`，并有独立的 `listingSync` 状态。
5. **进度不再谎报**：`phaseText` 不允许在挂单阶段继续显示「正在分析第 N/N 款」。
6. 全量单测零失败（`AGENTS.md` 基线为 83 项，v2.2 文档记录为 102 项，请以 `python -m unittest discover -s tests` 实际数量为准），`--headless-self-test` 通过，`build_exe.bat` 可出包。

## 八、需要 Gemini 明确回答的 4 个问题

1. 熔断粒度：按**端点**（只封 `QueryMyListings`）还是按**整个 Steam 市场读接口**？冷却 10 分钟是否合理？
2. 429 时是否接受「挂单区显示上一次缓存 + ⚠️ 限流中」，还是必须显示空并提示手动重试？
3. 挂单未核对完成时，`sellableTotal` 与批量上架计划是否允许放行？（涉及「背包 0 件但全挂市场」的物品会不会被判成可卖）
4. 是否把 `sync_my_active_listings` 从 `fetch_real_inventory` 里彻底移出，改由启动器/心跳单独调度？

## 九、复现步骤（本地）

```powershell
# 1. 启动（缓存已存在且 23 款全部 currency_verified=True）
dist\SteamAutoLister.exe

# 2. 轮询状态
Invoke-RestMethod http://127.0.0.1:28473/api/state | % { $_.data.inventorySync }

# 3. 观察 elapsedSec 持续增长、currentIndex 恒为 23/23、state 长期 fetching_market
# 4. 抓栈
py-spy dump --pid <SteamAutoLister 实际子进程 PID>
```

## 十、代码基线说明（重要）

- 最后一次提交：`39736c5 feat: Steam AutoFlip v2.2 我挂市场饰品与7天冷却防丢`
- 当前工作区有 **12 个文件未提交**（v2.3 内容），另有 2 个未跟踪测试：
  `tests/test_v23_listings_and_session_refresh.py`、`tests/test_v24_dota2_support.py`
- 本压缩包内是**当前工作区源码**（含 v2.3 未提交改动），不是 `HEAD`。
- 压缩包**已排除**：`config.json`（含 `steamLoginSecure` / `session_id` / `buff_session`）、`inventory_cache.json`、`purchase_ledger.json`、`listed_assets.json`、`excluded_items.json`、`dist/`、`build/`、`.git/`、`__pycache__/`。即包内没有任何账号凭据与运行数据。

## 十一、关键代码索引

| 位置 | 说明 |
| :--- | :--- |
| `src/apple_server.py:2704-2713` | `fetch_targets` 计算（增量只查新哈希 / 币种异常） |
| `src/apple_server.py:2721-2733` | 进度回调位置（循环内，循环后无上报） |
| `src/apple_server.py:2748-2769` | 缓存命中直出，失败 fall-through 重新查价 |
| `src/apple_server.py:2886-2890` | **无条件触发挂单同步（本次事故入口）** |
| `src/apple_server.py:1348-1410` | `sync_my_active_listings` 与 429 落入 `else` 分支 |
| `src/listing_patrol_mixin.py:474-481` | `QueryMyListings` URL 构造 |
| `src/listing_patrol_mixin.py:484-608` | `fetch_my_active_listings`（首探无 fast_mode，404 兜底） |
| `src/steam_client.py:263-289` | 默认重试/429 退避实现（`wait_s = min(90, base*attempt)`） |
| `src/steam_client.py:166-177` | `_build_opener`：`proxy_url` 为空时走系统代理 |
| `src/models.py:120-138` | `read_timeout_sec=5.5` / `read_max_retries=1` / `backoff_429_sec=32` / `max_retries=4` |
| `src/inventory_sync_flow.py:81-97` | `phaseText` 生成逻辑（只有 fetching_market 一种文案） |
