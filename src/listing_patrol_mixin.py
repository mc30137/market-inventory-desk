#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Optional add-on for steam_autolister_gui: active-listing patrol & auto-cancel.

Purpose
-------
T+14 strategy keeps items on the market for days. Two things can go wrong:

1. **Flash pump after you listed** — the circuit breaker would have held the
   item back, but you already pushed it out cheap. You want it pulled *now*.
2. **Stale listing** — 7 days without a fill means your percentile is wrong and
   the price must be re-based and re-listed.

This mixin adds read/cancel market endpoints so a background patrol can do that
automatically. It is a *mixin*: keep ``SteamClient``'s transport (``_throttle``,
``request_text``, ``request_json``, proxies, cookies) and only add endpoints.

Usage
-----
    from src.listing_patrol_mixin import ListingPatrolMixin, patrol_decision

    class PatrolSteamClient(ListingPatrolMixin, SteamClient):
        pass

    client = PatrolSteamClient(config)
    for listing in client.fetch_my_active_listings():
        cancel, reason = patrol_decision(listing.listed_at, is_pump=True)
        if cancel:
            client.cancel_market_listing(listing.listing_id)

Notes
-----
* ``POST /market/removelisting/<id>`` needs ``sessionid`` in the form plus
  ``Origin``/``Referer`` headers; response body is empty on success.
* Prices returned by ``mylistings`` are **buyer-pays** cents (fees included),
  i.e. the complement of the ``price`` field sent to ``sellitem``.
