# Steam AutoFlip v1.3 — 多 Agent 模块化架构规范与实时数据接口诊断交接文档

> 面向本地开发 Agent（**DeepSeek 300K** / **DeepSeek 1M** / **Antigravity**）。
> 本文档包含两部分：**第一部分为多 Agent 协同开发与模块化维护规范**（已同步写入工程根目录 `AGENTS.md`）；**第二部分为 v1.3「真实数据接口状态自检与一键拉取真实库存替换演示数据」升级交接说明**。全量 **32 项单元测试**已全部通过。

## 第一部分：多 Agent 协同开发与上下文管理规范

### 1.1 模块化拆分结构与按需加载路由（Context Hygiene）

为避免单文件膨胀导致 Agent 上下文 Token 浪费与 `git worktree` 合并冲突，原 3,297 行的 `steam_autolister_gui.py` 已拆分为 **310 行向后兼容主入口 Facade + `src/` 下 8 个独立职责模块**，历史交接文档已统一归档至 `docs/archive/`。

各 Agent 在处理任务时，**严禁全库扫描或读取无关模块**，必须严格按下表按需加载 1～2 个目标文件：

| 任务领域 | 仅需读取的目标文件 | 严禁无关读取的文件 | 负责 Agent |
| :--- | :--- | :--- | :--- |
| **定价算法 / 四态行情状态机 / 15% 手续费反推** | `src/pricing.py` (543 行)<br>`src/models.py` (303 行) | `ui/*`, `src/tk_legacy_gui.py`, `src/buff_sync.py` | **Web Gemini**（推导算法）<br>**DeepSeek 300K**（落地单测） |
| **Apple 极简前端 UI / 接口状态横幅 / 向导交互** | `ui/apple_stocks_ui.html`<br>`src/apple_server.py` (790 行) | `src/pricing.py`, `src/steam_client.py`, `src/tk_legacy_gui.py` | **DeepSeek 300K** |
| **BUFF 免密登录 / 买单账本 / LIFO 加权成本** | `src/buff_sync.py` (406 行)<br>`src/storage.py` (168 行) | `ui/*`, `src/pricing.py`, `src/tk_legacy_gui.py` | **DeepSeek 300K** |
| **Steam 库存拉取 / 盘口查询 / 防 429 上架队列** | `src/steam_client.py` (351 行)<br>`src/listing_patrol_mixin.py` (220 行) | `ui/*`, `src/tk_legacy_gui.py` | **DeepSeek 300K** |
| **窗口生命周期 / 端口隔离 / PyInstaller 打包** | `src/apple_server.py`<br>`steam_autolister_gui.py` (310 行)<br>`build_exe.py` / `steam_autolister.spec` | `src/pricing.py`, `src/tk_legacy_gui.py` | **DeepSeek 300K**（脚本修改）<br>**Antigravity**（Windows 11 实机验收） |
| **全库跨模块契约审计 / 长运行日志诊断** | `AGENTS.md` + `docs/CURRENT_STATUS.md` | `docs/archive/*` | **DeepSeek 1M** |

### 1.2 五条不可破坏的架构与安全红线（由 32 项单测强制守卫）

