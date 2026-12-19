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
  ``Origin``/``Referer`` headers; empty responses require reconciliation.
* Prices returned by ``mylistings`` are **buyer-pays** cents (fees included),
  i.e. the complement of the ``price`` field sent to ``sellitem``.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import urllib.error
import time
import threading
import urllib.parse
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

from src.models import (
    supported_kwargs,
    CancelResult,
    extract_response_diagnostics,
    parse_json_no_duplicate_keys,
    write_rate_limit_message,
)


def classify_cancel_failure(error: Any, *, response_body: bool = False) -> CancelResult:
    text = str(error)
    cause = getattr(error, "__cause__", None) or error
    status = getattr(cause, "code", None)
    if not response_body and isinstance(error, str) and status is None and re.fullmatch(r"HTTP (401|403|429)", text.strip()):
        status = int(text.strip()[-3:])
    if status == 429:
        return CancelResult(False, text, rate_limited=True)
    if status in (401, 403) or (isinstance(error, str) and text in ("未登录", "登录态已失效", "Not logged in")):
        return CancelResult(False, text, session_expired=True)
    rejected_texts = (
        "listing not found", "listing does not exist", "already sold", "挂单不存在", "挂单已售出",
    )
    if not response_body:
        rejected_texts = rejected_texts + ("撤单被拒绝",)
    rejected = isinstance(error, str) and text.lower().strip() in rejected_texts
    return CancelResult(False, text, outcome_unknown=not rejected,
                        rate_limited=write_rate_limit_message(text))


STEAM_COMMUNITY = "https://steamcommunity.com"


