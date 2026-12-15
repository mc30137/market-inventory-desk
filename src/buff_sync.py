#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BUFF Purchase Cost Sync & Ledger Module (src/buff_sync.py)
==========================================================
Safely obtains user purchase costs from NetEase BUFF without scraping public
market listings (/api/market/goods):

1. Steam OpenID Auto-Login (`login_via_steam_openid`):
   Reuses the user's existing Steam cookies (`sessionid`, `steamLoginSecure`)
   to complete the Steam OpenID handshake with `buff.163.com/account/login/steam`
   and persist the resulting BUFF `session` and `Device-Id` cookies.
2. Low-Frequency Incremental Personal Order Sync (`sync_recent_buy_orders`):
   Only queries `GET https://buff.163.com/api/market/buy_order/history?game=csgo&page_num=N`
   for pages 1..3 (with 2.5s-3.5s delay) and stops immediately upon encountering
   an order ID already present in `purchase_ledger.json`.
3. Weighted Average Cost Resolver (`compute_weighted_unit_cost`):
   Matches current inventory quantity N against the most recent N purchased units
   in `purchase_ledger.json` (LIFO matching) to compute exact per-unit cost.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import http.cookiejar
import json
import os
import random
import re
import shutil
import sys
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Tuple

from src.storage import _atomic_write_json


@dataclass
class PurchaseOrderRecord:
    order_id: str
    market_hash_name: str
    market_name_cn: str
    unit_price_cny: float
    quantity: int
    purchased_at: int  # Unix timestamp
    source: str = "buff_history"


