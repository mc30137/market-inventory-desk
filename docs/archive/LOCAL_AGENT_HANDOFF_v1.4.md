# Steam AutoFlip v1.4 多 Agent 协作规范与零手动 Cookie 全自动拉取交接文档

## 1. v1.4 核心升级（解决「手工复制 Cookie 太麻烦，只想输入账号密码自动拉取」）

针对用户需求 *「还是有点麻烦，能不能让程序自动拉取，我只管输账号密码」*，v1.4 彻底消除了 F12 手工复制 Cookie 的步骤，实现了 **「只输 Steam 账号密码 → 浏览器底层 CDP 自动登录抓号 → 自动免密跳转 BUFF OpenID → 自动拉取 BUFF 买价与真实 Steam 库存」** 的全自动闭环，并支持 **每次打开软件时开机后台自动拉取**：

1. **零第三方依赖的 Chrome DevTools Protocol (CDP) 自动登录引擎 (`src/cdp_auto_auth.py`)**：
   - `SteamAutoLister.exe` 启动内置 Edge WebView2 窗口时，自动分配本地空闲调试端口（默认 `127.0.0.1:28474`，`--remote-debugging-port` 与 `--remote-allow-origins`）并绑定专属持久化目录 `%LOCALAPPDATA%\SteamAutoFlip\edge-app-profile`。
   - 内置纯 Python 3.8 标准库实现的 RFC 6455 WebSocket 客户端 (`CdpWebSocket`)，无需安装 `websocket-client` 或 `playwright` 等任何第三方包即可直接调用 `Network.getAllCookies`、`Page.navigate` 与 `Runtime.evaluate`。
   - **输入账号密码一键全自动登录 (`POST /api/auto_login`)**：
     - 用户在「账号连接向导」第一步只需输入 **Steam 账号名**、**Steam 登录密码** 及可选的 **5 位令牌码**（或留空在手机 Steam App 上点确认），点击 **「🚀 一键登录并全自动拉取一切」**；
     - 后端自动通过 CDP 弹出受控登录标签页访问 `https://steamcommunity.com/login/home/?goto=my%2Finventory%2F`，通过 React 原生 `HTMLInputElement.prototype.value` 描述符自动填入账号、密码（以及 5 位令牌码）并触发登录提交；
     - 后台线程以 1.2 秒间隔轮询浏览器内存级 `Network.getAllCookies`（直接读取 `HttpOnly` 的 `steamLoginSecure` 与 `sessionid`，无需接触 DPAPI 磁盘加密库），一旦检测到登录成功，**立即自动将该标签页导航至 `https://buff.163.com/account/login/steam`**，并在 Steam OpenID 授权页 (`steamcommunity.com/openid/login`) 自动点击 `#imageLogin` 按钮完成 BUFF 免密登录，自动捕获 `.buff.163.com` 下的 `session` 与 `Device-Id`；
     - 捕获完成后自动关闭辅助登录标签页、将凭证持久化至本地 `config.json`（注：明文密码仅在内存用于当次填表，**绝不写入 `config.json` 落盘**），并**立即自动串联执行 `sync_buff_orders()` + `fetch_real_inventory()`**，主界面直接切换为 `🟢 真实账号数据`。
2. **启动即自动拉取 (`start_startup_auto_pull_if_ready`) + 窗口焦点自动嗅探 (`try_sync_cookies_from_cdp`)**：
   - 只要登录过一次，`config.json` 与 `%LOCALAPPDATA%\SteamAutoFlip\edge-app-profile` 均会保持会话；**以后每次双击打开 `SteamAutoLister.exe`，启动后 0.8 秒后台自动拉取最新 BUFF 买单与真实 Steam 库存**，无需再次输入密码或点击任何同步按钮。
3. **采纳本地 Agent (`docs/LOCAL_VERIFY_v1.3.md`) 的两项工程改进**：
   - `build_exe.bat` 与 `build_exe.py` 在执行 PyInstaller 前自动执行 `taskkill /F /IM SteamAutoLister.exe >nul 2>nul`，彻底杜绝 `PermissionError: [WinError 5]`；
   - 交付源码包严格排除 `config.json`、`excluded_items.json`、`listed_assets.json`、`purchase_ledger.json`、`item_nameid_cache.json` 等运行期状态文件，保护本地真实配置不被覆盖。