1. **Q1 三态白名单防误卖自用皮肤（`src/steam_client.py` → `resolve_tri_state_exclusion`）**：`excluded_items.json` 同时记录 `excluded` 与 `included`；任何未见过的**新入库非同质化饰品**（`is_box_or_sticker == False`，即所有枪皮、刀、手套、探员）**100% 强制默认锁定为 `excluded_self_use = True`**。
2. **分值强类型隔离（`src/models.py` → `SteamFeeCalculator`）**：`sellitem` 接口只接收卖家税后实收分值（`SellerCents`），所有买家挂单价（`BuyerCents`）必须经 `SteamFeeCalculator.buyer_yuan_to_seller()` 转换。
3. **零 BUFF 封号红线（`src/buff_sync.py`）**：严禁请求 `/api/market/goods` 等公共商品查价接口；仅允许低频增量请求个人历史买单 `/api/market/buy_order/history`（前 1～3 页，遇 `purchase_ledger.json` 已有订单号立即停止翻页）。公共跨平台比价一律走物理隔离的 [SteamDT 开放平台](https://doc.steamdt.com/278832830e0) 或 [CSQAQ 数据开放 API](https://docs.csqaq.com/)。
4. **Windows `SO_REUSEADDR` 端口隔离与心跳看门狗（`src/apple_server.py`）**：绑定 `28473` 端口前必须先走 TCP 探活；`launch_apple_webview_window` 必须通过 `wait_for_window_lifecycle()` 维持服务存活。
5. **主入口行数守卫（`tests/test_module_architecture.py`）**：`steam_autolister_gui.py` 必须保持在 **400 行以内**，只做 CLI 入口与 `src.*` 符号的向后兼容导出。

## 第二部分：v1.3「真实数据接口状态自检与一键拉取真实库存」升级说明

### 2.1 为什么此前界面一直显示演示数据且看不出接口是否接通？

1. **旧版默认假绿灯误导**：此前顶部胶囊静态写死了绿色的「`BUFF 买价已同步`」，且未标注当前列表是「内置演示数据」还是「真实账号库存」，导致用户无法判断自己的 Cookie 与接口是否真正接上。
2. **`DESKTOP_BRIDGE_JS` 未覆盖 `state.items`**：此前前端在收到 `/api/state` 后只同步了 `strategy` 字段，未将后端返回的真实库存数组赋值给 `state.items`，也未在保存配置后触发 `/api/fetch_inventory`。

### 2.2 v1.3 解决方案（前后端全链路已打通）

| 新增功能 | 所在模块与路由 | 具体行为 |
| :--- | :--- | :--- |
| **1. 诚实数据源横幅与顶部状态徽章** | `ui/apple_stocks_ui.html`<br>(`updateDataSourceBadges`) | • 未加载真实库存时，顶部与主面板横幅醒目显示琥珀色 **`🧪 演示模式：当前显示内置演示数据`**，且 BUFF 胶囊诚实显示灰色 **`⚪ BUFF 买价未同步`**；<br>• 成功拉取真实库存后，横幅自动变为翠绿色 **`🟢 真实账号数据 (SteamID: 76561198... · 共 X 个品种 / Y 件饰品)`**。 |
| **2. 四路接口实时连通性自检面板** | `src/apple_server.py`<br>(`POST /api/test_connections`) | • 在「账号连接向导」底部新增 **「📡 四路数据接口实时连通性诊断」** 面板与 **「⚡ 一键实测接口连通性」** 按钮；<br>• 后端真实请求 Steam 库存接口（返回实际库存件数与毫秒延迟）、BUFF 个人买单接口、SteamDT 与 CSQAQ 接口，逐项点亮 `🟢 已连通` / `🔴 连接失败 (附具体原因)` / `⚪ 可选未配置`。 |
| **3. 一键拉取真实库存替换演示数据** | `src/apple_server.py`<br>(`POST /api/fetch_inventory`) | • 顶部导航栏、状态横幅与向导底部均新增 **「🔄 拉取真实库存」** / **「🚀 保存并立即拉取我的真实库存」** 按钮；<br>• 点击后自动保存当前 Cookie 与代理设置，拉取真实 Steam 库存、匹配 `purchase_ledger.json` 加权买价、计算 30 天量价走势与 T+1/T+14 阶梯价，并调用 `window.applyBackendStatePayload()` **将界面上的 6 款演示饰品完全替换为用户的真实库存**。 |

## 第三部分：本地 Agent 一键部署与验证指令

请将随附的 `SteamAutoFlip_v1.3_MultiAgent.zip` 解压覆盖至 `D:\Agent Workspace\Steam AutoFlip`（注意清理旧的根目录散落交接文件，统一使用根目录 `AGENTS.md` 与 `docs/CURRENT_STATUS.md`），然后按顺序执行：

```bat
:: 1. 运行全量 32 项单元测试（含模块化架构守卫、端口隔离、四路接口自检与真实库存替换测试）
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe -m unittest discover -s tests -v

:: 2. 一键重新打包 dist\SteamAutoLister.exe
build_exe.bat
```
