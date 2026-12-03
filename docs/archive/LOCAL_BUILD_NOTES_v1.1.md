# v1.1 本地合入与打包记录（2026-12-03）

本文件记录网页端 Gemini 交付的 v1.1 源码在本地 Windows 11 环境**合入之后发生的改动**。
请以本文 + `LOCAL_AGENT_HANDOFF_v1.1.md` 为当前状态的依据；根目录的
`HANDOFF_TO_GEMINI.md` 是 v1.0 时代的历史问题清单，其中 Q1~Q8 在 v1.1 中大多已处理。

## 已完成

1. `SteamAutoFlip_v1.1_AppleUI.zip` 已覆盖解压到 `D:\Agent Workspace\Steam AutoFlip`，
   旧 v1.0 工程仍保留备份 `D:\Agent Workspace\SteamAutoFlip_v1.0_20261203.zip`。
2. `python -m unittest discover -s tests`：云端 22 项 + 本地新增 1 项 = **23 项全部通过**。
3. `python steam_autolister_gui.py --headless-self-test`：与 v1.0 基线完全一致
   （3 可售 / 2 自用 / 1 熔断，T+1 ¥585.28 / 6.92 折，T+14 ¥595.67 / 6.80 折）。
4. `build_exe.py` 重新编译 `dist\SteamAutoLister.exe`（8.21 MB，onefile、无黑框），
   `ui/apple_stocks_ui.html` 已确认打入包内。
5. 实机启动验收通过：exe 进程存活、Edge 以 `--app=http://127.0.0.1:<随机端口>/`
   无地址栏独立窗口运行（1420x880），本地服务返回：
   * `GET /` → 200，68648 字节完整 Apple UI HTML；
   * `GET /api/state` → 200，`{ok:true,data:{strategy:"T1",enablePyramid:true,items:[6 个品种]}}`。
   验收后已关闭测试进程，未留下 Edge 实例。

## 本地补丁：Edge `--app` 窗口启动即退出（已修复）

云端 v1.1 的 `launch_apple_webview_window()` 直接用系统默认 Edge profile 启动
`msedge.exe --app=...` 然后 `proc.wait()`。在本机（Edge 已在运行）实测：
启动器进程 **0.11 秒就返回**（URL 被转交给已运行的浏览器实例），随后代码
`server.shutdown()` 关闭本地 HTTP 服务，窗口要么直接消失，要么显示连接失败。

修复：给 App 窗口分配**独立的 Edge 用户目录**
`%LOCALAPPDATA%\SteamAutoFlip\edge-app-profile`，并加
`--no-first-run --no-default-browser-check`。独立 profile 使 Edge 新建浏览器进程，
`proc.wait()` 会一直阻塞到用户关闭窗口，本地服务随之退出。

配套新增回归测试 `tests/test_app_launch.py`（这也解释了为什么测试总数是 23 而不是 22）。
注意：写该测试时不要把 `os.path.exists` 全局 mock 成 `True`——Python 3.8 的
`shutil.which()` 内部依赖它，会导致测试假死。

## 仍待人工/真实账号验证的风险

1. **一次性冷启动异常**：首次启动最终 exe 后 5 秒内进程消失，未见日志；
   紧接着再次启动即恢复正常且持续运行，之后未能复现。若再次出现请记录时间与环境。
2. **Q1 三态白名单只做了单测验证**：`test_q1_tri_state_whitelist_prevents_new_skin_sale`
   通过，但真实库存下"新入库枪皮 100% 默认自用保留"仍需按交接文档 §4.2 实机确认。
3. **BUFF OpenID 免密同步未接真实账号**：`src/buff_sync.py` 只请求
   `/api/market/buy_order/history`（已核对源码，没有请求公共查价接口），
   但握手与 `session`/`Device-Id` 持久化链路未做真机验证。
4. 高分屏 125%/150%/200% 下 Apple UI 的文字截断/重叠仍需人工目测。
5. onefile 冷启动需解压到 `%TEMP%`；若后续要追求秒开，可考虑改 onedir（Q8）。

---

# v1.1.1 本地合入记录（2026-12-03 12:55）

云端 `SteamAutoFlip_v1.1_AppleUI (1).zip`（v1.1.1）已覆盖合入本目录，替换了上一版本地
Edge profile 补丁——根因由云端用「Web Worker 心跳看门狗 + 多线程服务 + 固定端口」彻底重写，
本地补丁已被覆盖，不需要保留。

## 已完成的验证

