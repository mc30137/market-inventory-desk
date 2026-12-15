# SteamAutoFlip v3.0 零技术债精准修复总控手册（Master Fix Plan）

* **制定日期**：2026-12-15

* **适用基线**：`SteamAutoFlip` v2.9 工作树（274 项单测基线，Python 3.8+ 零外部 pip 依赖，`steam_autolister_gui.py < 400` 行）

* **覆盖范围**：全量审计确认的 **37 项实质缺陷（10 P0 + 18 P1 + 9 P2）**，100% 治根因、零补丁堆砌

* **配套规格文件清单**（均已打包于 `SteamAutoFlip_v3.0_ZeroDebt_Fix_Package_2026-12-15.zip`）：

  1. `SteamAutoFlip_v2.9_Code_and_Algorithm_Audit_2026-12-15.md` — 37 项缺陷审计基线总表

  2. `SteamAutoFlip_v3.0_Wave1_Trading_Safety_Fix_Spec.md`（1,905 行）— Wave 1 资金、写请求、状态机、对账与持久化精准修复规格

  3. `SteamAutoFlip_v3.0_Wave2_Security_Frontend_Fix_Spec.md`（2,717 行）— Wave 2 安全、CSP/CSRF、会话与前端契约精准修复规格

  4. `SteamAutoFlip_v3.0_Wave3_Pricing_Runtime_Fix_Spec.md`（1,565 行）— Wave 3 定价算法、历史抽稀、多游戏库存与运行时精准修复规格

## 一、强制执行顺序与跨波次依赖协调

**必须严格按 `Wave 1 → Wave 2 → Wave 3` 顺序串行合入（每波次独立 `git commit` 作回滚点）**，不要并行修改同一共享文件：

| 共享文件 | 涉及波次 | 跨波次接口衔接说明（已消除冲突） | 
| ----- | ----- | ----- | 
| `src/steam_client.py` | Wave 1 + Wave 3 | Wave 1 在 `fetch_price_overview()` 中落地 `P0-1` CNY 币种强校验；Wave 3 在其基础上新增可选参数 `prefer_median: bool = False`（`P2-1`），必须保留 Wave 1 的 CNY 校验逻辑。 | 
| `src/apple_server.py` | Wave 1 + Wave 2 + Wave 3 | Wave 1 负责 B3/B4/B8（发单锁仓、巡检时钟与过滤、TOCTOU 屏障、`_merge_user_overrides_locked`）；Wave 2 负责 B1/B6/B9/B10（`DESKTOP_BRIDGE_JS`、CSP/CSRF/Host、`save_config_dict` 密钥保护、CDP 自动登录、单调看门狗）；Wave 3 负责 `save_config_dict` 冷却保留（`P1-9`）、`fetch_real_inventory` ctx16/429 原因（`P1-10`/`P2-5`）、`_build_ui_daily_history` 自然日 MA7（`P2-2`）。 | 
| `src/buff_sync.py` | Wave 1 + Wave 2 + Wave 3 | Wave 1 加固 `PurchaseLedger`（`RLock` + `_atomic_write_json` + 单条脏订单隔离）；Wave 2 加固 `login_via_steam_openid` 严格域匹配；Wave 3 修复 `parse_pasted_orders_text` 与 `compute_weighted_unit_cost` 中文匹配与去重。 | 
| `src/models.py` | Wave 1 + Wave 3 | Wave 1 扩展 `SellResult.outcome_unknown`；Wave 3 重构 `decimate_history_for_cache`、`weighted_median_price` 与 `buyer_yuan_to_seller` 有限正数护栏。 | 
| `ui/apple_stocks_ui.html` | Wave 2 + Wave 3 | Wave 2 负责全部 XSS `escapeHtml()`、`postJson()`、删伪造五档墙、图表清洗与批量弹窗；Wave 3 仅在 `ma7Series` 优先消费后端下发的自然日 `pt.ma7` 字段（无则回退）。 | 

## 二、三波次文件白名单、既有测试迁移与验收门禁

### Wave 1：资金红线、写请求零重放、对账完整性与持久化（11 项）

* **覆盖缺陷**：`P0-1`, `P0-2`, `P0-3`, `P0-4`, `P0-5`, `P1-4`, `P1-5`, `P1-6`, `P1-7`, `P1-8`, `P2-4`

