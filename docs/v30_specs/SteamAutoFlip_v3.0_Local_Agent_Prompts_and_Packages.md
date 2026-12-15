# SteamAutoFlip v3.0 本地 Agent 任务包分配与提示词手册

- **适用目录**：`D:\Agent Workspace\Steam AutoFlip`（Windows，Python 3.8：`%LOCALAPPDATA%\Programs\Python\Python38\python.exe`）
- **前置准备（执行前 30 秒）**：
  1. 将 `SteamAutoFlip_v3.0_Complete_Execution_Kit_2026-12-15.zip` 解压到项目目录下的 `docs/v30_specs/`（建议加到 `.git/info/exclude` 避免污染主干提交）。
  2. 先用 `git status` 检查当前 v2.9 工作树，打一个基线提交或标签（例如 `git tag -f v2.9-pre-v30-baseline`）作为回滚与最终 diff 对比锚点。
  3. **严格按 `任务包 1 → 任务包 2 → 任务包 3 → 任务包 4（最终只读验收）` 串行执行**，每个任务包**新开独立会话**，每波次验收通过后独立 `git commit`。

---

## 一、任务包分配总览（哑铃分工，质量最高且省额度）

| 任务包 | 对应规格文件（`docs/v30_specs/`） | 覆盖缺陷 | 推荐执行 Agent | 独立回滚 Commit |
|---|---|---|---|---|
| **任务包 1（Wave 1）** | `SteamAutoFlip_v3.0_Wave1_Trading_Safety_Fix_Spec.md` | 11 项（`P0-1`～`P0-5`、`P1-4`～`P1-8`、`P2-4`） | **Antigravity / Codex**（状态机与锁顺序敏感） | `fix(v3.0-wave1): harden trading safety, reconciliation, and ledger atomicity` |
| **任务包 2（Wave 2）** | `SteamAutoFlip_v3.0_Wave2_Security_Frontend_Fix_Spec.md` | 13 项（`P0-6`～`P0-10`、`P1-12`～`P1-14`、`P1-16`～`P1-18`、`P2-6`～`P2-7`） | **Codex**（安全纵深、CSP/CSRF 与前端契约强项） | `fix(v3.0-wave2): enforce CSP/CSRF, XSS escaping, session isolation, and UI contracts` |
| **任务包 3（Wave 3）** | `SteamAutoFlip_v3.0_Wave3_Pricing_Runtime_Fix_Spec.md` | 13 项（`P1-1`～`P1-3`、`P1-9`～`P1-11`、`P1-15`、`P2-1`～`P2-3`、`P2-5`、`P2-8`～`P2-9`） | **DeepSeek-V4.1-Flash / DeepSeek 300K 或 Antigravity**（规格已锁死公式与精确代码块） | `fix(v3.0-wave3): harden pricing math, 14d history decimation, multi-app sync, and packaging` |
| **任务包 4（总验收）** | `SteamAutoFlip_v3.0_ZeroDebt_Master_Fix_Plan.md` + `SteamAutoFlip_v2.9_Code_and_Algorithm_Audit_2026-12-15.md` | 全部 37 项终审 + 全局红线 + 打包验证 | **Codex（只读模式）或 Antigravity 新会话** | 仅输出 `PASS / REWORK` 报告，不改业务代码 |

---

## 二、任务包 1 提示词（Wave 1：资金红线、写请求零重放、对账与持久化）

> 直接复制下方代码块内容发送给 **新开的 Antigravity 或 Codex 会话**：

