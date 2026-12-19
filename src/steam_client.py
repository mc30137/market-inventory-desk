#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Steam Community Market & Inventory HTTP Client (src/steam_client.py)
====================================================================
Handles rate-limited inventory fetching, homogeneous grouping, Q1 tri-state
self-use exclusion, order histogram / price history queries, optional
SteamDT / CSQAQ open-platform checks, and `POST /market/sellitem/`.
"""

from __future__ import annotations

import datetime as dt
import http.client
import socket
import json
import math
import os
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from statistics import median
from typing import Any, Dict, List, Optional, Set, Tuple

from src.cdp_auto_auth import is_steam_cookie_expired, parse_steam_jwt_expiry
from src.listing_patrol_mixin import ListingPatrolMixin
from src.models import (
    BUILTIN_ITEM_NAMEIDS,
    AppConfig,
    valid_sell_inventory,
    InventoryGroup,
    OrderBookTiers,
    OrderTier,
    PriceHistory,
    PricePoint,
    SellResult,
    extract_response_diagnostics,
    parse_json_no_duplicate_keys,
    write_rate_limit_message,
    SteamFeeCalculator,
)


_FOREIGN_CURRENCY_RE = re.compile(
    r"[$€£₽₩₺₴₫฿]|\b(?:USD|EUR|GBP|RUB|HKD|TWD|JPY|KRW|AUD|CAD|SGD|BRL|MXN|PLN|CHF|INR|MYR|PHP|THB|VND|IDR)\b",
    re.IGNORECASE,
)

HOT_MARKET_CATALOG: List[Dict[str, Any]] = [
    {
        "hashName": "Kilowatt Case",
        "cnName": "千瓦武器箱",
        "itemType": "武器箱",
        "isCommodity": True,
        "suggestedBuffCost": 3.95,
        "defaultAskCny": 7.50,
    },
    {
        "hashName": "Revolution Case",
        "cnName": "变革武器箱",
        "itemType": "武器箱",
        "isCommodity": True,
        "suggestedBuffCost": 2.45,
        "defaultAskCny": 4.35,
    },
    {
        "hashName": "Dreams & Nightmares Case",
        "cnName": "梦魇武器箱",
        "itemType": "武器箱",
        "isCommodity": True,
        "suggestedBuffCost": 8.10,
        "defaultAskCny": 13.80,
    },
    {
        "hashName": "Fracture Case",
        "cnName": "裂空武器箱",
        "itemType": "武器箱",
        "isCommodity": True,
        "suggestedBuffCost": 1.65,
        "defaultAskCny": 2.95,
    },
    {
        "hashName": "Recoil Case",
        "cnName": "反冲武器箱",
        "itemType": "武器箱",
        "isCommodity": True,
        "suggestedBuffCost": 1.15,
        "defaultAskCny": 2.05,
    },
    {
        "hashName": "Gallery Case",
        "cnName": "画廊武器箱",
        "itemType": "武器箱",
        "isCommodity": True,
        "suggestedBuffCost": 4.60,
        "defaultAskCny": 7.90,
    },
    {
        "hashName": "Anubis Collection Package",
        "cnName": "阿努比斯收藏包",
        "itemType": "纪念包/收藏包",
        "isCommodity": True,
        "suggestedBuffCost": 9.84,
        "defaultAskCny": 15.20,
    },
    {
        "hashName": "Copenhagen 2024 Contenders Sticker Capsule",
        "cnName": "2024年哥本哈根锦标赛竞争组印花胶囊",
        "itemType": "印花胶囊",
        "isCommodity": True,
        "suggestedBuffCost": 1.25,
        "defaultAskCny": 2.05,
    },
    {
        "hashName": "Copenhagen 2024 Legends Sticker Capsule",
        "cnName": "2024年哥本哈根锦标赛传奇组印花胶囊",
        "itemType": "印花胶囊",
        "isCommodity": True,
        "suggestedBuffCost": 1.28,
        "defaultAskCny": 2.10,
    },
    {
        "hashName": "Austin 2025 Legends Autograph Capsule",
        "cnName": "2025年奥斯汀锦标赛传奇组亲笔签名胶囊",
        "itemType": "印花胶囊",
        "isCommodity": True,
        "suggestedBuffCost": 1.32,
        "defaultAskCny": 2.12,
    },
    {
        "hashName": "2020 RMR Contenders",
        "cnName": "2020 RMR 竞争组战队胶囊",
        "itemType": "印花胶囊",
        "isCommodity": True,
        "suggestedBuffCost": 1.31,
        "defaultAskCny": 2.08,
    },
    {
        "hashName": "AK-47 | Slate (Field-Tested)",
        "cnName": "AK-47 | 墨岩 (久经沙场)",
        "itemType": "武器皮肤",
        "isCommodity": False,
        "suggestedBuffCost": 17.50,
        "defaultAskCny": 26.80,
    },
]


class _DirectConnectFailed(Exception):
    """Direct TCP/TLS failed before any HTTP bytes were sent."""


class _DirectHTTPSConnection(http.client.HTTPSConnection):
    def connect(self) -> None:
        try:
            super().connect()
        except (ConnectionError, socket.timeout, socket.gaierror) as exc:
            self.close()
            raise _DirectConnectFailed() from exc


class _UUFirstHandler(urllib.request.HTTPSHandler):
    """Prefer accelerator-managed direct reads. Never replay an HTTP response."""

    def __init__(self, client):
        super().__init__()
        self.client = client

    def https_open(self, req):
        if req.host.lower() != "steamcommunity.com":
            return super().https_open(req)
        proxy = self.client.community_system_proxy()
        if not proxy:
            return super().https_open(req)
        is_get = req.get_method() == "GET" and req.data is None
        if is_get:
            if time.monotonic() >= self.client._system_read_until:
                try:
                    resp = self.do_open(_DirectHTTPSConnection, req)
                    self.client._system_read_until = 0.0
                    return resp
                except _DirectConnectFailed:
                    # Only a failed connect reaches here. Certificate errors, HTTP
                    # statuses and failures after the request was sent propagate.
                    self.client._system_read_until = time.monotonic() + 300
            urllib.request.ProxyHandler({}).proxy_open(req, proxy, "https")
            return super().https_open(req)
        if self.client._system_read_until > 0:
            # A prior safe GET already proved direct connect fails; route POST
            # through the proven system proxy on the first attempt without replay.
            urllib.request.ProxyHandler({}).proxy_open(req, proxy, "https")
            return super().https_open(req)
        return super().https_open(req)


class SteamClient(ListingPatrolMixin):
    def __init__(self, config: AppConfig):
        self.config = config
        self._system_read_until = 0.0
        self._wallet_currency_proof = None
        self._last_req_ts: float = 0.0
        self._throttle_lock = threading.Lock()
        self._next_steam_slot: float = 0.0
        # v1.7: session-level breaker for the heavy `/market/orderbook` channel.
        # `None` = not probed yet, `False` = fast-fallback to priceoverview.
        self._query_action_available: Optional[bool] = None
        self._write_429_until = 0.0
        self._orderbook_breaker_until: float = 0.0
        self._priceoverview_breaker_until: float = 0.0
        # v1.8: the new `QueryPriceHistory` action can be unreachable behind
        # some accelerators while the legacy `/market/pricehistory/` works.
        self._history_available: Optional[bool] = None
        self._history_breaker_until: float = 0.0
        self._legacy_history_breaker_until: float = 0.0
        # Personal sales history is independent of public price history and listings.
        self._sale_history_breaker_until = 0.0
        self._sale_history_ssr_breaker_until = 0.0
        # v2.5: dedicated session breaker for `/market/actions?q=QueryMyListings`.
        # A 429 there used to burn 4 retries x 32/64/90s backoff (~297s startup).
        self._listings_available: Optional[bool] = None
        self._listings_breaker_until: float = 0.0
        self._listings_ssr_available: Optional[bool] = None
        self._listings_ssr_breaker_until: float = 0.0
        self.last_listings_rate_limited: bool = False
        self.last_listings_error: str = ""
        # v1.8: adaptive read burst window (burst first, then sustained).
        self._read_req_count: int = 0
        self.last_protected_context_error: str = ""
        self.last_failed_app_ids: Dict[int, str] = {}
        self.last_inventory_auth_suspected_expired: bool = False
        self.last_session_auth_failed: bool = False
        self._usd_to_cny_rate: float = 0.0
        self._usd_to_cny_samples: List[float] = []
        self.last_ctx2_total_count: int = 0
        self._last_ctx2_asset_count: int = 0
        self.nameid_cache: Dict[str, int] = dict(BUILTIN_ITEM_NAMEIDS)
        if os.path.exists(config.cache_file):
            try:
                with open(config.cache_file, "r", encoding="utf-8") as f:
                    for k, v in json.load(f).items():
                        self.nameid_cache[str(k)] = int(v)
            except Exception:
                pass

    @classmethod
    def _is_steam_host(cls, url: str) -> bool:
        try:
            host = (urllib.parse.urlparse(str(url)).hostname or "").lower()
        except Exception:
            return False
        return any(host == s or host.endswith("." + s) for s in cls.STEAM_HOST_SUFFIXES)

    @staticmethod
    def community_system_proxy() -> str:
        proxy = urllib.request.getproxies().get("https", "")
        return proxy if proxy and not urllib.request.proxy_bypass("steamcommunity.com") else ""

    def steam_route_label(self) -> str:
        proxy = self.config.proxy_url
        if proxy:
            label = "指定代理"
        elif self.config.steam_direct:
            if not self.config.steam_proxy_fallback:
                return "仅直连（不使用系统 HTTP 代理）"
            if time.monotonic() >= self._system_read_until:
                return "UU 优先（直连，是否接管由 UU 决定）"
            proxy = self.community_system_proxy()
            if not proxy:
                return "UU 优先（直连，系统代理不可用）"
            label = "UU 直连失败，社区请求暂用系统代理"
        else:
            label = "跟随系统"
            proxy = self.community_system_proxy()
            if not proxy:
                return "跟随系统（当前直连）"
        try:
            parsed = urllib.parse.urlsplit(proxy if "://" in proxy else "//" + proxy)
            port = f":{parsed.port}" if parsed.port else ""
            return f"{label}（{parsed.hostname or '未知主机'}{port}）"
        except ValueError:
            return f"{label}（地址格式异常）"

    def _build_opener(self) -> urllib.request.OpenerDirector:
        class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
                if new_req is None:
                    return None
                if not SteamClient._is_steam_host(newurl):
                    new_req.remove_header("Cookie")
                    new_req.remove_header("cookie")
                old_host = (urllib.parse.urlparse(req.full_url).hostname or "").lower()
                new_host = (urllib.parse.urlparse(newurl).hostname or "").lower()
                if old_host != new_host:
                    new_req.remove_header("Authorization")
                    new_req.remove_header("ApiToken")
                return new_req

        handlers: List[Any] = [_SafeRedirectHandler()]
        if self.config.steam_direct and not self.config.proxy_url:
            handlers.append(urllib.request.ProxyHandler({}))
            if self.config.steam_proxy_fallback:
                handlers.append(_UUFirstHandler(self))
        elif self.config.proxy_url:
            handlers.append(
                urllib.request.ProxyHandler(
                    {
                        "http": self.config.proxy_url,
                        "https": self.config.proxy_url,
                    }
                )
            )
        return urllib.request.build_opener(*handlers)

    STEAM_HOST_SUFFIXES = ("steamcommunity.com", "steampowered.com")

    def _throttle(self, write: bool = False, url: str = "") -> None:
        """Thread-safe Steam-only rate limiter with an adaptive read burst window.

        * write (`POST /market/sellitem/` or mutating POST) -> configured 1.5~2.2s, never faster;
        * Steam read                        -> 0.35~0.50s for the first
          `read_burst_count` calls, then 0.65~0.95s;
        * external open-platform APIs (SteamDT / CSQAQ) -> no Steam throttle.
        """
        if not write and url and not self._is_steam_host(url):
            return
        with self._throttle_lock:
            now = time.monotonic()
            if write:
                lo = float(self.config.delay_min_sec)
                hi = max(lo, float(self.config.delay_max_sec))
            else:
                self._read_req_count += 1
                burst = self._read_req_count <= max(
                    1, int(getattr(self.config, "read_burst_count", 8))
                )
                if burst:
                    lo = float(self.config.read_burst_delay_min_sec)
                    hi = float(self.config.read_burst_delay_max_sec)
                else:
                    lo = float(self.config.read_sustain_delay_min_sec)
                    hi = float(self.config.read_sustain_delay_max_sec)
                lo = min(lo, float(self.config.delay_min_sec))
                hi = min(max(hi, lo + 0.05), float(self.config.delay_max_sec))
            delay = random.uniform(lo, hi)
            send_at = max(now, self._next_steam_slot)
            self._next_steam_slot = send_at + delay
            self._last_req_ts = time.time()
        wait_sec = send_at - now
        if wait_sec > 0:
            time.sleep(wait_sec)

    def request_text(
        self,
        url: str,
        method: str = "GET",
        form_data: Optional[Dict[str, Any]] = None,
        extra_headers: Optional[Dict[str, str]] = None,
        use_cookies: bool = True,
        max_retries_override: Optional[int] = None,
        backoff_429_override: Optional[float] = None,
        timeout_override: Optional[float] = None,
    ) -> str:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Connection": "keep-alive",
        }
        if use_cookies and self._is_steam_host(url):
            c_parts = ["Steam_Language=schinese"]
            if self.config.session_id:
                c_parts.append(f"sessionid={self.config.session_id}")
            if self.config.steam_login_secure:
                c_parts.append(
                    f"steamLoginSecure={self.config.steam_login_secure}"
                )
            headers["Cookie"] = "; ".join(c_parts)
        if extra_headers:
            headers.update(extra_headers)

        body = None
        if form_data is not None:
            body = urllib.parse.urlencode(form_data).encode("utf-8")
            headers["Content-Type"] = (
                "application/x-www-form-urlencoded; charset=UTF-8"
            )

        opener = self._build_opener()
        retries = max(1, int(max_retries_override or self.config.max_retries))
        timeout_sec = float(timeout_override or 20.0)
        is_write = str(method or "GET").strip().upper() != "GET"
        for attempt in range(1, retries + 1):
            self._throttle(write=is_write, url=url)
            req = urllib.request.Request(
                url, data=body, headers=headers, method=method
            )
            try:
                with opener.open(req, timeout=timeout_sec) as resp:
                    return resp.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    if attempt < retries and not is_write:
                        base_backoff = (
                            float(backoff_429_override)
                            if backoff_429_override is not None
                            else float(self.config.backoff_429_sec)
                        )
                        wait_s = min(90.0, base_backoff * attempt)
                        time.sleep(wait_s)
                        continue
                    raise RuntimeError(f"HTTP 429 ({url})") from e
                raise RuntimeError(f"HTTP {e.code} ({url})") from e
            except Exception as e:
                if attempt < retries and not is_write:
                    time.sleep(2.0 * attempt)
                    continue
                raise RuntimeError(f"网络错误: {e}") from e
        raise RuntimeError("超过最大重试次数")

    def request_json(self, url: str, **kwargs: Any) -> Dict[str, Any]:
        return json.loads(self.request_text(url, **kwargs))

    @staticmethod
    def is_item_marked_self_use(
        m_hash: str,
        user_excluded_hashes: Optional[set] = None,
    ) -> bool:
        """v1.7 user rule: only an explicit toggle means self-use.

        Every unmarked item (new gun skins, cases, capsules, stickers) is
        sellable by default.  `resolve_tri_state_exclusion()` is kept below
        only for backward compatibility with the old unit test / legacy Tk UI.
        """
        return str(m_hash) in (user_excluded_hashes or set())

    @staticmethod
    def resolve_tri_state_exclusion(
        m_hash: str,
        is_box_or_sticker: bool,
        excluded_set: set,
        included_set: Optional[set] = None,
    ) -> bool:
        """
        LEGACY (v1.6) tri-state rule, retained for the old signature/tests and
        for `default_unmarked_weapons_to_self_use=True` users:
        1. explicitly in `excluded_set` -> True (Self-Use Locked);
        2. explicitly in `included_set` -> False (Allowed for Sale);
        3. otherwise force True for non-commodities (guns/knives/gloves).
        """
        if m_hash in excluded_set:
            return True
        if included_set and m_hash in included_set:
            return False
        return not is_box_or_sticker

    def write_429_remaining_sec(self) -> float:
        return max(0.0, self._write_429_until - time.time())

    def is_write_rate_limited(self) -> bool:
        return self.write_429_remaining_sec() > 0

    def reset_market_channel_state(self) -> None:
        """Forget the session-level breakers (e.g. after a proxy change)."""
        self._write_429_until = 0.0
        self._query_action_available = None
        self._orderbook_breaker_until = 0.0
        self._priceoverview_breaker_until = 0.0
        self.reset_history_channel_state()
        self.reset_listings_channel_state()
        self._read_req_count = 0

    @staticmethod
    def _is_429_error(exc: Exception) -> bool:
        if isinstance(exc, urllib.error.HTTPError):
            return int(getattr(exc, "code", 0) or 0) == 429
        msg = str(exc or "")
        head = msg.split("(", 1)[0]
        return bool(
            "HTTP 429" in msg
            or "429 限流" in msg
            or "too many requests" in msg.lower()
            or re.search(r"\b429\b", head)
        )

    def is_market_rate_limited(self) -> bool:
        now = time.time()
        return (
            self._priceoverview_breaker_until > now
            or self._legacy_history_breaker_until > now
            or self.listings_breaker_remaining_sec() > 0
        )

    def reset_listings_channel_state(
        self, preserve_active_breakers: bool = False
    ) -> None:
        now = time.time()
        if not preserve_active_breakers or now >= self._listings_breaker_until:
            self._listings_available = None
            self._listings_breaker_until = 0.0
        if not preserve_active_breakers or now >= self._listings_ssr_breaker_until:
            self._listings_ssr_available = None
            self._listings_ssr_breaker_until = 0.0
        if not self.has_active_listings_breaker():
            self.last_listings_rate_limited = False
            self.last_listings_error = ""

    def has_active_listings_breaker(self) -> bool:
        """Return True if EITHER JSON or SSR listings channel has an unexpired 429 cooldown."""
        return (
            not self._listings_query_channel_open()
            or not self._listings_ssr_channel_open()
        )

    def _listings_query_channel_open(self) -> bool:
        if self._listings_available is False:
            return time.time() >= self._listings_breaker_until
        return True

    def _listings_ssr_channel_open(self) -> bool:
        if self._listings_ssr_available is False:
            return time.time() >= self._listings_ssr_breaker_until
        return True

    def _listings_channel_open(self, force_probe: bool = False) -> bool:
        # A manual refresh may request all categories, never bypass an HTTP 429.
        return self._listings_query_channel_open() or self._listings_ssr_channel_open()

    def _trip_listings_breaker(self, reason: str = "") -> None:
        self._listings_available = False
        cooldown = float(
            getattr(self.config, "listings_breaker_cooldown_sec", 600.0) or 600.0
        )
        self._listings_breaker_until = time.time() + cooldown
        self.last_listings_rate_limited = True
        if reason and not self.last_listings_error:
            self.last_listings_error = str(reason)

    def _trip_listings_ssr_breaker(self, reason: str = "") -> None:
        self._listings_ssr_available = False
        cooldown = float(
            getattr(self.config, "listings_breaker_cooldown_sec", 600.0) or 600.0
        )
        self._listings_ssr_breaker_until = time.time() + cooldown
        self.last_listings_rate_limited = True
        if reason and not self.last_listings_error:
            self.last_listings_error = str(reason)

    def listings_breaker_remaining_sec(self) -> int:
        if self._listings_query_channel_open() or self._listings_ssr_channel_open():
            return 0
        return max(
            0,
            int(
                round(
                    min(self._listings_breaker_until, self._listings_ssr_breaker_until)
                    - time.time()
                )
            ),
        )

    def _sale_history_channel_open(self, ssr: bool = False) -> bool:
        until = self._sale_history_ssr_breaker_until if ssr else self._sale_history_breaker_until
        return time.time() >= until

    def _trip_sale_history_breaker(self, ssr: bool = False) -> None:
        until = time.time() + float(self.config.history_breaker_cooldown_sec or 600.0)
        if ssr:
            self._sale_history_ssr_breaker_until = until
        else:
            self._sale_history_breaker_until = until

    def history_breaker_remaining_sec(self) -> int:
        until = min(self._sale_history_breaker_until, self._sale_history_ssr_breaker_until)
        return max(0, math.ceil(until - time.time()))

    def _orderbook_channel_open(self) -> bool:
        if self._query_action_available is False:
            return time.time() >= self._orderbook_breaker_until
        return True

    def _trip_orderbook_breaker(self) -> None:
        self._query_action_available = False
        self._orderbook_breaker_until = time.time() + float(
            self.config.orderbook_breaker_cooldown_sec
        )

    @staticmethod
    def _parse_steam_datetime(raw: str) -> Optional[dt.datetime]:
        """Parse the date formats Steam puts in inventory owner descriptions."""
        text = str(raw or "").strip()
        if not text:
            return None
        iso = text.replace("Z", "+00:00")
        try:
            parsed = dt.datetime.fromisoformat(iso)
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone().replace(tzinfo=None)
            return parsed
        except ValueError:
            pass

        months = {
            "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
            "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
        }
        m = re.search(
            r"(?:tradable|marketable|tradable/marketable)\s+after\s+"
            r"([A-Za-z]{3,9})\s+(\d{1,2}),\s*(\d{4})"
            r"(?:\s*\(?(\d{1,2}):(\d{2})(?::(\d{2}))?\)?)?",
            text,
            re.I,
        )
        if m:
            month = months.get(m.group(1)[:3].lower())
            if month:
                try:
                    hour = int(m.group(4) or 7)
                    minute = int(m.group(5) or 0)
                    second = int(m.group(6) or 0)
                    parsed = dt.datetime(
                        int(m.group(3)), month, int(m.group(2)),
                        hour, minute, second,
                    )
                    if "GMT" in text.upper():
                        parsed = parsed + dt.timedelta(hours=8)
                    return parsed
                except ValueError:
                    pass

        m = re.search(
            r"(\d{4})年(\d{1,2})月(\d{1,2})日"
            r"(?:\s*[\(（]?\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*[\)）]?)?",
            text,
        )
        if m:
            try:
                return dt.datetime(
                    int(m.group(1)), int(m.group(2)), int(m.group(3)),
                    int(m.group(4) or 7), int(m.group(5) or 0),
                    int(m.group(6) or 0),
                )
            except ValueError:
                pass

        m = re.search(
            r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})"
            r"(?:[T\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?",
            text,
        )
        if m:
            try:
                return dt.datetime(
                    int(m.group(1)), int(m.group(2)), int(m.group(3)),
                    int(m.group(4) or 7), int(m.group(5) or 0),
                    int(m.group(6) or 0),
                )
            except ValueError:
                pass
        return None

    @staticmethod
    def _cooldown_text(desc: Dict[str, Any]) -> str:
        chunks: List[str] = []
        for key in ("owner_descriptions", "descriptions"):
            values = desc.get(key) or []
            if not isinstance(values, list):
                continue
            for item in values:
                if isinstance(item, dict):
                    chunks.append(str(item.get("value", "")))
                else:
                    chunks.append(str(item))
        return " ".join(chunks)

    @classmethod
    def is_permanent_non_marketable(cls, desc: Dict[str, Any]) -> bool:
        """Medals / coins / storage units / default content never become sellable."""
        m_hash = str(desc.get("market_hash_name", "")).strip()
        market_name = str(desc.get("market_name", "")).strip()
        item_type = str(desc.get("type", "")).strip()
        description_text = cls._cooldown_text(desc)
        haystack = f"{m_hash} {market_name} {item_type}".lower()
        permanent_markers = (
            "勋章", "徽章", "硬币", "纪念币", "奖杯", "储物组件", "默认",
            "storage unit", "service medal", "pick'em", "badge",
        )
        if any(marker in haystack for marker in permanent_markers):
            return True
        if re.search(r"\bcoin\b", haystack):
            return True
        # The stock "Music Kit | Valve, CS:GO" is free/default content and
        # never becomes marketable, even though Steam reports the generic
        # market_tradable_restriction=7 for it.
        if ("音乐盒" in item_type or "music kit" in item_type) and (
            "默认" in description_text or "default" in description_text.lower()
        ):
            return True
        return False

    @classmethod
    def is_market_listed_context_item(cls, desc: Dict[str, Any]) -> bool:
        """CS2 active market listings also appear in `contextid=16` with a
        blue owner_description (`已在 Steam 社区市场挂售`).  Exclude them from
        the trade-protected cooldown bucket so they are tracked as `listed`,
        not `trade_cooldown`.
        """
        text = cls._cooldown_text(desc).lower()
        if not text:
            return False
        markers = (
            "已在 steam 社区市场挂售",
            "社区市场挂售",
            "已在社区市场挂售",
            "listed on the steam community market",
            "currently listed on the steam community market",
            "on the steam community market",
        )
        return any(m in text for m in markers)

    @classmethod
    def parse_cooldown_info(
        cls,
        desc: Dict[str, Any],
        ledger_latest_ts: Optional[float] = None,
        ignore_marketable_flag: bool = False,
    ) -> Tuple[bool, str, float, bool]:
        """Return (is_cooldown, cooldown_until, remaining_days, estimated).

        Steam exposes several different date formats depending on locale and
        inventory API rollout.  `cache_expiration` is preferred; owner
        description text is the fallback; the BUFF ledger's latest purchase
        time is the final estimate.  Permanent non-marketable items (medals,
        coins, storage units, default items) are filtered out.
        """
        m_hash = str(desc.get("market_hash_name", "")).strip()
        if not m_hash:
            return False, "", 0.0, False
        try:
            marketable = int(desc.get("marketable", 0) or 0)
            restriction = max(
                int(desc.get("market_tradable_restriction", 0) or 0),
                int(desc.get("market_marketable_restriction", 0) or 0),
            )
        except (TypeError, ValueError):
            marketable, restriction = 0, 0
        if not ignore_marketable_flag and marketable == 1:
            return False, "", 0.0, False
        if cls.is_permanent_non_marketable(desc):
            return False, "", 0.0, False

        description_text = cls._cooldown_text(desc)

        marker_text = description_text.lower()
        has_marker = any(
            marker in marker_text
            for marker in (
                "后可交易", "后可在市场出售", "开放交易时间", "可交易时间", "可出售时间",
                "tradable after", "marketable after", "tradable/marketable after",
                "tradable & marketable after", "tradable and marketable after",
            )
        )

        until_dt = cls._parse_steam_datetime(
            str(desc.get("cache_expiration", "") or "")
        )
        estimated = False
        if until_dt is None:
            until_dt = cls._parse_steam_datetime(description_text)
        if until_dt is None and ledger_latest_ts and ledger_latest_ts > 0:
            until_dt = dt.datetime.fromtimestamp(float(ledger_latest_ts)) + dt.timedelta(days=7)
            estimated = True

        if until_dt is None:
            if not has_marker and any(
                perm in marker_text
                for perm in ("不可交易", "不可出售", "not marketable")
            ):
                return False, "", 0.0, False
            # A restriction without a date is still a cooldown, but we must
            # not invent a precise unlock time.  Keep it visible as "unknown".
            if restriction > 0 or has_marker:
                return True, "", 0.0, True
            return False, "", 0.0, False

        now = dt.datetime.now()
        remaining = max(0.0, (until_dt - now).total_seconds() / 86400.0)
        return (
            True,
            until_dt.strftime("%Y-%m-%d %H:%M"),
            round(remaining, 2),
            estimated,
        )

    def _inventory_referer(self) -> Dict[str, str]:
        return {
            "Referer": (
                "https://steamcommunity.com/profiles/"
                f"{self.config.steam_id}/inventory/"
            )
        }

    def _fetch_context_assets(
        self,
        context_id: int,
        strict: bool = True,
        app_id: Optional[int] = None,
        *,
        is_primary_app: Optional[bool] = None,
        fast_retry: bool = False,
    ) -> Tuple[List[Dict[str, Any]], Dict[Tuple[str, str], Dict[str, Any]]]:
        """Fetch one inventory context (2 = normal, 16 = trade protected)."""
        target_app_id = int(app_id or self.config.app_id)
        if is_primary_app is None:
            is_primary_app = target_app_id == int(self.config.app_id)
        assets_all: List[Dict[str, Any]] = []
        desc_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
        start_assetid: Optional[str] = None
        visited_cursors: Set[str] = set()
        max_pages = 50
        is_secondary = int(context_id) != int(self.config.context_id)
        if is_secondary and is_primary_app:
            self.last_protected_context_error = ""
        headers = self._inventory_referer()
        headers["X-Requested-With"] = "XMLHttpRequest"
        request_kwargs: Dict[str, Any] = {"extra_headers": headers}
        if not strict or fast_retry:
            # Allow 2 attempts so a single 429 or transient timeout after contextid=2
            # actually retries once instead of immediately dropping all 7-day CD items.
            request_kwargs.update(
                {
                    "max_retries_override": 2,
                    "backoff_429_override": 3.0,
                    "timeout_override": 10.0,
                }
            )

        while True:
            params: Dict[str, Any] = {"l": self.config.language, "count": 2000}
            if start_assetid:
                params["start_assetid"] = start_assetid
            url = (
                f"https://steamcommunity.com/inventory/"
                f"{self.config.steam_id}/{target_app_id}/{int(context_id)}?"
                + urllib.parse.urlencode(params)
            )
            try:
                data = self.request_json(url, **request_kwargs)
            except Exception as exc:
                if strict:
                    raise
                if is_secondary and is_primary_app:
                    self.last_protected_context_error = str(exc)
                return [], {}
            if not data or not data.get("success"):
                if strict:
                    raise RuntimeError("读取 Steam 库存失败，请检查 Cookie 或加速器状态")
                if is_secondary and is_primary_app:
                    self.last_protected_context_error = f"success={data.get('success') if isinstance(data, dict) else 'null'}"
                return [], {}

            if not is_secondary and is_primary_app and isinstance(data, dict):
                try:
                    t_cnt = int(data.get("total_inventory_count") or 0)
                    if t_cnt > self.last_ctx2_total_count:
                        self.last_ctx2_total_count = t_cnt
                except (TypeError, ValueError):
                    pass

            for d in data.get("descriptions", []):
                desc_map[(str(d.get("classid", "")), str(d.get("instanceid", "0")))] = d
            for a in data.get("assets", []):
                assets_all.append(a)

            if is_secondary and is_primary_app and not assets_all:
                if (
                    is_steam_cookie_expired(self.config.steam_login_secure)
                    or getattr(self, "last_session_auth_failed", False)
                    or (self.last_ctx2_total_count > self._last_ctx2_asset_count)
                ):
                    self.last_protected_context_error = (
                        "Steam 登录态已过期，contextid=16 仅返回空结果，7天冷却/交易保护饰品被隐藏"
                    )
                    self.last_inventory_auth_suspected_expired = True

            if not data.get("more_items"):
                break
            start_assetid = str(data.get("last_assetid") or "").strip()
            if not start_assetid:
                raise RuntimeError("库存分页返回 more_items=True 但缺少 last_assetid 游标")
            if start_assetid in visited_cursors:
                raise RuntimeError("库存分页游标重复停滞，拒绝不完整快照")
            if len(visited_cursors) + 1 >= max_pages:
                raise RuntimeError("库存分页超过最大页数限制")
            visited_cursors.add(start_assetid)
        return assets_all, desc_map

    def fetch_inventory_groups(
        self,
        excluded_set: set,
        saved_costs: Dict[str, float],
        ledger_latest_ts_by_hash: Optional[Dict[str, float]] = None,
    ) -> List[InventoryGroup]:
        if not self.config.steam_id:
            raise ValueError("请先在【账号与接口设置】中填写 SteamID 或 Cookie")

        self.last_inventory_auth_suspected_expired = False
        self.last_protected_context_error = ""
        self.last_failed_app_ids = {}
        self.last_ctx2_total_count = 0
        self._last_ctx2_asset_count = 0

        enabled_apps = (
            self.config.get_enabled_app_ids()
            if hasattr(self.config, "get_enabled_app_ids")
            else [int(self.config.app_id)]
        )
        primary_app_id = int(enabled_apps[0]) if enabled_apps else int(self.config.app_id)
        desc_by_ctx: Dict[Tuple[int, int, str, str], Dict[str, Any]] = {}
        tagged: List[Tuple[Dict[str, Any], int, int]] = []
        seen: Set[Tuple[int, str]] = set()
        any_app_succeeded = False
        primary_error: Optional[Exception] = None
        protected_ctx = int(getattr(self.config, "trade_protected_context_id", 16) or 16)

        for aid in enabled_apps:
            aid_int = int(aid)
            is_primary = aid_int == primary_app_id
            if is_primary:
                try:
                    assets_all, desc_map = self._fetch_context_assets(
                        int(self.config.context_id),
                        strict=True,
                        app_id=aid_int,
                        is_primary_app=True,
                    )
                    any_app_succeeded = True
                    self._last_ctx2_asset_count = len(assets_all)
                    if self.last_ctx2_total_count > len(assets_all):
                        self.last_inventory_auth_suspected_expired = True
                        self.last_protected_context_error = (
                            f"Steam 登录态可能已过期（库存总数 {self.last_ctx2_total_count} 件，"
                            f"仅返回 {len(assets_all)} 件公开饰品，7天冷却/交易保护饰品被隐藏）"
                        )
                except Exception as exc:
                    primary_error = exc
                    self.last_failed_app_ids[aid_int] = str(exc)
                    assets_all, desc_map = [], {}
            else:
                try:
                    assets_all, desc_map = self._fetch_context_assets(
                        int(self.config.context_id),
                        strict=True,
                        app_id=aid_int,
                        is_primary_app=False,
                        fast_retry=True,
                    )
                    any_app_succeeded = True
                except Exception as exc:
                    self.last_failed_app_ids[aid_int] = str(exc)
                    assets_all, desc_map = [], {}

            for k, v in desc_map.items():
                desc_by_ctx[(aid_int, int(self.config.context_id), k[0], k[1])] = v
            for a in assets_all:
                asset_id_str = str(a.get("assetid"))
                seen_key = (aid_int, asset_id_str)
                if seen_key in seen:
                    continue
                seen.add(seen_key)
                tagged.append((a, aid_int, int(self.config.context_id)))

            # Trade-protected context (contextid=16) applies to CS2 (730) only.
            if aid_int == 730 and protected_ctx and protected_ctx != int(self.config.context_id):
                try:
                    tp_assets, tp_desc = self._fetch_context_assets(
                        protected_ctx, strict=False, app_id=730, is_primary_app=True
                    )
                except Exception as exc:
                    self.last_protected_context_error = str(exc)
                    tp_assets, tp_desc = [], {}
                for k, v in tp_desc.items():
                    desc_by_ctx[(aid_int, protected_ctx, k[0], k[1])] = v
                for a in tp_assets:
                    asset_id_str = str(a.get("assetid"))
                    seen_key = (aid_int, asset_id_str)
                    if seen_key in seen:
                        continue
                    seen.add(seen_key)
                    tagged.append((a, aid_int, protected_ctx))

        if not any_app_succeeded and primary_error is not None:
            raise primary_error

        groups: Dict[str, InventoryGroup] = {}
        ledger_latest_ts_by_hash = ledger_latest_ts_by_hash or {}
        for a, src_app_id, src_context in tagged:
            desc = desc_by_ctx.get(
                (int(src_app_id), int(src_context), str(a.get("classid", "")), str(a.get("instanceid", "0")))
            )
            if not desc:
                continue

            m_hash = str(desc.get("market_hash_name", "")).strip()
            if not m_hash:
                continue
            m_cn = str(desc.get("market_name", m_hash)).strip()
            is_comm = int(desc.get("commodity", 0) or 0) == 1
            i_type = str(desc.get("type", "")).strip()

            try:
                marketable = int(desc.get("marketable", 0) or 0) == 1
            except (TypeError, ValueError):
                marketable = False

            is_protected = int(src_context) != int(self.config.context_id)
            is_cooldown = False
            cooldown_until = ""
            cooldown_days = 0.0
            cooldown_estimated = False
            if is_protected:
                # Everything in contextid=16 is under the 7-day trade hold,
                # even if Steam happened to report marketable=1.
                marketable = False
                if self.is_permanent_non_marketable(desc):
                    continue
                if self.is_market_listed_context_item(desc):
                    continue
                is_cooldown, cooldown_until, cooldown_days, cooldown_estimated = (
                    self.parse_cooldown_info(
                        desc,
                        ledger_latest_ts_by_hash.get(m_hash.lower()),
                        ignore_marketable_flag=True,
                    )
                )
                if not is_cooldown:
                    # Protection without a parseable unlock date is still a
                    # cooldown; never drop the asset.
                    is_cooldown = True
                    cooldown_estimated = True
            elif not marketable:
                is_cooldown, cooldown_until, cooldown_days, cooldown_estimated = (
                    self.parse_cooldown_info(
                        desc,
                        ledger_latest_ts_by_hash.get(m_hash.lower()),
                    )
                )
                if not is_cooldown:
                    continue

            is_box_or_sticker = is_comm or any(
                kw in m_hash.lower() or kw in i_type.lower()
                for kw in (
                    "case",
                    "capsule",
                    "sticker",
                    "package",
                    "武器箱",
                    "胶囊",
                    "印花",
                    "纪念包",
                )
            )

            if m_hash not in groups:
                # v1.7: only an explicit user toggle locks an item as self-use.
                # Unmarked gun skins are sellable (the v1.6 "force every unseen
                # weapon to self-use" rule is opt-in via config now).
                if getattr(self.config, "default_unmarked_weapons_to_self_use", False):
                    default_excluded = self.resolve_tri_state_exclusion(
                        m_hash=m_hash,
                        is_box_or_sticker=is_box_or_sticker,
                        excluded_set=excluded_set,
                        included_set=getattr(self, "_included_set", set()),
                    )
                else:
                    default_excluded = self.is_item_marked_self_use(
                        m_hash, excluded_set
                    )
                groups[m_hash] = InventoryGroup(
                    market_hash_name=m_hash,
                    market_name_cn=m_cn,
                    app_id=int(src_app_id),
                    context_id=self.config.context_id,
                    is_commodity=is_box_or_sticker,
                    item_type=i_type or ("同质商品" if is_box_or_sticker else ("Dota 2 饰品" if int(src_app_id) == 570 else "武器皮肤")),
                    excluded_self_use=default_excluded,
                    unit_buy_cost_cny=saved_costs.get(m_hash, 0.0),
                )

            group = groups[m_hash]
            asset_id = str(a["assetid"])
            if asset_id in group.asset_ids or asset_id in group.cooldown_asset_ids:
                continue
            if marketable:
                group.asset_ids.append(asset_id)
            else:
                group.cooldown_asset_ids.append(asset_id)
                if is_protected:
                    group.trade_protected_asset_ids.append(asset_id)
                if cooldown_until:
                    if not group.cooldown_until or cooldown_until < group.cooldown_until:
                        group.cooldown_until = cooldown_until
                        group.cooldown_remaining_days = cooldown_days
                        group.cooldown_is_estimated = cooldown_estimated
                elif not group.cooldown_until:
                    group.cooldown_is_estimated = True

        return sorted(
            groups.values(),
            key=lambda g: (not g.excluded_self_use, g.quantity),
            reverse=True,
        )

    def resolve_item_nameid(self, market_hash_name: str, app_id: Optional[int] = None) -> int:
        if market_hash_name in self.nameid_cache:
            return self.nameid_cache[market_hash_name]
        target_app_id = int(app_id or self.config.app_id)
        enc = urllib.parse.quote(market_hash_name, safe="")
        url = f"https://steamcommunity.com/market/listings/{target_app_id}/{enc}"
        html = self.request_text(url)
        m = re.search(r"Market_LoadOrderSpread\(\s*(\d+)\s*\)", html)
        if not m:
            raise RuntimeError(f"无法解析 item_nameid: {market_hash_name}")
        nid = int(m.group(1))
        self.nameid_cache[market_hash_name] = nid
        try:
            with open(self.config.cache_file, "w", encoding="utf-8") as f:
                json.dump(self.nameid_cache, f, indent=2)
        except Exception:
            pass
        return nid

    # ------------------------------------------------------------------
    # Steam 2026 market "query action" API.
    # Steam replaced the legacy listing page (`Market_LoadOrderSpread`) and
    # `itemordershistogram` endpoint with an SSR React market page.  The new
    # backend exposes the same data through:
    #   GET /market/orderbook?q=Load&qp=[730,"<market_hash_name>"]
    #   GET /market/actions?q=QueryPriceHistory&qp=[730,"<market_hash_name>"]
    # Both require the `x-valve-request-type: queryAction` header.
    # ------------------------------------------------------------------
    QUERY_ACTION_HEADER = "x-valve-request-type"

    def _mutation_action(self, path: str, action: str, *args: Any) -> Any:
        """Call Steam 2026 SSR `mutationAction` endpoint (`POST /market/actions`)."""
        url = f"https://steamcommunity.com{path}"
        body = json.dumps(
            {"m": action, "mp": list(args)},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Content-Type": "application/json; charset=utf-8",
            self.QUERY_ACTION_HEADER: "mutationAction",
            "Origin": "https://steamcommunity.com",
            "Referer": "https://steamcommunity.com/market/",
            "Connection": "keep-alive",
        }
        c_parts = ["Steam_Language=schinese"]
        if self.config.session_id:
            c_parts.append(f"sessionid={self.config.session_id}")
        if self.config.steam_login_secure:
            c_parts.append(f"steamLoginSecure={self.config.steam_login_secure}")
        headers["Cookie"] = "; ".join(c_parts)

        self._throttle(write=True, url=url)
        opener = self._build_opener()
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with opener.open(req, timeout=20.0) as resp:
                raw_text = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"HTTP {e.code} ({url})") from e
        try:
            payload = parse_json_no_duplicate_keys(raw_text)
        except (ValueError, TypeError) as exc:
            snippet = raw_text.strip()[:240]
            if write_rate_limit_message(raw_text) and not write_rate_limit_message(snippet):
                snippet = f"HTTP 429 Too Many Requests: {snippet}"
            raise RuntimeError(f"Steam 返回非 JSON 响应: {snippet}") from exc
        if (isinstance(payload, dict) and payload.get("data") is not None
                and set(payload.keys()).issubset({"data", "success", "eResult"})
                and all(
                    (payload[k] is True)
                    or (type(payload[k]) is int and payload[k] == 1)
                    or (isinstance(payload[k], str) and payload[k].strip().lower() in ("true", "1"))
                    for k in ("success", "eResult") if k in payload
                )):
            return payload["data"]
        return payload

    def _query_action(
        self, path: str, action: str, *args: Any, fast_mode: bool = False
    ) -> Dict[str, Any]:
        qp = json.dumps(list(args), ensure_ascii=False, separators=(",", ":"))
        qs = urllib.parse.urlencode({"q": action, "qp": qp})
        url = f"https://steamcommunity.com{path}?{qs}"
        request_kwargs: Dict[str, Any] = {
            "extra_headers": {
                self.QUERY_ACTION_HEADER: "queryAction",
                "Accept": "application/json",
            },
        }
        if fast_mode:
            request_kwargs.update(
                {
                    "max_retries_override": max(1, int(self.config.read_max_retries)),
                    "backoff_429_override": 6.0,
                    "timeout_override": float(self.config.read_timeout_sec),
                }
            )
        payload = self.request_json(url, **request_kwargs)
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
            return payload["data"]
        return payload if isinstance(payload, dict) else {}

    def wallet_session_key(self) -> Tuple[str, str, str]:
        return self.config.steam_id, self.config.steam_login_secure, self.config.session_id

    def remember_wallet_currency(self, session_key: Tuple[str, str, str], raw: Any) -> None:
        if session_key != self.wallet_session_key() or not all(session_key):
            return
        currency = int(raw) if (type(raw) is int or (
            isinstance(raw, str) and raw.isascii() and raw.isdecimal() and len(raw) <= 3
        )) else None
        self._wallet_currency_proof = (session_key, currency)

    def clear_wallet_currency(self) -> None:
        self._wallet_currency_proof = None

    def wallet_trade_error(self) -> Optional[str]:
        proof = self._wallet_currency_proof
        if proof is None or proof[0] != self.wallet_session_key() or proof[1] is None:
            return "无法确认 Steam 钱包币种，已停用上架、改价和撤单；请检查连接后重试"
        if proof[1] != 23:
            return "本工具只支持人民币 Steam 钱包；请在 Steam 手动管理挂单"
        return None

    def fetch_wallet_fee_info(self) -> Optional[Dict[str, Any]]:
        """Retrieve wallet info. The backend applies fees after checking account identity."""
        if not getattr(self.config, "steam_login_secure", ""):
            return None
        try:
            payload = self._query_action(
                "/market/actions", "QueryUserBillingInfo", fast_mode=True
            )
            wallet_info = (
                payload.get("wallet_info") if isinstance(payload, dict) else None
            )
            if isinstance(wallet_info, dict) and wallet_info:
                self.last_session_auth_failed = False
                return wallet_info
        except Exception as exc:
            msg = str(exc)
            if parse_steam_jwt_expiry(self.config.steam_login_secure) is not None and any(
                tok in msg
                for tok in ("HTTP 401", "HTTP 403", "eResult=15", "eResult=21", "eResult=24")
            ):
                self.last_session_auth_failed = True
        return None

    FX_USD_TO_CNY_MIN = 6.2
    FX_USD_TO_CNY_MAX = 7.8
    FX_LOCK_MIN_SAMPLES = 3

    def reset_usd_to_cny_rate(self) -> None:
        self._usd_to_cny_rate = 0.0
        self._usd_to_cny_samples = []

    @staticmethod
    def _recent_usd_ref_price(pts: List[PricePoint]) -> float:
        """Compute recent 24h volume-weighted average USD price to resist single-print spikes."""
        valid = [
            p for p in pts
            if math.isfinite(float(p.price_cny)) and float(p.price_cny) > 0.0
        ]
        if not valid:
            return 0.0
        end_ts = valid[-1].timestamp
        cutoff = end_ts - dt.timedelta(hours=24)
        win = [p for p in valid if p.timestamp >= cutoff]
        if len(win) < 2:
            win = valid[-24:]
        vol = sum(max(0, int(p.volume or 0)) for p in win)
        if vol > 0:
            return (
                sum(float(p.price_cny) * max(0, int(p.volume or 0)) for p in win)
                / vol
            )
        return sum(float(p.price_cny) for p in win) / len(win)

    def _resolve_usd_to_cny_rate(
        self,
        market_hash_name: str,
        usd_ref_price: float,
        app_id: Optional[int] = None,
    ) -> float:
        """Infer live USD->CNY FX rate via median_price / 24h-USD-VWAP and multi-sample median."""
        if (
            self.FX_USD_TO_CNY_MIN <= self._usd_to_cny_rate <= self.FX_USD_TO_CNY_MAX
            and (
                not self._usd_to_cny_samples
                or len(self._usd_to_cny_samples) >= self.FX_LOCK_MIN_SAMPLES
            )
        ):
            return self._usd_to_cny_rate
        if not (math.isfinite(float(usd_ref_price)) and float(usd_ref_price) > 0.0):
            return round(float(median(self._usd_to_cny_samples)), 4) if self._usd_to_cny_samples else 0.0
        try:
            try:
                cny_price = float(
                    self.fetch_price_overview(
                        market_hash_name,
                        fast_mode=True,
                        app_id=app_id,
                        prefer_median=True,
                    )
                    or 0.0
                )
            except TypeError:
                cny_price = float(
                    self.fetch_price_overview(
                        market_hash_name, fast_mode=True, app_id=app_id
                    )
                    or 0.0
                )
        except Exception:
            if self._usd_to_cny_samples:
                return round(float(median(self._usd_to_cny_samples)), 4)
            return 0.0
        if not (math.isfinite(cny_price) and cny_price > 0.0):
            return round(float(median(self._usd_to_cny_samples)), 4) if self._usd_to_cny_samples else 0.0
        rate = cny_price / float(usd_ref_price)
        if self.FX_USD_TO_CNY_MIN <= rate <= self.FX_USD_TO_CNY_MAX:
            self._usd_to_cny_samples.append(round(rate, 4))
            med_rate = round(float(median(self._usd_to_cny_samples)), 4)
            if len(self._usd_to_cny_samples) >= self.FX_LOCK_MIN_SAMPLES:
                self._usd_to_cny_rate = med_rate
            return med_rate
        return round(float(median(self._usd_to_cny_samples)), 4) if self._usd_to_cny_samples else 0.0

    @staticmethod
    def _parse_compact_order_rows(flat: List[Any]) -> List[Tuple[float, int]]:
        """Parse Steam's [price_cents, qty, price_cents, qty, ...] compact arrays."""
        rows: List[Tuple[float, int]] = []
        for i in range(0, max(0, len(flat) - 1), 2):
            try:
                price = float(flat[i]) / 100.0
                qty = int(flat[i + 1])
            except (TypeError, ValueError):
                continue
            if price > 0 and qty > 0:
                rows.append((round(price, 2), qty))
        return rows

    @staticmethod
    def _best_bid(book: Dict[str, Any]) -> Tuple[float, int]:
        """Read one buy level; the summary price alone proves no quantity."""
        def positive_integer(raw: Any) -> int:
            # Exact cents and quantities only. Never truncate fractional input
            # or treat JSON true as a one-unit order.
            digits = str(raw).strip()
            if not re.fullmatch(r"[0-9]{1,15}", digits):
                return 0
            return int(digits)

        summary = positive_integer(book.get("amtMaxBuyOrder"))
        rows = book.get("rgCompactBuyOrders")
        if not isinstance(rows, list) or len(rows) < 2:
            return summary / 100, 0
        price, quantity = positive_integer(rows[0]), positive_integer(rows[1])
        if not price or (summary and summary != price):
            return summary / 100, 0
        return price / 100, quantity

    def fetch_orderbook(
        self, market_hash_name: str, fast_mode: bool = False, app_id: Optional[int] = None
    ) -> Tuple[List[OrderTier], float]:
        """Fetch sell/buy ladders from the new Steam market orderbook API.

        v1.7: when this heavy channel is unreachable (common behind certain
        accelerators) the breaker trips for `orderbook_breaker_cooldown_sec`,
        and every following item fails over to `fetch_price_overview`
        instantly instead of paying a 20s timeout each time.
        """
        if not self._orderbook_channel_open():
            raise RuntimeError("订单簿通道已熔断（本会话快速降级为最低挂单价）")
        target_app_id = int(app_id or self.config.app_id)
        try:
            payload = self._query_action(
                "/market/orderbook",
                "Load",
                target_app_id,
                market_hash_name,
                fast_mode=fast_mode,
            )
        except Exception:
            self._trip_orderbook_breaker()
            raise
        raw_ok = payload.get("success")
        ok_flag = raw_ok is True or raw_ok == 1 or str(raw_ok).strip().lower() in ("true", "1")
        if not ok_flag:
            self._trip_orderbook_breaker()
            raise RuntimeError(f"订单簿查询失败: {market_hash_name}")
        self._query_action_available = True
        self._orderbook_breaker_until = 0.0
        book = payload.get("data") or {}
        if not isinstance(book, dict) or not (
            book.get("rgCompactSellOrders")
            or book.get("amtMinSellOrder")
            or book.get("rgCompactBuyOrders")
        ):
            self._trip_orderbook_breaker()
            raise RuntimeError(f"订单簿返回结构异常: {market_hash_name}")

        for source in (book, payload):
            for key in ("eCurrency", "currency"):
                if key not in source:
                    continue
                raw_cur = source[key]
                if (
                    not isinstance(raw_cur, bool)
                    and isinstance(raw_cur, (int, str))
                    and str(raw_cur).strip() == "23"
                    and int(self.config.currency) == 23
                ):
                    continue
                if str(raw_cur).strip() == "1":
                    self.last_session_auth_failed = True
                self._trip_orderbook_breaker()
                raise RuntimeError(
                    f"订单簿返回非人民币币种 ({key}={raw_cur!r})，已降级为人民币最低挂单价"
                )

        tiers: List[OrderTier] = []
        cumulative = 0
        for price, qty in self._parse_compact_order_rows(
            book.get("rgCompactSellOrders") or []
        ):
            cumulative += qty
            tiers.append(
                OrderTier(
                    price_cny=price,
                    tier_volume=qty,
                    cumulative_volume=cumulative,
                )
            )

        bid1, bid1_volume = self._best_bid(book)

        # Extremely thin books can omit the compact ladder; keep a real ask1
        # from amtMinSellOrder instead of falling back to a hard-coded price.
        if not tiers:
            try:
                amt_min_sell = book.get("amtMinSellOrder")
                if amt_min_sell is not None and float(amt_min_sell) > 0:
                    tiers = [
                        OrderTier(
                            price_cny=round(float(amt_min_sell) / 100.0, 2),
                            tier_volume=1,
                            cumulative_volume=1,
                        )
                    ]
            except (TypeError, ValueError):
                tiers = []
        if not tiers:
            raise RuntimeError(f"订单簿为空: {market_hash_name}")
        return OrderBookTiers(tiers, bid1, bid1_volume), bid1

    def _priceoverview_channel_open(self) -> bool:
        return time.time() >= self._priceoverview_breaker_until

    def _trip_priceoverview_breaker(self) -> None:
        self._priceoverview_breaker_until = time.time() + float(
            self.config.orderbook_breaker_cooldown_sec
        )

    def fetch_price_overview(
        self,
        market_hash_name: str,
        fast_mode: bool = False,
        app_id: Optional[int] = None,
        *,
        prefer_median: bool = False,
        allow_median_fallback: bool = False,
    ) -> float:
        """Lightweight real ask1 (or median_price) fallback from Steam."""
        if not self._priceoverview_channel_open():
            raise RuntimeError("价格概览通道处于 429 限流保护期")
        target_app_id = int(app_id or self.config.app_id)
        qs = urllib.parse.urlencode(
            {
                "appid": target_app_id,
                "currency": self.config.currency,
                "market_hash_name": market_hash_name,
            }
        )
        kwargs: Dict[str, Any] = {}
        if fast_mode:
            kwargs.update(
                {
                    "max_retries_override": max(1, int(self.config.read_max_retries)),
                    "backoff_429_override": 5.0,
                    "timeout_override": float(self.config.read_timeout_sec),
                }
            )
        try:
            data = self.request_json(
                f"https://steamcommunity.com/market/priceoverview/?{qs}", **kwargs
            )
        except Exception as exc:
            if self._is_429_error(exc):
                self._trip_priceoverview_breaker()
            raise
        if not data.get("success"):
            raise RuntimeError(f"价格概览查询失败: {market_hash_name}")
        if prefer_median:
            raw_orig = str(data.get("median_price") or data.get("lowest_price") or "").strip()
        else:
            raw_orig = str(data.get("lowest_price") or "").strip()
            if not raw_orig and allow_median_fallback:
                raw_orig = str(data.get("median_price") or "").strip()
            if not raw_orig:
                raise RuntimeError(f"价格概览无有效最低价: {market_hash_name}")
        if not raw_orig:
            raise RuntimeError(f"价格概览无有效价格: {market_hash_name}")
        if int(getattr(self.config, "currency", 23) or 23) == 23:
            has_cny_symbol = ("¥" in raw_orig) or ("￥" in raw_orig)
            has_foreign = bool(_FOREIGN_CURRENCY_RE.search(raw_orig))
            if not has_cny_symbol or has_foreign:
                raise RuntimeError(
                    f"价格概览返回非 CNY 币种 ({raw_orig!r})，已拒绝以防错价: {market_hash_name}"
                )
        raw = raw_orig.replace("¥", "").replace("￥", "").replace(" ", "").strip()
        if "," in raw and "." in raw:
            raw = raw.replace(",", "")  # 1,234.56 -> 1234.56
        elif "," in raw:
            raw = raw.replace(",", ".")  # 0,95 -> 0.95
        match = re.search(r"\d+(?:\.\d+)?", raw)
        if not match:
            raise RuntimeError(f"价格概览无有效价格: {market_hash_name}")
        price = float(match.group(0).replace(",", "."))
        if not math.isfinite(price) or price <= 0:
            raise RuntimeError(f"价格概览价格无效: {market_hash_name}")
        return price

    def fetch_histogram(self, item_nameid: int) -> Tuple[List[OrderTier], float]:
        qs = urllib.parse.urlencode(
            {
                "country": self.config.country,
                "language": self.config.language,
                "currency": self.config.currency,
                "item_nameid": item_nameid,
                "two_factor": 0,
            }
        )
        url = f"https://steamcommunity.com/market/itemordershistogram?{qs}"
        data = self.request_json(url)
        tiers: List[OrderTier] = []
        prev = 0
        for row in data.get("sell_order_graph", []):
            p = float(row[0])
            c = int(row[1])
            tiers.append(OrderTier(price_cny=p, tier_volume=max(0, c - prev), cumulative_volume=c))
            prev = c
        bg = data.get("buy_order_graph", [])
        bid1 = float(bg[0][0]) if bg else 0.0
        return tiers, bid1

    def reset_history_channel_state(self) -> None:
        self._history_available = None
        self._history_breaker_until = 0.0
        self._legacy_history_breaker_until = 0.0

    def _legacy_history_channel_open(self) -> bool:
        return time.time() >= self._legacy_history_breaker_until

    def _trip_legacy_history_breaker(self) -> None:
        self._legacy_history_breaker_until = time.time() + float(
            self.config.history_breaker_cooldown_sec
        )

    def _history_channel_open(self) -> bool:
        if self._history_available is False:
            return time.time() >= self._history_breaker_until
        return True

    def _trip_history_breaker(self) -> None:
        self._history_available = False
        self._history_breaker_until = time.time() + float(
            self.config.history_breaker_cooldown_sec
        )

    def fetch_history(
        self, market_hash_name: str, fast_mode: bool = False, app_id: Optional[int] = None
    ) -> List[PricePoint]:
        """Fetch daily/hourly median price history.

        Steam's new market uses `QueryPriceHistory` with `{time, price_median,
        purchases}` objects; the old `/market/pricehistory/` endpoint still
        returns `[date, price, volume]` rows, so both shapes are supported.

        v1.8: the new action gets its own session breaker.  If the first item
        proves it unreachable, the remaining items jump straight to the legacy
        endpoint instead of each paying a 5.5s timeout first.
        """
        target_app_id = int(app_id or self.config.app_id)
        pts: List[PricePoint] = []
        if self._history_channel_open():
            try:
                payload = self._query_action(
                    "/market/actions",
                    "QueryPriceHistory",
                    target_app_id,
                    market_hash_name,
                    fast_mode=fast_mode,
                )
                if isinstance(payload, dict) and payload.get("success") is False:
                    self._trip_history_breaker()
                rows = payload.get("prices") if isinstance(payload, dict) else None
                if rows == [] and payload.get("success") in (True, 1):
                    return PriceHistory([], "no_trades")
                for row in rows or []:
                    try:
                        if isinstance(row, dict):
                            # v2.6: Steam epoch seconds are UTC.  Keep BOTH
                            # endpoints on UTC-naive so pricing's Beijing
                            # evening-peak window `(hour + 8) % 24` is correct.
                            ts = dt.datetime.fromtimestamp(
                                int(row["time"]), tz=dt.timezone.utc
                            ).replace(tzinfo=None)
                            price = float(row.get("price_median", row.get("price", 0)))
                            volume = int(row.get("purchases", row.get("volume", 0)))
                        else:
                            raw_d = str(row[0]).split(":")[0].strip()
                            ts = dt.datetime.strptime(raw_d, "%b %d %Y %H")
                            price = float(row[1])
                            volume = int(row[2])
                        if price > 0:
                            pts.append(
                                PricePoint(
                                    timestamp=ts,
                                    price_cny=price,
                                    volume=max(0, volume),
                                )
                            )
                    except Exception:
                        continue
                if pts:
                    raw_hcur = (
                        payload.get("ecurrency", payload.get("eCurrency"))
                        if isinstance(payload, dict)
                        else None
                    )
                    if raw_hcur is not None:
                        try:
                            h_cur = int(raw_hcur)
                        except (TypeError, ValueError):
                            h_cur = 0
                        if h_cur > 0 and h_cur != int(self.config.currency):
                            if h_cur == 1 and int(self.config.currency) == 23:
                                self.last_session_auth_failed = True
                                fx = self._resolve_usd_to_cny_rate(
                                    market_hash_name,
                                    self._recent_usd_ref_price(pts),
                                    app_id=target_app_id,
                                )
                                if fx > 0:
                                    for pt in pts:
                                        pt.price_cny = round(pt.price_cny * fx, 2)
                                else:
                                    pts = []
                            else:
                                pts = []
                    if pts:
                        self._history_available = True
                        self._history_breaker_until = 0.0
                        # New API can return several years of sparse points; 1200
                        # covers well beyond the 30-day window used by the engine.
                        return pts[-1200:]
                if rows is None:
                    # Reachable but unusable payload -> don't retry it per item.
                    self._trip_history_breaker()
            except Exception as exc:
                self._trip_history_breaker()
                if self._is_429_error(exc):
                    self._trip_legacy_history_breaker()
                    return []
                pts = []

        # Legacy endpoint fallback (kept for regions/accounts where the new
        # query-action API is not rolled out yet).
        if not self._legacy_history_channel_open():
            return []
        qs = urllib.parse.urlencode(
            {"appid": target_app_id, "market_hash_name": market_hash_name}
        )
        url = f"https://steamcommunity.com/market/pricehistory/?{qs}"
        legacy_kwargs: Dict[str, Any] = {}
        if fast_mode:
            legacy_kwargs.update(
                {
                    "max_retries_override": max(1, int(self.config.read_max_retries)),
                    "backoff_429_override": 5.0,
                    "timeout_override": float(self.config.read_timeout_sec),
                }
            )
        try:
            data = self.request_json(url, **legacy_kwargs)
        except Exception as exc:
            if self._is_429_error(exc):
                self._trip_legacy_history_breaker()
            raise
        if data.get("prices") == [] and data.get("success") in (True, 1):
            return PriceHistory([], "no_trades")
        # v2.6: 400 hourly prints only covered ~19 days; 1200 matches the new
        # endpoint and gives the engine a full 30-day window in memory.
        for row in (data.get("prices") or [])[-1200:]:
            try:
                raw_d = str(row[0]).split(":")[0].strip()
                ts = dt.datetime.strptime(raw_d, "%b %d %Y %H")
                pts.append(
                    PricePoint(
                        timestamp=ts,
                        price_cny=float(row[1]),
                        volume=int(row[2]),
                    )
                )
            except Exception:
                continue
        if pts and int(self.config.currency) == 23:
            prefix = str(data.get("price_prefix") or "").strip()
            if prefix and "¥" not in prefix and "￥" not in prefix:
                if "$" in prefix:
                    fx = self._resolve_usd_to_cny_rate(
                        market_hash_name,
                        self._recent_usd_ref_price(pts),
                        app_id=target_app_id,
                    )
                    if fx > 0:
                        for pt in pts:
                            pt.price_cny = round(pt.price_cny * fx, 2)
                    else:
                        pts = []
                else:
                    pts = []
        return pts

    def fetch_external_cash_price(
        self, market_hash_name: str, app_id: Optional[int] = None
    ) -> Optional[float]:
        if int(app_id or self.config.app_id) != 730:
            return None
        if self.config.steamdt_api_key:
            try:
                qs = urllib.parse.urlencode({"marketHashName": market_hash_name})
                url = f"https://open.steamdt.com/open/cs2/v1/price/single?{qs}"
                hdr = {"Authorization": f"Bearer {self.config.steamdt_api_key}"}
                resp = self.request_json(url, extra_headers=hdr, use_cookies=False)
                if resp.get("success") and isinstance(resp.get("data"), list):
                    cands = [
                        float(x.get("sellPrice", 0))
                        for x in resp["data"]
                        if x.get("platform") in ("BUFF", "YOUPIN", "C5")
                        and float(x.get("sellPrice", 0)) > 0
                    ]
                    if cands:
                        return min(cands)
            except Exception:
                pass
        if self.config.csqaq_api_token:
            try:
                qs = urllib.parse.urlencode({"market_hash_name": market_hash_name})
                url = f"https://api.csqaq.com/api/v1/info/good?{qs}"
                hdr = {"ApiToken": self.config.csqaq_api_token}
                resp = self.request_json(url, extra_headers=hdr, use_cookies=False)
                d = resp.get("data") or {}
                cands = [
                    float(d.get(k) or 0)
                    for k in ("buff_sell_price", "yyyp_sell_price")
                    if float(d.get(k) or 0) > 0
                ]
                if cands:
                    return min(cands)
            except Exception:
                pass
        return None

    def validate_session_credentials(self) -> Tuple[bool, str]:
        """Fail-fast validation before any sellitem request."""
        steam_id = str(self.config.steam_id or "").strip()
        if not re.match(r"^7656119\d{10}$", steam_id):
            return False, "SteamID 缺失或格式无效，请在账号连接向导重新登录"
        session_id = str(self.config.session_id or "").strip()
        if not re.match(r"^[0-9a-fA-F]{16,32}$", session_id):
            return False, "sessionid 缺失或格式无效，请在账号连接向导重新登录"
        secure = str(self.config.steam_login_secure or "").strip()
        decoded = urllib.parse.unquote(secure)
        if "%7C%7C" not in secure and "||" not in decoded:
            return False, "steamLoginSecure 缺失或格式无效，请在账号连接向导重新登录"
        cookie_prefix = decoded.split("||", 1)[0].strip()
        if re.match(r"^7656119\d{10}$", cookie_prefix) and cookie_prefix != steam_id:
            return False, "steamLoginSecure 所属账号与当前 SteamID 不一致，请重新登录"
        if is_steam_cookie_expired(secure):
            return False, "Steam 登录凭证 (steamLoginSecure) 已过期，请刷新会话或重新登录"
        return True, ""

    def _post_form_with_status(
        self,
        url: str,
        form_data: Dict[str, Any],
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, str]:
        """POST a form and return (http_status, text) without hiding 4xx/5xx."""
        body = urllib.parse.urlencode(form_data).encode("utf-8")
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Connection": "keep-alive",
        }
        c_parts = ["Steam_Language=schinese"]
        if self.config.session_id:
            c_parts.append(f"sessionid={self.config.session_id}")
        if self.config.steam_login_secure:
            c_parts.append(f"steamLoginSecure={self.config.steam_login_secure}")
        headers["Cookie"] = "; ".join(c_parts)
        if extra_headers:
            headers.update(extra_headers)

        opener = self._build_opener()
        self._throttle(write=True, url=url)
        req = urllib.request.Request(
            url, data=body, headers=headers, method="POST"
        )
        try:
            with opener.open(req, timeout=20) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                text = resp.read().decode("utf-8", errors="replace")
                return status, text
        except urllib.error.HTTPError as e:
            status = int(e.code)
            try:
                text = e.read().decode("utf-8", errors="replace")
            except Exception:
                text = str(e)
            # Never replay mutating POST (even on HTTP 429 / 5xx).
            return status, text
        except Exception as e:
            # Never blindly replay mutating POST /market/sellitem/ on ambiguous
            # network/timeout exceptions; surface the error for reconciliation.
            return 0, f"网络/超时异常（未重放以防重复上架）: {e}"

    def sell_item_structured(
        self,
        asset_id: str,
        seller_cents: int,
        market_hash_name: str = "",
        buyer_cny: float = 0.0,
        app_id: Optional[int] = None,
        context_id: Optional[int] = None,
    ) -> SellResult:
        """POST `/market/sellitem/` and preserve Steam's confirmation fields."""
        result = SellResult(
            asset_id=str(asset_id),
            market_hash_name=str(market_hash_name or ""),
            success=False,
            seller_cents=int(seller_cents),
            buyer_cny=float(buyer_cny or 0.0),
        )
        if self.is_write_rate_limited():
            result.rate_limited = True
            result.message = "Steam 写入限流 (HTTP 429)，请稍后重试"
            return result
        if int(seller_cents) < 1:
            result.message = "卖家实收分值不能低于 1 分 (¥0.01)"
            return result

        ok, msg = self.validate_session_credentials()
        if not ok:
            result.session_expired = True
            result.message = msg
            return result

        currency_error = self.wallet_trade_error()
        if currency_error:
            result.message = currency_error
            return result

        target_app = self.config.app_id if app_id is None else app_id
        target_context = self.config.context_id if context_id is None else context_id
        if not valid_sell_inventory(target_app, target_context):
            result.message = "游戏或库存上下文不支持上架"
            return result
        url = "https://steamcommunity.com/market/sellitem/"
        hdr = {
            "Origin": "https://steamcommunity.com",
            "Referer": (
                f"https://steamcommunity.com/profiles/{self.config.steam_id}/inventory"
            ),
            "X-Requested-With": "XMLHttpRequest",
        }
        form = {
            "sessionid": self.config.session_id,
            "appid": int(target_app),
            "contextid": int(target_context),
            "assetid": str(asset_id),
            "amount": 1,
            "price": int(seller_cents),
        }
        try:
            status, text = self._post_form_with_status(url, form, hdr)
        except Exception as exc:
            status = getattr(exc, "code", None) or getattr(exc.__cause__, "code", 0)
            text = str(exc)
        result.http_status = status
        if status == 429 or (status == 0 and write_rate_limit_message(text)):
            self._write_429_until = time.time() + 120.0
            result.rate_limited = True
            result.outcome_unknown = status != 429
            result.message = text if result.outcome_unknown else "Steam 写入限流 (HTTP 429)，已暂停 120 秒"
            return result

        if status == 0:
            result.outcome_unknown = True
            result.message = text or "上架请求超时或断连，结果未知，已锁定待核对"
            return result

        if status in (301, 302, 303, 307, 308) or status in (401, 403):
            result.session_expired = True
            result.message = "Steam 登录态已过期，请在账号连接向导重新登录"
            return result

        if status >= 500:
            result.outcome_unknown = True
            result.message = f"Steam 服务异常 (HTTP {status})，上架结果未知，已锁定待核对"
            return result

        stripped = (text or "").lstrip()
        if stripped.startswith("<"):
            result.rate_limited = write_rate_limit_message(stripped)
            if result.rate_limited:
                self._write_429_until = time.time() + 120.0
                result.outcome_unknown = 200 <= status < 300
            result.session_expired = True
            result.message = "Steam 返回登录页/HTML，登录态已过期，请重新登录"
            return result

        try:
            data = parse_json_no_duplicate_keys(text)
        except Exception:
            if write_rate_limit_message(stripped):
                result.rate_limited = True
                self._write_429_until = time.time() + 120.0
            if 200 <= status < 300:
                result.outcome_unknown = True
                result.message = (
                    f"Steam 返回 2xx 非 JSON 响应 (HTTP {status})，上架结果未知，已锁定待核对"
                )
            else:
                result.message = (
                    f"Steam 返回非 JSON 响应 (HTTP {status})，请检查登录态或加速器"
                )
            return result
        if not isinstance(data, dict):
            if write_rate_limit_message(stripped):
                result.rate_limited = True
                self._write_429_until = time.time() + 120.0
            if 200 <= status < 300:
                result.outcome_unknown = True
                result.message = (
                    f"Steam 返回 2xx 异常结构 (HTTP {status})，上架结果未知，已锁定待核对"
                )
            else:
                result.message = f"Steam 返回结构异常 (HTTP {status})"
            return result

        error_text, has_429_hint = extract_response_diagnostics(data)
        if data.get("success") not in (True, 1, "true", "1") and has_429_hint:
            self._write_429_until = time.time() + 120.0
            result.rate_limited = True
            # A text hint pauses the queue but cannot confirm rejection.

        if 200 <= status < 300:
            detail_suffix = f" ({error_text})" if error_text else ""
            if "success" not in data:
                result.outcome_unknown = True
                result.message = (
                    f"Steam 返回 2xx 缺少 success 字段 (HTTP {status})，上架结果未知，已锁定待核对{detail_suffix}"
                )
                return result
            raw_ok = data.get("success")
            if raw_ok is True or raw_ok == 1 or str(raw_ok).strip().lower() in ("true", "1"):
                is_ok = True
            elif raw_ok is False or raw_ok == 0 or str(raw_ok).strip().lower() in ("false", "0"):
                is_ok = False
            else:
                result.outcome_unknown = True
                result.message = (
                    f"Steam 返回 2xx 无法识别的 success 值 ({raw_ok!r})，上架结果未知，已锁定待核对{detail_suffix}"
                )
                return result
        else:
            is_ok = False
        result.success = is_ok
        result.requires_confirmation = bool(
            data.get("requires_confirmation")
            or data.get("needs_mobile_confirmation")
            or data.get("needs_email_confirmation")
        )
        result.needs_mobile_confirmation = bool(
            data.get("needs_mobile_confirmation")
        )
        result.needs_email_confirmation = bool(
            data.get("needs_email_confirmation")
        )
        raw_msg = str(data.get("message") or "").strip()

        if result.success:
            if result.requires_confirmation:
                result.message = "待手机 Steam App 确认"
                if raw_msg:
                    result.message += f"（{raw_msg}）"
            else:
                result.message = raw_msg or "已上架"
        else:
            result.message = raw_msg or f"上架失败 (HTTP {status})"
            lowered = result.message.lower()
            if any(k in lowered for k in ("login", "session", "登录", "会话")):
                result.session_expired = True

        return result

    def sell_item(
        self,
        asset_id: str,
        seller_cents: int,
        app_id: Optional[int] = None,
        context_id: Optional[int] = None,
    ) -> Tuple[bool, str]:
        """Backward-compatible wrapper used by the legacy Tkinter UI."""
        res = self.sell_item_structured(
            asset_id, seller_cents, app_id=app_id, context_id=context_id
        )
        return res.success, res.message

    def get_default_market_catalog(self) -> List[Dict[str, Any]]:
        """Returns the built-in curated catalog of popular CS2 market commodities."""
        return [dict(item) for item in HOT_MARKET_CATALOG]

    def search_market_items(
        self, query: str = "", count: int = 12, app_id: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """
        Searches current items on the Steam Community Market via
        GET /market/search/render/?query=...&appid=<app_id>&norender=1
        and merges/falls back to HOT_MARKET_CATALOG for CS2 (730) so both
        Chinese and English queries work reliably even when Steam search is rate-limited.
        """
        target_app_id = int(app_id or self.config.app_id)
        q = (query or "").strip()
        q_lower = q.lower()
        catalog_by_hash = (
            {str(entry["hashName"]): dict(entry) for entry in HOT_MARKET_CATALOG}
            if target_app_id == 730
            else {}
        )

        # Filter built-in catalog by Chinese or English keyword (CS2 only)
        matched_catalog: List[Dict[str, Any]] = []
        if target_app_id == 730:
            for entry in HOT_MARKET_CATALOG:
                if (
                    not q_lower
                    or q_lower in str(entry["cnName"]).lower()
                    or q_lower in str(entry["hashName"]).lower()
                    or q_lower in str(entry["itemType"]).lower()
                ):
                    matched_catalog.append(dict(entry))

        results: List[Dict[str, Any]] = []
        seen_hashes = set()

        # Query live Steam Community Market search endpoint when query is provided
        # or when online session/network is available.
        encoded_q = urllib.parse.quote(q)
        lim = max(1, min(int(count or 12), 25))
        url = (
            "https://steamcommunity.com/market/search/render/"
            f"?query={encoded_q}&start=0&count={lim}"
            f"&search_descriptions=0&sort_column=popular&sort_dir=desc"
            f"&appid={target_app_id}&norender=1"
        )
        try:
            data = self.request_json(
                url,
                headers={"Referer": f"https://steamcommunity.com/market/search?appid={target_app_id}"},
            )
        except Exception:
            data = {}
        if isinstance(data, dict) and data.get("results"):
            raw_list = data.get("results") or []
            if isinstance(raw_list, list):
                for row in raw_list:
                    if not isinstance(row, dict):
                        continue
                    hash_name = str(
                        row.get("hash_name")
                        or (row.get("asset_description") or {}).get("market_hash_name")
                        or row.get("name")
                        or ""
                    ).strip()
                    if not hash_name or hash_name in seen_hashes:
                        continue
                    ad = row.get("asset_description") or {}
                    cn_name = str(
                        row.get("name")
                        or ad.get("market_name")
                        or catalog_by_hash.get(hash_name, {}).get("cnName")
                        or hash_name
                    ).strip()
                    sell_price_cents = int(row.get("sell_price") or 0)
                    sell_price_text = str(row.get("sell_price_text") or "").strip()
                    ask_cny = (
                        round(sell_price_cents / 100.0, 2)
                        if sell_price_cents > 0
                        else (float(re.sub(r"[^0-9.]", "", sell_price_text) or 0.0) if sell_price_text else 0.0)
                    )
                    sell_listings = int(row.get("sell_listings") or 0)
                    cat_meta = catalog_by_hash.get(hash_name, {})
                    is_commodity = bool(
                        ad.get("commodity", cat_meta.get("isCommodity", True))
                    )
                    item_type = str(
                        ad.get("type")
                        or cat_meta.get("itemType")
                        or ("消耗品/箱子" if is_commodity else ("Dota 2 饰品" if target_app_id == 570 else "武器皮肤"))
                    ).strip()
                    results.append(
                        {
                            "appId": target_app_id,
                            "hashName": hash_name,
                            "cnName": cn_name,
                            "itemType": item_type,
                            "isCommodity": is_commodity,
                            "ask1Cny": round(
                                ask_cny
                                or float(cat_meta.get("defaultAskCny") or 0.0),
                                2,
                            ),
                            "sellListings": sell_listings,
                            "suggestedBuffCost": float(
                                cat_meta.get("suggestedBuffCost") or 0.0
                            ),
                            "source": "steam_live",
                        }
                    )
                    seen_hashes.add(hash_name)

        # Merge matched built-in catalog items so Chinese keyword searches or
        # offline/rate-limited environments always return rich results.
        for cat in matched_catalog:
            h = str(cat["hashName"])
            if h in seen_hashes:
                continue
            results.append(
                {
                    "appId": target_app_id,
                    "hashName": h,
                    "cnName": str(cat["cnName"]),
                    "itemType": str(cat["itemType"]),
                    "isCommodity": bool(cat.get("isCommodity", True)),
                    "ask1Cny": round(float(cat.get("defaultAskCny") or 0.0), 2),
                    "sellListings": 0,
                    "suggestedBuffCost": round(
                        float(cat.get("suggestedBuffCost") or 0.0), 2
                    ),
                    "source": "catalog",
                }
            )
            seen_hashes.add(h)

        # If a custom query didn't match catalog or live API (e.g. offline custom hashName),
        # synthesize a direct inspectable entry so the user can still inspect any item name.
        if q and not results:
            results.append(
                {
                    "appId": target_app_id,
                    "hashName": q,
                    "cnName": q,
                    "itemType": "市场检索饰品",
                    "isCommodity": True,
                    "ask1Cny": 0.0,
                    "sellListings": 0,
                    "suggestedBuffCost": 0.0,
                    "source": "custom",
                }
            )

        return results[:lim]

