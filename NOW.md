# Steam AutoFlip 当前开发状态与换窗交接

## 2026-12-19 · main

- v3.7 第六步从干净基线 `cf3d253` 增加[全窗口评审](docs/PRICING_REPLAY.md#v38-评审条件)。六步工程实现完成，全量 569 项通过，已重打包，未启动桌面实例，未推送、未发布。保留 v3.4 `abdf5a6` 的生产定价。验收见[近三版记录](docs/CURRENT_STATUS.md)。
- 桌面「刷新」旁的「定价复盘」按账号选择开启，默认关闭。未替用户启用或采集真实账号数据。复盘独立于交易台账，失联保留未知，先读[统计口径与匿名示例](docs/PRICING_REPLAY.md)。
- 本次仅主工作树。接续先核对 `git status --short --branch`、`git worktree list` 和 `git log -1 --oneline`。未进行真实交易、实盘收益回测或实际成交校准。

## 下一步

1. 源码及 EXE 配置位置均无复盘库。三窗口共 6 组无真实样本，暂缓 v3.8。用户开启采样后按[离线命令](docs/PRICING_REPLAY.md#离线校准命令)预先固定 UTC 日期，达到门槛后按窗口显式注册，留出前瞻观察时间，再用 `--horizon ALL` 复核。门槛未实盘验证，禁止凭合成数据启用交易。
2. 格式 1 至 4 在已开启记录的账号首次采样写入时升级至格式 5，旧成交缺首次核销时间不补填。仅支持旧格式的程序无法读取升级后的复盘库。
3. 优先运行 `tests/test_v37_forward_review.py`、`tests/test_v37_offline_calibration.py`、`tests/test_v37_sample_quality.py`、`tests/test_v37_execution_evidence.py`、`tests/test_v36_liquidity_review.py`，跨域回归按[任务路由](PROJECT_INDEX.md)与 [AGENTS.md](AGENTS.md)。
4. 旧交接的 UU 线路与限流恢复后只读同步仍缺实机结论。有现场复核需求时再验证，保留游戏加速，不切换 UU 项目，不改全局代理。

## 工作约束

默认 UU 优先。验收和回滚见 [AGENTS.md 第 5 节](AGENTS.md)。测试或打包时可关闭运行中的 SteamAutoLister.exe。勿把测试文件名前缀当作已发布版本。
