# Steam AutoFlip — Agent 入口指针 (`CLAUDE.md`)

本仓库的多 Agent 协作规范、任务路由表、文件读取预算、不可破坏的硬约束与验收命令全部以根目录 **`AGENTS.md`** 为唯一事实来源（SSOT）。

执行任何读取或修改前，请按以下顺序操作：
1. 先阅读 `AGENTS.md` 第 1 节「任务路由与文件读取预算表」，**仅读取与当前任务域直接相关的文件**。
2. 读取 `src/apple_server.py`（4,520 行）或 `ui/apple_stocks_ui.html`（3,670 行）时，先查 `AGENTS.md` 第 2 节行号锚点分段读取，严禁整文件读入。
3. 严禁读取 `src/tk_legacy_gui.py` 与 `docs/archive/*`（除非用户明确要求）。
4. 修改完成后按 `AGENTS.md` 第 5 节执行对应单测、全量单测与 `--headless-self-test`，并按 `docs/MEMORY_PROTOCOL.md` 判断是否同步记忆文档。
