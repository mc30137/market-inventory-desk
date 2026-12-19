# Steam AutoFlip 当前开发状态与换窗交接

## 2026-12-19 · main

- v3.7 第二步从干净基线 `2472a20` 增加[首次在售、执行价和匿名批次证据](docs/PRICING_REPLAY.md#v37-首次在售与实际窗口)。全量 532 项通过，已重打包，未启动桌面实例，未推送、未发布。保留 v3.4 `abdf5a6` 的生产定价。验收见[近三版记录](docs/CURRENT_STATUS.md)。
- 桌面「刷新」旁的「定价复盘」按账号选择开启，默认关闭。未替用户启用或采集真实账号数据。复盘独立于交易台账，失联保留未知，先读[统计口径与匿名示例](docs/PRICING_REPLAY.md)。
- 本次仅主工作树。接续先核对 `git status --short --branch`、`git worktree list` 和 `git log -1 --oneline`。未进行真实交易、实盘收益回测或实际成交校准。

## 下一步

1. 按 v3.7 [开发计划](docs/PRICING_ROADMAP.md)评估实际窗口样本覆盖和批次完整性。现有批次仅覆盖已记录尝试，不能推算整批成交概率。未执行候选仅比较报价。
2. 格式 1 复盘库首次开启状态下采样写入才升级至格式 2，旧记录不补标签。仅支持格式 1 的旧版无法读取升级后的复盘库。
3. 优先运行 `tests/test_v37_execution_evidence.py`、`tests/test_v35_pricing_feedback.py`、`tests/test_v32_batch_relist_progress.py`、`tests/test_v29_listing_schema_and_ctx16_fix.py`，跨域回归按[任务路由](PROJECT_INDEX.md)与 [AGENTS.md](AGENTS.md)。
4. 旧交接的 UU 线路与限流恢复后只读同步仍缺实机结论。有现场复核需求时再验证，保留游戏加速，不切换 UU 项目，不改全局代理。

## 工作约束

默认 UU 优先。验收和回滚见 [AGENTS.md 第 5 节](AGENTS.md)。测试或打包时可关闭运行中的 SteamAutoLister.exe。勿把测试文件名前缀当作已发布版本。
