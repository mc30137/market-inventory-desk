# SteamAutoFlip（v2.9 工作树）全量代码与算法深度审查报告

- **审查日期**：2026-12-15
- **审查对象**：`SteamAutoFlip_source_20261215.zip`（v2.9 未提交工作树，274 项单测基线；跳过旧 Tk 界面与历史归档）
- **审查方式**：5 路正交只读子 Agent 并行审计（定价与手续费算法 / 挂单状态机与交易安全 / 网络路由与库存缓存 / 会话安全与桌面运行时 / 前端安全与 API 契约）+ 交叉仲裁去重
- **问题总览**：共确认 **37 项实质缺陷**——**P0 致命/资金与安全阻断 10 项**、**P1 高危算法与状态机缺陷 18 项**、**P2 边界与并发缺陷 9 项**（零风格类吹毛求疵）

---

## 一、核心红线核验通过项（无需改动）

1. **Steam 双向手续费与舍入（`src/models.py:SteamFeeCalculator`）**：在 `1–100,000` 分全区间穷举验证与精确整数公式零偏差，正逆映射严格单调；低价区（0.03–0.50 CNY）及手续费空洞下底价复核无穿透。
2. **金字塔分批与缓存恢复（`build_pyramid_batches` / `ItemValuation.from_cache_dict`）**：单价严格单调、件数守恒，件数变化时按基准价重生成，无单件错挂最高档问题。
3. **凭据落盘与 BUFF 范围红线**：密码、`guard_code`、`steamRefresh_steam` 均未落盘；`remember_login=False` 严格写空 Cookie；BUFF 客户端仅调用 `/account/login/steam` 与 `/api/market/buy_order/history`，无任何公共行情请求；SSL 证书校验全链路保持启用。
4. **锁仓纯读与开始屏幕边界**：`is_blocked()` / `get_blocked_asset_ids()` 严格纯读；`start_menu.py` 动态参数均经环境变量传递无 PowerShell 注入，且 `unpin_launch_icon()` 绝不删除 `.lnk` 快捷方式；`steam_autolister_gui.py` 355 行符合 `< 400` 行架构守卫。

---

## 二、P0 级缺陷（资金亏损 / 重复上架 / 误删锁仓 / 高危安全漏洞，合入前必修）

### P0-1：`fetch_price_overview` 降级接口缺失人民币币种校验，USD/EUR 价格被静默当作 CNY
- **位置**：`src/steam_client.py:1362-1374` (`SteamClient.fetch_price_overview`)
- **机理与数值复现**：盘口返回 USD（`eCurrency=1`）时按契约回退至 `fetch_price_overview`，但该函数仅剥离 `¥`/`￥` 后直接用 `re.search(r"\d+(?:\.\d+)?", raw)` 提取数值，未校验币种。实测输入 `{"lowest_price": "$10.00 USD"}` 返回 `10.0`（实际约 ¥72，**低估 ~7.2 倍**），且会同时污染 `_resolve_usd_to_cny_rate` 的汇率基准。
- **修复要求**：当 `int(self.config.currency) == 23` 时，解析前强制校验原始价格字符串包含 `¥` 或 `￥` 且不含 `$`/`€`/`£`/`USD` 等非 CNY 标识，否则直接抛错拒绝。

### P0-2：`POST /market/sellitem/` 超时或断连（结果未知）被误标为 `failed` 直接解锁，存在重复上架风险
- **位置**：`src/steam_client.py:1676-1679, 1725-1748`、`src/batch_sell_flow.py:259-286, 385-413`、`src/apple_server.py:1145, 1205-1234, 2894, 2902-2931`、`src/storage.py:941-946`
- **机理**：`_post_form_with_status` 遇超时/断连返回 `(0, ...)` 或 `5xx` 时，`sell_item_structured` 统一返回 `SellResult(success=False)`。`BatchSellCoordinator._sell_one` 与 `_run` 将其标为 `STATUS_FAILED`（不在 `BLOCKED_STATUSES` 中）直接解锁；巡检改挂（L1145）与手动改价（L2894）撤单后已提前 `mark_cancelled(aid)`，若随后重挂超时也未置 `unverified`。服务端若已受理该笔挂单，下次操作即触发重复上架。
- **修复要求**：在 `SellResult` 新增 `outcome_unknown: bool = False`（`http_status == 0`、`>= 500` 或 `2xx` 非法 JSON 时置 `True` 并保留原始异常）；所有发单调用方遇到 `outcome_unknown` 或未知网络异常时强制写入 `ledger.mark_unverified(...)` 锁仓。

