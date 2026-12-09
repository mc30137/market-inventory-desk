# Steam AutoFlip 当前版本状态 (`v2.8` — 2026-12-09)

> **滚动窗口规则**（详见 `docs/MEMORY_PROTOCOL.md`）：本文件只保留**当前版本 + 最近 2 个历史版本**的精炼摘要；更早版本（v2.3 及以前）请勿继续堆叠于此，按需查阅 `docs/archive/` 或 `git log`。

## 当前线上版本：`v2.8`（启动图标固定到开始屏幕）

- **验收基线**：全量 **191 项单测通过**（22 个测试文件，新增 `tests/test_v28_start_menu_pin.py` 25 项）；`--headless-self-test` 退出码 0；架构守卫 3/3 通过；Facade `steam_autolister_gui.py` 353 行（< 400 行守卫）。

### 核心改动
1. **新增 `src/start_menu.py`（710 行，零 pip 依赖）**：在当前用户 `%APPDATA%\Microsoft\Windows\Start Menu\Programs` 创建 `Steam AutoFlip.lnk`（`WScript.Shell`），随后枚举 shell 动词并调用本地化的「固定到"开始"屏幕」/「从"开始"屏幕取消固定」完成固定/取消，最后**重新枚举动词复核**真实固定状态。
2. **硬超时隔离**：所有 COM 操作经 `powershell.exe -EncodedCommand`（UTF-16LE base64，磁盘零 `.ps1` 落盘）执行，创建 25s / 枚举 20s / 动词 15s 超时；已知部分 Windows 11 版本 `DoIt()` 会阻塞，子进程被 kill 也不影响主程序。
3. **诚实的降级路径**：Windows 11 无官方固定 API；被策略（GPO「阻止用户自定义开始屏幕」）或第三方开始菜单（ExplorerPatcher / StartAllBack / Open-Shell）接管时返回 `pinned=False` + 明确手动步骤，快捷方式本身始终创建成功（无需管理员）。
4. **动词分类纯函数**：`classify_start_verb()` / `select_start_verbs()` 正确区分「固定到开始屏幕」与「固定到任务栏」（后者必须忽略），兼容中英文与 `&` 加速键前缀。
5. **接入层**：`apple_server.py` 新增 `GET /api/start_pin_status`、`POST /api/pin_to_start`、`POST /api/unpin_from_start`（复用既有 Host/CSRF 校验）；前端「账号向导」新增固定/取消/刷新卡片；CLI 新增 `--pin-to-start` / `--unpin-from-start`。
6. **安全边界**：取消固定**绝不删除**开始菜单快捷方式文件（单测强制断言）；`unpin` 仅移除开始屏幕图钉。

### 当前待办 / 已知关注点
- `src/apple_server.py`（4,575 行）与 `ui/apple_stocks_ui.html`（3,769 行）体积较大，后续功能扩展前优先评估按领域拆分，操作时务必按 `AGENTS.md` 第 2 节行号分段读取。
- 「固定到开始屏幕」依赖未公开的 shell 动词，Windows 大版本更新后需复测；若动词改名，`src/start_menu.py` 的 `classify_start_verb()` 是唯一需要调整的位置。

---

## 近期历史滚动摘要（仅保留最近 2 版）

### `v2.7`（2026-12-08）— 挂单状态机 + 三集合完整对账 + 不完整零删除
- **核心改动**：新增 `on_hold` / `unverified`，与 `listed` / `pending_confirmation` 四态永久阻塞重复上架；`is_blocked` / `get_blocked_asset_ids` 改为纯读，pending 不再因本地 30 分钟超时被自动取消；`reconcile_active_listings()` 仅在 `complete=True`（三分类全成功且 `bMore=False`）时处理远端缺失，429/空结果/解析失败一律零删除并保留上次快照；`currencyid=2023` 归一为 CNY 23。
- **验收**：全量 166 项单测通过（新增 `tests/test_v27_listing_state_safety.py` 13 项）。

### `v2.6`（2026-12-08）— 30 天历史缓存修复与日线重构
- **核心改动**：`ItemValuation.history_fetched_at` 与 `cached_at` 解耦（失败/空/单点/熔断不续命，TTL 12h + 末点 >24h 兜底过期 + 手动全量 1h 防连点）；`QueryPriceHistory` 与旧接口统一 UTC naive；历史拉取 `[-1200:]` + `decimate_history_for_cache()` 分层抽稀（~224–261 点/品种，缓存体积 -52%）；`_build_ui_daily_history()` 聚合 30 天本地自然日日线，修复 MA7 误算为 7 小时均线。
- **验收**：全量 153 项单测通过（新增 `tests/test_v26_history_cache_fix.py` 13 项）。

