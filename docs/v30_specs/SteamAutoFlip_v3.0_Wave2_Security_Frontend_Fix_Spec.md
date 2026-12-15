# SteamAutoFlip v3.0 — Wave 2 零技术债修复架构与实施规格（安全、会话、前端契约、图表与桌面看门狗）

- **文档版本**：v3.0-Wave2-Spec (2026-12-15)
- **目标代码库**：`SteamAutoFlip`（Python 3.8+ 标准库零外部 pip 依赖，原生 ES6 JS，Windows WebView2 / Edge App 模式）
- **基线审查报告**：`SteamAutoFlip_v2.9_Code_and_Algorithm_Audit_2026-12-15.md`
- **覆盖缺陷范围**：共 **13 项**（`P0-6`, `P0-7`, `P0-8`, `P0-9`, `P0-10`, `P1-12`, `P1-13`, `P1-14`, `P1-16`, `P1-17`, `P1-18`, `P2-6`, `P2-7`）
- **零技术债约束**：不打补丁、治根因；严格保持既有回归契约（含 `tests/test_v29_seamless_refresh.py`、`tests/test_cdp_auto_auth.py` 等）；零外部依赖；全部替换代码完整无省略。

---

## 一、13 项缺陷总览与文件映射

| 编号 | 级别 | 涉及文件 | 根因修复摘要 |
|---|---|---|---|
| **P0-6** | P0 | `src/apple_server.py`, `ui/apple_stocks_ui.html` | 统一 `escapeHtml()` 转义所有外部 `innerHTML` 插值；HTTP 响应注入 Per-Request Nonce `Content-Security-Policy`；CSRF Token 移入桥接 IIFE 私有闭包，移除 `window.__SAF_CSRF_TOKEN__`。 |
| **P0-7** | P0 | `ui/apple_stocks_ui.html` | 删除 `renderMarketOrderTiersAndLegend` 中 1.5% 步长与 `(i+1)*12` 伪造卖一～卖五逻辑，改为诚实降级提示。 |
| **P0-8** | P0 | `src/apple_server.py` | `try_sync_cookies_from_cdp` 全路径默认强制同账号 `steam_id` 校验，新增 `allow_account_switch: bool = False`；合法切号调用 `_clear_account_runtime_state()`。 |
| **P0-9** | P0 | `src/cdp_auto_auth.py`, `src/buff_sync.py`, `src/apple_server.py` | 严格域后缀匹配 `_domain_matches()` + 过滤过期 Cookie（`expires > 0 and expires < now` + JWT `exp`）；`build_steam_autofill_js` 强制 `https:` 与官方 `hostname` 校验，提交后停止发送含密码脚本。 |
| **P0-10** | P0 | `src/apple_server.py`, `tests/` (8 files) | 严格 `_validate_host_header`（非空、禁 `@`/空白、精确端口）；`_validate_post_security` 对全部 POST 无条件强制校验 `X-CSRF-Token`；同步迁移 8 个既有单测。 |
| **P1-12** | P1 | `src/apple_server.py` | `collectConfigFormPayload` 密码框为空时不发送密钥字段（支持显式 `clear_*` 标记）；`save_config_dict` 将三密钥移出允许空串覆盖的白名单（仅保留 `proxy_url`）。 |
| **P1-13** | P1 | `ui/apple_stocks_ui.html`, `src/apple_server.py` | 抽出统一 `postJson()` 强校验 `r.ok && data.ok !== false`；修复 `/api/update_cost`、`/api/save_config`、`/api/sync_my_listings`、`/api/run_patrol` 吞错并回滚乐观状态；桥接模式下跳过静态 `btnSaveAndPullReal` 监听器。 |
| **P1-14** | P1 | `ui/apple_stocks_ui.html` | 30 日图表过滤非有限/非正数点；钳制 `pMin >= 0`、`padR <= w * 0.38`、`plotW >= 40`；Hover 补齐 `Array.isArray(item.history)` 与清洗后点数长度守卫。 |
| **P1-16** | P1 | `src/apple_server.py` | `try_sync_cookies_from_cdp` 新增 `force_extract: bool = False` 解决 `remember_login=False` 90s 超时；校验相对 `prev_sec` 变更防止旧会话短路；`close_cdp_tab` 移入 `finally`。 |
| **P1-17** | P1 | `src/apple_server.py` | 抽离 `_clear_account_runtime_state()` 在登出与切号时清空内存估值/挂单/快照缓存；`save_config_dict` 在 `smart_parse_cookie_input()` 命中后跳过原始 `steam_login_secure` 覆写。 |
| **P1-18** | P1 | `src/apple_server.py` | `wait_for_window_lifecycle`、`touch_heartbeat`、`mark_window_closed` 改用 `time.monotonic()`；检测相邻轮询间隔跃迁 `tick_gap > 5.0s` 视为休眠唤醒并给予 `25.0s` 宽限期。 |
| **P2-6** | P2 | `src/apple_server.py` | `/api/state` 轮询加 `inFlight` 锁与单调 `dataRevision`（`{state_seq}:{sha1_16}`）递增比较；解耦 `modalSettings` 自动关闭与 `inventorySync.inProgress`（仅绑定真实 `autoLoginInProgress`）。 |
| **P2-7** | P2 | `ui/apple_stocks_ui.html`, `src/apple_server.py` | 恢复批量上架弹窗时同步 `window.__safBatchActive = true`；`pollBatchStatus` 增加连续断连失败上限（5 次）退出并解冻按钮；Worker 可用时消除主线程定时器冗余心跳（单路优先）。 |

---

## 二、CSP 兼容性审计与精确策略（`P0-6`）

### 2.1 `ui/apple_stocks_ui.html` 资源使用盘点

通过对 `ui/apple_stocks_ui.html`（4021 行）全量扫描确认：

1. **外部脚本**：
   - L9：`https://cdn.tailwindcss.com/3.4.17`（Tailwind Play CDN，运行时动态注入 `<style>`）
   - L10：`https://unpkg.com/lucide@0.460.0/dist/umd/lucide.min.js`（Lucide 图标库）
2. **内联 `<script>`**：
   - 主内联脚本位于 L1006（`<script>`），后端动态注入桥接脚本 `DESKTOP_BRIDGE_JS`（1 处）。
   - **零内联事件属性**：全文检索 `on(click|change|input|submit|load|error|mouseover|keydown|keyup)=` 为 **0 命中**，因此无需放开 `'unsafe-inline'` 给 `script-src`。
3. **样式**：
   - L11 内联 `<style>`、Tailwind Play CDN 动态 `<style>`、进度条动态内联 `style="width: ...%"` → `style-src` 必须允许 `'self' 'unsafe-inline'`。
4. **图片与图标**：
   - L7/L8/L151/L704 使用 `data:image/png;base64,...`；本地图标 `/assets/app_icon.ico`、`/assets/app_icon.png` → `img-src 'self' data:`。
5. **Web Worker 心跳**：
   - `DESKTOP_BRIDGE_JS` 通过 `new Worker(URL.createObjectURL(new Blob([...])))` 启动心跳 Worker → 必须配置 `worker-src blob:; child-src blob:`（兼容旧版 Chromium/WebView2）。
6. **网络请求**：
   - 前端仅请求本机 `127.0.0.1:<port>` 的 `/api/*` → `connect-src 'self'` 彻底阻断外泄。

### 2.2 精确 Per-Request Nonce CSP 策略

每次 `GET /` 或 `GET /index.html` 生成 128-bit 随机 `csp_nonce = secrets.token_urlsafe(16)`，为页面主 `<script>`（L1006）及后端注入的 `DESKTOP_BRIDGE_JS` 的 `<script>` 标签加上 `nonce="{csp_nonce}"`，并在 HTTP 响应头下发：

```http
Content-Security-Policy: default-src 'none'; script-src 'self' 'nonce-{csp_nonce}' https://cdn.tailwindcss.com https://unpkg.com; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self' data:; connect-src 'self'; worker-src blob:; child-src blob:; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'
X-Content-Type-Options: nosniff
X-Frame-Options: DENY
Referrer-Policy: no-referrer
```

**安全效果核验**：
- 即使未来某处遗漏 `escapeHtml()` 注入 `<script>...</script>`、`<img src=x onerror=...>` 或 `<svg onload=...>`，因无合法 `nonce` 且无 `'unsafe-inline'`，浏览器将直接拦截执行。
- 禁止加载除白名单 CDN 外的任何外部脚本；`connect-src 'self'` 阻断向外部域外泄数据；`frame-ancestors 'none'` 与 `X-Frame-Options: DENY` 防止点击劫持。
- Tailwind Play CDN、Lucide、内联样式、Base64 图标及 Blob Worker 心跳均 100% 正常工作。

---

## 三、按文件组织的完整代码替换方案

---

### File 1：`src/cdp_auto_auth.py`（修复 `P0-9`）

#### 修改点 1.1：新增严格域后缀匹配 `_domain_matches()` 与过期 Cookie 过滤
- **锚点**：`src/cdp_auto_auth.py:271-349`（`extract_cookies_from_cdp` 函数及其上方）
- **完整替换代码**：

```python
def _domain_matches(domain: str, root: str) -> bool:
    """Strict RFC-style domain suffix match (blocks substring spoofing like `steamcommunity.com.evil.tld`)."""
    d = str(domain or "").strip().lower().lstrip(".")
    r = str(root or "").strip().lower().lstrip(".")
    if not d or not r:
        return False
    return d == r or d.endswith("." + r)


def _is_cdp_cookie_expired(ck: Dict[str, Any], now: Optional[float] = None) -> bool:
    """Return True when a CDP Network.Cookie has a positive `expires` timestamp in the past.

    In CDP, session cookies use `expires == -1` (or `0` / omitted) and must not be
    rejected as expired.
    """
    raw_exp = ck.get("expires")
    if raw_exp is None:
        return False
    try:
        exp_val = float(raw_exp)
    except (TypeError, ValueError):
        return False
    if exp_val <= 0:
        return False
    cur = float(now) if now is not None else time.time()
    return exp_val < cur


def extract_cookies_from_cdp(cdp_port: int) -> Dict[str, str]:
    """
    Connects to the first available CDP page target on `127.0.0.1:cdp_port`,
    invokes `Network.getAllCookies`, and returns a dict with:
      - `steam_id`
      - `steam_login_secure`
      - `session_id`
      - `buff_session`
      - `buff_device_id`
      - `has_steam_refresh` ("1" if login.steampowered.com has valid refresh token)
    """
    out: Dict[str, str] = {
        "steam_id": "",
        "steam_login_secure": "",
        "session_id": "",
        "buff_session": "",
        "buff_device_id": "",
        "has_steam_refresh": "",
    }
    try:
        targets = list_cdp_targets(cdp_port)
    except Exception:
        return out

    ws_url = ""
    for t in targets:
        if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
            ws_url = str(t["webSocketDebuggerUrl"])
            break
    if not ws_url:
        for t in targets:
            if t.get("webSocketDebuggerUrl"):
                ws_url = str(t["webSocketDebuggerUrl"])
                break
    if not ws_url:
        return out

    ws = None
    try:
        ws = CdpWebSocket(ws_url, timeout=3.0)
        res = ws.call_method("Network.getAllCookies", call_id=1)
        cookies = res.get("cookies") or []
        now_ts = time.time()
        best_steam_rank: Tuple[int, float] = (-1, -1.0)
        best_session_exact: bool = False
        best_buff_exact: bool = False
        best_buff_dev_exact: bool = False
        for ck in cookies:
            if not isinstance(ck, dict):
                continue
            domain = str(ck.get("domain", "")).strip().lower()
            name = str(ck.get("name", ""))
            val = str(ck.get("value", ""))
            if not val:
                continue
            if _is_cdp_cookie_expired(ck, now=now_ts):
                continue

            if _domain_matches(domain, "steamcommunity.com"):
                is_exact = domain.lstrip(".") == "steamcommunity.com"
                if name == "steamLoginSecure":
                    if is_steam_cookie_expired(val, now=now_ts):
                        continue
                    cand_exp = parse_steam_jwt_expiry(val)
                    score = cand_exp if cand_exp is not None else 0.0
                    # Prefer exact apex domain over subdomains to prevent subdomain poisoning.
                    rank = (1 if is_exact else 0, score)
                    if not out["steam_login_secure"] or rank > best_steam_rank:
                        out["steam_login_secure"] = val
                        best_steam_rank = rank
                elif name == "sessionid":
                    if not out["session_id"] or (is_exact and not best_session_exact):
                        out["session_id"] = val
                        best_session_exact = is_exact
            elif _domain_matches(domain, "steampowered.com") and name == "steamRefresh_steam":
                if not is_steam_cookie_expired(val, now=now_ts):
                    out["has_steam_refresh"] = "1"
            elif _domain_matches(domain, "buff.163.com"):
                is_exact_buff = domain.lstrip(".") == "buff.163.com"
                if name == "session":
                    if not out["buff_session"] or (is_exact_buff and not best_buff_exact):
                        out["buff_session"] = val
                        best_buff_exact = is_exact_buff
                elif name == "Device-Id":
                    if not out["buff_device_id"] or (is_exact_buff and not best_buff_dev_exact):
                        out["buff_device_id"] = val
                        best_buff_dev_exact = is_exact_buff

        if out["steam_login_secure"]:
            decoded = urllib.parse.unquote(out["steam_login_secure"])
            m = re.search(r"(7656119\d{10})", decoded)
            if m:
                out["steam_id"] = m.group(1)
            if not out["session_id"]:
                out["session_id"] = "".join(
                    random.choice("0123456789abcdef") for _ in range(24)
                )
    except Exception:
        pass
    finally:
        if ws is not None:
            ws.close()
    return out
```

#### 修改点 1.2：`build_steam_autofill_js` 强制 `https:` 与官方 `hostname` 校验
- **锚点**：`src/cdp_auto_auth.py:391-460`（`build_steam_autofill_js`）
- **设计说明**：
  - 在注入脚本最顶部强制校验 `window.location.protocol === "https:"`，且 `hostname` 严格属于 `steamcommunity.com` / `login.steampowered.com` / `store.steampowered.com`（精确匹配或子域匹配，拒绝任何第三方钓鱼/跳转域），否则立即返回 `"UNSAFE_ORIGIN"`。
  - OpenID 自动点击仅允许在 `steamcommunity.com` 的 `/openid/` 路径触发。
  - 当调用方在提交账密后改为调用 `build_steam_autofill_js("", "", guard_code)` 时，脚本内不包含任何明文密码字面量。
- **完整替换代码**：

```python
def build_steam_autofill_js(
    username: str, password: str, two_factor_code: str = ""
) -> str:
    """
    Generates a safe DOM injection script for Steam's React login form
    (`https://steamcommunity.com/login/home/`) and Steam OpenID confirmation page
    (`https://steamcommunity.com/openid/login`).

    Hardened origin guard: refuses execution unless the active tab is served over
    `https:` from an official Steam login hostname (`steamcommunity.com` or
    `login.steampowered.com`).
    """
    u_json = json.dumps(username)
    p_json = json.dumps(password)
    c_json = json.dumps(two_factor_code)
    return f"""
