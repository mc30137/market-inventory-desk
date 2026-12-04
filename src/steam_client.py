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
import json
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from src.listing_patrol_mixin import ListingPatrolMixin
from src.models import (
    BUILTIN_ITEM_NAMEIDS,
    AppConfig,
    InventoryGroup,
    OrderTier,
    PricePoint,
    SellResult,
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


class SteamClient(ListingPatrolMixin):
    def __init__(self, config: AppConfig):
        self.config = config
        self._last_req_ts: float = 0.0
        # v1.7: session-level breaker for the heavy `/market/orderbook` channel.
        # `None` = not probed yet, `False` = fast-fallback to priceoverview.
        self._query_action_available: Optional[bool] = None
        self._orderbook_breaker_until: float = 0.0
        # v1.8: the new `QueryPriceHistory` action can be unreachable behind
        # some accelerators while the legacy `/market/pricehistory/` works.
        self._history_available: Optional[bool] = None
        self._history_breaker_until: float = 0.0
        # v1.8: adaptive read burst window (burst first, then sustained).
        self._read_req_count: int = 0
        self.last_protected_context_error: str = ""
        self.nameid_cache: Dict[str, int] = dict(BUILTIN_ITEM_NAMEIDS)
        if os.path.exists(config.cache_file):
            try:
                with open(config.cache_file, "r", encoding="utf-8") as f:
                    for k, v in json.load(f).items():
                        self.nameid_cache[str(k)] = int(v)
            except Exception:
                pass

    def _build_opener(self) -> urllib.request.OpenerDirector:
        handlers = []
        if self.config.proxy_url:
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

    @classmethod
    def _is_steam_host(cls, url: str) -> bool:
        try:
            host = (urllib.parse.urlparse(str(url)).hostname or "").lower()
        except Exception:
            return False
        return any(host == s or host.endswith("." + s) for s in cls.STEAM_HOST_SUFFIXES)

    def _throttle(self, write: bool = False, url: str = "") -> None:
        """Steam-only rate limiter with an adaptive read burst window.

        * write (`POST /market/sellitem/`)  -> configured 1.5~2.2s, never faster;
        * Steam read                        -> 0.35~0.50s for the first
          `read_burst_count` calls, then 0.65~0.95s;
        * external open-platform APIs (SteamDT / CSQAQ) -> no Steam throttle.
        """
        if not write and url and not self._is_steam_host(url):
            return
        now = time.time()
        elapsed = now - self._last_req_ts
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
            # Never exceed the user's own (potentially stricter) write spacing.
            lo = min(lo, float(self.config.delay_min_sec))
            hi = min(max(hi, lo + 0.05), float(self.config.delay_max_sec))
        delay = random.uniform(lo, hi)
        if self._last_req_ts > 0 and elapsed < delay:
            time.sleep(delay - elapsed)
        self._last_req_ts = time.time()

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
        if use_cookies:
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
        for attempt in range(1, retries + 1):
            self._throttle(url=url)
            req = urllib.request.Request(
                url, data=body, headers=headers, method=method
            )
            try:
                with opener.open(req, timeout=timeout_sec) as resp:
                    return resp.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    base_backoff = (
                        float(backoff_429_override)
                        if backoff_429_override is not None
                        else float(self.config.backoff_429_sec)
                    )
                    wait_s = min(90.0, base_backoff * attempt)
                    time.sleep(wait_s)
                    continue
                raise RuntimeError(f"HTTP {e.code} ({url})") from e
            except Exception as e:
                if attempt < retries:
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

    def reset_market_channel_state(self) -> None:
        """Forget the session-level breakers (e.g. after a proxy change)."""
        self._query_action_available = None
        self._orderbook_breaker_until = 0.0
        self._history_available = None
        self._history_breaker_until = 0.0
        self._read_req_count = 0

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
                        parsed = parsed - dt.timedelta(hours=8)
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
    def parse_cooldown_info(
        cls,
        desc: Dict[str, Any],
        ledger_latest_ts: Optional[float] = None,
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
            restriction = int(desc.get("market_tradable_restriction", 0) or 0)
        except (TypeError, ValueError):
            marketable, restriction = 0, 0
        if marketable == 1:
            return False, "", 0.0, False
        if cls.is_permanent_non_marketable(desc):
            return False, "", 0.0, False

        description_text = cls._cooldown_text(desc)

        marker_text = description_text.lower()
        has_marker = any(
            marker in marker_text
            for marker in (
                "后可交易", "后可在市场出售", "tradable after",
                "marketable after", "tradable/marketable after",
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
        self, context_id: int, strict: bool = True
    ) -> Tuple[List[Dict[str, Any]], Dict[Tuple[str, str], Dict[str, Any]]]:
        """Fetch one inventory context (2 = normal, 16 = trade protected).

        `contextid=16` is an owner-private endpoint: it needs the logged-in
        cookies plus an inventory `Referer`.  A failure there must not abort
        the whole sync, hence `strict=False`, while recording
        `self.last_protected_context_error` so cached 7-day CD items are preserved.
        """
        assets_all: List[Dict[str, Any]] = []
        desc_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
        start_assetid: Optional[str] = None
        is_secondary = int(context_id) != int(self.config.context_id)
        if is_secondary:
            self.last_protected_context_error = ""
        headers = self._inventory_referer()
        headers["X-Requested-With"] = "XMLHttpRequest"
        request_kwargs: Dict[str, Any] = {"extra_headers": headers}
        if not strict:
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
                f"{self.config.steam_id}/{self.config.app_id}/{int(context_id)}?"
                + urllib.parse.urlencode(params)
            )
            try:
                data = self.request_json(url, **request_kwargs)
            except Exception as exc:
                if strict:
                    raise
                if is_secondary:
                    self.last_protected_context_error = str(exc)
                return [], {}
            if not data or not data.get("success"):
                if strict:
                    raise RuntimeError("读取 Steam 库存失败，请检查 Cookie 或加速器状态")
                if is_secondary:
                    self.last_protected_context_error = f"success={data.get('success') if isinstance(data, dict) else 'null'}"
                return [], {}

            for d in data.get("descriptions", []):
                desc_map[(str(d.get("classid", "")), str(d.get("instanceid", "0")))] = d
            for a in data.get("assets", []):
                assets_all.append(a)

            if data.get("more_items") and data.get("last_assetid"):
                start_assetid = str(data["last_assetid"])
            else:
                break
        return assets_all, desc_map

    def fetch_inventory_groups(
        self,
        excluded_set: set,
        saved_costs: Dict[str, float],
        ledger_latest_ts_by_hash: Optional[Dict[str, float]] = None,
    ) -> List[InventoryGroup]:
        if not self.config.steam_id:
            raise ValueError("请先在【账号与接口设置】中填写 SteamID 或 Cookie")

        # 1) normal context (contextid=2)
        assets_all, desc_map = self._fetch_context_assets(
            int(self.config.context_id), strict=True
        )
        tagged: List[Tuple[Dict[str, Any], int]] = [
            (a, int(self.config.context_id)) for a in assets_all
        ]
        seen = {str(a.get("assetid")) for a in assets_all}

        # 2) trade-protected context (contextid=16) — the 7-day hold bucket
        protected_ctx = int(getattr(self.config, "trade_protected_context_id", 16) or 16)
        if protected_ctx and protected_ctx != int(self.config.context_id):
            tp_assets, tp_desc = self._fetch_context_assets(protected_ctx, strict=False)
            desc_map.update(tp_desc)
            for a in tp_assets:
                aid = str(a.get("assetid"))
                if aid in seen:
                    continue
                seen.add(aid)
                tagged.append((a, protected_ctx))

        groups: Dict[str, InventoryGroup] = {}
        ledger_latest_ts_by_hash = ledger_latest_ts_by_hash or {}
        for a, src_context in tagged:
            desc = desc_map.get(
                (str(a.get("classid", "")), str(a.get("instanceid", "0")))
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
                is_cooldown, cooldown_until, cooldown_days, cooldown_estimated = (
                    self.parse_cooldown_info(
                        desc,
                        ledger_latest_ts_by_hash.get(m_hash.lower()),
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
                    app_id=self.config.app_id,
                    context_id=self.config.context_id,
                    is_commodity=is_box_or_sticker,
                    item_type=i_type or ("同质商品" if is_box_or_sticker else "武器皮肤"),
                    excluded_self_use=default_excluded,
                    unit_buy_cost_cny=saved_costs.get(m_hash, 0.0),
                )

            group = groups[m_hash]
            asset_id = str(a["assetid"])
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

    def resolve_item_nameid(self, market_hash_name: str) -> int:
        if market_hash_name in self.nameid_cache:
            return self.nameid_cache[market_hash_name]
        enc = urllib.parse.quote(market_hash_name, safe="")
        url = f"https://steamcommunity.com/market/listings/{self.config.app_id}/{enc}"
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

    def fetch_orderbook(
        self, market_hash_name: str, fast_mode: bool = False
    ) -> Tuple[List[OrderTier], float]:
        """Fetch sell/buy ladders from the new Steam market orderbook API.

        v1.7: when this heavy channel is unreachable (common behind certain
        accelerators) the breaker trips for `orderbook_breaker_cooldown_sec`,
        and every following item fails over to `fetch_price_overview`
        instantly instead of paying a 20s timeout each time.
        """
        if not self._orderbook_channel_open():
            raise RuntimeError("订单簿通道已熔断（本会话快速降级为最低挂单价）")
        try:
            payload = self._query_action(
                "/market/orderbook",
                "Load",
                self.config.app_id,
                market_hash_name,
                fast_mode=fast_mode,
            )
        except Exception:
            self._trip_orderbook_breaker()
            raise
        if payload.get("success") is False:
            # HTTP 200 + explicit `{"success": false}` means this channel is
            # unusable in the current network; trip the breaker so the next
            # item does not repeat the whole round-trip.
            self._trip_orderbook_breaker()
            raise RuntimeError(f"订单簿查询失败: {market_hash_name}")
        if not payload.get("success", False):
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

        buy_rows = self._parse_compact_order_rows(
            book.get("rgCompactBuyOrders") or []
        )
        bid1 = buy_rows[0][0] if buy_rows else 0.0
        if bid1 <= 0:
            try:
                amt_max_buy = book.get("amtMaxBuyOrder")
                if amt_max_buy is not None and float(amt_max_buy) > 0:
                    bid1 = round(float(amt_max_buy) / 100.0, 2)
            except (TypeError, ValueError):
                bid1 = 0.0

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
        return tiers, bid1

    def fetch_price_overview(
        self, market_hash_name: str, fast_mode: bool = False
    ) -> float:
        """Lightweight real ask1 fallback (lowest listing price) from Steam."""
        qs = urllib.parse.urlencode(
            {
                "appid": self.config.app_id,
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
        data = self.request_json(
            f"https://steamcommunity.com/market/priceoverview/?{qs}", **kwargs
        )
        if not data.get("success"):
            raise RuntimeError(f"价格概览查询失败: {market_hash_name}")
        raw = str(data.get("lowest_price") or data.get("median_price") or "")
        raw = raw.replace("¥", "").replace("￥", "").replace(" ", "").strip()
        if "," in raw and "." in raw:
            raw = raw.replace(",", "")  # 1,234.56 -> 1234.56
        elif "," in raw:
            raw = raw.replace(",", ".")  # 0,95 -> 0.95
        match = re.search(r"\d+(?:\.\d+)?", raw)
        if not match:
            raise RuntimeError(f"价格概览无有效价格: {market_hash_name}")
        price = float(match.group(0).replace(",", "."))
        if price <= 0:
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
        self, market_hash_name: str, fast_mode: bool = False
    ) -> List[PricePoint]:
        """Fetch daily/hourly median price history.

        Steam's new market uses `QueryPriceHistory` with `{time, price_median,
        purchases}` objects; the old `/market/pricehistory/` endpoint still
        returns `[date, price, volume]` rows, so both shapes are supported.

        v1.8: the new action gets its own session breaker.  If the first item
        proves it unreachable, the remaining items jump straight to the legacy
        endpoint instead of each paying a 5.5s timeout first.
        """
        pts: List[PricePoint] = []
        if self._history_channel_open():
            try:
                payload = self._query_action(
                    "/market/actions",
                    "QueryPriceHistory",
                    self.config.app_id,
                    market_hash_name,
                    fast_mode=fast_mode,
                )
                if isinstance(payload, dict) and payload.get("success") is False:
                    self._trip_history_breaker()
                rows = payload.get("prices") if isinstance(payload, dict) else None
                for row in rows or []:
                    try:
                        if isinstance(row, dict):
                            ts = dt.datetime.fromtimestamp(int(row["time"]))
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
                    self._history_available = True
                    self._history_breaker_until = 0.0
                    # New API can return several years of sparse points; 1200
                    # covers well beyond the 30-day window used by the engine.
                    return pts[-1200:]
                if rows is None:
                    # Reachable but unusable payload -> don't retry it per item.
                    self._trip_history_breaker()
            except Exception:
                self._trip_history_breaker()
                pts = []

        # Legacy endpoint fallback (kept for regions/accounts where the new
        # query-action API is not rolled out yet).
        qs = urllib.parse.urlencode(
            {"appid": self.config.app_id, "market_hash_name": market_hash_name}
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
        data = self.request_json(url, **legacy_kwargs)
        for row in (data.get("prices") or [])[-400:]:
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
        return pts

    def fetch_external_cash_price(self, market_hash_name: str) -> Optional[float]:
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
        last_error = ""
        for attempt in range(1, max(1, int(self.config.max_retries)) + 1):
            self._throttle(write=True)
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
                text = e.read().decode("utf-8", errors="replace")
                if status == 429 and attempt < int(self.config.max_retries):
                    time.sleep(self.config.backoff_429_sec * attempt)
                    continue
                return status, text
            except Exception as e:  # network timeout / DNS / proxy
                last_error = str(e)
                if attempt < int(self.config.max_retries):
                    time.sleep(2.5 * attempt)
                    continue
                break
        return 0, last_error or "超过最大重试次数"

    def sell_item_structured(
        self,
        asset_id: str,
        seller_cents: int,
        market_hash_name: str = "",
        buyer_cny: float = 0.0,
    ) -> SellResult:
        """POST `/market/sellitem/` and preserve Steam's confirmation fields."""
        result = SellResult(
            asset_id=str(asset_id),
            market_hash_name=str(market_hash_name or ""),
            success=False,
            seller_cents=int(seller_cents),
            buyer_cny=float(buyer_cny or 0.0),
        )
        if int(seller_cents) < 1:
            result.message = "卖家实收分值不能低于 1 分 (¥0.01)"
            return result

        ok, msg = self.validate_session_credentials()
        if not ok:
            result.session_expired = True
            result.message = msg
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
            "appid": self.config.app_id,
            "contextid": self.config.context_id,
            "assetid": str(asset_id),
            "amount": 1,
            "price": int(seller_cents),
        }
        status, text = self._post_form_with_status(url, form, hdr)
        result.http_status = status

        if status in (301, 302, 303, 307, 308) or status in (401, 403):
            result.session_expired = True
            result.message = "Steam 登录态已过期，请在账号连接向导重新登录"
            return result

        stripped = (text or "").lstrip()
        if stripped.startswith("<"):
            result.session_expired = True
            result.message = "Steam 返回登录页/HTML，登录态已过期，请重新登录"
            return result

        try:
            data = json.loads(text)
        except Exception:
            result.message = (
                f"Steam 返回非 JSON 响应 (HTTP {status})，请检查登录态或加速器"
            )
            return result
        if not isinstance(data, dict):
            result.message = f"Steam 返回结构异常 (HTTP {status})"
            return result

        result.success = bool(data.get("success"))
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

    def sell_item(self, asset_id: str, seller_cents: int) -> Tuple[bool, str]:
        """Backward-compatible wrapper used by the legacy Tkinter UI."""
        res = self.sell_item_structured(asset_id, seller_cents)
        return res.success, res.message

    def get_default_market_catalog(self) -> List[Dict[str, Any]]:
        """Returns the built-in curated catalog of popular CS2 market commodities."""
        return [dict(item) for item in HOT_MARKET_CATALOG]

    def search_market_items(
        self, query: str = "", count: int = 12
    ) -> List[Dict[str, Any]]:
        """
        Searches current items on the Steam Community Market via
        GET /market/search/render/?query=...&appid=730&norender=1
        and merges/falls back to HOT_MARKET_CATALOG so both Chinese and English
        queries work reliably even when Steam search is rate-limited.
        """
        q = (query or "").strip()
        q_lower = q.lower()
        catalog_by_hash = {
            str(entry["hashName"]): dict(entry) for entry in HOT_MARKET_CATALOG
        }

        # Filter built-in catalog by Chinese or English keyword
        matched_catalog: List[Dict[str, Any]] = []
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
            f"&appid={self.config.app_id}&norender=1"
        )
        try:
            data = self.request_json(
                url,
                headers={"Referer": "https://steamcommunity.com/market/search?appid=730"},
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
                        or ("消耗品/箱子" if is_commodity else "武器皮肤")
                    ).strip()
                    results.append(
                        {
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

