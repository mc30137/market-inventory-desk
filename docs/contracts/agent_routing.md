# 多 Agent 协作与交接

[项目规则](../../AGENTS.md) · [任务与回归索引](../../PROJECT_INDEX.md)

1. **Web Gemini（配额充足 — 架构师与算法/根因引擎）**：负责定价模型、状态机设计、复杂 Bug 根因定位与规格书（Markdown）；输出代码片段必须在代码块上方标注完整相对路径（如 `src/pricing.py`）。
2. **DeepSeek 300K（配额充足 — 本地主力开发）**：负责模块代码落地、常规前端交互与单测补齐；并行特性使用独立 `git worktree` 隔离；每完成 2~3 个功能点或触发上下文压缩前，须更新 `NOW.md`，按 `docs/HANDOFF_TEMPLATE.md` 交接并开新窗口。
3. **DeepSeek 1M（中等配额 — 全局审计与日志分析）**：仅用于跨模块依赖扫描、大体积实盘日志分析或全仓一致性审计。
4. **Antigravity（配额稀缺 — 实机验收与高价值把关）**：**严禁**用于写样板代码或读历史归档；仅用于 Windows 11 真号 Cookie 联调、`dist\SteamAutoLister.exe` 实机验收与合并前阻塞级 Code Review。