(function() {{
  try {{
    var proto = String(window.location && window.location.protocol || "").toLowerCase();
    var host = String(window.location && window.location.hostname || "").toLowerCase();
    var path = String(window.location && window.location.pathname || "").toLowerCase();
    var isOfficialSteamHost = (
      host === "steamcommunity.com" ||
      host.endsWith(".steamcommunity.com") ||
      host === "login.steampowered.com" ||
      host === "store.steampowered.com"
    );
    if (proto !== "https:" || !isOfficialSteamHost) {{
      return "UNSAFE_ORIGIN";
    }}

    // 1. If on Steam OpenID authorization page for BUFF, auto-click Sign In (#imageLogin)
    if ((host === "steamcommunity.com" || host.endsWith(".steamcommunity.com")) && path.indexOf("/openid") === 0) {{
      var openidBtn = document.getElementById("imageLogin") || document.querySelector("input[type='submit'][name='action']");
      if (openidBtn) {{
        openidBtn.click();
        return "OPENID_CLICKED";
      }}
    }}

    // 2. Helper to set React controlled input value
    function setReactInput(el, val) {{
      if (!el || !val) return false;
      var nativeSetter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
      nativeSetter.call(el, val);
      el.dispatchEvent(new Event("input", {{ bubbles: true }}));
      el.dispatchEvent(new Event("change", {{ bubbles: true }}));
      return true;
    }}

    var uVal = {u_json};
    var pVal = {p_json};
    var cVal = {c_json};

    // Locate Steam React login inputs (first text input + first password input inside login form)
    var passInput = document.querySelector("input[type='password']");
    if (passInput && uVal && pVal && !window.__steamAutoFilled) {{
      var formScope = passInput.closest("form") || document;
      var textInputs = Array.from(formScope.querySelectorAll("input[type='text']"));
      var userInput = textInputs[0] || Array.from(document.querySelectorAll("input[type='text']"))[0];
      if (userInput) {{
        setReactInput(userInput, uVal);
        setReactInput(passInput, pVal);
        window.__steamAutoFilled = true;
        var submitBtn = formScope.querySelector("button[type='submit']") || document.querySelector("button[type='submit']");
        if (submitBtn) {{
          setTimeout(function() {{ submitBtn.click(); }}, 250);
        }}
        return "CREDENTIALS_SUBMITTED";
      }}
    }}

    // 3. If 5-char 2FA code was provided and 5 segmented inputs are visible
    if (cVal && cVal.length === 5 && !window.__guardAutoFilled) {{
      var codeInputs = Array.from(document.querySelectorAll("input[maxlength='1'], input[type='text'][autocomplete='off']"));
      if (codeInputs.length >= 5) {{
        for (var i = 0; i < 5; i++) {{
          setReactInput(codeInputs[i], cVal[i]);
        }}
        window.__guardAutoFilled = true;
        return "2FA_FILLED";
      }}
    }}
    return "WAITING";
  }} catch (e) {{
    return "ERR:" + e;
  }}
}})();
"""
```

---

### File 2：`src/buff_sync.py`（修复 `P0-9`）

#### 修改点 2.1：严格域名后缀匹配与过期 Cookie 过滤
- **锚点**：`src/buff_sync.py:325-330`（`BuffOrderSyncClient.login_via_steam_openid`）
- **完整替换代码**：

```python
            now_ts = time.time()
            best_buff_session = ""
            best_is_exact = False
            for ck in self.cookie_jar:
                ck_domain = str(getattr(ck, "domain", "") or "").strip().lower().lstrip(".")
                if not (ck_domain == "buff.163.com" or ck_domain.endswith(".buff.163.com")):
                    continue
                if ck.name != "session" or not ck.value:
                    continue
                ck_exp = getattr(ck, "expires", None)
                if ck_exp is not None:
                    try:
                        if float(ck_exp) > 0 and float(ck_exp) < now_ts:
                            continue
                    except (TypeError, ValueError):
                        pass
                is_exact = ck_domain == "buff.163.com"
                if not best_buff_session or (is_exact and not best_is_exact):
                    best_buff_session = ck.value
                    best_is_exact = is_exact
            if best_buff_session:
                self.buff_session = best_buff_session
                return True, "已通过 Steam OpenID 免密换取 BUFF 长效会话"
```

---

### File 3：`src/apple_server.py`（修复 `P0-6`, `P0-8`, `P0-9`, `P0-10`, `P1-12`, `P1-13`, `P1-16`, `P1-17`, `P1-18`, `P2-6`, `P2-7`）

#### 修改点 3.1：重构 `DESKTOP_BRIDGE_JS`（完整不截断）
- **锚点**：`src/apple_server.py:65-578`（`DESKTOP_BRIDGE_JS` 常量）
- **解决缺陷**：
  - `P0-6`：使用 `/*__SAF_CSRF_TOKEN_JSON__*/` 占位符在服务端注入进闭包局部变量 `var _csrfToken = ...;`，彻底删除 `window.__SAF_CSRF_TOKEN__`；标签含 `nonce="__SAF_CSP_NONCE__"`。
  - `P1-12`：`collectConfigFormPayload()` 仅在密码框非空时发送 `buff_session`/`steamdt_api_key`/`csqaq_api_token`（若用户显式设置了 `dataset.explicitClear === "true"` 则发送对应 `clear_* : true` 标记）。
  - `P1-13`：所有写请求统一校验 `r.ok && data.ok !== false`（通过 `bridgePostJson`），绝不吞错。
  - `P2-6`：`pollAutoLoginState` 增加 `_statePollInFlight` 锁、单调解析 `d.dataRevision`（`{seq}:{hash}`，仅当 `seq >= lastSeq` 且 `sig !== lastSig` 时才应用），同时解耦 `modalSettings` 自动关闭条件与 `inventorySync.inProgress`（改用独立 `data.autoLoginOnlyInProgress`）。
  - `P2-7`：Web Worker 成功启动后置 `_workerHeartbeatActive = true`，主线程 1.5s 定时器仅运行 `pollAutoLoginState()`，不再每 1.5s 额外触发 2 次重复 `/api/heartbeat` POST（Worker 不可用或出错时自动降级回主线程心跳）。
- **完整替换代码**：

```python
DESKTOP_BRIDGE_JS = r"""
<script nonce="__SAF_CSP_NONCE__">
(function() {
  if (window.location.hostname !== "127.0.0.1" && window.location.hostname !== "localhost") {
    return;
  }
  // Private closure CSRF token (never exposed on window)
  var _csrfToken = __SAF_CSRF_TOKEN_JSON__;
  window.__safDesktopBridge = true;

  if (typeof window.fetch === "function" && !window.__safFetchWrapped) {
    window.__safFetchWrapped = true;
    var _origFetch = window.fetch.bind(window);
    window.fetch = function(input, init) {
      try {
        var urlStr = typeof input === "string" ? input : ((input && input.url) || "");
        var method = ((init && init.method) || "GET").toUpperCase();
        var isSameOriginApi = (
          urlStr.indexOf("/api/") === 0 ||
          urlStr.indexOf(window.location.origin + "/api/") === 0
        );
        if (method !== "GET" && method !== "HEAD" && isSameOriginApi && _csrfToken) {
          init = Object.assign({}, init || {});
          var hdrs = new Headers(init.headers || {});
          if (!hdrs.has("X-CSRF-Token")) {
            hdrs.set("X-CSRF-Token", _csrfToken);
          }
          init.headers = hdrs;
        }
      } catch (e) {}
      return _origFetch(input, init);
    };
  }

  function bridgePostJson(url, payload) {
    return fetch(url, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload || {})
    }).then(function(r) {
      return r.text().then(function(txt) {
        var data = null;
        try { data = txt ? JSON.parse(txt) : {}; } catch (e) { data = null; }
        if (!r.ok || !data || data.ok === false) {
          var msg = (data && (data.error || data.message)) || ("HTTP " + r.status);
          var err = new Error(msg);
          err.status = r.status;
          err.payload = data;
          throw err;
        }
        return data;
      });
    });
  }
  window.safPostJson = bridgePostJson;

  // 1. Single-path Web Worker Heartbeat (fallback to main-thread only if Worker unavailable)
  var _workerHeartbeatActive = false;
  function sendHeartbeat() {
    fetch("/api/heartbeat", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: "{}",
      keepalive: true
    }).catch(function() {});
  }

  function _parseStateRevSeq(rev) {
    if (typeof rev !== "string") return -1;
    var idx = rev.indexOf(":");
    if (idx <= 0) return -1;
    var n = parseInt(rev.slice(0, idx), 10);
    return isNaN(n) ? -1 : n;
  }

  var _statePollInFlight = false;
  var _lastAppliedStateSeq = -1;
  function pollAutoLoginState() {
    if (typeof state === "undefined" || _statePollInFlight) return;
    _statePollInFlight = true;
    fetch("/api/state")
      .then(function(r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function(res) {
        if (!res || !res.ok || !res.data) return;
        var d = res.data;
        var sig = d.dataRevision || [
          d.dataSource || "",
          d.strategy || "",
          d.enablePyramid ? "1" : "0",
          d.patrolEnabled ? "1" : "0",
          d.targetSellByDate || "",
          (d.items || []).length,
          d.sellableTotal || 0,
          (d.items || []).filter(function(x) { return x.excludedSelfUse; }).length,
          (d.items || []).reduce(function(a, x) { return a + (x.pendingQuantity || 0); }, 0),
          (d.items || []).reduce(function(a, x) { return a + (x.listedQuantity || 0) + (x.myListedCount || 0); }, 0),
          d.cooldownTotal || 0,
          d.myListedTotal || 0,
          d.sessionExpired ? "1" : "0",
          d.protectedContextError || "",
          d.lastSyncMessage || "",
          d.autoLoginStatus || "",
          d.autoLoginInProgress ? "1" : "0",
          (d.inventorySync && d.inventorySync.state) || "",
          (d.inventorySync && d.inventorySync.inProgress) ? "1" : "0",
          (d.inventorySync && d.inventorySync.currentIndex) || 0,
          (d.inventorySync && d.inventorySync.totalGroups) || 0,
          (d.inventorySync && d.inventorySync.phaseText) || "",
          (d.listingSync && d.listingSync.state) || "",
          (d.listingSync && d.listingSync.inProgress) ? "1" : "0",
          (d.listingSync && d.listingSync.rateLimited) ? "1" : "0",
          d.backgroundMarketRefreshing ? "1" : "0"
        ].join("|");
        var revSeq = _parseStateRevSeq(d.dataRevision);
        if (revSeq >= 0 && revSeq < _lastAppliedStateSeq) {
          // Drop stale out-of-order poll response
          return;
        }
        // Avoid re-rendering every 1.5s; only apply real changes.
        if (sig !== window.__safLastStateSig) {
          if (revSeq >= 0) _lastAppliedStateSeq = revSeq;
          window.__safLastStateSig = sig;
          window.applyBackendStatePayload(d);
        }
      })
      .catch(function() {})
      .finally(function() {
        _statePollInFlight = false;
      });
  }

  try {
    var workerBlob = new Blob([
      "var cfg = null;" +
      "onmessage = function(e) { if (e && e.data && e.data.origin) cfg = e.data; };" +
      "setInterval(function() {" +
      "  if (cfg && typeof fetch === 'function') {" +
      "    var h = {'Content-Type': 'application/json'};" +
      "    if (cfg.csrf) h['X-CSRF-Token'] = cfg.csrf;" +
      "    fetch(cfg.origin + '/api/heartbeat', {method: 'POST', headers: h, body: '{}'}).catch(function() {});" +
      "  }" +
      "}, 1500);"
    ], {type: "application/javascript"});
    var workerUrl = URL.createObjectURL(workerBlob);
    var hbWorker = new Worker(workerUrl);
    hbWorker.onerror = function() { _workerHeartbeatActive = false; };
    hbWorker.postMessage({origin: window.location.origin, csrf: _csrfToken || ""});
    _workerHeartbeatActive = true;
  } catch (e) {
    _workerHeartbeatActive = false;
  }

  sendHeartbeat();
  setInterval(function() {
    if (!_workerHeartbeatActive) {
      sendHeartbeat();
    }
    pollAutoLoginState();
  }, 1500);

  document.addEventListener("visibilitychange", function() {
    if (!document.hidden) {
      sendHeartbeat();
      if (typeof state !== "undefined" && state.configSummary && state.configSummary.has_steam_cookie) {
        var ttlMs = Math.max(1800, Number(state.priceCacheTtlSec) || 1800) * 1000;
        var lastAt = Number(window.__safLastSyncFinishedAt || 0);
        var syncRunning = Boolean(state.inventorySync && state.inventorySync.inProgress);
        var batchRunning = Boolean(window.__safBatchActive);
        if (lastAt > 0 && !syncRunning && !batchRunning && (Date.now() - lastAt) >= ttlMs) {
          triggerLivePullRealInventory("incremental", {silent: true});
        }
      }
    }
  });
  window.addEventListener("focus", sendHeartbeat);

  window.addEventListener("pagehide", function() {
    if (navigator.sendBeacon) {
      var payload = JSON.stringify({csrfToken: _csrfToken || ""});
      navigator.sendBeacon("/api/window_closed", new Blob([payload], {type: "application/json"}));
    }
  });

  // 2. Apply backend state payload (including real inventory and empty state)
  window.applyBackendStatePayload = function(data) {
    if (!data || typeof state === "undefined") return;
    var revSeq = _parseStateRevSeq(data.dataRevision);
    if (revSeq >= 0 && revSeq > _lastAppliedStateSeq) {
      _lastAppliedStateSeq = revSeq;
    }
    if (data.dataRevision) {
      window.__safLastStateSig = data.dataRevision;
    }
    if (data.feeConfig && typeof state !== "undefined") {
      state.feeConfig = data.feeConfig;
    }
    state.strategy = data.strategy || state.strategy;
    if (data.targetSellByDate !== undefined) state.targetSellByDate = data.targetSellByDate || "";
    if (data.lastPatrolReport !== undefined) state.lastPatrolReport = data.lastPatrolReport;
    state.enablePyramid = data.enablePyramid !== undefined ? data.enablePyramid : state.enablePyramid;
    state.patrolEnabled = data.patrolEnabled !== undefined ? data.patrolEnabled : state.patrolEnabled;
    state.dataSource = data.dataSource || "empty";
    state.lastSyncMessage = data.lastSyncMessage || "";
    state.steamId = data.steamId || "";
    state.ledgerOrderCount = data.ledgerOrderCount || 0;
    state.sellableTotal = data.sellableTotal || 0;
    state.cooldownTotal = data.cooldownTotal || 0;
    state.myListedTotal = data.myListedTotal || 0;
    state.myUnverifiedTotal = data.myUnverifiedTotal || 0;
    state.sessionExpired = Boolean(data.sessionExpired);
    state.protectedContextError = data.protectedContextError || "";
    state.connectionStatus = data.connectionStatus || state.connectionStatus;
    state.configSummary = data.configSummary || state.configSummary || {};
    if (data.priceCacheTtlSec !== undefined) {
      state.priceCacheTtlSec = Number(data.priceCacheTtlSec) || 1800;
    }
    state.backgroundMarketRefreshing = Boolean(data.backgroundMarketRefreshing);
    var wasInvSyncing = Boolean(state.inventorySync && state.inventorySync.inProgress);
    var nextInvSyncing = Boolean(data.inventorySync && data.inventorySync.inProgress);
    if ((wasInvSyncing && !nextInvSyncing) || (!window.__safLastSyncFinishedAt && data.dataSource === "real" && !nextInvSyncing)) {
      window.__safLastSyncFinishedAt = Date.now();
    }
    var routeEl = document.getElementById("steamRoute");
    if (routeEl) routeEl.textContent = "当前 Steam 连接方式 · " + (state.configSummary.steam_route || "待检测");
    state.inventorySync = data.inventorySync || state.inventorySync || {
      state: "idle",
      inProgress: false,
      phaseText: "",
      currentIndex: 0,
      totalGroups: 0,
      elapsedSec: 0
    };
    state.listingSync = data.listingSync || state.listingSync || {
      state: "idle",
      inProgress: false,
      rateLimited: false,
      usingCachedSnapshot: false,
      phaseText: "",
      lastError: ""
    };

    if (Array.isArray(data.manifestCatalog || data.marketCatalog)) {
      state.marketCatalog = data.marketCatalog || data.manifestCatalog;
    }
    if (Array.isArray(data.items)) {
      var prevItem = (state.items || []).find(function(x) { return x.id === state.selectedId; });
      var prevHash = prevItem ? prevItem.hashName : (state.selectedHashName || "");
      state.items = data.items;
      var matchedByHash = prevHash ? state.items.find(function(x) { return x.hashName === prevHash; }) : null;
      if (matchedByHash) {
        state.selectedId = matchedByHash.id;
        state.selectedHashName = matchedByHash.hashName;
      } else if (!state.items.some(function(x) { return x.id === state.selectedId; })) {
        state.selectedId = state.items.length ? state.items[0].id : "";
        state.selectedHashName = state.items.length ? state.items[0].hashName : "";
      }
    }
    // Decouple modal auto-close from background inventorySync.inProgress:
    // only close modalSettings when an actual auto-login flow finishes.
    var wasAutoLoginOnly = Boolean(state.autoLoginOnlyInProgress);
    var nextAutoLoginOnly = data.autoLoginOnlyInProgress !== undefined
      ? Boolean(data.autoLoginOnlyInProgress)
      : Boolean(data.autoLoginInProgress && !(state.inventorySync && state.inventorySync.inProgress));
    state.autoLoginOnlyInProgress = nextAutoLoginOnly;
    state.autoLoginInProgress = Boolean(data.autoLoginInProgress || (state.inventorySync && state.inventorySync.inProgress));
    state.autoLoginStatus = data.autoLoginStatus || "";
    var bannerEl = document.getElementById("autoLoginLiveBanner");
    var bannerTxt = document.getElementById("autoLoginLiveText");
    if (bannerEl && bannerTxt) {
      if (state.autoLoginInProgress && state.autoLoginStatus) {
        bannerEl.classList.remove("hidden");
        bannerTxt.textContent = state.autoLoginStatus;
      } else {
        bannerEl.classList.add("hidden");
      }
    }
    if (wasAutoLoginOnly && !nextAutoLoginOnly && state.dataSource === "real" && document.getElementById("modalSettings")) {
      document.getElementById("modalSettings").classList.add("hidden");
    }
    if (typeof updateDataSourceBadges === "function") {
      updateDataSourceBadges();
    }
    if (typeof updateLoginSessionUI === "function") {
      updateLoginSessionUI();
    }
    if (typeof renderAll === "function") {
      renderAll();
    }
  };

  function collectConfigFormPayload() {
    var proxyEl = document.getElementById("cfgProxy");
    var payload = {
      smart_cookie_paste: (document.getElementById("inputSmartCookiePaste") || {}).value || "",
      steam_login_secure: (document.getElementById("cfgSteamLoginSecure") || {}).value || "",
      session_id: (document.getElementById("cfgSessionId") || {}).value || "",
      proxy_url: (proxyEl || {}).value || "",
      steam_direct: proxyEl ? proxyEl.dataset.direct === "true" : true,
      steam_proxy_fallback: proxyEl ? proxyEl.dataset.strict !== "true" : true,
      remember_login: !!(document.getElementById("chkRememberLogin") || {}).checked
    };
    // Only include secret fields when non-empty, or pass explicit clear_* flag.
    var secretFieldMap = [
      {elId: "cfgBuffSession", key: "buff_session", clearKey: "clear_buff_session"},
      {elId: "cfgSteamDtKey", key: "steamdt_api_key", clearKey: "clear_steamdt_api_key"},
      {elId: "cfgCsqaqToken", key: "csqaq_api_token", clearKey: "clear_csqaq_api_token"}
    ];
    secretFieldMap.forEach(function(item) {
      var el = document.getElementById(item.elId);
      if (!el) return;
      var val = String(el.value || "").trim();
      if (val) {
        payload[item.key] = val;
      } else if (el.dataset && el.dataset.explicitClear === "true") {
        payload[item.clearKey] = true;
      }
    });
    return payload;
  }

  function saveConfigToBackend() {
    return bridgePostJson("/api/save_config", collectConfigFormPayload()).then(function(res) {
      ["cfgBuffSession", "cfgSteamDtKey", "cfgCsqaqToken"].forEach(function(id) {
        var el = document.getElementById(id);
        if (el && el.dataset) delete el.dataset.explicitClear;
      });
      return res;
    });
  }
  window.saveConfigToBackend = saveConfigToBackend;

  function triggerLivePullRealInventory(mode, options) {
    var opts = options || {};
    var silent = Boolean(opts.silent);
    var syncMode = (mode === "full") ? "full" : ((mode === "smart") ? "smart" : "incremental");
    var hasCookieInput = !!(((document.getElementById("cfgSteamLoginSecure") || {}).value || "").trim() ||
      ((document.getElementById("inputSmartCookiePaste") || {}).value || "").trim());
    var hasSavedCookie = typeof state !== "undefined" && state.configSummary && state.configSummary.has_steam_cookie;
    if (!hasCookieInput && !hasSavedCookie) {
      if (silent) return Promise.resolve();
      var ms = document.getElementById("modalSettings");
      if (ms) ms.classList.remove("hidden");
      if (typeof showToast === "function") showToast("👉 请先登录 Steam 或粘贴 steamLoginSecure 再拉取库存");
      return Promise.resolve();
    }
    if (typeof state !== "undefined" && state.inventorySync && state.inventorySync.inProgress) {
      if (!silent && typeof showToast === "function") showToast("⏳ 正在同步中，请稍候...");
      if (typeof renderAll === "function") renderAll();
      return Promise.resolve();
    }
    if (typeof state !== "undefined") {
      var hasExisting = Array.isArray(state.items) && state.items.some(function(x) { return !x.isMarketWatch; });
      state.inventorySync = {
        state: "fetching_inventory",
        inProgress: true,
        phaseText: syncMode === "full"
          ? "正在全量刷新盘口行情..."
          : "正在按需同步库存、挂单与过期行情...",
        currentIndex: 0,
        totalGroups: 0,
        elapsedSec: 0
      };
      if (!hasExisting) {
        state.lastSyncMessage = state.inventorySync.phaseText;
      }
      if (typeof renderAll === "function") renderAll();
    }
    if (!silent && typeof showToast === "function") {
      if (syncMode === "full") {
        showToast("🔄 正在强制全量刷新全部盘口行情，请稍候...");
      } else if (!(typeof state !== "undefined" && Array.isArray(state.items) && state.items.some(function(x) { return !x.isMarketWatch; }))) {
        showToast("⚡ 正在连接 Steam 加载真实库存...");
      }
    }
    var reqPromise = silent
      ? Promise.resolve()
      : saveConfigToBackend();
    return reqPromise
      .then(function() {
        return bridgePostJson("/api/fetch_inventory", {async_mode: true, mode: syncMode});
      })
      .then(function(res) {
        if (res && res.state) window.applyBackendStatePayload(res.state);
        if (!silent && document.getElementById("modalSettings")) {
          document.getElementById("modalSettings").classList.add("hidden");
        }
      })
      .catch(function(err) {
        var errPayload = err && err.payload;
        if (errPayload && errPayload.state) window.applyBackendStatePayload(errPayload.state);
        if (typeof state !== "undefined" && state.inventorySync) {
          state.inventorySync.inProgress = false;
          state.inventorySync.state = "error";
          state.inventorySync.phaseText = "拉取库存请求异常: " + ((err && err.message) || err);
          if (typeof renderAll === "function") renderAll();
        }
        if (!silent && typeof showToast === "function") {
          showToast("⚠️ 拉取库存失败: " + ((err && err.message) || err));
        }
        if (!silent && document.getElementById("modalSettings")) {
          document.getElementById("modalSettings").classList.remove("hidden");
        }
      });
  }
  window.triggerLivePullRealInventory = triggerLivePullRealInventory;

  function triggerLiveTestConnections() {
    if (typeof showToast === "function") showToast("📡 正在实测四路接口连通性...");
    return saveConfigToBackend()
      .then(function() {
        return bridgePostJson("/api/test_connections", {});
      })
      .then(function(res) {
        if (res && res.state) window.applyBackendStatePayload(res.state);
        var st = (res && res.connectionStatus && res.connectionStatus.steam) || {};
        if (typeof showToast === "function") {
          showToast(st.ok ? ("✅ Steam 接口连通成功: " + st.message) : ("⚠️ Steam 接口未连通: " + (st.message || "")));
        }
      })
      .catch(function(err) {
        if (typeof showToast === "function") showToast("⚠️ 接口诊断异常: " + ((err && err.message) || err));
      });
  }

  window.addEventListener("DOMContentLoaded", function() {
    fetch("/api/state")
      .then(function(r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function(res) {
        if (res && res.ok && res.data) {
          window.applyBackendStatePayload(res.data);
          var cs = res.data.configSummary || {};
          if (typeof window.setSteamProxyForm === "function") {
            window.setSteamProxyForm(cs.proxy_url || "", cs.steam_direct !== false && !cs.proxy_url, cs.steam_proxy_fallback === false);
          }
          if (cs.session_id && document.getElementById("cfgSessionId")) {
            document.getElementById("cfgSessionId").value = cs.session_id;
          }
          if (cs.steam_id && cs.has_steam_cookie) {
            var recBanner = document.getElementById("steamRecognizeBanner");
            var recTxt = document.getElementById("steamRecText");
            if (recBanner && recTxt) {
              recBanner.className = "p-3 rounded-xl bg-[#34C759]/12 border border-[#34C759]/25 flex items-center justify-between";
              recTxt.className = "font-semibold text-[#248A3D]";
              recTxt.textContent = "已读取本地保存的 SteamID: " + cs.steam_id + " (可直接点击拉取真实库存)";
            }
          }
        }
      })
      .catch(function() {});

    ["btnPullRealInventory", "btnStripLoadReal", "btnSaveAndPullReal"].forEach(function(id) {
      var el = document.getElementById(id);
      if (el) {
        el.addEventListener("click", function() {
          triggerLivePullRealInventory("smart");
        });
      }
    });

    ["btnFullRefreshMarket", "btnStripFullRefresh"].forEach(function(id) {
      var el = document.getElementById(id);
      if (el) {
        el.addEventListener("click", function() {
          triggerLivePullRealInventory("full");
        });
      }
    });

    var btnTestConn = document.getElementById("btnTestAllConnections");
    if (btnTestConn) {
      btnTestConn.addEventListener("click", function() {
        triggerLiveTestConnections();
      });
    }

    var btnSaveCfg = document.getElementById("btnSaveSettings");
    if (btnSaveCfg) {
      btnSaveCfg.addEventListener("click", function() {
        saveConfigToBackend()
          .then(function(res) {
            if (res && res.state) window.applyBackendStatePayload(res.state);
            if (typeof showToast === "function") showToast("💾 账号配置已保存；登录状态按「记住登录」设置处理");
          })
          .catch(function(err) {
            if (typeof showToast === "function") showToast("⚠️ 配置保存失败: " + ((err && err.message) || err));
          });
      });
    }

    var btnSaveLogin = document.getElementById("btnSaveLoginSession");
    if (btnSaveLogin) {
      btnSaveLogin.addEventListener("click", function() {
        saveConfigToBackend()
          .then(function() {
            return bridgePostJson("/api/save_login_session", {});
          })
          .then(function(res) {
            if (res && res.state) window.applyBackendStatePayload(res.state);
            if (res && res.message && typeof showToast === "function") showToast(res.message);
          })
          .catch(function(err) {
            if (typeof showToast === "function") showToast("⚠️ 保存登录状态失败: " + ((err && err.message) || err));
          });
      });
    }

    var btnClearLogin = document.getElementById("btnClearLoginSession");
    if (btnClearLogin) {
      btnClearLogin.addEventListener("click", function() {
        if (!window.confirm("确定清除已保存的 Steam 登录状态？下次启动需要重新登录。")) return;
        bridgePostJson("/api/clear_login_session", {})
          .then(function(res) {
            if (res && res.state) window.applyBackendStatePayload(res.state);
            if (res && res.message && typeof showToast === "function") showToast(res.message);
          })
          .catch(function(err) {
            if (typeof showToast === "function") showToast("⚠️ 清除登录状态失败: " + ((err && err.message) || err));
          });
      });
    }

    var btnAutoLogin = document.getElementById("btnStartAutoLogin");
    if (btnAutoLogin) {
      btnAutoLogin.addEventListener("click", function() {
        var u = (document.getElementById("inputSteamUsername") || {}).value || "";
        var p = (document.getElementById("inputSteamPassword") || {}).value || "";
        var g = (document.getElementById("inputSteamGuardCode") || {}).value || "";
        saveConfigToBackend()
          .then(function() {
            return bridgePostJson("/api/auto_login", {username: u, password: p, guardCode: g});
          })
          .then(function(res) {
            if (res && res.state) window.applyBackendStatePayload(res.state);
            if (res && res.message && typeof showToast === "function") showToast(res.message);
          })
          .catch(function(err) {
            if (typeof showToast === "function") showToast("⚠️ 启动自动登录失败: " + ((err && err.message) || err));
          });
      });
    }

    ["btnRunBuffAutoSync", "btnWizardBuffAutoLogin"].forEach(function(id) {
      var el = document.getElementById(id);
      if (el) {
        el.addEventListener("click", function() {
          saveConfigToBackend()
            .then(function() {
              return bridgePostJson("/api/sync_buff", {pastedText: ""});
            })
            .then(function(res) {
              if (res && res.state) window.applyBackendStatePayload(res.state);
              if (res && res.message && typeof showToast === "function") showToast(res.message);
            })
            .catch(function(err) {
              if (typeof showToast === "function") showToast("⚠️ 同步 BUFF 买单失败: " + ((err && err.message) || err));
            });
        });
      }
    });

    var btnParseOrders = document.getElementById("btnParsePastedOrders");
    if (btnParseOrders) {
      btnParseOrders.addEventListener("click", function() {
        var txt = (document.getElementById("txtPasteOrders") || {}).value || "";
        if (txt.trim()) {
          bridgePostJson("/api/sync_buff", {pastedText: txt})
            .then(function(res) {
              if (res && res.state) window.applyBackendStatePayload(res.state);
              if (res && res.message && typeof showToast === "function") showToast(res.message);
            })
            .catch(function(err) {
              if (typeof showToast === "function") showToast("⚠️ 解析 BUFF 账单失败: " + ((err && err.message) || err));
            });
        }
      });
    }
  });
})();
</script>
"""
```

#### 修改点 3.2：单调时钟字段、`touch_heartbeat`、`mark_window_closed` 与单调状态序号（`P1-18`, `P2-6`）
- **锚点**：`src/apple_server.py:748-756`（`AppleDesktopBackend.__init__` 尾部）及 `src/apple_server.py:827-834`
- **完整替换代码（L748-756）**：

```python
        self.cdp_port: int = DEFAULT_CDP_PORT
        self.auto_login_in_progress: bool = False
        self.auto_login_status: str = ""
        self.started_at: float = time.monotonic()
        self.last_active_ts: float = time.monotonic()
        self.has_connected: bool = False
        self.close_requested_ts: Optional[float] = None
        self._state_seq: int = 0
        self._state_seq_lock = threading.Lock()
```

- **完整替换代码（L827-834）**：

```python
    def touch_heartbeat(self) -> None:
        self.last_active_ts = time.monotonic()
        self.has_connected = True
        self.close_requested_ts = None

    def mark_window_closed(self) -> None:
        self.close_requested_ts = time.monotonic()

    def _next_state_seq(self) -> int:
        with self._state_seq_lock:
            self._state_seq += 1
            return self._state_seq
```

#### 修改点 3.3：`get_state_payload` 单调 `dataRevision` 与独立 `autoLoginOnlyInProgress`（`P2-6`）
- **锚点**：`src/apple_server.py:3522-3552`
- **兼容性说明**：保留 `"dataRevision"` 字段且格式为 `f"{seq}:{rev_hash}"`（`seq` 单调递增，前端仅当 `seq >= lastAppliedSeq` 且完整 `dataRevision` 变更时才应用），完全兼容 `tests/test_v29_seamless_refresh.py:282-283` 对 `d.dataRevision` 的断言；同时新增 `"autoLoginOnlyInProgress": bool(self.auto_login_in_progress)` 供前端解耦设置弹窗关闭条件。
- **完整替换代码**：

```python
        rev_hash = hashlib.sha1(
            json.dumps(rev_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]
        with self._state_seq_lock:
            if getattr(self, "_last_rev_hash", None) != rev_hash:
                self._state_seq += 1
                self._last_rev_hash = rev_hash
            seq_num = self._state_seq
        data_revision = f"{seq_num}:{rev_hash}"
        return {
            "strategy": strat,
            "targetSellByDate": getattr(self.config, "target_sell_by_date", "") or "",
            "deadlineUrgentHours": float(getattr(self.config, "deadline_urgent_hours", 36.0) or 36.0),
            "lastPatrolReport": copy.deepcopy(self.last_patrol_report),
            "enablePyramid": pyr,
            "patrolEnabled": self.config.patrol_enabled,
            "dataSource": self.data_source,
            "dataRevision": data_revision,
            "priceCacheTtlSec": price_cache_ttl_sec,
            "backgroundMarketRefreshing": bg_market_refreshing,
            "lastSyncMessage": last_sync_message,
            "lastDiff": {
                key: self.last_diff.get(key)
                for key in (
                    "addedCount",
                    "removedCount",
                    "unfrozenCount",
                    "reusedHashCount",
                    "totalHashCount",
                    "firstRun",
                )
                if key in self.last_diff
            },
            "autoLoginInProgress": bool(self.auto_login_in_progress or sync_in_progress),
            "autoLoginOnlyInProgress": bool(self.auto_login_in_progress),
            "autoLoginStatus": auto_login_status,
```

#### 修改点 3.4：抽离 `_clear_account_runtime_state()` 并修复 `save_config_dict()` 与 `clear_login_session()`（`P1-12`, `P1-17`）
- **锚点**：`src/apple_server.py:3760-3898`（`save_config_dict` Cookie/密钥更新段及 `clear_login_session`）
- **完整替换代码**：

```python
    def _clear_account_runtime_state(self, new_steam_id: str = "") -> None:
        """Reset all in-memory account-scoped valuations, active listings, and snapshot caches.

        Called on explicit logout (`clear_login_session`) and whenever `steam_id`
        changes to a different account, preventing cross-account state leakage.
        """
        with self._valuations_lock:
            self._tier2_generation = getattr(self, "_tier2_generation", 0) + 1
            self.valuations = []
            self.market_watch_valuations = []
            self.active_market_listings = []
            self.data_source = "empty"
            self.last_sync_message = "账号已切换或已登出，等待拉取新账号库存"
            self.last_diff = {}
            self.last_patrol_report = None
            self.session_expired = False
            self.protected_context_error = ""
            self._settings_revision += 1
        self._set_listing_sync_state(
            state="idle",
            inProgress=False,
            rateLimited=False,
            usingCachedSnapshot=False,
            phaseText="",
            lastError="",
            updatedAt=0.0,
        )
        self.snapshot_cache = InventorySnapshotCache(
            getattr(self.config, "inventory_cache_file", "inventory_cache.json"),
            str(new_steam_id or ""),
        )
        self._reset_auth_and_channel_state()
```

在 `save_config_dict` 中替换 L3761-3846：

```python
        prev_sec = str(self.config.steam_login_secure or "")
        prev_sid = str(self.config.steam_id or "")
        smart_parsed_sec = False
        raw_smart = str(payload.get("smart_cookie_paste") or payload.get("steam_login_secure") or "").strip()
        if raw_smart:
            parsed = self.smart_parse_cookie_input(raw_smart)
            if parsed["steam_login_secure"]:
                self.config.steam_login_secure = parsed["steam_login_secure"]
                smart_parsed_sec = True
            if parsed["session_id"] and not payload.get("session_id"):
                self.config.session_id = parsed["session_id"]
            if parsed["steam_id"]:
                self.config.steam_id = parsed["steam_id"]

        # P1-12: Only proxy_url may be cleared by an empty string; secrets require
        # non-empty values or an explicit `clear_<key>: true` flag.
        for key in (
            "steam_login_secure",
            "session_id",
            "proxy_url",
            "buff_session",
            "steamdt_api_key",
            "csqaq_api_token",
        ):
            # P1-17: Never let raw multi-cookie paste overwrite smart_parse_cookie_input().
            if key == "steam_login_secure" and smart_parsed_sec:
                continue
            if key in payload and payload[key] is not None:
                val = str(payload[key]).strip()
                if key == "proxy_url" or val:
                    setattr(self.config, key, val)

        for secret_key, clear_flag in (
            ("buff_session", "clear_buff_session"),
            ("steamdt_api_key", "clear_steamdt_api_key"),
            ("csqaq_api_token", "clear_csqaq_api_token"),
        ):
            if payload.get(clear_flag) is True and not str(payload.get(secret_key) or "").strip():
                setattr(self.config, secret_key, "")

        if "steam_direct" in payload:
            self.config.steam_direct = payload["steam_direct"]
            if self.config.steam_direct:
                self.config.proxy_url = ""
        elif payload.get("proxy_url"):
            self.config.steam_direct = False
        if "steam_proxy_fallback" in payload:
            self.config.steam_proxy_fallback = payload["steam_proxy_fallback"]
        if previous_route != (self.config.steam_direct, self.config.proxy_url, self.config.steam_proxy_fallback):
            self.client._system_read_until = 0.0
            # A real server cooldown still applies after switching routes.
            if not self.client.listings_breaker_remaining_sec():
                self.client.reset_listings_channel_state()
                self._set_listing_sync_state(
                    state="idle", rateLimited=False, lastError="", phaseText="网络设置已更新"
                )

        floor_changed = False
        for key in ("min_price_cny", "min_acceptable_price_cny", "pricing_floor_ratio"):
            if key not in payload:
                continue
            raw_val = payload.get(key)
            if raw_val is None or raw_val == "":
                if key == "min_acceptable_price_cny":
                    setattr(self.config, key, None)
                    floor_changed = True
                continue
            try:
                val = float(raw_val)
            except (TypeError, ValueError):
                continue
            if val >= 0:
                setattr(self.config, key, round(val, 2))
                floor_changed = True

        if floor_changed:
            with self._valuations_lock:
                self._settings_revision += 1
                for v in self.valuations:
                    self._apply_current_settings_to_valuation(v)

        if self.config.steam_login_secure:
            decoded = urllib.parse.unquote(self.config.steam_login_secure)
            m_id = re.search(r"(7656119\d{10})", decoded)
            if m_id:
                self.config.steam_id = m_id.group(1)
            if not self.config.session_id:
                self.config.session_id = "".join(
                    random.choice("0123456789abcdef") for _ in range(24)
                )
            if self.config.remember_login:
                self.config.login_session_saved_at = dt.datetime.now().strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
        if not self.config.remember_login:
            self.config.login_session_saved_at = ""

        new_sid = str(self.config.steam_id or "")
        if prev_sid and new_sid and new_sid != prev_sid:
            self._clear_account_runtime_state(new_steam_id=new_sid)
        elif str(self.config.steam_login_secure or "") != prev_sec:
            self._reset_auth_and_channel_state()

        PersistenceManager.save_config(
            self.config, include_secrets=self.config.remember_login
        )
```

替换 `clear_login_session`（L3871-3898）：

```python
    def clear_login_session(self) -> Tuple[bool, str]:
        """Remove persisted and in-memory Steam/BUFF cookies and clear account runtime state."""
        self.touch_heartbeat()
        self.config.steam_login_secure = ""
        self.config.session_id = ""
        self.config.steam_id = ""
        self.config.buff_session = ""
        self.config.buff_device_id = ""
        self.config.login_session_saved_at = ""
        PersistenceManager.save_config(self.config, include_secrets=False)
        self.buff_client.steam_session_id = ""
        self.buff_client.steam_login_secure = ""
        self.buff_client.buff_session = ""
        self.buff_client.buff_device_id = ""
        self._clear_account_runtime_state(new_steam_id="")
        self.connection_status["steam"] = {
            "ok": False,
            "configured": False,
            "message": "已清除登录状态",
        }
        self.connection_status["buff"] = {
            "ok": len(self.purchase_ledger.orders) > 0,
            "configured": len(self.purchase_ledger.orders) > 0,
            "message": f"本地账本已有 {len(self.purchase_ledger.orders)} 笔买单"
            if len(self.purchase_ledger.orders) > 0
            else "未配置 BUFF 会话或账单",
        }
        return True, "已清除登录状态；当前会话的 Cookie 与内存缓存均已移除。"
```

#### 修改点 3.5：`try_sync_cookies_from_cdp` 与 `start_automated_account_login`（`P0-8`, `P0-9`, `P1-16`, `P1-17`）
- **锚点**：`src/apple_server.py:4817-4861` 及 `src/apple_server.py:4938-5061`
- **关键逻辑**：
  1. `try_sync_cookies_from_cdp(self, allow_refresh: bool = False, allow_account_switch: bool = False, force_extract: bool = False) -> bool`：
     - `if not allow_refresh and not force_extract and not self.config.remember_login: return False`（修复 `P1-16`：`remember_login=False` 下用户主动自动登录传 `force_extract=True` 可正常提取到内存，但落盘仍严格受 `include_secrets=self.config.remember_login` 约束）。
     - **所有路径**（无论 `allow_refresh` 为何值）在 `prev_sid` 非空且 `extracted_sid` 非空且 `extracted_sid != prev_sid` 时，除非 `allow_account_switch=True`，否则直接 `return False` 拒绝跨号覆盖（修复 `P0-8`，同时兼容 `tests/test_cdp_auto_auth.py` 中初始 `steam_id == ""` 的首次提取场景）。
     - 合法切号（`allow_account_switch=True` 且 `prev_sid` 变更为 `extracted_sid`）时立即调用 `self._clear_account_runtime_state(new_steam_id=extracted_sid)`（修复 `P1-17`）。
  2. `start_automated_account_login`：
     - 记录 `prev_sec = str(self.config.steam_login_secure or "")` 与 `has_explicit_creds = bool(username.strip() and password)`。
     - 账密一旦返回 `"CREDENTIALS_SUBMITTED"` 后立即置 `credentials_submitted = True`，后续轮询仅发送 `guard_only_js = build_steam_autofill_js("", "", guard_code.strip())`（彻底停止发送含明文密码的脚本，修复 `P0-9`）。
     - 捕获 Steam Cookie 时传 `allow_account_switch=True, force_extract=True`，并在用户显式提交了账密且 `prev_sec` 非空时要求新捕获的 `steam_login_secure != prev_sec`（或 `credentials_submitted` 后至少等待 1 轮避免 Edge 旧会话首轮短路，修复 `P1-16`）。
     - `close_cdp_tab(self.cdp_port, tab_id)` 移入外层 `finally:`，确保 90s 超时或任意异常均关闭辅助登录标签页（修复 `P1-16`）。
- **完整替换代码（`try_sync_cookies_from_cdp`）**：

```python
    def try_sync_cookies_from_cdp(
        self,
        allow_refresh: bool = False,
        allow_account_switch: bool = False,
        force_extract: bool = False,
    ) -> bool:
        """Attempts to pull logged-in Steam & BUFF cookies directly from Edge memory via CDP."""
        if not allow_refresh and not force_extract and not self.config.remember_login:
            return False
        extracted = (
            refresh_steam_session_via_cdp(self.cdp_port)
            if allow_refresh
            else extract_cookies_from_cdp(self.cdp_port)
        )
        changed = False
        new_sec = str(extracted.get("steam_login_secure") or "")
        extracted_sid = str(extracted.get("steam_id") or "")
        prev_sid = str(self.config.steam_id or "")

        # P0-8: Enforce same-account steam_id validation on ALL paths unless
        # caller explicitly allows switching accounts (e.g. interactive login).
        if (
            prev_sid
            and extracted_sid
            and extracted_sid != prev_sid
            and not allow_account_switch
        ):
            return False

        account_switched = bool(
            allow_account_switch and prev_sid and extracted_sid and extracted_sid != prev_sid
        )

        if new_sec:
            cur_sec = str(self.config.steam_login_secure or "")
            # Never overwrite a valid non-expired cookie with an expired one
            # (unless explicitly switching to a different account with a valid cookie).
            if (
                account_switched
                or not cur_sec
                or is_steam_cookie_expired(cur_sec)
                or not is_steam_cookie_expired(new_sec)
            ):
                if account_switched:
                    self._clear_account_runtime_state(new_steam_id=extracted_sid)
                self.config.steam_login_secure = new_sec
                self.config.steam_id = extracted_sid or self.config.steam_id
                if extracted.get("session_id"):
                    self.config.session_id = extracted["session_id"]
                if new_sec != cur_sec and not account_switched:
                    self._reset_auth_and_channel_state()
                changed = True
        if extracted.get("buff_session"):
            self.config.buff_session = extracted["buff_session"]
            if extracted.get("buff_device_id"):
                self.config.buff_device_id = extracted["buff_device_id"]
            changed = True
        if changed:
            if self.config.remember_login:
                self.config.login_session_saved_at = dt.datetime.now().strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
            PersistenceManager.save_config(
                self.config, include_secrets=self.config.remember_login
            )
        return bool(new_sec)
```

- **完整替换代码（`start_automated_account_login`）**：

```python
    def start_automated_account_login(
        self, username: str = "", password: str = "", guard_code: str = ""
    ) -> Tuple[bool, str]:
        """
        Zero-manual-cookie login pipeline:
        1. Opens Steam official login tab in the same Edge profile via CDP.
        2. Injects username, password, and optional 5-digit guard code automatically
           (only on verified official Steam HTTPS origin; stops sending password once submitted).
        3. Polls CDP `Network.getAllCookies` until a fresh `steamLoginSecure` appears.
        4. Automatically navigates the tab to `buff.163.com/account/login/steam` and
           auto-clicks `#imageLogin` on Steam OpenID to capture BUFF `session`.
        5. Always closes the auxiliary login tab in `finally` and triggers
           `sync_buff_orders()` + `fetch_real_inventory()` automatically.
        """
        self.touch_heartbeat()
        if self.auto_login_in_progress:
            return True, "自动登录流程已在运行中，请稍候..."

        self.auto_login_in_progress = True
        self.auto_login_status = "🚀 正在拉起内置登录通道并自动填入账号密码..."

        def _worker() -> None:
            tab_id = ""
            ws_url = ""
            try:
                prev_sec = str(self.config.steam_login_secure or "")
                has_explicit_creds = bool(username.strip() and password)

                # 1. Open Steam login page in CDP (retry while Edge finishes booting)
                login_url = "https://steamcommunity.com/login/home/?goto=my%2Finventory%2F"
                tab_info = None
                cdp_deadline = time.monotonic() + 8.0
                while time.monotonic() < cdp_deadline:
                    tab_info = open_cdp_tab(self.cdp_port, login_url)
                    if tab_info:
                        break
                    time.sleep(0.5)
                if not tab_info:
                    self.auto_login_status = (
                        "⚠️ 未检测到内置浏览器的调试端口 (127.0.0.1:%d)。"
                        "请关闭残留的 SteamAutoLister 窗口后重新打开软件再试。" % self.cdp_port
                    )
                    return
                tab_id = str(tab_info.get("id", ""))
                ws_url = str(tab_info.get("webSocketDebuggerUrl", ""))

                autofill_js = build_steam_autofill_js(
                    username=username.strip(),
                    password=password,
                    two_factor_code=guard_code.strip(),
                )
                guard_only_js = build_steam_autofill_js(
                    username="",
                    password="",
                    two_factor_code=guard_code.strip(),
                )

                # 2. Poll up to 90s for steamLoginSecure to appear in browser memory
                deadline = time.monotonic() + 90.0
                steam_logged_in = False
                credentials_submitted = False
                while time.monotonic() < deadline:
                    if ws_url:
                        if has_explicit_creds and not credentials_submitted:
                            step_res = evaluate_js_on_tab(ws_url, autofill_js)
                            if step_res == "CREDENTIALS_SUBMITTED":
                                credentials_submitted = True
                                self.auto_login_status = (
                                    "📱 已自动提交账号密码！若有手机令牌提示，请在手机 Steam App 点击「批准」..."
                                )
                            elif step_res == "UNSAFE_ORIGIN":
                                self.auto_login_status = (
                                    "⚠️ 登录页已跳转至非 Steam 官方域名，已停止自动填表以保护账号安全"
                                )
                        elif guard_code.strip():
                            evaluate_js_on_tab(ws_url, guard_only_js)

                    synced = self.try_sync_cookies_from_cdp(
                        allow_refresh=False,
                        allow_account_switch=True,
                        force_extract=True,
                    )
                    cur_sec = str(self.config.steam_login_secure or "")
                    if synced and cur_sec:
                        # If user submitted explicit credentials while a previous session existed,
                        # require the cookie to actually change so an old Edge session cannot short-circuit.
                        if has_explicit_creds and prev_sec and cur_sec == prev_sec:
                            pass
                        else:
                            steam_logged_in = True
                            break
                    time.sleep(1.0)

                if not steam_logged_in:
                    self.auto_login_status = (
                        "⚠️ 登录等待超时（90秒），请重新点击登录并在弹出页完成验证"
                    )
                    return

                # 3. Chain automatic BUFF Steam OpenID login
                self.auto_login_status = (
                    f"✅ Steam 登录成功 (ID: {self.config.steam_id})！正在自动免密授权 BUFF..."
                )
                if ws_url:
                    navigate_tab(
                        ws_url,
                        "https://buff.163.com/account/login/steam?back_url=/market/buy_order/history",
                    )
                    openid_js = build_steam_autofill_js("", "", "")
                    session_before = self.config.buff_session
                    buff_deadline = time.monotonic() + 10.0
                    while time.monotonic() < buff_deadline:
                        evaluate_js_on_tab(ws_url, openid_js)
                        self.try_sync_cookies_from_cdp(
                            allow_refresh=False,
                            allow_account_switch=False,
                            force_extract=True,
                        )
                        if (
                            self.config.buff_session
                            and self.config.buff_session != session_before
                        ):
                            break
                        time.sleep(1.0)

                if tab_id:
                    close_cdp_tab(self.cdp_port, tab_id)
                    tab_id = ""

                # 4. Automatically pull BUFF orders and real Steam inventory!
                self.auto_login_status = "📦 正在全自动拉取 BUFF 历史买单与 Steam 真实库存（约 1-3 分钟）..."
                try:
                    self.sync_buff_orders("")
                except Exception:
                    pass
                sync_result = self.start_inventory_sync(
                    async_mode=False, sync_buff=False
                )
                if sync_result.get("state") == "ready":
                    self.auto_login_status = (
                        f"🎉 全自动登录与库存拉取完成：{sync_result.get('phaseText', '')}"
                    )
                else:
                    self.auto_login_status = (
                        "⚠️ 已自动保存 Cookie，但拉取库存遇到网络提示："
                        + str(sync_result.get("phaseText") or sync_result.get("message") or "未知错误")
                    )
            except Exception as e:
                self.auto_login_status = f"⚠️ 自动登录流程异常: {e}"
            finally:
                if tab_id:
                    close_cdp_tab(self.cdp_port, tab_id)
                self.auto_login_in_progress = False

        threading.Thread(target=_worker, daemon=True).start()
        return True, self.auto_login_status
```

#### 修改点 3.6：严格 `Host` 校验、全量 POST 无条件 `X-CSRF-Token` 校验与 CSP 注入（`P0-6`, `P0-10`）
- **锚点**：`src/apple_server.py:5093-5176`（`_validate_host_header`, `_validate_post_security`, `_send_json`, `do_GET`）
- **完整替换代码**：

```python
        def _validate_host_header(self) -> Tuple[bool, int, str]:
            exp_port = self._expected_port()
            raw_host = self.headers.get("Host")
            if raw_host is None:
                return False, 403, "Missing Host"
            host_hdr = str(raw_host).strip()
            if not host_hdr or "@" in host_hdr or any(ch.isspace() for ch in host_hdr):
                return False, 403, "Invalid Host"
            if "/" in host_hdr or "\\" in host_hdr or "?" in host_hdr or "#" in host_hdr:
                return False, 403, "Invalid Host"
            try:
                parsed_host = urllib.parse.urlparse(f"http://{host_hdr}")
                if parsed_host.username is not None or parsed_host.password is not None:
                    return False, 403, "Invalid Host"
                hh = (parsed_host.hostname or "").lower()
                if hh not in ("127.0.0.1", "localhost"):
                    return False, 403, "Forbidden Host"
                if exp_port > 0:
                    if parsed_host.port is None or parsed_host.port != exp_port:
                        return False, 403, "Forbidden Host Port"
            except Exception:
                return False, 403, "Invalid Host"
            return True, 200, ""

        def _validate_post_security(self, body: Dict[str, Any]) -> Tuple[bool, int, str]:
            ok_host, host_status, host_err = self._validate_host_header()
            if not ok_host:
                return False, host_status, host_err

            origin_hdr = str(self.headers.get("Origin") or "").strip()
            if origin_hdr:
                if origin_hdr == "null" or not self._is_valid_local_host_port(origin_hdr):
                    return False, 403, "Forbidden Origin"

            sec_site = str(self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_site and sec_site not in ("same-origin", "none"):
                return False, 403, "Forbidden Cross-Site Request"

            ref_hdr = str(self.headers.get("Referer") or "").strip()
            if ref_hdr and not self._is_valid_local_host_port(ref_hdr):
                return False, 403, "Forbidden Referer"

            # P0-10: Unconditionally require X-CSRF-Token on all POST endpoints
            # (with JSON body fallback solely for sendBeacon on /api/window_closed).
            req_tok = str(self.headers.get("X-CSRF-Token") or "").strip()
            if not req_tok and self.path == "/api/window_closed" and isinstance(body, dict):
                req_tok = str(body.get("csrfToken") or "").strip()
            if not req_tok or not secrets.compare_digest(req_tok, csrf_token):
                return False, 403, "Invalid or missing CSRF token"
            return True, 200, ""

        def _send_json(self, data: Dict[str, Any], status: int = 200) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            ok_host, host_status, host_err = self._validate_host_header()
            if not ok_host:
                self._send_json({"ok": False, "error": host_err}, status=host_status)
                return
            backend.touch_heartbeat()
            if self.path in ("/", "/index.html") or self.path.startswith("/?"):
                csp_nonce = secrets.token_urlsafe(16)
                if os.path.exists(html_path):
                    with open(html_path, "r", encoding="utf-8") as f:
                        html_str = f.read()
                    # Attach per-request nonce to inline <script> blocks (leaving external <script src=...> intact)
                    html_str = re.sub(
                        r"<script(?=\s*>)",
                        f'<script nonce="{csp_nonce}"',
                        html_str,
                    )
                    bridge_script = (
                        DESKTOP_BRIDGE_JS
                        .replace("__SAF_CSP_NONCE__", csp_nonce)
                        .replace("__SAF_CSRF_TOKEN_JSON__", json.dumps(csrf_token))
                    )
                    if "</body>" in html_str and "/api/heartbeat" not in html_str:
                        html_str = html_str.replace("</body>", bridge_script + "</body>", 1)
                    content = html_str.encode("utf-8")
                else:
                    content = b"<h1>Apple UI HTML not found</h1>"
                csp_header = (
                    "default-src 'none'; "
                    f"script-src 'self' 'nonce-{csp_nonce}' https://cdn.tailwindcss.com https://unpkg.com; "
                    "style-src 'self' 'unsafe-inline'; "
                    "img-src 'self' data:; "
                    "font-src 'self' data:; "
                    "connect-src 'self'; "
                    "worker-src blob:; "
                    "child-src blob:; "
                    "object-src 'none'; "
                    "base-uri 'self'; "
                    "form-action 'self'; "
                    "frame-ancestors 'none'"
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Content-Security-Policy", csp_header)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
```

#### 修改点 3.7：`wait_for_window_lifecycle` 单调时钟与休眠唤醒宽限期（`P1-18`）
- **锚点**：`src/apple_server.py:5501-5534`
- **设计说明**：
  - 全程改用 `time.monotonic()`，彻底免疫 NTP/夏令时/手动改系统时间导致的墙钟跳变。
  - 相邻两次轮询间隔 `tick_gap = now - prev_tick` 超过 `max(5.0, poll_interval_sec * 10.0)` 时判定为系统休眠/挂起唤醒，重置恢复宽限期 `resume_grace_until = now + min(25.0, max(5.0, heartbeat_timeout_sec * 0.6))`，宽限期内不触发心跳超时退出（但若收到显式 `close_requested_ts` 仍正常退出）。
- **完整替换代码**：

```python
def wait_for_window_lifecycle(
    backend: AppleDesktopBackend,
    startup_grace_sec: float = 45.0,
    heartbeat_timeout_sec: float = 45.0,
    close_grace_sec: float = 2.0,
    poll_interval_sec: float = 0.25,
    sleep_resume_grace_sec: float = 25.0,
) -> None:
    """
    Keeps the local HTTP server alive even when msedge.exe delegates the window
    to a background Edge process and exits in 0.1s.

    Uses `time.monotonic()` exclusively and detects OS sleep/hibernation resume
    jumps (`tick_gap > max(5.0, poll_interval_sec * 10)`) to grant a recovery
    grace window so waking a laptop never prematurely kills the local backend.
    """
    start_wait = time.monotonic()
    prev_tick = start_wait
    resume_grace_until = 0.0
    sleep_jump_threshold = max(5.0, float(poll_interval_sec) * 10.0)
    effective_resume_grace = min(
        float(sleep_resume_grace_sec),
        max(5.0, float(heartbeat_timeout_sec) * 0.6),
    )

    while True:
        now = time.monotonic()
        tick_gap = now - prev_tick
        prev_tick = now
        if tick_gap > sleep_jump_threshold:
            resume_grace_until = max(resume_grace_until, now + effective_resume_grace)
            if not backend.has_connected:
                # Shift startup deadline forward by the sleep gap so startup never times out across sleep.
                start_wait += tick_gap

        if not backend.has_connected:
            if (now - start_wait) >= startup_grace_sec:
                break
        else:
            close_ts = backend.close_requested_ts
            if close_ts is not None and (now - close_ts) >= close_grace_sec:
                break
            if now >= resume_grace_until and (now - backend.last_active_ts) >= heartbeat_timeout_sec:
                break
        time.sleep(poll_interval_sec)
```

---

### File 4：`ui/apple_stocks_ui.html`（修复 `P0-6`, `P0-7`, `P1-13`, `P1-14`, `P2-7`）

#### 修改点 4.1：新增全局安全工具函数 `escapeHtml()` 与统一 `postJson()`（`P0-6`, `P1-13`）
- **锚点**：`ui/apple_stocks_ui.html:1006-1010`（主 `<script>` 开头）
- **完整插入代码**：

```javascript
    // -----------------------------------------------------------------------
    // Security & API Contract Helpers (P0-6 XSS Defense / P1-13 Strict JSON)
    // -----------------------------------------------------------------------
    function escapeHtml(raw) {
      return String(raw === null || raw === undefined ? "" : raw)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }

    function postJson(url, payload) {
      if (typeof window.safPostJson === "function") {
        return window.safPostJson(url, payload);
      }
      return fetch(url, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(payload || {})
      }).then(async (r) => {
        const txt = await r.text();
        let data = null;
        try { data = txt ? JSON.parse(txt) : {}; } catch (_e) { data = null; }
        if (!r.ok || !data || data.ok === false) {
          const msg = (data && (data.error || data.message)) || `HTTP ${r.status}`;
          const err = new Error(msg);
          err.status = r.status;
          err.payload = data;
          throw err;
        }
        return data;
      });
    }
```

#### 修改点 4.2：全量外部数据 `innerHTML` 转义（`P0-6`）

1. **库存列表 `row.innerHTML`（`ui/apple_stocks_ui.html:1906-1954`）**：

```javascript
        const statusTag = gameTag + marketWatchTag + myListedTag + myPendingTag + myUnverifiedTag + myOnHoldTag + cooldownTag + protectedTag + dlTag + (item.haltedByPump
          ? `<span class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-[#FF3B30] text-white">防卖飞锁仓</span>`
          : (item.belowReservation
            ? `<span class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-[#FF9500] text-white">低于底价跳过</span>`
            : (!item.isCommodity ? `<span class="px-1.5 py-0.5 rounded text-[10px] font-medium bg-[#E5E5EA] text-[#515154]">${escapeHtml(Number(item.appId) === 570 ? (item.itemType || "Dota 2 饰品") : "武器皮肤")}</span>` : "")));

        row.innerHTML = `
          <div class="min-w-0 flex-1">
            <div class="flex items-center gap-1.5 flex-wrap">
              <span class="text-sm font-semibold text-[#1D1D1F] truncate ${item.excludedSelfUse ? "line-through text-[#86868B]" : ""}">${escapeHtml(item.cnName)}</span>
              ${statusTag}
            </div>
            <div class="text-xs text-[#86868B] mt-0.5 flex items-center gap-1.5 flex-wrap">
              <span>${item.isMyListedOnly ? `市场挂单 ${ledgerOpenCnt} 件` : `背包可用 ${item.quantity} 件`}</span>
              ${!item.isMyListedOnly && v.sellableQty !== item.quantity ? `<span>· 可售 ${v.sellableQty}</span>` : ""}
              ${cooldownQty ? `<span class="text-[#0051D5] font-semibold">· ❄️ 冷却 ${cooldownQty}</span>` : ""}
              ${myActiveCnt > 0 ? `<span class="text-[#D70015] font-semibold">· 🏷️ 在售 ${myActiveCnt} 件(均价 ¥${myActiveAvgBuyer.toFixed(2)} vs 卖一 ¥${item.ask1.toFixed(2)})</span>` : ""}
              ${myOnHoldCnt > 0 ? `<span class="text-[#0051D5] font-semibold">· ⏸️ 暂挂 ${myOnHoldCnt}</span>` : ""}
              ${myPendingCnt > 0 ? `<span class="text-[#C93400] font-semibold">· 📱 待确认 ${myPendingCnt}</span>` : ""}
              ${myUnverifiedCnt > 0 ? `<span class="text-[#515154] font-semibold">· ⚠️ 待核对 ${myUnverifiedCnt}</span>` : ""}
              <span>·</span>
              <span>买单价 ¥${item.unitBuyCost.toFixed(2)}/件</span>
              ${item.excludedSelfUse
                ? `<span class="text-[#86868B]">→ 参考单件到手 ¥${displayUnit.toFixed(2)} (自用保留)</span>`
                : (item.belowReservation
                  ? `<span class="text-[#C93400]">→ 低于底价，已跳过</span>`
                  : `<span class="text-[#0051D5] font-medium">→ ${escapeHtml(stratTag)}单件到手 ¥${displayUnit.toFixed(2)}/件</span>`)}
            </div>
            ${cooldownQty
              ? `<div class="text-[10px] text-[#0051D5] mt-1">总买价 ¥${totalBuyCost.toFixed(2)} → ${escapeHtml(stratTag)}总到手 <strong>¥${activeTotalNet.toFixed(2)}</strong> (T+1 合计 ¥${v.cooldown.cooldownT1.toFixed(2)} / T+14 合计 ¥${v.cooldown.cooldownT14.toFixed(2)}) · ${escapeHtml(item.cooldownRemainingText || "冷却中")}</div>`
              : (!item.excludedSelfUse && !item.belowReservation && activeHoldQty > 1
                ? `<div class="text-[10px] text-[#86868B] mt-0.5">总买价 ¥${totalBuyCost.toFixed(2)} → ${escapeHtml(stratTag)}总到手 ¥${activeTotalNet.toFixed(2)}</div>`
                : "")}
          </div>

          <div class="flex items-center gap-3 flex-shrink-0">
            <div class="text-right">
              <div class="text-sm font-bold text-[#1D1D1F]">¥${displayUnit.toFixed(2)}<span class="text-[11px] font-normal text-[#86868B]">${item.excludedSelfUse ? " 参考/件" : ` ${escapeHtml(stratTag)}/件`}</span></div>
              <span class="inline-block mt-0.5 px-2 py-0.5 rounded-full text-[11px] font-bold ${ratioBadgeClass}">
                ${item.haltedByPump ? "已锁仓" : (item.belowReservation ? "低于底价" : (item.excludedSelfUse ? `参考 ${displayRatio.toFixed(2)} 折` : `${escapeHtml(stratTag)} ${displayRatio.toFixed(2)} 折`))}
              </span>
            </div>

            <label class="ios-switch" title="切换参与出售 / 自用保留">
              <input type="checkbox" class="toggle-self-use" data-id="${escapeHtml(item.id)}" ${!item.excludedSelfUse ? "checked" : ""} />
              <span class="ios-slider"></span>
            </label>
          </div>
        `;
```

2. **市场探索 `itemRow.innerHTML`（`ui/apple_stocks_ui.html:2130-2147`）**：

```javascript
        itemRow.innerHTML = `
          <div class="min-w-0 flex-1">
            <div class="flex items-center gap-1.5 flex-wrap">
              <span class="text-xs font-bold truncate">${escapeHtml(entry.cnName)}</span>
              ${entry.inInventory ? `<span class="px-1.5 py-0.2 rounded text-[10px] font-semibold ${isCurrent ? "bg-white/20 text-white" : "bg-[#34C759]/15 text-[#248A3D]"}">已持有</span>` : ""}
              ${entry.sellListings ? `<span class="text-[10px] ${isCurrent ? "text-white/80" : "text-[#86868B]"}">在售 ${escapeHtml(entry.sellListings)} 件</span>` : ""}
            </div>
            <div class="text-[11px] ${isCurrent ? "text-white/80" : "text-[#86868B]"} truncate">
              ${escapeHtml(entry.hashName)} ${cost > 0 ? `· 参考买价 ¥${cost.toFixed(2)}` : ""}
            </div>
          </div>
          <div class="text-right flex-shrink-0">
            <div class="text-xs font-bold">市场卖一 ${ask1 > 0 ? `¥${ask1.toFixed(2)}` : "点击查价"}</div>
            <div class="text-[10px] ${isCurrent ? "text-white/90" : "text-[#0051D5]"} font-semibold">
              ${net > 0 ? `税后 ¥${net.toFixed(2)}` : ""}${ratio !== "--" ? ` · ${escapeHtml(ratio)}折` : ""}
            </div>
          </div>
        `;
```

3. **详情区空态错误 & 副标题 `detailNetSub`（`ui/apple_stocks_ui.html:2558-2562` & `2645-2656`）**：

```javascript
        // L2558-2562
        document.getElementById("detailNetSub").innerHTML = loading
          ? `<span class="text-[#0051D5]">⏳ 正在加载真实库存，请稍候；无需重复点击拉取。</span>`
          : (failed
            ? `<span class="text-[#D70015]">⚠️ ${escapeHtml(sync.error || "库存加载失败，请重试")}</span>`
            : `<span class="text-[#86868B]">当前没有可展示的饰品；演示模式已移除。</span>`);
```

```javascript
        // L2645-2656
      document.getElementById("detailNetSub").innerHTML = item.isMarketWatch
        ? `<span class="text-[#0051D5]">🌐 <strong>市场实时看盘</strong> · 当前市场卖一 <strong>¥${item.ask1.toFixed(2)}</strong> (税后 ¥${ask1Net.toFixed(2)}) · 求购一 <strong>¥${item.bid1.toFixed(2)}</strong> · ${escapeHtml(stratTag)}建议卖价 <strong>¥${activeRecBuyer.toFixed(2)}</strong> (税后到手 <strong>¥${activeRecNet.toFixed(2)}</strong>/件 · 按买价 ¥${item.unitBuyCost.toFixed(2)} 折合 <strong>${activeRecRatio.toFixed(2)} 折</strong>)</span>`
        : (item.excludedSelfUse
          ? `<span class="text-[#86868B]">🔒 已设为自用保留，不计入预计总余额 · 参考买家价 <strong>¥${refV.unitBuyer.toFixed(2)}</strong> · 预计税后 <strong>¥${refV.unitNet.toFixed(2)}</strong>/件</span>`
          : (item.belowReservation
            ? `<span class="text-[#C93400]">⚠️ ${escapeHtml(item.reservationReason || "市场可成交价低于你的心理底价，已跳过上架")}</span>`
            : (cooldownOnly
              ? `<span class="text-[#0051D5]">❄️ ${escapeHtml(item.cooldownRemainingText || "7 天冷却中")} · 单件买 ¥${item.unitBuyCost.toFixed(2)} → ${escapeHtml(stratTag)}单件到手 <strong>¥${v.cooldown.activeUnit.toFixed(2)}</strong>/件 (总买价 ¥${(item.unitBuyCost * cooldownQty).toFixed(2)} → ${escapeHtml(stratTag)}总到手 <strong>¥${v.cooldown.activeTotal.toFixed(2)}</strong>)</span>`
              : (v.sellableQty <= 0
                ? `<span class="text-[#86868B]">${escapeHtml(item.notSellableText || "当前没有可售数量；请刷新挂单接口核对状态")} · 当前市场卖一 ¥${item.ask1.toFixed(2)}</span>`
                : `单件买 ¥${item.unitBuyCost.toFixed(2)} → 扣 15% 税后单件到手 <strong class="text-[#1D1D1F]">¥${v.unitNet.toFixed(2)}</strong> · 本项合计可换 <strong class="text-[#007AFF]">¥${v.totalNet.toFixed(2)}</strong> · 当前市场卖一 ¥${item.ask1.toFixed(2)}`))));
```

4. **算法诊断弹窗 `diagBox.innerHTML`（`ui/apple_stocks_ui.html:2686-2697`）与金字塔卡片 `card.innerHTML`（`L2720-2733`）**：

```javascript
      // L2686-2697
      const diagReason = state.strategy === "T14"
        ? item.t14Reason
        : (state.strategy === "DEADLINE" ? (item.deadlineReason || item.t1Reason) : item.t1Reason);
      diagBox.innerHTML = `
        <div class="p-2 rounded-xl bg-white">7日均价 (VWAP): <strong>¥${item.vwap7d.toFixed(2)}</strong></div>
        <div class="p-2 rounded-xl bg-white">14日P85波峰: <strong>¥${item.p85_14d.toFixed(2)}</strong></div>
        <div class="p-2 rounded-xl bg-white">7日趋势斜率: <strong>${item.slope7dPct >= 0 ? "+" : ""}${item.slope7dPct.toFixed(2)}%/日</strong></div>
        <div class="p-2 rounded-xl bg-white">趋势拟合度 R²: <strong>${item.r2.toFixed(2)}</strong></div>
        <div class="p-2 rounded-xl bg-white">晚间黄金档吞吐: <strong>${escapeHtml(formatVolume(item.eveningVol))} 件/晚</strong></div>
        <div class="p-2 rounded-xl bg-white">API 实收参数: <strong>price=${Number(firstBatchCents) || 0} 分</strong></div>
        <div class="col-span-2 sm:col-span-3 p-2 rounded-xl bg-white text-[#1D1D1F]">
          <strong>策略决策原因：</strong>${escapeHtml(diagReason)}
          ${item.haltedByPump ? `<br><span class="text-[#D70015] font-semibold">拦截原因：${escapeHtml(item.haltReason)}</span>` : ""}
        </div>
      `;
```

```javascript
        // L2720-2733
        card.innerHTML = `
          <div class="flex items-center justify-between gap-2 text-[11px] font-semibold text-[#86868B]">
            <span>${escapeHtml(b.label)}</span>
            <span class="whitespace-nowrap flex-shrink-0 px-2 py-0.5 rounded-full bg-white text-[#1D1D1F]">${Number(b.count) || 0} 件</span>
          </div>
          <div class="my-2">
            <div class="text-base font-bold text-[#1D1D1F]">¥${b.buyerYuan.toFixed(2)} <span class="text-[11px] font-normal text-[#86868B]">买家价</span></div>
            <div class="text-xs text-[#248A3D] font-semibold mt-0.5 whitespace-nowrap">实收 ¥${b.sellerYuan.toFixed(2)} · ${escapeHtml(bRatio)} 折</div>
          </div>
          <div class="w-full h-1.5 rounded-full bg-[#E5E5EA] overflow-hidden">
            <div class="h-full bg-[#007AFF]" style="width: ${Math.min(100, Math.round((b.count / Math.max(1, item.quantity)) * 100))}%"></div>
          </div>
        `;
```

5. **图表 Hover `readout.innerHTML`（`ui/apple_stocks_ui.html:3124-3127`）与批量上架结果 `resultBox.innerHTML`（`L3860-3869`）**：

```javascript
        // L3124-3127
        if (readout) {
          readout.innerHTML =
            `<strong class="text-[#1D1D1F]">${escapeHtml(hp.label)}</strong> · 市场成交均价 <strong class="text-[#007AFF]">¥${hp.price.toFixed(2)}</strong> (7日均线 ¥${ma7Val.toFixed(2)} · 较建议卖价 <strong>${escapeHtml(diffTxt)}</strong> · 税后 ¥${fee.sellerYuan.toFixed(2)} / <strong>${escapeHtml(r10)}折</strong>) · 成交量 ${escapeHtml(hp.volume)}`;
        }
```

```javascript
          // L3860-3869
          resultBox.innerHTML = results.slice(-8).map(r => {
            const icon = r.status === "pending_confirmation" ? "⏳" : (r.success ? "✅" : "❌");
            const suffix = r.status === "pending_confirmation"
              ? "待手机确认"
              : (r.success ? "已上架" : (r.message || "失败"));
            const displayName = r.nameCn || r.hashName || r.assetId || "";
            return `<div class="flex justify-between gap-2 ${r.success ? "text-[#1D1D1F]" : "text-[#D70015]"}">
              <span class="truncate">${icon} ${escapeHtml(displayName)}</span>
              <span class="whitespace-nowrap font-medium">¥${Number(r.buyerCny || 0).toFixed(2)} · ${escapeHtml(suffix)}</span>
            </div>`;
          }).join("");
```

#### 修改点 4.3：删除 `renderMarketOrderTiersAndLegend` 伪造卖一～卖五逻辑，改为诚实降级提示（`P0-7`, `P0-6`）
- **锚点**：`ui/apple_stocks_ui.html:2783-2836`
- **完整替换代码**：

```javascript
      const tiersGrid = document.getElementById("marketOrderTiersGrid");
      if (!tiersGrid) return;
      tiersGrid.innerHTML = "";
      const tiers = Array.isArray(item.orderTiers) && item.orderTiers.length
        ? item.orderTiers.slice(0, 5)
        : [];
      if (!tiers.length) {
        const notice = document.createElement("div");
        notice.className = "col-span-full p-3 rounded-xl bg-[#F5F5F7] border border-black/[0.05] text-xs text-[#515154]";
        const askVal = Number(item.ask1 || 0);
        notice.textContent = askVal > 0
          ? `实时五档深度暂不可用，当前仅获取到市场卖一 ¥${askVal.toFixed(2)}（未做模拟估算，请以实际盘口为准）。`
          : "实时五档深度暂不可用，当前暂无可用市场盘口数据。";
        tiersGrid.appendChild(notice);
        return;
      }
      const maxCum = Math.max(1, ...tiers.map(t => Number(t.cumulativeVolume) || 1));
      tiers.forEach(t => {
        const p = Number(t.priceCny || 0);
        const net = Number(t.sellerNetCny || buyerYuanToSeller(p).sellerYuan);
        const ratio = (item.unitBuyCost > 0 && net > 0) ? ((item.unitBuyCost / net) * 10).toFixed(2) : "--";
        const isNearRec = Math.abs(p - activeRecBuyer) <= Math.max(0.02, activeRecBuyer * 0.012);
        const box = document.createElement("div");
        box.className = `p-2.5 rounded-xl border transition flex flex-col justify-between ${
          isNearRec
            ? "bg-[#EEF5FF] border-[#007AFF] ring-1 ring-[#007AFF]/25"
            : "bg-white border-black/[0.05]"
        }`;
        const pctW = Math.min(100, Math.max(12, Math.round(((Number(t.cumulativeVolume) || 1) / maxCum) * 100)));
        box.innerHTML = `
          <div class="flex items-center justify-between gap-1 text-[11px]">
            <span class="font-bold ${t.rank === 1 ? "text-[#1D1D1F]" : "text-[#515154]"}">${escapeHtml(t.label)}${t.rank === 1 ? " · 最低" : ""}</span>
            <span class="px-1.5 py-0.2 rounded bg-[#F5F5F7] text-[10px] font-semibold text-[#515154]">${Number(t.tierVolume) || 0} 件 (累 ${Number(t.cumulativeVolume) || 0})</span>
          </div>
          <div class="my-1.5">
            <div class="text-sm font-bold text-[#1D1D1F]">¥${p.toFixed(2)} <span class="text-[10px] font-normal text-[#86868B]">卖价</span></div>
            <div class="text-[11px] text-[#248A3D] font-semibold">税后 ¥${net.toFixed(2)}${ratio !== "--" ? ` · ${escapeHtml(ratio)}折` : ""}</div>
          </div>
          <div class="w-full h-1.5 rounded-full bg-[#E5E5EA] overflow-hidden">
            <div class="h-full ${isNearRec ? "bg-[#007AFF]" : "bg-[#34C759]"}" style="width: ${pctW}%"></div>
          </div>
        `;
        tiersGrid.appendChild(box);
      });
    }
```

#### 修改点 4.4：30 日图表数据清洗、坐标轴防反转/防负价与 Hover 守卫（`P1-14`）
- **锚点**：`ui/apple_stocks_ui.html:2862-2967`（`drawAppleStocksChart`）及 `ui/apple_stocks_ui.html:3438-3450`（`mousemove` 监听器）
- **完整替换代码（`drawAppleStocksChart` L2862-2967）**：

```javascript
      const rawPts = Array.isArray(item.history) ? item.history : [];
      const pts = rawPts
        .map(p => ({
          label: p && p.label !== undefined ? String(p.label) : "",
          price: Number(p && p.price),
          volume: Number(p && p.volume) || 0
        }))
        .filter(p => Number.isFinite(p.price) && p.price > 0);
      if (pts.length < 2) {
        ctx.fillStyle = "#86868B";
        ctx.font = "12px -apple-system, BlinkMacSystemFont, sans-serif";
        ctx.textAlign = "center";
        ctx.fillText("暂无有效 30 天历史成交曲线", w / 2, h / 2);
        return;
      }

      // Compute 7-day rolling moving average series (MA7 市场均价走势)
      const ma7Series = pts.map((_, idx) => {
        const start = Math.max(0, idx - 6);
        let sum = 0, cnt = 0;
        for (let k = start; k <= idx; k++) {
          sum += pts[k].price;
          cnt++;
        }
        return cnt > 0 ? sum / cnt : pts[idx].price;
      });

      const padT = 18, padB = 28;
      const myTiers = Array.isArray(item.myListingTiers) ? item.myListingTiers : [];
      const myListed = Array.isArray(item.myListedPrices) ? item.myListedPrices : [];

      const refs = [
        { p: item.ask1, color: "#515154", label: "市场卖一", solid: false },
        { p: item.t1Buyer, color: "#007AFF", label: "T+1卖价", solid: state.strategy === "T1" },
        { p: item.t14Buyer, color: "#AF52DE", label: "T+14卖价", solid: state.strategy === "T14" }
      ];
      if (Number(item.bid1) > 0) {
        refs.push({ p: item.bid1, color: "#248A3D", label: "求购一", solid: false });
      }
      if (item.deadlineDate || state.strategy === "DEADLINE") {
        refs.push({ p: item.deadlineBuyer, color: "#FF9500", label: "截止卖价", solid: state.strategy === "DEADLINE" });
      }
      if (myTiers.length > 0) {
        myTiers.slice(0, 3).forEach((t, idx) => {
          const lbl = myTiers.length === 1
            ? `我挂(${t.count}件)`
            : `我挂#${idx + 1}(${t.count}件)`;
          refs.push({
            p: Number(t.buyerCny),
            color: "#D70015",
            label: lbl,
            solid: true
          });
        });
      } else if (myListed.length > 0) {
        myListed.slice(0, 3).forEach((pVal, idx) => {
          refs.push({
            p: Number(pVal),
            color: "#D70015",
            label: myListed.length === 1 ? "我挂的卖价" : `我挂#${idx + 1}`,
            solid: true
          });
        });
      } else if (item.overrideBuyer && item.overrideBuyer > 0) {
        refs.push({
          p: Number(item.overrideBuyer),
          color: "#D70015",
          label: "指定卖价",
          solid: true
        });
      }
      const validRefs = refs.filter(r => Number.isFinite(Number(r.p)) && Number(r.p) > 0);

      const allPrices = pts.map(p => p.price)
        .concat(ma7Series)
        .concat(validRefs.map(r => Number(r.p)))
        .filter(v => Number.isFinite(v) && v > 0);
      let pMin = Math.max(0, Math.min(...allPrices) * 0.965);
      let pMax = Math.max(...allPrices) * 1.035;
      if (pMax - pMin < 0.04) {
        const mid = (pMax + pMin) / 2;
        pMin = Math.max(0, mid - 0.02);
        pMax = pMin + 0.04;
      }

      ctx.font = "11px -apple-system, BlinkMacSystemFont, sans-serif";
      const padL = Math.min(Math.floor(w * 0.25), Math.max(52, Math.ceil(ctx.measureText(`¥${pMax.toFixed(2)}`).width) + 12));
      ctx.font = "600 10px -apple-system, BlinkMacSystemFont, sans-serif";
      let maxRef = 0;
      validRefs.forEach(r => {
        maxRef = Math.max(maxRef, ctx.measureText(`${r.label} ¥${Number(r.p).toFixed(2)}`).width);
      });
      const maxAllowedPadR = Math.max(60, Math.min(Math.floor(w * 0.38), w - padL - 40));
      const padR = Math.min(maxAllowedPadR, Math.max(82, Math.ceil(maxRef) + 16));
      const plotW = Math.max(40, w - padL - padR);
      const plotH = Math.max(40, h - padT - padB);
      lastChartPad = {padL, padR, plotW, validCount: pts.length};

      const xOf = (i) => padL + (i / (pts.length - 1)) * plotW;
      const yOf = (p) => padT + (1 - (p - pMin) / Math.max(0.01, pMax - pMin)) * plotH;

      ctx.strokeStyle = "rgba(0, 0, 0, 0.045)";
      ctx.lineWidth = 1;
      ctx.fillStyle = "#86868B";
      ctx.font = "11px -apple-system, BlinkMacSystemFont, sans-serif";
      for (let s = 0; s <= 3; s++) {
        const frac = s / 3;
        const gy = padT + frac * plotH;
        const gp = Math.max(0, pMax - frac * (pMax - pMin));
        ctx.beginPath();
        ctx.moveTo(padL, gy);
        ctx.lineTo(padL + plotW, gy);
        ctx.stroke();
        ctx.textAlign = "right";
        ctx.fillText(`¥${gp.toFixed(2)}`, padL - 6, gy + 4);
      }
```

- **完整替换代码（`mousemove` 守卫 L3438-3450）**：

```javascript
      const canvas = document.getElementById("stocksChartCanvas");
      canvas.addEventListener("mousemove", (e) => {
        const item = getSelectedItem();
        if (!item || !Array.isArray(item.history) || item.history.length < 2) return;
        const validCount = Number(lastChartPad.validCount) || item.history.length;
        if (validCount < 2) return;
        const rect = canvas.getBoundingClientRect();
        const padL = lastChartPad.padL;
        const plotW = Math.max(40, Number(lastChartPad.plotW) || (rect.width - padL - lastChartPad.padR));
        const relX = e.clientX - rect.left - padL;
        const idx = Math.max(0, Math.min(validCount - 1, Math.round((relX / plotW) * (validCount - 1))));
        lastHoverIndex = idx;
        drawAppleStocksChart(item, idx);
      });
```

#### 修改点 4.5：修复前端写请求吞错与 `btnSaveAndPullReal` 双监听器冲突（`P1-13`）

1. **`syncMyActiveListingsFromSteam`（`ui/apple_stocks_ui.html:2223-2260`）**：

```javascript
      return postJson("/api/sync_my_listings", {
        fetchMarketMetrics: true,
        async_mode: Boolean(silent)
      })
        .then(res => {
          if (btnEmpty) {
            btnEmpty.disabled = false;
            btnEmpty.classList.remove("opacity-60");
          }
          if (res && res.state && typeof window.applyBackendStatePayload === "function") {
            state.repriceNotice = null;
            window.applyBackendStatePayload(res.state);
          }
          if (switchToTab) {
            const tabBtn = document.getElementById("filterMyListed");
            if (tabBtn) tabBtn.click();
          }
          if (!silent) {
            showToast((res && res.message) || "✅ 已同步你挂在市场上的饰品");
          }
        })
        .catch(err => {
          if (btnEmpty) {
            btnEmpty.disabled = false;
            btnEmpty.classList.remove("opacity-60");
          }
          if (err && err.payload && err.payload.state && typeof window.applyBackendStatePayload === "function") {
            window.applyBackendStatePayload(err.payload.state);
          }
          if (!silent) {
            const rawMsg = String((err && err.message) || err || "");
            const isDisconnect = /failed to fetch|networkerror|load failed/i.test(rawMsg);
            const friendly = isDisconnect
              ? "本地服务连接已断开，请重新启动 SteamAutoLister"
              : rawMsg;
            showToast(`⚠️ 同步在售挂单失败：${friendly}`);
          }
        });
```

2. **`persistStrategyAndDeadline`（`ui/apple_stocks_ui.html:3138-3157`）与 `persistConfigPatch`（`L3249-3268`）**：

```javascript
      // L3138-3157
      const persistStrategyAndDeadline = (newStrat, newDate, successMsg) => {
        const prevStrat = state.strategy;
        const prevDate = state.targetSellByDate;
        if (newStrat) state.strategy = newStrat;
        if (newDate !== undefined) state.targetSellByDate = newDate;
        renderAll();
        return postJson("/api/save_config", {
          strategy: state.strategy,
          target_sell_by_date: state.targetSellByDate || ""
        })
          .then(res => {
            if (res && res.state && typeof window.applyBackendStatePayload === "function") {
              window.applyBackendStatePayload(res.state);
            }
            if (successMsg) showToast(successMsg);
          })
          .catch(err => {
            state.strategy = prevStrat;
            state.targetSellByDate = prevDate;
            renderAll();
            showToast(`⚠️ 保存策略/截止日失败：${(err && err.message) || err}`);
          });
      };
```

（调用处 `segT1` / `segT14` / `segDeadline` / `inputGlobalDate` 将原同步 `showToast(...)` 改为 `successMsg` 参数传入，确保仅保存成功后弹出绿色提示。）

```javascript
      // L3249-3268
      const persistConfigPatch = (patch, onRollback, successMsg) => {
        return postJson("/api/save_config", patch)
          .then(res => {
            if (res && res.state && typeof window.applyBackendStatePayload === "function") {
              window.applyBackendStatePayload(res.state);
            }
            if (successMsg) showToast(successMsg);
          })
          .catch(err => {
            if (typeof onRollback === "function") onRollback();
            showToast(`⚠️ 配置保存失败：${(err && err.message) || err}`);
          });
      };

      document.getElementById("chkPyramid").addEventListener("change", (e) => {
        const prevVal = state.enablePyramid;
        state.enablePyramid = e.target.checked;
        renderAll();
        persistConfigPatch({enable_pyramid: state.enablePyramid}, () => {
          state.enablePyramid = prevVal;
          e.target.checked = prevVal;
          renderAll();
        });
      });
```

3. **`btnRunPatrolNow`（`ui/apple_stocks_ui.html:3227-3245`）**：

```javascript
          postJson("/api/run_patrol", {relist_after_cancel: true})
            .then(res => {
              restore();
              if (res && res.state && typeof window.applyBackendStatePayload === "function") {
                window.applyBackendStatePayload(res.state);
              }
              renderPatrolBanner(res);
              showToast((res && res.message) || "✅ 临期巡检改价已完成", (res && res.requiresConfirmation) ? 6500 : 3500);
            })
            .catch(err => {
              restore();
              if (err && err.payload && err.payload.state && typeof window.applyBackendStatePayload === "function") {
                window.applyBackendStatePayload(err.payload.state);
              }
              showToast(`⚠️ 巡检失败：${(err && err.message) || err}`);
            });
```

4. **`btnSaveEditModal`（`/api/update_cost`，`ui/apple_stocks_ui.html:3511-3548`）**：

```javascript
      document.getElementById("btnSaveEditModal").addEventListener("click", () => {
        const item = getSelectedItem();
        if (!item) return;
        const cVal = parseFloat(document.getElementById("inputEditCost").value);
        const oVal = parseFloat(document.getElementById("inputEditOverride").value);
        const sDate = (document.getElementById("inputEditSellByDate") || {}).value || "";

        const prevSnapshot = {
          unitBuyCost: item.unitBuyCost,
          costSource: item.costSource,
          overrideBuyer: item.overrideBuyer,
          haltedByPump: item.haltedByPump,
          itemSellByDate: item.itemSellByDate
        };

        if (!isNaN(cVal) && cVal >= 0) {
          item.unitBuyCost = cVal;
          item.costSource = "手动校准";
        }
        if (!isNaN(oVal) && oVal > 0) {
          item.overrideBuyer = oVal;
          item.haltedByPump = false;
        } else {
          item.overrideBuyer = null;
        }
        item.itemSellByDate = sDate.trim();
        closeEdit();
        renderAll();

        postJson("/api/update_cost", {
          hashName: item.hashName,
          unitCost: !isNaN(cVal) && cVal >= 0 ? cVal : prevSnapshot.unitBuyCost,
          overrideBuyer: !isNaN(oVal) && oVal > 0 ? oVal : null,
          sellByDate: sDate.trim()
        })
          .then(res => {
            if (res && res.state && typeof window.applyBackendStatePayload === "function") {
              window.applyBackendStatePayload(res.state);
            }
            showToast(`✅ 已保存「${item.cnName}」的买价与专属卖出截止日`);
          })
          .catch(err => {
            Object.assign(item, prevSnapshot);
            renderAll();
            showToast(`⚠️ 保存成本失败（已回滚）：${(err && err.message) || err}`);
          });
      });
```

5. **`btnSaveAndPullReal` 静态监听器（`ui/apple_stocks_ui.html:3819-3827`）**：

```javascript
      document.getElementById("btnSaveAndPullReal").addEventListener("click", () => {
        // In desktop bridge mode, DESKTOP_BRIDGE_JS owns the save + pull lifecycle
        // and only closes modalSettings after /api/save_config & /api/fetch_inventory succeed.
        if (window.__safDesktopBridge) return;
        const curCookie = document.getElementById("cfgSteamLoginSecure").value.trim();
        if (!curCookie && !(state.configSummary && state.configSummary.has_steam_cookie)) {
          showToast("⚠️ 请先在第 ① 步粘贴你的 steamLoginSecure！");
          return;
        }
        modalSettings.classList.add("hidden");
        showToast("🚀 已保存配置并开始拉取你的真实 Steam 库存...");
      });
```

#### 修改点 4.6：批量上架弹窗同步 `window.__safBatchActive` 与断连失败上限退出（`P2-7`）
- **锚点**：`ui/apple_stocks_ui.html:3876-3935`
- **完整替换代码**：

```javascript
      let batchPollFailCount = 0;
      const MAX_BATCH_POLL_FAILURES = 5;

      function stopBatchPoll() {
        if (batchPollTimer) clearTimeout(batchPollTimer);
        batchPollTimer = null;
      }

      function _resetBatchButtons() {
        batchActive = false;
        window.__safBatchActive = false;
        document.getElementById("btnStartQueuePush").disabled = false;
        document.getElementById("btnStartQueuePush").classList.remove("opacity-50");
        document.getElementById("btnAbortBatch").classList.add("hidden");
      }

      function pollBatchStatus() {
        stopBatchPoll();
        fetch("/api/batch_sell/status")
          .then(r => {
            if (!r.ok) throw new Error(`HTTP ${r.status}`);
            return r.json();
          })
          .then(status => {
            batchPollFailCount = 0;
            renderBatchStatus(status);
            if (status.running) {
              batchActive = true;
              window.__safBatchActive = true;
              batchPollTimer = setTimeout(pollBatchStatus, 800);
            } else {
              _resetBatchButtons();
              if (status.message) showToast(status.message);
            }
          })
          .catch(err => {
            batchPollFailCount += 1;
            if (batchPollFailCount >= MAX_BATCH_POLL_FAILURES) {
              _resetBatchButtons();
              document.getElementById("batchProgressText").textContent =
                `⚠️ 连续 ${MAX_BATCH_POLL_FAILURES} 次获取上架进度失败，已停止轮询：${(err && err.message) || err}`;
              showToast("⚠️ 本地服务连接中断，已停止批量上架进度轮询");
              return;
            }
            batchPollTimer = setTimeout(pollBatchStatus, 1500);
          });
      }

      function openBatchModal() {
        const activeItems = state.items.filter(i => !i.isMarketWatch && !i.excludedSelfUse && !i.haltedByPump && !i.belowReservation && batchQty(i) > 0);
        const totalQty = activeItems.reduce((acc, i) => acc + batchQty(i), 0);
        const totalNet = activeItems.reduce((acc, i) => acc + getItemValuationSummary(i).totalNet, 0);
        const excludedQty = state.items.filter(i => i.excludedSelfUse).reduce((acc, i) => acc + i.quantity, 0);
        const haltedQty = state.items.filter(i => i.haltedByPump).reduce((acc, i) => acc + i.quantity, 0);
        const belowQty = state.items.filter(i => i.belowReservation && !i.excludedSelfUse && !i.haltedByPump).reduce((acc, i) => acc + i.quantity, 0);
        const pendingQty = state.items.reduce((acc, i) => acc + Number(i.pendingQuantity || 0), 0);
        const listedQty = state.items.reduce((acc, i) => acc + Number(i.listedQuantity || 0), 0);

        document.getElementById("batchSummaryBox").innerHTML = `
          <div class="flex justify-between"><span>当前启用策略:</span><strong>${escapeHtml(state.strategy)} (${state.enablePyramid ? "金字塔阶梯分批" : "单档基准"})</strong></div>
          <div class="flex justify-between"><span>待推送上架总件数:</span><strong>${totalQty} 件 (${activeItems.length} 个品种)</strong></div>
          <div class="flex justify-between"><span>已自动排除:</span><strong>${excludedQty} 件自用 · ${haltedQty} 件锁仓 · ${belowQty} 件低于底价</strong></div>
          <div class="flex justify-between"><span>台账已有记录:</span><strong>${listedQty} 件已上架 · ${pendingQty} 件待确认</strong></div>
          <div class="flex justify-between text-sm text-[#007AFF] pt-1 border-t border-black/5"><span>预计税后到手总净余额:</span><strong>¥${totalNet.toFixed(2)}</strong></div>
        `;
        document.getElementById("batchProgressBar").style.width = "0%";
        document.getElementById("batchProgressPct").textContent = "0%";
        document.getElementById("batchProgressText").textContent = "准备就绪（每次请求间隔 1.5s ~ 2.2s 防 429 限流）";
        document.getElementById("batchResults").classList.add("hidden");
        document.getElementById("batchResults").innerHTML = "";
        modalBatch.classList.remove("hidden");
        // Show a queue that is already running after a page refresh.
        fetch("/api/batch_sell/status")
          .then(r => {
            if (!r.ok) throw new Error(`HTTP ${r.status}`);
            return r.json();
          })
          .then(status => {
            if (status.running) {
              batchActive = true;
              window.__safBatchActive = true;
              batchPollFailCount = 0;
              document.getElementById("btnStartQueuePush").disabled = true;
              document.getElementById("btnStartQueuePush").classList.add("opacity-50");
              document.getElementById("btnAbortBatch").classList.remove("hidden");
              renderBatchStatus(status);
              pollBatchStatus();
            }
          })
          .catch(() => {});
      }
```

---

## 四、`P0-10` 既有单测 `X-CSRF-Token` 迁移清单

`P0-10` 对全部 `POST /api/*` 无条件强制校验 `X-CSRF-Token` 后，已全量检索 `tests/` 下全部测试文件，精确盘点出 **8 个文件、14 处 POST 调用点** 需要补充请求头 `"X-CSRF-Token": server.csrf_token`：

| 序号 | 测试文件 | 精确行号 | 目标端点 | 迁移方式 |
|---|---|---|---|---|
| 1 | `tests/test_app_launch.py` | L93-98 | `POST /api/heartbeat` | `headers` 增加 `"X-CSRF-Token": server.csrf_token` |
| 2 | `tests/test_app_launch.py` | L104-109 | `POST /api/window_closed` | `headers` 增加 `"X-CSRF-Token": server.csrf_token`（或在 JSON body 传 `{"csrfToken": server.csrf_token}`） |
| 3 | `tests/test_low_price_and_batch_sell.py` | L324-329 | `POST /api/batch_sell` | `headers` 增加 `"X-CSRF-Token": server.csrf_token` |
| 4 | `tests/test_v11_features.py` | L171-176 | `POST /api/toggle_self_use` | `headers` 增加 `"X-CSRF-Token": server.csrf_token` |
| 5 | `tests/test_v20_deadline_and_ui_metrics.py` | L283-288 | `POST /api/run_patrol` | `headers` 增加 `"X-CSRF-Token": server.csrf_token` |
| 6 | `tests/test_v21_market_explorer_and_chart.py` | L157-162 | `POST /api/market_search` | `headers` 增加 `"X-CSRF-Token": server.csrf_token` |
| 7 | `tests/test_v21_market_explorer_and_chart.py` | L171-182 | `POST /api/market_inspect` | `headers` 增加 `"X-CSRF-Token": server.csrf_token` |
| 8 | `tests/test_v26_audit_fixes.py` | L153-158 | `POST /api/update_cost` | `headers` 增加 `"X-CSRF-Token": server.csrf_token`（注：**L139-147 跨源 403 用例保持不变**） |
| 9 | `tests/test_v26_audit_fixes.py` | L388-393 | `POST /api/batch_sell` | `headers` 增加 `"X-CSRF-Token": server.csrf_token` |
| 10 | `tests/test_v26_audit_fixes.py` | L399-404 | `POST /api/save_config` | `headers` 增加 `"X-CSRF-Token": server.csrf_token` |
| 11 | `tests/test_v28_start_menu_pin.py` | L344-349 | `POST /api/pin_to_start` | `headers` 增加 `"X-CSRF-Token": server.csrf_token` |
| 12 | `tests/test_v28_start_menu_pin.py` | L344-349 | `POST /api/unpin_from_start` | 同循环覆盖 |
| 13 | `tests/test_v29_seamless_refresh.py` | L226-231 | `POST /api/refresh_item_quote` | `headers` 增加 `"X-CSRF-Token": server.csrf_token` |
| 14 | `tests/test_v29_seamless_refresh.py` | L244-249 | `POST /api/fetch_inventory` | `headers` 增加 `"X-CSRF-Token": server.csrf_token` |

**已核验无需修改的文件**：
- `tests/test_v29_unverified_history_reconcile.py`（L551-558 已传递 `X-CSRF-Token`）
- `tests/test_port_isolation.py`（仅测 Socket 端口隔离，无 POST）
- `steam_autolister_gui.py`（启动器无直接 HTTP POST 调用）

---

## 五、`tests/test_v30_wave2_security_frontend.py` 完整单测规格

本测试文件使用 Python 标准库 `unittest` + `http.client` / `urllib.request` + 正则/AST 静态检查，零外部依赖，完整覆盖全部 13 项缺陷。

### 5.1 用例矩阵

| 测试类 | 测试方法 | 覆盖缺陷 | 验证断言 |
|---|---|---|---|
| `TestP06WebViewXssAndCsp` | `test_get_index_returns_strict_nonce_csp_and_private_csrf` | `P0-6` | 响应含 `Content-Security-Policy`、`script-src` 含 `'nonce-...'` 且不含 `'unsafe-inline'`、`connect-src 'self'`、`worker-src blob:`；页面源码不含 `window.__SAF_CSRF_TOKEN__`；两次请求 `nonce` 不同。 |
| `TestP06WebViewXssAndCsp` | `test_ui_html_escapes_external_interpolations` | `P0-6` | 静态断言 `ui/apple_stocks_ui.html` 定义 `function escapeHtml(`，且 `item.cnName`、`entry.cnName`、`entry.hashName`、`sync.error`、`item.haltReason`、`r.message` 等均经 `escapeHtml(...)` 包裹。 |
| `TestP07HonestOrderTiers` | `test_no_fabricated_five_tier_synthesis` | `P0-7` | 静态断言 `renderMarketOrderTiersAndLegend` 不含 `(i + 1) * 12` 与 `item.ask1 * 0.015`，包含诚实降级提示文案。 |
| `TestP08SameAccountCdpGuard` | `test_cdp_sync_rejects_foreign_account_by_default` | `P0-8` | 账号 A 已配置时，`try_sync_cookies_from_cdp(allow_refresh=False)` 读取到账号 B Cookie 返回 `False` 且不覆盖 `config.steam_id` / `config.steam_login_secure`。 |
| `TestP08SameAccountCdpGuard` | `test_cdp_sync_allows_switch_when_explicit_and_clears_state` | `P0-8`, `P1-17` | 传 `allow_account_switch=True` 时切换至账号 B，且内存 `valuations`、`active_market_listings` 被清空、`data_source == "empty"`。 |
| `TestP09CookieDomainAndAutofillOrigin` | `test_domain_matches_blocks_spoofed_suffix` | `P0-9` | `_domain_matches("steamcommunity.com.evil.tld", "steamcommunity.com")` 为 `False`；`buff.163.com.evil.tld` 为 `False`；`.steamcommunity.com` / `steamcommunity.com` 为 `True`。 |
| `TestP09CookieDomainAndAutofillOrigin` | `test_extract_cookies_filters_expired_and_spoofed_domains` | `P0-9` | Mock CDP 返回过期 Cookie（`expires = now - 100`）、仿冒域 Cookie、子域 Cookie 与合法 apex Cookie，断言仅提取未过期的合法 apex Cookie。 |
| `TestP09CookieDomainAndAutofillOrigin` | `test_autofill_js_enforces_https_official_hostname` | `P0-9` | 断言 `build_steam_autofill_js` 包含 `proto !== "https:"` 与 `UNSAFE_ORIGIN` 守卫，且 `guard_only_js` 不包含密码字符串。 |
| `TestP10HttpHostAndCsrf` | `test_strict_host_header_validation` | `P0-10` | 使用 `http.client.HTTPConnection` 发送空 `Host`、`evil@127.0.0.1:<port>`、`127.0.0.1`（缺端口）、`127.0.0.1:9999`（错端口）、`evil.com:<port>`，全部返回 HTTP 403。 |
| `TestP10HttpHostAndCsrf` | `test_post_unconditionally_requires_csrf_without_browser_headers` | `P0-10` | 不带 `Origin`/`Referer`/`Sec-Fetch-*` 直接 POST `/api/save_config`、`/api/batch_sell`、`/api/heartbeat`，无 `X-CSRF-Token` 一律返回 HTTP 403；携带正确 `X-CSRF-Token` 返回 200。 |
| `TestP112SecretPreservation` | `test_save_config_empty_strings_preserve_secrets_and_explicit_clear_works` | `P1-12` | 已存 `buff_session`/`steamdt_api_key`/`csqaq_api_token` 后，POST 空串保留原值；传 `clear_buff_session: True` 才清空 `buff_session`；`proxy_url: ""` 仍可清空。 |
| `TestP113FrontendContractAndP114Chart` | `test_post_json_and_chart_guards_present` | `P1-13`, `P1-14` | 静态断言 `ui/apple_stocks_ui.html` 定义 `function postJson(`、关键写接口使用 `postJson(`、`btnSaveAndPullReal` 检查 `window.__safDesktopBridge`、`drawAppleStocksChart` 含 `Number.isFinite(p.price) && p.price > 0` / `Math.max(0,` / `Math.max(40,`、`mousemove` 含 `Array.isArray(item.history)`。 |
| `TestP116AutoLoginFixes` | `test_auto_login_works_when_remember_login_false_and_closes_tab_on_timeout` | `P1-16` | `remember_login=False` 下 `try_sync_cookies_from_cdp(force_extract=True)` 成功提取至内存但落盘 `config.json` 不含明文 Cookie；模拟超时/异常路径断言 `close_cdp_tab` 必然被调用；模拟 `CREDENTIALS_SUBMITTED` 后断言后续 `evaluate_js_on_tab` 不再含密码。 |
| `TestP117StateCleanupAndSmartParse` | `test_clear_login_session_and_smart_parse_not_overwritten` | `P1-17` | `clear_login_session()` 清空 `valuations`/`active_market_listings`；`save_config_dict({"steam_login_secure": "steamLoginSecure=76561198000000001%7C%7Ctok; sessionid=abc123"})` 后 `config.steam_login_secure` 保持解析后的纯净值而不被整段原文覆写。 |
| `TestP118MonotonicWatchdog` | `test_watchdog_survives_sleep_resume_jump` | `P1-18` | Mock `time.monotonic` 模拟 120s 休眠跃迁，随后恢复心跳，断言 `wait_for_window_lifecycle` 不在唤醒瞬间误杀服务，仅在显式 `mark_window_closed()` 后退出。 |
| `TestP26AndP27PollingAndHeartbeat` | `test_monotonic_data_revision_and_worker_single_path_heartbeat` | `P2-6`, `P2-7` | 验证 `get_state_payload()["dataRevision"]` 呈 `<seq>:<hash>` 且状态变更后 `seq` 严格递增；静态断言 `DESKTOP_BRIDGE_JS` 含 `_statePollInFlight`、`_workerHeartbeatActive`、不设 `hbWorker.onmessage = function() { sendHeartbeat(); }`，且 `openBatchModal` 设置 `window.__safBatchActive = true`、`pollBatchStatus` 含 `MAX_BATCH_POLL_FAILURES`。 |

### 5.2 完整可执行测试代码模板（`tests/test_v30_wave2_security_frontend.py`）

```python
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Wave 2 Zero-Tech-Debt Regression Suite (P0-6..P0-10, P1-12..P1-18, P2-6..P2-7)."""