### P0-3：`POST /market/sellitem/` 与 `POST /market/removelisting/` 写请求在 HTTP 429 及 `listing_id` 子串误匹配时仍会重放
- **位置**：`src/steam_client.py:383-404, 1659-1675`、`src/listing_patrol_mixin.py:1488-1504`
- **机理**：
  1. `_post_form_with_status`（L1659-1675）对 `POST /market/sellitem/` 遇 HTTP 429 仍循环休眠重放。
  2. `request_text`（L394-403）在 `HTTPError` 429 分支未检查 `not is_write`，导致 `POST /market/removelisting/<id>` 遇 429 重放。
  3. `cancel_market_listing`（L1490-1492）用 `any(code in err_str for code in ("404", "405", "400"))` 决定是否回退调用 `CancelSellListing`。异常串包含完整 URL，18–19 位 `listing_id` 含 `"400"/"404"/"405"` 子串时，任何 500/429/超时都会误触发二次写请求。
- **修复要求**：移除 `_post_form_with_status` 重试循环；`request_text` L394 增加 `and not is_write`；`cancel_market_listing` L1490 改为结构化状态码判定 `self._listing_http_status(e) in (400, 404, 405)`。

### P0-4：三集合对账在截断回退 SSR、非首屏空页、短页游标跳页三条路径下误判 `complete=True`，违约删单
- **位置**：`src/listing_patrol_mixin.py:555-577, 1144-1188, 1283-1317, 1345-1359`
- **机理**：
  1. `active` 达 `max_pages` 仍 `b_more=True` 时（L1316）未将 `last_listings_categories_ok["active"]` 复位为 `False`；随后若 `pendingconfirmation` 遇 429 回退 `_fetch_my_listings_from_ssr_page(..., skip_categories={"active"})`，L1144 重置 `last_listings_fetch_complete = True`，最终以 `complete=True` 误删超出 `max_pages` 的在售挂单。
  2. `_parse_query_action_listings_response`（L555）仅在 `cursor == 0` 检测 `cTotal > 0 and not raw_rows`，第 2 页起返回空页时漏检。
  3. 分页游标（L1291/1314/1377）固定按 `page_size=50` 递增而非按实际 `len(raw_rows)` 递增，短页会静默跳过中间挂单并仍报 `complete=True`。
- **修复要求**：L1316 同步置 `last_listings_categories_ok["active"] = False` 且 SSR 回退禁止覆盖已标记不完整的状态；L555 放宽为 `int(cursor) < c_total and not raw_rows`；分页游标按实际 `len(raw_rows)` 推进，遇 `len(raw_rows) == 0` 且未达 `cTotal` 立即置 `complete = False` 中止。

### P0-5：无缝刷新 `fetch_real_inventory()` 期间覆盖用户实时 `self_use` 自用标记与成本，可误上架自用饰品
- **位置**：`src/apple_server.py:4313-4318, 4498-4520, 4723-4745`、`src/batch_sell_flow.py:149`
- **机理**：`fetch_real_inventory()` 在入口（L4313）一次性读取 `excl_set` 与 `saved_costs`。用户在漫长查价期间点击“设为自用”或改成本后，`_publish_live_valuation`（L4516）和结尾 `self.valuations = real_vals`（L4725）用 T=0 旧对象无条件覆盖内存，L4739 还将旧成本写回磁盘。内存中 `excluded_self_use` 被回滚为 `False` 后，一键上架（`batch_sell_flow.py:149`）会直接上架自用饰品。同时 `self._tier2_generation += 1` 放在结束处（L4724）而非入口，旧 Tier-2 线程会与本轮并发抢写。
- **修复要求**：入口加锁递增 `_tier2_generation`；`_publish_live_valuation` 与 L4723 发布前在 `_valuations_lock` 内从当前内存及最新磁盘 `excluded_items.json` 回填保留 `excluded_self_use`、`unit_buy_cost_cny`、`override_buyer_cny`、`target_sell_by_date`，再执行 `save_buy_costs`。

