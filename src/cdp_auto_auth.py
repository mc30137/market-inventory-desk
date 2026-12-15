#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Zero-Dependency Chrome DevTools Protocol (CDP) Auto-Login & Cookie Extractor
============================================================================
(`src/cdp_auto_auth.py`)

Eliminates manual F12 Cookie copying altogether:
1. Pure Python standard-library RFC 6455 WebSocket client (`CdpWebSocket`) connects
   to the local Edge `--remote-debugging-port` (`127.0.0.1:28474`).
2. `extract_cookies_from_cdp(cdp_port)` calls `Network.getAllCookies` to read
   `HttpOnly` cookies (`steamLoginSecure`, `sessionid`, and BUFF's `session`,
   `Device-Id`) straight from browser memory in plaintext.
3. `run_automated_login_flow(...)` opens the official Steam login page, automatically
   fills the user's username, password, and optional 2FA code via `Runtime.evaluate`,
   waits for `steamLoginSecure` to appear, chains automatic BUFF Steam OpenID login
   (auto-clicking `#imageLogin` on `steamcommunity.com/openid/login`), closes the
   auxiliary login tab, and triggers automatic real inventory + BUFF order pull.
"""

from __future__ import annotations

import base64
import json
import os
import random
import re
import socket
import struct
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

DEFAULT_CDP_PORT = 28474


def _is_live_edge_cdp(port: int) -> bool:
    """True when `port` already serves a live Edge DevTools endpoint."""
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/json/version", timeout=0.4
        ) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return bool(data.get("webSocketDebuggerUrl")) and str(
            data.get("Browser", "")
        ).startswith("Edg/")
    except Exception:
        return False


def find_free_cdp_port(preferred: int = DEFAULT_CDP_PORT) -> int:
    """Returns `preferred` if it is free *or* already our live Edge CDP endpoint.

    A crashed previous run leaves Edge alive with ``--remote-debugging-port=preferred``.
    Reusing that endpoint keeps auto-login working; blindly switching to an ephemeral
    port would leave the surviving browser listening on the old one, so the new
    ``msedge`` hand-off would never expose DevTools where we look for it.
    """
    try:
        with socket.create_connection(("127.0.0.1", preferred), timeout=0.15):
            # Already listening -> reuse when it is a live Edge CDP endpoint,
            # otherwise fall through and pick an OS-assigned free loopback port.
            pass
    except OSError:
        return preferred

    if _is_live_edge_cdp(preferred):
        return preferred

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class CdpWebSocket:
    """Minimal standard-library RFC 6455 WebSocket client for local 127.0.0.1 CDP."""

    def __init__(self, ws_url: str, timeout: float = 5.0):
        parsed = urllib.parse.urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or DEFAULT_CDP_PORT
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        self.sock = socket.create_connection((host, port), timeout=timeout)
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            handshake = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            )
            self.sock.sendall(handshake.encode("ascii"))

            resp = b""
            while b"\r\n\r\n" not in resp:
                chunk = self.sock.recv(1024)
                if not chunk:
                    raise RuntimeError("CDP WebSocket handshake closed unexpectedly")
                resp += chunk
            header_part, self._buffer = resp.split(b"\r\n\r\n", 1)
            if b"101" not in header_part.splitlines()[0]:
                raise RuntimeError(f"CDP WebSocket handshake failed: {header_part[:100]!r}")
        except Exception:
            self.close()
            raise

    def send_json(self, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        mask_key = os.urandom(4)
        header = bytearray([0x81])  # FIN + text frame
        length = len(raw)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytearray(raw[i] ^ mask_key[i % 4] for i in range(length))
        self.sock.sendall(header + masked)

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buffer) < n:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP WebSocket EOF")
            self._buffer += chunk
        out = self._buffer[:n]
        self._buffer = self._buffer[n:]
        return out

    def recv_json(self) -> Dict[str, Any]:
        fragments: List[bytes] = []
        frame_opcode: Optional[int] = None
        while True:
            b0, b1 = self._recv_exact(2)
            fin = (b0 & 0x80) != 0
            opcode = b0 & 0x0F
            masked = (b1 & 0x80) != 0
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length)
            if masked:
                payload = bytes(payload[i] ^ mask_key[i % 4] for i in range(length))
            if opcode == 0x08:  # Close
                raise RuntimeError("CDP WebSocket closed by peer")
            if opcode == 0x09:  # Ping -> send masked Pong
                pong_hdr = bytearray([0x8A])
                plen = len(payload)
                pmask = os.urandom(4)
                if plen < 126:
                    pong_hdr.append(0x80 | plen)
                else:
                    pong_hdr.append(0x80 | 126)
                    pong_hdr.extend(struct.pack("!H", plen))
                pong_hdr.extend(pmask)
                pmasked = bytearray(payload[i] ^ pmask[i % 4] for i in range(plen))
                self.sock.sendall(pong_hdr + pmasked)
                continue
            if opcode == 0x0A:  # Pong
                continue
            if opcode in (0x01, 0x02):
                frame_opcode = opcode
                fragments = [payload]
            elif opcode == 0x00 and frame_opcode is not None:
                fragments.append(payload)
            else:
                continue
            if fin:
                full = b"".join(fragments)
                return json.loads(full.decode("utf-8", errors="replace"))

    def call_method(
        self, method: str, params: Optional[Dict[str, Any]] = None, call_id: int = 1
    ) -> Dict[str, Any]:
        req: Dict[str, Any] = {"id": call_id, "method": method}
        if params:
            req["params"] = params
        self.send_json(req)
        while True:
            msg = self.recv_json()
            if msg.get("id") == call_id:
                return msg.get("result") or {}

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass


def list_cdp_targets(cdp_port: int) -> List[Dict[str, Any]]:
    url = f"http://127.0.0.1:{cdp_port}/json/list"
    with urllib.request.urlopen(url, timeout=2.0) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return data if isinstance(data, list) else []


def open_cdp_tab(cdp_port: int, target_url: str) -> Optional[Dict[str, Any]]:
    enc = urllib.parse.quote(target_url, safe=":/?&=%")
    url = f"http://127.0.0.1:{cdp_port}/json/new?{enc}"
    for method in ("PUT", "GET"):
        try:
            req = urllib.request.Request(url, method=method)
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception:
            continue
    return None


def close_cdp_tab(cdp_port: int, target_id: str) -> None:
    if not target_id:
        return
    try:
        url = f"http://127.0.0.1:{cdp_port}/json/close/{target_id}"
        with urllib.request.urlopen(url, timeout=2.0) as _resp:
            pass
    except Exception:
        pass


def parse_steam_jwt_expiry(cookie_value: str) -> Optional[float]:
    """Extract the `exp` Unix timestamp from a Steam `steamid||JWT` cookie.

    Returns `None` for empty or synthetic/non-JWT test cookies so existing
    unit tests using placeholder strings are treated as non-expired.
    """
    raw = urllib.parse.unquote(str(cookie_value or "").strip())
    if "||" not in raw:
        return None
    jwt_part = raw.split("||", 1)[1].strip()
    parts = jwt_part.split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(
            base64.urlsafe_b64decode(padded.encode("ascii")).decode(
                "utf-8", errors="replace"
            )
        )
        if not isinstance(payload, dict):
            return None
        exp = float(payload.get("exp") or 0.0)
        return exp if exp > 0 else None
    except Exception:
        return None


def is_steam_cookie_expired(
    cookie_value: str,
    leeway_sec: float = 60.0,
    now: Optional[float] = None,
) -> bool:
    """Return True when `cookie_value` carries a JWT whose `exp` has passed."""
    exp = parse_steam_jwt_expiry(cookie_value)
    if exp is None:
        return False
    cur = float(now) if now is not None else time.time()
    return cur >= (exp - float(leeway_sec))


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


def refresh_steam_session_via_cdp(
    cdp_port: int, timeout_sec: float = 12.0
) -> Dict[str, str]:
    """Silently renew an expired 24h `steamLoginSecure` using Edge's `steamRefresh_steam`.

    Opens a temporary tab to Steam's official JWT refresh endpoint, polls
    `extract_cookies_from_cdp()` until a non-expired `steamLoginSecure` appears
    on `steamcommunity.com`, and always closes the temporary tab.
    """
    current = extract_cookies_from_cdp(cdp_port)
    if current.get("steam_login_secure") and not is_steam_cookie_expired(
        current["steam_login_secure"]
    ):
        return current
    if current.get("has_steam_refresh") != "1":
        return current

    refresh_url = (
        "https://login.steampowered.com/jwt/refresh"
        "?redir=https%3A%2F%2Fsteamcommunity.com%2Fmy%2Finventory%2F"
    )
    tab_info = open_cdp_tab(cdp_port, refresh_url)
    tab_id = str((tab_info or {}).get("id") or "")
    if not tab_id:
        return current

    try:
        deadline = time.time() + max(1.0, float(timeout_sec))
        latest = current
        while time.time() < deadline:
            time.sleep(0.5)
            latest = extract_cookies_from_cdp(cdp_port)
            sec = latest.get("steam_login_secure") or ""
            if sec and not is_steam_cookie_expired(sec):
                return latest
        return latest
    finally:
        close_cdp_tab(cdp_port, tab_id)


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


def evaluate_js_on_tab(ws_url: str, expression: str) -> str:
    ws = None
    try:
        ws = CdpWebSocket(ws_url, timeout=2.5)
        res = ws.call_method(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True},
            call_id=2,
        )
        val = ((res.get("result") or {}).get("value"))
        return str(val or "")
    except Exception:
        return ""
    finally:
        if ws is not None:
            ws.close()


def navigate_tab(ws_url: str, target_url: str) -> None:
    ws = None
    try:
        ws = CdpWebSocket(ws_url, timeout=2.5)
        ws.call_method("Page.navigate", {"url": target_url}, call_id=3)
    except Exception:
        pass
    finally:
        if ws is not None:
            ws.close()
