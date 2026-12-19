"""Read-only, point-in-time comparisons of per-unit base quotes. All amounts are CNY cents."""
import argparse
import datetime as dt
import json
import sys
from bisect import bisect_right
from collections import defaultdict
from typing import Optional

from src.models import (
    AppConfig, InventoryGroup, ItemValuation, OrderBookTiers, OrderTier, PriceHistory,
    PricePoint, SteamFeeCalculator as Fees,
)
from src.pricing import PricingBaselineV34
from src.liquidity_review import GroupComparison, attach_experiments, matched

DAY = 86400
VERSIONS = {"legacy": "c2a2e8b", "fixed": "abdf5a6", "ask": "ask1-v1"}
HORIZONS = ("T1", "T14", "DEADLINE")
CATEGORIES = ("case", "sticker", "weapon", "agent", "music", "treasure", "wearable", "bundle", "other")


def category_of(item_type: str) -> str:
    """Only this coarse label may be persisted, even if Steam sends free text."""
    value = str(item_type).strip().lower()
    if value in CATEGORIES:
        return value
    for category, tokens in (
        ("sticker", ("sticker", "印花")),
        ("music", ("music kit", "音乐盒")),
        ("agent", ("agent", "探员")),
        ("treasure", ("treasure", "珍藏", "宝藏")),
        ("bundle", ("bundle", "套装")),
        ("wearable", ("wearable", "饰品")),
        ("case", ("case", "container", "武器箱", "容器")),
        ("weapon", ("rifle", "knife", "pistol", "weapon", "步枪", "手枪", "刀", "武器")),
    ):
        if any(token in value for token in tokens):
            return category
    return "other"


def _legacy_deadline(val: ItemValuation, days: float, t14: float) -> float:
    """c2a2e8b for marketable inventory only. Never feed this into live decisions."""
    metrics = val.metrics
    daily = metrics.daily_volume_7d or 5.0
    absorption = min(30.0, val.group.marketable_quantity / max(0.5, daily * 0.25))
    net = days - max(0.0, absorption - 0.4)
    minimum = Fees.min_buyer_cny()
    ask = max(minimum, metrics.ask1_cny)
    bid = metrics.bid1_cny or round(metrics.ask1_cny * 0.85, 2)
    undercut = max(minimum, round(ask - 0.01, 2))
    t1 = val.t1_buyer_cny
    if days <= 0.5 or net <= 0.25:
        return min(undercut, max(minimum, bid if bid >= ask * 0.88 else round(ask - 0.02, 2)))
    if net <= 1.8:
        return min(t1, undercut)
    if net <= 3:
        return t1
    if net < 11:
        return round(t1 + (net - 3.0) / 8.0 * (t14 - t1), 2)
    return t14


def _queue(tiers, buyer):
    """Number strictly ahead and ahead including ties. Unseen depth is unknown."""
    last = total = 0
    for tier in tiers:
        price = round(tier.price_cny * 100)
        size = tier.tier_volume
        if (price <= last or type(size) is not int or size < 1
                or total + size != tier.cumulative_volume):
            return None
        if price >= buyer:
            return [total, total + size if price == buyer else total]
        last, total = price, total + size
    return None


def freeze_quote(val: ItemValuation, at: int, deadline: int, strategy: str,
                 floor_cny: float = 0) -> Optional[dict]:
    """Detach a decision from mutable valuations. Record no assets, names or buy depth."""
    group = val.group
    if (group.app_id not in (730, 570) or not group.marketable_quantity or group.excluded_self_use
            or val.quote_source not in ("orderbook", "priceoverview_lowest") or val.restored_from_cache
            or val.quote_is_placeholder or val.watch_is_display_only or val.metrics.ask1_cny <= 0
            or val.unrestricted_t14_cny <= 0 or strategy not in HORIZONS):
        return None
    old_t14 = Fees.buyer_yuan_to_seller(val.unrestricted_t14_cny)[2]
    book = val.quote_source == "orderbook"
    qty = min(group.marketable_quantity, max(1, val.max_listings_per_item))
    floor = max(floor_cny, val.reservation_floor_cny)
    frame = {
        "at": at, "app": group.app_id, "category": category_of(group.item_type),
        "quantity": qty, "strategy": strategy, "book": book, "quality": val.metrics.history_status,
        "versions": dict(VERSIONS), "plans": {},
    }
    for horizon, end, old, fixed in (
        ("T1", at + DAY, val.t1_buyer_cny, val.t1_buyer_cny),
        ("T14", at + 14 * DAY, old_t14, val.t14_buyer_cny),
        ("DEADLINE", deadline, _legacy_deadline(val, (deadline - at) / DAY, old_t14),
         val.deadline_buyer_cny),
    ):
        if end <= at or fixed <= 0:
            continue
        blocked = (val.halted_by_circuit_breaker or val.below_reservation_price
                   or (horizon == "DEADLINE" and val.deadline_below_reservation))
        quotes = {}
        for policy, price in (("legacy", old), ("fixed", fixed), ("ask", val.metrics.ask1_cny)):
            seller, _, actual = Fees.buyer_yuan_to_seller(price)
            buyer = round(actual * 100)
            # A paired queue comparison requires all three hypothetical prices to be allowed.
            blocked = blocked or actual < floor
            quotes[policy] = {
                "buyer": buyer, "net": seller,
                "queue": _queue(val.metrics.tiers, buyer) if book else None,
            }
        frame["plans"][horizon] = {"end": end, "blocked": blocked, "quotes": quotes}
    attach_experiments(frame, val, floor, _queue)
    return frame


