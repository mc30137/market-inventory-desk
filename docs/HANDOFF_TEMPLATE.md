# HANDOFF — <YYYY-MM-DD> <简短英文或中英主题>

> **使用说明**：所有跨 Agent 交接（Web Gemini ↔ DeepSeek 300K ↔ DeepSeek 1M ↔ Antigravity）及单窗口换窗交接统一复制本模板，命名为 `docs/HANDOFF_YYYY-MM-DD_<topic>.md`。同步 [NOW.md](../NOW.md)，合入且测试通过并按 [维护协议](MEMORY_PROTOCOL.md) 写回结论后移入 `docs/archive/`。

## 1. 元信息与任务范围
- **基线版本 / Git Commit**：`<version>` / `<commit_hash>`
- **上游 Agent → 下游 Agent**：`<例如：Web Gemini → DeepSeek 300K>`
- **任务目标（1~2 句话）**：<清晰说明本次要解决的问题或交付物>
- **不在范围内（防越界）**：<明确本次不要顺手改动的模块或 UI>

## 2. 下游 Agent 最小必读清单（严格按需）
- **必读文件（精确到行号区间）**：
  - [全局规则](../AGENTS.md)、[索引](../PROJECT_INDEX.md) 和对应领域契约
  - `<path/to/file.py>`（`L<start>–<end>`：<原因>）
- **严禁读取**：`src/tk_legacy_gui.py`、`docs/archive/*`、<其他无关大文件>
- **预计上下文占用**：`~<XX>k tokens`

## 3. 证据与根因（先事实，后结论）
- **复现路径 / 实测现象**：<日志关键行、HTTP 返回码、JSON 字段实测值>
- **根因定位**：<精确到文件路径 + 函数名 + 触发条件>
- **关联硬约束**：<引用 分域契约及编号，例如 `docs/contracts/trading.md` 第 8 条>

## 4. 改动清单（或待执行规格）
> 若为上游规划交接，此处列出明确改动点与边界条件；若为下游完工交接，列出实际已改文件。

| 文件路径 | 改动符号 / 行号区 | 改动内容与边界条件 | 状态 |
| :--- | :--- | :--- | :---: |
| `src/<module>.py` | `<func_or_class>` | <具体逻辑与防呆点> | `[ ] 待改 / [x] 已改` |
| `tests/test_<name>.py` | `<TestClass>` | <新增/修改的回归用例> | `[ ] 待改 / [x] 已改` |

## 5. 验收命令与实测结果
按 [全局规则第 5 节](../AGENTS.md) 顺序验证。填写实际命令与结果，未运行时注明原因。

- **单测结果**：`<运行数、通过数、跳过数、失败与错误>`
- **无头自检**：`<退出码 0 / 关键输出摘要>`
- **实机 / EXE 验收**（若涉及）：`<dist\SteamAutoLister.exe 是否重打包及实测结论>`

## 6. 遗留风险、回滚点与记忆同步检查
- **遗留风险 / 待真机确认项**：<若无可写「无」>
- **Git 回滚点**：`<安全 commit hash 或 tag>`
- **记忆同步核对**：
  - [ ] 是否需要更新 `docs/CURRENT_STATUS.md`？（发版/合入主干必选）
  - [ ] 是否同步 `NOW.md`、分域契约、路由与回归集？记录未提交文件、进程与 worktree。
  - [ ] 交接闭环后是否将本文件移入 `docs/archive/`？
