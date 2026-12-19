#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Dual-Horizon Pricing Engine (T+1 / T+14) & 4-State Regime Detector (src/pricing.py)
===================================================================================
Implements velocity-scaled Order Wall targeting, AetherSwap gap jumping,
4-state market regime classification (BLEED / RALLY / CRASH_REBOUND / RANGE),
Flash-Pump Circuit Breaker, and Pyramid Tiered Listing generation.
"""

from __future__ import annotations

import datetime as dt
import math
import time
from itertools import groupby
from typing import Any, Dict, List, Optional, Tuple

from src.models import (
    GAP_THRESHOLDS,
    build_pyramid_batches,
    weighted_median_price,
    AppConfig,
    InventoryGroup,
    ItemValuation,
    MarketMetrics,
    OrderTier,
    PricePoint,
    PyramidBatch,
    SteamFeeCalculator,
)

# Legacy floor for callers using a one-cent fee minimum.
STEAM_ABS_MIN_BUYER_CNY = 0.03


def _finite_pos(val: Any) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return 0.0
    return f if (math.isfinite(f) and f > 0.0) else 0.0


def _to_utc_naive(ts: dt.datetime) -> dt.datetime:
    if ts.tzinfo is not None:
        return ts.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return ts


class PricingBaselineV34:
    """Shared v3.4 baseline. Keep replay on this version when live policies evolve."""
    def __init__(self, config: AppConfig):
        self.config = config

    def _history_status(
        self, history: List[PricePoint], p7: List[PricePoint], now: dt.datetime, daily_vol: float
    ) -> str:
        """Evidence for extrapolation, not a probability of execution."""
        status = getattr(history, "status", "")
        if status in ("no_trades", "unavailable", "sparse"):
            return status
        if not history:
            return "unavailable"
        # Reuse the liquidity threshold for skipping dust and the minimum
        # number of independent daily buckets needed by the trend fit.
        ages = [(now - _to_utc_naive(p.timestamp)).total_seconds() for p in p7 if p.volume > 0]
        if (daily_vol < 5 or len({int(age // 86400) for age in ages}) < 3
                or min(ages) > self.config.history_stale_tail_sec):
            return "sparse"
        return "sufficient"

    @staticmethod
    def _vwap(pts: List[PricePoint]) -> float:
        vol = sum(p.volume for p in pts)
        if vol <= 0:
            return sum(p.price_cny for p in pts) / len(pts) if pts else 0.0
        return sum(p.price_cny * p.volume for p in pts) / vol

    @staticmethod
    def _filter_price_outliers(
        pts: List[PricePoint], anchor: float
    ) -> List[PricePoint]:
        """Drop obvious bad prints (e.g. ¥333 for a ¥0.21 skin).

        Steam's price history occasionally contains single-unit mispriced
        sales that are hundreds of times above the live ask.  They would
        otherwise dominate the volume-weighted averages and trigger a fake
        "crash rebound" regime.
        """
        if not pts or anchor <= 0:
            return pts
        lo = anchor * 0.25
        hi = anchor * 3.5
        return [p for p in pts if lo <= p.price_cny <= hi]

    @staticmethod
    def _percentile(pts: List[PricePoint], q: float, trim_top: float = 0.05) -> float:
        if not pts:
            return 0.0
        sp = sorted(pts, key=lambda p: p.price_cny)
        weighted = [(p.price_cny, p.volume) for p in sp if p.volume > 0]
        if not weighted:
            weighted = [(p.price_cny, 1) for p in sp]
        retained = sum(weight for _, weight in weighted) * (1.0 - max(0.0, min(1.0, trim_top)))
        target = retained * max(0.0, min(1.0, q))
        cumulative = 0.0
        for price, weight in weighted:
            cumulative += min(weight, retained - cumulative)
            if cumulative >= target:
                return price
        return weighted[-1][0]

    @staticmethod
    def _linreg_7d(pts: List[PricePoint], now_ts: dt.datetime) -> Tuple[float, float]:
        now_ts = _to_utc_naive(now_ts)
        buckets: Dict[int, List[PricePoint]] = {}
        for p in pts:
            d_ago = int((now_ts - _to_utc_naive(p.timestamp)).total_seconds() // 86400)
            if 0 <= d_ago <= 7:
                buckets.setdefault(7 - d_ago, []).append(p)
        if len(buckets) < 3:
            return 0.0, 0.0
        xs = sorted(buckets.keys())
        ys = [PricingBaselineV34._vwap(buckets[x]) for x in xs]
        n = len(xs)
        mx = sum(xs) / n
        my = sum(ys) / n
        if my <= 0:
            return 0.0, 0.0
        sxy = sum((xs[i] - mx) * (ys[i] - my) for i in range(n))
        sxx = sum((xs[i] - mx) ** 2 for i in range(n))
        syy = sum((ys[i] - my) ** 2 for i in range(n))
        if sxx <= 1e-9 or syy <= 1e-9:
            return 0.0, 0.0
        slope = (sxy / sxx) / my
        r2 = (sxy ** 2) / (sxx * syy)
        return slope, max(0.0, min(1.0, r2))

    @staticmethod
    def _daily_vwap_drawdown(
        p14: List[PricePoint], now_ts: dt.datetime, d_vol: float
    ) -> Tuple[float, float]:
        """Compute 14-day max drawdown and post-peak trough using daily VWAPs.

        Using daily VWAPs (and filtering ultra-low-volume outlier days when
        average daily volume >= 20) prevents 1-2 unit price spikes from
        triggering false CRASH_REBOUND classifications. Falls back to
        timestamp-grouped scanning when fewer than 2 daily buckets exist.
        """
        if not p14:
            return 0.0, 0.0
        now_ts = _to_utc_naive(now_ts)
        buckets: Dict[int, List[PricePoint]] = {}
        for p in p14:
            d_ago = int((now_ts - _to_utc_naive(p.timestamp)).total_seconds() // 86400)
            if 0 <= d_ago <= 14:
                buckets.setdefault(14 - d_ago, []).append(p)

        if len(buckets) >= 2:
            min_bvol = max(2, int(d_vol * 0.05)) if (d_vol >= 20.0 and len(buckets) > 4) else 0
            daily_prices: List[float] = []
            for day_idx in sorted(buckets):
                pts = buckets[day_idx]
                vol = sum(max(0, int(pt.volume)) for pt in pts)
                if min_bvol > 0 and vol < min_bvol:
                    continue
                daily_prices.append(PricingBaselineV34._vwap(pts))
            if len(daily_prices) >= 2:
                run_peak = dd14 = trough_after_peak = 0.0
                for price in daily_prices:
                    if run_peak > 0:
                        drawdown = (run_peak - price) / run_peak
                        if drawdown > dd14:
                            dd14 = drawdown
                            trough_after_peak = price
                    run_peak = max(run_peak, price)
                return dd14, trough_after_peak

        run_peak = dd14 = trough_after_peak = 0.0
        sorted_p14 = sorted(p14, key=lambda p: _to_utc_naive(p.timestamp))
        for _, prints in groupby(sorted_p14, key=lambda p: _to_utc_naive(p.timestamp)):
            prices = [p.price_cny for p in prints]
            low = min(prices)
            if run_peak > 0:
                drawdown = (run_peak - low) / run_peak
                if drawdown > dd14:
                    dd14 = drawdown
                    trough_after_peak = low
            run_peak = max(run_peak, max(prices))
        return dd14, trough_after_peak

    @staticmethod
    def _gap_threshold(price: float) -> float:
        for ceil_p, abs_t, rel_t in GAP_THRESHOLDS:
            if price < ceil_p:
                return max(abs_t, price * rel_t)
        return max(10.0, price * 0.015)

    def _wall_and_gap(
        self, tiers: List[OrderTier], wall_vol: int, ignore_dust: int
    ) -> Tuple[float, str]:
        if not tiers:
            return 0.0, "无盘口"
        filtered: List[OrderTier] = []
        skipped = 0
        for t in tiers:
            if ignore_dust > 0 and not filtered and t.tier_volume <= 3 and skipped + t.tier_volume <= ignore_dust:
                skipped += t.tier_volume
                continue
            filtered.append(t)
        if not filtered:
            filtered = tiers
            skipped = 0

        wall_t = filtered[-1]
        wall_i = len(filtered) - 1
        for idx, t in enumerate(filtered):
            if (t.cumulative_volume - skipped) >= wall_vol:
                wall_t = t
                wall_i = idx
                break

        chosen = wall_t.price_cny
        reason = f"动态卖单墙(前{wall_vol}件)@¥{wall_t.price_cny:.2f}"
        acc = 0
        for i in range(min(len(filtered) - 1, wall_i + 1)):
            cp = filtered[i].price_cny
            np_ = filtered[i + 1].price_cny
            acc += filtered[i].tier_volume
            if (np_ - cp) >= self._gap_threshold(cp) and acc <= max(ignore_dust * 2, wall_vol // 2):
                chosen = round(np_ - 0.01, 2)
                reason = f"跳过断层(¥{cp:.2f}→¥{np_:.2f}挂¥{chosen:.2f})"
                break
        else:
            if wall_i > 0:
                chosen = round(wall_t.price_cny - 0.01, 2)
                reason = f"卡位卖单墙(前{wall_vol}件)@¥{chosen:.2f}"

        if filtered[-1].cumulative_volume - skipped < wall_vol:
            chosen = min(chosen, round(filtered[0].price_cny * 1.08, 2))
            reason = f"可见深度不足{wall_vol}件，限价¥{chosen:.2f}"
        return max(filtered[0].price_cny, chosen), reason

    def evaluate_item(
        self,
        group: InventoryGroup,
        tiers: List[OrderTier],
        bid1: float,
        history: List[PricePoint],
        ext_cash: Optional[float] = None,
        *, now: Optional[dt.datetime] = None,
    ) -> ItemValuation:
        _min_buyer_cny = SteamFeeCalculator.min_buyer_cny()
        bid1 = _finite_pos(bid1)
        depth = getattr(tiers, "bid1_volume", 0)
        if not (bid1 and bid1 == getattr(tiers, "bid1_cny", None)
                and type(depth) is int and depth > 0):
            depth = 0
        tiers = [t for t in (tiers or []) if _finite_pos(t.price_cny) > 0.0]
        ask1 = _finite_pos(tiers[0].price_cny) if tiers else 0.0
        ext_cash_clean = _finite_pos(ext_cash)
        ext_cash = ext_cash_clean if ext_cash_clean > 0.0 else None
        # PricePoint times and the optional replay clock are UTC. Deadlines are local.
        now_ts = _to_utc_naive(now) if now is not None else dt.datetime.utcnow()

        def in_window(p: PricePoint, seconds: int) -> bool:
            return 0 <= (now_ts - _to_utc_naive(p.timestamp)).total_seconds() <= seconds

        recent = sorted(
            (
                p for p in (history or [])
                if in_window(p, 30 * 86400) and _finite_pos(p.price_cny) > 0.0
            ),
            key=lambda p: _to_utc_naive(p.timestamp),
        )
        # P1-2: Require sufficient 7d sample (>=3 prints and >=3 total volume)
        # before using 7d baseline; otherwise fall back to 30d volume-weighted median.
        baseline_pts = [p for p in recent if in_window(p, 7 * 86400)]
        baseline_vol = sum(max(0, int(p.volume or 0)) for p in baseline_pts)
        recent_vol = sum(max(0, int(p.volume or 0)) for p in recent)
        if not recent:
            anchor = 0.0
        elif len(baseline_pts) >= 3 and (baseline_vol >= 3 or recent_vol == 0):
            anchor = weighted_median_price(baseline_pts)
        else:
            anchor = weighted_median_price(recent)

        p30 = self._filter_price_outliers(recent, anchor)
        p14 = [p for p in p30 if in_window(p, 14 * 86400)]
        p7 = [p for p in p14 if in_window(p, 7 * 86400)]
        p24 = [p for p in p7 if in_window(p, 86400)]

        # P1-1: Long-window-first fallback (vwap_30d -> vwap_14d -> vwap_7d -> vwap_24h),
        # only falling back to live ask1 when ALL 30-day history is empty.
        raw_30d = self._vwap(p30)
        raw_14d = self._vwap(p14)
        raw_7d = self._vwap(p7)
        raw_24h = self._vwap(p24)

        vwap_30d = raw_30d or ask1
        vwap_14d = raw_14d or vwap_30d
        vwap_7d = raw_7d or vwap_14d
        vwap_24h = raw_24h or vwap_7d

        p65_24h = self._percentile(p24 or p7 or p14 or p30, 0.65) or ask1
        p85_14d = self._percentile(p14 or p30, 0.85) or ask1
        p90_14d = self._percentile(p14 or p30, 0.90) or ask1

        d_vol = sum(max(0, p.volume) for p in p7) / 7.0
        ev_pts = [p for p in p7 if (_to_utc_naive(p.timestamp).hour + 8) % 24 in (19, 20, 21, 22, 23, 0, 1)]
        ev_vol = sum(max(0, p.volume) for p in ev_pts) / 7.0 if ev_pts else d_vol * 0.35

        p3h = [p for p in p7 if in_window(p, 3 * 3600)]
        last_3h_vol = float(sum(max(0, p.volume) for p in p3h))
        exp_3h_vol = max(1.0, d_vol * (3.0 / 24.0))

        slope_7d, r2_7d = self._linreg_7d(p7, now_ts)

        dd14, trough_after_peak = self._daily_vwap_drawdown(p14, now_ts, d_vol)
        reb = (ask1 - trough_after_peak) / trough_after_peak if trough_after_peak > 0 else 0.0

        # Flash-Pump Circuit Breaker
        is_pump = False
        pump_notes: List[str] = []
        if recent and not p30:
            is_pump = True
            pump_notes.append("历史成交全部异常，暂停自动上架")
        elif vwap_7d > 0 and (ask1 / vwap_7d) >= 1.15 and last_3h_vol >= 3.8 * exp_3h_vol:
            is_pump = True
            pump_notes.append(
                f"现价突破7日均价+{(ask1/vwap_7d - 1)*100:.1f}%且近3h成交激增{last_3h_vol/exp_3h_vol:.1f}倍"
            )
        elif vwap_7d > 0 and (ask1 / vwap_7d) >= 1.28:
            is_pump = True
            pump_notes.append(f"现价单边暴涨突破7日均价+{(ask1/vwap_7d - 1)*100:.1f}%")

        cross_r: Optional[float] = None
        if ext_cash and ext_cash > 0 and ask1 > 0:
            cross_r = ext_cash / ask1
            if cross_r >= self.config.cross_platform_pump_ratio:
                is_pump = True
                pump_notes.append(f"场外底价(¥{ext_cash:.2f})/Steam达{cross_r:.2f}，场外先行抢筹")

        if (
            (vwap_7d < vwap_30d * 0.985 and slope_7d <= -0.003 and r2_7d >= 0.40)
            or (vwap_7d < vwap_30d * 0.94 and slope_7d <= -0.010)
            or (slope_7d <= -0.008 and r2_7d >= 0.45 and ask1 <= vwap_7d * 1.01)
        ):
            regime, regime_cn = "BLEED", "连续阴跌期"
        elif dd14 >= 0.18 and reb >= 0.06 and slope_7d >= 0.0 and ask1 >= vwap_24h * 0.94:
            regime, regime_cn = "CRASH_REBOUND", "暴跌后反弹"
        elif vwap_7d > vwap_30d * 1.01 and slope_7d >= 0.003 and r2_7d >= 0.35:
            regime, regime_cn = "RALLY", "连续上涨期"
        else:
            regime, regime_cn = "RANGE", "常态震荡期"

        # Use a display-only cost estimate when the user hasn't entered a real
        # purchase price.  Never write it back into `group.unit_buy_cost_cny`,
        # otherwise `save_user_item_prefs()` would persist the estimate as if
        # the user had typed it (the old ¥10 fallback used to poison the
        # whitelist with 10 * 0.70 = ¥7.00 for every item).
        effective_cost = _finite_pos(group.unit_buy_cost_cny)
        cost_is_estimated = False
        if effective_cost <= 0:
            if ext_cash and ext_cash > 0:
                effective_cost = round(ext_cash, 2)
            else:
                effective_cost = round(
                    vwap_7d * self.config.default_assumed_cash_ratio, 2
                )
            cost_is_estimated = True

        metrics = MarketMetrics(
            ask1_cny=ask1,
            bid1_cny=bid1,
            bid1_volume=depth,
            history_status=self._history_status(history, p7, now_ts, d_vol),
            vwap_24h=vwap_24h,
            vwap_7d=vwap_7d,
            vwap_14d=vwap_14d,
            vwap_30d=vwap_30d,
            p65_24h=p65_24h,
            p85_14d=p85_14d,
            p90_14d=p90_14d,
            daily_volume_7d=d_vol,
            evening_peak_volume=ev_vol,
            last_3h_volume=last_3h_vol,
            expected_3h_volume=exp_3h_vol,
            slope_7d_pct_per_day=slope_7d,
            r_squared_7d=r2_7d,
            drawdown_14d_pct=dd14,
            rebound_from_low_pct=reb,
            regime=regime,
            regime_cn=regime_cn,
            is_pump_alert=is_pump,
            pump_reason="；".join(pump_notes),
            external_cash_cny=ext_cash,
            cross_platform_ratio=cross_r,
            history=p30,
            tiers=tiers,
        )

        cap = int(self.config.max_listings_per_item or 25)
        cached_at = float(time.time())
        if ask1 <= 0:
            reason = "缺少实时盘口卖一价，已跳过上架"
            return ItemValuation(
                group=group, metrics=metrics,
                t1_buyer_cny=0.0, t1_seller_cny=0.0, t1_reason=reason,
                t14_buyer_cny=0.0, t14_seller_cny=0.0, t14_reason=reason,
                halted_by_circuit_breaker=False, halt_reason="",
                effective_cost_cny=effective_cost, cost_is_estimated=cost_is_estimated,
                below_reservation_price=True, reservation_reason=reason,
                deadline_reason=reason, max_listings_per_item=cap, cached_at=cached_at,
            )

        # Low-volume markets have too little demand to skip leading listings.
        def dust_base(budget: int) -> int:
            return 0 if d_vol < 5.0 else budget

        live_not_slipping = (vwap_24h <= 0) or (ask1 >= vwap_24h * 0.99)

        if regime == "BLEED":
            w1 = max(1, int(round(ev_vol * 0.10))) if ev_vol > 0 else 1
            p_w1, n_w1 = self._wall_and_gap(tiers, w1, dust_base(max(1, int(w1 * 0.10))))
            t1_cap = ask1 if slope_7d <= -0.015 else round(ask1 * 1.005, 2)
            t1_b = min(p_w1, t1_cap)
            t1_r = f"[阴跌抢跑·稳健快出] {n_w1}，贴近现卖一快出防阴跌砸手里"

            w14 = max(2, int(round(ev_vol * 0.25))) if ev_vol > 0 else 2
            p_w14, _ = self._wall_and_gap(tiers, w14, dust_base(3))
            t14_b = max(t1_b, min(p_w14, round(ask1 * 1.03, 2)))
            t14_r = f"[阴跌自动缩短防砸手里] 日均跌{abs(slope_7d)*100:.2f}%，禁止死拿两周，收紧至48h波峰(¥{t14_b:.2f})防套牢"
        elif regime == "RALLY":
            w1 = max(2, int(round(ev_vol * 0.28))) if ev_vol > 0 else 1
            p_w1, n_w1 = self._wall_and_gap(tiers, w1, dust_base(max(2, int(w1 * 0.20))))
            bump = round(ask1 * (1.0 + min(0.03, max(0.008, slope_7d * 1.0))), 2)
            p65_lift = min(p65_24h, round(ask1 * 1.03, 2)) if live_not_slipping else ask1
            t1_b = min(max(p_w1, bump, p65_lift), round(ask1 * 1.045, 2))
            t1_r = f"[上涨稳健快出] {n_w1}，小幅顺势抬墙(上限+4.5%)"

            w14 = max(3, int(round(d_vol * 1.3))) if d_vol > 0 else 4
            p_w14, _ = self._wall_and_gap(tiers, w14, dust_base(8))
            extrap = round(ask1 * (1.0 + min(0.20, max(0.03, slope_7d * 10.0))), 2)
            t14_b = max(t1_b, min(max(p_w14, p90_14d, extrap), round(ask1 * 1.25, 2)))
            t14_r = f"[慢牛顺势外推] 10日趋势外推+周末P90波峰(¥{t14_b:.2f})防卖飞"
        elif regime == "CRASH_REBOUND":
            w1 = max(1, int(round(ev_vol * 0.22))) if ev_vol > 0 else 1
            p_w1, n_w1 = self._wall_and_gap(tiers, w1, dust_base(max(2, int(w1 * 0.20))))
            p65_lift = min(round(p65_24h * 1.01, 2), round(ask1 * 1.025, 2)) if live_not_slipping else ask1
            t1_b = min(max(p_w1, p65_lift), round(ask1 * 1.035, 2))
            t1_r = f"[反弹稳健快出] 跳过前排薄单，{n_w1}(上限+3.5%)"

            w14 = max(3, int(round(d_vol * 1.1))) if d_vol > 0 else 4
            p_w14, _ = self._wall_and_gap(tiers, w14, dust_base(8))
            t14_b = max(t1_b, min(max(p_w14, p85_14d, round(vwap_14d * 1.04, 2)), round(ask1 * 1.22, 2)))
            t14_r = f"[二次反弹波峰] 躲开首周抛压潮，锚定14日P85反弹阻力位(¥{t14_b:.2f})"
        else:
            w1 = max(1, int(round(ev_vol * 0.15))) if ev_vol > 0 else 1
            p_w1, n_w1 = self._wall_and_gap(tiers, w1, dust_base(max(2, int(w1 * 0.15))))
            p65_lift = min(p65_24h, round(ask1 * 1.015, 2)) if live_not_slipping else ask1
            t1_b = min(max(p_w1, p65_lift), round(ask1 * 1.02, 2))
            t1_r = f"[常态稳健快出] 锚定晚间前排消化量({w1}件)，{n_w1}(上限+2%)"

            w14 = max(2, int(round(d_vol * 0.9))) if d_vol > 0 else 3
            p_w14, _ = self._wall_and_gap(tiers, w14, dust_base(5))
            t14_cap = round(ask1 * 1.10, 2) if slope_7d < -0.005 else round(ask1 * 1.15, 2)
            t14_b = max(t1_b, min(max(p_w14, p85_14d), t14_cap))
            t14_r = f"[周末开箱波峰] 锚定14日P85分位与深墙阻力位(¥{t14_b:.2f})"

        # --- Market-clearing price vs. user reservation price -------------
        # `min_price_cny` must never be used as a listing price floor: doing so
        # turned a real ¥0.21 market into a fake ¥0.50 listing.  Compute the
        # market price from the live ask / VWAP, then decide separately whether
        # the user is willing to sell at that price.
        raw_res = (
            self.config.min_acceptable_price_cny
            if self.config.min_acceptable_price_cny is not None
            else self.config.min_price_cny
        )
        reservation_cny = _finite_pos(raw_res) or None
        effective_history_floor = min(
            round(vwap_7d * self.config.pricing_floor_ratio, 2), round(ask1 * 1.05, 2)
        )
        if regime == "BLEED":
            effective_history_floor = min(effective_history_floor, t1_cap)
        t1_b = max(_min_buyer_cny, effective_history_floor, t1_b)
        t14_b = max(t1_b, t14_b)
        unrestricted_t14 = t14_b
        if metrics.limit_upside:
            t14_b = t1_b
            t14_r = metrics.upside_limit_reason
        _, t1_s, t1_b_act = SteamFeeCalculator.buyer_yuan_to_seller(t1_b)
        _, t14_s, t14_b_act = SteamFeeCalculator.buyer_yuan_to_seller(t14_b)

        below_reservation = False
        reservation_reason = ""
        if reservation_cny is not None and reservation_cny > 0 and min(ask1, t1_b_act) < reservation_cny:
            t1_b = max(_min_buyer_cny, min(t1_b, ask1))
            _, t1_s, t1_b_act = SteamFeeCalculator.buyer_yuan_to_seller(t1_b)
            t14_b = max(t1_b, t14_b)
            below_reservation = True
            reservation_reason = (
                f"市场可成交价 ¥{min(ask1, t1_b_act):.2f} 低于设定底价 ¥{reservation_cny:.2f}，已跳过上架"
            )
            t1_r = f"{t1_r}｜{reservation_reason}"

        batches_t1 = self._build_pyramid(group, t1_b_act, metrics, horizon="T1")
        batches_t14 = self._build_pyramid(group, t14_b_act, metrics, horizon="T14")
        local_now = now_ts.replace(tzinfo=dt.timezone.utc).astimezone().replace(tzinfo=None)
        dl_plan = self.compute_deadline_plan(group, metrics, t1_b_act, t14_b_act, now=local_now)

        return ItemValuation(
            group=group,
            metrics=metrics,
            t1_buyer_cny=t1_b_act,
            t1_seller_cny=t1_s,
            t1_reason=t1_r,
            t14_buyer_cny=t14_b_act,
            t14_seller_cny=t14_s,
            t14_reason=t14_r,
            unrestricted_t14_cny=unrestricted_t14,
            halted_by_circuit_breaker=is_pump,
            halt_reason=f"防卖飞自动锁仓：{metrics.pump_reason}" if is_pump else "",
            effective_cost_cny=effective_cost,
            cost_is_estimated=cost_is_estimated,
            pyramid_min_qty=self.config.pyramid_min_qty,
            batches_t1=batches_t1,
            batches_t14=batches_t14,
            below_reservation_price=below_reservation,
            reservation_reason=reservation_reason,
            deadline_date=dl_plan["deadline_date"],
            deadline_effective_days=dl_plan["deadline_effective_days"],
            deadline_missed_by_cooldown=dl_plan["deadline_missed_by_cooldown"],
            deadline_buyer_cny=dl_plan["deadline_buyer_cny"],
            deadline_seller_cny=dl_plan["deadline_seller_cny"],
            deadline_reason=dl_plan["deadline_reason"],
            deadline_below_reservation=dl_plan.get("deadline_below_reservation", False),
            max_listings_per_item=cap,
            cached_at=cached_at,
            batches_deadline=dl_plan["batches_deadline"],
        )


    @staticmethod
    def parse_deadline_datetime(date_str: str) -> Optional[dt.datetime]:
        raw = str(date_str or "").strip()
        if not raw:
            return None
        for fmt, add_eod in (
            ("%Y-%m-%d %H:%M:%S", False),
            ("%Y-%m-%d %H:%M", False),
            ("%Y-%m-%d", True),
            ("%Y/%m/%d", True),
        ):
            try:
                parsed = dt.datetime.strptime(raw, fmt)
                if add_eod:
                    parsed = parsed.replace(hour=23, minute=59, second=59)
                return parsed
            except ValueError:
                continue
        return None

    @staticmethod
    def _near_ask_quote(
        metrics: MarketMetrics, qty: int, days: float, net_days: float
    ) -> Tuple[float, str]:
        """Stay within the old one/two-cent undercut range even across fee gaps."""
        ask = round(metrics.ask1_cny * 100)
        bid = round(_finite_pos(metrics.bid1_cny) * 100)
        urgency = min(1.0, max(0.0, 1 - days / 0.5, 1 - net_days / 0.25))
        if metrics.history_status != "sufficient":
            note = metrics.history_note
        elif not bid or not metrics.bid1_volume:
            note = "买一深度未知"
        elif metrics.bid1_volume < qty:
            note = "买一数量不足以覆盖本批"
        else:
            note = ""
        # Without enough evidence never accelerate the entire batch. With
        # adequate depth, interpolate in cents and round the discount once.
        budget = 1 if note else 1 + int(urgency + 0.5)
        target = max(ask - budget, min(ask, bid), SteamFeeCalculator.min_buyer_cents())
        attainable = SteamFeeCalculator.attainable_buyer_at_least(target)
        return attainable / 100, note

    def compute_deadline_plan(
        self,
        group: InventoryGroup,
        metrics: MarketMetrics,
        t1_b_act: float,
        t14_b_act: float,
        now: Optional[dt.datetime] = None,
    ) -> Dict[str, Any]:
        """Compute target sell-by deadline price & pyramid batches for one item.

        Accounts for:
        1. Whether the item is still in 7-day trade protection (`cooldown_until`),
           so effective selling window = `deadline_dt - max(now, unlock_dt)`.
        2. Daily turnover volume vs holding quantity (`absorption_days`).
        3. Time interpolation between a bounded near-ask quote, T+1 and T+14.
        """
        now_dt = now or dt.datetime.now()
        if now_dt.tzinfo is not None:
            now_dt = now_dt.astimezone().replace(tzinfo=None)
        raw_date = str(
            getattr(group, "target_sell_by_date", "")
            or getattr(self.config, "target_sell_by_date", "")
            or ""
        ).strip()
        deadline_dt = self.parse_deadline_datetime(raw_date)
        if metrics.ask1_cny <= 0:
            return {
                "deadline_date": raw_date, "deadline_effective_days": 0.0,
                "deadline_missed_by_cooldown": False, "deadline_buyer_cny": 0.0,
                "deadline_seller_cny": 0.0, "deadline_reason": "缺少实时盘口卖一价，已跳过上架",
                "batches_deadline": [],
            }

        reservation_cny = (
            self.config.min_acceptable_price_cny
            if self.config.min_acceptable_price_cny is not None
            else self.config.min_price_cny
        )

        if deadline_dt is None:
            _, t1_s, t1_b = SteamFeeCalculator.buyer_yuan_to_seller(t1_b_act)
            return {
                "deadline_date": "",
                "deadline_effective_days": 0.0,
                "deadline_missed_by_cooldown": False,
                "deadline_buyer_cny": t1_b,
                "deadline_seller_cny": t1_s,
                "deadline_reason": "未设置卖出截止日（默认沿用 T+1 快出价）",
                "batches_deadline": self._build_pyramid(group, t1_b, metrics, horizon="T1"),
            }

        # Determine earliest time this item can actually be listed on the market
        unlock_dt = now_dt
        if group.marketable_quantity == 0 and group.cooldown_quantity > 0:
            cd_dt = self.parse_deadline_datetime(str(group.cooldown_until or ""))
            if cd_dt is not None:
                unlock_dt = max(now_dt, cd_dt)
            else:
                est_days = float(group.cooldown_remaining_days or 7.0)
                unlock_dt = now_dt + dt.timedelta(days=max(0.5, est_days))

        effective_days = (deadline_dt - unlock_dt).total_seconds() / 86400.0
        qty = group.marketable_quantity if group.marketable_quantity > 0 else max(1, int(group.quantity or 1))
        net_window_days = effective_days
        if metrics.history_status == "sufficient" and metrics.daily_volume_7d > 0:
            absorption_days = min(30.0, qty / (metrics.daily_volume_7d * 0.25))
            net_window_days -= max(0.0, absorption_days - 0.4)

        batch_size = min(qty, max(1, int(self.config.max_listings_per_item or 25)))
        near_ask, caution = self._near_ask_quote(metrics, batch_size, effective_days, net_window_days)
        missed_by_cooldown = False

        if group.marketable_quantity == 0 and group.cooldown_quantity > 0 and effective_days < 0:
            missed_by_cooldown = True
            target_b = near_ask
            reason = (
                f"⚠️ 冷却解冻({group.cooldown_until or '约7天后'})晚于截止日({raw_date})，"
                f"无法赶在该日期前上架；解冻后请重新查看盘口"
            )
            flat_only = True
        elif net_window_days <= 1.8:
            target_b = near_ask
            remaining = "已到期" if effective_days <= 0 else f"剩余 {effective_days * 24:.1f} 小时"
            reason = f"[截止日 {raw_date} · {remaining}] 贴近卖一单档报价，成交时间不确定"
            flat_only = True
        elif net_window_days <= 3.0:
            alpha = (net_window_days - 1.8) / (3.0 - 1.8)
            target_b = round(near_ask + alpha * (t1_b_act - near_ask), 2)
            reason = f"[截止日 {raw_date}] 在临期价与 T+1 之间按剩余时间插值"
            flat_only = False
        elif net_window_days < 11.0:
            alpha = min(1.0, max(0.0, (net_window_days - 3.0) / 8.0))
            target_b = round(t1_b_act + alpha * (t14_b_act - t1_b_act), 2)
            reason = (
                f"[📅 距截止日({raw_date})有效售期{effective_days:.1f}天·按期插值] "
                f"按剩余窗口从 T+1 向 T+14 插值 {int(round(alpha*100))}%"
            )
            flat_only = False
        else:
            target_b = t14_b_act
            reason = (
                f"[📅 距截止日({raw_date})有效售期{effective_days:.1f}天·窗口充裕] "
                f"采用 T+14 基准价"
            )
            flat_only = False

        # An ask between wallet steps may have no attainable price in the
        # markdown budget. Longer horizons must not drop through that gap.
        sc, sy, by = SteamFeeCalculator.buyer_yuan_to_seller(max(near_ask, target_b))
        if near_ask > metrics.ask1_cny and by == near_ask:
            reason += "｜钱包步长限制，采用卖一上方相邻可挂价"
        reason += f"｜实际买家价 ¥{by:.2f}"
        note = caution if flat_only else metrics.history_note
        if note:
            reason += f"｜{note}，建议人工复核"
        blocked = bool(reservation_cny and by < reservation_cny)
        if blocked:
            reason += f"｜低于设定底价 ¥{reservation_cny:.2f}，暂停截止日上架"
        if flat_only:
            assets = group.asset_ids[: max(1, int(self.config.max_listings_per_item or 25))]
            batches_dl = (
                [PyramidBatch(1, assets, by, sy, sc, f"截止日单档({raw_date})")]
                if assets
                else []
            )
        else:
            batches_dl = self._build_pyramid(
                group, by, metrics, horizon="T1" if net_window_days <= 4.5 else "T14"
            )

        return {
            "deadline_date": raw_date,
            "deadline_effective_days": round(effective_days, 2),
            "deadline_missed_by_cooldown": missed_by_cooldown,
            "deadline_buyer_cny": by,
            "deadline_seller_cny": sy,
            "deadline_reason": reason,
            "deadline_below_reservation": blocked,
            "batches_deadline": batches_dl,
        }

    def recompute_deadline_for_valuation(
        self, val: ItemValuation, now: Optional[dt.datetime] = None
    ) -> None:
        """In-place refresh of deadline pricing when user changes target sell-by date."""
        plan = self.compute_deadline_plan(
            val.group,
            val.metrics,
            val.t1_buyer_cny,
            val.t14_buyer_cny,
            now=now,
        )
        val.deadline_date = plan["deadline_date"]
        val.deadline_effective_days = plan["deadline_effective_days"]
        val.deadline_missed_by_cooldown = plan["deadline_missed_by_cooldown"]
        val.deadline_buyer_cny = plan["deadline_buyer_cny"]
        val.deadline_seller_cny = plan["deadline_seller_cny"]
        val.deadline_reason = plan["deadline_reason"]
        val.deadline_below_reservation = plan.get("deadline_below_reservation", False)
        val.batches_deadline = plan["batches_deadline"]

    def rebuild_batches(
        self,
        group: InventoryGroup,
        metrics: MarketMetrics,
        t1_buyer_cny: float,
        t14_buyer_cny: float,
    ) -> Tuple[List[PyramidBatch], List[PyramidBatch]]:
        """Re-split cached T+1/T+14 price levels onto a changed asset list.

        Used by the v1.7 incremental sync when a previously cooldown-only item
        unfreezes (its cached valuation has prices but no batches).
        """
        return (
            self._build_pyramid(group, float(t1_buyer_cny or 0.0), metrics, horizon="T1"),
            self._build_pyramid(group, float(t14_buyer_cny or 0.0), metrics, horizon="T14"),
        )

    def _build_pyramid(
        self,
        group: InventoryGroup,
        base_buyer: float,
        metrics: MarketMetrics,
        horizon: str = "T14",
    ) -> List[PyramidBatch]:
        return build_pyramid_batches(
            group, base_buyer, metrics, horizon,
            self.config.max_listings_per_item, self.config.pyramid_min_qty,
        )


class SmartPricingEngine(PricingBaselineV34):
    """Production pricing entry point. v3.5 observes outcomes without changing quotes."""


# ---------------------------------------------------------------------------
# Demo Dataset Generator (Includes Cases, Stickers & Self-Use Play Skins)
# ---------------------------------------------------------------------------
def build_demo_valuations(config: AppConfig) -> List[ItemValuation]:
    engine = SmartPricingEngine(config)
    now = dt.datetime(2026, 12, 2, 16, 0, 0)

    def gen_hist(
        base_p: float,
        slope: float,
        d_vol: int,
        crash: bool = False,
        pump: bool = False,
    ) -> List[PricePoint]:
        pts: List[PricePoint] = []
        for d_off in range(30, -1, -1):
            for hr in (2, 8, 14, 21):
                ts = now - dt.timedelta(days=d_off, hours=(24 - hr))
                t = 30 - d_off
                if crash:
                    if t < 18:
                        p = base_p * 1.14
                    elif t < 22:
                        p = base_p * 0.78
                    else:
                        p = base_p * (0.83 + 0.024 * (t - 22))
                else:
                    p = base_p * (1.0 + slope * (t - 22))
                if hr == 21:
                    p *= 1.036
                    v = int(d_vol * 0.42)
                elif hr == 8:
                    p *= 0.985
                    v = int(d_vol * 0.15)
                else:
                    v = int(d_vol * 0.215)
                pts.append(PricePoint(ts, round(p, 2), v))
        if pump:
            pts.append(
                PricePoint(
                    now - dt.timedelta(hours=1),
                    round(base_p * 1.25, 2),
                    d_vol * 2,
                )
            )
        return pts

    specs = [
        (
            InventoryGroup(
                market_hash_name="Kilowatt Case",
                market_name_cn="千瓦武器箱 (十月暴跌抄底反弹)",
                app_id=730,
                context_id=2,
                is_commodity=True,
                item_type="武器箱",
                asset_ids=[f"300{i}" for i in range(45)],
                excluded_self_use=False,
                unit_buy_cost_cny=3.95,  # Bought during Oct panic dip!
            ),
            [
                OrderTier(7.50, 3, 3),
                OrderTier(7.62, 14, 17),
                OrderTier(8.15, 42, 59),
                OrderTier(8.30, 110, 169),
                OrderTier(8.60, 290, 459),
            ],
            7.35,
            gen_hist(7.60, 0.004, 480, crash=True),
            5.55,
        ),
        (
            InventoryGroup(
                market_hash_name="Revolution Case",
                market_name_cn="变革武器箱 (连续上涨慢牛)",
                app_id=730,
                context_id=2,
                is_commodity=True,
                item_type="武器箱",
                asset_ids=[f"200{i}" for i in range(30)],
                excluded_self_use=False,
                unit_buy_cost_cny=4.15,
            ),
            [
                OrderTier(5.80, 2, 2),
                OrderTier(5.88, 12, 14),
                OrderTier(6.18, 35, 49),
                OrderTier(6.25, 90, 139),
                OrderTier(6.40, 260, 399),
            ],
            5.65,
            gen_hist(5.85, 0.0085, 520),
            4.25,
        ),
        (
            InventoryGroup(
                market_hash_name="Dreams & Nightmares Case",
                market_name_cn="梦魇武器箱 (近期缩量阴跌)",
                app_id=730,
                context_id=2,
                is_commodity=True,
                item_type="武器箱",
                asset_ids=[f"100{i}" for i in range(25)],
                excluded_self_use=False,
                unit_buy_cost_cny=8.10,
            ),
            [
                OrderTier(11.10, 2, 2),
                OrderTier(11.28, 18, 20),
                OrderTier(11.35, 45, 65),
                OrderTier(11.48, 120, 185),
                OrderTier(11.65, 310, 495),
            ],
            10.85,
            gen_hist(11.30, -0.006, 430),
            7.85,
        ),
        (
            InventoryGroup(
                market_hash_name="Sticker | Crown (Foil)",
                market_name_cn="印花 | 皇冠（闪亮）[自用收藏]",
                app_id=730,
                context_id=2,
                is_commodity=True,
                item_type="珍藏印花",
                asset_ids=["88801"],
                excluded_self_use=True,  # Excluded self-use item!
                unit_buy_cost_cny=2150.00,
            ),
            [
                OrderTier(3180.00, 1, 1),
                OrderTier(3250.00, 3, 4),
            ],
            2980.00,
            gen_hist(3150.0, 0.001, 12),
            2350.00,
        ),
        (
            InventoryGroup(
                market_hash_name="AK-47 | Vulcan (Field-Tested)",
                market_name_cn="AK-47 | 火神 (久经沙场) [自用主战枪皮]",
                app_id=730,
                context_id=2,
                is_commodity=False,
                item_type="步枪皮肤",
                asset_ids=["99901"],
                excluded_self_use=True,  # Excluded self-use play skin!
                unit_buy_cost_cny=1420.00,
            ),
            [
                OrderTier(1980.00, 1, 1),
                OrderTier(2020.00, 4, 5),
            ],
            1890.00,
            gen_hist(1960.0, -0.001, 18),
            1480.00,
        ),
        (
            InventoryGroup(
                market_hash_name="Paris 2023 Legends Sticker Capsule",
                market_name_cn="2023巴黎锦标赛传奇组印花胶囊 (突发绝版扫货异动)",
                app_id=730,
                context_id=2,
                is_commodity=True,
                item_type="印花胶囊",
                asset_ids=[f"400{i}" for i in range(40)],
                excluded_self_use=False,
                unit_buy_cost_cny=1.75,
            ),
            [
                OrderTier(3.15, 5, 5),
                OrderTier(3.40, 12, 17),
                OrderTier(3.85, 25, 42),
            ],
            3.05,
            gen_hist(2.50, 0.002, 600, pump=True),
            2.65,
        ),
    ]

    return [
        engine.evaluate_item(grp, trs, b1, hist, ext, now=now)
        for grp, trs, b1, hist, ext in specs
    ]


# ---------------------------------------------------------------------------
# Modern Dark-Theme Tkinter GUI Application
# ---------------------------------------------------------------------------
