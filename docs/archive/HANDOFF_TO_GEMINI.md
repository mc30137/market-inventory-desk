# Steam AutoFlip — 本地落地状态与待规划问题清单

> 交给网页端 Gemini 的输入材料。本文档由本地执行 Agent 在完成 `local_agent_handoff.md` 的
> A/B/C 三项任务后撰写，目的是把**已做成的部分**、**环境约束**和**尚未决策的设计问题**一次说清，
> 以便规划后续开发路线。
>
> 工程根目录：`D:\Agent Workspace\Steam AutoFlip`
> 当前版本：v1.0（可运行、可打包、18 项测试全绿）
> 日期：2026-12-03

---

## 1. 工程文件清单（现状）

| 文件 | 角色 | 状态 |
| :--- | :--- | :--- |
| `steam_autolister_gui.py` | 主程序（GUI + 定价引擎 + Steam 客户端 + 持久化），约 2450 行，零第三方依赖 | 可用，含 2 处本地补丁（见 §3） |
| `dist/SteamAutoLister.exe` | PyInstaller 单文件产物，8.12 MB，windowed（无黑框），tkinter/tcl8.6 已入包 | 已实机启动验证 |
| `steam_autolister.spec` | 打包配置（onefile、excludes 掉 numpy/pandas/PIL/Qt） | 可用 |
| `build_exe.bat` | 双击一键打包（自检 → 装 PyInstaller → 编译 → 校验） | 可用 |
| `build_exe.py` | 打包驱动器：自动挑选**带 tkinter** 的解释器再编译 | 新增，见 §3 |
| `tests/test_gui_smoke.py` | 手续费反推 / 折数契约 / 持久化 / 真实 Tk 窗口与图表渲染 | 7 项全绿 |
| `tests/test_listing_patrol.py` | 巡检撤单模块的离线单测（假客户端，不发真实请求） | 11 项全绿 |
| `src/listing_patrol_mixin.py` | 在售挂单读取 + 撤单 + `patrol_decision()` 纯函数 | 已写，**未接入 UI**（见 Q3） |

运行方式：

```bash
# 源码启动 GUI
python steam_autolister_gui.py
# 无头数据自检（不需要显示器）
python steam_autolister_gui.py --headless-self-test
# 全量单测
python -m unittest discover -s tests -v
# 重新打包
build_exe.bat
```

自检基线输出（可用于回归对拍）：3 个可售品种 / 2 个自用排除 / 1 个防卖飞锁仓，
T+1 净余额 ¥585.28（6.92 折），T+14 净余额 ¥595.67（6.80 折）。

---

## 2. 本地环境事实（会直接影响你的规划）

1. **本机默认 `python` 是 3.13 且没有 `tkinter`**。GUI 必须用
   `C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe`（3.8.2 + Tk 8.6 +
   PyInstaller 6.22.3）。所以任何"加依赖"的规划，都要先确认 3.8 兼容性；
   `build_exe.py` 已经把这个坑自动化掉了。
2. **Windows 控制台是 GBK（cp936）**。自检输出里的 `•`/`¥` 在 cp936 控制台原本会抛
   `UnicodeEncodeError`，build 流水线会因此假失败（已修，见 §3）。
3. 本机安全策略禁止 `Add-Type` / `Reflection.Assembly`，**无法脚本截屏**，
   因此 DPI/视觉验收（125%/150%/200% 缩放下卡片与走势图是否截断）仍需人工目测。
4. `defender`/SmartScreen：exe 无签名、无图标、无版本资源，首次运行会有"未知发布者"提示。

---

## 3. 相对云端基线的改动（仅 3 处，均可回滚）

1. **frozen 时锚定工作目录**：`main()` 中 `sys.frozen` 为真时 `os.chdir(exe 所在目录)`，
   保证双击启动时 `config.json` / `excluded_items.json` / `item_nameid_cache.json`
   始终读写同一份（对应交接文档 D4 的要求）。
2. **自检输出降级**：新增 `_self_test_stream()`。控制台模式下把 stdout 的
   `errors` 放宽为 `replace`（GBK 下 `•` 变 `?`，中文不受影响）；windowed exe
   （`sys.stdout is None`）下改为写同目录 `self_test.log`。
   *原因：修补前 windowed exe 带 `--headless-self-test` 参数会静默挂住并弹不可见的
   traceback 对话框。*
3. **spec 的 `PROJECT_ROOT`** 改用 `SPECPATH`（原写法多 dirname 了一层，导致
   `script ... not found`，打包直接失败）。

---

## 4. 待规划的问题清单（请重点看这里）

### Q1 🔴 自用饰品可能被误卖（最高优先级）

`SteamClient.fetch_inventory_groups()` 里的默认排除逻辑：

```python
default_excluded = (m_hash in excluded_set) if excluded_set else (not is_box_or_sticker)
```

一旦 `excluded_items.json` 非空（用户点过一次"自用保留"或改过任何单价就会写盘），
**之后新进库存的刀/枪皮不再走"非箱子/贴纸即默认排除"的兜底**，会被当成"参与出售"，
进而按 6~8 折的价格真的挂到市场。

