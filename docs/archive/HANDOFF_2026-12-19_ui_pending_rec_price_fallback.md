# HANDOFF — 2026-12-19 UI Pending/Listed Recommended Price Fallback

> **使用说明**：所有跨 Agent 交接（Web Gemini ↔ DeepSeek 300K ↔ DeepSeek 1M ↔ Antigravity）及单窗口换窗交接统一复制本模板，命名为 `docs/HANDOFF_YYYY-MM-DD_<topic>.md`。同步 [NOW.md](../NOW.md)，合入且测试通过并按 [维护协议](MEMORY_PROTOCOL.md) 写回结论后移入 `docs/archive/`。

## 1. 元信息与任务范围
- **基线版本 / Git Commit**：`v3.6` 业务基线 `03ac543` / 当前文档头 `dd2ae0a`（本地 `main`）
- **上游 Agent → 下游 Agent**：Antigravity (定位交接) → 下一窗口 Agent
- **任务目标（1~2 句话）**：修复 Apple 详情页在「全部待确认 / 已挂市场（`sellableQty === 0` 且非纯冷却）」状态下，右上角「建议买家价」、折数胶囊与图例「T+1/T+14/截止日建议卖价」错误回退为 `item.ask1`（卖一价）而不是当前策略定价（`t1Buyer` / `t14Buyer` / `deadlineBuyer`）的前端显示不一致 Bug，并补齐前端静态/行为回归单测。
- **不在范围内（防越界）**：**不修改** `src/pricing.py` 定价参数、`limit_upside` 低置信度保护规则、顶部 KPI 统计口径（`sellableQty === 0` 时预计可换总净余额仍须保持 `¥0.00`）、后端上架/对账逻辑或旧 Tk 界面。

## 2. 下游 Agent 最小必读清单（严格按需）
- **必读文件（精确到行号区间）**：
  - [全局规则](../AGENTS.md)、[索引](../PROJECT_INDEX.md)、[桌面契约](contracts/desktop.md)、[交易契约](contracts/trading.md)
  - `ui/apple_stocks_ui.html`（`L1540–1700`：`buildPyramidBatches`、`getCooldownForecast`、`getItemValuationSummary`；`L3613–3700`：`renderDetailPanel` 详情价与折数计算；`L3799–3825`：`renderMarketOrderTiersAndLegend`）。改前先搜 `unitBuyer` 与 `activeRecBuyer` 所有引用点。
- **严禁读取**：`src/tk_legacy_gui.py`、`docs/archive/*`、`src/apple_server.py` 整文件、`ui/apple_stocks_ui.html` 整文件
- **预计上下文占用**：`~15k tokens`

## 3. 证据与根因（先事实，后结论）
- **复现路径 / 实测现象**：
  - 以实测「阿努比斯收藏包」为例：10 件全部处于「待确认」（背包可用 0 件、`sellableQty = 0`、`myPendingCnt = 10`、`cooldownQty = 0`），当前策略为 `T+1`。
  - 实时盘口卖一 `ask1 = ¥13.86`（税后 `¥12.06`），算法实际输出 `t1Buyer = ¥13.99`（税后 `¥12.18`）。
  - 结果左侧列表、图表蓝线与待确认挂单均显示 `¥13.99 / ¥12.18 / 8.08折`，但右上角 `#detailBuyerPrice`、`#detailRatioPill` 与图例 `#legendRecSellPill` 错误显示 `¥13.86 / ¥12.06 / 8.16折`。
- **根因定位**：
  1. `ui/apple_stocks_ui.html` L1683（`getItemValuationSummary`）：`const unitBuyer = batches[0] ? batches[0].buyerYuan : item.ask1;` —— 当 `sellableQty === 0` 时非参考 `batches` 为 `[]`，`v.unitBuyer` 直接回退为 `item.ask1`（¥13.86）。
  2. `ui/apple_stocks_ui.html` L3668–3670（`renderDetailPanel`）：`activeRecBuyer` 仅对 `item.isMarketWatch || cooldownOnly` 分支取 `v.cooldown.activeBuyer`（即按当前策略取 `t1Buyer` / `t14Buyer` / `deadlineBuyer`），漏掉了「全部待确认 / 全部已挂市场 / 全部暂挂 / 全部待核对（`v.sellableQty <= 0` 且 `ledgerOpenCnt > 0`）」场景，直接走了 `v.unitBuyer`（即回退后的 `item.ask1`）。
