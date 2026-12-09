# Steam AutoFlip — 记忆文件更新与归档协议 (`docs/MEMORY_PROTOCOL.md`)

本协议用于解决多 Agent（Web Gemini / DeepSeek 300K / DeepSeek 1M / Antigravity）协作中的记忆漂移、文件职责重叠与上下文膨胀问题。

---

## 1. 四层记忆职责边界

| 层级 | 文件路径 | 进 Git？ | 核心职责 | 严禁写入的内容 |
| :--- | :--- | :---: | :--- | :--- |
| **L1 长期契约** | `AGENTS.md` | 是 | 任务→文件读取预算表、大文件行号锚点、不可破坏的硬约束、验证命令、Agent 分工 | 逐日流水账、历史已废弃版本的补丁堆栈、具体某次打包的 SHA256 |
| **L2 版本快照** | `docs/CURRENT_STATUS.md` | 是 | **当前线上版本**的核心改动、验收实测、已知限制与待办；仅保留最近 **3 个版本**的精炼摘要 | 超过 3 个版本的老历史明细、完整调试日志、与代码冲突的旧设计草案 |
| **L3 临时交接 / 验收单** | `docs/HANDOFF_YYYY-MM-DD_<topic>.md`<br>`docs/V<X>_<Y>_IMPLEMENTATION_NOTES.md` | 是 | 单次跨 Agent 任务交接（问题证据、根因、改动清单、验收结果）或单版本落地差异说明 | 与本次任务无关的全局规范重写 |
| **L4 本地操作日志** | `.workbuddy/memory/YYYY-MM-DD.md` | **否**（已在 `.gitignore`） | 本机执行流水：备份/git 回滚点哈希、EXE 字节数与 SHA256、本地 `config.json`/`excluded_items.json` 哈希核验、进程占用提示 | **不得**将未同步到 L1/L2 的新架构红线仅留在此处 |

---

## 2. 写入时机与触发条件（谁在什么时候改哪一份）

| 事件触发 | 必须更新的文件 | 具体同步字段 | 责任 Agent |
| :--- | :--- | :--- | :--- |
| **新版本发版 / 主干功能合并** | `docs/CURRENT_STATUS.md`（必更）<br>`docs/V<X>_<Y>_IMPLEMENTATION_NOTES.md`（按需） | 版本号、发布日期、核心改动、新增测试文件与全量通过数、`--headless-self-test` 与 EXE 验收结论 | 本地执行 Agent（DeepSeek 300K / Antigravity） |
| **新增/修改硬约束、新增/拆分 `src/` 模块、新增 `tests/` 文件** | `AGENTS.md` | 第 1 节路由表（含新增单测文件名）、第 3 节对应主题域硬约束、第 5 节全量单测数 | 合入 PR / 提交的本地 Agent |
| **大文件行数漂移超过 ±15% 或关键分段行号错位** | `AGENTS.md` | 第 1 节行数/KB/Token 预算、第 2 节 `apple_server.py` / `apple_stocks_ui.html` 行号锚点 | 发现漂移或完成大重构的 Agent |
| **跨 Agent 交接（如 Web Gemini → DeepSeek，或窗口将满换新窗口）** | `docs/HANDOFF_YYYY-MM-DD_<topic>.md` | 严格按 `docs/HANDOFF_TEMPLATE.md` 填写，注明必读文件与禁止读取文件 | 发起交接的上游 Agent |
| **本地实机打包 / 回滚 / 进程核验** | `.workbuddy/memory/YYYY-MM-DD.md` | git commit 哈希、EXE SHA256、本地 json 完整性核验结果 | 本地执行 Agent |

---

## 3. 失效判定与自动审计口径

任何 Agent 在读取 `AGENTS.md` 或 `docs/CURRENT_STATUS.md` 时，如命中以下任一条件，即判定记忆文件**已过期**，须在本次任务收尾时顺手修复（或提醒用户更新）：