from __future__ import annotations

import http.client
import json
import os
import re
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

from src import apple_server, cdp_auto_auth
from src.models import AppConfig


def _read_text(rel_path: str) -> str:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, rel_path), "r", encoding="utf-8") as f:
        return f.read()


class _ServerTestMixin:
    def _start_test_server(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        cfg = AppConfig()
        cfg.config_file = os.path.join(self._tmpdir.name, "config.json")
        cfg.exclusion_file = os.path.join(self._tmpdir.name, "excluded.json")
        cfg.inventory_cache_file = os.path.join(self._tmpdir.name, "inv_cache.json")
        cfg.purchase_ledger_file = os.path.join(self._tmpdir.name, "ledger.json")
        cfg.listed_ledger_file = os.path.join(self._tmpdir.name, "listed.json")
        self.backend = apple_server.AppleDesktopBackend(cfg)
        self.server, self.port = apple_server.create_apple_http_server(self.backend, host="127.0.0.1", port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def _stop_test_server(self):
        try:
            self.server.shutdown()
            self.server.server_close()
        finally:
            self._tmpdir.cleanup()


class TestWave2HttpSecurityAndCsp(unittest.TestCase, _ServerTestMixin):
    def setUp(self):
        self._start_test_server()

    def tearDown(self):
        self._stop_test_server()

    def test_p06_index_csp_nonce_and_private_csrf_closure(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=5) as r1:
            csp1 = r1.headers.get("Content-Security-Policy", "")
            html1 = r1.read().decode("utf-8")
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=5) as r2:
            csp2 = r2.headers.get("Content-Security-Policy", "")

        m1 = re.search(r"script-src[^;]*'nonce-([^']+)'", csp1)
        m2 = re.search(r"script-src[^;]*'nonce-([^']+)'", csp2)
        self.assertIsNotNone(m1)
        self.assertIsNotNone(m2)
        self.assertNotEqual(m1.group(1), m2.group(1))
        self.assertIn("connect-src 'self'", csp1)
        self.assertIn("worker-src blob:", csp1)
        self.assertNotIn("'unsafe-inline'", csp1.split("script-src", 1)[1].split(";", 1)[0])
        self.assertNotIn("window.__SAF_CSRF_TOKEN__", html1)

    def test_p010_strict_host_and_unconditional_csrf(self):
        bad_hosts = [
            f"evil@127.0.0.1:{self.port}",
            "127.0.0.1",
            f"127.0.0.1:{self.port + 1}",
            f"evil.example:{self.port}",
            f"127.0.0.1:{self.port} bad",
        ]
        for h in bad_hosts:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
            try:
                conn.putrequest("GET", "/api/state", skip_host=True)
                conn.putheader("Host", h)
                conn.endheaders()
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 403, f"Expected 403 for Host={h!r}")
            finally:
                conn.close()

        # Missing Host header -> 403
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.putrequest("GET", "/api/state", skip_host=True)
            conn.endheaders()
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 403)
        finally:
            conn.close()

        # POST without browser headers and without X-CSRF-Token -> 403
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/save_config",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 403)

        # POST with valid X-CSRF-Token -> 200
        req_ok = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/save_config",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "X-CSRF-Token": self.server.csrf_token,
            },
            method="POST",
        )
        with urllib.request.urlopen(req_ok, timeout=5) as resp:
            self.assertEqual(resp.status, 200)

    def test_p112_and_p117_secret_preservation_and_smart_parse(self):
        self.backend.config.buff_session = "buff_secret_1"
        self.backend.config.steamdt_api_key = "dt_key_1"
        self.backend.config.csqaq_api_token = "csqaq_tok_1"
        self.backend.config.proxy_url = "http://127.0.0.1:7890"

        # Empty strings must NOT clear the 3 secrets, but proxy_url may clear
        self.backend.save_config_dict({
            "buff_session": "",
            "steamdt_api_key": "",
            "csqaq_api_token": "",
            "proxy_url": "",
        })
        self.assertEqual(self.backend.config.buff_session, "buff_secret_1")
        self.assertEqual(self.backend.config.steamdt_api_key, "dt_key_1")
        self.assertEqual(self.backend.config.csqaq_api_token, "csqaq_tok_1")
        self.assertEqual(self.backend.config.proxy_url, "")

        # Explicit clear flag clears only the targeted secret
        self.backend.save_config_dict({"clear_buff_session": True})
        self.assertEqual(self.backend.config.buff_session, "")
        self.assertEqual(self.backend.config.steamdt_api_key, "dt_key_1")

        # P1-17: smart_parse_cookie_input result must not be overwritten by raw multi-cookie input
        raw_paste = "steamLoginSecure=76561198000000001%7C%7Cjwt_abc; sessionid=deadbeef1234567890abcdef"
        self.backend.save_config_dict({"steam_login_secure": raw_paste})
        self.assertEqual(self.backend.config.steam_login_secure, "76561198000000001%7C%7Cjwt_abc")
        self.assertEqual(self.backend.config.steam_id, "76561198000000001")

    def test_p26_monotonic_data_revision(self):
        s1 = self.backend.get_state_payload()
        rev1 = s1["dataRevision"]
        self.assertRegex(rev1, r"^\d+:[0-9a-f]{16}$")
        seq1 = int(rev1.split(":", 1)[0])

        self.backend.save_config_dict({"strategy": "T14"})
        s2 = self.backend.get_state_payload()
        rev2 = s2["dataRevision"]
        seq2 = int(rev2.split(":", 1)[0])
        self.assertGreater(seq2, seq1)


