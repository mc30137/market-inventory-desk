#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Core Data Models, Constants & Steam 15% Fee Calculator (src/models.py)
======================================================================
Shared across pricing engine, Steam/BUFF clients, storage, and UI layers.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import inspect
import json
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, NewType, Optional, Tuple

SellerCents = NewType("SellerCents", int)
BuyerCents = NewType("BuyerCents", int)
SUPPORTED_APP_IDS = (730, 570)


def strict_supported_app_id(raw: Any) -> int:
    if isinstance(raw, str) and raw in ("730", "570"):
        return int(raw)
    return raw if type(raw) is int and raw in SUPPORTED_APP_IDS else 0


def valid_sell_inventory(app_id: Any, context_id: Any) -> bool:
    """Only the normal inventory of a supported game can supply sell orders."""
    return bool(strict_supported_app_id(app_id)) and (
        (type(context_id) is int and context_id == 2) or context_id == "2"
    )


def supported_kwargs(func: Any, **options: Any) -> Dict[str, Any]:
    """Filter optional adapter keywords before invocation. Never retry a failed call."""
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return options
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return options
    kinds = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    return {k: v for k, v in options.items() if k in params and params[k].kind in kinds}


def ledger_listing_timestamp(rec: Optional[Dict[str, Any]], lid: str) -> float:
    if not rec:
        return 0.0
    rec_lid = str(rec.get("listing_id") or "").strip()
    prev = str(rec.get("prev_listing_id") or "").strip()
    if lid and rec_lid != lid and (rec_lid or prev == lid):
        return 0.0
    try:
        ts = float(rec.get("listed_at") or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return ts if math.isfinite(ts) and ts > 0 else 0.0


THEME = {
    "bg_root": "#0B1120",       # Deepest slate background
    "bg_panel": "#111827",      # Panel container background
    "bg_card": "#1E293B",       # KPI card & chart surface
    "bg_card_hover": "#263449", # Card hover / secondary surface
    "bg_input": "#0F172A",      # Entry / input box background
    "border": "#334155",        # Subtle hairline border
    "text_primary": "#F8FAFC",  # Bright white-slate text
    "text_secondary": "#94A3B8",# Muted label text
    "text_muted": "#64748B",    # Axis / hint text
    "accent": "#38BDF8",        # Sky blue primary accent
    "accent_dark": "#0284C7",   # Button active blue
    "green": "#10B981",         # Good discount ratio / uptrend
    "green_bg": "#064E3B",
    "amber": "#F59E0B",         # Warning / moderate ratio
    "amber_bg": "#78350F",
    "red": "#EF4444",           # Pump alert / bleed / danger
    "red_bg": "#7F1D1D",
    "purple": "#A855F7",        # T+14 target line
}


# ---------------------------------------------------------------------------
# Built-in CS2 Commodity item_nameid Dictionary
# ---------------------------------------------------------------------------
BUILTIN_ITEM_NAMEIDS: Dict[str, int] = {
    "Dreams & Nightmares Case": 176288467,
    "Revolution Case": 176358765,
    "Kilowatt Case": 176413986,
    "Fracture Case": 176185874,
    "Recoil Case": 176321160,
    "Clutch Case": 175966708,
    "Snakebite Case": 176240927,
    "Prisma 2 Case": 176118270,
    "Danger Zone Case": 176024744,
    "Prisma Case": 176042493,
    "Horizon Case": 175999884,
    "Spectrum 2 Case": 175880240,
    "Gamma 2 Case": 175557642,
    "Chroma 3 Case": 175518118,
    "Glove Case": 175765005,
    "Gallery Case": 176462190,
}

GAP_THRESHOLDS: List[Tuple[float, float, float]] = [
    (5.0, 0.10, 0.08),
    (20.0, 0.30, 0.05),
    (100.0, 1.00, 0.03),
    (500.0, 5.00, 0.02),
    (float("inf"), 10.0, 0.015),
]


# ---------------------------------------------------------------------------
SUPPORTED_GAMES: Dict[int, Dict[str, Any]] = {
    730: {"name": "CS2", "buff_game": "csgo", "has_protected_context": True},
    570: {"name": "Dota 2", "buff_game": "dota2", "has_protected_context": False},
}


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------
@dataclass
class AppConfig:
    steam_id: str = ""
    session_id: str = ""
    steam_login_secure: str = ""
    remember_login: bool = True
    login_session_saved_at: str = ""
    app_id: int = 730
    enabled_app_ids: List[int] = field(default_factory=lambda: [730, 570])
    context_id: int = 2
    # v1.9: CS2 keeps trade-protected (7-day hold) assets in a separate
    # inventory context; both contexts must be merged for a complete inventory.
    trade_protected_context_id: int = 16
    currency: int = 23  # CNY
    country: str = "CN"
    language: str = "schinese"
    proxy_url: str = ""
    strategy: str = "T1"  # "T1" | "T14" | "DEADLINE"
    target_sell_by_date: str = ""  # Global target sell-by date (YYYY-MM-DD)
    deadline_urgent_hours: float = 36.0  # Hours before deadline to proactively cancel & reprice
    stale_reprice_days: float = 3.0  # Days before an active listing is flagged for stale markdown
    max_listings_per_item: int = 25
    enable_pyramid: bool = True
    pyramid_min_qty: int = 4
    min_price_cny: float = 0.50  # Backward-compatible reservation floor
    min_acceptable_price_cny: Optional[float] = None  # None -> fall back to min_price_cny
    median_floor_ratio: float = 0.78
    pricing_floor_ratio: float = 0.78  # 7-day VWAP protection, capped by live ask
    default_assumed_cash_ratio: float = 0.70  # Default cost = 70% of Steam Ask1 if unknown
    delay_min_sec: float = 1.5
    delay_max_sec: float = 2.2
    # v1.7: read-only market queries may use a much tighter interval than the
    # write path (`POST /market/sellitem/`), which keeps the 1.5~2.2s spacing.
    read_delay_min_sec: float = 0.85
    read_delay_max_sec: float = 1.25
    # v1.8: the first N read-only requests ride a burst window, then settle
    # into the sustained window (Steam's per-session rate window tolerates it).
    read_burst_count: int = 8
    read_burst_delay_min_sec: float = 0.35
    read_burst_delay_max_sec: float = 0.50
    read_sustain_delay_min_sec: float = 0.65
    read_sustain_delay_max_sec: float = 0.95
    read_timeout_sec: float = 5.5
    read_max_retries: int = 1
    # v1.8: self-use items only need a reference price, so skip their 30-day
    # history pull during a bulk sync (roughly halves their cost).
    skip_history_for_excluded_items: bool = True
    # v1.7: unmarked weapon skins are sellable unless the user explicitly
    # toggles them to self-use (set True to restore the legacy v1.6 rule).
    default_unmarked_weapons_to_self_use: bool = False
    inventory_cache_file: str = "inventory_cache.json"
    # v2.6: reuse window for the 30-day curve.  Measured against
    # `history_fetched_at` (the last REAL fetch), never against `cached_at`.
    market_cache_ttl_sec: int = 43200  # 12h reuse for 30-day history curves
    price_cache_ttl_sec: int = 1800  # 30m for sellable inventory
    cooldown_price_cache_ttl_sec: int = 21600  # 6h for cooldown-only inventory
    # v2.6 scheme B: even inside the TTL, a curve whose newest print is older
    # than this (and has enough points to be trustworthy) is re-pulled once.
    history_stale_tail_sec: int = 86400
    # v2.6 scheme C: manual full refresh bypasses the reuse window, but never
    # more often than this (anti double-click / anti 429).
    history_force_refresh_min_gap_sec: int = 3600
    orderbook_breaker_cooldown_sec: float = 600.0
    history_breaker_cooldown_sec: float = 600.0
    # v2.5: `QueryMyListings` gets its own 10-minute breaker so a single 429
    # never stalls startup for ~297s (see GEMINI_HANDOFF 2026-12-07).
    listings_breaker_cooldown_sec: float = 600.0
    # v2.5: persisted active-listings snapshot TTL (Scheme C).
    active_listings_cache_ttl_sec: int = 600
    # v2.5: Tier-2 (7-day cooldown only / self-use) items are priced in the
    # background so the UI can reach READY immediately.
    defer_cooldown_pricing_on_startup: bool = True
    backoff_429_sec: float = 32.0
    max_retries: int = 4
    steamdt_api_key: str = ""
    csqaq_api_token: str = ""
    cross_platform_pump_ratio: float = 0.78
    only_commodities: bool = False  # Show all items in GUI so user can see & exclude self-use skins
    buff_session: str = ""
    buff_device_id: str = ""
    patrol_enabled: bool = False
    patrol_interval_min: int = 15
    ui_mode: str = "apple"  # "apple" (WebView2/Edge App) or "tk" (classic Tkinter)
    config_file: str = "config.json"
    exclusion_file: str = "excluded_items.json"
    cache_file: str = "item_nameid_cache.json"
    listed_assets_file: str = "listed_assets.json"
    purchase_ledger_file: str = "purchase_ledger.json"
    steam_direct: bool = True
    steam_proxy_fallback: bool = True

    def reservation_floor(self) -> float:
        return max(float(self.min_price_cny or 0.0), float(self.min_acceptable_price_cny or 0.0))

    def get_enabled_app_ids(self) -> List[int]:
        """Respect explicit subsets, using the primary app only as a fallback."""
        raw = getattr(self, "enabled_app_ids", None)
        out: List[int] = []
        if isinstance(raw, (list, tuple, set)):
            for item in raw:
                val = strict_supported_app_id(item)
                if val and val not in out:
                    out.append(val)
        return out or [strict_supported_app_id(self.app_id) or 730]


@dataclass
class InventoryGroup:
    market_hash_name: str
    market_name_cn: str
    app_id: int
    context_id: int
    is_commodity: bool
    item_type: str
    asset_ids: List[str] = field(default_factory=list)
    excluded_self_use: bool = False
    unit_buy_cost_cny: float = 0.0  # User-input or external third-party purchase cost
    # v1.6: assets that are still in the 7-day Steam trade/market cooldown.
    # They are deliberately kept separate from `asset_ids`, which must contain
    # only assets that can be sent to POST /market/sellitem/ right now.
    cooldown_asset_ids: List[str] = field(default_factory=list)
    # v1.9: subset of `cooldown_asset_ids` that lives in contextid=16
    # ("受到交易保护" / trade hold) rather than merely being market-locked.
    trade_protected_asset_ids: List[str] = field(default_factory=list)
    cooldown_until: str = ""
    cooldown_remaining_days: float = 0.0
    cooldown_is_estimated: bool = False
    target_sell_by_date: str = ""

    @property
    def marketable_quantity(self) -> int:
        return len(self.asset_ids)

    @property
    def cooldown_quantity(self) -> int:
        return len(self.cooldown_asset_ids)

    @property
    def trade_protected_quantity(self) -> int:
        return len(self.trade_protected_asset_ids)

    @property
    def quantity(self) -> int:
        """Total held quantity, including assets in the 7-day cooldown."""
        return len(self.asset_ids) + len(self.cooldown_asset_ids)

    @property
    def is_all_on_cooldown(self) -> bool:
        return self.marketable_quantity == 0 and self.cooldown_quantity > 0


@dataclass
class OrderTier:
    price_cny: float
    tier_volume: int
    cumulative_volume: int


class OrderBookTiers(list):
    """Keep buy depth on the same response as the sell tiers, never on the shared client."""

    def __init__(self, tiers: List[OrderTier], bid1_cny: float, bid1_volume: int):
        super().__init__(tiers)
        self.bid1_cny = bid1_cny
        self.bid1_volume = bid1_volume


@dataclass
class PricePoint:
    timestamp: dt.datetime
    price_cny: float
    volume: int


class PriceHistory(list):
    """A failed/partial read can retain an older curve without claiming a fresh sample."""

    def __init__(self, points: List[PricePoint], status: str):
        super().__init__(points)
        self.status = status


# -- v3.0 layered history decimation -----------------------------------------
# Keep the last 14 days at full hourly resolution so vwap_7d / vwap_14d /
# p85_14d / p90_14d / dd14 / slope_7d remain bit-identical across cache
# round-trips. Fold days 14..30 into UTC+8 midnight-aligned 4h buckets
# (adaptively stepping up to 6h/8h/12h/24h only when total points exceed
# HISTORY_CACHE_MAX_POINTS so full 30-day span is never truncated).
HISTORY_CACHE_WINDOW_DAYS = 30
HISTORY_CACHE_FULL_RES_DAYS = 14
HISTORY_CACHE_BUCKET_HOURS = 4
HISTORY_CACHE_MAX_POINTS = 400
_UTC_PLUS_8 = dt.timedelta(hours=8)


def _utc_naive(ts: dt.datetime) -> dt.datetime:
    if ts.tzinfo is not None:
        return ts.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return ts


def weighted_median_price(pts: List[PricePoint]) -> float:
    """Volume-weighted median price over finite positive PricePoints."""
    valid = [
        p for p in pts
        if isinstance(p.price_cny, (int, float))
        and math.isfinite(float(p.price_cny))
        and float(p.price_cny) > 0.0
    ]
    if not valid:
        return 0.0
    sp = sorted(valid, key=lambda p: float(p.price_cny))
    weighted = [
        (float(p.price_cny), max(0, int(p.volume)))
        for p in sp
        if int(p.volume or 0) > 0
    ]
    if not weighted:
        weighted = [(float(p.price_cny), 1) for p in sp]
    total_w = sum(w for _, w in weighted)
    half = total_w / 2.0
    cum = 0
    for idx, (price, w) in enumerate(weighted):
        cum += w
        if cum > half:
            return price
        if cum == half:
            if idx + 1 < len(weighted):
                return (price + weighted[idx + 1][0]) / 2.0
            return price
    return weighted[-1][0]


def _bucket_tail_utc8(
    tail_pts: List[PricePoint], bucket_hours: int
) -> List[PricePoint]:
    """Fold tail points into UTC+8 midnight-aligned `bucket_hours` VWAP buckets."""
    buckets: Dict[dt.datetime, List[PricePoint]] = {}
    for p in tail_pts:
        ts_cn = p.timestamp + _UTC_PLUS_8
        slot_cn = ts_cn.replace(
            hour=(ts_cn.hour // bucket_hours) * bucket_hours,
            minute=0,
            second=0,
            microsecond=0,
        )
        slot_utc = slot_cn - _UTC_PLUS_8
        buckets.setdefault(slot_utc, []).append(p)
    out: List[PricePoint] = []
    for slot in sorted(buckets):
        group = buckets[slot]
        vol = sum(max(0, int(p.volume or 0)) for p in group)
        if vol > 0:
            price = (
                sum(float(p.price_cny) * max(0, int(p.volume or 0)) for p in group)
                / vol
            )
        else:
            price = sum(float(p.price_cny) for p in group) / len(group)
        out.append(PricePoint(timestamp=slot, price_cny=price, volume=vol))
    return out


def decimate_history_for_cache(
    history: List[PricePoint], *, now: Optional[dt.datetime] = None
) -> List[PricePoint]:
    """Layered 30-day decimation used when persisting `metrics.history`."""
    if not history:
        return []
    now_ts = _utc_naive(now) if now is not None else dt.datetime.utcnow()
    valid: List[PricePoint] = []
    for p in history:
        try:
            price = float(p.price_cny)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(price) and price > 0.0):
            continue
        ts = _utc_naive(p.timestamp)
        if ts > now_ts:
            continue
        valid.append(
            PricePoint(
                timestamp=ts,
                price_cny=price,
                volume=max(0, int(p.volume or 0)),
            )
        )
    if not valid:
        return []
    valid.sort(key=lambda p: p.timestamp)
    anchor_ts = min(valid[-1].timestamp, now_ts)
    window_start = anchor_ts - dt.timedelta(days=HISTORY_CACHE_WINDOW_DAYS)
    full_res_start = anchor_ts - dt.timedelta(days=HISTORY_CACHE_FULL_RES_DAYS)

    in_win = [p for p in valid if p.timestamp >= window_start]
    if not in_win:
        return []
    med = weighted_median_price(in_win)
    if med > 0.0:
        lo, hi = med * 0.25, med * 3.5
        cleaned = [p for p in in_win if lo <= p.price_cny <= hi]
        if cleaned:
            in_win = cleaned

    full_pts = [p for p in in_win if p.timestamp >= full_res_start]
    tail_pts = [p for p in in_win if p.timestamp < full_res_start]

    chosen_tail: List[PricePoint] = []
    for bh in (HISTORY_CACHE_BUCKET_HOURS, 6, 8, 12, 24):
        chosen_tail = _bucket_tail_utc8(tail_pts, bh)
        if len(full_pts) + len(chosen_tail) <= HISTORY_CACHE_MAX_POINTS:
            break

    kept = chosen_tail + full_pts
    kept.sort(key=lambda p: p.timestamp)
    if len(kept) > HISTORY_CACHE_MAX_POINTS:
        kept = kept[-HISTORY_CACHE_MAX_POINTS:]
    return kept


def history_to_cache_rows(history: List[PricePoint]) -> List[Dict[str, Any]]:
    """Serialize the decimated 30-day curve for `inventory_cache.json`."""
    return [
        {
            "ts": p.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
            "price": round(float(p.price_cny), 4),
            "volume": int(p.volume),
        }
        for p in decimate_history_for_cache(history)
    ]


@dataclass
class MarketMetrics:
    ask1_cny: float
    bid1_cny: float
    vwap_24h: float
    vwap_7d: float
    vwap_14d: float
    vwap_30d: float
    p65_24h: float
    p85_14d: float
    p90_14d: float
    daily_volume_7d: float
    evening_peak_volume: float
    last_3h_volume: float
    expected_3h_volume: float
    slope_7d_pct_per_day: float
    r_squared_7d: float
    drawdown_14d_pct: float
    rebound_from_low_pct: float
    regime: str
    regime_cn: str
    is_pump_alert: bool
    pump_reason: str
    external_cash_cny: Optional[float] = None
    cross_platform_ratio: Optional[float] = None
    history: List[PricePoint] = field(default_factory=list)
    tiers: List[OrderTier] = field(default_factory=list)
    history_status: str = "unavailable"
    bid1_volume: int = 0

    @property
    def limit_upside(self) -> bool:
        return self.history_status != "sufficient" and self.regime in ("RALLY", "CRASH_REBOUND")

    @property
    def history_note(self) -> str:
        return {
            "sufficient": "",
            "no_trades": "低置信度：接口返回无成交记录",
            "sparse": "低置信度：近期成交样本不足",
        }.get(self.history_status, "低置信度：缺少有效历史响应")

    @property
    def upside_limit_reason(self) -> str:
        return f"{self.history_note}，不外推上涨或反弹，沿用 T+1 基准价"

    # -- v1.7 inventory snapshot serialization -----------------------------
    def to_cache_dict(self) -> Dict[str, Any]:
        """Compact JSON-safe dump used by `inventory_cache.json`."""
        data: Dict[str, Any] = {}
        for f in dataclasses.fields(self):
            if f.name == "history":
                data["history"] = history_to_cache_rows(self.history)
            elif f.name in ("tiers", "bid1_volume"):
                continue  # cached depth cannot confirm current buying capacity
            else:
                data[f.name] = getattr(self, f.name)
        return data

    @classmethod
    def from_cache_dict(cls, data: Dict[str, Any]) -> "MarketMetrics":
        kwargs: Dict[str, Any] = {}
        for f in dataclasses.fields(cls):
            if f.name in ("history", "tiers", "bid1_volume"):
                continue
            value = data.get(f.name)
            if value is None:
                value = f.default if f.default is not dataclasses.MISSING else 0.0
            kwargs[f.name] = value
        if kwargs["history_status"] not in ("sufficient", "sparse", "no_trades", "unavailable"):
            kwargs["history_status"] = "unavailable"
        if "history_status" not in data:
            # Older snapshots could contain a synthetic bid derived from ask1.
            kwargs["bid1_cny"] = 0.0
        history: List[PricePoint] = []
        for row in data.get("history") or []:
            try:
                ts = dt.datetime.strptime(str(row["ts"]), "%Y-%m-%d %H:%M:%S")
                history.append(
                    PricePoint(
                        timestamp=ts,
                        price_cny=float(row.get("price") or 0.0),
                        volume=int(row.get("volume") or 0),
                    )
                )
            except Exception:
                continue
        return cls(history=history, **kwargs)


@dataclass
class PyramidBatch:
    tier_index: int
    asset_ids: List[str]
    buyer_pays_cny: float
    seller_receives_cny: float
    seller_receives_cents: int
    tier_note: str


def write_rate_limit_message(message: str) -> bool:
    # Queue brake only. Text cannot establish the outcome of a write.
    detail = re.sub(r"https?://\S+|撤单失败 \(\d+\):", "", str(message))
    return bool(re.search(r"(?<!\d)429(?!\d)|too many requests", detail, re.I))


_DIAG_PRIORITY_KEYS = (
    "error", "errors", "message", "detail", "reason", "err", "error_message", "status_message",
)
_DIAG_IGNORE_KEYS = {
    "assetid", "listingid", "appid", "contextid",
    "sessionid", "price", "fee", "requires_confirmation",
    "needs_mobile_confirmation", "needs_email_confirmation",
}
_DIAG_STATUS_FLAG_KEYS = {"success", "eresult"}


def extract_response_diagnostics(data: Any) -> Tuple[str, bool]:
    """Return `(diagnostic_text, has_rate_limit_hint)` across arbitrary response JSON values."""
    if not isinstance(data, (dict, list, str, int, float)) or isinstance(data, bool):
        return "", False
    priority_parts: List[str] = []
    all_parts: List[str] = []

    def _collect(node: Any, key_hint: str = "") -> None:
        if isinstance(node, dict):
            for k in _DIAG_PRIORITY_KEYS:
                if k in node:
                    _collect(node[k], k)
            for k, v in node.items():
                ks = str(k)
                kl = ks.lower()
                if ks in _DIAG_PRIORITY_KEYS or kl in _DIAG_IGNORE_KEYS:
                    continue
                if kl in _DIAG_STATUS_FLAG_KEYS and (
                    isinstance(v, bool)
                    or (isinstance(v, (int, float)) and v in (0, 1))
                    or (isinstance(v, str) and v.strip().lower() in ("true", "false", "0", "1"))
                ):
                    continue
                _collect(v, kl)
        elif isinstance(node, list):
            for item in node:
                _collect(item, key_hint)
        elif isinstance(node, str) or (isinstance(node, (int, float)) and not isinstance(node, bool)):
            txt = str(node).strip()
            if not txt:
                return
            all_parts.append(txt)
            if key_hint in _DIAG_PRIORITY_KEYS or write_rate_limit_message(txt):
                priority_parts.append(txt)

    _collect(data)
    chosen = priority_parts or all_parts
    combined = " | ".join(dict.fromkeys(chosen))
    has_429 = any(write_rate_limit_message(p) for p in all_parts)
    return combined, has_429


def parse_json_no_duplicate_keys(text: str) -> Any:
    """Decode JSON while rejecting any object containing duplicate keys."""
    def _pairs(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        obj: Dict[str, Any] = {}
        for k, v in pairs:
            if k in obj:
                raise ValueError(f"Steam 响应包含重复 JSON 键: {k}")
            obj[k] = v
        return obj
    return json.loads(text, object_pairs_hook=_pairs)


@dataclass
class CancelResult:
    ok: bool
    message: str
    outcome_unknown: bool = False
    rate_limited: bool = False
    session_expired: bool = False


@dataclass
class SellResult:
    """Structured result of one `POST /market/sellitem/` call."""

    asset_id: str
    market_hash_name: str
    success: bool
    requires_confirmation: bool = False
    needs_mobile_confirmation: bool = False
    needs_email_confirmation: bool = False
    http_status: int = 0
    session_expired: bool = False
    outcome_unknown: bool = False
    message: str = ""
    seller_cents: int = 0
    buyer_cny: float = 0.0
    rate_limited: bool = False


@dataclass
class ItemValuation:
    group: InventoryGroup
    metrics: MarketMetrics
    t1_buyer_cny: float
    t1_seller_cny: float
    t1_reason: str
    t14_buyer_cny: float
    t14_seller_cny: float
    t14_reason: str
    halted_by_circuit_breaker: bool
    halt_reason: str
    effective_cost_cny: float = 0.0  # Display cost (real or estimated), never persisted
    cost_is_estimated: bool = False
    batches_t1: List[PyramidBatch] = field(default_factory=list)
    batches_t14: List[PyramidBatch] = field(default_factory=list)
    override_buyer_cny: Optional[float] = None  # User manual price override
    cost_source: str = ""  # BUFF账单加权 / 自填成本 / 估算成本
    below_reservation_price: bool = False
    reservation_reason: str = ""
    deadline_date: str = ""
    deadline_effective_days: float = 0.0
    deadline_missed_by_cooldown: bool = False
    deadline_buyer_cny: float = 0.0
    deadline_seller_cny: float = 0.0
    deadline_reason: str = ""
    batches_deadline: List[PyramidBatch] = field(default_factory=list)

    max_listings_per_item: int = 25
    cached_at: float = 0.0
    # v2.6: wall-clock of the last SUCCESSFUL `fetch_history()` for this item.
    # `cached_at` above only means "last valuation", so it must never be used
    # to decide whether the 30-day curve is still fresh.
    history_fetched_at: float = 0.0

    deadline_below_reservation: bool = False
    pyramid_min_qty: int = 4
    quote_is_placeholder: bool = False
    quote_source: str = ""
    reservation_floor_cny: float = 0.0
    restored_from_cache: bool = False
    watch_is_display_only: bool = False
    # In-memory comparison only. Never a source for batches, cache or trading.
    unrestricted_t14_cny: float = 0.0

    def live_quote(self, ttl_sec: float) -> bool:
        """An unlabelled in-memory order book is allowed for direct engine valuations."""
        source = getattr(self, "quote_source", "")
        metrics = getattr(self, "metrics", None)
        ask1 = float(getattr(metrics, "ask1_cny", 0.0) or 0.0)
        return (
            (source == "orderbook" or (not source and not getattr(self, "restored_from_cache", False)))
            and not getattr(self, "quote_is_placeholder", False)
            and not getattr(self, "watch_is_display_only", False)
            and not getattr(self, "halted_by_circuit_breaker", False)
            and not getattr(self, "below_reservation_price", False)
            and math.isfinite(ask1) and ask1 > 0
            and ItemValuation.trade_quote_is_fresh(self, ttl_sec, require_timestamp=True)
        )

    def trade_quote_is_fresh(self, ttl_sec: float, *, require_timestamp: bool = False) -> bool:
        """Only an in-memory valuation can omit its timestamp unless require_timestamp=True."""
        raw_ts = getattr(self, "cached_at", 0.0)
        if isinstance(raw_ts, bool):
            return False
        if raw_ts == 0 and not require_timestamp and not getattr(self, "restored_from_cache", False):
            return True
        try:
            stamp = float(raw_ts)
            return math.isfinite(stamp) and stamp > 0 and -300 <= time.time() - stamp <= ttl_sec
        except (ValueError, TypeError, OverflowError):
            return False

    def override_allowed(self, config_floor_cny: float = 0.0) -> bool:
        if (self.quote_is_placeholder or self.halted_by_circuit_breaker
                or not math.isfinite(self.metrics.ask1_cny) or self.metrics.ask1_cny <= 0):
            return False
        if not (self.override_buyer_cny and self.override_buyer_cny > 0):
            return False
        attainable = SteamFeeCalculator.buyer_yuan_to_seller(self.override_buyer_cny)[2]
        floor = max(float(self.reservation_floor_cny or 0.0), float(config_floor_cny or 0.0))
        return attainable >= floor if floor > 0 else not self.below_reservation_price

    def reservation_blocks(self, strategy: str) -> bool:
        return self.below_reservation_price or (
            strategy.upper() == "DEADLINE" and self.deadline_below_reservation
        )

    def _raw_active_batches(
        self, strategy: str, enable_pyramid: bool
    ) -> List[PyramidBatch]:
        if not valid_sell_inventory(self.group.app_id, self.group.context_id):
            return []
        cap = max(1, int(getattr(self, "max_listings_per_item", 25) or 25))
        # A valuation may outlive a cooldown or inventory transition.
        locked = set(map(str, self.group.cooldown_asset_ids)) | set(map(str, self.group.trade_protected_asset_ids))
        assets = [a for a in self.group.asset_ids[:cap] if a and str(a) not in locked]
        if not assets:
            return []
        if self.override_buyer_cny and self.override_buyer_cny > 0:
            s_cents, s_yuan, b_yuan = SteamFeeCalculator.buyer_yuan_to_seller(
                self.override_buyer_cny
            )
            return [
                PyramidBatch(
                    tier_index=1,
                    asset_ids=assets,
                    buyer_pays_cny=b_yuan,
                    seller_receives_cny=s_yuan,
                    seller_receives_cents=s_cents,
                    tier_note="手动指定挂单价",
                )
            ]
        st = strategy.upper()
        if st == "DEADLINE" and (self.deadline_date or self.batches_deadline):
            raw_batches = self.batches_deadline
        elif st == "T14":
            raw_batches = self.batches_t14
        else:
            raw_batches = self.batches_t1
        capped_batches = []
        available = set(assets)
        remaining = cap
        for batch in raw_batches:
            asset_ids = [aid for aid in batch.asset_ids if aid in available][:remaining]
            if asset_ids:
                capped_batches.append(dataclasses.replace(batch, asset_ids=asset_ids))
                remaining -= len(asset_ids)
                if remaining == 0:
                    break
        raw_batches = capped_batches
        if not enable_pyramid and raw_batches:
            b0 = raw_batches[0]
            all_ids = [aid for b in raw_batches for aid in b.asset_ids]
            return [
                PyramidBatch(
                    tier_index=1,
                    asset_ids=all_ids,
                    buyer_pays_cny=b0.buyer_pays_cny,
                    seller_receives_cny=b0.seller_receives_cny,
                    seller_receives_cents=b0.seller_receives_cents,
                    tier_note="单档基准价(100%)",
                )
            ]
        return raw_batches

    def get_reference_batches(
        self, strategy: str, enable_pyramid: bool
    ) -> List[PyramidBatch]:
        """Batches for display only; ignores the reservation-price guard."""
        return self._raw_active_batches(strategy, enable_pyramid)

    def get_active_batches(
        self, strategy: str, enable_pyramid: bool, reservation_floor_cny: float = 0.0
    ) -> List[PyramidBatch]:
        if (self.quote_is_placeholder or self.halted_by_circuit_breaker
                or not math.isfinite(self.metrics.ask1_cny) or self.metrics.ask1_cny <= 0):
            return []
        if self.override_buyer_cny and self.override_buyer_cny > 0:
            if not self.override_allowed(reservation_floor_cny):
                return []
        elif self.reservation_blocks(strategy):
            return []
        batches = self._raw_active_batches(strategy, enable_pyramid)
        floor = max(self.reservation_floor_cny, reservation_floor_cny)
        if floor > 0 and any(b.buyer_pays_cny < floor for b in batches):
            return []
        return batches

    def get_unit_buyer_price(self, strategy: str) -> float:
        if self.override_buyer_cny and self.override_buyer_cny > 0:
            return SteamFeeCalculator.buyer_yuan_to_seller(self.override_buyer_cny)[2]
        st = strategy.upper()
        if st == "DEADLINE" and self.deadline_buyer_cny > 0:
            return self.deadline_buyer_cny
        return self.t14_buyer_cny if st == "T14" else self.t1_buyer_cny

    def get_unit_seller_net(self, strategy: str, enable_pyramid: bool) -> float:
        batches = self.get_active_batches(strategy, enable_pyramid)
        total_q = sum(len(b.asset_ids) for b in batches)
        if total_q <= 0:
            st = strategy.upper()
            if st == "DEADLINE" and self.deadline_seller_cny > 0:
                return self.deadline_seller_cny
            return self.t14_seller_cny if st == "T14" else self.t1_seller_cny
        total_net = sum(b.seller_receives_cny * len(b.asset_ids) for b in batches)
        return total_net / total_q

    def get_total_seller_net(self, strategy: str, enable_pyramid: bool) -> float:
        batches = self.get_active_batches(strategy, enable_pyramid)
        return sum(b.seller_receives_cny * len(b.asset_ids) for b in batches)

    def get_discount_ratio_10(self, strategy: str, enable_pyramid: bool) -> float:
        """
        Returns discount ratio in Chinese '几折' format (e.g. 7.85 means 7.85折,
        cost / net_balance * 10). Lower means better balance conversion!
        """
        unit_net = self.get_unit_seller_net(strategy, enable_pyramid)
        cost = self.group.unit_buy_cost_cny
        if unit_net <= 0 or cost <= 0:
            return 0.0
        return (cost / unit_net) * 10.0

    # -- v1.7 inventory snapshot serialization -----------------------------
    def to_cache_dict(self) -> Dict[str, Any]:
        """Serialize this valuation for `inventory_cache.json`.

        Only the derived price levels / batches are stored; the asset ids come
        from the live inventory so a sold or newly bought asset is reflected
        without re-querying the market.
        """
        return {
            "cached_at": (float(self.cached_at) if self.restored_from_cache or self.cached_at > 0
                          else float(time.time())),
            # Never fall back to `time.time()` here: 0.0 means "unknown / never
            # fetched" and must stay 0.0 so the next sync re-pulls the curve.
            "history_fetched_at": float(self.history_fetched_at or 0.0),
            "max_listings_per_item": int(self.max_listings_per_item or 25),
            "cn_name": self.group.market_name_cn,
            "item_type": self.group.item_type,
            "is_commodity": bool(self.group.is_commodity),
            "unit_buy_cost_cny": round(float(self.group.unit_buy_cost_cny), 2),
            "cooldown_until": self.group.cooldown_until,
            "cooldown_remaining_days": float(self.group.cooldown_remaining_days or 0.0),
            "cooldown_is_estimated": bool(self.group.cooldown_is_estimated),
            "trade_protected_assets": [
                str(a) for a in self.group.trade_protected_asset_ids
            ],
            "metrics": self.metrics.to_cache_dict(),
            "t1_buyer_cny": self.t1_buyer_cny,
            "t1_seller_cny": self.t1_seller_cny,
            "t1_reason": self.t1_reason,
            "t14_buyer_cny": self.t14_buyer_cny,
            "t14_seller_cny": self.t14_seller_cny,
            "t14_reason": self.t14_reason,
            "quote_is_placeholder": self.quote_is_placeholder,
            "quote_source": self.quote_source,
            "reservation_floor_cny": self.reservation_floor_cny,
            "halted_by_circuit_breaker": bool(self.halted_by_circuit_breaker),
            "halt_reason": self.halt_reason,
            "cost_source": self.cost_source,
            "effective_cost_cny": self.effective_cost_cny,
            "cost_is_estimated": bool(self.cost_is_estimated),
            "below_reservation_price": bool(self.below_reservation_price),
            "reservation_reason": self.reservation_reason,
            "batches_t1": self._batch_specs(self.batches_t1),
            "batches_t14": self._batch_specs(self.batches_t14),
            "target_sell_by_date": self.group.target_sell_by_date,
            "deadline_date": self.deadline_date,
            "deadline_effective_days": self.deadline_effective_days,
            "deadline_missed_by_cooldown": bool(self.deadline_missed_by_cooldown),
            "deadline_buyer_cny": self.deadline_buyer_cny,
            "deadline_seller_cny": self.deadline_seller_cny,
            "deadline_reason": self.deadline_reason,
            "deadline_below_reservation": self.deadline_below_reservation,
            "pyramid_min_qty": self.pyramid_min_qty,
            "batches_deadline": self._batch_specs(self.batches_deadline),
        }

    @staticmethod
    def _batch_specs(batches: List["PyramidBatch"]) -> List[Dict[str, Any]]:
        return [
            {
                "tier": int(b.tier_index),
                "count": len(b.asset_ids),
                "buyer": float(b.buyer_pays_cny),
                "seller": float(b.seller_receives_cny),
                "seller_cents": int(b.seller_receives_cents),
                "note": str(b.tier_note),
            }
            for b in batches
        ]

    @staticmethod
    def _reslice_batches(
        specs: List[Dict[str, Any]], asset_ids: List[str]
    ) -> List["PyramidBatch"]:
        """Re-allocate cached batch price levels to the current asset list."""
        if not specs or not asset_ids:
            return []
        counts = [max(0, int(s.get("count") or 0)) for s in specs]
        total_w = sum(counts)
        if total_w <= 0:
            counts = [1] * len(specs)
            total_w = len(specs)
        remaining = len(asset_ids)
        cursor = 0
        out: List[PyramidBatch] = []
        for idx, spec in enumerate(specs):
            if remaining <= 0:
                break
            if idx == len(specs) - 1:
                cnt = remaining
            else:
                cnt = min(remaining, max(0, int(round(len(asset_ids) * counts[idx] / total_w))))
            if cnt <= 0 and idx < len(specs) - 1:
                continue
            buyer_val = float(spec.get("buyer") or 0.0)
            seller_val = float(spec.get("seller") or 0.0)
            seller_cents = int(spec.get("seller_cents") or 0)
            if buyer_val > 0:
                seller_cents, seller_val, buyer_val = SteamFeeCalculator.buyer_yuan_to_seller(
                    buyer_val
                )
            out.append(
                PyramidBatch(
                    tier_index=int(spec.get("tier") or idx + 1),
                    asset_ids=asset_ids[cursor : cursor + cnt],
                    buyer_pays_cny=buyer_val,
                    seller_receives_cny=seller_val,
                    seller_receives_cents=seller_cents,
                    tier_note=str(spec.get("note") or ""),
                )
            )
            cursor += cnt
            remaining -= cnt
        return out

    @classmethod
    def from_cache_dict(
        cls, data: Dict[str, Any], group: InventoryGroup
    ) -> "ItemValuation":
        """Restore a cached valuation onto a *fresh* InventoryGroup.

        `group` already carries the current asset ids / cooldown split /
        self-use flag, so a sold or unfrozen asset is applied immediately.
        """
        cached_cost = float(data.get("unit_buy_cost_cny") or 0.0)
        if group.unit_buy_cost_cny <= 0 and cached_cost > 0:
            group.unit_buy_cost_cny = cached_cost
        metrics = MarketMetrics.from_cache_dict(data.get("metrics") or {})
        cap = max(1, int(data.get("max_listings_per_item") or 25))
        assets = list(group.asset_ids)[:cap]
        protected = {
            str(a) for a in (data.get("trade_protected_assets") or [])
        }
        if group.trade_protected_asset_ids:
            merged_protected = set(group.trade_protected_asset_ids) | protected
            group.trade_protected_asset_ids = [
                a for a in group.cooldown_asset_ids if a in merged_protected
            ]
        else:
            group.trade_protected_asset_ids = [
                a for a in group.cooldown_asset_ids if a in protected
            ]
        if group.unit_buy_cost_cny > 0:
            effective_cost = group.unit_buy_cost_cny
            cost_is_estimated = False
        else:
            effective_cost = float(data.get("effective_cost_cny") or 0.0)
            cost_is_estimated = bool(data.get("cost_is_estimated", True))
        t1_b = float(data.get("t1_buyer_cny") or 0.0)
        t1_s = float(data.get("t1_seller_cny") or 0.0)
        if t1_b > 0:
            _, t1_s, t1_b = SteamFeeCalculator.buyer_yuan_to_seller(t1_b)
        t14_b = float(data.get("t14_buyer_cny") or 0.0)
        t14_s = float(data.get("t14_seller_cny") or 0.0)
        if t14_b > 0:
            _, t14_s, t14_b = SteamFeeCalculator.buyer_yuan_to_seller(t14_b)
        if metrics.limit_upside:
            t14_s, t14_b = t1_s, t1_b
        dl_b = float(data.get("deadline_buyer_cny") or t1_b or 0.0)
        dl_s = float(data.get("deadline_seller_cny") or t1_s or 0.0)
        # Pre-v3.4 plans can contain the old 88% cliff. They cannot become
        # executable before the backend recomputes the deadline in local time.
        legacy_deadline = bool(data.get("deadline_date")) and "history_status" not in (data.get("metrics") or {})
        if legacy_deadline:
            dl_b = dl_s = 0.0
        if dl_b > 0:
            _, dl_s, dl_b = SteamFeeCalculator.buyer_yuan_to_seller(dl_b)
        min_qty = int(data.get("pyramid_min_qty") or 4)

        def restore_batches(key: str, base: float, horizon: str) -> List[PyramidBatch]:
            specs = data.get(key) or []
            # Proportional reslicing can leave the last unit at the highest premium.
            # Regenerate from the original base whenever the executable size changes.
            if metrics.limit_upside or sum(int(row.get("count") or 0) for row in specs) != len(assets):
                return build_pyramid_batches(group, base, metrics, horizon, cap, min_qty)
            return cls._reslice_batches(specs, assets)

        return cls(
            group=group,
            pyramid_min_qty=min_qty,
            deadline_below_reservation=bool(data.get("deadline_below_reservation")),
            metrics=metrics,
            t1_buyer_cny=t1_b,
            t1_seller_cny=t1_s,
            t1_reason=str(data.get("t1_reason") or ""),
            t14_buyer_cny=t14_b,
            t14_seller_cny=t14_s,
            t14_reason=metrics.upside_limit_reason if metrics.limit_upside else str(data.get("t14_reason") or ""),
            quote_is_placeholder=bool(data.get("quote_is_placeholder") or data.get("currency_verified") is False),
            quote_source=str(data.get("quote_source") or ""),
            reservation_floor_cny=float(data.get("reservation_floor_cny") or 0.0),
            restored_from_cache=True,
            halted_by_circuit_breaker=bool(data.get("halted_by_circuit_breaker")),
            halt_reason=str(data.get("halt_reason") or ""),
            effective_cost_cny=effective_cost,
            cost_is_estimated=cost_is_estimated,
            max_listings_per_item=cap,
            cached_at=float(data.get("cached_at") or 0.0),
            history_fetched_at=float(data.get("history_fetched_at") or 0.0),
            batches_t1=restore_batches("batches_t1", t1_b, "T1"),
            batches_t14=restore_batches("batches_t14", t14_b, "T14"),
            cost_source=str(data.get("cost_source") or ""),
            below_reservation_price=bool(data.get("below_reservation_price")),
            reservation_reason=str(data.get("reservation_reason") or ""),
            deadline_date=str(data.get("deadline_date") or ""),
            deadline_effective_days=float(data.get("deadline_effective_days") or 0.0),
            deadline_missed_by_cooldown=bool(data.get("deadline_missed_by_cooldown")),
            deadline_buyer_cny=dl_b,
            deadline_seller_cny=dl_s,
            deadline_reason="待重新计算截止日价格" if legacy_deadline else str(data.get("deadline_reason") or ""),
            # Deadline plans are recomputed against local time by the engine.
            # Until then a changed quantity uses only the cached deadline base.
            batches_deadline=[] if legacy_deadline else (
                cls._reslice_batches(data.get("batches_deadline") or [], assets)
                if sum(int(row.get("count") or 0) for row in data.get("batches_deadline") or []) == len(assets)
                else build_pyramid_batches(group, dl_b, metrics, "T1", cap, cap + 1)
            ),
        )

    def get_forecast_summary(self) -> Dict[str, float]:
        """T+1 / T+14 net-proceeds forecast for held and cooldown units.

        The active batches intentionally only cover `group.asset_ids`
        (marketable assets).  Cooldown assets therefore use the engine's
        per-unit T+1/T+14 seller net directly; they never enter a sell queue.
        """
        unit_t1 = round(float(self.t1_seller_cny or 0.0), 2)
        unit_t14 = round(float(self.t14_seller_cny or 0.0), 2)
        cooldown_qty = int(self.group.cooldown_quantity)
        total_qty = int(self.group.quantity)
        cost = float(
            self.effective_cost_cny or self.group.unit_buy_cost_cny or 0.0
        )

        def _discount(unit_net: float) -> float:
            if unit_net <= 0 or cost <= 0:
                return 0.0
            return round((cost / unit_net) * 10.0, 2)

        unit_dl = round(float(self.deadline_seller_cny or unit_t1 or 0.0), 2)
        return {
            "forecastUnitT1Net": unit_t1,
            "forecastUnitT14Net": unit_t14,
            "forecastUnitDeadlineNet": unit_dl,
            "forecastCooldownT1Net": round(unit_t1 * cooldown_qty, 2),
            "forecastCooldownT14Net": round(unit_t14 * cooldown_qty, 2),
            "forecastCooldownDeadlineNet": round(unit_dl * cooldown_qty, 2),
            "forecastTotalT1Net": round(unit_t1 * total_qty, 2),
            "forecastTotalT14Net": round(unit_t14 * total_qty, 2),
            "forecastTotalDeadlineNet": round(unit_dl * total_qty, 2),
            "forecastT1Discount": _discount(unit_t1),
            "forecastT14Discount": _discount(unit_t14),
            "forecastDeadlineDiscount": _discount(unit_dl),
        }


# ---------------------------------------------------------------------------
# Exact Steam 15% Fee Calculator
# ---------------------------------------------------------------------------
class SteamFeeCalculator:
    # Steam CN wallet (currency=23) enforces wallet_fee_minimum = 7 fen (¥0.07)
    # per fee component (Steam 5% + CS2 10%), matching QueryUserBillingInfo.
    DEFAULT_FEE_MINIMUM_CENTS: int = 7
    DEFAULT_STEAM_FEE_RATE: float = 0.05
    DEFAULT_PUBLISHER_FEE_RATE: float = 0.10
    DEFAULT_CURRENCY_INCREMENT_CENTS: int = 1

    @classmethod
    def reset_defaults(cls) -> None:
        cls.DEFAULT_FEE_MINIMUM_CENTS = 7
        cls.DEFAULT_STEAM_FEE_RATE = 0.05
        cls.DEFAULT_PUBLISHER_FEE_RATE = 0.10
        cls.DEFAULT_CURRENCY_INCREMENT_CENTS = 1

    @classmethod
    def get_fee_config(cls) -> Dict[str, Any]:
        return {
            "feeMinCents": int(cls.DEFAULT_FEE_MINIMUM_CENTS),
            "steamFeeRate": float(cls.DEFAULT_STEAM_FEE_RATE),
            "publisherFeeRate": float(cls.DEFAULT_PUBLISHER_FEE_RATE),
            "currencyIncrementCents": int(cls.DEFAULT_CURRENCY_INCREMENT_CENTS),
        }

    @classmethod
    def configure_from_wallet_info(cls, wallet_info: Optional[Dict[str, Any]]) -> None:
        if not isinstance(wallet_info, dict):
            return
        try:
            raw_min = int(
                wallet_info.get("wallet_fee_minimum")
                or wallet_info.get("wallet_market_minimum")
                or 0
            )
            if raw_min >= 1:
                cls.DEFAULT_FEE_MINIMUM_CENTS = raw_min
        except (TypeError, ValueError):
            pass
        try:
            raw_inc = int(wallet_info.get("wallet_currency_increment") or 0)
            if raw_inc >= 1:
                cls.DEFAULT_CURRENCY_INCREMENT_CENTS = raw_inc
        except (TypeError, ValueError):
            pass
        try:
            raw_steam = float(wallet_info.get("wallet_fee_percent") or 0.0)
            if 0.0 < raw_steam < 1.0:
                cls.DEFAULT_STEAM_FEE_RATE = raw_steam
        except (TypeError, ValueError):
            pass
        try:
            raw_pub = float(
                wallet_info.get("wallet_publisher_fee_percent_default") or 0.0
            )
            if 0.0 < raw_pub < 1.0:
                cls.DEFAULT_PUBLISHER_FEE_RATE = raw_pub
        except (TypeError, ValueError):
            pass

    @classmethod
    def seller_to_buyer_cents(
        cls, seller_cents: int, fee_min_cents: Optional[int] = None
    ) -> int:
        floor_c = max(
            1,
            int(
                cls.DEFAULT_FEE_MINIMUM_CENTS
                if fee_min_cents is None
                else fee_min_cents
            ),
        )
        inc = max(1, int(cls.DEFAULT_CURRENCY_INCREMENT_CENTS))
        base = max(floor_c, int(seller_cents))
        if inc > 1:
            base = int(math.ceil(base / inc)) * inc
        valve_fee = max(floor_c, int(math.floor(base * cls.DEFAULT_STEAM_FEE_RATE)))
        cs2_fee = max(floor_c, int(math.floor(base * cls.DEFAULT_PUBLISHER_FEE_RATE)))
        if inc > 1:
            valve_fee = max(floor_c, int(math.floor(valve_fee / inc + 0.5)) * inc)
            cs2_fee = max(floor_c, int(math.floor(cs2_fee / inc + 0.5)) * inc)
        return base + valve_fee + cs2_fee

    @classmethod
    def min_buyer_cents(cls, fee_min_cents: Optional[int] = None) -> int:
        floor_c = max(1, int(cls.DEFAULT_FEE_MINIMUM_CENTS if fee_min_cents is None else fee_min_cents))
        return cls.seller_to_buyer_cents(floor_c, fee_min_cents=floor_c)

    @classmethod
    def min_buyer_cny(cls, fee_min_cents: Optional[int] = None) -> float:
        return cls.min_buyer_cents(fee_min_cents) / 100.0

    @classmethod
    def buyer_to_seller_cents(
        cls, target_buyer_cents: int, fee_min_cents: Optional[int] = None
    ) -> Tuple[int, int]:
        floor_c = max(
            1,
            int(
                cls.DEFAULT_FEE_MINIMUM_CENTS
                if fee_min_cents is None
                else fee_min_cents
            ),
        )
        target_buyer_cents = max(1, int(target_buyer_cents))
        inc = max(1, int(cls.DEFAULT_CURRENCY_INCREMENT_CENTS))
        # Search in whole currency steps, including the lower bound.
        lo = (floor_c + inc - 1) // inc
        best_seller = lo * inc
        min_buyer = cls.seller_to_buyer_cents(best_seller, fee_min_cents=floor_c)
        if target_buyer_cents <= min_buyer:
            return best_seller, min_buyer

        hi = (target_buyer_cents - 2 * floor_c) // inc
        while lo <= hi:
            step = (lo + hi) // 2
            mid = step * inc
            b = cls.seller_to_buyer_cents(mid, fee_min_cents=floor_c)
            if b <= target_buyer_cents:
                best_seller = mid
                lo = step + 1
            else:
                hi = step - 1
        return best_seller, cls.seller_to_buyer_cents(
            best_seller, fee_min_cents=floor_c
        )

    @classmethod
    def attainable_buyer_at_least(cls, minimum_cents: int) -> int:
        """First attainable buyer price at or above a markdown limit, in cents."""
        seller, buyer = cls.buyer_to_seller_cents(minimum_cents)
        if buyer < minimum_cents:
            return cls.seller_to_buyer_cents(seller + cls.DEFAULT_CURRENCY_INCREMENT_CENTS)
        return buyer

    @classmethod
    def buyer_yuan_to_seller(
        cls, buyer_yuan: float, fee_min_cents: Optional[int] = None
    ) -> Tuple[int, float, float]:
        try:
            val = float(buyer_yuan)
        except (TypeError, ValueError):
            raise ValueError(f"buyer_yuan must be finite and > 0, got {buyer_yuan!r}")
        if not (math.isfinite(val) and val > 0.0):
            raise ValueError(f"buyer_yuan must be finite and > 0, got {buyer_yuan!r}")
        target_cents = max(1, int(round(val * 100)))
        seller_cents, actual_buyer_cents = cls.buyer_to_seller_cents(
            target_cents, fee_min_cents=fee_min_cents
        )
        return seller_cents, seller_cents / 100.0, actual_buyer_cents / 100.0


# ---------------------------------------------------------------------------
# Persistence Manager (Config & Excluded Self-Use Items)
# ---------------------------------------------------------------------------


def build_pyramid_batches(
    group: InventoryGroup, base_buyer: float, metrics: MarketMetrics,
    horizon: str, cap: int, min_qty: int,
) -> List[PyramidBatch]:
    """Allocate live and restored inventory with identical price and quantity rules."""
    assets = group.asset_ids[: max(1, int(cap or 25))]
    tot = len(assets)
    if tot == 0 or base_buyer <= 0:
        return []
    if tot < min_qty or metrics.limit_upside:
        sc, sy, by = SteamFeeCalculator.buyer_yuan_to_seller(base_buyer)
        return [PyramidBatch(1, assets, by, sy, sc, "单档基准价(100%)")]

    if str(horizon or "T14").upper() == "T1":
        if metrics.regime == "BLEED":
            sc, sy, by = SteamFeeCalculator.buyer_yuan_to_seller(base_buyer)
            return [PyramidBatch(1, assets, by, sy, sc, "T+1阴跌快出单档(100%)")]
        if metrics.is_pump_alert or metrics.regime == "RALLY":
            specs = [
                (0.50, 1.00, "T+1阶梯1-主力快出(50%)"),
                (0.30, 1.015, "T+1阶梯2-顺势微溢(+1.5%)"),
                (0.20, 1.03, "T+1阶梯3-晚间波峰(+3%)"),
            ]
        else:
            specs = [
                (0.65, 1.00, "T+1阶梯1-主力快出(65%)"),
                (0.35, 1.015, "T+1阶梯2-晚间小波峰(+1.5%)"),
            ]
    elif metrics.is_pump_alert or metrics.regime == "RALLY":
        specs = [
            (0.25, 1.00, "阶梯1-基准探路(25%)"),
            (0.25, 1.04, "阶梯2-波段加速(+4%)"),
            (0.20, 1.09, "阶梯3-主升浪卡位(+9%)"),
            (0.15, 1.16, "阶梯4-突破溢价(+16%)"),
            (0.15, 1.28, "阶梯5-防绝版天价(+28%)"),
        ]
    elif metrics.regime == "BLEED":
        specs = [
            (0.60, 1.00, "阶梯1-阴跌主力快出(60%)"),
            (0.25, 1.01, "阶梯2-晚间波峰(+1%)"),
            (0.15, 1.02, "阶梯3-小幅脉冲(+2%)"),
        ]
    else:
        specs = [
            (0.35, 1.00, "阶梯1-基准主力(35%)"),
            (0.30, 1.025, "阶梯2-次档卡位(+2.5%)"),
            (0.20, 1.06, "阶梯3-周末波峰(+6%)"),
            (0.15, 1.12, "阶梯4-脉冲摸高(+12%)"),
        ]

    res: List[PyramidBatch] = []
    cur = 0
    for idx, (w, m, note) in enumerate(specs, start=1):
        if cur >= tot:
            break
        cnt = (tot - cur) if idx == len(specs) else min(tot - cur, max(1, int(round(tot * w))))
        sub = assets[cur : cur + cnt]
        cur += cnt
        tb = max(base_buyer + (idx - 1) * 0.01, round(base_buyer * m, 2))
        sc, sy, by = SteamFeeCalculator.buyer_yuan_to_seller(tb)
        if res and sc == res[-1].seller_receives_cents:
            res[-1].asset_ids.extend(sub)
        else:
            res.append(PyramidBatch(idx, sub, by, sy, sc, note))
    return res
