# Steam 登录与 BUFF 会话隔离

[项目规则](../../AGENTS.md) · [任务与回归索引](../../PROJECT_INDEX.md)

## 第 1 条　Steam 密码绝不落盘 & 配置白名单

`src/apple_server.py` → `/api/auto_login`, `save_config_dict`

- 向导输入的 Steam 密码与 5 位令牌码只允许在内存中传给 CDP 填表脚本，**严禁**写入 `config.json`、日志或任何持久化文件。
- `save_config_dict()` 仅接受白名单字段，新增配置项必须显式加白名单，不得整包 `setattr`；HTTP 层保留 Host/CSRF 与坏数值/非布尔参数校验（`test_v26_audit_fixes.py`）。
- `remember_login=False` 时 `PersistenceManager.save_config(..., include_secrets=False)` 必须将 `steam_login_secure` / `session_id` / `buff_session` / `buff_device_id` 写空；JWT 续期严禁落盘 `steamRefresh_steam`，且必须校验同账号 `steam_id` 前缀防止跨号覆盖。

## 第 2 条　BUFF 请求范围与 Cookie 域隔离

`src/buff_sync.py`

- **严禁**携带用户 BUFF 会话请求 `/api/market/goods` 等公共市场查价接口；仅允许低频拉取个人买单 `/api/market/buy_order/history`（遇 `purchase_ledger.json` 已有订单号即止）。
- Steam OpenID 握手过程**严禁**向 BUFF 域名发送任何 Steam Cookie；买单成本匹配不得跨磨损/StatTrak 错配（`test_v26_audit_fixes.py`）。