class TestWave2CdpAndSessionGuards(unittest.TestCase):
    def test_p09_domain_matches_and_autofill_origin_guard(self):
        self.assertTrue(cdp_auto_auth._domain_matches(".steamcommunity.com", "steamcommunity.com"))
        self.assertTrue(cdp_auto_auth._domain_matches("steamcommunity.com", "steamcommunity.com"))
        self.assertFalse(cdp_auto_auth._domain_matches("steamcommunity.com.evil.tld", "steamcommunity.com"))
        self.assertFalse(cdp_auto_auth._domain_matches("evil-steamcommunity.com", "steamcommunity.com"))
        self.assertFalse(cdp_auto_auth._domain_matches("buff.163.com.evil.tld", "buff.163.com"))

        js = cdp_auto_auth.build_steam_autofill_js("alice", "s3cr3t", "12345")
        self.assertIn('proto !== "https:"', js)
        self.assertIn("UNSAFE_ORIGIN", js)
        guard_only = cdp_auto_auth.build_steam_autofill_js("", "", "12345")
        self.assertNotIn("s3cr3t", guard_only)

    def test_p08_p116_p117_cdp_account_switch_and_force_extract(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = AppConfig()
            cfg.config_file = os.path.join(tmpdir, "config.json")
            cfg.exclusion_file = os.path.join(tmpdir, "excluded.json")
            cfg.inventory_cache_file = os.path.join(tmpdir, "inv_cache.json")
            cfg.purchase_ledger_file = os.path.join(tmpdir, "ledger.json")
            cfg.listed_ledger_file = os.path.join(tmpdir, "listed.json")
            cfg.steam_id = "76561198000000001"
            cfg.steam_login_secure = "76561198000000001||tokA"
            cfg.remember_login = True
            backend = apple_server.AppleDesktopBackend(cfg)
            backend.valuations = [object()]
            backend.data_source = "real"

            foreign_cookies = {
                "steam_id": "76561198000000002",
                "steam_login_secure": "76561198000000002||tokB",
                "session_id": "sessB",
                "buff_session": "",
                "buff_device_id": "",
                "has_steam_refresh": "",
            }
            with mock.patch("src.apple_server.extract_cookies_from_cdp", return_value=foreign_cookies):
                # Default: must block foreign account overwrite
                self.assertFalse(backend.try_sync_cookies_from_cdp(allow_refresh=False))
                self.assertEqual(backend.config.steam_id, "76561198000000001")
                self.assertEqual(len(backend.valuations), 1)

                # Explicit switch: must update account AND clear runtime state
                self.assertTrue(
                    backend.try_sync_cookies_from_cdp(
                        allow_refresh=False,
                        allow_account_switch=True,
                        force_extract=True,
                    )
                )
                self.assertEqual(backend.config.steam_id, "76561198000000002")
                self.assertEqual(backend.valuations, [])
                self.assertEqual(backend.data_source, "empty")

            # P1-16: remember_login=False + force_extract=True extracts to memory without writing secrets to disk
            backend.config.remember_login = False
            same_cookies = dict(foreign_cookies, steam_login_secure="76561198000000002||tokB2")
            with mock.patch("src.apple_server.extract_cookies_from_cdp", return_value=same_cookies):
                self.assertFalse(backend.try_sync_cookies_from_cdp(force_extract=False))
                self.assertTrue(backend.try_sync_cookies_from_cdp(force_extract=True))
                self.assertEqual(backend.config.steam_login_secure, "76561198000000002||tokB2")

    def test_p118_watchdog_sleep_resume_grace(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = AppConfig()
            cfg.config_file = os.path.join(tmpdir, "config.json")
            cfg.exclusion_file = os.path.join(tmpdir, "excluded.json")
            cfg.inventory_cache_file = os.path.join(tmpdir, "inv_cache.json")
            cfg.purchase_ledger_file = os.path.join(tmpdir, "ledger.json")
            cfg.listed_ledger_file = os.path.join(tmpdir, "listed.json")
            backend = apple_server.AppleDesktopBackend(cfg)

            # Simulate monotonic clock jumping +120s (OS sleep), then heartbeat resumes, then window closes
            clock_vals = iter([100.0, 100.0, 100.1, 220.1, 220.5, 221.0, 223.5])
            cur = [100.0]

            def fake_monotonic():
                try:
                    cur[0] = next(clock_vals)
                except StopIteration:
                    cur[0] += 1.0
                return cur[0]

            def fake_sleep(_dt):
                if cur[0] >= 220.5 and backend.close_requested_ts is None:
                    backend.touch_heartbeat()
                    backend.mark_window_closed()

            with mock.patch("src.apple_server.time.monotonic", side_effect=fake_monotonic), \
                 mock.patch("src.apple_server.time.sleep", side_effect=fake_sleep):
                backend.touch_heartbeat()
                apple_server.wait_for_window_lifecycle(
                    backend,
                    startup_grace_sec=45.0,
                    heartbeat_timeout_sec=45.0,
                    close_grace_sec=2.0,
                    poll_interval_sec=0.25,
                    sleep_resume_grace_sec=25.0,
                )
            self.assertIsNotNone(backend.close_requested_ts)


class TestWave2FrontendStaticContracts(unittest.TestCase):
    def test_frontend_xss_tiers_chart_and_batch_contracts(self):
        html = _read_text(os.path.join("ui", "apple_stocks_ui.html"))
        server_py = _read_text(os.path.join("src", "apple_server.py"))

        # P0-6
        self.assertIn("function escapeHtml(", html)
        self.assertIn("escapeHtml(item.cnName)", html)
        self.assertIn("escapeHtml(entry.cnName)", html)
        self.assertIn("escapeHtml(entry.hashName)", html)
        self.assertIn("escapeHtml(item.haltReason)", html)
        self.assertIn("escapeHtml(suffix)", html)

        # P0-7
        self.assertNotIn("(i + 1) * 12", html)
        self.assertNotIn("item.ask1 * 0.015", html)
        self.assertIn("实时五档深度暂不可用", html)

        # P1-13
        self.assertIn("function postJson(", html)
        self.assertIn("if (window.__safDesktopBridge) return;", html)

        # P1-14
        self.assertIn("Number.isFinite(p.price) && p.price > 0", html)
        self.assertIn("Array.isArray(item.history)", html)
        self.assertIn("Math.max(40,", html)

        # P2-6 & P2-7
        self.assertIn("_statePollInFlight", server_py)
        self.assertIn("_workerHeartbeatActive", server_py)
        self.assertNotIn("hbWorker.onmessage = function() { sendHeartbeat(); };", server_py)
        self.assertIn("MAX_BATCH_POLL_FAILURES", html)


if __name__ == "__main__":
    unittest.main()
```

---

## 六、验收门禁清单

按项目 `AGENTS.md §5` 顺序执行：
1. 应用上述 4 个源码文件替换与 8 个既有单测的 `X-CSRF-Token` 迁移，新增 `tests/test_v30_wave2_security_frontend.py`。
2. 运行 Wave 2 最小回归集：
   ```bash
   python3 -m unittest tests/test_v30_wave2_security_frontend.py tests/test_v26_audit_fixes.py tests/test_cdp_auto_auth.py tests/test_v29_seamless_refresh.py tests/test_app_launch.py -v
   ```
3. 运行全量单元测试（要求 0 fail / 0 error）：
   ```bash
   python3 -m unittest discover -s tests -v
   ```
4. 运行无头自检：
   ```bash
   python3 steam_autolister_gui.py --headless-self-test
   ```