def _ratio(count, total):
    return round(100 * count / total, 2) if total else None


def _visible_buckets(series, as_of):
    # A revised aggregate replaces the same bucket. Never sum duplicate downloads.
    result = {}
    for when, seen, price, volume in sorted(series, key=lambda row: row[1]):
        if when <= seen <= as_of and price > 0 and volume > 0:
            result[when] = (price, volume)
    return result


def compare_items(groups, as_of, horizon):
    """Consume one item's frames, price buckets and coverage spans at a time."""
    if horizon not in HORIZONS:
        raise ValueError("invalid horizon")
    liquidity = GroupComparison()
    totals = dict(samples=0, units=0, protected=0, quote_only=0, observing=0,
                  unknown=0, eligible=0, eligible_units=0)
    results = {key: dict(quote_sum=0, net_sum=0, matched_low=0, matched_high=0)
               for key in VERSIONS}
    for frames, history, coverage in groups:
        buckets = _visible_buckets(history, as_of)
        times = sorted(buckets)
        prices = [buckets[t] for t in times]
        # One observed curve must span the entire window. Never bridge missing intervals.
        starts, covered_until = [], [0]
        for start, through, seen in sorted(coverage):
            if 0 < start <= through <= seen <= as_of:
                starts.append(start)
                covered_until.append(max(covered_until[-1], through))
        for frame in frames:
            at = frame["at"]
            plan = frame["plans"].get(horizon)
            if not plan or at > as_of or frame["versions"] != VERSIONS:
                continue
            qty = frame["quantity"]
            totals["samples"] += 1
            totals["units"] += qty
            for key, row in results.items():
                quote = plan["quotes"][key]
                row["quote_sum"] += quote["buyer"]
                row["net_sum"] += quote["net"]
            end = plan["end"]
            points = None
            if end <= as_of and covered_until[bisect_right(starts, at)] >= end:
                points = prices[bisect_right(times, at):bisect_right(times, end)]
            liquidity.add(frame, plan, points)
            if plan["blocked"]:
                totals["protected"] += 1
            elif not frame["book"] or any(q["queue"] is None for q in plan["quotes"].values()):
                totals["quote_only"] += 1
            elif end > as_of:
                totals["observing"] += 1
            elif points is None:
                totals["unknown"] += 1
            else:
                totals["eligible"] += 1
                totals["eligible_units"] += qty
                for key, row in results.items():
                    quote = plan["quotes"][key]
                    low, high = matched(quote, points, qty)
                    row["matched_low"] += low
                    row["matched_high"] += high
    for row in results.values():
        for name in ("quote", "net"):
            total = row.pop(name + "_sum")
            row["mean_" + name] = round(total / totals["samples"], 2) if totals["samples"] else None
        for suffix in ("low", "high"):
            count = row.pop("matched_" + suffix)
            row[suffix + "_pct"] = _ratio(count, totals["eligible_units"])
    totals["coverage_pct"] = _ratio(totals["eligible"], totals["samples"])
    totals["unknown_pct"] = _ratio(totals["unknown"], totals["unknown"] + totals["eligible"])
    return dict(totals, horizon=horizon, policies=results, versions=dict(VERSIONS),
                liquidity=liquidity.report())


def _number(value, low=1, high=4102444800):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("invalid integer")
    return value


def _key(row):
    item, app = row["item"], row["app"]
    if not isinstance(item, str) or not item or app not in (730, 570) or type(app) is not int:
        raise ValueError("invalid key")
    return app, item


