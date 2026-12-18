# Steam AutoFlip 当前开发状态与换窗交接

## 当前基线（2026-12-19，Wave 1 + Wave 2 闭环通过）

- 分支 `main`，已完成 v3.1/v3.2 滞销降价、批量重挂进度与 Wave 1–2 全部 **9 个 P0 + 13 个 P1** 加固及恢复机制，并通过 Codex `gpt-6.3-astra` 独立只读终审 **9/9 PASS**。
- 验收基线：全量 Python 3.8 **429 项单测通过**（0 failures, 0 errors），`--headless-self-test` 退出码 `0`，前端 JS `node --check` 退出码 `0`，`dist/SteamAutoLister.exe`（9.43 MB）无头自检退出码 `0`，`steam_autolister_gui.py` 376 行（< 400 行守卫）。
- 接续工作前先运行 `git status --short` 和 `git worktree list` 确认工作区干净。

## 本轮归档内容

- **核心交易与恢复加固**：强制真实实时盘口与有效时间戳校验（巡检与批量重挂双门禁）；账号与生命周期强隔离（切号保持旧 worker 执行互斥锁至退出、`relist_journal` 落盘与三写路径拦截）；写响应拒绝重复 JSON 键、严格信封校验及 429 刹车与 `outcome_unknown` 解耦；跨页三分类总数一致性与错误诊断保留；前端 `interruptedRelistCount` 状态透传与提醒。
- **新增测试集**：`tests/test_v31` ~ `tests/test_v35` 覆盖滞销降价、批量重挂确认、P0 底线、Wave 2A/2B 恢复与对抗边界用例。
- **用户偏好**：默认 UU 优先，保持当前游戏加速，不切换 UU 项目，不改全局代理；打包或测试时若检测到 `SteamAutoLister.exe` 正在运行，可直接关闭进程。

## 下一步计划（Wave 3）

- 清理剩余 P2 项（`P2-01`、`P2-03`~`P2-08`：小货币最小阶梯同步、生命周期绑定估计挂龄、分档滞销区间价、稀疏历史尾端校验、配置严格校验、增量状态轮询与异常/重试收敛）并更新发版记录。