4. **开源与官方文档规范基线**：
   - **AetherSwap 深度挂单墙与跨断层定价算法**：[VexedWilosn/AetherSwap GitHub 仓库](https://github.com/VexedWilosn/AetherSwap) · [Keylol 发布帖](https://keylol.com/t1033463-1-1) · [CSDN 跨断层定价解析](https://blog.csdn.net/gitblog_00411/article/details/162039309)。
   - **Steam 市场防 429 限流与 `sellitem` 协议**：[Steam Economy Enhancer (SEE)](https://github.com/Nuklon/Steam-Economy-Enhancer) · [SteamMarketHelper](https://github.com/federicogiorgi/SteamMarketHelper) · [Dr. McKay `node-steamcommunity` `sellitem` 请求头规范](https://dev.doctormckay.com/topic/3882-how-do-i-sell-an-item-via-httprequestpost/) · [Steam 官方市场确认说明](https://help.steampowered.com/zh-cn/faqs/view/2E6E-A02C-5581-8904)。
   - **跨平台公共行情 API（隔离个人 BUFF Cookie 防封号）**：[SteamDT 开放平台文档](https://doc.steamdt.com/278832830e0) · [CSQAQ 数据开放接口](https://docs.csqaq.com/)。

---

## 2. 模块化目录结构与文件行数红线（供 DeepSeek 300K / Antigravity 协同维护）

| 模块路径 | 行数上限 | 职责边界与核心类 |
| :--- | :--- | :--- |
| `steam_autolister_gui.py` | **< 400 行** | 轻量级主入口与向后兼容门面（Facade），负责启动 Edge CDP 端口与开机自动拉取 |
| `src/cdp_auto_auth.py` | **< 450 行** | **v1.4 新增**：标准库 RFC 6455 WebSocket CDP 客户端、React 自动填表脚本、Steam/BUFF Cookie 内存级自动提取 |
| `src/apple_server.py` | **< 850 行** | Apple Cupertino 本地 HTTP 服务、`/api/auto_login` 全自动登录编排、开机自动拉取、Web Worker 保活看门狗 |
| `src/models.py` | **< 400 行** | 数据模型、常量与 `SteamFeeCalculator` (15% V社税率精确反推) |
| `src/pricing.py` | **< 600 行** | `SmartPricingEngine`（T+1 / T+14 双模式、4 态行情判别、防卖飞熔断、金字塔 4 阶拆单） |
| `src/storage.py` | **< 400 行** | `PersistenceManager`（Q1 三态白名单 `excluded`/`included`/未见强制保护）与 `ListedAssetLedger` |
| `src/steam_client.py` | **< 600 行** | `SteamClient`（真实库存拉取、深度柱状图、防 429 令牌桶队列） |
| `src/buff_sync.py` | **< 500 行** | `BuffOrderSyncClient` 与 `PurchaseLedger`（个人买单增量同步与 LIFO 加权成本对齐，零封号风险） |
| `src/listing_patrol_mixin.py` | **< 400 行** | 在售挂单巡检与自动撤单 Mixin |

---

## 3. 本地 Agent 一键测试与打包指令（Windows 11 · Python 3.8.2）

### Step 1：运行 36 项全量单元测试与无头自检
```powershell
cd "D:\Agent Workspace\Steam AutoFlip"
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe -m unittest discover -s tests -v
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe steam_autolister_gui.py --headless-self-test
```

### Step 2：一键重打包 `dist\SteamAutoLister.exe`（已内置自动关闭旧进程）
```powershell
cd "D:\Agent Workspace\Steam AutoFlip"
.\build_exe.bat
```

### Step 3：真实账号一键登录验收步骤
1. 双击打开 `dist\SteamAutoLister.exe`；
2. 点击右上角 **「⚙️ 账号连接向导」**，在第一步直接输入 **Steam 账号名** 与 **密码**（若有令牌码可填入，或留空在手机 Steam App 上点击确认），点击 **「🚀 一键登录并全自动拉取一切」**；
3. 观察自动弹出的内置登录页自动填入账号密码 → 登录成功后自动跳转 BUFF OpenID 免密授权 → 辅助标签页自动关闭 → 主界面顶部横幅自动变为 **「🟢 真实账号数据」** 并展示你的真实箱子/胶囊/贴纸库存与 BUFF 买价！
