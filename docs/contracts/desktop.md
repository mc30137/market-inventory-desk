# 桌面入口、生命周期与开始屏幕

[项目规则](../../AGENTS.md) · [任务与回归索引](../../PROJECT_INDEX.md)

## 第 4 条　主入口 Facade 行数与 Re-export 守卫

`tests/test_module_architecture.py`

- `steam_autolister_gui.py` 行数必须严格 **< 400 行**，业务逻辑一律放 `src/*.py`。
- 必须保持 10 个核心符号的恒等 re-export：`AppConfig`, `SteamFeeCalculator`, `SmartPricingEngine`, `PersistenceManager`, `ListedAssetLedger`, `SteamClient`, `BuffOrderSyncClient`, `ListingPatrolMixin`, `AppleDesktopBackend`, `SteamAutoListerApp`。
- `AGENTS.md`、`README.md`、`.gitignore`、`docs/CURRENT_STATUS.md` 四个根目录/文档文件必须存在。

## 第 5 条　Windows 端口隔离与窗口看门狗

`src/apple_server.py`

- 绑定 `DEFAULT_APPLE_PORT (28473)` 前必须 TCP 探活，防 Windows `SO_REUSEADDR` 劫持僵尸实例端口。
- `launch_apple_webview_window` 在 `proc.wait()` 后必须进入 `wait_for_window_lifecycle()` 看门狗循环，防止 `msedge.exe` 启动器秒退误杀本地 HTTP 服务。
- 运行时严禁注入演示库存（`AppleDesktopBackend` 默认 `valuations=[]`, `data_source="empty"`）；`build_demo_valuations()` 仅用于 `--headless-self-test` 和单测。

### 详情建议价

手动指定价优先。非自用且无可售件时，建议价、税后折数与图例按当前策略展示，缺价时依次检查后端参考批次与卖一。不得把本地最低手续费换算出的价格当作缺价参考。自用保留参考标记，低于底价保留拦截提示。展示价不生成可执行批次，不计入可售总额。回归见 `test_v30_wave2_security_frontend.py`。

### 定价复盘

顶部观察窗口同时控制实际挂单、样本质量和报价对照。`formatOfferWindow` 展示 `evidence` 汇总与数据缺口，`renderSampleQuality` 使用后端 `quality` 的计数、门槛及未通过原因。分母为空显示「—」，不能把覆盖率当成成交概率。保留原 `actual` 全期统计。

`renderCohorts` 仅展示 `diagnostics` 的匿名计数、集中度和七日量占比变化。标签限预定义分组，禁止回传样本键和原始记录。打开报告、切换窗口及轮询均不训练或校准模型。

`renderForwardReview` 按版本展示缺口，达标后才展示误差和分箱统计。自动核对默认关闭，开启须确认。`auto_on`、`auto_off`、`stop_shadow` 均校验账号切换序号，停止预测只影响当前窗口。暂停记录时关闭自动核对并移除该账号所有窗口参数。

「刷新」旁的 `btnPricingReview` 打开原生对话框。所有动作经 `postJson` 调用 `POST /api/pricing_feedback`，复用 Host 和 CSRF 校验，响应只含汇总与账号切换序号。开启、暂停、清除、核对历史均校验序号，清除须经界面二次确认。打开和刷新报告只读本地数据，严禁在状态轮询里采样。手动核对仅读取成交历史，遵守限流，不改交易台账。

## 第 12 条　开始屏幕固定零副作用

`src/start_menu.py`

 - 快捷方式只允许写入**当前用户** `%APPDATA%\Microsoft\Windows\Start Menu\Programs`，严禁写 `ProgramData` 全局目录、严禁提权、严禁触碰注册表。
 - `unpin_launch_icon()` **只移除开始屏幕图钉，绝不删除 `.lnk` 文件**（`test_v28_start_menu_pin.py` 强制断言文件仍存在）。
 - 所有 COM 调用必须走独立 `powershell.exe -EncodedCommand` 子进程并带硬超时（创建 25s / 枚举 20s / 动词 15s）；**严禁**在主进程内同步调用 shell 动词（已知部分 Win11 版本 `DoIt()` 会永久阻塞）。
 - `classify_start_verb()` 必须只认「开始 / Start」相关动词，**「固定到任务栏 / Pin to Taskbar」必须返回空**；固定状态一律以「重新枚举动词是否出现 unpin 动词」为准，不得凭 `DoIt()` 返回就宣称成功。