```text
你正在执行 SteamAutoFlip v3.0 零技术债修复的【任务包 1 / Wave 1：资金红线、写请求零重放、对账完整性与持久化】。

## 1. 必读输入（先读再改，严禁整仓通读）
1. 全局规则：`AGENTS.md`
2. 跨波次总控：`docs/v30_specs/SteamAutoFlip_v3.0_ZeroDebt_Master_Fix_Plan.md`
3. 本波次唯一落地规格：`docs/v30_specs/SteamAutoFlip_v3.0_Wave1_Trading_Safety_Fix_Spec.md`

## 2. 严格文件白名单（严禁修改白名单外任何文件，尤其禁碰 `ui/`、`src/tk_legacy_gui.py` 与 Wave 2/3 范围）
- `src/models.py`
- `src/steam_client.py`
- `src/listing_patrol_mixin.py`
- `src/batch_sell_flow.py`
- `src/storage.py`
- `src/buff_sync.py`（仅 `PurchaseLedger` 原子写、线程锁与单条脏订单隔离）
- `src/apple_server.py`（仅 Wave 1 指定的 B3/B4/B8 片段）
- `tests/test_v29_unverified_history_reconcile.py`（按规格第二节同步 3 处断言/前置状态）
- `tests/test_v30_wave1_trading_safety.py`（新建，落地规格中的全部单测用例）

## 3. 执行硬约束（零技术债）
- 逐项落地全部 11 项缺陷（`P0-1`, `P0-2`, `P0-3`, `P0-4`, `P0-5`, `P1-4`, `P1-5`, `P1-6`, `P1-7`, `P1-8`, `P2-4`），严禁简化、跳过或删除任何边界保护分支。
- 严格遵守 Python 3.8 语法（不要用 Python 3.10+ 的 `X | Y` 类型联合语法）与零外部 pip 依赖。
- 严禁破坏锁顺序约定：`_valuations_lock -> _active_listings_lock -> listed_ledger._lock / snapshot_cache._lock / purchase_ledger._lock`。
- 不要修改 `docs/CURRENT_STATUS.md` 或 `NOW.md`（留到全部三波验收后统一更新）。

## 4. 验收门禁与交付格式
完成修改后，在本地依次执行以下全部命令并贴出真实结果：
1. `git diff --stat`（确认仅触碰白名单文件）
2. `"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" -m unittest tests.test_v30_wave1_trading_safety tests.test_v27_listing_state_safety tests.test_v29_unverified_history_reconcile tests.test_v29_listing_schema_and_ctx16_fix tests.test_v29_seamless_refresh -v`
3. `"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" -m unittest discover -s tests -v`（必须 0 failures, 0 errors）
4. `"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" steam_autolister_gui.py --headless-self-test`（退出码必须为 0）

全部通过后，输出中文总结（逐项核销 11 项缺陷 ID + 修改文件与新增单测数），并执行独立提交：
`git commit -m "fix(v3.0-wave1): harden trading safety, reconciliation, and ledger atomicity"`
```

---

## 三、任务包 2 提示词（Wave 2：安全纵深、CSP/CSRF、会话隔离与前端契约）

> 待 Wave 1 提交完成后，直接复制下方代码块内容发送给 **新开的 Codex 会话**：

```text
你正在执行 SteamAutoFlip v3.0 零技术债修复的【任务包 2 / Wave 2：安全纵深、CSP/CSRF、会话隔离与前端契约】。

## 1. 前置确认与必读输入
- 先运行 `git log -1 --oneline` 确认 Wave 1 已提交且工作树干净。
- 必读文件：`AGENTS.md`、`docs/v30_specs/SteamAutoFlip_v3.0_ZeroDebt_Master_Fix_Plan.md`、`docs/v30_specs/SteamAutoFlip_v3.0_Wave2_Security_Frontend_Fix_Spec.md`。

## 2. 严格文件白名单（严禁修改白名单外任何文件，严禁破坏 Wave 1 改动）
- `src/cdp_auto_auth.py`
- `src/buff_sync.py`（仅 `login_via_steam_openid` 严格域后缀匹配，保留 Wave 1 的 `PurchaseLedger` 改动）
- `src/apple_server.py`（仅 Wave 2 指定的 B1/B6/B9/B10 片段，严禁触碰 Wave 1 的 B3/B4/B8 改动）
- `ui/apple_stocks_ui.html`
- 既有测试迁移（按规格第三节仅补充 `X-CSRF-Token` 请求头）：
  `tests/test_app_launch.py`、`tests/test_low_price_and_batch_sell.py`、`tests/test_v11_features.py`、`tests/test_v20_deadline_and_ui_metrics.py`、`tests/test_v21_market_explorer_and_chart.py`、`tests/test_v26_audit_fixes.py`、`tests/test_v28_start_menu_pin.py`、`tests/test_v29_seamless_refresh.py`
- `tests/test_v30_wave2_security_frontend.py`（新建，落地规格中的全部单测用例）

## 3. 执行硬约束（零技术债）
- 逐项落地全部 13 项缺陷（`P0-6`, `P0-7`, `P0-8`, `P0-9`, `P0-10`, `P1-12`, `P1-13`, `P1-14`, `P1-16`, `P1-17`, `P1-18`, `P2-6`, `P2-7`）。
- 严格实现随机 `nonce` 的 `Content-Security-Policy` 与闭包私有 CSRF Token（不再暴露 `window.__SAF_CSRF_TOKEN__`），且确保 Tailwind Play CDN、Lucide 图标、Base64 图标与 Blob 心跳 Worker 均正常放行。
- 彻底删除 `renderMarketOrderTiersAndLegend` 伪造卖一～卖五逻辑，改为诚实降级提示。
- 严禁在 `ui/apple_stocks_ui.html` 引入任何内联事件处理器（如 `onclick=`）或未转义的外部数据 `innerHTML` 插值。

## 4. 验收门禁与交付格式
完成修改后，在本地依次执行以下全部命令并贴出真实结果：
1. `git diff --stat`（确认仅触碰白名单文件）
2. 对 `ui/apple_stocks_ui.html` 内联脚本及 `DESKTOP_BRIDGE_JS` 运行 Node 语法检查（`node --check` 零语法错误）
3. `"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" -m unittest tests.test_v30_wave2_security_frontend -v`
4. `"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" -m unittest discover -s tests -v`（必须 0 failures, 0 errors）
5. `"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" steam_autolister_gui.py --headless-self-test`（退出码必须为 0）

全部通过后，输出中文总结（逐项核销 13 项缺陷 ID + 受影响既有测试迁移确认），并执行独立提交：
`git commit -m "fix(v3.0-wave2): enforce CSP/CSRF, XSS escaping, session isolation, and UI contracts"`
```