class PurchaseLedger:
    """Persistent local ledger of purchased items (`purchase_ledger.json`)."""

    def __init__(self, ledger_path: str = "purchase_ledger.json"):
        self._lock = threading.RLock()
        self.ledger_path = ledger_path
        self.orders: Dict[str, PurchaseOrderRecord] = {}
        self.load_corrupted: bool = False
        self.corrupt_backup_path: str = ""
        self.load()

    def load(self) -> None:
        with self._lock:
            self.load_corrupted = False
            self.corrupt_backup_path = ""
            if not os.path.exists(self.ledger_path):
                return
            try:
                with open(self.ledger_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if not isinstance(raw, dict):
                    raise ValueError("purchase_ledger.json 根节点不是 JSON 对象")
            except Exception as exc:
                self.load_corrupted = True
                bak = f"{self.ledger_path}.corrupt.{int(time.time())}.bak"
                try:
                    shutil.copy2(self.ledger_path, bak)
                    self.corrupt_backup_path = bak
                except Exception:
                    pass
                try:
                    sys.stderr.write(
                        f"[SteamAutoFlip] WARNING: PurchaseLedger load failed ({exc})\n"
                    )
                except Exception:
                    pass
                return
            raw_orders = raw.get("orders")
            if not isinstance(raw_orders, dict):
                return
            for oid, item in raw_orders.items():
                if not isinstance(item, dict):
                    continue
                try:
                    self.orders[str(oid)] = PurchaseOrderRecord(
                        order_id=str(item.get("order_id", oid)),
                        market_hash_name=str(item.get("market_hash_name", "")),
                        market_name_cn=str(item.get("market_name_cn", "")),
                        unit_price_cny=float(item.get("unit_price_cny", 0.0)),
                        quantity=max(1, int(item.get("quantity", 1))),
                        purchased_at=int(item.get("purchased_at", 0)),
                        source=str(item.get("source", "buff_history")),
                    )
                except (TypeError, ValueError):
                    continue

    def save(self, *, force: bool = False) -> None:
        with self._lock:
            if self.load_corrupted and not force:
                msg = (
                    f"买单台账文件加载损坏，已拒绝静默覆写原文件"
                    f"（备份：{self.corrupt_backup_path or self.ledger_path}）"
                )
                raise RuntimeError(msg)
            payload = {
                "updated_at": int(time.time()),
                "orders": {k: asdict(v) for k, v in self.orders.items()},
            }
            _atomic_write_json(self.ledger_path, payload, indent=2)

    def has_order(self, order_id: str) -> bool:
        with self._lock:
            return str(order_id) in self.orders

    def add_order(self, rec: PurchaseOrderRecord) -> bool:
        with self._lock:
            is_new = rec.order_id not in self.orders
            self.orders[rec.order_id] = rec
            return is_new

    def order_count(self) -> int:
        with self._lock:
            return len(self.orders)

    def snapshot_orders(self) -> List[PurchaseOrderRecord]:
        with self._lock:
            return list(self.orders.values())

    def compute_weighted_unit_cost(
        self,
        market_hash_name: str,
        market_name_cn: str,
        inventory_qty: int,
        fallback_cost: float = 0.0,
    ) -> Tuple[float, str]:
        """
        Matches up to `inventory_qty` units from the most recent matching orders
        in the ledger and returns (weighted_unit_cost_cny, source_description).
        """
        m_hash_low = (market_hash_name or "").strip().lower()
        m_cn_full = (market_name_cn or "").strip()
        m_cn_clean = m_cn_full.split("(")[0].strip()

        def _variant_tag(name: str) -> str:
            low = name.lower()
            if "stattrak" in low or "暗金" in low:
                return "st"
            if "souvenir" in low or "纪念品" in low:
                return "sv"
            return ""

        m_tag = _variant_tag(m_hash_low or m_cn_full)
        matched: List[PurchaseOrderRecord] = []
        for rec in self.snapshot_orders():
            if rec.unit_price_cny <= 0:
                continue
            r_hash = rec.market_hash_name.strip().lower()
            r_cn = rec.market_name_cn.strip()
            if m_hash_low and r_hash:
                if r_hash == m_hash_low:
                    matched.append(rec)
                    continue
                # Allow clipboard_paste records (including legacy rows where
                # Chinese names were saved in market_hash_name) to fall through
                # to Chinese name matching.
                if rec.source != "clipboard_paste":
                    continue
            if m_cn_full and r_cn:
                if r_cn == m_cn_full:
                    matched.append(rec)
                elif (
                    rec.source == "clipboard_paste"
                    and m_cn_clean
                    and "(" not in r_cn
                    and r_cn == m_cn_clean
                    and _variant_tag(r_cn) == m_tag
                ):
                    matched.append(rec)

        if not matched:
            return fallback_cost, "入库日/场外基准估算"

        # Sort newest first (LIFO matching current inventory)
        matched.sort(key=lambda r: r.purchased_at, reverse=True)
        needed = max(1, int(inventory_qty))
        taken_qty = 0
        total_spent = 0.0
        batches_used = 0

        for rec in matched:
            if taken_qty >= needed:
                break
            take = min(rec.quantity, needed - taken_qty)
            total_spent += take * rec.unit_price_cny
            taken_qty += take
            batches_used += 1

        if taken_qty < needed and fallback_cost > 0:
            rem = needed - taken_qty
            total_spent += rem * fallback_cost
            avg_cost = total_spent / needed
            return round(avg_cost, 2), f"BUFF账单({taken_qty}件)+估算({rem}件)"

        avg_cost = total_spent / max(1, taken_qty)
        return round(avg_cost, 2), f"BUFF账单同步 ({batches_used}批加权)"

    def parse_pasted_orders_text(self, raw_text: str) -> int:
        """
        Parses raw copied text from BUFF / Youpin purchase history webpage.
        Supports lines like:
          '千瓦武器箱 ¥3.85 × 20 购买成功'
          'Kilowatt Case ¥ 4.02 x 25'
        Returns number of NEW records added (re-pasting the same text is idempotent).
        """
        added = 0
        now_ts = int(time.time())
        pattern = re.compile(
            r"([^\n\r¥￥]{2,40}?)\s*[¥￥]\s*(\d+(?:\.\d{1,2})?)"
            r"(?:\s*[xX×*]\s*(\d+))?"
        )
        line_occ: Dict[Tuple[str, str, int], int] = {}
        for idx, match in enumerate(pattern.finditer(raw_text)):
            raw_name = match.group(1).strip(" \t-|·•")
            price = float(match.group(2))
            qty = int(match.group(3)) if match.group(3) else 1
            if price <= 0 or not raw_name:
                continue
            sig = (raw_name.lower(), f"{price:.2f}", qty)
            occ = line_occ.get(sig, 0)
            line_occ[sig] = occ + 1
            digest = hashlib.sha256(
                f"{sig[0]}|{sig[1]}|{sig[2]}|{occ}".encode("utf-8")
            ).hexdigest()[:16]
            oid = f"paste_{digest}"
            is_ascii = all(ord(ch) < 128 for ch in raw_name)
            is_new = self.add_order(
                PurchaseOrderRecord(
                    order_id=oid,
                    market_hash_name=raw_name if is_ascii else "",
                    market_name_cn=raw_name,
                    unit_price_cny=price,
                    quantity=qty,
                    purchased_at=now_ts - idx,
                    source="clipboard_paste",
                )
            )
            if is_new:
                added += 1
        if added > 0:
            self.save()
        return added


class BuffOrderSyncClient:
    """
    Handles Steam OpenID automatic login to NetEase BUFF and low-frequency
    incremental syncing of personal buy orders.
    """

    BUFF_BASE = "https://buff.163.com"

    def __init__(
        self,
        ledger: PurchaseLedger,
        steam_session_id: str = "",
        steam_login_secure: str = "",
        buff_session: str = "",
        buff_device_id: str = "",
        proxy_url: str = "",
    ):
        self.ledger = ledger
        self.steam_session_id = steam_session_id
        self.steam_login_secure = steam_login_secure
        self.buff_session = buff_session
        self.buff_device_id = buff_device_id or f"pc_{random.randint(10000000, 99999999)}"
        self.proxy_url = proxy_url
        self.cookie_jar = http.cookiejar.CookieJar()

    def _build_opener(self) -> urllib.request.OpenerDirector:
        handlers: List[Any] = [urllib.request.HTTPCookieProcessor(self.cookie_jar)]
        if self.proxy_url:
            handlers.append(
                urllib.request.ProxyHandler(
                    {"http": self.proxy_url, "https": self.proxy_url}
                )
            )
        return urllib.request.build_opener(*handlers)

    def login_via_steam_openid(self) -> Tuple[bool, str]:
        """
        Uses existing Steam session cookies (`sessionid` & `steamLoginSecure`)
        to automatically complete Steam OpenID login on `buff.163.com/account/login/steam`
        and extract the persisted BUFF `session` cookie.
        """
        if not self.steam_login_secure or not self.steam_session_id:
            return False, "缺少 Steam 登录 Cookie，无法执行 Steam 免密登录 BUFF"

        opener = self._build_opener()
        ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
        # Scope Steam session cookies strictly to steamcommunity.com so they are
        # never sent to buff.163.com on the initial OpenID redirect request.
        for ck_name, ck_val in (
            ("sessionid", self.steam_session_id),
            ("steamLoginSecure", self.steam_login_secure),
            ("Steam_Language", "schinese"),
        ):
            self.cookie_jar.set_cookie(
                http.cookiejar.Cookie(
                    version=0,
                    name=ck_name,
                    value=str(ck_val),
                    port=None,
                    port_specified=False,
                    domain="steamcommunity.com",
                    domain_specified=True,
                    domain_initial_dot=False,
                    path="/",
                    path_specified=True,
                    secure=True,
                    expires=None,
                    discard=True,
                    comment=None,
                    comment_url=None,
                    rest={},
                )
            )

        try:
            # Step 1: Request BUFF's Steam OpenID entry point -> redirects to steamcommunity.com/openid/login
            login_url = f"{self.BUFF_BASE}/account/login/steam?back_url=/market/buy_order/history"
            req1 = urllib.request.Request(
                login_url,
                headers={"User-Agent": ua},
            )
            with opener.open(req1, timeout=20) as resp1:
                html = resp1.read().decode("utf-8", errors="replace")

            # Step 2: Parse hidden OpenID form fields on Steam's authorization page
            action_m = re.search(r'<form[^>]+id=["\']openidForm["\'][^>]+action=["\']([^"\']+)["\']', html)
            post_url = action_m.group(1) if action_m else "https://steamcommunity.com/openid/login"
            post_host = (urllib.parse.urlparse(post_url).hostname or "").lower()
            if not (post_host == "steamcommunity.com" or post_host.endswith(".steamcommunity.com")):
                return False, "Steam OpenID 授权目标域名异常，已中止登录以保护凭证"

            form_fields: Dict[str, str] = {}
            for inp in re.finditer(r'<input[^>]+type=["\']hidden["\'][^>]*>', html):
                tag = inp.group(0)
                nm = re.search(r'name=["\']([^"\']+)["\']', tag)
                vl = re.search(r'value=["\']([^"\']*)["\']', tag)
                if nm and vl:
                    form_fields[nm.group(1)] = vl.group(1)

            if not form_fields.get("openidparams"):
                return False, "未能从 Steam OpenID 页面提取授权表单，建议在设置中直接填入 BUFF session"

            # Step 3: Submit OpenID confirmation back to Steam -> redirects back to BUFF and sets session cookie
            encoded = urllib.parse.urlencode(form_fields).encode("utf-8")
            req2 = urllib.request.Request(
                post_url,
                data=encoded,
                headers={
                    "User-Agent": ua,
                    "Referer": "https://steamcommunity.com/openid/login",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                method="POST",
            )
            with opener.open(req2, timeout=20) as _resp2:
                pass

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

            return False, "Steam OpenID 重定向完成但未获取到 BUFF session（可能需首次手机短信绑定）"
        except Exception as e:
            detail = str(e)
            if "10061" in detail or "积极拒绝" in detail:
                detail += "（本地代理/加速器未启动：请先打开代理软件，或在向导第③步留空改用系统直连）"
            return False, f"Steam OpenID 免密登录 BUFF 异常: {detail}"

    def sync_recent_buy_orders(
        self,
        max_pages: int = 3,
        fetch_page_fn: Optional[Any] = None,
        games: Optional[List[str]] = None,
    ) -> Tuple[int, str]:
        """
        Incrementally fetches up to `max_pages` (default 3) of personal buy orders
        from `/api/market/buy_order/history`. Stops immediately once a known order_id
        is encountered.
        """
        if fetch_page_fn is None and not self.buff_session:
            ok, msg = self.login_via_steam_openid()
            if not ok:
                return 0, msg

        new_records_count = 0
        max_pages = max(1, min(3, int(max_pages)))
        target_games = [str(g).strip().lower() for g in (games or ["csgo"]) if str(g).strip()]
        if not target_games:
            target_games = ["csgo"]

        for game_idx, game in enumerate(target_games):
            for page in range(1, max_pages + 1):
                if (page > 1 or game_idx > 0) and fetch_page_fn is None:
                    # Mandatory 2.5s - 3.5s human-like delay between pages/games
                    time.sleep(random.uniform(2.5, 3.5))

                try:
                    if fetch_page_fn is not None:
                        data = fetch_page_fn(page)
                    elif game == "csgo":
                        data = self._fetch_history_page_http(page)
                    else:
                        data = self._fetch_history_page_http(page, game=game)
                except Exception as e:
                    if game_idx == 0:
                        return new_records_count, f"拉取第 {page} 页买单异常: {e}"
                    break

                if data.get("code") != "OK":
                    # If session expired on page 1, try Steam OpenID auto-renewal once
                    if page == 1 and game_idx == 0 and fetch_page_fn is None:
                        ok, _ = self.login_via_steam_openid()
                        if ok:
                            try:
                                data = (
                                    self._fetch_history_page_http(page)
                                    if game == "csgo"
                                    else self._fetch_history_page_http(page, game=game)
                                )
                            except Exception as e:
                                return 0, f"重登后拉取买单失败: {e}"
                    if data.get("code") != "OK":
                        if game_idx == 0:
                            return new_records_count, f"BUFF 返回未登录或受限 ({data.get('code')})"
                        break

                payload = data.get("data") or {}
                items = payload.get("items") or []
                goods_infos = payload.get("goods_infos") or {}
                if not items:
                    break

                reached_existing = False
                for row in items:
                    oid = str(row.get("id", "")).strip()
                    if not oid:
                        continue
                    if self.ledger.has_order(oid):
                        # Incremental boundary reached: stop paginating immediately!
                        reached_existing = True
                        break

                    state_str = str(row.get("state", "")).upper()
                    if "SUCCESS" not in state_str:
                        continue

                    try:
                        price = float(row.get("price") or 0.0)
                        qty = max(1, int(row.get("num") or 1))
                        ts = int(row.get("created_at") or row.get("updated_at") or time.time())
                    except (TypeError, ValueError):
                        continue
                    goods_id = str(row.get("goods_id", ""))
                    g_info = goods_infos.get(goods_id) or {}
                    m_hash = str(
                        g_info.get("market_hash_name")
                        or row.get("market_hash_name")
                        or ""
                    ).strip()
                    m_cn = str(
                        g_info.get("name") or row.get("name") or m_hash
                    ).strip()

                    if price > 0 and (m_hash or m_cn):
                        self.ledger.add_order(
                            PurchaseOrderRecord(
                                order_id=oid,
                                market_hash_name=m_hash or m_cn,
                                market_name_cn=m_cn or m_hash,
                                unit_price_cny=price,
                                quantity=qty,
                                purchased_at=ts,
                                source="buff_history",
                            )
                        )
                        new_records_count += 1

                if reached_existing:
                    break

        if new_records_count > 0:
            self.ledger.save()
        return (
            new_records_count,
            f"成功增量同步 {new_records_count} 笔新买单 (已写入 purchase_ledger.json)",
        )

    def _fetch_history_page_http(self, page_num: int, game: str = "csgo") -> Dict[str, Any]:
        qs = urllib.parse.urlencode({"game": game, "page_num": page_num})
        url = f"{self.BUFF_BASE}/api/market/buy_order/history?{qs}"
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Referer": f"{self.BUFF_BASE}/market/buy_order/history?game={game}",
            "X-Requested-With": "XMLHttpRequest",
            "Cookie": f"session={self.buff_session}; Device-Id={self.buff_device_id}; Locale-Supported=zh-Hans",
        }
        opener = self._build_opener()
        req = urllib.request.Request(url, headers=headers, method="GET")
        with opener.open(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
