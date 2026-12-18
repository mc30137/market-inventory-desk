# Steam AutoFlip 当前开发状态与换窗交接

## 2026-12-19 · main

- 业务代码基线 `abdf5a6`，v3.4 定价专项已在本地合入，未发布。计划提交 `576293d`，离线测试隔离 `f928a4d`。验收见[版本记录](docs/CURRENT_STATUS.md)，三组修复前后对照见[开发计划](docs/PRICING_ROADMAP.md)。
- 接续先核对 `git status --short --branch`、`git worktree list` 和 `git log -1 --oneline`。本次仅主工作树，代码提交后已核对干净。未进行真实交易、实际成交校准或实盘收益回测。
- 旧测试中的 SSL 资源警告已在隔离钱包查询与后台同步后消失。带网络监测的全量复测未观测到外网连接尝试。新增交易测试均使用合成行情或模拟客户端。

## 下一步

1. 下个建议阶段为 v3.5 离线回放与成交反馈，尚未启动。冻结 v3.4 为对照，先确定可用观测数据、成交状态和未售样本处理，再比较策略。保留 v3.4 的保守默认值，勿把报价变动记为真实收益。
2. 定价复查优先运行 `tests/test_v34_pricing_quality.py`，跨域回归按[任务路由](PROJECT_INDEX.md)与 [AGENTS.md](AGENTS.md)。
3. 旧交接的 UU 线路与限流恢复后只读同步仍缺实机结论。有现场复核需求时再验证，保留游戏加速，不切换 UU 项目，不改全局代理。

## 工作约束

默认 UU 优先。验收和回滚见 [AGENTS.md 第 5 节](AGENTS.md)。测试或打包时可关闭运行中的 SteamAutoLister.exe。勿把测试文件名前缀当作已发布版本。
