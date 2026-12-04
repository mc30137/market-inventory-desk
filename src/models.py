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
import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, NewType, Optional, Tuple

SellerCents = NewType("SellerCents", int)
BuyerCents = NewType("BuyerCents", int)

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
    market_cache_ttl_sec: int = 21600  # 6h reuse for 30-day history curves
    orderbook_breaker_cooldown_sec: float = 600.0
    history_breaker_cooldown_sec: float = 600.0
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


@dataclass
class PricePoint:
    timestamp: dt.datetime
    price_cny: float
    volume: int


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

    # -- v1.7 inventory snapshot serialization -----------------------------
    def to_cache_dict(self) -> Dict[str, Any]:
        """Compact JSON-safe dump used by `inventory_cache.json`."""
        data: Dict[str, Any] = {}
        for f in dataclasses.fields(self):
            if f.name == "history":
                data["history"] = [
                    {
                        "ts": p.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                        "price": round(float(p.price_cny), 4),
                        "volume": int(p.volume),
                    }
                    for p in self.history[-400:]
                ]
            elif f.name == "tiers":
                continue  # order walls are only needed for the live evaluation
            else:
                data[f.name] = getattr(self, f.name)
        return data

    @classmethod
    def from_cache_dict(cls, data: Dict[str, Any]) -> "MarketMetrics":
        kwargs: Dict[str, Any] = {}
        for f in dataclasses.fields(cls):
            if f.name in ("history", "tiers"):
                continue
            value = data.get(f.name)
            if value is None:
                value = f.default if f.default is not dataclasses.MISSING else 0.0
            kwargs[f.name] = value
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
    message: str = ""
    seller_cents: int = 0
    buyer_cny: float = 0.0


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

    def _raw_active_batches(
        self, strategy: str, enable_pyramid: bool
    ) -> List[PyramidBatch]:
        if self.override_buyer_cny and self.override_buyer_cny > 0:
            s_cents, s_yuan, b_yuan = SteamFeeCalculator.buyer_yuan_to_seller(
                self.override_buyer_cny
            )
            return [
                PyramidBatch(
                    tier_index=1,
                    asset_ids=self.group.asset_ids,
                    buyer_pays_cny=b_yuan,
                    seller_receives_cny=s_yuan,
                    seller_receives_cents=s_cents,
                    tier_note="手动指定挂单价",
                )
            ]
        st = strategy.upper()
        if st == "DEADLINE" and self.batches_deadline:
            raw_batches = self.batches_deadline
        elif st == "T14":
            raw_batches = self.batches_t14
        else:
            raw_batches = self.batches_t1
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

    def get_active_batches(self, strategy: str, enable_pyramid: bool) -> List[PyramidBatch]:
        # A market price below the user's reservation floor must never be
        # silently replaced by a fake higher listing.  Manual override wins.
        if self.below_reservation_price and not (
            self.override_buyer_cny and self.override_buyer_cny > 0
        ):
            return []
        return self._raw_active_batches(strategy, enable_pyramid)

    def get_unit_buyer_price(self, strategy: str) -> float:
        if self.override_buyer_cny and self.override_buyer_cny > 0:
            return self.override_buyer_cny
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
            "cached_at": float(time.time()),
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
            out.append(
                PyramidBatch(
                    tier_index=int(spec.get("tier") or idx + 1),
                    asset_ids=asset_ids[cursor : cursor + cnt],
                    buyer_pays_cny=float(spec.get("buyer") or 0.0),
                    seller_receives_cny=float(spec.get("seller") or 0.0),
                    seller_receives_cents=int(spec.get("seller_cents") or 0),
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
        assets = list(group.asset_ids)
        protected = {
            str(a) for a in (data.get("trade_protected_assets") or [])
        }
        group.trade_protected_asset_ids = [
            a for a in group.cooldown_asset_ids if a in protected
        ]
        if group.unit_buy_cost_cny > 0:
            effective_cost = group.unit_buy_cost_cny
            cost_is_estimated = False
        else:
            effective_cost = float(data.get("effective_cost_cny") or 0.0)
            cost_is_estimated = bool(data.get("cost_is_estimated", True))
        return cls(
            group=group,
            metrics=metrics,
            t1_buyer_cny=float(data.get("t1_buyer_cny") or 0.0),
            t1_seller_cny=float(data.get("t1_seller_cny") or 0.0),
            t1_reason=str(data.get("t1_reason") or ""),
            t14_buyer_cny=float(data.get("t14_buyer_cny") or 0.0),
            t14_seller_cny=float(data.get("t14_seller_cny") or 0.0),
            t14_reason=str(data.get("t14_reason") or ""),
            halted_by_circuit_breaker=bool(data.get("halted_by_circuit_breaker")),
            halt_reason=str(data.get("halt_reason") or ""),
            effective_cost_cny=effective_cost,
            cost_is_estimated=cost_is_estimated,
            batches_t1=cls._reslice_batches(data.get("batches_t1") or [], assets),
            batches_t14=cls._reslice_batches(data.get("batches_t14") or [], assets),
            cost_source=str(data.get("cost_source") or ""),
            below_reservation_price=bool(data.get("below_reservation_price")),
            reservation_reason=str(data.get("reservation_reason") or ""),
            deadline_date=str(data.get("deadline_date") or ""),
            deadline_effective_days=float(data.get("deadline_effective_days") or 0.0),
            deadline_missed_by_cooldown=bool(data.get("deadline_missed_by_cooldown")),
            deadline_buyer_cny=float(data.get("deadline_buyer_cny") or data.get("t1_buyer_cny") or 0.0),
            deadline_seller_cny=float(data.get("deadline_seller_cny") or data.get("t1_seller_cny") or 0.0),
            deadline_reason=str(data.get("deadline_reason") or ""),
            batches_deadline=cls._reslice_batches(
                data.get("batches_deadline") or data.get("batches_t1") or [], assets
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
    @staticmethod
    def seller_to_buyer_cents(seller_cents: int) -> int:
        seller_cents = max(1, int(seller_cents))
        valve_fee = max(1, int(math.floor(seller_cents * 0.05)))
        cs2_fee = max(1, int(math.floor(seller_cents * 0.10)))
        return seller_cents + valve_fee + cs2_fee

    @classmethod
    def buyer_to_seller_cents(cls, target_buyer_cents: int) -> Tuple[int, int]:
        target_buyer_cents = max(3, int(target_buyer_cents))
        est_seller = max(1, int(target_buyer_cents / 1.15) - 2)
        best_seller = est_seller
        best_buyer = cls.seller_to_buyer_cents(est_seller)

        for cand in range(est_seller, est_seller + 10):
            b_cents = cls.seller_to_buyer_cents(cand)
            if b_cents <= target_buyer_cents:
                best_seller = cand
                best_buyer = b_cents
            else:
                break
        return best_seller, best_buyer

    @classmethod
    def buyer_yuan_to_seller(cls, buyer_yuan: float) -> Tuple[int, float, float]:
        target_cents = max(3, int(round(buyer_yuan * 100)))
        seller_cents, actual_buyer_cents = cls.buyer_to_seller_cents(target_cents)
        return seller_cents, seller_cents / 100.0, actual_buyer_cents / 100.0


# ---------------------------------------------------------------------------
# Persistence Manager (Config & Excluded Self-Use Items)
# ---------------------------------------------------------------------------
