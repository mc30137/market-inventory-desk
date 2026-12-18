# Steam AutoFlip 当前开发状态与换窗交接

## 最新已提交基线（2026-12-19，v3.1–v3.3 + Wave 3）

- 分支 `main`：`736d57e` 已完成 Wave 1–2（**9 个 P0 + 13 个 P1** + Codex 终审 9/9 PASS）；本次已收尾合入 **Wave 3（P2-01、P2-03～P2-08）** 及 Codex 首轮审计 **1 个 P1 + 4 个 P2** 闭环修复。
- 最终全量验收：Python 3.8 全量 **454 项单测通过**（0 failures, 0 errors），源码 `--headless-self-test` 退出码 `0`，前端 JS `node --check`（及可执行 JS/Python 费率一致性）退出码 `0`，`dist/SteamAutoLister.exe`（9.44 MB）无头自检退出码 `0`，`steam_autolister_gui.py` 376 行（< 400 行守卫）。
- 接续工作前先运行 `git status --short` 和 `git worktree list` 确认工作区干净。

## 关键能力与测试覆盖

- **Wave 1–2 + Wave 3 收尾**：前后端统一手续费步长；挂龄绑定当前挂单（直接换挂单 ID 自动重置挂龄，待确认补号保留创建时间）；混合挂单档优先推荐可执行降价单且过滤被底价拦截单；稀疏/密集历史尾点校验（168h/24h）；磁盘与接口全量配置严格数值/布尔校验；批量重挂增量轮询裁剪成功分组并保留未变化上下文；后台异常脱敏告警与签名适配调用。
- **测试集**：`tests/test_v31` ~ `tests/test_v36`（含 `tests/test_v36_p2_wave3_polish.py` 25 项及 `test_v18` 相对 UTC 修复），全仓 454 项回归通过。
- **用户偏好**：默认 UU 优先，保持当前游戏加速，不切换 UU 项目，不改全局代理；打包或测试时若检测到 `SteamAutoLister.exe` 正在运行，可直接关闭进程。