1. **版本错位**：`AGENTS.md` 顶部基线版本号 ≠ `docs/CURRENT_STATUS.md` 顶部版本号。
2. **测试数失真**：`AGENTS.md` 标称全量单测数 ≠ `python -m unittest discover -s tests` 实际运行数，或存在未登记在路由表中的 `tests/test_*.py`。
3. **死链**：`AGENTS.md` 或 `docs/CURRENT_STATUS.md` 引用的任意相对路径在仓库中不存在。
4. **预算失真**：`src/` 或 `ui/` 任意文件实际行数与 `AGENTS.md` 记录偏差超过 **±15%**（或超 200 行）。
5. **补丁堆叠**：`AGENTS.md` 第 3 节再次出现按版本号累加的「vX.Y 补充契约」而非合并到主题域条款中。

> **一键核验脚本建议**（零外部依赖，Python 3.8 标准库即可运行）：在发版前执行 `python -m unittest discover -s tests -v` 并核对测试总数与 `wc -l` / `len(lines)` 是否与 `AGENTS.md` 一致。

---

## 4. `docs/` 与 `docs/archive/` 归档策略（严禁删除历史）

- **永不删除 `docs/archive/`**：归档目录保留历史故障与决策溯源，但**日常开发严禁 Agent 读取**，仅在回溯历史回归或用户显式点名时查阅。
- **单向归档闭环**：当一份 `HANDOFF_*.md` 或 `V*_IMPLEMENTATION_NOTES.md` 对应的改动已合入主干、单测全绿、且核心结论已沉淀进 `AGENTS.md` + `docs/CURRENT_STATUS.md` 后，将其移动至 `docs/archive/`。
- **当前 `docs/` 目录整理结果（v2.7 现状，2026-12-09 已执行）**：
  - **保留在 `docs/` 根目录（4 份）**：
    - `docs/CURRENT_STATUS.md`（L2 当前快照）
    - `docs/MEMORY_PROTOCOL.md`（本协议）
    - `docs/HANDOFF_TEMPLATE.md`（统一交接模板）
    - `docs/V2_7_IMPLEMENTATION_NOTES.md`（当前最新版本的验收详单，待 v2.8 发版后再归档）
  - **已移入 `docs/archive/`（2026-12-09 归档，git mv 零删除）**：
    - `docs/archive/V1_6_IMPLEMENTATION_NOTES.md`
    - `docs/archive/LOCAL_AGENT_HANDOFF_v2.2.md`
    - `docs/archive/GEMINI_HANDOFF_2026-12-07_inventory_loading_429.md`
    - `docs/archive/HANDOFF_2026-12-08_MarketListingStateIncident.md`
    - `docs/archive/HANDOFF_2026-12-09_AgentMemoryStandardization.md`
  - **引用纪律**：任何文档引用归档文件时必须写 `docs/archive/<name>.md` 完整路径；`AGENTS.md` 与 `docs/CURRENT_STATUS.md` 原则上不引用归档文件，避免死链。

---

## 5. 异构 Agent 入口收敛方案（Single Source of Truth）

不同 IDE / CLI 工具会自动加载各自的根目录指令文件。为防止同一套规则散落多处导致漂移，本仓库采用**薄指针收敛**模式：

| 入口文件 | 适用工具 | 维护策略 |
| :--- | :--- | :--- |
| `AGENTS.md` | Codex / OpenAI 系 / WorkBuddy / 通用多 Agent | **唯一事实来源（SSOT）**，承载全部路由、预算与硬约束 |
| `CLAUDE.md` | Claude Code / Anthropic 系 | ≤15 行薄指针，强制先读 `AGENTS.md` 并按任务域选读文件 |
| `.cursor/rules/steam-autoflip.mdc` | Cursor / Windsurf 系 | ≤15 行薄指针（`alwaysApply: true`），强制先读 `AGENTS.md` |

**硬性禁止**：不得在 `CLAUDE.md` 或 `.cursor/rules/*` 中复制粘贴红线列表、模块行数或单测数量；一切变更只改 `AGENTS.md`。