def _simulate(row, history):
    app, item = _key(row)
    at = _number(row["at"])
    qty = _number(row["quantity"], 0, 10000)
    if (not qty or _number(row.get("inventory_at", at)) > at
            or _number(row.get("book_at", at)) > at):
        return None
    tiers, total, previous = [], 0, 0
    for cents, size in row.get("asks", []):
        previous = _number(cents, previous + 1)
        total += _number(size)
        tiers.append(OrderTier(cents / 100, size, total))
    if tiers:
        source = "orderbook"
        bid = _number(row.get("bid", 0), 0) / 100
        tiers = OrderBookTiers(tiers, bid, _number(row.get("bid_qty", 0), 0))
    elif row.get("lowest"):
        source = "priceoverview_lowest"
        tiers, bid = [OrderTier(_number(row["lowest"]) / 100, 1, 1)], 0
    else:
        return None

    visible = _visible_buckets(history, at)
    points = [PricePoint(dt.datetime.utcfromtimestamp(ts), price / 100, volume)
              for ts, (price, volume) in sorted(visible.items()) if ts >= at - 30 * DAY]
    status = row.get("history_status", "observed" if points else "unavailable")
    if status not in ("observed", "no_trades", "sparse", "unavailable"):
        raise ValueError("invalid history status")
    if status != "observed":
        points = PriceHistory(points, status)
    category = row.get("category", "other")
    if category not in CATEGORIES:
        raise ValueError("invalid category")
    config = AppConfig(max_listings_per_item=_number(row.get("cap", 25), 1, 10000),
                       min_price_cny=_number(row.get("floor", 50), 0) / 100)
    group = InventoryGroup("", "", app, 2, True, category, [str(i) for i in range(qty)])
    utc = dt.datetime.utcfromtimestamp(at)
    engine = PricingBaselineV34(config)
    cash = _number(row.get("cash", 0), 0) / 100
    val = engine.evaluate_item(group, tiers, bid, points, cash or None, now=utc)
    val.quote_source = source
    deadline = _number(row.get("deadline", 0), 0)
    if deadline:
        # Both ends are UTC here, independent of the replay machine's local time zone.
        group.target_sell_by_date = dt.datetime.utcfromtimestamp(deadline).strftime("%Y-%m-%d %H:%M:%S")
        engine.recompute_deadline_for_valuation(val, now=utc)
    frame = freeze_quote(val, at, deadline, row.get("strategy", "T1"), config.reservation_floor())
    if frame:
        frame["item"] = item
    return frame


def replay(data):
    """Replay an anonymous, single-account CNY bundle, with a mandatory knowledge cutoff."""
    if type(data["currency"]) is not int or data["currency"] != 23 or Fees.get_fee_config() != {
            "feeMinCents": 7, "steamFeeRate": 0.05, "publisherFeeRate": 0.10,
            "currencyIncrementCents": 1}:
        raise ValueError("requires CNY and default fees")
    as_of = _number(data["as_of"])
    history, coverage = defaultdict(list), defaultdict(list)
    for point in data.get("history", []):
        seen = _number(point["seen"])
        if seen <= as_of:
            history[_key(point)].append((_number(point["at"]), seen, _number(point["cents"]),
                                         _number(point["volume"])))
    for span in data.get("coverage", []):
        seen = _number(span["seen"])
        if seen <= as_of:
            coverage[_key(span)].append((_number(span["start"]), _number(span["through"]), seen))
    frames, skipped = [], 0
    for row in sorted(data["decisions"], key=lambda r: _number(r["at"])):
        if row["at"] > as_of:
            continue
        frame = _simulate(row, history[_key(row)])
        if frame is None:
            skipped += 1
        else:
            frames.append(frame)
    by_item = defaultdict(list)
    for frame in frames:
        by_item[frame["app"], frame["item"]].append(frame)
    groups = [(items, history[key], coverage[key]) for key, items in by_item.items()]
    reports = {h: compare_items(groups, as_of, h) for h in HORIZONS}
    return {"as_of": as_of, "skipped": skipped, "reports": reports,
            "quotes": [{k: v for k, v in f.items() if k != "item"} for f in frames]}


def main():
    parser = argparse.ArgumentParser(description="离线定价回放，输入单账号匿名 CNY JSON。")
    parser.add_argument("file")
    args = parser.parse_args()
    try:
        with open(args.file, encoding="utf-8-sig") as stream:
            report = replay(json.load(stream))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        parser.error("无法读取回放数据，请检查文件格式、币种和时间范围。")
    json.dump(report, sys.stdout, ensure_ascii=True, sort_keys=True, indent=2)
    print()


if __name__ == "__main__":
    main()
