"""v3.6 shadow experiments. Only the replay layer calls this module."""
import datetime as dt
import math
from collections import defaultdict
from statistics import median, pstdev

from src.models import SteamFeeCalculator as Fees

VERSION = "liquidity-v1"
POLICIES = ("fixed", "decay", "volatility", "outlier")
DIMENSIONS = ("app", "category", "days", "volume", "spread", "freshness")
DAY = 86400


def _profile(val, at):
    # Equal-length days count backward from the decision, not local calendar dates.
    now = dt.datetime.utcfromtimestamp(at)
    buckets = defaultdict(list)
    age = math.inf
    for point in val.metrics.history:
        stamp = point.timestamp
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone(dt.timezone.utc).replace(tzinfo=None)
        seconds = (now - stamp).total_seconds()
        if 0 <= seconds < 7 * DAY and point.volume > 0 and point.price_cny > 0:
            buckets[int(seconds // DAY)].append(point)
            age = min(age, seconds)
    volume = sum(p.volume for points in buckets.values() for p in points)
    daily = {day: sum(p.price_cny * p.volume for p in points) / sum(p.volume for p in points)
             for day, points in buckets.items()}
    ask = round(val.metrics.ask1_cny * 100)
    bid = round(val.metrics.bid1_cny * 100)
    spread = "unknown"
    if val.quote_source == "orderbook" and 0 < bid <= ask:
        gap = (ask - bid) * 100
        spread = "tight" if gap <= ask else "medium" if gap <= 5 * ask else "wide"
    days = len(daily)
    labels = {
        "days": "0-2" if days < 3 else "3-5" if days < 6 else "6-7",
        "volume": "0-34" if volume < 35 else "35-349" if volume < 350 else "350+",
        "spread": spread,
        "freshness": ("missing" if not days else "6h" if age <= 21600
                      else "24h" if age <= DAY else "stale"),
    }
    usable = (val.metrics.history_status == "sufficient" and days >= 3 and volume >= 35
              and age <= DAY and spread != "unknown")
    return labels, daily, usable


def _targets(val, labels, daily):
    """Three independent T+14 targets in buyer cents. Only reduce the premium over T+1."""
    base = round(val.t1_buyer_cny * 100)
    high = round(val.t14_buyer_cny * 100)
    targets = dict.fromkeys(POLICIES[1:], high)
    if high <= base:
        return targets
    if val.metrics.regime in ("RALLY", "CRASH_REBOUND"):
        # Less trend persistence for fewer trading days, lower turnover and wider spreads.
        weight = (len(daily) / 7 * (1 if labels["volume"] == "350+" else 0.75)
                  * {"tight": 1, "medium": 0.85, "wide": 0.6}[labels["spread"]])
        targets["decay"] = base + round((high - base) * weight)

    # Do not treat a return across missing days as a one-day return.
    returns = [math.log(daily[i]) - math.log(daily[i + 1]) for i in range(6)
               if i in daily and i + 1 in daily]
    if len(returns) >= 3:
        sigma = pstdev(returns)
        if sigma > 0.03:
            targets["volatility"] = base + round((high - base) * 0.03 / sigma)

    # Reject upper-tail daily VWAP spikes, retaining the unfiltered baseline as control.
    if len(daily) >= 5:
        prices = list(daily.values())
        center = median(prices)
        mad = median(abs(p - center) for p in prices)
        upper = center + max(3 * 1.4826 * mad, center * 0.05)
        # Require two adjacent, observed normal days. A sustained rise is not a spike.
        clean = [price for i, price in daily.items()
                 if not (price > upper and daily.get(i - 1, math.inf) <= upper
                         and daily.get(i + 1, math.inf) <= upper)]
        if 3 <= len(clean) < len(prices):
            targets["outlier"] = max(base, min(high, round(max(clean) * 100)))
    return targets


def attach_experiments(frame, val, floor, queue):
    labels, daily, usable = _profile(val, frame["at"])
    labels.update(app=str(frame["app"]), category=frame["category"])
    frame["liquidity"] = {"version": VERSION, "labels": labels, "usable": usable}
    if not usable:
        return
    targets = _targets(val, labels, daily)
    base = round(val.t1_buyer_cny * 100)
    premium = round(val.t14_buyer_cny * 100) - base
    for plan in frame["plans"].values():
        fixed = plan["quotes"]["fixed"]
        if plan["blocked"]:
            continue
        alternatives = {}
        for policy, target in targets.items():
            # Preserve the original deadline's share of the premium, including fee rounding.
            if premium <= 0 or fixed["buyer"] <= base or target == base + premium:
                continue
            price = base + round((fixed["buyer"] - base) * (target - base) / premium)
            net, buyer = Fees.buyer_to_seller_cents(price)
            if base <= buyer < fixed["buyer"] and buyer / 100 >= floor:
                alternatives[policy] = dict(buyer=buyer, net=net, queue=queue(val.metrics.tiers, buyer))
        if alternatives:
            plan["alternatives"] = alternatives


def matched(quote, points, qty):
    ahead, tied = quote["queue"]
    above = sum(n for p, n in points if p > quote["buyer"])
    touched = sum(n for p, n in points if p == quote["buyer"])
    return min(qty, max(0, above - tied)), min(qty, max(0, above + touched - ahead))


class GroupComparison:
    """Equal-weight quotes, paired quantity-weighted queue scenarios, no item identifiers."""

    def __init__(self):
        self.legacy = 0
        self.groups = {}

    def add(self, frame, plan, points):
        profile = frame.get("liquidity")
        if not profile or profile.get("version") != VERSION:
            self.legacy += 1
            return
        key = tuple(profile["labels"][k] for k in DIMENSIONS)
        if key not in self.groups:
            self.groups[key] = dict(
                samples=0, fallback=0, protected=0, eligible=0, units=0,
                policies={p: dict(changed=0, buyer=0, net=0, low=0, high=0) for p in POLICIES})
        group = self.groups[key]
        group["samples"] += 1
        group["fallback"] += int(not profile["usable"])
        group["protected"] += int(plan["blocked"])
        qty = frame["quantity"]
        fixed = plan["quotes"]["fixed"]
        alternatives = plan.get("alternatives", {})
        paired = (points is not None and profile["usable"] and not plan["blocked"]
                  and all(q["queue"] is not None for q in [fixed, *alternatives.values()]))
        if paired:
            group["eligible"] += 1
            group["units"] += qty
        for policy, row in group["policies"].items():
            quote = alternatives.get(policy, fixed)
            row["buyer"] += quote["buyer"]
            row["net"] += quote["net"]
            row["changed"] += int(quote["buyer"] != fixed["buyer"])
            if paired:
                low, high = matched(quote, points, qty)
                row["low"] += low
                row["high"] += high

    def report(self):
        rows = []
        for key, group in sorted(self.groups.items()):
            n, units = group["samples"], group["units"]
            control = group["policies"]["fixed"]
            policies = {}
            for policy, row in group["policies"].items():
                policies[policy] = dict(
                    changed=row["changed"], mean_quote=round(row["buyer"] / n, 2),
                    mean_net=round(row["net"] / n, 2),
                    delta_net=round((row["net"] - control["net"]) / n, 2),
                    low_pct=round(100 * row["low"] / units, 2) if units else None,
                    high_pct=round(100 * row["high"] / units, 2) if units else None)
            rows.append(dict(group, labels=dict(zip(DIMENSIONS, key)), policies=policies))
        return dict(version=VERSION, legacy_samples=self.legacy, groups=rows)
