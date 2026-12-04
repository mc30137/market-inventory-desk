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
    status: str = "listed"  # "listed" | "pending_confirmation"
    item_type: str = ""
    is_commodity: bool = True

    @property
    def age_days(self) -> float:
        if not self.listed_at:
            return 0.0
        return (dt.datetime.utcnow() - self.listed_at).total_seconds() / 86400.0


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

    now_ref = now or dt.datetime.utcnow()
    if deadline_dt is not None:
        hours_left = (deadline_dt - now_ref).total_seconds() / 3600.0
        if hours_left <= 12.0 and (
            current_ask1_cny <= 0 or listed_buyer_cny <= 0 or listed_buyer_cny >= current_ask1_cny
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
            m_link = _re.search(r"/market/listings/730/([^\"'?#<\s]+)", chunk)
            hash_name = urllib.parse.unquote(m_link.group(1)).strip() if m_link else ""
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

    # -- read ------------------------------------------------------------
    def fetch_my_active_listings(
        self, start: int = 0, count: int = 100, max_pages: int = 20
    ) -> List[ActiveListing]:
        """Return all current on-sale listings for the logged-in account.

        Paginates ``/market/mylistings/render/`` until a short page is returned.
        Supports both `norender=1` JSON (list or dict-keyed `listings` + top-level
        `assets[730][contextid][assetid]`) and `results_html` fallback.
        """
        out: List[ActiveListing] = []
        seen = set()
        page = 0
        cursor = start
        while page < max_pages:
            qs = urllib.parse.urlencode(
                {"query": "", "start": cursor, "count": count, "norender": 1}
            )
            url = f"{STEAM_COMMUNITY}/market/mylistings/render/?{qs}"
            data = self.request_json(  # type: ignore[attr-defined]
                url, extra_headers=self._listing_headers()
            )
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

                # Steam mylistings price calculation:
                # In real Steam norender=1 JSON, `converted_price` (or `price`) is seller net
                # cents and `converted_fee` (or `fee`) is Steam + CS2 fee cents, so buyer pays
                # `converted_price + converted_fee`. When `fee` is absent/0 (e.g. unit tests),
                # `price` is already the buyer-pays cents.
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
                    )
                )
                fresh += 1
            if fresh == 0 or len(rows) < count:
                break
            cursor += len(rows)
            page += 1
        return out

    # -- write -----------------------------------------------------------
    def cancel_market_listing(self, listing_id: str) -> Tuple[bool, str]:
        """Remove one market listing. Returns ``(ok, message)``."""
        if not getattr(self.config, "session_id", ""):  # type: ignore[attr-defined]
            return False, "缺少 sessionid，无法撤单"
        url = f"{STEAM_COMMUNITY}/market/removelisting/{listing_id}"
        form = {"sessionid": self.config.session_id}  # type: ignore[attr-defined]
        try:
            self.request_text(  # type: ignore[attr-defined]
                url,
                method="POST",
                form_data=form,
                extra_headers=self._listing_headers(),
            )
            return True, f"已撤回挂单 {listing_id}"
        except Exception as e:  # network / HTTP 4xx-5xx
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
