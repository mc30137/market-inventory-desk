# Steam AutoFlip v1.1.1 — `127.0.0.1 拒绝连接` 根因修复与本地 Agent 交接文档

> 面向本地开发 Agent（**DeepSeek 300K** / **Antigravity**）。
> 本次更新专门修复了实机打开 `SteamAutoLister.exe` 时 Edge 窗口报错 **`127.0.0.1 拒绝连接 (ERR_CONNECTION_REFUSED)`**（以及 `LOCAL_BUILD_NOTES_v1.1.md` 中提到的“首次启动 5 秒内进程消失”）的根本原因，全量 **24 项单元测试**已全部通过。

## 1. 为什么会出现 `127.0.0.1 拒绝连接`？（四大根因剖析）

在审阅本地 Agent 上传的 `SteamAutoFlip_v1.1_AppleUI_local_20261203.zip` 与截图后，定位到以下 4 个叠加根因：

1. **Edge 后台驻留导致 `proc.wait()` 秒退自杀（核心根因）**：
   * Windows 11 的 Microsoft Edge 默认开启了「启动增强（Startup Boost）」与「关闭浏览器后继续运行后台进程」。即便指定了独立目录 `--user-data-dir=%LOCALAPPDATA%\SteamAutoFlip\edge-app-profile`，只要该 Profile 已有后台 `msedge.exe` 驻留进程（例如打包验收时跑过一次），再次启动时 `subprocess.Popen([msedge.exe, ...])` 只是个**传话筒子进程**——把 URL 交给后台 Edge 进程后 **0.1 秒即退出**。
   * 旧代码在 `proc.wait()` 返回后**立即调用了 `server.shutdown()`**，导致 Python 本地 HTTP 服务在 0.1 秒内当场自杀；等 0.3 秒后 Edge 窗口真正弹出来请求 `127.0.0.1` 时，Python 进程早已退出，因此报错 `ERR_CONNECTION_REFUSED`。
2. **PyInstaller `console=False` 无黑框模式下 `sys.stdout / sys.stderr` 为 `None`**：
   * 在 `--noconsole` 编译出的 `.exe` 中，`sys.stdout` 与 `sys.stderr` 为 `None`（或无效句柄）。当 `http.server.HTTPServer` 遇到浏览器断开连接并调用默认的 `handle_error()` 向 `sys.stderr` 打印异常堆栈时，会直接引发服务线程崩溃。
3. **单线程 `HTTPServer` 阻塞与随机端口（`port=0`）失效**：
   * 原 `http.server.HTTPServer` 为单线程阻塞模型，浏览器并发 Keep-Alive 连接会互相卡死；且每次启动随机分配端口导致刷新或恢复旧窗口时端口已变。
4. **本地系统代理 / 游戏加速器劫持 `127.0.0.1`**：
   * 开启全局系统代理加速 Steam 时，若未向 Edge 显式传入 `--proxy-bypass-list=<-loopback>`，对 `127.0.0.1` 的请求可能被转发至代理软件端口并遭拒绝。

## 2. v1.1.1 四重根治方案（已写入源码并通过单测）

| 修复模块 | 代码位置 | 具体实现 |
| :--- | :--- | :--- |
| **1. 前端 Web Worker 双向心跳看门狗 (`wait_for_window_lifecycle`)** | `steam_autolister_gui.py`<br>(`DESKTOP_BRIDGE_JS` & `wait_for_window_lifecycle`) | • **绝不依赖 `proc.wait()` 杀服务**：即便 `msedge.exe` 启动器在 0.1 秒内返回，Python 主进程也会进入 `wait_for_window_lifecycle()` 看门狗循环；<br>• **防最小化休眠的 Web Worker 心跳**：服务器在返回 `ui/apple_stocks_ui.html` 时自动注入 `DESKTOP_BRIDGE_JS`，通过不受浏览器后台休眠限流影响的 `Blob Web Worker` 每 `1.5 秒` 发送 `POST /api/heartbeat`；<br>• **关闭即退、刷新不退**：窗口关闭时触发 `pagehide` -> `navigator.sendBeacon('/api/window_closed')`，后端等待 `2.0 秒` 确认无新刷新请求后平滑关闭服务并退出 `.exe`。 |
| **2. 多线程并发服务与无控制台安全防护 (`ReusableThreadingHTTPServer`)** | `steam_autolister_gui.py`<br>(`_ensure_safe_stdio_for_windowed_exe`) | • 升级为多线程 `ReusableThreadingHTTPServer`（`daemon_threads = True`, `allow_reuse_address = True`），并在 `main()` 入口将 `None` 状态的 `sys.stdout / sys.stderr` 重定向至内存缓冲 `io.StringIO()`，重写 `handle_error()` 屏蔽无害的 Socket 断开异常；<br>• 优先绑定固定端口 **`127.0.0.1:28473`**（端口被占时自动回退至空闲端口），并在拉起 Edge 前通过 `_WaitUntilServerReady()` 确认端口已就绪。 |
| **3. 强制绕过系统代理与禁用 Edge 启动增强** | `steam_autolister_gui.py`<br>(`launch_apple_webview_window`) | • 为 `msedge.exe` 新增启动参数：`--proxy-bypass-list=<-loopback>`、`--no-service-autorun`、`--disable-background-mode`、`--disable-features=msEdgeStartupBoost`。 |
| **4. 前端 UI 与 Python 后端实时落盘全链路打通** | `steam_autolister_gui.py`<br>(`DESKTOP_BRIDGE_JS`) | • 当运行于本地 `127.0.0.1` 时，前端的「iOS 自用保留开关」、「修改购入价/指定挂单价」、「BUFF 免密同步 / 粘贴买单解析」与「保存账号 Cookie 设置」全部自动调用本地 Python `/api/*` 接口并实时持久化至 `config.json`、`excluded_items.json` 与 `purchase_ledger.json`。 |

## 3. 本地 Agent 一键更新与验证步骤

请将随附的 `SteamAutoFlip_v1.1_AppleUI.zip` 解压覆盖至 `D:\Agent Workspace\Steam AutoFlip`，然后按顺序执行：

```bat
:: 1. 先清理之前残留在后台的旧 Edge App Profile 进程（防止旧半死进程占着窗口）
taskkill /F /IM SteamAutoLister.exe 2>nul

:: 2. 运行全量 24 项单元测试（包含新增的 test_server_survives_fast_edge_launcher_exit_until_window_closed）
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe -m unittest discover -s tests -v

:: 3. 重新打包 dist\SteamAutoLister.exe
build_exe.bat
```

打包完成后，直接双击 `dist\SteamAutoLister.exe` 即可稳定打开 `http://127.0.0.1:28473/` 的 Apple Cupertino 极简界面（支持随意按 `F5` 刷新、最小化到后台或关闭窗口自动退出进程）。
