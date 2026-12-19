# Steam AutoFlip 项目规则

Windows 单机，Python 3.8+，核心零外部 pip 依赖，Edge `--app` 与 PyInstaller。本文件是全局规则唯一入口，分域契约具有同等约束力。`CLAUDE.md` 和 Cursor 规则只做指引。

## 1. 先查任务路由

读源码前先查下表与 [PROJECT_INDEX.md](PROJECT_INDEX.md) 同编号入口。接续工作读 [NOW.md](NOW.md)。严禁整仓通读。超过 500 行先搜符号再切片，尤其禁止整读 `src/apple_server.py` 和 `ui/apple_stocks_ui.html`。用户未点名时不读不改旧 Tk 界面。仅在明确追溯历史时按关键词查归档。

| 任务域 | 必读契约 | 最小回归集（文件名省略 `tests/test_` 和 `.py`） |
|---|---|---|
| 1. 定价与手续费 | [交易](docs/contracts/trading.md) | `gui_smoke`、`low_price_and_batch_sell`、`v20_deadline_and_ui_metrics`、`v26_audit_fixes`、`v29_pricing_calibration`、`v30_wave3_pricing_and_runtime`、`v36_p2_wave3_polish`、`v34_pricing_quality`、`v35_pricing_replay`、`v35_pricing_feedback`、`v36_liquidity_review`、`v37_offline_calibration`、`v37_forward_review` |
| 2. 库存同步与缓存 | [库存](docs/contracts/inventory.md)、[交易](docs/contracts/trading.md) | `incremental_sync_and_self_use`、`inventory_loading_and_cooldown`、`v18_speed_optimizations`、`v19_trade_protected_inventory`、`v24_dota2_support`、`v25_startup_and_429_optimization`、`v26_history_cache_fix`、`v29_incremental_price_refresh_and_429_guard`、`v29_listing_schema_and_ctx16_fix`、`v29_seamless_refresh`、`v29_unverified_history_reconcile`、`v34_pricing_quality`、`v35_pricing_feedback` |
| 3. 挂单巡检与对账 | [交易](docs/contracts/trading.md)、[库存](docs/contracts/inventory.md) | `listing_patrol`、`v22_my_active_listings_and_cooldown_protection`、`v23_listings_and_session_refresh`、`v25_startup_and_429_optimization`、`v27_listing_state_safety`、`v29_listing_schema_and_ctx16_fix`、`v29_unverified_history_reconcile`、`v30_wave1_trading_safety`、`v31_listing_age_and_stale_reprice`、`v35_pricing_feedback`、`v37_execution_evidence`、`v37_sample_quality`、`v37_offline_calibration`、`v37_forward_review` |
| 4. 批量上架 | [交易](docs/contracts/trading.md) | `market_write_confirmation`、`low_price_and_batch_sell`、`v26_audit_fixes`、`v27_listing_state_safety`、`v30_codex_audit_fixes`、`v33_p0_safety_fixes`、`v34_pricing_quality`、`v35_pricing_feedback`、`v37_execution_evidence`、`v37_sample_quality`、`v37_forward_review` |
| 5. Apple 前端与图表 | [桌面](docs/contracts/desktop.md)、[交易](docs/contracts/trading.md)、[库存](docs/contracts/inventory.md) | `v21_market_explorer_and_chart`、`v26_history_cache_fix`、`v27_listing_state_safety`、`v30_wave2_security_frontend`、`v36_p2_wave3_polish`、`v34_pricing_quality`、`v35_pricing_feedback`、`v36_liquidity_review`、`v37_execution_evidence`、`v37_sample_quality`、`v37_offline_calibration`、`v37_forward_review` |
| 6. Steam 登录 | [会话](docs/contracts/sessions.md) | `cdp_auto_auth`、`v11_features`、`v23_listings_and_session_refresh`、`v26_audit_fixes` |
| 7. BUFF 买单 | [会话](docs/contracts/sessions.md)、[交易](docs/contracts/trading.md) | `v11_features`、`v24_dota2_support`、`v26_audit_fixes` |
| 8. 启动、端口与打包 | [桌面](docs/contracts/desktop.md) | `app_launch`、`port_isolation`、`module_architecture` |
| 9. 全局审计 | [协作](docs/contracts/agent_routing.md) | 全量单测 |
| 10. 开始屏幕 | [桌面](docs/contracts/desktop.md) | `v28_start_menu_pin`、`module_architecture` |
| 11. 批量重挂与中断恢复 | [交易](docs/contracts/trading.md)、[库存](docs/contracts/inventory.md) | `v31_listing_age_and_stale_reprice`、`v32_batch_relist_progress`、`v33_p0_safety_fixes`、`v34_p1_wave2a_fixes`、`v35_p1_wave2b_recovery`、`v36_p2_wave3_polish`、`v37_execution_evidence`、`v37_sample_quality` |

跨域修改合并对应约束和测试。全局审计按实际涉及领域补读契约。最小回归可先跑，不能替代全量验证。

## 2. 跨模块底线

- 密码、令牌码和刷新凭据不得落盘。保留配置白名单、同账号校验、域隔离、Host 与 CSRF 校验。禁止用 BUFF 会话查公共行情。
- 买家支付与卖家实收分值隔离，校验币种和 appid。不重放写请求。缺盘口、触发保护或处于锁仓态时不得上架。远端数据不完整时零删除。
- 自用标记只由用户决定。库存同步走单飞，历史时间戳只随有效历史更新。禁止在运行时注入演示库存。
- 入口保持小于 400 行并保留恒等导出。保留端口探活与窗口看门狗。开始屏幕操作限当前用户，取消固定保留快捷方式。

## 3. 协作与交接

[协作分工](docs/contracts/agent_routing.md) 规定并行任务隔离和交接责任。完成 2–3 个功能点或即将压缩上下文时，在可验证的闭环处更新 `NOW.md`，跨 Agent 按 [模板](docs/HANDOFF_TEMPLATE.md) 交接。只读审计在回复中交接，不写状态。文档与日志不得包含真实凭据、账号标识或本机私有路径。

## 4. 记忆维护

本文件控制在 18 KB 内，`NOW.md` 最多 60 行。模块细则按主题合并进 `docs/contracts/`，定位变化更新索引，发版或主干功能合入更新 [近三版记录](docs/CURRENT_STATUS.md)。详见 [维护协议](docs/MEMORY_PROTOCOL.md) 和 [定期蒸馏流程](docs/DISTILLATION_SOP.md)。

## 5. 验收与回滚

每次改动后必须按顺序通过以下 3 步（版本升级前先确认 `git status` 干净，**用 git commit 作回滚点，不再复制目录备份**）：

```bat
:: 1. 运行全量单元测试（必须 0 failures, 0 errors；支持先跑第 1 节最小回归集再跑全量）
"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" -m unittest discover -s tests -v

:: 2. 运行无头估值与架构自检基线
"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" steam_autolister_gui.py --headless-self-test

:: 3. 打包 dist\SteamAutoLister.exe（Agent 后台执行推荐直调 build_exe.py，避免 build_exe.bat 交互 pause；若检测到 SteamAutoLister.exe 正在运行，可直接结束进程后打包）
"%LOCALAPPDATA%\Programs\Python\Python38\python.exe" build_exe.py
```