| 项目 | 结果 |
| :--- | :--- |
| 单元测试 | 24 项全部 OK（含 `test_server_survives_fast_edge_launcher_exit_until_window_closed`） |
| 无头自检 | 与基线一致（3 可售 / 2 自用 / 1 熔断，T+1 ¥585.28 / 6.92 折） |
| 重新打包 | `dist\SteamAutoLister.exe` 8.21 MB（onefile、无黑框），`ui/apple_stocks_ui.html` 已入包 |
| 固定端口 | `127.0.0.1:28473` 正常监听；`GET /` 返回 73957 字节（含注入的 `DESKTOP_BRIDGE_JS`） |
| 状态接口 | `GET /api/state` → `{ok:true, data:{strategy:"T1", items:6}}` |
| 心跳接口 | `POST /api/heartbeat` → `{"ok": true, "app": "SteamAutoFlip"}` |
| Edge 启动参数 | 已确认带 `--proxy-bypass-list=<-loopback>`、`--no-service-autorun`、`--disable-background-mode`、`--disable-features=msEdgeStartupBoost`、独立 `--user-data-dir` |
| 生命周期 | 关闭 Edge 窗口（强杀进程）后 exe 未在 5 秒内退出——见下方“注意” |

## 注意 / 待确认

1. **`wait_for_window_lifecycle` 的默认 `heartbeat_timeout_sec` 是 300 秒，不是函数
   docstring 里写的 8 秒。** 正常点「关闭窗口」会触发 `pagehide` → `sendBeacon('/api/window_closed')`，
   `close_grace_sec=2s` 后退出，符合预期；但如果窗口是被任务管理器强杀 / Edge 崩溃，
   就要等满 5 分钟心跳超时才退出。若希望更强杀也快速退出，可把默认值改成 8~15 秒
   （云端注释与实现不一致，建议后续统一）。
2. v1.1 遗留的待验项仍然成立：Q1 三态白名单真实库存验证、BUFF OpenID 真实账号握手、
   高分屏 125%/150%/200% 目测。
3. 固定端口 28473 被占用时会回退到随机端口；若用户开了本地代理/端口转发占用该端口，
   实际地址以 Edge 地址栏（或 `netstat`）为准。

---

# v1.2 本地合入记录（2026-12-03 13:15）

云端 `SteamAutoFlip_v1.2_AppleUI.zip` 已覆盖合入（含 `assets/app_icon.ico|png`、
`ui/apple_stocks_ui.html` 新版向导、`heartbeat_timeout_sec=12s` 对齐）。

## 首次运行 26 项测试时出现 3 个失败（已定位并修复）

现象：`test_favicon_and_app_icon_served` 404、`test_apple_http_server_endpoints`
断言失败、`test_server_survives_fast_edge_launcher_exit_until_window_closed`
中 `has_connected=False`。

根因：**固定端口 28473 被“僵尸实例”劫持**。`ReusableThreadingHTTPServer`
设了 `allow_reuse_address = True`（Windows 下即 `SO_REUSEADDR`），它允许**第二个
socket 绑定一个已在 LISTENING 的端口而不报错**，此后新连接仍被投递给旧进程。
于是新起的测试服务器/新开的 exe 窗口实际在和旧实例通信：图标路由 404（旧版没这路由）、
`/api/state` 返回旧数据、`has_connected` 永远不会被置位。这同样会复现用户侧的
“窗口打开但页面一直转圈/报拒绝连接”。

本地修复（`create_apple_http_server`）：绑定 `DEFAULT_APPLE_PORT` 前先用
`socket.create_connection` 探测 250ms，若已有活监听则改用临时端口，绝不劫持。
新增回归测试 `tests/test_port_isolation.py`（先占住 28473 再断言新服务器换端口）。

现在：**27 项测试全绿**（云端 26 + 本地端口隔离 1）。

## 实机验收（exe，8.58 MB，已带图标）

| 项目 | 结果 |
| :--- | :--- |
| `GET /` | 200，184954 字节，内嵌 base64 PNG 图标、含三步向导文案 |
| `GET /favicon.ico` / `/assets/app_icon.ico` | 200，153176 字节，`image/x-icon` |
| `GET /assets/app_icon.png` | 200，102717 字节，`image/png` |
| `GET /api/state` | 200，6 个品种，strategy=T1 |
| 图标是否进 exe | `build/steam_autolister/EXE-00.toc` 含 `assets/app_icon.ico` |
| 生命周期 | 关闭 Edge 窗口后 **14 秒内 exe 自动退出**（12s 心跳超时 + 轮询），已验证 |

## 仍待人工确认

1. 资源管理器图标缓存：若看到的还是旧图标，执行 `ie4uinit.exe -show` 或把 exe 改名/移动。
2. 三步向导的「万能粘贴框」建议用真实 Cookie 走一遍（含 `document.cookie` 整段、
   以及只有 `steamLoginSecure` 两种输入）。
3. v1.1 遗留：Q1 三态白名单真实库存验证、BUFF OpenID 真机握手、高分屏 125%/150%/200% 目测。