* **文件白名单**：`src/models.py`、`src/steam_client.py`、`src/listing_patrol_mixin.py`、`src/batch_sell_flow.py`、`src/storage.py`、`src/buff_sync.py`、`src/apple_server.py`、`tests/test_v29_unverified_history_reconcile.py`、`tests/test_v30_wave1_trading_safety.py`（新增）

* **既有单测同步点**：

  * `tests/test_v29_unverified_history_reconcile.py`：`test_exact_evidence_inventory_priority_and_persistence`（L218-243）同步正向售出优先于本地库存断言；`test_refresh_rechecks_inventory_before_applying_history`（L367-376）与 `test_http_routes_and_ui`（L574-580）补充 `backend.data_source = "real"` 与 `_last_real_inventory_synced_at`。

* **推荐分工**：Codex 或本地主力 Agent 逐文件落地 → 全量单测 + `--headless-self-test` 通过后 `git commit -m "fix(v3.0-wave1): harden trading safety, reconciliation, and ledger atomicity"`。

### Wave 2：安全纵深、CSP/CSRF、会话隔离与前端契约（13 项）

* **覆盖缺陷**：`P0-6`, `P0-7`, `P0-8`, `P0-9`, `P0-10`, `P1-12`, `P1-13`, `P1-14`, `P1-16`, `P1-17`, `P1-18`, `P2-6`, `P2-7`

* **文件白名单**：`src/cdp_auto_auth.py`、`src/buff_sync.py`、`src/apple_server.py`、`ui/apple_stocks_ui.html`、8 个既有 HTTP 测试文件、`tests/test_v30_wave2_security_frontend.py`（新增）

* **既有单测同步点（`P0-10` 强制全量 POST 验 `X-CSRF-Token`）**：

  * 需补充 `"X-CSRF-Token": server.csrf_token` 的 8 个既有测试文件（共 14 处 POST，精确行号见 Wave 2 规格第三节）：`test_app_launch.py`、`test_low_price_and_batch_sell.py`、`test_v11_features.py`、`test_v20_deadline_and_ui_metrics.py`、`test_v21_market_explorer_and_chart.py`、`test_v26_audit_fixes.py`、`test_v28_start_menu_pin.py`、`test_v29_seamless_refresh.py`。

* **推荐分工**：Codex（强项：安全与前端契约）按 Wave 2 规格落地 → Node 语法校验 UI 与桥接脚本 + 全量单测通过后 `git commit -m "fix(v3.0-wave2): enforce CSP/CSRF, XSS escaping, session isolation, and UI contracts"`。

### Wave 3：定价算法重构、历史抽稀对齐、多游戏库存与桌面打包（13 项）

* **覆盖缺陷**：`P1-1`, `P1-2`, `P1-3`, `P1-9`, `P1-10`, `P1-11`, `P1-15`, `P2-1`, `P2-2`, `P2-3`, `P2-5`, `P2-8`, `P2-9`

* **文件白名单**：`src/models.py`、`src/pricing.py`、`src/steam_client.py`、`src/inventory_sync_flow.py`、`src/buff_sync.py`、`src/cdp_auto_auth.py`、`src/start_menu.py`、`src/apple_server.py`、`ui/apple_stocks_ui.html`、`steam_autolister_gui.py`、`build_exe.py`、`tests/test_v26_history_cache_fix.py`、`tests/test_v30_wave3_pricing_and_runtime.py`（新增）

* **既有单测同步点**：

  * `tests/test_v26_history_cache_fix.py:333`：因全分辨率窗口由 7 天扩至 14 天（337 点），将 `assertLess(len(rows), 300)` 同步为 `assertLessEqual(len(rows), 400)`（对应 `HISTORY_CACHE_MAX_POINTS`）。

* **推荐分工**：按 Wave 3 规格落地 → 确认 `steam_autolister_gui.py < 400` 行与 10 个核心导出符号完整 → 全量单测 + `--headless-self-test` + `build_exe.py` 打包验证后 `git commit -m "fix(v3.0-wave3): harden pricing math, 14d history decimation, multi-app sync, and packaging"`。

## 三、每波次统一验收门禁（`AGENTS.md §5`）

```
:: 1. 运行全量单元测试（0 failures, 0 errors）
"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" -m unittest discover -s tests -v

:: 2. 运行无头估值与架构自检基线（退出码必须为 0）
"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" steam_autolister_gui.py --headless-self-test

:: 3. Wave 3 完成后执行打包验收
"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" build_exe.py

```