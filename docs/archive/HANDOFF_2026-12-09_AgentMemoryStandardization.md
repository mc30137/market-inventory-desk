# HANDOFF — 2026-12-09 AgentMemoryStandardization

> **使用说明**：本文件按新版 `docs/HANDOFF_TEMPLATE.md` 编写，用于指导本地 Agent 将标准化记忆文件包落盘至 `Steam AutoFlip` 仓库。任务闭环并提交 git 后，请将本文件归档至 `docs/archive/`（严禁删除）。

## 1. 元信息与任务范围
- **基线版本**：`v2.7`（2026-12-08）
- **上游 Agent → 下游 Agent**：Web Gemini → 本地 Agent（DeepSeek 300K / WorkBuddy）
- **任务目标**：将已打包的 `SteamAutoFlip_AgentMemory_Standardized_v2.7.zip` 中的 6 份标准化记忆文件落盘到项目根目录，将 `docs/` 下 4 份已闭环的历史文档移入 `docs/archive/`，完成架构守卫与全量单测验收并做一次干净的 git commit。
- **不在范围内（防越界）**：
  - **严禁**修改任何 `src/*.py`、`ui/*`、`tests/*`、`steam_autolister_gui.py`、`build_exe.py` 或 `steam_autolister.spec`。
  - **严禁**触碰、覆盖或提交任何本地运行态 `.json`（`config.json`、`excluded_items.json`、`inventory_cache.json`、`purchase_ledger.json`、`listed_assets.json`）。
  - 本次零源码变更，**无需**重新打包 `dist\SteamAutoLister.exe`。

## 2. 下游 Agent 最小必读清单（严格按需）
- **必读文件**：
  - 本交接文件（`HANDOFF_2026-12-09_AgentMemoryStandardization.md`）
  - `tests/test_module_architecture.py`（61 行：核对根目录文档存在性断言）
  - 解包后的 `AGENTS.md`（146 行）与 `docs/MEMORY_PROTOCOL.md`（72 行）
- **严禁读取**：`src/*`、`ui/*`、`docs/archive/*`（本次无代码改动，禁止消耗上下文读取源码与历史归档）。
- **预计上下文占用**：`~10k tokens`

## 3. 背景与已核实依据
- 原 `AGENTS.md` 滞留在 v1.9：单测数量写 83（实际 21 个文件 / 166 个 `def test_`）、模块行数全部过时（如 `src/apple_server.py` 实测 4,520 行、`ui/apple_stocks_ui.html` 实测 3,670 行）、存在死链 `docs/GEMINI_HANDOFF_2026-12-03.md`，且四层记忆文档职责重叠。
- 新包已基于 v2.7 源码与 166 项单测重新校准：覆盖全部 21 个测试文件路由、为 `src/apple_server.py` 与 `ui/apple_stocks_ui.html` 增加分段行号锚点、收敛 `CLAUDE.md` 与 `.cursor/rules/steam-autoflip.mdc` 为指向 `AGENTS.md` 的薄指针，并校验零死链。
- 关联硬约束：`tests/test_module_architecture.py` 强制要求 `AGENTS.md`、`README.md`、`.gitignore`、`docs/CURRENT_STATUS.md` 均存在；按既有约定，升级前先确认 `git status` 干净，用 git commit 作回滚点，不再复制目录备份。

## 4. 执行步骤与改动清单

### Step 1：操作前检查
1. 确认工作区干净：`git status`（若存在未提交的业务改动，先汇报用户决定是否单独提交，再继续）。
2. 记录当前 HEAD 作为回滚点：`git rev-parse --short HEAD`。

### Step 2：解压落盘 6 份标准化记忆文件
将 `SteamAutoFlip_AgentMemory_Standardized_v2.7.zip` 解压覆盖到项目根目录（包内不含任何 `.json` 或源码文件），核对以下 6 个文件到位：

