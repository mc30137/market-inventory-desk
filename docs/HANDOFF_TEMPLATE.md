# HANDOFF — <YYYY-MM-DD> <简短英文或中英主题>

> **使用说明**：所有跨 Agent 交接（Web Gemini ↔ DeepSeek 300K ↔ DeepSeek 1M ↔ Antigravity）及单窗口换窗交接统一复制本模板，命名为 `docs/HANDOFF_YYYY-MM-DD_<topic>.md`。任务合入主干并同步 `docs/CURRENT_STATUS.md` 后移入 `docs/archive/`。

## 1. 元信息与任务范围
- **基线版本 / Git Commit**：`v2.7` / `<commit_hash>`
- **上游 Agent → 下游 Agent**：`<例如：Web Gemini → DeepSeek 300K>`
- **任务目标（1~2 句话）**：<清晰说明本次要解决的问题或交付物>
- **不在范围内（防越界）**：<明确本次不要顺手改动的模块或 UI>

## 2. 下游 Agent 最小必读清单（严格按需）
- **必读文件（精确到行号区间）**：
  - `AGENTS.md`（先核对对应任务域硬约束）
  - `<path/to/file.py>`（`L<start>–<end>`：<原因>）
- **严禁读取**：`src/tk_legacy_gui.py`、`docs/archive/*`、<其他无关大文件>
- **预计上下文占用**：`~<XX>k tokens`

## 3. 证据与根因（先事实，后结论）
- **复现路径 / 实测现象**：<日志关键行、HTTP 返回码、JSON 字段实测值>
- **根因定位**：<精确到文件路径 + 函数名 + 触发条件>
- **关联硬约束**：<引用 `AGENTS.md` 第 3 节对应编号，例如「3.C-8 不完整零删除」>

## 4. 改动清单（或待执行规格）
> 若为上游规划交接，此处列出明确改动点与边界条件；若为下游完工交接，列出实际已改文件。

| 文件路径 | 改动符号 / 行号区 | 改动内容与边界条件 | 状态 |
| :--- | :--- | :--- | :---: |
| `src/<module>.py` | `<func_or_class>` | <具体逻辑与防呆点> | `[ ] 待改 / [x] 已改` |
| `tests/test_<name>.py` | `<TestClass>` | <新增/修改的回归用例> | `[ ] 待改 / [x] 已改` |

## 5. 验收命令与实测结果
```bat
:: 最小回归集
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe -m unittest tests.<target_test> -v

:: 全量单测（必过）
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe -m unittest discover -s tests -v

:: 无头自检（必过）
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe steam_autolister_gui.py --headless-self-test
```
- **单测结果**：`<例如：Ran 166 tests in X.Xs — OK>`
- **无头自检**：`<退出码 0 / 关键输出摘要>`
- **实机 / EXE 验收**（若涉及）：`<dist\SteamAutoLister.exe 是否重打包及实测结论>`

## 6. 遗留风险、回滚点与记忆同步检查
- **遗留风险 / 待真机确认项**：<若无可写「无」>
- **Git 回滚点**：`<安全 commit hash 或 tag>`
- **记忆同步核对**：
  - [ ] 是否需要更新 `docs/CURRENT_STATUS.md`？（发版/合入主干必选）
  - [ ] 是否触发 `AGENTS.md` 更新？（新增红线/模块/单测数变化/大文件行数漂移 >15%）
  - [ ] 交接闭环后是否将本文件移入 `docs/archive/`？
