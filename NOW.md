# Steam AutoFlip 当前开发状态与换窗交接

## 2026-12-19 · main

- 业务基线 `03ac543`，v3.6 流动性分组对照已合入本地 main，未推送、未发布。保留 v3.4 `abdf5a6` 的生产定价。验收见[近三版记录](docs/CURRENT_STATUS.md)。
- 桌面「刷新」旁的「定价复盘」按账号选择开启，默认关闭。未替用户启用或采集真实账号数据。复盘独立于交易台账，失联保留未知，先读[统计口径与匿名示例](docs/PRICING_REPLAY.md)。
- 本次仅主工作树。接续先核对 `git status --short --branch`、`git worktree list` 和 `git log -1 --oneline`。未进行真实交易、实盘收益回测或实际成交校准。
- `12f75a9` 修复待确认、在售、暂挂与待核对时详情建议价误用卖一。保留可售总额与定价算法。519 项通过，打包后未重启桌面实例。验收细节见近三版记录。

## 下一步

1. v3.7 [数据审查与重构范围](docs/PRICING_ROADMAP.md)已明确。先为 `feedback_orders.summarize` 补边界测试，再提取单条挂单状态分类纯函数，保持报告口径。
2. 现有数据缺执行策略、首次在售及批次证据，旧估值不补标签，证据不足时仅显示数据质量提示，不用排队区间代替真实概率。
3. 优先运行 `tests/test_v36_liquidity_review.py`、`tests/test_v34_pricing_quality.py`、`tests/test_v35_pricing_replay.py`、`tests/test_v35_pricing_feedback.py`，跨域回归按[任务路由](PROJECT_INDEX.md)与 [AGENTS.md](AGENTS.md)。
4. 旧交接的 UU 线路与限流恢复后只读同步仍缺实机结论。有现场复核需求时再验证，保留游戏加速，不切换 UU 项目，不改全局代理。

## 工作约束

默认 UU 优先。验收和回滚见 [AGENTS.md 第 5 节](AGENTS.md)。测试或打包时可关闭运行中的 SteamAutoLister.exe。勿把测试文件名前缀当作已发布版本。
