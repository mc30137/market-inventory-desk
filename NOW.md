# Steam AutoFlip 当前开发状态与换窗交接

## 当前基线（2026-12-16）

- 分支 `main`，已完成 **v3.0** 零技术债全量加固、返工与 Codex `gpt-6.3-astra` 独立审计 19 项闭环，并打本地标签 `v3.0`。
- 最近发布记录见 [v3.0](docs/CURRENT_STATUS.md)：全量 **322 项单测通过**（0 failures, 0 errors, 0 skips），`--headless-self-test` 退出码 `0`，Node `v20.18.1 --check` 0 errors，`dist/SteamAutoLister.exe`（9.27 MB）无头自检退出码 `0`，`steam_autolister_gui.py` 376 行（< 400 行守卫）。
- 接续工作前先运行 `git status --short` 和 `git worktree list` 确认工作区干净。

## 本轮归档内容

- **Wave 1–3 + Rework + Codex 审计闭环**：覆盖原 37 项审计缺陷与 Codex 新增 19 项（`quote_is_placeholder` 禁售、切号代数隔离 `inventory_sync`/`batch_coordinator`、自用/台账损坏禁发单、`steamRefresh_steam` 拒绝入库、`ListedAssetLedger` 按 `steam_id` 隔离、`2xx` 缺 `success` 落 `unverified`、`patrol_enabled` 持久化与前端预览/执行一致）。
- **文档与测试归档**：纳入 v2.9 契约体系（`AGENTS.md`、`PROJECT_INDEX.md`、`docs/contracts/`、`docs/v30_specs/`）及 `tests/test_v29_*.py`、`tests/test_v30_*.py`。
- **用户偏好**：默认 UU 优先，保持当前游戏加速，不切换 UU 项目，不改全局代理；打包或测试时若检测到 `SteamAutoLister.exe` 正在运行，可直接关闭进程。

## 后续核对

- Windows 大版本更新后复测开始屏幕固定、取消及策略限制下的手动提示，检查 `classify_start_verb` 与动词复核结果。
- 如需同步远程仓，请先确认远程分支权限后再执行 `git push`。