@dataclass(frozen=True)
class ListingFetchResult:
    listings: Tuple[ActiveListing, ...]
    complete: bool
    error: str
    rate_limited: bool
    categories_ok: Dict[str, bool]
    raw_row_count: int

    @classmethod
    def capture(cls, client: Any, listings: Iterable[ActiveListing],
                raw_count: Optional[int] = None) -> "ListingFetchResult":
        return cls(
            tuple(listings), bool(getattr(client, "last_listings_fetch_complete", True)),
            str(getattr(client, "last_listings_error", "") or ""),
            bool(getattr(client, "last_listings_rate_limited", False)),
            dict(getattr(client, "last_listings_categories_ok", {}) or {}),
            raw_count if raw_count is not None else int(getattr(client, "_last_query_raw_row_count", 0) or 0),
        )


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
    buyer_price_estimated: bool = False

    @property
    def age_days(self) -> float:
        if not self.listed_at:
            return 0.0
        listed_utc = (
            self.listed_at.astimezone(dt.timezone.utc).replace(tzinfo=None)
            if self.listed_at.tzinfo is not None
            else self.listed_at
        )
        return (dt.datetime.utcnow() - listed_utc).total_seconds() / 86400.0

    def to_cache_dict(self) -> Dict[str, Any]:
        """v2.5 (Scheme C): serializable snapshot for inventory_cache.json."""
        if self.listed_at is None:
            listed_at_ts = 0
        elif self.listed_at.tzinfo is not None:
            listed_at_ts = int(self.listed_at.astimezone(dt.timezone.utc).timestamp())
        else:
            # listed_at is UTC-naive (from utcfromtimestamp); bind UTC explicitly
            # so local-timezone .timestamp() never shifts by -UTC_OFFSET per restart.
            listed_at_ts = int(self.listed_at.replace(tzinfo=dt.timezone.utc).timestamp())
        return {
            "listing_id": str(self.listing_id or ""),
            "asset_id": str(self.asset_id or ""),
            "market_hash_name": str(self.market_hash_name or ""),
            "buyer_pays_cny": round(float(self.buyer_pays_cny or 0.0), 2),
            "listed_at_ts": listed_at_ts,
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
    regime: str = "",
    strategy: str = "",
    vwap_7d_cny: float = 0.0,
    t14_buyer_cny: float = 0.0,
    now_utc: Optional[dt.datetime] = None,
) -> Tuple[bool, str]:
    """Decide whether an active listing should be cancelled and re-priced.

    Clock contract:
    - `listed_at` is UTC (UTC-naive or tz-aware) and is always compared against
      `now_utc` (falling back to `now` when explicitly injected in tests, or
      `dt.datetime.utcnow()` in production).
    - `deadline_dt` is local wall-clock (from user YYYY-MM-DD) when naive, and
      is compared against local `now` (or `dt.datetime.now()`). If `deadline_dt`
      is tz-aware, both sides are normalized to UTC.
    """
    if is_pump:
        return True, "🚨 防卖飞：挂单后出现放量暴涨，立即撤单重挂高位"

    def _to_utc_naive(val: Optional[dt.datetime]) -> Optional[dt.datetime]:
        if val is None:
            return None
        if val.tzinfo is not None:
            return val.astimezone(dt.timezone.utc).replace(tzinfo=None)
        return val

    def _to_local_naive(val: Optional[dt.datetime]) -> Optional[dt.datetime]:
        if val is None:
            return None
        if val.tzinfo is not None:
            return val.astimezone().replace(tzinfo=None)
        return val

    age_now_utc = (
        _to_utc_naive(now_utc)
        if now_utc is not None
        else (_to_utc_naive(now) if now is not None else dt.datetime.utcnow())
    )
    listed_at_utc = _to_utc_naive(listed_at)

    if deadline_dt is not None:
        if deadline_dt.tzinfo is not None:
            dl_utc = _to_utc_naive(deadline_dt)
            hours_left = (dl_utc - age_now_utc).total_seconds() / 3600.0  # type: ignore[operator]
        else:
            deadline_now_local = (
                _to_local_naive(now) if now is not None else dt.datetime.now()
            )
            hours_left = (deadline_dt - deadline_now_local).total_seconds() / 3600.0  # type: ignore[operator]
        if (
            0.0 < hours_left <= 12.0
            and current_ask1_cny > 0
            and listed_buyer_cny > 0
            and listed_buyer_cny > current_ask1_cny
        ):
            return (
                True,
                f"⏰ 临期改价：距截止日仅剩 {max(0.0, hours_left):.1f} 小时仍未成交，主动撤单并复核报价",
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

    if current_ask1_cny > 0 and listed_buyer_cny > 0:
        diff_cny = listed_buyer_cny - current_ask1_cny
        age_hours = (
            max(0.0, (age_now_utc - listed_at_utc).total_seconds() / 3600.0)
            if listed_at_utc is not None
            else None
        )
        drop_vs_7d = (
            (1.0 - current_ask1_cny / vwap_7d_cny) if vwap_7d_cny > 0 else 0.0
        )
        reg = str(regime or "").upper()
        st = str(strategy or "").upper()

        if (
            reg == "BLEED"
            and diff_cny >= 0.05
            and listed_buyer_cny > round(current_ask1_cny * 1.05, 2)
            and (drop_vs_7d >= 0.07 or age_hours is None or age_hours >= 6.0)
        ):
            return (
                True,
                f"📉 阴跌防砸手里：市场进入阴跌期，挂单(¥{listed_buyer_cny:.2f})高出现卖一(¥{current_ask1_cny:.2f})超5%，主动撤单改挂快出价",
            )
        if (
            drop_vs_7d >= 0.08
            and diff_cny >= 0.05
            and listed_buyer_cny > round(current_ask1_cny * 1.10, 2)
        ):
            return (
                True,
                f"📉 大跌防砸手里：现卖一(¥{current_ask1_cny:.2f})较7日均价已跌{drop_vs_7d*100:.1f}%，挂单(¥{listed_buyer_cny:.2f})偏高超10%，主动撤单止损跟调",
            )
        if st == "T1" and diff_cny >= 0.05 and (
            listed_buyer_cny > round(current_ask1_cny * 1.12, 2)
            or (
                listed_buyer_cny > round(current_ask1_cny * 1.08, 2)
                and (age_hours is None or age_hours >= 4.0)
            )
        ):
            return (
                True,
                f"📉 T+1回落跟调：挂单(¥{listed_buyer_cny:.2f})偏离现卖一(¥{current_ask1_cny:.2f})过多，主动撤单贴近卖一快出",
            )
        if st == "T14" and diff_cny >= 0.05:
            anchor_high = max(
                round(current_ask1_cny * 1.25, 2),
                round(t14_buyer_cny * 1.12, 2) if t14_buyer_cny > 0 else 0.0,
            )
            if listed_buyer_cny > anchor_high and (age_hours is None or age_hours >= 12.0):
                return (
                    True,
                    f"📉 T+14高位脱节：挂单(¥{listed_buyer_cny:.2f})已明显脱离新波峰锚点(¥{anchor_high:.2f})，主动撤单下调防砸手里",
                )

    if not listed_at_utc:
        return False, "缺少挂单时间，无法判断是否滞销"
    age = max(0.0, (age_now_utc - listed_at_utc).total_seconds() / 86400.0)
    if age >= relist_after_days:
        return True, f"⏳ 已挂单 {age:.1f} 天未成交，按新分位数重挂"
    return False, f"在售 {age:.1f} 天，尚未到重挂窗口"


def format_listing_age_cn(
    age_hours: Optional[float], estimated: bool = False
) -> str:
    """Format active-listing age in human-friendly Chinese."""
    if age_hours is None:
        return ""
    try:
        hrs = float(age_hours)
    except (TypeError, ValueError):
        return ""
    if hrs < 0:
        return ""
    prefix = "约" if estimated else ""
    if hrs < 1.0:
        mins = max(1, int(round(hrs * 60.0)))
        return f"{prefix}{mins}分钟"
    if hrs < 24.0:
        return f"{prefix}{int(hrs)}小时"
    if hrs < 72.0:
        days_int = int(hrs // 24)
        rem_hrs = int(hrs % 24)
        return (
            f"{prefix}{days_int}天{rem_hrs}小时"
            if rem_hrs > 0
            else f"{prefix}{days_int}天"
        )
    return f"{prefix}{hrs / 24.0:.1f}天"


def compute_stale_markdown_plan(
    *,
    listed_buyer_cny: float,
    age_hours: Optional[float],
    current_ask1_cny: float,
    current_bid1_cny: float = 0.0,
    t1_buyer_cny: float = 0.0,
    daily_volume_7d: float = 0.0,
    stale_days: float = 3.0,
    unit_buy_cost_cny: float = 0.0,
    reservation_floor_cny: Optional[float] = None,
    is_pump: bool = False,
    quote_is_placeholder: bool = False,
) -> Dict[str, Any]:
    """Compute rational markdown suggestion for an overdue active market listing.

    Two-stage decay:
    - Mild stale (`stale_days <= age < max(7.0, stale_days + 3.0)`):
      converge overpriced listings to `min(t1_buyer_cny, ask1)` (or `ask1`),
      and gently step ahead (`ask1 - 0.01`, <=1% spread-bounded) if already at `ask1`.
    - Deep stale (`age >= max(7.0, stale_days + 3.0)`):
      undercut `ask1` directly to #1 (`ask1 - 0.01`), or concede up to 2.5%
      (bounded by 45% of `ask1 - bid1` spread) if already at `ask1`.
    Never undercuts `bid1` or Steam minimum, and respects `reservation_floor_cny` & pump halt.
    """
    from src.models import SteamFeeCalculator

    stale_days_eff = max(0.5, float(stale_days or 3.0))
    deep_days = max(7.0, stale_days_eff + 3.0)
    age_days = (float(age_hours) / 24.0) if (age_hours is not None and age_hours >= 0) else None

    if age_days is None or age_days < stale_days_eff:
        return {
            "is_stale": False,
            "stage": "normal",
            "should_reprice": False,
            "suggested_buyer_cny": 0.0,
            "suggested_seller_net_cny": 0.0,
            "suggested_seller_cents": 0,
            "current_seller_net_cny": 0.0,
            "net_delta_cny": 0.0,
            "current_discount_10": 0.0,
            "suggested_discount_10": 0.0,
            "blocked_by_floor": False,
            "blocked_reason": "",
            "reason": "",
        }

    stage = "deep_stale" if age_days >= deep_days else "stale"
    base_res: Dict[str, Any] = {
        "is_stale": True,
        "stage": stage,
        "should_reprice": False,
        "suggested_buyer_cny": 0.0,
        "suggested_seller_net_cny": 0.0,
        "suggested_seller_cents": 0,
        "current_seller_net_cny": 0.0,
        "net_delta_cny": 0.0,
        "current_discount_10": 0.0,
        "suggested_discount_10": 0.0,
        "blocked_by_floor": False,
        "blocked_reason": "",
        "reason": "",
    }
    if is_pump:
        base_res["blocked_reason"] = "已触发防卖飞熔断，暂停滞销降价"
        return base_res
    if quote_is_placeholder or current_ask1_cny <= 0:
        base_res["blocked_reason"] = "缺少真实市场卖一价，暂不建议降价"
        return base_res

    min_buyer = SteamFeeCalculator.min_buyer_cny()
    ask1 = round(float(current_ask1_cny), 2)
    bid1 = round(float(current_bid1_cny or 0.0), 2)
    listed = round(float(listed_buyer_cny or 0.0), 2)
    if listed <= 0:
        base_res["blocked_reason"] = "缺少当前挂单价格"
        return base_res

    if bid1 > 0 and ask1 > round(bid1 + 0.02, 2):
        floor_bid = max(min_buyer, round(bid1 + 0.01, 2))
    else:
        floor_bid = max(min_buyer, bid1)

    if stage == "stale":
        if listed > round(ask1 + 0.02, 2):
            if t1_buyer_cny > 0 and float(t1_buyer_cny) <= ask1:
                target = round(float(t1_buyer_cny), 2)
                strategy_note = f"已挂 {age_days:.1f} 天未成交且高于卖一，收拢至 T+1 快出价"
            else:
                target = ask1
                strategy_note = f"已挂 {age_days:.1f} 天未成交且高于卖一，贴近当前卖一 ¥{ask1:.2f} 抢出"
        else:
            if ask1 < 20.0:
                step = 0.01
            else:
                max_step = round(ask1 * 0.01, 2)
                spread_cap = round(max(0.0, ask1 - bid1) * 0.35, 2) if bid1 > 0 else max_step
                step = max(0.01, min(max_step, spread_cap))
            target = round(ask1 - step, 2)
            strategy_note = f"贴近卖一仍 {age_days:.1f} 天未成交，温和让步 ¥{step:.2f} 排前位"
    else:
        if listed > round(ask1 + 0.02, 2):
            target = round(ask1 - 0.01, 2)
            strategy_note = f"深度滞销 {age_days:.1f} 天，直接压卖一 ¥0.01 抢占第一顺位"
        else:
            spread = max(0.0, ask1 - bid1) if bid1 > 0 else round(ask1 * 0.04, 2)
            step = max(0.01, min(round(ask1 * 0.025, 2), round(spread * 0.45, 2)))
            target = round(ask1 - step, 2)
            strategy_note = f"深度滞销 {age_days:.1f} 天，按买卖价差适度下探 ¥{step:.2f} 加速出清"

    listed_cents = int(round(float(listed_buyer_cny) * 100))
    floor_bid_cents = int(round(floor_bid * 100))
    res_floor_cents = int(round(float(reservation_floor_cny or 0) * 100))
    target = max(floor_bid, target)
    s_cents, s_yuan, actual_buyer = SteamFeeCalculator.buyer_yuan_to_seller(target)
    actual_buyer_cents = int(round(actual_buyer * 100))
    if actual_buyer_cents < floor_bid_cents:
        # The inverse fee calculation rounds down to the last attainable price.
        s_cents += 1
        actual_buyer_cents = SteamFeeCalculator.seller_to_buyer_cents(s_cents)
        s_yuan, actual_buyer = s_cents / 100.0, actual_buyer_cents / 100.0

    if res_floor_cents > 0 and actual_buyer_cents < res_floor_cents:
        base_res["blocked_by_floor"] = True
        base_res["blocked_reason"] = (
            f"建议价 ¥{actual_buyer:.2f} 低于心理底价 ¥{float(reservation_floor_cny):.2f}，已暂停降价建议"
        )
        return base_res

    if not floor_bid_cents <= actual_buyer_cents < listed_cents:
        base_res["blocked_reason"] = "当前挂单已是合理低位，暂无需继续降价"
        return base_res

    _, cur_net, _ = SteamFeeCalculator.buyer_yuan_to_seller(listed)
    cur_disc = (
        round((float(unit_buy_cost_cny) / cur_net) * 10.0, 2)
        if (unit_buy_cost_cny > 0 and cur_net > 0)
        else 0.0
    )
    new_disc = (
        round((float(unit_buy_cost_cny) / s_yuan) * 10.0, 2)
        if (unit_buy_cost_cny > 0 and s_yuan > 0)
        else 0.0
    )
    net_delta = round(s_yuan - cur_net, 2)

    return {
        "is_stale": True,
        "stage": stage,
        "should_reprice": True,
        "suggested_buyer_cny": actual_buyer,
        "suggested_seller_net_cny": s_yuan,
        "suggested_seller_cents": s_cents,
        "current_seller_net_cny": cur_net,
        "net_delta_cny": net_delta,
        "current_discount_10": cur_disc,
        "suggested_discount_10": new_disc,
        "blocked_by_floor": False,
        "blocked_reason": "",
        "reason": strategy_note,
    }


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
            if isinstance(raw, str):
                raw = raw.strip()
                if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw):
                    continue
                raw = float(raw)
                if raw <= 1_000_000_000:
                    continue
            if type(raw) in (int, float) and raw > 0:
                try:
                    return dt.datetime.fromtimestamp(float(raw), dt.timezone.utc).replace(tzinfo=None)
                except (OverflowError, OSError, ValueError):
                    return None
        return None

    def _parse_query_action_listings_response(
        self, data: Any, category: str = "active", cursor: int = 0
    ) -> Tuple[Optional[List[ActiveListing]], bool]:
        """Parse Steam 2026 SSR `/market/actions?q=QueryMyListings` response.

        Returns `(None, False)` when `data` is not a QueryMyListings payload
        (e.g. legacy `/market/mylistings/render/` or mocked unit-test list/dict).
        """
        if not isinstance(data, dict):
            return None, False

        def _has_query_keys(obj: Any) -> bool:
            return isinstance(obj, dict) and (
                "rgItems" in obj or "rgListings" in obj or "eResult" in obj
            )

        inner = data.get("data") if _has_query_keys(data.get("data")) else data
        if not _has_query_keys(inner):
            return None, False

        e_res = inner.get("eResult")
        if e_res is not None and int(e_res) != 1:
            if int(e_res) in (15, 21, 24):
                raise RuntimeError(
                    f"Steam 登录态已过期 (401 / eResult={e_res})，无法读取市场在售挂单"
                )
            raise RuntimeError(f"QueryMyListings 失败 (eResult={e_res})")

        if "rgItems" in inner and isinstance(inner.get("rgItems"), list):
            raw_rows = inner["rgItems"]
            has_known_rows_key = True
        elif "rgListings" in inner and isinstance(inner.get("rgListings"), list):
            raw_rows = inner["rgListings"]
            has_known_rows_key = True
        else:
            raw_rows = []
            has_known_rows_key = False
        self._last_query_raw_row_count = len(raw_rows)
        self._fetch_raw_rows = getattr(self, "_fetch_raw_rows", 0) + len(raw_rows)
        self._last_query_raw_ids = []

        cfg_obj = getattr(self, "config", None)
        cfg_app_id = getattr(cfg_obj, "app_id", None)
        if cfg_obj is not None and hasattr(cfg_obj, "get_enabled_app_ids"):
            allowed_app_ids = set(int(x) for x in cfg_obj.get_enabled_app_ids())
        elif cfg_app_id:
            allowed_app_ids = {int(cfg_app_id)}
        else:
            allowed_app_ids = set()
        out: List[ActiveListing] = []
        matched_app_rows = 0
        skipped_bad_rows = 0
        now_ts = int(time.time())
        for entry in raw_rows:
            if not isinstance(entry, dict):
                skipped_bad_rows += 1
                continue
            listing = entry.get("listing") or entry
            if not isinstance(listing, dict):
                skipped_bad_rows += 1
                continue
            desc = entry.get("description") or {}
            if not isinstance(desc, dict):
                desc = {}
            asset = listing.get("asset") or entry.get("asset") or {}
            if not isinstance(asset, dict):
                asset = {}

            lid = str(listing.get("listingid") or "").strip()
            if not lid:
                skipped_bad_rows += 1
                continue
            self._last_query_raw_ids.append(lid)
            row_asset = entry.get("asset")
            if not isinstance(row_asset, dict):
                row_asset = {}
            apps = [obj[key] for obj in (desc, asset, row_asset, listing, entry)
                    for key in ("appid", "app_id") if key in obj]
            if any(type(a) not in (int, str) or str(a) not in ("730", "570") for a in apps):
                skipped_bad_rows += 1
                continue
            item_app_id = int(apps[0] if apps else cfg_app_id or 730)
            if any(int(a) != item_app_id for a in apps):
                skipped_bad_rows += 1
                continue
            currencies = [listing[k] for k in ("currencyid", "currency") if k in listing]
            is_cny = all(type(c) in (int, str) and str(c) in ("23", "2023")
                         for c in (currencies or [getattr(cfg_obj, "currency", 23)]))
            if not is_cny:
                skipped_bad_rows += 1
            if allowed_app_ids and item_app_id not in allowed_app_ids:
                continue
            matched_app_rows += 1
            aid = str(asset.get("id") or asset.get("assetid")
                      or row_asset.get("id") or row_asset.get("assetid") or "").strip()
            if not aid:
                skipped_bad_rows += 1

            try:
                orig_unit = listing.get("original_price_per_unit")
                if orig_unit is not None and int(orig_unit) > 0:
                    seller_cents = int(orig_unit)
                    fee_cents = int(listing.get("steam_fee_per_unit") or 0) + int(
                        listing.get("publisher_fee_per_unit") or 0
                    )
                    if fee_cents <= 0:
                        fee_cents = int(
                            listing.get("fee_per_unit") or listing.get("fee") or 0
                        )
                else:
                    seller_cents = int(listing.get("price") or 0)
                    fee_cents = int(listing.get("steam_fee") or 0) + int(
                        listing.get("publisher_fee") or 0
                    )
                    if fee_cents <= 0:
                        fee_cents = int(listing.get("fee") or 0)
                buyer_cents = seller_cents + fee_cents
                if seller_cents > 0 and fee_cents == 0:
                    from src.models import SteamFeeCalculator

                    buyer_cents = SteamFeeCalculator.seller_to_buyer_cents(seller_cents)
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
            try:
                hold_until = int(listing.get("time_finish_hold") or 0)
            except (TypeError, ValueError):
                hold_until = 0
            if category == "pendingconfirmation" or raw_status == 17:
                status_str = "pending_confirmation"
            elif category == "onhold" or hold_until > now_ts:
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
                    buyer_price_estimated=not (is_cny and seller_cents > 0 and fee_cents > 0),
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
        total = inner.get("cTotal")
        if total is None:
            total = inner.get("cTotalListings")
        has_c_total = total is not None
        c_total = (int(total) if type(total) in (int, str) and str(total).isdecimal()
                   else -1 if has_c_total else 0)
        if (inner.get("bMore") is None and not has_c_total) or c_total < 0 or (
            inner.get("bMore") is not None and not isinstance(inner["bMore"], bool)
        ):
            self.last_listings_fetch_complete = False
            self.last_listings_error = "QueryMyListings 分页信息缺失或无效，已跳过对账"

        if not has_known_rows_key:
            self.last_listings_fetch_complete = False
            self.last_listings_error = (
                "QueryMyListings 返回结构变更（缺少 rgItems/rgListings），已跳过对账"
            )
        elif has_c_total and int(cursor) < c_total and not raw_rows:
            self.last_listings_fetch_complete = False
            self.last_listings_error = (
                f"QueryMyListings 返回 cTotal={c_total} 但游标 {cursor} 页为空，已跳过对账"
            )
        elif bool(inner.get("bMore")) and not raw_rows:
            self.last_listings_fetch_complete = False
            self.last_listings_error = (
                f"QueryMyListings 游标 {cursor} 返回空页且 bMore=True，已跳过对账"
            )
        elif matched_app_rows > 0 and (
            not out
            or all(float(getattr(x, "buyer_pays_cny", 0.0) or 0.0) <= 0 for x in out)
        ):
            # Steam returned rows but none had a usable CNY price (schema/
            # currency drift). Never let this masquerade as a verified empty
            # market or a valid 0-price listing.
            self.last_listings_fetch_complete = False
            self.last_listings_error = (
                "QueryMyListings 返回结构或币种异常，已跳过对账"
            )

        if inner.get("bMore") is not None:
            has_more = bool(inner.get("bMore"))
        elif has_c_total:
            has_more = len(raw_rows) > 0 and (int(cursor) + len(raw_rows) < c_total)
        else:
            has_more = False

        if skipped_bad_rows > 0:
            self.last_listings_fetch_complete = False
            if not self.last_listings_error:
                self.last_listings_error = (
                    f"QueryMyListings 存在 {skipped_bad_rows} 条损坏/缺字段挂单行，已跳过对账"
                )
        # The cursor counts raw rows, including disabled games and malformed rows.
        totals = self.__dict__.setdefault("_category_totals", {})
        if not cursor:
            totals.pop(category, None)
        established_total = totals.get(category)
        if established_total is None and has_c_total and c_total >= 0:
            totals[category] = established_total = c_total
        consumed = int(cursor) + len(raw_rows)
        if established_total is not None and (
            (has_c_total and c_total != established_total)
            or consumed > established_total
            or (not has_more and consumed != established_total)
            or (has_more and consumed >= established_total)
        ):
            self.last_listings_fetch_complete = False
            if not self.last_listings_error:
                self.last_listings_error = f"QueryMyListings {category} 跨页总数矛盾，已跳过对账"
        if has_c_total and not has_more and (int(cursor) + len(raw_rows)) != c_total:
            self.last_listings_fetch_complete = False
            if not self.last_listings_error:
                self.last_listings_error = (
                    f"QueryMyListings 返回总数矛盾 (cursor={cursor}, rows={len(raw_rows)}, cTotal={c_total}, bMore=False)，已跳过对账"
                )
        return out, has_more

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
            price_estimated = False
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
                    price_estimated = True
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
                    buyer_price_estimated=price_estimated,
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

    @staticmethod
    def _listing_http_status(exc: Exception) -> int:
        if isinstance(exc, urllib.error.HTTPError):
            return exc.code
        match = re.match(r"^HTTP(?: Error)?\s+(\d{3})\b", str(exc), re.I)
        return int(match.group(1)) if match else 0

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
        kwargs = supported_kwargs(self.request_json, **kwargs)
        try:
            return self.request_json(url, **kwargs)  # type: ignore[attr-defined]
        except RuntimeError as exc:
            # One fresh connection for a transient local transport failure.
            # Only this read-only query is safe to repeat. Never retry an HTTP response.
            cause = exc.__cause__
            if not isinstance(cause, urllib.error.URLError) or not isinstance(
                cause.reason, FileNotFoundError
            ) or isinstance(cause, urllib.error.HTTPError):
                raise
            time.sleep(1.0)
            return self.request_json(url, **kwargs)  # type: ignore[attr-defined]

    def _can_use_ssr_listings_fallback(self) -> bool:
        if not callable(getattr(self, "request_text", None)):
            return False
        if hasattr(self, "_listings_ssr_channel_open"):
            return bool(self._listings_ssr_channel_open())  # type: ignore[attr-defined]
        return True

    def _request_listings_ssr_html(self, fast_mode: bool = True) -> str:
        return self._request_market_ssr_html("activelistings", fast_mode)

    def _request_market_ssr_html(self, page: str, fast_mode: bool) -> str:
        url = f"{STEAM_COMMUNITY}/market/{page}"
        extra_headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": f"{STEAM_COMMUNITY}/market/",
        }
        cfg = getattr(self, "config", None)
        kwargs: Dict[str, Any] = {"extra_headers": extra_headers}
        if fast_mode:
            kwargs.update(
                {
                    "max_retries_override": max(
                        1, int(getattr(cfg, "read_max_retries", 1) or 1)
                    ),
                    "timeout_override": max(
                        8.0, float(getattr(cfg, "read_timeout_sec", 5.5) or 5.5)
                    ),
                    "backoff_429_override": 6.0,
                }
            )
        kwargs = supported_kwargs(self.request_text, **kwargs)
        try:
            return self.request_text(url, **kwargs)  # type: ignore[attr-defined]
        except RuntimeError as exc:
            cause = exc.__cause__
            if (
                not isinstance(cause, urllib.error.URLError)
                or not isinstance(cause.reason, FileNotFoundError)
                or isinstance(cause, urllib.error.HTTPError)
            ):
                raise
            time.sleep(1.0)
            return self.request_text(url, **kwargs)  # type: ignore[attr-defined]

    def _market_ssr_queries(self, html_text: str, page: str, label: str) -> List[Any]:
        m = re.search(
            r'<script[^>]*\bid=["\']valve-ssr-data["\'][^>]*>(.*?)</script>',
            str(html_text or ""),
            re.IGNORECASE | re.DOTALL,
        )
        if not m:
            low = str(html_text or "").lower()
            if "/login" in low or "login_btn_signin" in low:
                raise RuntimeError(f"Steam 登录态已过期 (HTTP 401)，无法读取市场{label}")
            raise RuntimeError(f"Steam {label}页面 ({page}) 缺少 SSR 数据")
        try:
            ssr = json.loads(m.group(1))
        except (ValueError, TypeError) as exc:
            raise RuntimeError(f"Steam {label}页面 SSR 数据解析失败") from exc
        if not isinstance(ssr, dict):
            raise RuntimeError(f"Steam {label}页面 SSR 数据解析失败")

        route = str(ssr.get("route") or "").strip().lower()
        loader_data = ssr.get("loaderData") or []
        ld0_raw = loader_data[0] if isinstance(loader_data, list) and loader_data else {}
        if isinstance(ld0_raw, str):
            try:
                ld0 = json.loads(ld0_raw)
            except (ValueError, TypeError):
                ld0 = {}
        else:
            ld0 = ld0_raw
        ssr_steamid = str(ld0.get("steamid") or "").strip() if isinstance(ld0, dict) else ""
        if route.startswith("/login") or not ssr_steamid or ssr_steamid == "0":
            raise RuntimeError(f"Steam 登录态已过期 (HTTP 401)，无法读取市场{label}")
        cfg = getattr(self, "config", None)
        cfg_steam_id = str(getattr(cfg, "steam_id", "") or "").strip()
        if not cfg_steam_id:
            cookie = str(getattr(cfg, "steam_login_secure", "") or "").strip()
            prefix = re.match(r"([0-9]+)(?:\|\||%7C%7C)", cookie, re.IGNORECASE)
            cfg_steam_id = prefix.group(1) if prefix else ""
        if not cfg_steam_id or cfg_steam_id != ssr_steamid:
            raise RuntimeError(
                f"Steam 登录账号与当前配置不一致 (HTTP 401)，已拒绝{label}对账"
            )

        rc = ssr.get("renderContext") or {}
        qd = rc.get("queryData") if isinstance(rc, dict) else None
        if isinstance(qd, str):
            try:
                qd = json.loads(qd)
            except (ValueError, TypeError) as exc:
                raise RuntimeError(f"Steam {label}页面 SSR 数据解析失败") from exc
        queries = qd.get("queries") if isinstance(qd, dict) else None
        if not isinstance(queries, list):
            raise RuntimeError(f"Steam {label}页面 ({page}) 缺少 SSR 数据")
        return queries

    def _extract_ssr_listings_payloads(self, html_text: str) -> Dict[str, Dict[str, Any]]:
        queries = self._market_ssr_queries(html_text, "activelistings", "在售挂单")
        payloads: Dict[str, Dict[str, Any]] = {}
        for q in queries:
            if not isinstance(q, dict):
                continue
            qk = q.get("queryKey")
            if not (
                isinstance(qk, list)
                and len(qk) >= 3
                and qk[0] == "listings"
                and isinstance(qk[1], dict)
            ):
                continue
            if qk[1].get("bGetAllData") is not True:
                continue
            try:
                cursor_val = int(qk[2] or 0)
            except (TypeError, ValueError):
                continue
            if cursor_val != 0:
                continue
            cat = str(qk[1].get("category") or "").strip().lower()
            if cat not in ("active", "pendingconfirmation", "onhold"):
                continue
            st = q.get("state") or {}
            if (
                isinstance(st, dict)
                and st.get("status") == "success"
                and isinstance(st.get("data"), dict)
            ):
                payloads[cat] = st["data"]

        if "active" not in payloads:
            raise RuntimeError("Steam 挂单页面 (activelistings) 缺少在售挂单 SSR 数据")
        return payloads

    def _query_my_history_url(self, cursor: int, page_size: int) -> str:
        qp = json.dumps([int(cursor), int(page_size)], separators=(",", ":"))
        qs = urllib.parse.urlencode({"q": "QueryMyHistory", "qp": qp})
        return f"{STEAM_COMMUNITY}/market/actions?{qs}"

    def _extract_ssr_history_payload(self, html_text: str) -> Dict[str, Any]:
        for query in self._market_ssr_queries(html_text, "history", "成交历史"):
            if not isinstance(query, dict):
                continue
            key = query.get("queryKey")
            state = query.get("state")
            if (isinstance(key, list) and key and key[0] == "history"
                    and isinstance(state, dict) and state.get("status") == "success"
                    and isinstance(state.get("data"), dict)):
                return state["data"]
        raise RuntimeError("Steam 成交历史页面缺少有效的 SSR 数据")

    @staticmethod
    def _history_payload(data: Any) -> Dict[str, Any]:
        if not isinstance(data, dict):
            raise RuntimeError("Steam 成交历史格式异常")
        payload = data["data"] if isinstance(data.get("data"), dict) else data
        for result in (data.get("eResult", 1), payload.get("eResult", 1)):
            if str(result) in ("15", "21", "24"):
                raise RuntimeError("Steam 登录态已过期 (HTTP 401)，无法读取成交历史")
            if str(result) != "1":
                raise RuntimeError("Steam 成交历史请求失败，未进行核销")
        if not isinstance(payload.get("rgItems"), list):
            raise RuntimeError("Steam 成交历史响应无效，未进行核销")
        return payload

    def _parse_history_sale_events(self, data: Any, cursor: int = 0) -> Tuple[
        set, set, Dict[str, Any], Dict[str, Any], float, int, bool
    ]:
        payload = self._history_payload(data)
        rows = payload["rgItems"]
        total = int(payload.get("cTotal") or 0)
        more = bool(payload.get("bMore")) or cursor + len(rows) < total
        by_aid: Dict[str, Any] = {}
        by_lid: Dict[str, Any] = {}
        oldest = 0.0
        cfg = getattr(self, "config", None)
        allowed = ({str(a) for a in cfg.get_enabled_app_ids()}
                   if hasattr(cfg, "get_enabled_app_ids") else set())

        def identifier(value: Any) -> str:
            if type(value) not in (int, str):
                return ""
            text = str(value).strip()
            return text if text != "0" else ""

        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                ts = float(row.get("time_event") or 0)
            except (TypeError, ValueError, OverflowError):
                ts = 0.0
            if not 0 < ts < float("inf"):
                ts = 0.0
            if ts >= 1e12:
                ts /= 1000.0
            if ts > 0 and (not oldest or ts < oldest):
                oldest = ts
            if row.get("event_type") != 3:
                continue
            listing = row.get("listing")
            if not isinstance(listing, dict):
                continue
            asset = listing.get("asset") or {}
            desc = row.get("description") or {}
            purchase = row.get("purchase") or {}
            if not all(isinstance(obj, dict) for obj in (asset, desc, purchase)):
                continue
            apps = {str(obj["appid"]) for obj in (asset, desc) if obj.get("appid") is not None}
            if len(apps) > 1 or (allowed and apps - allowed):
                continue
            # Keep the original currency. Never substitute proceeds for a ledger price.
            lid = identifier(listing.get("listingid"))
            meta = {"listing_id": lid, "appid": asset.get("appid") or desc.get("appid"),
                    "time_event_sec": ts, "received_amount": purchase.get("received_amount"),
                    "received_currencyid": purchase.get("received_currencyid"),
                    "market_hash_name": str(desc.get("market_hash_name") or "")}
            for field in ("id", "unowned_id", "original_id"):
                aid = identifier(asset.get(field))
                if aid:
                    by_aid.setdefault(aid, meta)
            if lid:
                by_lid.setdefault(lid, meta)
        return set(by_aid), set(by_lid), by_aid, by_lid, oldest, total, more

    def fetch_market_sale_history(
        self, max_pages: int = 5, page_size: int = 50, min_event_ts: float = 0.0,
        fast_mode: bool = True, force_probe: bool = False,
    ) -> Dict[str, Any]:
        """Read positive sale evidence. Manual probes also respect both 429 cooldowns."""
        if max_pages < 1 or page_size < 1:
            raise ValueError("成交历史页数和每页条数必须为正数")
        meta_by_aid: Dict[str, Any] = {}
        meta_by_lid: Dict[str, Any] = {}
        scanned = 0
        pages_scanned = 0
        last_source = ""
        headers = self._listing_headers()
        headers["Referer"] = f"{STEAM_COMMUNITY}/market/history"
        for ssr in (False, True):
            if not self._sale_history_channel_open(ssr):
                continue
            if ssr and page_size == 50 and scanned > 0 and scanned % 50 == 0:
                start_page = scanned // 50
                cursor = scanned
            else:
                start_page = 0
                cursor = 0
            channel_pages = start_page
            prev_page_sig = None
            more = True
            try:
                for page_idx in range(start_page, max_pages):
                    if ssr:
                        page_path = "history" if page_idx == 0 else f"history?p={page_idx + 1}"
                        html = self._request_market_ssr_html(page_path, fast_mode)
                        data = self._extract_ssr_history_payload(html)
                    else:
                        url = self._query_my_history_url(cursor, page_size)
                        data = self._request_listings_json(url, headers, fast_mode)
                    _, _, by_aid, by_lid, oldest, _, more = (
                        self._parse_history_sale_events(data, cursor)
                    )
                    payload = data["data"] if isinstance(data.get("data"), dict) else data
                    rows = payload["rgItems"]
                    count = len(rows)
                    if not count:
                        if cursor == 0 and more:
                            raise RuntimeError("Steam 成交历史分页异常，未进行核销")
                        more = False
                        break
                    if page_idx > start_page:
                        first_row = rows[0] if isinstance(rows[0], dict) else {}
                        last_row = rows[-1] if isinstance(rows[-1], dict) else {}
                        first_lid = (
                            (first_row.get("listing") or {}).get("listingid")
                            if isinstance(first_row.get("listing"), dict)
                            else None
                        )
                        last_lid = (
                            (last_row.get("listing") or {}).get("listingid")
                            if isinstance(last_row.get("listing"), dict)
                            else None
                        )
                        page_sig = (
                            count,
                            first_row.get("time_event"),
                            first_lid,
                            last_row.get("time_event"),
                            last_lid,
                        )
                        if prev_page_sig is not None and page_sig == prev_page_sig:
                            more = True
                            break
                        prev_page_sig = page_sig
                    else:
                        first_row = rows[0] if isinstance(rows[0], dict) else {}
                        last_row = rows[-1] if isinstance(rows[-1], dict) else {}
                        first_lid = (
                            (first_row.get("listing") or {}).get("listingid")
                            if isinstance(first_row.get("listing"), dict)
                            else None
                        )
                        last_lid = (
                            (last_row.get("listing") or {}).get("listingid")
                            if isinstance(last_row.get("listing"), dict)
                            else None
                        )
                        prev_page_sig = (
                            count,
                            first_row.get("time_event"),
                            first_lid,
                            last_row.get("time_event"),
                            last_lid,
                        )
                    for aid, meta in by_aid.items():
                        meta_by_aid.setdefault(aid, meta)
                    for lid, meta in by_lid.items():
                        meta_by_lid.setdefault(lid, meta)
                    cursor += count
                    # SSR covers the first page again if a later JSON page hit 429.
                    scanned = max(scanned, cursor)
                    channel_pages += 1
                    pages_scanned = max(pages_scanned, channel_pages)
                    last_source = "history_ssr" if ssr else "query_my_history"
                    if not more or (min_event_ts and oldest and oldest <= min_event_ts):
                        break
                return {
                    "ok": True, "rate_limited": False, "partial_rate_limited": False,
                    "complete": not more,
                    "sold_asset_ids": set(meta_by_aid), "sold_listing_ids": set(meta_by_lid),
                    "meta_by_aid": meta_by_aid, "meta_by_lid": meta_by_lid,
                    "events_scanned": scanned, "pages_scanned": pages_scanned, "error": "",
                    "source": "history_ssr" if ssr else "query_my_history",
                }
            except Exception as exc:
                status = self._listing_http_status(exc)
                if status in (401, 403):
                    raise RuntimeError("Steam 登录态已过期 (HTTP 401)，无法读取成交历史") from exc
                if status == 429:
                    self._trip_sale_history_breaker(ssr)
                    if ssr and scanned > 0:
                        return {
                            "ok": True, "rate_limited": False, "partial_rate_limited": True,
                            "complete": False,
                            "sold_asset_ids": set(meta_by_aid), "sold_listing_ids": set(meta_by_lid),
                            "meta_by_aid": meta_by_aid, "meta_by_lid": meta_by_lid,
                            "events_scanned": scanned, "pages_scanned": pages_scanned, "error": "",
                            "source": last_source or "history_ssr",
                        }
                    continue
                if ssr and scanned > 0:
                    return {
                        "ok": True, "rate_limited": False, "partial_rate_limited": False,
                        "complete": False,
                        "sold_asset_ids": set(meta_by_aid), "sold_listing_ids": set(meta_by_lid),
                        "meta_by_aid": meta_by_aid, "meta_by_lid": meta_by_lid,
                        "events_scanned": scanned, "pages_scanned": pages_scanned,
                        "error": str(exc),
                        "source": last_source or "query_my_history",
                    }
                raise

        if scanned > 0:
            return {
                "ok": True, "rate_limited": False, "partial_rate_limited": True,
                "complete": False,
                "sold_asset_ids": set(meta_by_aid), "sold_listing_ids": set(meta_by_lid),
                "meta_by_aid": meta_by_aid, "meta_by_lid": meta_by_lid,
                "events_scanned": scanned, "pages_scanned": pages_scanned, "error": "",
                "source": last_source,
            }

        return {
            "ok": False, "rate_limited": True, "partial_rate_limited": False, "complete": False,
            "sold_asset_ids": set(), "sold_listing_ids": set(),
            "meta_by_aid": {}, "meta_by_lid": {}, "events_scanned": 0, "pages_scanned": 0,
            "source": "", "error": "Steam 成交历史两个通道均被限流 (HTTP 429)，请稍后再试",
        }

    def _parse_next_listing_page(self, data: Any, category: str, cursor: int):
        """Keep earlier errors without discarding valid rows from subsequent pages."""
        previous_error = self.last_listings_error
        self.last_listings_error = ""
        try:
            items, more = self._parse_query_action_listings_response(data, category, cursor)
            return items, more, bool(self.last_listings_error)
        finally:
            self.last_listings_error = previous_error or self.last_listings_error

    def _append_listing_page(self, items, seen, out, category: str) -> bool:
        """A repeated or stalled page cannot prove absence of a listing."""
        raw_ids = self._last_query_raw_ids
        ids = set(raw_ids)
        if len(ids) != len(raw_ids) or ids.intersection(seen) or (
            not ids and self._last_query_raw_row_count > 0
        ):
            self.last_listings_fetch_complete = False
            self.last_listings_categories_ok[category] = False
            if not self.last_listings_error:
                self.last_listings_error = f"QueryMyListings {category} 分页重复或游标停滞，已跳过对账"
            return False
        seen.update(ids)
        out.extend(items)
        return True

    def _fetch_my_listings_from_ssr_page(
        self,
        fast_mode: bool = True,
        existing_items: Optional[List[ActiveListing]] = None,
        existing_seen: Optional[set] = None,
        skip_categories: Optional[set] = None,
        preserve_prior_error: bool = False,
    ) -> List[ActiveListing]:
        try:
            html_text = self._request_listings_ssr_html(fast_mode=fast_mode)
        except Exception as exc:
            status = self._listing_http_status(exc)
            if status in (401, 403):
                self.last_listings_fetch_complete = False
                self.last_listings_rate_limited = False
                if not self.last_listings_error:
                    self.last_listings_error = str(exc)
                raise RuntimeError(
                    f"Steam 登录态已过期 (HTTP {status})，无法读取市场在售挂单"
                ) from exc
            if status == 429:
                if hasattr(self, "_trip_listings_ssr_breaker"):
                    self._trip_listings_ssr_breaker(str(exc))  # type: ignore[attr-defined]
                self.last_listings_fetch_complete = False
                if not self.last_listings_error:
                    self.last_listings_error = str(exc)
                raise RuntimeError(
                    "HTTP 429 (activelistings SSR)，挂单接口已暂停请求"
                ) from exc
            self.last_listings_fetch_complete = False
            self.last_listings_rate_limited = False
            if not self.last_listings_error:
                self.last_listings_error = str(exc)
            raise

        try:
            payloads = self._extract_ssr_listings_payloads(html_text)
        except Exception as exc:
            self.last_listings_fetch_complete = False
            self.last_listings_rate_limited = False
            if not self.last_listings_error:
                self.last_listings_error = str(exc)
            raise

        if hasattr(self, "_listings_ssr_available"):
            self._listings_ssr_available = True  # type: ignore[attr-defined]
            self._listings_ssr_breaker_until = 0.0  # type: ignore[attr-defined]
        self.last_listings_rate_limited = False
        skip = set(skip_categories or set())
        if not isinstance(getattr(self, "last_listings_categories_ok", None), dict):
            self.last_listings_categories_ok = {
                "active": False,
                "pendingconfirmation": False,
                "onhold": False,
            }
        prior_ok = (
            not preserve_prior_error
            and (
                True
                if existing_items is None
                else (bool(skip) and all(bool(self.last_listings_categories_ok.get(c, False)) for c in skip))
            )
        )
        self.last_listings_error = "" if prior_ok else str(
            getattr(self, "last_listings_error", "") or ""
        )
        self.last_listings_fetch_complete = prior_ok

        out = list(existing_items or [])
        seen = set(existing_seen or set())

        for cat in ("active", "pendingconfirmation", "onhold"):
            if cat in skip:
                if not self.last_listings_categories_ok.get(cat, False):
                    self.last_listings_fetch_complete = False
                continue
            if cat not in payloads:
                self.last_listings_fetch_complete = False
                self.last_listings_categories_ok[cat] = False
                if not self.last_listings_error:
                    self.last_listings_error = f"挂单页面缺少 {cat} 分类数据，已跳过对账"
                continue
            cat_items, has_more, page_error = self._parse_next_listing_page(payloads[cat], cat, 0)
            if cat_items is None or page_error:
                self.last_listings_fetch_complete = False
                self.last_listings_categories_ok[cat] = False
                continue
            if not self._append_listing_page(cat_items, seen, out, cat):
                continue
            if has_more:
                self.last_listings_fetch_complete = False
                self.last_listings_categories_ok[cat] = False
                c_total = payloads[cat].get("cTotal") or len(cat_items)
                if not self.last_listings_error:
                    self.last_listings_error = (
                        f"挂单分类 {cat} 共 {c_total} 件超过首屏 50 件，分页接口限流中，已保留本地挂单不删减"
                    )
            else:
                self.last_listings_categories_ok[cat] = True

        if not all(self.last_listings_categories_ok.values()):
            self.last_listings_fetch_complete = False
        return out

    def fetch_my_active_listings(
        self,
        start: int = 0,
        count: int = 100,
        max_pages: int = 20,
        fast_mode: bool = True,
        force_probe: bool = False,
        include_secondary_categories: bool = True,
    ) -> List[ActiveListing]:
        return list(self.fetch_my_active_listings_result(
            start, count, max_pages, fast_mode, force_probe, include_secondary_categories
        ).listings)

    def fetch_my_active_listings_result(
        self,
        start: int = 0,
        count: int = 100,
        max_pages: int = 20,
        fast_mode: bool = True,
        force_probe: bool = False,
        include_secondary_categories: bool = True,
    ) -> ListingFetchResult:
        # Keep legacy diagnostics coherent even for concurrent direct client calls.
        with self.__dict__.setdefault("_listings_fetch_lock", threading.RLock()):
            self._last_query_raw_row_count = 0
            self._category_totals = {}
            self._fetch_raw_rows = 0
            rows = self._fetch_listing_pages(
                start, count, max_pages, fast_mode, force_probe, include_secondary_categories
            )
            return ListingFetchResult.capture(self, rows, self._fetch_raw_rows)

    def _fetch_listing_pages(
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
        * Trips the 10-minute breaker only on HTTP 429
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
        page_size = 50
        cursor = int(start or 0)

        self.last_listings_rate_limited = False
        # First probe: Steam 2026 QueryMyListings (active)
        self.last_listings_fetch_complete = True
        self.last_listings_categories_ok = {
            "active": False,
            "pendingconfirmation": False,
            "onhold": False,
        }
        self.last_listings_error = ""
        query_open = (
            self._listings_query_channel_open()  # type: ignore[attr-defined]
            if hasattr(self, "_listings_query_channel_open")
            else True
        )
        if not query_open:
            if self._can_use_ssr_listings_fallback():
                return self._fetch_my_listings_from_ssr_page(fast_mode=fast_mode)
            rem = (
                self.listings_breaker_remaining_sec()  # type: ignore[attr-defined]
                if hasattr(self, "listings_breaker_remaining_sec")
                else 600
            )
            raise RuntimeError(
                f"Steam 挂单接口 (QueryMyListings) 处于 429 限流保护期，将在 {rem}s 后自动恢复"
            )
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
                first_data, "active", cursor=cursor
            )
            if parsed_first is None:
                # Mocked or legacy payload shape: handle with legacy parser
                # without issuing extra category calls.
                legacy_first_page = first_data
                use_legacy = True
            else:
                if hasattr(self, "_listings_available"):
                    self._listings_available = True  # type: ignore[attr-defined]
                    self._listings_breaker_until = 0.0  # type: ignore[attr-defined]
                    self.last_listings_rate_limited = False  # type: ignore[attr-defined]
                if not self.last_listings_error:
                    self.last_listings_categories_ok["active"] = True
                if not self._append_listing_page(parsed_first, seen, out, "active"):
                    return out
                # Paginate remaining active pages using actual raw_rows length
                page = 1
                first_step = int(getattr(self, "_last_query_raw_row_count", 0) or 0)
                next_cursor = cursor + first_step
                if b_more and first_step <= 0:
                    self.last_listings_fetch_complete = False
                    self.last_listings_categories_ok["active"] = False
                    if not self.last_listings_error:
                        self.last_listings_error = "QueryMyListings 首屏空页但 bMore=True，已跳过对账"
                    b_more = False
                while b_more and page < max_pages:
                    p_url = self._query_my_listings_url(next_cursor, page_size, "active")
                    p_data = self._request_listings_json(
                        p_url, extra_headers=query_headers, fast_mode=fast_mode
                    )
                    p_items, b_more, page_error = self._parse_next_listing_page(
                        p_data, "active", cursor=next_cursor
                    )
                    step = int(getattr(self, "_last_query_raw_row_count", 0) or 0)
                    if p_items is None or page_error:
                        if p_items is not None:
                            self._append_listing_page(p_items, seen, out, "active")
                        self.last_listings_fetch_complete = False
                        self.last_listings_categories_ok["active"] = False
                        if not self.last_listings_error:
                            self.last_listings_error = (
                                "QueryMyListings 分页结构异常，已跳过对账"
                            )
                        break
                    if not self._append_listing_page(p_items, seen, out, "active"):
                        break
                    if step <= 0:
                        if b_more or p_items:
                            self.last_listings_fetch_complete = False
                            self.last_listings_categories_ok["active"] = False
                            if not self.last_listings_error:
                                self.last_listings_error = "QueryMyListings 分页游标停滞，已跳过对账"
                        break
                    next_cursor += step
                    page += 1
                if b_more:
                    self.last_listings_fetch_complete = False
                    self.last_listings_categories_ok["active"] = False
                    if not self.last_listings_error:
                        self.last_listings_error = (
                            f"QueryMyListings active 超过最大分页上限 ({max_pages} 页)，已跳过对账"
                        )

                # Fetch pendingconfirmation and onhold categories
                if include_secondary_categories:
                    secondary_abort = False
                    for cat in ("pendingconfirmation", "onhold"):
                        cat_cursor = 0
                        cat_page = 0
                        cat_more = True
                        while cat_more and cat_page < max_pages:
                            c_sz = page_size
                            c_url = self._query_my_listings_url(cat_cursor, c_sz, cat)
                            try:
                                c_data = self._request_listings_json(
                                    c_url,
                                    extra_headers=query_headers,
                                    fast_mode=fast_mode,
                                )
                                c_items, cat_more, page_error = self._parse_next_listing_page(
                                    c_data, cat, cat_cursor
                                )
                            except Exception as cat_exc:
                                had_prior_error = bool(self.last_listings_error)
                                self.last_listings_fetch_complete = False
                                self.last_listings_categories_ok[cat] = False
                                cat_msg = str(cat_exc)
                                if not self.last_listings_error:
                                    self.last_listings_error = cat_msg
                                if self._listing_http_status(cat_exc) == 429:
                                    if hasattr(self, "_trip_listings_breaker"):
                                        self._trip_listings_breaker(cat_msg)  # type: ignore[attr-defined]
                                    if self._can_use_ssr_listings_fallback():
                                        skip = (
                                            {"active"}
                                            if self.last_listings_categories_ok.get("active")
                                            else None
                                        )
                                        return self._fetch_my_listings_from_ssr_page(
                                            fast_mode=fast_mode,
                                            existing_items=out,
                                            existing_seen=seen,
                                            skip_categories=skip,
                                            preserve_prior_error=had_prior_error,
                                        )
                                secondary_abort = True
                                break
                            c_step = int(getattr(self, "_last_query_raw_row_count", 0) or 0)
                            if c_items is None or page_error:
                                if c_items is not None:
                                    self._append_listing_page(c_items, seen, out, cat)
                                self.last_listings_fetch_complete = False
                                self.last_listings_categories_ok[cat] = False
                                if not self.last_listings_error:
                                    self.last_listings_error = (
                                        f"QueryMyListings {cat} 分类结构异常，已跳过对账"
                                    )
                                secondary_abort = True
                                break
                            if not self._append_listing_page(c_items, seen, out, cat):
                                return out
                            if c_step <= 0:
                                if cat_more or c_items:
                                    self.last_listings_fetch_complete = False
                                    self.last_listings_categories_ok[cat] = False
                                    if not self.last_listings_error:
                                        self.last_listings_error = (
                                            f"QueryMyListings {cat} 分页游标停滞，已跳过对账"
                                        )
                                    secondary_abort = True
                                break
                            cat_cursor += c_step
                            cat_page += 1
                        if secondary_abort:
                            break
                        if cat_more:
                            self.last_listings_fetch_complete = False
                            self.last_listings_categories_ok[cat] = False
                        else:
                            self.last_listings_categories_ok[cat] = True
                    if secondary_abort:
                        return out
                return out
        except Exception as exc:
            had_prior_error = bool(self.last_listings_error)
            self.last_listings_fetch_complete = False
            if not self.last_listings_error:
                self.last_listings_error = str(exc)
            status = self._listing_http_status(exc)
            if status in (401, 403):
                raise RuntimeError(f"Steam 登录态已过期 (HTTP {status})，无法读取市场在售挂单") from exc
            if status == 429:
                if hasattr(self, "_trip_listings_breaker"):
                    self._trip_listings_breaker(str(exc))
                if self._can_use_ssr_listings_fallback():
                    return self._fetch_my_listings_from_ssr_page(
                        fast_mode=fast_mode,
                        preserve_prior_error=had_prior_error,
                    )
                raise RuntimeError("HTTP 429 (QueryMyListings)，挂单接口已暂停请求") from exc
            # Do not turn transport failures into HTTP 429 or retry the retired endpoint.
            raise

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
                    url = self._query_my_listings_url(cursor, page_size, "active")
                    data = self._request_listings_json(
                        url, extra_headers=query_headers, fast_mode=fast_mode
                    )
                page_items, fresh, row_count = self._parse_legacy_listings_page(
                    data, seen
                )
                self._fetch_raw_rows += row_count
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
        result = self.cancel_market_listing_structured(listing_id)
        return result.ok, result.message

    def cancel_market_listing_structured(self, listing_id: str) -> CancelResult:
        if getattr(self, "_write_429_until", 0.0) > time.time():
            return CancelResult(False, "Steam 写入限流 (HTTP 429)，请稍后重试", rate_limited=True)
        try:
            result = self._cancel_market_listing_once(listing_id)
        except Exception as exc:
            result = classify_cancel_failure(exc)
            result.message = f"撤单失败 ({listing_id}): {exc}"
        if result.rate_limited:
            self._write_429_until = time.time() + 120.0
        return result

    def _cancel_market_listing_once(self, listing_id: str) -> CancelResult:
        if not getattr(self.config, "session_id", ""):
            return CancelResult(False, "缺少 sessionid，无法撤单")
        if not str(listing_id or "").strip():
            return CancelResult(False, "缺少挂单 ID")
        currency_error = self.wallet_trade_error()
        if currency_error:
            return CancelResult(False, currency_error)
        from_mutation = False
        try:
            text = self.request_text(
                f"{STEAM_COMMUNITY}/market/removelisting/{listing_id}",
                method="POST", form_data={"sessionid": self.config.session_id},
                extra_headers=self._listing_headers(),
            )
        except Exception as exc:
            if not hasattr(self, "_mutation_action") or self._listing_http_status(exc) not in (400, 404, 405):
                raise
            currency_error = self.wallet_trade_error()
            if currency_error:
                return CancelResult(False, currency_error)
            from_mutation = True
            parsed = self._mutation_action("/market/actions", "CancelSellListing", str(listing_id))
            if type(parsed) is int and parsed == 1:
                return CancelResult(True, "已撤单")
        else:
            try:
                parsed = parse_json_no_duplicate_keys(text)
            except (ValueError, TypeError):
                return CancelResult(False, "Steam 返回非 JSON 响应", outcome_unknown=True,
                                    rate_limited=write_rate_limit_message(text))
        raw_diag, has_429_hint = extract_response_diagnostics(parsed)
        if isinstance(parsed, dict):
            flags = [parsed[k] for k in ("success", "eResult") if k in parsed]
            has_success_flag = bool(flags) and all(
                (v is True)
                or (type(v) is int and v == 1)
                or (isinstance(v, str) and v.strip().lower() in ("true", "1"))
                for v in flags
            )
            has_contradiction_flag = has_success_flag or parsed.get("data") in (True, 1, "true", "1")
            if (not from_mutation and has_success_flag
                    and set(parsed.keys()).issubset({"success", "eResult"})
                    and not raw_diag and not has_429_hint):
                return CancelResult(True, "已撤单")
            recognized_status_fail = all(
                (parsed[k] is False)
                or (type(parsed[k]) is int and parsed[k] != 1)
                or (isinstance(parsed[k], str) and parsed[k].strip().lower() in ("false", "0"))
                for k in ("success", "eResult") if k in parsed
            )
            diag_types_ok = all(isinstance(parsed[k], str) for k in ("error", "message") if k in parsed)
            clean_diag_fields = [
                parsed[k].strip()
                for k in ("error", "message")
                if isinstance(parsed.get(k), str) and parsed[k].strip()
            ]
            clean_rejection_envelope = (
                not from_mutation
                and not has_contradiction_flag
                and set(parsed.keys()).issubset({"success", "eResult", "error", "message"})
                and recognized_status_fail
                and diag_types_ok
                and bool(clean_diag_fields)
            )
            if clean_rejection_envelope:
                res = classify_cancel_failure(" | ".join(clean_diag_fields), response_body=True)
                if has_429_hint:
                    res.rate_limited = True
                return res
            if raw_diag:
                res = classify_cancel_failure(raw_diag, response_body=True)
                res.outcome_unknown = True
                if has_429_hint:
                    res.rate_limited = True
                return res
        msg = "Steam 未明确确认撤单，需核对挂单"
        if raw_diag and has_429_hint:
            msg = f"{msg} ({raw_diag})"
        return CancelResult(False, msg, outcome_unknown=True, rate_limited=has_429_hint)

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