| 文件路径 | 操作类型 | 说明 | 状态 |
| :--- | :--- | :--- | :---: |
| `AGENTS.md` | 覆盖 | v2.7 唯一事实来源（SSOT）：任务路由预算表、大文件行号锚点、11 条硬约束、验收命令 | `[ ]` |
| `CLAUDE.md` | 新增 | Claude Code / 通用 Agent 薄指针入口（指向 `AGENTS.md`） | `[ ]` |
| `.cursor/rules/steam-autoflip.mdc` | 新增 | Cursor / Windsurf 薄指针规则（`alwaysApply: true`，指向 `AGENTS.md`） | `[ ]` |
| `docs/CURRENT_STATUS.md` | 覆盖 | 滚动 3 版窗口（v2.7 当前态 + v2.6/v2.5 精炼摘要） | `[ ]` |
| `docs/MEMORY_PROTOCOL.md` | 新增 | 四层记忆写入时机、失效判定、归档策略与异构入口收敛规则 | `[ ]` |
| `docs/HANDOFF_TEMPLATE.md` | 新增 | 统一跨 Agent 交接模板 | `[ ]` |

### Step 3：归档 `docs/` 下已闭环旧文档（只移动，严禁删除）
```bat
git mv docs/V1_6_IMPLEMENTATION_NOTES.md docs/archive/V1_6_IMPLEMENTATION_NOTES.md
git mv docs/LOCAL_AGENT_HANDOFF_v2.2.md docs/archive/LOCAL_AGENT_HANDOFF_v2.2.md
git mv docs/GEMINI_HANDOFF_2026-12-07_inventory_loading_429.md docs/archive/GEMINI_HANDOFF_2026-12-07_inventory_loading_429.md
git mv docs/HANDOFF_2026-12-08_MarketListingStateIncident.md docs/archive/HANDOFF_2026-12-08_MarketListingStateIncident.md
```
- **保留不动**：`docs/V2_7_IMPLEMENTATION_NOTES.md` 继续留在 `docs/` 根目录作为当前最新版本详单，待 v2.8 发版后再归档。
- **可选处理**：若根目录存在临时说明文件 `GEMINI_BRIEF_AGENT_MEMORY.md`，可一并 `git mv` 至 `docs/archive/`（不要直接删除）。

### Step 4：检查暂存区并提交
1. 运行 `git status`，确认变更仅限上述文档与规则文件，**不含**任何 `.json`、`*.zip`、`dist/` 或 `.workbuddy/`。
2. 验收全部通过后提交：
```bat
git add AGENTS.md CLAUDE.md .cursor/rules/steam-autoflip.mdc docs/
git commit -m "docs: standardize multi-agent memory files and context routing for v2.7"
```
3. 在本地 `.workbuddy/memory/2026-12-09.md` 中简记本次提交哈希与验收结果。

## 5. 验收命令与通过标准
```bat
:: 1. 架构与文档存在性守卫（必须 3/3 OK）
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe -m unittest tests.test_module_architecture -v

:: 2. 全量单测（必须 166 tests OK，0 failures, 0 errors）
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe -m unittest discover -s tests -v

:: 3. 无头自检基线（必须退出码 0）
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe steam_autolister_gui.py --headless-self-test
```
- **单测结果**：`<执行后填写>`
- **无头自检**：`<执行后填写>`
- **本地敏感配置核验**：确认 `config.json` 与 `excluded_items.json` 未被修改或纳入 git。

## 6. 遗留风险、回滚点与记忆同步检查
- **遗留风险**：无代码变更风险；若本地仓库未启用 `.cursor/` 目录，新增 `.cursor/rules/steam-autoflip.mdc` 不影响 Python 运行与 PyInstaller 打包。
- **Git 回滚点**：`<Step 1 记录的操作前 HEAD commit hash>`
- **记忆同步核对**：
  - [ ] `docs/CURRENT_STATUS.md` 与 `AGENTS.md` 版本号一致（均为 `v2.7`）
  - [ ] `docs/archive/` 原有历史文件完整保留，未做任何删除
  - [ ] 任务闭环后将本交接文件归档至 `docs/archive/HANDOFF_2026-12-09_AgentMemoryStandardization.md`