### P0-6：WebView 多处未转义外部数据直插 `innerHTML` 存在 XSS，且 `fetch` 自动附带 CSRF Token 可直接触发交易
- **位置**：`src/apple_server.py:72-90`、`ui/apple_stocks_ui.html:1906-1954, 2130-2147, 2558-2562, 2686-2697, 3860-3869`
- **机理**：`ui/apple_stocks_ui.html` 全文无 HTML 转义函数，市场探索（`entry.cnName`/`entry.hashName`，用户无需持有、仅搜索即可触发）、库存列表、详情错误/原因、批量回报（Steam 原始 `r.message`）均直接拼入 `innerHTML`。同时 `DESKTOP_BRIDGE_JS` 自动为所有非 GET `/api/*` 请求附加 `X-CSRF-Token: window.__SAF_CSRF_TOKEN__`，任意 XSS 即可直接调用 `/api/batch_sell` 或 `/api/reprice_my_listing` 执行真实交易。
- **修复要求**：新增统一 `escapeHtml()` 对所有 `innerHTML` 外部插值转义（纯文本改用 `textContent`）；HTTP 响应添加严格 `Content-Security-Policy`；将 CSRF Token 封装在桥接闭包内，不再暴露于 `window.__SAF_CSRF_TOKEN__`。

### P0-7：盘口深度缺失时前端凭空伪造卖一～卖五挂单墙与虚假数量，严重误导定价
- **位置**：`ui/apple_stocks_ui.html:2789-2807` (`renderMarketOrderTiersAndLegend`)
- **机理**：`item.orderTiers` 为空但 `item.ask1 > 0` 时，前端按 `1.5%` 等差步长和写死的 `(i + 1) * 12`（12/24/36/48/60 件）凭空捏造卖一～卖五挂单墙且无任何“模拟/缺失”标识，诱导用户基于假卖墙误判流动性与定价。
- **修复要求**：删除合成逻辑，盘口缺失时仅展示明确的降级提示（如“实时五档深度暂不可用，当前仅获取到市场卖一 ¥X.XX”）。

### P0-8：非续期 CDP 启动嗅探缺失同账号 `steam_id` 校验，可导致跨号覆盖与串号挂单
- **位置**：`src/apple_server.py:4817-4860, 4915-4919` (`try_sync_cookies_from_cdp`, `start_startup_auto_pull_if_ready`)
- **机理**：同账号校验 `extracted_sid != self.config.steam_id` 仅在 `allow_refresh=True` 分支执行。当 `config.json` 已登账号 A 但 `buff_session` 为空时，启动并发嗅探调用 `allow_refresh=False`，若 Edge Profile 残留账号 B Cookie，会直接用 B 的凭据覆盖配置并落盘，而内存估值与挂单仍是账号 A，造成串号交易。
- **修复要求**：所有路径默认强制校验同账号，新增显式 `allow_account_switch: bool = False`（仅用户主动切号登录时为 `True`），合法切号时必须清空旧账号内存估值、挂单与缓存。

### P0-9：CDP/BUFF Cookie 域名子串匹配且未验过期；CDP 自动填表未校验当前页 `hostname` 存在明文密码泄露风险
- **位置**：`src/cdp_auto_auth.py:316, 325, 328, 391-460`、`src/buff_sync.py:326`、`src/apple_server.py:4990-4997`
- **机理**：
  1. 两处均使用 `"steamcommunity.com" in domain` / `"buff.163.com" in domain` 子串匹配，仿冒域（如 `steamcommunity.com.evil.tld`）可被误提取；`extract_cookies_from_cdp` 未拒绝已过期 Cookie，且恶意子域超长 `exp` 可覆盖真实 `steamLoginSecure`。
  2. `start_automated_account_login` 在 90s 内每秒向辅助标签页注入含明文 `username`/`password`/`two_factor_code` 的 JS，脚本未校验 `window.location.hostname`。一旦误跳转第三方页面且页面有 `input[type='password']`，会直接填入并提交 Steam 账密。
- **修复要求**：实现严格域后缀匹配（`d == root or d.endswith("." + root)`）并过滤 `expires > 0 and expires < time.time()`；`build_steam_autofill_js` 开头强制校验 `https:` 且 `hostname` 属于 `steamcommunity.com` / `login.steampowered.com`，提交后停止发送含密码脚本。

