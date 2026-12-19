# Steam AutoFlip

> **自用说明 / Personal Use Notice**：本项目为个人自用与日常归档的桌面端市场库存估值与挂单辅助工具，按原样提供（as-is），不提供对外分发、托管或技术支持。

面向 CS2 箱子、胶囊与贴纸（同质化商品 `commodity == 1`）的 Steam 倒余额智能定价与批量上架桌面工具。

- [项目规则与验收](AGENTS.md) · [任务与源码索引](PROJECT_INDEX.md)
- [当前工作与换窗交接](NOW.md) · [近三版发布记录](docs/CURRENT_STATUS.md)
- [定价复盘与离线回放](docs/PRICING_REPLAY.md) · [匿名示例](docs/examples/pricing_v35.json)
- [记忆维护协议](docs/MEMORY_PROTOCOL.md) · [定期蒸馏流程](docs/DISTILLATION_SOP.md)

## 核心特性

1. **零手动 Cookie 全自动登录（v1.4）**：只需输入 Steam 账号名与密码，内置 Edge 通过本地 CDP（纯标准库 RFC 6455 WebSocket）自动填表、读取 `HttpOnly` 登录态、自动完成 BUFF Steam OpenID 免密授权，并立即拉取真实库存与 BUFF 买单；下次开机自动后台同步。
2. **Apple Cupertino 浅色极简界面**：基于 Windows 11 原生 WebView2 / Edge `--app` 独立窗口，采用 Apple 股市（Stocks）左右分栏、iOS 绿色圆角自用保留开关、平滑渐变面积走势图及三步傻瓜式账号连接向导。
3. **T+1 / T+14 双策略价格最大化**：结合日均成交流速动态卖单墙、[AetherSwap 断层跳跃模型](https://blog.csdn.net/gitblog_00411/article/details/162039309)、四态行情状态机（连续阴跌 / 连续上涨 / 暴跌后反弹 / 常态震荡）、近 3h 放量防卖飞熔断与金字塔阶梯拆单。
4. **BUFF 免密买单同步**：复用已登录 Steam Cookie 通过 Steam OpenID 自动免密换取 BUFF 会话，低频增量同步 `/api/market/buy_order/history`（前 1～3 页）并按 LIFO 计算多批次加权平均购入成本。
5. **自用记忆黑名单（v1.7）**：只有你亲手拨到「自用保留」的饰品才被永久记住；其余未标记的枪皮、刀、手套、箱子、贴纸一律默认可售。旧版被程序自动锁死的自用列表会在升级时自动清空并保留买价。
6. **批量上架**通过 `POST /api/batch_sell` 逐件调用 Steam `sellitem`。前端轮询进度并展示逐件结果。待确认、在售、暂挂与待核对均阻止重复上架。
7. **低价物品心理底价拦截（v1.5）**：市场最低价低于设定底价时直接跳过，不再把 ¥0.21 的枪皮强行估成 ¥0.50；只有愿意按市场价出售时才生成 T+1 批次。
8. **运行时演示模式已移除（v1.5.1）**：启动即空库存并引导连接真实账号；不再注入 6 款演示饰品，`/api/switch_demo` 已删除。
9. **登录状态持久化（v1.5.1）**：可勾选「记住登录状态」，保存 Steam/BUFF Cookie 与保存时间；下次启动自动恢复并拉取库存，关闭后保存会从磁盘移除 Cookie；Steam 会话 401/403 时会先尝试从 Edge CDP 静默刷新一次。
10. **库存加载状态机（v1.6）**：启动自动同步、手动「拉取真实库存」和向导拉取统一走 `InventorySyncCoordinator`；`/api/state` 暴露 `inventorySync`（`fetching_inventory / fetching_market / ready / error / rate_limited`）与逐品种进度，UI 显示「正在加载」、阶段、耗时并禁用重复拉取。
11. **7 天冷却饰品预估（v1.6）**：`marketable=0` 且仍在交易冷却的饰品不再被 `fetch_inventory_groups()` 丢弃；它们进入独立的 `cooldown_asset_ids`，显示 T+1 / T+14 预估到手余额，但 `sellableQuantity=0`，绝不进入批量上架队列。盘口请求在同步阶段启用快速降级，避免 429 把启动拖到几十分钟。
12. **秒级增量库存同步（v1.7）**：启动先 0.05s 挂载 `inventory_cache.json` 快照，再用 1 次 `/inventory` 做 `assetid` 差集；已卖出直接剔除、未变化复用缓存、冷却到期自动解冻，只有新买进的品种才查价，日常同步约 1 秒完成。UI 区分「⚡ 增量同步库存」与「🔄 全量刷新行情」。
13. **查价提速（v1.7）**：`/market/orderbook` 会话级熔断后 0 秒降级 `priceoverview`，只读请求 5.5s 超时 / 1 次重试 / 0.85~1.25s 节流，写操作维持 1.5~2.2s；修复盘口降级时重复请求 `QueryPriceHistory` 的 Bug。
14. **TurboSync 极速加载（v1.8）**：`QueryPriceHistory` 独立熔断（首个品种探测失败后 0ms 切旧版接口）、增量/全量统一复用 6h 历史曲线、自用饰品跳过 30 天历史、每查完 1 款立即落盘、Steam 域名前 8 次只读 0.35~0.50s 突发窗口（外部比价平台 0ms 直发）、开机 0.1s 即启动增量 Diff。
15. **受到交易保护库存补抓（v1.9）**：CS2 的 7 天交易保护饰品存放在 `contextid=16`，程序会同时拉取 `730/2` 与 `730/16` 并按 `assetid` 去重合并；受保护胶囊/武器箱显示 `🛡️ 受到交易保护` 并给出解冻后 T+1/T+14 预估，永久非卖品自动过滤。
16. **Dota 2 支持与币种强制校验（v2.4）**：盘口/历史返回 USD（`eCurrency=1`）时拒绝并回退 CNY overview，避免美元美分被误当人民币导致价格偏低约 7 倍；Dota 2 资产透传 `appid=570`。
17. **冷启动加速与 429 三级熔断（v2.5）**：`QueryMyListings` 增加 600s 会话熔断与 `fast_mode` 降级；查价分 Tier-1（立即可售，阻塞 READY）与 Tier-2（冷却/自用，后台补价），冷启动由 297.6s 降至 21.4s，稳态增量约 14.8s。
18. **30 天历史缓存修复与日线重构（v2.6）**：`history_fetched_at` 与 `cached_at` 解耦，失败/空/单点/熔断绝不续命；历史曲线分层抽稀使缓存体积下降约 52%；前端按 30 个本地自然日聚合日线，修复 MA7 被误算为 7 小时均线。
19. **挂单状态机与三集合完整对账（v2.7）**：新增 `on_hold` / `unverified`，与 `listed` / `pending_confirmation` 四态永久阻塞重复上架；pending 不再因本地 30 分钟超时被自动取消；`reconcile_active_listings()` 仅在 `complete=True` 时处理远端缺失，429/空结果/解析失败一律零删除并保留上次快照。
20. **启动图标固定到开始屏幕（v2.8）**：「账号向导」内新增「📌 固定到开始屏幕 / 取消固定 / 刷新状态」选项，可在当前用户开始菜单创建 Steam AutoFlip 启动图标并尽力固定到开始屏幕；固定指令在独立 PowerShell 子进程中带硬超时执行，绝不阻塞主程序，被系统拒绝时给出明确的手动步骤。也可用 `--pin-to-start` / `--unpin-from-start` 命令行触发。

21. **定价复盘（v3.5）**在「刷新」旁打开。按账号选择是否记录，查看已核实成交和三套策略的离线报价对照。详见[使用说明](docs/PRICING_REPLAY.md)。

## 快速运行与打包

```bat
:: 源码启动 Apple 极简桌面窗口
python steam_autolister_gui.py

:: 运行全量 191 项单元测试
python -m unittest discover -s tests -v

:: 无头估值与架构自检基线
python steam_autolister_gui.py --headless-self-test

:: 将启动图标固定到 Windows 开始屏幕（或 --unpin-from-start 取消固定）
python steam_autolister_gui.py --pin-to-start

:: 一键编译 dist\SteamAutoLister.exe
build_exe.bat
```