---

## 四、任务包 3 提示词（Wave 3：定价算法重构、历史抽稀对齐、多游戏库存与桌面打包）

> 待 Wave 2 提交完成后，直接复制下方代码块内容发送给 **新开的本地开发 Agent 会话（DeepSeek-V4.1-Flash / DeepSeek 300K 或 Antigravity）**：

```text
你正在执行 SteamAutoFlip v3.0 零技术债修复的【任务包 3 / Wave 3：定价算法、历史抽稀、多游戏库存与桌面打包】。

## 1. 前置确认与必读输入
- 先运行 `git log -2 --oneline` 确认 Wave 1 与 Wave 2 均已提交且工作树干净。
- 必读文件：`AGENTS.md`、`docs/v30_specs/SteamAutoFlip_v3.0_ZeroDebt_Master_Fix_Plan.md`、`docs/v30_specs/SteamAutoFlip_v3.0_Wave3_Pricing_Runtime_Fix_Spec.md`。

## 2. 严格文件白名单（严禁修改白名单外任何文件，严禁回退 Wave 1/2 任何安全与锁仓代码）
- `src/models.py`（保留 Wave 1 的 `SellResult.outcome_unknown`）
- `src/pricing.py`
- `src/steam_client.py`（在 `fetch_price_overview` 中保留 Wave 1 的 CNY 币种强校验，再叠加 `prefer_median`）
- `src/inventory_sync_flow.py`
- `src/buff_sync.py`（保留 Wave 1 原子锁与 Wave 2 严格域匹配）
- `src/cdp_auto_auth.py`（仅 `P2-8` 的异常关 Socket 与优先 `page` 目标，保留 Wave 2 域校验与过期过滤）
- `src/start_menu.py`
- `src/apple_server.py`（仅 `P1-9`、`P1-10`、`P2-2`、`P2-5` 四处锚点，严禁回退 Wave 1/2 改动）
- `ui/apple_stocks_ui.html`（仅 `P2-2` 的 `ma7Series` 优先消费 `pt.ma7`，严禁回退 Wave 2 改动）
- `steam_autolister_gui.py`（修改后总行数必须严格 < 400 行且保留全部 10 个核心导出符号）
- `build_exe.py`
- `tests/test_v26_history_cache_fix.py`（仅按规格同步 L333 上限断言至 `<= 400`）
- `tests/test_v30_wave3_pricing_and_runtime.py`（新建，落地规格中的全部单测用例）

## 3. 执行硬约束（零技术债）
- 逐项落地全部 13 项缺陷（`P1-1`, `P1-2`, `P1-3`, `P1-9`, `P1-10`, `P1-11`, `P1-15`, `P2-1`, `P2-2`, `P2-3`, `P2-5`, `P2-8`, `P2-9`），严格按规格中的数学公式与代码块实现，禁止自行简化边界分支。
- 严格遵守 Python 3.8 语法与零外部 pip 依赖。
- 打包前若检测到 `SteamAutoLister.exe` 正在运行，可直接关闭进程后执行 `build_exe.py`。

## 4. 验收门禁与交付格式
完成修改后，在本地依次执行以下全部命令并贴出真实结果：
1. `git diff --stat`（确认仅触碰白名单文件）
2. `"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" -m unittest tests.test_v30_wave3_pricing_and_runtime tests.test_module_architecture tests.test_v26_history_cache_fix tests.test_v29_pricing_calibration tests.test_v24_dota2_support -v`
3. `"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" -m unittest discover -s tests -v`（必须 0 failures, 0 errors）
4. `"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" steam_autolister_gui.py --headless-self-test`（退出码必须为 0）
5. `"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" build_exe.py`（必须成功产出 `dist\SteamAutoLister.exe`）
6. `dist\SteamAutoLister.exe --headless-self-test`（验证无控制台 EXE 退出码为 0 且正确输出 `self_test.log`）

全部通过后，输出中文总结（逐项核销 13 项缺陷 ID + `steam_autolister_gui.py` 精确行数 + EXE 打包路径），并执行独立提交：
`git commit -m "fix(v3.0-wave3): harden pricing math, 14d history decimation, multi-app sync, and packaging"`
```

---