"""

from __future__ import annotations

import datetime as dt
import json
import urllib.parse
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

STEAM_COMMUNITY = "https://steamcommunity.com"


@dataclass
class ActiveListing:
    listing_id: str
    asset_id: str
    market_hash_name: str
    buyer_pays_cny: float
    listed_at: Optional[dt.datetime] = None
    market_name_cn: str = ""
    seller_receives_cny: float = 0.0
    status: str = "listed"  # "listed" | "pending_confirmation" | "on_hold"
    item_type: str = ""
    is_commodity: bool = True
    market_low_cny: float = 0.0
    app_id: int = 730

    @property
    def age_days(self) -> float:
        if not self.listed_at:
            return 0.0
        return (dt.datetime.utcnow() - self.listed_at).total_seconds() / 86400.0

    def to_cache_dict(self) -> Dict[str, Any]:
        """v2.5 (Scheme C): serializable snapshot for inventory_cache.json."""
        return {
            "listing_id": str(self.listing_id or ""),
            "asset_id": str(self.asset_id or ""),
            "market_hash_name": str(self.market_hash_name or ""),
            "buyer_pays_cny": round(float(self.buyer_pays_cny or 0.0), 2),
            "listed_at_ts": int(self.listed_at.timestamp()) if self.listed_at else 0,
            "market_name_cn": str(self.market_name_cn or ""),
            "seller_receives_cny": round(float(self.seller_receives_cny or 0.0), 2),
            "status": str(self.status or "listed"),
            "item_type": str(self.item_type or ""),
            "is_commodity": bool(self.is_commodity),
            "market_low_cny": round(float(self.market_low_cny or 0.0), 2),
            "app_id": int(self.app_id or 730),
        }

    @classmethod
    def from_cache_dict(cls, data: Dict[str, Any]) -> "ActiveListing":
        ts = int(data.get("listed_at_ts") or 0)
        listed_dt = dt.datetime.utcfromtimestamp(ts) if ts > 0 else None
        return cls(
            listing_id=str(data.get("listing_id") or ""),
            asset_id=str(data.get("asset_id") or ""),
            market_hash_name=str(data.get("market_hash_name") or ""),
            buyer_pays_cny=float(data.get("buyer_pays_cny") or 0.0),
            listed_at=listed_dt,
            market_name_cn=str(data.get("market_name_cn") or ""),
            seller_receives_cny=float(data.get("seller_receives_cny") or 0.0),
            status=str(data.get("status") or "listed"),
            item_type=str(data.get("item_type") or ""),
            is_commodity=bool(data.get("is_commodity", True)),
            market_low_cny=float(data.get("market_low_cny") or 0.0),
            app_id=int(data.get("app_id") or 730),
        )


def patrol_decision(
    listed_at: Optional[dt.datetime],
    is_pump: bool = False,
    relist_after_days: float = 7.0,
    now: Optional[dt.datetime] = None,
    deadline_dt: Optional[dt.datetime] = None,
    listed_buyer_cny: float = 0.0,
    current_ask1_cny: float = 0.0,
    daily_volume_7d: float = 0.0,
    urgent_hours: float = 36.0,
) -> Tuple[bool, str]:
    """Decide whether an active listing should be cancelled and re-priced.

    Supports:
    1. Flash-pump protection (`is_pump=True`).
    2. Target Sell-By Deadline proximity (`deadline_dt` vs `now`): proactively
       cancels listings that risk not selling before the user's promotion deadline.
    3. Stale listing age (`age >= relist_after_days`).
    Returns ``(should_cancel, human_reason)``. Pure function, no I/O.
    """
    if is_pump:
        return True, "🚨 防卖飞：挂单后出现放量暴涨，立即撤单重挂高位"

    def _norm_dt(val: Optional[dt.datetime]) -> Optional[dt.datetime]:
        if val is None:
            return None
        if val.tzinfo is not None:
            return val.astimezone(dt.timezone.utc).replace(tzinfo=None)
        return val

    now_ref = _norm_dt(now) or dt.datetime.utcnow()
    listed_at = _norm_dt(listed_at)
    deadline_dt = _norm_dt(deadline_dt)
    if deadline_dt is not None:
        hours_left = (deadline_dt - now_ref).total_seconds() / 3600.0
        if (
            0.0 < hours_left <= 12.0
            and current_ask1_cny > 0
            and listed_buyer_cny > 0
            and listed_buyer_cny > current_ask1_cny
        ):
            return (
                True,
                f"⏰ 临期必出改价：距促销截止仅剩 {max(0.0, hours_left):.1f} 小时仍未成交，主动撤单并降价抢跑",
            )
        if (
            hours_left <= float(urgent_hours)
            and current_ask1_cny > 0
            and listed_buyer_cny > current_ask1_cny
        ):
            return (
                True,
                f"⏰ 临期防滞销：距截止日仅剩 {hours_left:.1f} 小时，挂单价(¥{listed_buyer_cny:.2f})高于卖一(¥{current_ask1_cny:.2f})可能卖不出去，主动撤单改价",
            )
        if (
            hours_left <= 72.0
            and current_ask1_cny > 0
            and listed_buyer_cny > round(current_ask1_cny * 1.04, 2)
        ):
            return (
                True,
                f"⏰ 临期阶梯下调：距截止日剩 {hours_left / 24.0:.1f} 天，高位阶梯单(¥{listed_buyer_cny:.2f})高于卖一超 4%，主动撤单改挂快出价",
            )

    if not listed_at:
        return False, "缺少挂单时间，无法判断是否滞销"
    age = (now_ref - listed_at).total_seconds() / 86400.0
    if age >= relist_after_days:
        return True, f"⏳ 已挂单 {age:.1f} 天未成交，按新分位数重挂"
    return False, f"在售 {age:.1f} 天，尚未到重挂窗口"


class ListingPatrolMixin:
    """Mixin for fetching active market listings and cancelling them."""

    #: how many listings to pull per page
    PATROL_PAGE_SIZE = 100

    # -- helpers ---------------------------------------------------------
    def _listing_headers(self) -> Dict[str, str]:
        return {
            "Origin": STEAM_COMMUNITY,
            "Referer": f"{STEAM_COMMUNITY}/market/",
            "X-Requested-With": "XMLHttpRequest",
        }

    def _extract_assets_lookup(self, data: Any) -> Dict[str, Dict[str, Any]]:
        """Build a flat `asset_id -> description_dict` lookup from top-level `data['assets']`."""
        lookup: Dict[str, Dict[str, Any]] = {}
        if not isinstance(data, dict):
            return lookup
        raw_assets = data.get("assets")
        if not isinstance(raw_assets, dict):
            return lookup
        for _appid, ctx_map in raw_assets.items():
            if not isinstance(ctx_map, dict):
                continue
            for _ctxid, asset_map in ctx_map.items():
                if isinstance(asset_map, dict):
                    for aid, adesc in asset_map.items():
                        if isinstance(adesc, dict):
                            lookup[str(aid)] = adesc
                elif isinstance(asset_map, list):
                    for adesc in asset_map:
                        if isinstance(adesc, dict) and adesc.get("id"):
                            lookup[str(adesc["id"])] = adesc
        return lookup

    def _iter_listing_payloads(self, data: Any) -> Iterable[Dict[str, Any]]:
        """Normalise the several shapes Steam returns for mylistings (list, dict, or HTML)."""
        rows: List[Dict[str, Any]] = []
        if isinstance(data, list):
            for r in data:
                if isinstance(r, dict) and r.get("listingid"):
                    rows.append(r)
            return rows
        if not isinstance(data, dict):
            return rows

        for key, default_status in (
            ("results", "listed"),
            ("listings", "listed"),
            ("listings_to_confirm", "pending_confirmation"),
            ("assets", "listed"),
        ):
            val = data.get(key)
            if isinstance(val, list):
                for r in val:
                    if isinstance(r, dict) and (r.get("listingid") or key == "listings_to_confirm"):
                        row_copy = dict(r)
                        row_copy.setdefault("_status", default_status)
                        if not row_copy.get("listingid"):
                            asset_obj = row_copy.get("asset") or {}
                            row_copy["listingid"] = f"confirm_{asset_obj.get('id') or len(rows)}"
                        rows.append(row_copy)
            elif isinstance(val, dict) and key in ("listings", "listings_to_confirm"):
                for lid, r in val.items():
                    if isinstance(r, dict):
                        row_copy = dict(r)
                        row_copy.setdefault("listingid", str(lid))
                        row_copy.setdefault("_status", default_status)
                        rows.append(row_copy)

        if not rows and isinstance(data.get("results_html"), str) and data["results_html"].strip():
            rows.extend(self._parse_mylistings_html(data["results_html"]))
        return rows

    @staticmethod
    def _parse_mylistings_html(html_text: str) -> List[Dict[str, Any]]:
        """Fallback parser when Steam returns `results_html` instead of `norender=1` JSON."""
        import re as _re
        rows: List[Dict[str, Any]] = []
        blocks = _re.split(r'id="mylisting_(\d+)"', html_text)
        # blocks: [prefix, lid1, content1, lid2, content2, ...]
        for idx in range(1, len(blocks) - 1, 2):
            lid = blocks[idx]
            chunk = blocks[idx + 1]
            # Extract price like ¥ 8.14
            prices = _re.findall(r"(?:¥|￥|RMB)\s*([0-9]+(?:\.[0-9]{1,2})?)", chunk)
            buyer_cny = float(prices[0]) if prices else 0.0
            seller_cny = float(prices[1]) if len(prices) > 1 else 0.0
            m_link = _re.search(r"/market/listings/(\d+)/([^\"'?#<\s]+)", chunk)
            link_appid = int(m_link.group(1)) if m_link else 730
            hash_name = urllib.parse.unquote(m_link.group(2)).strip() if m_link else ""
            m_name = _re.search(r'class="market_listing_item_name_link"[^>]*>([^<]+)<', chunk)
            cn_name = m_name.group(1).strip() if m_name else hash_name
            m_asset = _re.search(r"RemoveMarketListing\([^,]+,\s*'\d+',\s*\d+,\s*'\d+',\s*'(\d+)'\)", chunk)
            asset_id = m_asset.group(1) if m_asset else ""
            if buyer_cny > 0 or hash_name:
                row_dict: Dict[str, Any] = {
                    "listingid": lid,
                    "price": int(round(buyer_cny * 100)),
                    "_seller_cny": seller_cny,
                    "asset": {
                        "id": asset_id,
                        "appid": link_appid,
                        "market_hash_name": hash_name or cn_name,
                        "market_name": cn_name or hash_name,
                    },
                }
                rows.append(row_dict)
        return rows

    @staticmethod
    def _parse_listing_at(row: Dict[str, Any]) -> Optional[dt.datetime]:
        # Steam exposes a unix timestamp in some responses only.
        for key in ("listing_time", "time_created", "created"):
            raw = row.get(key)
            if isinstance(raw, (int, float)) and raw > 0:
                try:
                    return dt.datetime.utcfromtimestamp(float(raw))
                except (OverflowError, OSError, ValueError):
                    return None
        return None

    def _parse_query_action_listings_response(
        self, data: Any, category: str = "active"
    ) -> Tuple[Optional[List[ActiveListing]], bool]:
        """Parse Steam 2026 SSR `/market/actions?q=QueryMyListings` response.

        Returns `(None, False)` when `data` is not a QueryMyListings payload
        (e.g. legacy `/market/mylistings/render/` or mocked unit-test list/dict).
        """
        if not isinstance(data, dict):
            return None, False
        inner = (
            data.get("data")
            if isinstance(data.get("data"), dict)
            and ("rgListings" in data["data"] or "eResult" in data["data"])
            else data
        )
        if not isinstance(inner, dict) or (
            "rgListings" not in inner and "eResult" not in inner
        ):
            return None, False

        e_res = inner.get("eResult")
        if e_res is not None and int(e_res) != 1:
            if int(e_res) in (15, 21, 24):
                raise RuntimeError(
                    f"Steam 登录态已过期 (401 / eResult={e_res})，无法读取市场在售挂单"
                )
            raise RuntimeError(f"QueryMyListings 失败 (eResult={e_res})")

        cfg_obj = getattr(self, "config", None)
        cfg_app_id = getattr(cfg_obj, "app_id", None)
        if cfg_obj is not None and hasattr(cfg_obj, "get_enabled_app_ids"):
            allowed_app_ids = set(int(x) for x in cfg_obj.get_enabled_app_ids())
        elif cfg_app_id:
            allowed_app_ids = {int(cfg_app_id)}
        else:
            allowed_app_ids = set()
        out: List[ActiveListing] = []
        for entry in inner.get("rgListings") or []:
            if not isinstance(entry, dict):
                continue
            listing = entry.get("listing") or entry
            if not isinstance(listing, dict):
                continue
            desc = entry.get("description") or {}
            if not isinstance(desc, dict):
                desc = {}
            asset = listing.get("asset") or entry.get("asset") or {}
            if not isinstance(asset, dict):
                asset = {}

            raw_appid = desc.get("appid") or asset.get("appid")
            item_app_id = int(cfg_app_id or 730)
            if raw_appid:
                try:
                    item_app_id = int(raw_appid)
                except (TypeError, ValueError):
                    pass
                if allowed_app_ids and item_app_id not in allowed_app_ids:
                    continue

            lid = str(listing.get("listingid") or "").strip()
            if not lid:
                continue
            aid = str(asset.get("id") or asset.get("assetid") or "").strip()

            try:
                orig_unit = listing.get("original_price_per_unit")
                if orig_unit is not None and int(orig_unit) > 0:
                    seller_cents = int(orig_unit)
                    fee_cents = int(listing.get("steam_fee_per_unit") or 0) + int(
                        listing.get("publisher_fee_per_unit") or 0
                    )
                else:
                    seller_cents = int(listing.get("price") or 0)
                    fee_cents = int(listing.get("steam_fee") or 0) + int(
                        listing.get("publisher_fee") or 0
                    )
                buyer_cents = seller_cents + fee_cents
                if seller_cents > 0 and fee_cents == 0:
                    from src.models import SteamFeeCalculator

                    buyer_cents = SteamFeeCalculator.seller_to_buyer_cents(seller_cents)
                raw_cur = (
                    listing.get("currencyid")
                    if listing.get("currencyid") is not None
                    else listing.get("currency")
                )
                if raw_cur is not None:
                    try:
                        cur_int = int(raw_cur)
                    except (TypeError, ValueError):
                        cur_int = -1
                    # Steam may return either the bare ECurrencyCode (23) or
                    # the 2000-offset form (2023 = 2000 + CNY).  Treat both as
                    # CNY instead of silently zeroing every real listing price.
                    norm_cur = cur_int - 2000 if 2000 < cur_int < 3000 else cur_int
                    is_cny = norm_cur == 23
                else:
                    is_cny = int(getattr(self.config, "currency", 23) or 23) == 23
                if not is_cny:
                    buyer_cents = 0
                    seller_cents = 0
                buyer_cny = round(buyer_cents / 100.0, 2)
                seller_cny = round(seller_cents / 100.0, 2)
            except (TypeError, ValueError):
                is_cny = False
                buyer_cny = 0.0
                seller_cny = 0.0

            try:
                mkt_low_raw = entry.get("market_low")
                market_low_cny = (
                    round(float(mkt_low_raw) / 100.0, 2)
                    if is_cny and mkt_low_raw is not None and float(mkt_low_raw) > 0
                    else 0.0
                )
            except (TypeError, ValueError):
                market_low_cny = 0.0

            raw_status = int(listing.get("status") or 0)
            if category == "pendingconfirmation" or raw_status == 17:
                status_str = "pending_confirmation"
            elif category == "onhold":
                status_str = "on_hold"
            else:
                status_str = "listed"

            m_hash = str(
                desc.get("market_hash_name")
                or desc.get("market_name")
                or asset.get("market_hash_name")
                or ""
            ).strip()
            m_cn = str(
                desc.get("market_name") or desc.get("name") or m_hash
            ).strip()
            i_type = str(desc.get("type") or "市场在售饰品").strip()
            is_comm = bool(int(desc.get("commodity", 1) or 0) == 1)

            out.append(
                ActiveListing(
                    listing_id=lid,
                    asset_id=aid,
                    market_hash_name=m_hash,
                    buyer_pays_cny=buyer_cny,
                    listed_at=self._parse_listing_at(listing),
                    market_name_cn=m_cn,
                    seller_receives_cny=seller_cny,
                    status=status_str,
                    item_type=i_type,
                    is_commodity=is_comm,
                    market_low_cny=market_low_cny,
                    app_id=item_app_id,
                )
            )
        raw_rows = inner.get("rgListings") or []
        if raw_rows and (
            not out or all(float(getattr(x, "buyer_pays_cny", 0.0) or 0.0) <= 0 for x in out)
        ):
            # Steam returned rows but none had a usable CNY price (schema/
            # currency drift).  Never let this masquerade as a verified empty
            # market or a valid 0-price listing.
            self.last_listings_fetch_complete = False
            self.last_listings_error = (
                "QueryMyListings 返回结构或币种异常，已跳过对账"
            )
        return out, bool(inner.get("bMore"))

    def _parse_legacy_listings_page(
        self, data: Any, seen: set
    ) -> Tuple[List[ActiveListing], int, int]:
        """Parse one page of legacy `/market/mylistings/render/` or mocked payload."""
        out: List[ActiveListing] = []
        assets_lookup = self._extract_assets_lookup(data)
        rows = list(self._iter_listing_payloads(data))
        fresh = 0
        for row in rows:
            lid = str(row.get("listingid"))
            if lid in seen:
                continue
            seen.add(lid)
            asset = row.get("asset") or {}
            aid = str(asset.get("id") or asset.get("assetid") or "")
            adesc = assets_lookup.get(aid) or {}

            conv_price = row.get("converted_price")
            conv_fee = row.get("converted_fee")
            raw_price = row.get("price")
            raw_fee = row.get("fee")
            try:
                if conv_price is not None and conv_fee is not None and int(conv_fee) > 0:
                    seller_cents = int(conv_price)
                    buyer_cents = seller_cents + int(conv_fee)
                    price_cny = round(buyer_cents / 100.0, 2)
                    seller_cny = round(seller_cents / 100.0, 2)
                elif raw_price is not None and raw_fee is not None and int(raw_fee) > 0:
                    seller_cents = int(raw_price)
                    buyer_cents = seller_cents + int(raw_fee)
                    price_cny = round(buyer_cents / 100.0, 2)
                    seller_cny = round(seller_cents / 100.0, 2)
                else:
                    p_cents = int(conv_price if conv_price is not None else (raw_price or 0))
                    price_cny = round(float(p_cents) / 100.0, 2)
                    seller_cny = float(row.get("_seller_cny") or 0.0)
            except (TypeError, ValueError):
                price_cny = 0.0
                seller_cny = 0.0

            m_hash = str(
                asset.get("market_hash_name")
                or adesc.get("market_hash_name")
                or row.get("market_hash_name")
                or ""
            ).strip()
            m_cn = str(
                asset.get("market_name")
                or adesc.get("market_name")
                or adesc.get("name")
                or row.get("market_name")
                or m_hash
            ).strip()
            i_type = str(
                asset.get("type")
                or adesc.get("type")
                or "市场在售饰品"
            ).strip()
            is_comm = bool(
                int(asset.get("commodity", adesc.get("commodity", 1)) or 0) == 1
            )
            status = str(row.get("_status") or "listed")
            raw_appid = asset.get("appid") or adesc.get("appid") or row.get("appid")
            try:
                item_app_id = int(raw_appid or 730)
            except (TypeError, ValueError):
                item_app_id = 730

            out.append(
                ActiveListing(
                    listing_id=lid,
                    asset_id=aid,
                    market_hash_name=m_hash,
                    buyer_pays_cny=price_cny,
                    listed_at=self._parse_listing_at(row),
                    market_name_cn=m_cn,
                    seller_receives_cny=seller_cny,
                    status=status,
                    item_type=i_type,
                    is_commodity=is_comm,
                    app_id=item_app_id,
                )
            )
            fresh += 1
        return out, fresh, len(rows)

    def _query_my_listings_url(self, cursor: int, page_size: int, category: str) -> str:
        qp = json.dumps(
            [int(cursor), int(page_size), {"bGetAllData": True, "category": category}],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        qs = urllib.parse.urlencode({"q": "QueryMyListings", "qp": qp})
        return f"{STEAM_COMMUNITY}/market/actions?{qs}"

    # -- read ------------------------------------------------------------
    def _request_listings_json(
        self, url: str, extra_headers: Dict[str, str], fast_mode: bool = True
    ) -> Dict[str, Any]:
        """v2.5: every `/market/actions?q=QueryMyListings` call rides fast_mode.

        Default retry policy (4 attempts x 20s timeout x 32/64/90s 429 backoff)
        is what turned a single 429 into a ~297s startup stall.
        """
        cfg = getattr(self, "config", None)
        kwargs: Dict[str, Any] = {"extra_headers": extra_headers}
        if fast_mode:
            kwargs.update(
                {
                    "max_retries_override": max(
                        1, int(getattr(cfg, "read_max_retries", 1) or 1)
                    ),
                    "timeout_override": float(
                        getattr(cfg, "read_timeout_sec", 5.5) or 5.5
                    ),
                    "backoff_429_override": 6.0,
                }
            )
        try:
            return self.request_json(url, **kwargs)  # type: ignore[attr-defined]
        except TypeError:
            # Test doubles / legacy transports that only accept extra_headers.
            if fast_mode:
                return self.request_json(  # type: ignore[attr-defined]
                    url, extra_headers=extra_headers
                )
            raise

    def fetch_my_active_listings(
        self,
        start: int = 0,
        count: int = 100,
        max_pages: int = 20,
        fast_mode: bool = True,
        force_probe: bool = False,
        include_secondary_categories: bool = True,
    ) -> List[ActiveListing]:
        """Return all current on-sale listings for the logged-in account.

        Uses Steam 2026 `/market/actions?q=QueryMyListings` across
        `active`, `pendingconfirmation`, and `onhold` categories, and falls back
        to legacy `/market/mylistings/render/` for mocked or legacy payloads.

        v2.5:
        * Respects the session-level 429 breaker (`_listings_channel_open`);
        * Uses `fast_mode` (1 attempt, 5.5s timeout, 6s 429 backoff) so a 429
          never stalls startup for ~297 seconds;
        * Trips the 10-minute breaker immediately on HTTP 429 / retry exhaustion
          and does NOT fall back to the dead `/market/mylistings/render/` URL.
        """
        if hasattr(self, "_listings_channel_open") and not self._listings_channel_open(  # type: ignore[attr-defined]
            force_probe=force_probe
        ):
            rem = (
                self.listings_breaker_remaining_sec()  # type: ignore[attr-defined]
                if hasattr(self, "listings_breaker_remaining_sec")
                else 600
            )
            raise RuntimeError(
                f"Steam 挂单接口 (QueryMyListings) 处于 429 限流保护期，将在 {rem}s 后自动恢复"
            )

        out: List[ActiveListing] = []
        seen = set()
        query_headers = {
            **self._listing_headers(),
            "x-valve-request-type": "queryAction",
            "Accept": "application/json",
        }
        page_size = min(max(1, int(count or 50)), 50)
        cursor = int(start or 0)

        # First probe: Steam 2026 QueryMyListings (active)
        self.last_listings_fetch_complete = True
        self.last_listings_categories_ok = {
            "active": False,
            "pendingconfirmation": False,
            "onhold": False,
        }
        self.last_listings_error = ""
        if not include_secondary_categories:
            # Not querying pending/onhold means the result is never "complete";
            # callers must not use it to delete/cancel local ledger rows.
            self.last_listings_fetch_complete = False
        legacy_first_page: Any = None
        use_legacy = False
        try:
            first_url = self._query_my_listings_url(cursor, page_size, "active")
            first_data = self._request_listings_json(
                first_url, extra_headers=query_headers, fast_mode=fast_mode
            )
            parsed_first, b_more = self._parse_query_action_listings_response(
                first_data, "active"
            )
            if parsed_first is None:
                # Mocked or legacy payload shape: handle with legacy parser
                # without issuing extra category calls.
                legacy_first_page = first_data
                use_legacy = True
            else:
                self.last_listings_categories_ok["active"] = True
                if hasattr(self, "_listings_available"):
                    self._listings_available = True  # type: ignore[attr-defined]
                    self._listings_breaker_until = 0.0  # type: ignore[attr-defined]
                    self.last_listings_rate_limited = False  # type: ignore[attr-defined]
                    self.last_listings_error = ""  # type: ignore[attr-defined]
                for item in parsed_first:
                    if item.listing_id not in seen:
                        seen.add(item.listing_id)
                        out.append(item)
                # Paginate remaining active pages if bMore
                page = 1
                next_cursor = cursor + page_size
                while b_more and page < max_pages:
                    p_url = self._query_my_listings_url(next_cursor, 25, "active")
                    p_data = self._request_listings_json(
                        p_url, extra_headers=query_headers, fast_mode=fast_mode
                    )
                    p_items, b_more = self._parse_query_action_listings_response(
                        p_data, "active"
                    )
                    if p_items is None:
                        self.last_listings_fetch_complete = False
                        self.last_listings_categories_ok["active"] = False
                        self.last_listings_error = (
                            "QueryMyListings 分页结构异常，已跳过对账"
                        )
                        break
                    for item in p_items:
                        if item.listing_id not in seen:
                            seen.add(item.listing_id)
                            out.append(item)
                    if not p_items and not b_more:
                        break
                    next_cursor += 25
                    page += 1
                if b_more:
                    self.last_listings_fetch_complete = False

                # Fetch pendingconfirmation and onhold categories
                if include_secondary_categories:
                    secondary_abort = False
                    for cat in ("pendingconfirmation", "onhold"):
                        cat_cursor = 0
                        cat_page = 0
                        cat_more = True
                        while cat_more and cat_page < max_pages:
                            c_sz = 50 if cat_page == 0 else 25
                            c_url = self._query_my_listings_url(cat_cursor, c_sz, cat)
                            try:
                                c_data = self._request_listings_json(
                                    c_url,
                                    extra_headers=query_headers,
                                    fast_mode=fast_mode,
                                )
                                c_items, cat_more = (
                                    self._parse_query_action_listings_response(
                                        c_data, cat
                                    )
                                )
                            except Exception as cat_exc:
                                self.last_listings_fetch_complete = False
                                self.last_listings_categories_ok[cat] = False
                                self.last_listings_error = str(cat_exc)
                                cat_msg = str(cat_exc)
                                if "429" in cat_msg or "最大重试" in cat_msg:
                                    if hasattr(self, "_trip_listings_breaker"):
                                        self._trip_listings_breaker(cat_msg)  # type: ignore[attr-defined]
                                secondary_abort = True
                                break
                            if c_items is None:
                                self.last_listings_fetch_complete = False
                                self.last_listings_categories_ok[cat] = False
                                self.last_listings_error = (
                                    f"QueryMyListings {cat} 分类结构异常，已跳过对账"
                                )
                                secondary_abort = True
                                break
                            for item in c_items:
                                if item.listing_id not in seen:
                                    seen.add(item.listing_id)
                                    out.append(item)
                            if not c_items and not cat_more:
                                break
                            cat_cursor += c_sz
                            cat_page += 1
                        if secondary_abort:
                            # A 429 / parse failure on one category must stop the
                            # whole secondary pass instead of hammering the next
                            # category into the same rate limit.
                            break
                        if cat_more:
                            self.last_listings_fetch_complete = False
                        else:
                            self.last_listings_categories_ok[cat] = True
                    if secondary_abort:
                        return out
                return out
        except Exception as exc:
            msg = str(exc)
            if "401" in msg or "403" in msg or "过期" in msg:
                raise RuntimeError(
                    f"Steam 登录态已过期 ({msg})，无法读取市场在售挂单"
                ) from exc
            if (
                "429" in msg
                or "超过最大重试次数" in msg
                or "timed out" in msg.lower()
                or "网络错误" in msg
            ):
                if hasattr(self, "_trip_listings_breaker"):
                    self._trip_listings_breaker(msg)  # type: ignore[attr-defined]
                raise RuntimeError(
                    f"Steam 挂单接口暂时限流 (429/超时)，已启用 10 分钟熔断保护: {msg}"
                ) from exc
            use_legacy = True

        if use_legacy:
            # Legacy `/market/mylistings/render/` only returns active listings
            # and cannot prove pending/onhold absence, so never mark it complete.
            self.last_listings_fetch_complete = False
            self.last_listings_categories_ok.update(
                {"active": True, "pendingconfirmation": False, "onhold": False}
            )
            page = 0
            cursor = int(start or 0)
            legacy_complete = False
            while page < max_pages:
                if page == 0 and legacy_first_page is not None:
                    data = legacy_first_page
                else:
                    qs = urllib.parse.urlencode(
                        {"query": "", "start": cursor, "count": count, "norender": 1}
                    )
                    url = f"{STEAM_COMMUNITY}/market/mylistings/render/?{qs}"
                    data = self._request_listings_json(
                        url, extra_headers=self._listing_headers(), fast_mode=fast_mode
                    )
                page_items, fresh, row_count = self._parse_legacy_listings_page(
                    data, seen
                )
                out.extend(page_items)
                if row_count < count:
                    legacy_complete = True
                    break
                if fresh == 0:
                    legacy_complete = False
                    break
                cursor += row_count
                page += 1
            if not legacy_complete:
                self.last_listings_fetch_complete = False
        return out

    # -- write -----------------------------------------------------------
    def cancel_market_listing(self, listing_id: str) -> Tuple[bool, str]:
        """Remove one market listing. Returns ``(ok, message)``."""
        if not getattr(self.config, "session_id", ""):  # type: ignore[attr-defined]
            return False, "缺少 sessionid，无法撤单"
        url = f"{STEAM_COMMUNITY}/market/removelisting/{listing_id}"
        form = {"sessionid": self.config.session_id}  # type: ignore[attr-defined]
        try:
            resp_text = self.request_text(  # type: ignore[attr-defined]
                url,
                method="POST",
                form_data=form,
                extra_headers=self._listing_headers(),
            )
            stripped = str(resp_text or "").strip()
            if not stripped:
                return True, f"已撤回挂单 {listing_id}"
            if stripped.startswith("<"):
                return False, f"撤单失败 ({listing_id}): Steam 返回登录页/HTML"
            try:
                parsed = json.loads(stripped)
            except Exception:
                return False, f"撤单失败 ({listing_id}): Steam 返回非 JSON 响应"
            if parsed == []:
                return True, f"已撤回挂单 {listing_id}"
            if isinstance(parsed, dict):
                if parsed.get("error"):
                    return False, f"撤单失败 ({listing_id}): {parsed.get('error')}"
                if "success" in parsed:
                    raw_ok = parsed.get("success")
                    if not (
                        raw_ok is True
                        or raw_ok == 1
                        or str(raw_ok).strip().lower() in ("true", "1")
                    ):
                        return False, f"撤单失败 ({listing_id}): {parsed.get('message') or 'Steam 拒绝'}"
                    return True, f"已撤回挂单 {listing_id}"
                if "eResult" in parsed:
                    try:
                        if int(parsed.get("eResult") or 0) != 1:
                            return False, f"撤单失败 ({listing_id}): eResult={parsed.get('eResult')}"
                    except (TypeError, ValueError):
                        return False, f"撤单失败 ({listing_id}): eResult 异常"
                    return True, f"已撤回挂单 {listing_id}"
                if not parsed:
                    return True, f"已撤回挂单 {listing_id}"
                return False, f"撤单失败 ({listing_id}): 未识别的响应字段"
            return False, f"撤单失败 ({listing_id}): Steam 返回异常结构"
        except Exception as e:  # network / HTTP 4xx-5xx
            err_str = str(e)
            if hasattr(self, "_mutation_action") and any(
                code in err_str for code in ("404", "405", "400")
            ):
                try:
                    res = self._mutation_action(  # type: ignore[attr-defined]
                        "/market/actions", "CancelSellListing", str(listing_id)
                    )
                    if res == 1 or (
                        isinstance(res, dict) and int(res.get("eResult") or 0) == 1
                    ):
                        return True, f"已撤回挂单 {listing_id}"
                except Exception as mut_exc:
                    return False, f"撤单失败 ({listing_id}): {mut_exc}"
            return False, f"撤单失败 ({listing_id}): {e}"

    def cancel_stale_or_pumped(
        self,
        pump_hash_names: Optional[Iterable[str]] = None,
        relist_after_days: float = 7.0,
    ) -> List[Tuple[str, str, str]]:
        """Patrol once: cancel pumped or stale listings.

        Returns a list of ``(listing_id, market_hash_name, reason)`` for every
        listing that was successfully cancelled.
        """
        pump_set = set(pump_hash_names or [])
        done: List[Tuple[str, str, str]] = []
        try:
            listings = self.fetch_my_active_listings()
        except Exception as e:
            return [("", "", f"读取在售挂单失败: {e}")]
        for item in listings:
            if getattr(item, "status", "listed") != "listed":
                continue
            cancel, reason = patrol_decision(
                item.listed_at,
                is_pump=item.market_hash_name in pump_set,
                relist_after_days=relist_after_days,
            )
            if not cancel:
                continue
            ok, _msg = self.cancel_market_listing(item.listing_id)
            if ok:
                done.append((item.listing_id, item.market_hash_name, reason))
        return done