### P0-10：本地 HTTP 服务在无浏览器上下文头时跳过 CSRF 校验，`Host` 校验存在缺失与 `userinfo@` 绕过
- **位置**：`src/apple_server.py:5093-5138` (`_validate_host_header`, `_validate_post_security`)
- **机理**：`_validate_post_security` 仅在携带 `Origin`/`Referer`/`Sec-Fetch-*` 头时才验 `X-CSRF-Token`，本机任意非浏览器客户端可无令牌调用所有交易写接口；`_validate_host_header` 放行空 `Host`（HTTP/1.0）、省略端口及 `evil@127.0.0.1:port`（`urlparse` 后 `hostname` 仍为 `127.0.0.1`）。
- **修复要求**：要求 `Host` 非空、不含 `@`/空白且端口精确等于 `exp_port`；所有写接口无条件强制校验 `X-CSRF-Token`（单测从 `server.csrf_token` 取值）。

---

## 三、P1 级缺陷（高危算法漏洞 / 状态机竞态 / 契约断裂 / 数据损坏）

| 编号 | 模块 | 位置 | 缺陷概要与触发链 | 修复要求 |
|---|---|---|---|---|
| **P1-1** | 定价算法 | `src/pricing.py:248-251, 276-283` | 近 7 日无成交时 `vwap_7d` 回退成实时 `ask1`（而非 `vwap_14d`/`30d`）。反例：8–24 天均价 ¥10，突发拉盘 `ask1=¥50`，`vwap_7d` 变 50 导致 `50/50=1.0 < 1.28` 绕过防卖飞熔断。 | 改为长窗口优先回退：`vwap_30d -> vwap_14d -> vwap_7d -> vwap_24h`，仅全部无历史时兜底 `ask1`。 |
| **P1-2** | 定价算法 | `src/pricing.py:241-243` | 近 7 日仅 1 笔 1 件 ¥50 错价时，`baseline` 非空直接取无权重中位数 `50.0` 作 `anchor`，过滤下限 `12.5` 抹除全部 30 日 ¥10 真实历史。 | 仅当 `len(baseline) >= 3`（且达最低成交量）时用 `baseline`，否则回退 30 日成交量加权中位数作 `anchor`。 |
| **P1-3** | 历史抽稀 | `src/models.py:271-303`<br>`src/pricing.py:345` | `evaluate_item` 将未清洗的原始 `history` 写入缓存；`decimate_history_for_cache` 6h 桶合并把单笔 ¥250 错价洗白为 ¥3.06×121 件（逃逸异常过滤并误判 `CRASH_REBOUND`）；混入未来时间戳会直接清空全部真实历史。 | 抽稀前过滤 `ts > utcnow` 与相对中位数离群点（或落盘前存清洗后的 `p30`）；`anchor` 取 `min(pts[-1].timestamp, utcnow)`。 |
| **P1-4** | 巡检时钟 | `src/apple_server.py:1052`<br>`src/listing_patrol_mixin.py:72,81,94,147-149,183-187,361` | `listed_at` 为 UTC-naive，而 `run_deadline_and_pump_patrol` 传入本地 `datetime.now()`，UTC+8 下新挂单时长恒定虚增 **+8h**，立即穿透 4h/6h 冷却窗触发撤单；且 `ActiveListing.to_cache_dict` 对 UTC-naive 调 `.timestamp()` 导致每重启一次额外漂移 -8h。 | 统一 `listed_at` 与 `now_utc` 用 UTC 计算挂单时长、`now_local` 算截止日；`to_cache_dict` 改用 `.replace(tzinfo=dt.timezone.utc).timestamp()`。 |
| **P1-5** | 巡检/改价 | `src/apple_server.py:1094-1148, 2880-2929` | `reprice_or_cancel_my_listings` 对空或 `confirm_` 前缀 `listing_id` 假撤单直接解锁重挂，并写入 `relisted_<aid>` 合成 ID 致二次撤单发无效请求；`run_deadline_and_pump_patrol` 漏过滤 `pending_confirmation`/`on_hold`。 | 拒绝空/`confirm_`/`relisted_` 前缀的撤单并提示先刷新挂单；巡检循环开头严格过滤 `listing.status != "listed"`，操作后同步更新内存与快照。 |
| **P1-6** | 对账/核销 | `src/apple_server.py:983-1001, 2543-2549, 2761-2767`<br>`src/storage.py:1268-1272, 1418-1426` | `_current_inventory_asset_ids` 未校验库存快照获取时间是否晚于 `listed_at`；且 `reconcile_unverified_with_sold_events` 中 `aid in inventory` 排在 `/market/history` 正向售出证据之前，陈旧库存会抢先将已售物品误判为退回背包解锁。 | 记录 `_last_real_inventory_synced_at`，仅对 `data_source == "real"` 且 `listed_at < _last_real_inventory_synced_at` 的条目采信库存回退；正向售出证据优先于本地库存集合。 |
| **P1-7** | 并发竞态 | `src/apple_server.py:2385-2549, 2855-2939`<br>`src/batch_sell_flow.py:139, 254-258, 350-404`<br>`src/storage.py:1395-1439` | 后台 `_sync_listings_once` 与批量上架/手动改价存在 TOCTOU 竞态：同步发请求期间新上架的资产在同步返回旧快照后会被误覆写为 `cancelled`/`unverified`；`_sell_one` 发单前未二次验锁；手动改价更新 `active_market_listings` 无锁。 | `_sync_listings_once` 传 `snapshot_ts=fetch_started_at`，跳过 `updated_at >= snapshot_ts` 的条目降级；`_sell_one` 发单前二次调用 `ledger.is_blocked(aid)`；共享互斥锁或版本号校验。 |
| **P1-8** | 持久化 | `src/storage.py:997-1017`<br>`src/buff_sync.py:56-92, 119, 415-417` | `ListedAssetLedger.load()` 异常静默清空锁仓且下次 `save()` 直接覆盖原文件（写盘异常也被吞）；`PurchaseLedger.save()` 非原子写且无线程锁，并发遍历 `self.orders` 可抛 `RuntimeError`，单条脏订单解析失败会崩溃整次同步。 | 损坏加载时备份 `*.corrupt.<ts>.bak`、置 `load_corrupted` 告警并禁止静默覆写；`PurchaseLedger` 加 `RLock`、改用 `_atomic_write_json`、单条订单解析加异常捕获。 |
| **P1-9** | 429 熔断 | `src/steam_client.py:520-531`<br>`src/apple_server.py:3793-3800` | 切换线路时用 `listings_breaker_remaining_sec()` 判断冷却，但该函数只要 JSON/SSR 任一通道未熔断即返回 `0`，导致另一通道有效的 600s 429 冷却期被 `reset_listings_channel_state()` 清零。 | 新增 `has_active_listings_breaker()` 或切换线路时严禁清除未到期的 `_listings_breaker_until` 与 `_listings_ssr_breaker_until`。 |
| **P1-10** | 库存合并 | `src/apple_server.py:4364-4388` | `contextid=16` 失败合并缓存冷却资产时，对不在本次 `730/2` 中的 `cg` 未清空 `cg.asset_ids`，导致已售/已上架资产复活为可售；且未按 `enabled_app_ids` 过滤导致单游戏模式混入另一游戏缓存。 | 遍历缓存前按 `enabled_apps` 过滤 `cg.app_id`；回填缺失冷却物品前清空 `cg.asset_ids = []`。 |
| **P1-11** | 多游戏 | `src/steam_client.py:886-912`<br>`src/apple_server.py:3736-3746, 3973-3975` | `config.app_id` 恒为 730，仅启用 Dota 2（`[570]`）时 `is_primary=False` 走 `strict=False`，429/401/网络异常被静默吞掉导致误报空库存且不触发 CDP 续期；双游戏模式 `570/2` 瞬断直接清空 Dota 2 库存；`seen` 去重缺 `app_id`。 | 主游戏改为 `enabled_apps[0]`，次游戏捕获真实失败并从缓存保留且告警；`seen` 键改为 `(aid_int, asset_id_str)`；连通性测试改用 `enabled_apps[0]`。 |
| **P1-12** | 配置损坏 | `src/apple_server.py:283-296, 412-418, 3772-3783` | 页面加载不回填密码框 `cfgBuffSession`/`cfgSteamDtKey`/`cfgCsqaqToken`，点击任意“刷新/保存”都会将空串发往 `/api/save_config`，而后端白名单放行这三个字段空串覆写，静默清空已保存密钥。 | 前端仅在密码框非空时才传该字段（清空走显式标记）；后端将这三个密钥移出允许空串覆盖的白名单（仅保留 `proxy_url`）。 |
| **P1-13** | 前端契约 | `ui/apple_stocks_ui.html:2223-2245, 3227-3240, 3530-3547, 3819-3827`<br>`src/apple_server.py:432-439, 457-468` | `/api/update_cost`、`/api/save_config`、`/api/sync_my_listings`、`/api/run_patrol` 均吞掉 HTTP 400 / `ok: false` / 断连异常并弹出绿色成功 Toast；`btnSaveAndPullReal` 双监听器抢先关窗误报。 | 抽出统一 `postJson()` 强校验 `r.ok && data.ok !== false`；失败时回滚乐观状态并弹红提示；桥接模式下跳过静态 `btnSaveAndPullReal` 监听器。 |
| **P1-14** | 图表渲染 | `ui/apple_stocks_ui.html:2928-2950, 3439-3449` | 单日历史含 `NaN`/`null` 导致整图崩溃为 `¥NaN`；窄屏高价 `plotW <= 0` 曲线反转；低价持平纵轴出现负价格；`mousemove` 缺 `Array.isArray(item.history)` 抛 `TypeError`。 | 绘图前过滤非有限/非正数点；钳制 `pMin >= 0`、`padR <= w * 0.38`、`plotW >= 40`；完善 Hover 守卫。 |
| **P1-15** | BUFF 买单 | `src/buff_sync.py:124-138, 187-199` | 剪贴板粘贴中文买单同时写入 `market_hash_name` 与 `market_name_cn`，因 `r_hash != m_hash_low` 触发 `continue` 跳过全部中文匹配逻辑（死代码）；`order_id` 含 `now_ts`，重复粘贴必然重复入账扭曲成本。 | 非 ASCII 粘贴名留空 `market_hash_name`（或允许 `clipboard_paste` 回退中文匹配）；`order_id` 改用确定性哈希去重。 |
| **P1-16** | 自动登录 | `src/apple_server.py:4819, 4988-5034` | `remember_login=False` 时 `try_sync_cookies_from_cdp` 直接返回 `False`，自动登录必然 90s 超时且漏关辅助标签页；Edge 已有旧会话时首轮即短路沿用旧账号。 | 增加 `force_extract: bool = False`（落盘仍受 `remember_login` 约束）；校验 Cookie 相对 `prev_sec` 变更；`close_cdp_tab` 放入 `finally`。 |
| **P1-17** | 切号/配置 | `src/apple_server.py:3761-3784, 3841-3897` | `clear_login_session()` 与切号未清空内存 `valuations`/`active_market_listings`/`snapshot_cache`；`save_config_dict` 白名单循环覆写掉了 `smart_parse_cookie_input()` 的智能解析结果。 | 抽离 `_clear_account_runtime_state()` 在登出与 `steam_id` 变更时调用；智能解析命中后跳过原键 `setattr` 覆写。 |
| **P1-18** | 窗口看门狗 | `src/apple_server.py:5501-5532` | `wait_for_window_lifecycle` 用墙钟 `time.time()` 判 45s 心跳超时，Windows 睡眠/休眠 >45s 唤醒瞬间早于前端恢复心跳即误杀本地后端服务。 | 改用 `time.monotonic()`，检测相邻轮询间隔跃迁（`tick_gap > 5.0s`）视为休眠唤醒，给予 20–30s 恢复宽限期。 |

