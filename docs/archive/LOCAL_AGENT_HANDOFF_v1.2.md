# Steam AutoFlip v1.2 — 傻瓜式三步账号配置向导与高清多尺寸图标升级交接文档

> 面向本地开发 Agent（**DeepSeek 300K** / **Antigravity**）。
> 本次升级基于本地 Agent 上传的 `SteamAutoFlip_v1.1.1_AppleUI_local_20261203.zip` 完成，重点解决了「账号与接口配置门槛高」与「软件图标模糊缺乏辨识度」两个问题，并同步修正了 `LOCAL_BUILD_NOTES_v1.1.md` 中指出的 `heartbeat_timeout_sec` 默认值对齐问题。全量 **26 项单元测试**已全部通过。

## 1. v1.2 核心升级内容

| 模块 | 对应文件 | 升级细节 |
| :--- | :--- | :--- |
| **1. 三步傻瓜式账号与接口引导向导** | `ui/apple_stocks_ui.html`<br>`steam_autolister_gui.py` (`smart_parse_cookie_input`) | • **第 ① 步（Steam 授权万能粘贴框）**：提供「🌐 一键打开 Steam 库存网页」与「📋 复制 F12 控制台一键读取口令（`copy(document.cookie)`）」按钮；用户无需在 F12 表格里分别翻找两个字段，只需把 `steamLoginSecure` 单个值或整段 `document.cookie` / `cURL` 粘贴进「🪄 万能智能识别框」，前后端自动通过正则剥离出 **17 位 `SteamID`**，并在未提供 `sessionid` 时**自动生成配对的 24 位 hex 会话令牌**，实时亮起绿灯；<br>• **第 ② 步（BUFF 买价关联向导）**：提供「🔗 用 Steam 身份一键免密关联 BUFF」按钮与「🌐 打开 BUFF 购买记录页（`Ctrl+A` 全选复制 3 秒解析）」双通道引导；<br>• **第 ③ 步（加速器预设胶囊与开放接口领 Key 指引）**：内置 `Watt Toolkit / UU (免填直连)`、`Clash (7890)`、`v2rayN (10809)`、`Clash Verge (7897)` 4 个一键预设按钮，以及 [SteamDT 开放平台](https://doc.steamdt.com/) 和 [CSQAQ 数据开放平台](https://docs.csqaq.com/) 的直达免费领 Key 链接。 |
| **2. 高清 Apple Cupertino 图标体系（彻底解决图标模糊）** | `assets/app_icon.ico`<br>`assets/app_icon.png`<br>`steam_autolister.spec`<br>`steam_autolister_gui.py` | • **多尺寸透明圆角 `.ico`（`assets/app_icon.ico`）**：采用超采样抗锯齿透明圆角遮罩制作的高清蓝色玻璃质感武器箱+翠绿上升曲线图标，内含 `256x256, 128x128, 64x64, 48x48, 32x32, 16x16` 六层分辨率；<br>• **PyInstaller `.exe` 图标绑定**：`steam_autolister.spec` 已配置 `icon=os.path.join(PROJECT_ROOT, 'assets', 'app_icon.ico')`，并将 `assets/` 打包进 `datas`；<br>• **Windows 11 任务栏与 Edge 窗口标题栏高清图标**：在 `enable_windows_high_dpi()` 中注册独立 `AppUserModelID ("SteamAutoFlip.Cupertino.v1.2")`，本地 HTTP 服务新增 `/favicon.ico` 与 `/assets/app_icon.png` 路由，并在 HTML `<head>` 内嵌高清 Base64 PNG `<link rel="icon">`，彻底替换掉原本模糊的默认浏览器地球图标。 |
| **3. 心跳超时对齐（回应 `LOCAL_BUILD_NOTES_v1.1.md`）** | `steam_autolister_gui.py` (`wait_for_window_lifecycle`) | • 将 `wait_for_window_lifecycle()` 的 `heartbeat_timeout_sec` 默认值统一设为 `12.0 秒`（配合不受最小化休眠影响的 `Blob Web Worker` 1.5 秒心跳，正常点关闭 2 秒内退出，任务管理器强杀 Edge 后 12 秒内自动清理后台 `.exe`）。 |

## 2. 本地 Agent 一键覆盖与打包指令

请将随附的 `SteamAutoFlip_v1.2_AppleUI.zip` 解压覆盖至 `D:\Agent Workspace\Steam AutoFlip`，然后按顺序执行：

```bat
:: 1. 运行全量 26 项单元测试（含新增的 TestV12WizardAndIcon 智能 Cookie 解析与图标路由测试）
C:\Users\30603\AppData\Local\Programs\Python\Python38\python.exe -m unittest discover -s tests -v

:: 2. 重新编译带高清多尺寸图标的 dist\SteamAutoLister.exe
build_exe.bat
```

> **提示**：Windows 资源管理器（Explorer）对同路径下的 `.exe` 图标有本地图标缓存（IconCache）。若重新编译后资源管理器里看到的还是旧图标，可将 `dist\SteamAutoLister.exe` 复制到桌面或重命名，或执行 `ie4uinit.exe -show` 刷新 Windows 11 图标缓存即可立即看到高清新图标。
