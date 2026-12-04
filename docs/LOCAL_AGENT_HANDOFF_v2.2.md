# Steam AutoFlip v2.2 本地 Agent 交接与规范文档 (`LOCAL_AGENT_HANDOFF_v2.2.md`)

> **版本**：`v2.2`（2026-12-04）  
> **适用目标**：本地 Windows 11 开发环境 `D:\Agent Workspace\Steam AutoFlip` 自动化开发 Agent / 维护者  
> **核心目标**：
> 1. 新增 **「查我挂到市场上的饰品，并显示我挂上去的价格」** 全链路功能（支持已 100% 挂出不在背包内的饰品、走势图叠加粗红线对比当前卖一与算法 T+1/T+14、偏高诊断卡片、一键撤单或改挂当前卖一价）。
> 2. 彻底修复 **「7天冷却 / 交易保护饰品（`contextid=16`）查不了 / 刷新后消失 / 点击详情报错」** 三大根因，并新增独立 **「❄️ 7天冷却」** 与 **「🏷️ 我挂在市场」** 筛选标签。

---

## 一、 问题根因复盘（为什么 v2.1 查不了 7 天 CD 饰品 & 为什么看不到已挂市场的饰品）

### 1. 为什么改完后查不了 7 天 CD 饰品（3 个叠加根因）
- **根因 A（`src/steam_client.py` 中 `contextid=16` 遇到 429 零重试直接丢弃）**：
  - CS2 处于 7 天交易保护/冷却期的饰品存放在独立上下文 [Steam `contextid=16` 交易保护库存接口](https://www.reddit.com/r/SteamBot/comments/1ta63qz/help_endpoint_for_fetching_trade_hold_inventory/)（详见 [Dr. McKay `node-steamcommunity` Context 16 讨论](https://dev.doctormckay.com/topic/5934-new_assetid-from-getexchangedetails-is-undefined/)）。
  - 在 v2.1 的 `_fetch_context_assets(16, strict=False)` 中，`max_retries_override=1` 导致 `request_text` 内部的 `for attempt in range(1, 2):` 只执行 1 次循环。当刚拉完 `contextid=2` 紧接着请求 `/inventory/{steam_id}/730/16` 触发 [SteamMarketHelper 记录的 Steam IP 级 429 限流](https://github.com/federicogiorgi/SteamMarketHelper) 时，`if e.code == 429: time.sleep(wait_s); continue` 直接跳出循环并抛出 `RuntimeError("超过最大重试次数")`，随后被 `strict=False` 静默捕获并返回空列表 `[], {}`。
- **根因 B（`src/apple_server.py` 增量同步在 `contextid=16` 失败时用空列表覆盖了缓存）**：
  - 当 `_fetch_context_assets(16, strict=False)` 因瞬时 429 返回空列表时，`fetch_real_inventory()` 直接把 `self.valuations` 和 `inventory_cache.json` 重写为仅含 `contextid=2` 的物品，导致原本缓存好的 78 件 7 天冷却饰品被清空。
- **根因 C（`src/apple_server.py` 的 `inspect_market_item` 解包返回值数量错误）**：
  - v2.1 新增的 `inspect_market_item` 写了 `ask1, bid1, tiers = self.client.fetch_orderbook(h, fast_mode=True)` 和 `p_low, p_med, _ = self.client.fetch_price_overview(h, fast_mode=True)`，但 `SteamClient.fetch_orderbook` 实际返回 2 元组 `(tiers, bid1)`，`fetch_price_overview` 实际返回单个 `float`。任何点击饰品触发 `/api/market_inspect` 的操作都会抛出 `ValueError: not enough values to unpack`。

### 2. 为什么需要「查我挂到市场上的饰品 + 显示我挂上去的价格」
- 当用户用本软件或手动把饰品上架到 Steam 社区市场后，一旦通过 [Steam 手机令牌市场确认](https://help.steampowered.com/zh-cn/faqs/view/2E6E-A02C-5581-8904)，该饰品就会从背包 `/inventory/{steam_id}/730/2` 移入市场在售列表 `/market/mylistings/render/?query=&start=0&count=100&norender=1`。如果某款箱子或胶囊全部上架，背包里数量变为 `0`，旧版列表里就完全看不到它了。
- 此外，旧版 `src/listing_patrol_mixin.py` 只在 `data["listings"]` 是 `list` 时才解析，而 Steam `/market/mylistings/render/?norender=1` 真实返回的 `data["listings"]` 和 `data["listings_to_confirm"]` 是以 `listingid` 为键的 **`dict`**，物品的 `market_hash_name` 与中文名存放在顶层 `data["assets"]["730"]["2"][assetid]` 中，且 `converted_price` 是税后卖家实收（分），必须加上 `converted_fee`（手续费，分）才是**挂在市场上买家看到的价格**（参考 [Steam Economy Enhancer (SEE) 挂单解析源码](https://github.com/Nuklon/Steam-Economy-Enhancer) 与 [Haoose SEE Gist](https://gist.github.com/Haoose/023b8949b3c1f96e01e3062dcdf4e89e)）。

---

## 二、 v2.2 架构与代码改动清单

| 文件路径 | 改动类型 | 核心改动说明 |
| :--- | :--- | :--- |
| `src/listing_patrol_mixin.py` | 核心升级 | 1. `ActiveListing` 新增 `market_name_cn`、`seller_receives_cny`、`status`（`"listed"` 在售 / `"pending_confirmation"` 待手机确认）、`item_type`、`is_commodity`。<br>2. 新增 `_extract_assets_lookup(data)` 从顶层 `assets["730"][contextid][assetid]` 提取中英文名与分类。<br>3. 升级 `_iter_listing_payloads(data)` 与 `fetch_my_active_listings()`，同时兼容 `dict` / `list` 格式的 `listings` 与 `listings_to_confirm`，按 `(converted_price + converted_fee) / 100.0` 还原买家挂单价，并在 `norender=1` 未返回结构化字典时回退至 `_parse_mylistings_html(results_html)`。 |
| `src/steam_client.py` | 稳定性修复 | 1. `SteamClient` 新增 `self.last_protected_context_error: str = ""`。<br>2. `_fetch_context_assets(context_id, strict=False)` 将 `max_retries_override` 设为 `2`、`backoff_429_override=3.0`、`timeout_override=10.0`，并补齐 `X-Requested-With: XMLHttpRequest` 与库存页 `Referer`（遵循 [Dr. McKay Steam 社区请求头规范](https://dev.doctormckay.com/topic/3882-how-do-i-sell-an-item-via-httprequestpost/)）。 |
| `src/apple_server.py` | 接口与状态 | 1. 修复 `inspect_market_item()` 中 `fetch_orderbook` 与 `fetch_price_overview` 的解包 Bug。<br>2. `fetch_real_inventory()` 在 `last_protected_context_error` 非空时自动保留 `snapshot_cache` 中的 7 天冷却饰品（`cooldown_asset_ids` / `trade_protected_asset_ids`），防止 429 导致冷却饰品丢失。<br>3. 新增 `sync_my_active_listings()`、`reprice_or_cancel_my_listings()`、`_rebuild_my_listing_valuations_from_sources()`，以及路由 `POST /api/sync_my_listings` 和 `POST /api/reprice_my_listing`。<br>4. 已 100% 挂在市场、背包为 0 件的饰品通过 `self.my_listing_valuations`（`isMyListedOnly: True`）自动并入前端列表，并附带 `myListedCount`、`myListedPrices`、`myAvgListedBuyerCny`、`myOverpricedCount`、`myListingTiers`。 |
| `ui/apple_stocks_ui.html` | UI 与图表 | 1. 左侧筛选栏新增 **「❄️ 7天冷却」**（`#filterCooldown`）与 **「🏷️ 我挂在市场」**（`#filterMyListed`）标签，状态栏新增 **「🏷️ 查我在售挂单」**（`#btnSyncMyListingsQuick`）按钮。<br>2. 走势图 `drawAppleStocksChart` 新增 `#D70015` 粗红实线绘制 `我挂(N件) ¥X.XX`（支持最多 3 个不同挂单价阶梯同屏显示），与 `卖一`、`T+1卖价`、`T+14卖价` 直接对比（算法逻辑参考 [AetherSwap 盘口墙与跳空定价架构](https://github.com/VexedWilosn/AetherSwap) 及 [CSDN 盘口深度算法解析](https://blog.csdn.net/gitblog_00411/article/details/162039309)）。<br>3. 图表下方新增 **「🏷️ 我挂在市场上的价格明细与偏高诊断」** 卡片（`#myActiveListingsCard`），展示每个挂单价位与当前卖一价的差额（`+¥X.XX / +P.P%`）、偏高诊断结论，以及 **「⚡ 改挂卖一」** 和 **「❌ 撤回回库存」** 按钮。 |
| `tests/test_v22_my_active_listings_and_cooldown_protection.py` | 单元测试 | 新增 4 项针对 v2.2 真实 `mylistings` 字典解析、100% 挂单无背包残留饰品合成、一键撤单改价 API、`contextid=16` 429 缓存保底与 UI 控件的单元测试；全套 **102 项单元测试 100% 通过**。 |

---

## 三、 本地 Agent 部署与打包指令

1. **解压覆盖源码**：
   将 `SteamAutoFlip_v2.2_MyMarketListings.zip` 解压并覆盖至本地工作区 `D:\Agent Workspace\Steam AutoFlip`（压缩包已排除所有 `.json` 本地运行时缓存与账号配置，不会覆盖你的 `user_Preferences.json` 和 `inventory_cache.json`）。
2. **运行全量回归测试**：
   ```powershell
   python -m unittest discover -s tests -v
   ```
   确认全部 **102 个测试用例** 显示 `OK`。
3. **打包 Windows 可执行文件**：
   直接双击或运行 `build_exe.bat`（内部已包含 `taskkill /F /IM SteamAutoLister.exe >nul 2>nul` 防文件占用锁死）：
   ```powershell
   .\build_exe.bat
   ```
   生成的最新版客户端位于 `dist\SteamAutoLister.exe`。