## 五、任务包 4：最终只读总验收提示词（Pre-Merge Final Audit）

> 待 Wave 1、Wave 2、Wave 3 全部提交后，**新开一个只读审核会话（推荐 Codex `-Sandbox read-only` 或 Antigravity）**，直接复制下方代码块：

```text
【只读验收模式：严禁修改任何项目源码或提交代码】

你正在对 SteamAutoFlip v3.0 零技术债修复分支执行最终预合并总验收。请对比基线 `v2.9-pre-v30-baseline..HEAD` 的全部改动，并对照以下基线文档执行硬核审计：
- `AGENTS.md`（全局跨模块底线与第 5 节验收标准）
- `docs/v30_specs/SteamAutoFlip_v2.9_Code_and_Algorithm_Audit_2026-12-15.md`（37 项缺陷原清单）
- `docs/v30_specs/SteamAutoFlip_v3.0_ZeroDebt_Master_Fix_Plan.md`（跨波次衔接与白名单）

## 验收核查 5 大维度（必须逐项查证 `git diff` 与实时命令输出，禁止凭印象通过）

### 1. 37 项缺陷逐条闭环核销
- 检查 `P0-1`～`P0-10`（10 项）、`P1-1`～`P1-18`（18 项）、`P2-1`～`P2-9`（9 项）是否全部真实落地，是否存在“只改了一半”、被后续波次意外覆盖回退（重点复核 5 个共享文件：`src/steam_client.py`、`src/apple_server.py`、`src/buff_sync.py`、`src/models.py`、`ui/apple_stocks_ui.html`）或被静默删掉边界分支的情况。
- 重点抽查跨波次高危衔接点：
  1. `src/steam_client.py:fetch_price_overview` 是否**同时保留** Wave 1 的 CNY 币种强校验与 Wave 3 的 `prefer_median` 参数？
  2. `src/apple_server.py:save_config_dict` 是否**同时保留** Wave 2 的三方密钥防清空/智能解析不覆写 与 Wave 3 的 `preserve_active_breakers=True`？
  3. `src/apple_server.py:fetch_real_inventory` 是否**同时保留** Wave 1 的 `_merge_user_overrides_locked` 与 Wave 3 的 ctx16 `cg.asset_ids = []` + 429 异常保留？
  4. `src/buff_sync.py` 是否**同时保留** Wave 1 的 `RLock`+`_atomic_write_json`、Wave 2 的 `_domain_matches` 与 Wave 3 的中文粘贴匹配/哈希去重？

### 2. 安全与交易底线复核
- 确认 `ui/apple_stocks_ui.html` 与 `DESKTOP_BRIDGE_JS` 中 0 处未转义外部数据 `innerHTML`、0 处 `window.__SAF_CSRF_TOKEN__` 全局暴露、0 处伪造五档挂单墙。
- 确认所有写请求（`POST /market/sellitem/`、`POST /market/removelisting/`）在 429/5xx/超时下 0 重放，且 `outcome_unknown` 100% 落入 `unverified` 锁仓。
- 确认本地 HTTP 服务所有 POST 写接口无条件校验 `X-CSRF-Token`，`Host` 校验拦截空值、`@` 与错误端口。
- 确认无硬编码本机路径、真实凭据、Token 或第三方 pip 依赖混入。

### 3. 架构与工程守卫
- 核实 `steam_autolister_gui.py` 行数严格 `< 400` 且保留 10 个核心导出符号。
- 核实未触碰 `src/tk_legacy_gui.py` 与 `docs/archive/*`，无多余临时文件或未跟踪垃圾文件留在主干。

### 4. 实时运行完整验收门禁（贴出真实命令输出）
1. `"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" -m unittest discover -s tests -v`（核对总用例数 >= 300，必须 0 failures, 0 errors, 0 unexpected skips）
2. `"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" steam_autolister_gui.py --headless-self-test`（退出码 0）
3. 对 `ui/apple_stocks_ui.html` 内联脚本与 `DESKTOP_BRIDGE_JS` 运行 Node 语法检查（0 errors）
4. 检查 `dist\SteamAutoLister.exe --headless-self-test`（退出码 0，确认 EXE 产物与当前源码一致）

### 5. 输出裁决报告（中文，直给结论）
- 开头第一行明确给出最终裁决：**`PASS（可合并发布 v3.0）`** 或 **`REWORK（需返工）`**。
- 附 37 项缺陷核销表（仅异常/未闭环项展开详情；全部通过项合并列出即可，不要刷屏）。
- 若为 `REWORK`，仅列出真实存在的阻断/高危返工清单（精确到 `文件:行号 + 复现原因 + 修复要求`），严禁将纯风格或理论极端假设列为阻断项；若为 `PASS`，顺带给出一份简明 `docs/CURRENT_STATUS.md`（v3.0 条目）与 `NOW.md` 的更新建议草稿。
```
