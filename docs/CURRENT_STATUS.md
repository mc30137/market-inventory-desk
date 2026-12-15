# Steam AutoFlip 近三版发布记录

[当前工作与待办](../NOW.md) · [维护协议](MEMORY_PROTOCOL.md)

只记录各版当时的验收结果。主干功能合入但尚未发布时单独标注，发版后归入对应版本。

## v3.0（2026-12-16）零技术债全量加固与独立审计闭环

- **验收基线**：全量 **322 项单测通过**（0 failures, 0 errors, 0 skips；含 Wave 1–3 与 `tests/test_v30_codex_audit_fixes.py`）；`steam_autolister_gui.py --headless-self-test` 退出码 `0`；Node `v20.18.1 --check` 0 errors；`dist/SteamAutoLister.exe`（9.27 MB）无头自检退出码 `0`；Facade `steam_autolister_gui.py` **376 行**（< 400 行守卫）。
- **核心改动**：
  1. **Wave 1（资金与对账底线）**：`fetch_price_overview` CNY 币种强校验；`POST /market/sellitem/` 与 `removelisting` 零重放及 `outcome_unknown` 落 `unverified`；三集合分页与 SSR 回退完整对账；`_merge_user_overrides_locked` 保护实时自用/成本；UTC/本地时钟分离与损坏台账备份拒覆写。
  2. **Wave 2（安全纵深与前端契约）**：每请求 CSP nonce、私有闭包 CSRF 与全量 `X-CSRF-Token` + 严格 `Host` 校验；全量 `escapeHtml()` 与移除伪造五档挂单墙；CDP/BUFF 严格域名后缀匹配、自动填表 Origin 守卫、切号隔离与单调时钟休眠看门狗。
  3. **Wave 3（定价算法与多游戏运行时）**：长窗口 VWAP 回退与 30 日加权中位数锚点；14 天全分辨率 + UTC+8 对齐抽稀；`[6.2, 7.8]` 多样本汇率中位数；单通道 429 冷却保留与 Dota 2 主游戏严格模式；BUFF 中文粘贴匹配与 SHA-256 去重。
  4. **Rework & Codex 独立审计闭环**：修复全部 19 项（4 P0 + 10 P1 + 5 P2）审查发现——阻断假盘口（`quote_is_placeholder`）、切号代数隔离协调器、自用记忆损坏禁发单、拒绝 `steamRefresh_steam` 误入配置、`ListedAssetLedger` 按 `steam_id` 隔离、`2xx` 缺 `success` 落 `unverified`、`patrol_enabled` 持久化与前端预览/执行一致。

## v2.8（2026-12-09）启动图标固定到开始屏幕

- **验收基线**：全量 **191 项单测通过**（22 个测试文件，新增 `tests/test_v28_start_menu_pin.py` 25 项）；`--headless-self-test` 退出码 0；架构守卫 3/3 通过；Facade `steam_autolister_gui.py` 353 行（< 400 行守卫）。

### 核心改动
1. **新增 `src/start_menu.py`（710 行，零 pip 依赖）**：在当前用户 `%APPDATA%\Microsoft\Windows\Start Menu\Programs` 创建 `Steam AutoFlip.lnk`（`WScript.Shell`），随后枚举 shell 动词并调用本地化的「固定到"开始"屏幕」/「从"开始"屏幕取消固定」完成固定/取消，最后**重新枚举动词复核**真实固定状态。
2. **硬超时隔离**：所有 COM 操作经 `powershell.exe -EncodedCommand`（UTF-16LE base64，磁盘零 `.ps1` 落盘）执行，创建 25s / 枚举 20s / 动词 15s 超时；已知部分 Windows 11 版本 `DoIt()` 会阻塞，子进程被 kill 也不影响主程序。
3. **诚实的降级路径**：Windows 11 无官方固定 API；被策略（GPO「阻止用户自定义开始屏幕」）或第三方开始菜单（ExplorerPatcher / StartAllBack / Open-Shell）接管时返回 `pinned=False` + 明确手动步骤，快捷方式本身始终创建成功（无需管理员）。
4. **动词分类纯函数**：`classify_start_verb()` / `select_start_verbs()` 正确区分「固定到开始屏幕」与「固定到任务栏」（后者必须忽略），兼容中英文与 `&` 加速键前缀。
5. **接入层**：`apple_server.py` 新增 `GET /api/start_pin_status`、`POST /api/pin_to_start`、`POST /api/unpin_from_start`（复用既有 Host/CSRF 校验）；前端「账号向导」新增固定/取消/刷新卡片；CLI 新增 `--pin-to-start` / `--unpin-from-start`。
6. **安全边界**：取消固定**绝不删除**开始菜单快捷方式文件（单测强制断言）；`unpin` 仅移除开始屏幕图钉。


## `v2.7`（2026-12-08）— 挂单状态机 + 三集合完整对账 + 不完整零删除
- **核心改动**：新增 `on_hold` / `unverified`，与 `listed` / `pending_confirmation` 四态永久阻塞重复上架；`is_blocked` / `get_blocked_asset_ids` 改为纯读，pending 不再因本地 30 分钟超时被自动取消；`reconcile_active_listings()` 仅在 `complete=True`（三分类全成功且 `bMore=False`）时处理远端缺失，429/空结果/解析失败一律零删除并保留上次快照；`currencyid=2023` 归一为 CNY 23。
- **验收**：全量 166 项单测通过（新增 `tests/test_v27_listing_state_safety.py` 13 项）。