- 影响：真金白银的自用饰品被低价卖掉，属于不可逆损失。
- 根因：持久化只记了"被排除的名字"，没有记"用户明确选择过出售的名字"，
  无法区分 *新物品* 与 *用户主动放行的旧物品*。
- 需决策：是否引入三态记录（`excluded` / `included` / `未见过`，未见过时按
  `is_box_or_sticker` 兜底）？这会改 `excluded_items.json` 的结构，需要迁移旧文件。
  也可以加"上架前二次确认清单高亮新物品"作为 UI 侧兜底。

### Q2 交接文档里的 CLI 版 `steam_case_autolister.py` 从未提供

云端只给了 GUI 这一个文件，CLI 版（`--demo` / `--init-config` / `--execute`）没有源码。

- 需决策：是由 GUI 的 `SmartPricingEngine` 反向抽出一个 CLI（可共用同一套契约、
  顺带做回归对拍），还是干脆放弃 CLI 只保留 GUI？

### Q3 巡检/撤单模块已写好但没接线

`src/listing_patrol_mixin.py` 提供了 `fetch_my_active_listings()`、
`cancel_market_listing()`、`cancel_stale_or_pumped()`，但：

- 没有定时调度（建议 `root.after` 每 10~15 分钟一次，且必须走 `_throttle()`）；
- 没有 UI 入口与日志面板；
- 撤单成功后是否要把该件从 `valuations` 里"已上架"状态回滚、是否要重算分位数，未定。
- 需决策：巡检频率、是否默认关闭、失败重试上限、是否要"撤单后自动按新价位重挂"。

### Q4 上架成功后本地状态不回写 → 可重复推送

`sell_item()` 成功后，`valuations` 里的 asset id 仍在，用户再点一次"批量上架"会重复推送
同一批资产（Steam 会返回错误，但会白白消耗请求配额，且部分成功时会话状态混乱）。

- 需决策：是否维护 `listed_assets.json`（asset_id → listing_id / 时间 / 挂单价），
  与 Q3 的巡检共用同一份"已上架"账本？

### Q5 价格单位容易混用（契约风险）

- `sellitem` 的 `price` 是**卖家税后实收的分**；
- `mylistings` 返回的 `price` 是**买家支付的分**。
两者相差约 15%，一旦有人把 mylistings 的价格直接喂回 sellitem，就会低卖 15%。
目前只在 `src/listing_patrol_mixin.py` 的注释里写了，没有类型层面的强约束。

- 需决策：是否引入 `Cents` / `SellerCents` / `BuyerCents` 的 NewType 或在函数名上强制区分？

### Q6 限流与风控策略偏保守但脆弱

现状：单线程，`1.5s~2.2s` 随机抖动，遇 429 按 `32s * attempt` 退避。
问题：抖动是"每次请求前 sleep"，没有全局令牌桶；库存拉取时每个品种要打 3~4 个接口
（nameid / histogram / history / 外部比价），100 个品种就是 300+ 请求，冷启动体验很差。

- 需决策：是否给 `fetch_inventory_groups` 做并发（1~2 线程）+ 全局令牌桶？
  是否引入按品种的本地缓存 TTL（现在 `item_nameid_cache.json` 永不过期，
  nameid 若变化会一直查错）？

### Q7 KPI 汇总口径不一致

顶部"待上架 / 已排除自用 / 防卖飞锁仓"用 `group.quantity` 计数，
"预计到手总净余额"用 `batches` 里的 `asset_ids` 数量累加。当用户手动指定挂单价
（`override_buyer_cny`）或某件被熔断时，两套口径会对不上，卡片数字自相矛盾。

- 需决策：统一按 asset 级统计（推荐），还是维持 group 级但把 override/熔断件单独列出？

### Q8 交付形态

当前是 onefile、无图标、无版本信息、无签名。onefile 每次启动要解压到 `%TEMP%`，
冷启动约 1~2 秒。

- 需决策：是否改 onedir + 快捷方式（启动更快、杀软误报更低）？是否加 `.ico` 与
  版本资源？是否要便携模式（配置写到 exe 同级）与漫游模式（写到 `%APPDATA%`）二选一？

---

## 5. 已通过验证的部分（不需要再规划）

- 15% 复合手续费整数分反推：边界价 + 1~3000 分全量正向公式对拍 + "反推值必须是
  ≤ 目标价的最大可挂价"三项断言，全绿。
- 折数定义（成本 / 税后净余额 × 10）与云端文档一致。
- `excluded_items.json` / `config.json` 往返（含从 `steamLoginSecure` 解出 17 位 SteamID）。
- 真实 Tk 窗口挂载：Treeview 6 行、自用切换、T1↔T14 切换、Canvas 走势图含悬停十字准星、
  逐行遍历无异常。
- exe 实机启动：主窗口标题正常，未在运行目录留下垃圾文件。

---

## 6. 需要人工完成的两件事（不在自动化范围内）

1. 真实 Cookie 联调（`sessionid` + `steamLoginSecure`）：只读拉库存，确认武器皮肤默认被
   标为"自用保留"、排除状态重启后仍在。——**注意 Q1，联调前先把新物品的兜底逻辑确认清楚，
   否则可能真的把枪皮挂出去。**
2. 高分屏目测：125% / 150% / 200% 缩放下，4 张 KPI 卡片与右侧走势图是否有文字截断或重叠。