- **同期已核实的非 Bug 项（防下游误改算法）**：
  - **T+1 算出 `¥13.99`（而非旧版 `¥14.16+`）为预期行为**：v3.0 起 `RALLY` 卖单墙由晚间吞吐 45% 收紧到 28%（前 40 件卡位 ¥13.99），且因 `ask1 (13.86) < vwap_24h * 0.99 (13.99)` 触发 `live_not_slipping = False`，关闭了历史 `p65_24h`（¥14.16）向上抬价（见 `src/pricing.py` L422–441）。
  - **T+14 同样压平为 `¥13.99` 且取消阶梯拆单为 v3.4 `limit_upside` 预期保护**：当时历史接口未刷新成功，`history_status = "unavailable"`，系统按契约禁止上涨/反弹外推与阶梯溢价（见 `src/models.py` L484–498、L1278 及 `src/pricing.py` L491–493）；历史刷新恢复 `sufficient` 后会自动恢复。
- **关联硬约束**：`docs/contracts/trading.md` 第 7 条（v3.4 低置信度保护不得放开）、`docs/contracts/desktop.md`（前端展示与后端策略口径一致、不改可售 KPI 统计）。

## 4. 改动清单（或待执行规格）
> 若为上游规划交接，此处列出明确改动点与边界条件；若为下游完工交接，列出实际已改文件。

| 文件路径 | 改动符号 / 行号区 | 改动内容与边界条件 | 状态 |
| :--- | :--- | :--- | :---: |
| `ui/apple_stocks_ui.html` | `renderDetailPanel`（L3667–3689）及检查 `getItemValuationSummary`（L1676–1698）全部调用点 | 当 `v.sellableQty <= 0`（含全部待确认 / 在售 / 暂挂 / 待核对）且非 `excludedSelfUse` 时，`activeRecBuyer` 优先取当前策略建议价 `v.cooldown.activeBuyer > 0 ? v.cooldown.activeBuyer : (refV.unitBuyer || v.unitBuyer)`（仍保留 `overrideBuyer` 最高优先级与 `ask1` 兜底）；保持 `v.totalNet === 0` / `v.sellableQty === 0` 不变，避免影响顶部 KPI「预计可换总净余额」。核对 `T+1`、`T+14`、`DEADLINE` 三策略及 `excludedSelfUse`、`belowReservation`、`cooldownOnly`、`isMarketWatch` 边界。 | `[ ] 待改` |
| `tests/test_v30_wave2_security_frontend.py` | 新增/补充前端回归用例 | 覆盖 `sellableQty === 0`（全部待确认/已挂单）时 `renderDetailPanel` 不回退到 `ask1` 而采用策略建议价，且不改变可售总额。 | `[ ] 待改` |

## 5. 验收命令与实测结果
按 [全局规则第 5 节](../AGENTS.md) 顺序验证。本次仅完成问题定位与交接文档编写，未修改业务代码，因此本轮未运行测试与打包。

下游修复后依次执行：
1. 最小回归集：
   `"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" -m unittest tests/test_v21_market_explorer_and_chart.py tests/test_v27_listing_state_safety.py tests/test_v30_wave2_security_frontend.py tests/test_v36_p2_wave3_polish.py -v`
2. 全量单元测试（0 failures, 0 errors）：
   `"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" -m unittest discover -s tests -v`
3. 无头估值与架构自检：
   `"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" steam_autolister_gui.py --headless-self-test`
4. 重打包 EXE：
   `"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" build_exe.py`

- **单测结果**：未运行（仅文档交接，未改代码）
- **无头自检**：未运行（仅文档交接，未改代码）
- **实机 / EXE 验收**（若涉及）：未运行（仅文档交接，未改代码）

## 6. 遗留风险、回滚点与记忆同步检查
- **遗留风险 / 待真机确认项**：修改前需用 `Select-String` 检查 `unitBuyer` 在 `ui/apple_stocks_ui.html` 的所有引用，避免影响总计 KPI 或批量上架预览。
- **Git 回滚点**：`dd2ae0a`（本次交接前干净基线，建议下游先确认 `git status`）。
- **记忆同步核对**：
  - [ ] 是否需要更新 `docs/CURRENT_STATUS.md`？（发版/合入主干必选）
  - [ ] 是否同步 `NOW.md`、分域契约、路由与回归集？记录未提交文件、进程与 worktree。
  - [ ] 交接闭环后是否将本文件移入 `docs/archive/`？