---

## 四、P2 级缺陷（明确边界、统计偏差与并发隐患）

1. **P2-1（汇率算法）** `src/steam_client.py:1180-1206`：`_resolve_usd_to_cny_rate` 用单品“实时卖一 / 历史末笔”推断汇率并整会话锁定（`[5.5, 9.0]` 过宽，单品 ±20% 异动直接扭曲全局换算）→ 收紧合理区间并多样本中位数或改用 `median_price / 近24h均价`。
2. **P2-2（统计与日线算法）** `src/models.py:271-303`、`src/apple_server.py:4205-4243`、`ui/apple_stocks_ui.html:2871-2880`：7–30 天 6h UTC 抽稀削平 `p85_14d`/`p90_14d`（约 -1.6% 下漂）且 `12:00–17:59 UTC` 在 UTC+8 跨越本地午夜错归日；`_build_ui_daily_history` 截最近 30 个有成交日而非 30 个自然日，低频饰品 MA7 实为 7 个成交日均值 → 将全分辨率窗口扩至 14 天或 4h 桶对齐 UTC+8 午夜，日线按自然日下界裁剪并由后端按真实 7 自然日算 `ma7`。
3. **P2-3（定价护栏）** `src/pricing.py:228, 237`、`src/models.py:923`：`evaluate_item` 未拦截 `float('inf')`，传入 `buyer_yuan_to_seller` 触发 `OverflowError` → 统一改为 `math.isfinite(x) and x > 0`。
4. **P2-4（历史核销与读锁）** `src/listing_patrol_mixin.py:970-1082`、`src/apple_server.py:901, 1375, 2355, 2368`、`src/storage.py:609, 711`：`fetch_market_sale_history` JSON 拉取部分页后回退 SSR 遇非 429 异常会丢弃已拉取证据；多处跨线程无锁遍历 `listed_ledger.listed` 与 `snapshot_cache` → SSR 非 401/403 异常保留部分结果；为台账与快照补齐加锁快照读方法。
5. **P2-5（错误分类）** `src/apple_server.py:4664-4690`、`src/inventory_sync_flow.py:151-161`：`fetch_real_inventory` 全失败分支记录外层熔断提示而丢弃内层 `priceoverview` 429 原因；`InventorySyncCoordinator._run` 的 `"rate" in lower` 会误判含 `crate`/`separate` 的报错 → 保留 `exc2` 原因并收紧 429 关键词匹配。
6. **P2-6（前端轮询竞态）** `src/apple_server.py:100-148, 256-271`：`/api/state` 轮询缺 `inFlight` 锁与单调 `dataRevision` 保护，慢响应可覆盖新写操作；且 `inventorySync.inProgress` 结束会误触发关闭正在编辑的设置弹窗 → 加 `inFlight` 与 `dataRevision` 递增保护，关窗条件仅绑定真实 `autoLoginInProgress`。
7. **P2-7（批量弹窗与心跳冗余）** `ui/apple_stocks_ui.html:3881-3900, 3926-3933`、`src/apple_server.py:145-180`：恢复批量任务态漏同步 `window.__safBatchActive`、断连后轮询无限静默卡死；心跳三路冗余（每 1.5s 发 3 次 POST）→ 同步状态与断连重试上限，Worker 可用时仅保留 Worker 单路心跳。
8. **P2-8（CDP & 开始屏幕）** `src/cdp_auto_auth.py:79-107, 296-300`、`src/start_menu.py:318-327, 677-691`：`CdpWebSocket.__init__` 握手失败未关 Socket、目标未优先 `page`；`start_menu.py` 优先查 `PATH` 中的 `powershell.exe` 且取消固定复核失败时误报成功 → 补齐异常关 Socket、优先 `page` 目标、优先 `System32` 绝对路径并如实返回复核失败。
9. **P2-9（桌面入口与打包）** `steam_autolister_gui.py:79-92, 264, 282, 286-297`、`build_exe.py:44, 102-108`：窗口版 `.exe` 永远不写 `self_test.log`、退出未调 `server_close()`/`join_background_workers()`；`build_exe.py --check` 误杀运行中实例并含本机硬编码路径 → 用 `sys.__stdout__ is None` 判定无控制台模式、补齐退出清理、`taskkill` 移至 `--check` 之后并移除个人路径。

---

## 五、建议修复分波次执行方案（适配多 Agent 漏斗流程）

- **Wave 1（资金与交易红线，优先合入）**：`P0-1`、`P0-2`、`P0-3`、`P0-4`、`P0-5`、`P1-4`、`P1-5`、`P1-6`、`P1-7`、`P1-8`
- **Wave 2（安全与前端契约）**：`P0-6`、`P0-7`、`P0-8`、`P0-9`、`P0-10`、`P1-12`、`P1-13`、`P1-14`、`P1-16`、`P1-17`、`P1-18`
- **Wave 3（定价算法、多游戏与体验边界）**：`P1-1`、`P1-2`、`P1-3`、`P1-9`、`P1-10`、`P1-11`、`P1-15` 及 `P2-1`～`P2-9`
- **验收门禁**：每波次按 `AGENTS.md §5` 顺序通过：对应最小回归集 + 新增复现单测 → 全量 `unittest discover -s tests -v`（0 fail / 0 error）→ `steam_autolister_gui.py --headless-self-test` → `build_exe.py`。
