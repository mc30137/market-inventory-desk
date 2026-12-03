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
) -> Tuple[bool, str]:
    """Decide whether an active listing should be cancelled and re-priced.

    Returns ``(should_cancel, human_reason)``. Pure function, no I/O.
    """
    if is_pump:
        return True, "🚨 防卖飞：挂单后出现放量暴涨，立即撤单重挂高位"
    if not listed_at:
        return False, "缺少挂单时间，无法判断是否滞销"
    now = now or dt.datetime.utcnow()
    age = (now - listed_at).total_seconds() / 86400.0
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

    def _iter_listing_payloads(self, data: Any) -> Iterable[Dict[str, Any]]:
        """Normalise the several shapes Steam returns for mylistings."""
        if isinstance(data, dict):
            for key in ("results", "listings", "assets"):
                if isinstance(data.get(key), list):
                    data = data[key]
                    break
        if not isinstance(data, list):
            return []
        return [row for row in data if isinstance(row, dict) and row.get("listingid")]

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
            rows = list(self._iter_listing_payloads(data))
            fresh = 0
            for row in rows:
                lid = str(row.get("listingid"))
                if lid in seen:
                    continue
                seen.add(lid)
                asset = row.get("asset") or {}
                price_cents = row.get("price") or row.get("converted_price") or 0
                try:
                    price_cny = float(price_cents) / 100.0
                except (TypeError, ValueError):
                    price_cny = 0.0
                out.append(
                    ActiveListing(
                        listing_id=lid,
                        asset_id=str(asset.get("id", "")),
                        market_hash_name=str(
                            asset.get("market_hash_name")
                            or row.get("market_hash_name")
                            or ""
                        ),
                        buyer_pays_cny=price_cny,
                        listed_at=self._parse_listing_at(row),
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
