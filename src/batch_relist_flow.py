#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Real batch cancel-and-relist queue coordinator (src/batch_relist_flow.py)
=========================================================================
Mirrors `batch_sell_flow.BatchSellCoordinator`: a thread-safe queue that
cancels active Steam listings and re-lists them at server-computed prices,
exposing live progress (phase text, counters) and the list of items that were
successfully re-listed. Prices are always recomputed on the server; the client
never supplies per-item prices (except an explicit ``reprice_custom`` target).
"""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import math
import threading
import uuid
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from src.feedback_evidence import new_run, record_plan, submission
from src.listing_patrol_mixin import classify_cancel_failure, compute_stale_markdown_plan
from src.models import SUPPORTED_APP_IDS, ledger_listing_timestamp, strict_supported_app_id
from src.models import AppConfig, CancelResult, ItemValuation, SellResult, SteamFeeCalculator, write_rate_limit_message
from src.storage import ListedAssetLedger, PersistenceManager

PREVIEW_REQUIRED = "请先预览确认方案后再执行批量重挂"
WRITE_PAUSED = "Steam 写入限流 (HTTP 429)，已暂停批量重挂，请稍后重试"
PLAN_EXPIRED = "预览方案已过期或账号已切换，请重新预览"
EXCLUSION_ERROR = "自用记忆文件已损坏，已暂停批量重挂替换上架"


def _cancel_listing_structured(client, listing_id: str) -> CancelResult:
    try:
        if ("cancel_market_listing" in getattr(client, "__dict__", {})
                or not hasattr(client, "cancel_market_listing_structured")):
            ok, message = client.cancel_market_listing(listing_id)
            return CancelResult(True, message) if ok is True else classify_cancel_failure(message)
        result = client.cancel_market_listing_structured(listing_id)
        if not isinstance(result, CancelResult) or type(result.ok) is not bool:
            return CancelResult(False, "撤单响应结构异常", outcome_unknown=True)
        if result.outcome_unknown:
            result.ok = False
        return result
    except Exception as exc:
        return classify_cancel_failure(exc)


@dataclass(frozen=True)
class _Preview:
    created_at: float
    account: Tuple[int, str]
    mode: str
    action: str
    target_buyer_cny: float
    expected_prices: Tuple[Tuple[str, float], ...]


def valid_target(value: Any) -> bool:
    try:
        return not isinstance(value, bool) and math.isfinite(float(value))
    except (ValueError, TypeError, OverflowError):
        return False


def _price_drifted(entry: "RelistPlanEntry", expected: Dict[str, float]) -> bool:
    price = expected.get(entry.listing_id, 0.0)
    return round(entry.new_buyer_cny * 100) * 100 < round(price * 100) * 95

GLOBAL_MODES = ("recommended", "overpriced", "stale", "all_to_ask1")
TARGETED_ACTIONS = (
    "reprice_to_ask1",
    "reprice_to_t1",
    "reprice_stale",
    "reprice_custom",
    "cancel_only",
)


@dataclass
class RelistPlanEntry:
    listing_id: str
    asset_id: str
    market_hash_name: str
    market_name_cn: str
    app_id: int
    old_buyer_cny: float
    new_buyer_cny: float
    new_seller_cents: int
    action: str
    reason_tag: str
    source_mode: str = ""
    reason_detail: str = ""


def _is_real_listing_id(listing_id: Any) -> bool:
    lid = str(listing_id or "").strip()
    return bool(lid) and not lid.startswith("confirm_") and not lid.startswith("relisted_")


def _resolve_valuation(
    val_map: Dict[Any, Any], app_id: int, hash_name: str
) -> Optional[ItemValuation]:
    aid = strict_supported_app_id(app_id)
    if aid == 0:
        return None
    val = val_map.get((aid, hash_name))
    if val is None:
        val = val_map.get(hash_name)
    if val is None:
        return None
    val_app = strict_supported_app_id(getattr(getattr(val, "group", None), "app_id", None))
    if val_app == 0 or val_app != aid:
        return None
    return val


def _merge_succeeded_row(groups: Dict, index: Dict, items: List[Dict[str, Any]],
                         r: Dict[str, Any]) -> Optional[str]:
    if r.get("repriced") is not True or r.get("needsReconciliation"):
        return None
    hname = str(r.get("hashName") or "")
    new_p = round(float(r.get("newBuyerCny") or 0.0), 2)
    old_p = float(r.get("oldBuyerCny") or 0.0)
    key = (hname, new_p)
    g = groups.get(key)
    if g is None:
        g = {
            "hashName": hname,
            "nameCn": str(r.get("nameCn") or hname),
            "count": 0,
            "listedCount": 0,
            "pendingCount": 0,
            "_oldSum": 0.0,
            "oldBuyerCny": 0.0,
            "oldPriceMin": old_p,
            "oldPriceMax": old_p,
            "newBuyerCny": new_p,
            "reasonTag": str(r.get("reasonTag") or ""),
            "requiresConfirmation": False,
        }
        groups[key] = g
        index[key] = len(items)
        items.append({})
    g["count"] += 1
    if r.get("requiresConfirmation"):
        g["pendingCount"] += 1
    else:
        g["listedCount"] += 1
    g["_oldSum"] += old_p
    g["oldBuyerCny"] = round(g["_oldSum"] / g["count"], 2)
    g["oldPriceMin"] = round(min(g["oldPriceMin"], old_p), 2)
    g["oldPriceMax"] = round(max(g["oldPriceMax"], old_p), 2)
    g["requiresConfirmation"] = g["pendingCount"] > 0
    idx = index[key]
    items[idx] = {
        k: v for k, v in g.items() if k != "_oldSum"
    }
    return hname


def _aggregate_succeeded_items(results: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    groups: Dict = {}
    index: Dict = {}
    items: List[Dict[str, Any]] = []
    for row in results:
        _merge_succeeded_row(groups, index, items, row)
    return items


class BatchRelistCoordinator:
    """Thread-safe batch relist job queue shared by the HTTP API and UI."""

    def __init__(self, client: Any, ledger: ListedAssetLedger, config: AppConfig) -> None:
        self.client = client
        self.ledger = ledger
        self.config = config
        self._lock = threading.RLock()
        self._abort_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._job_id = 0
        self._snapshot: Dict[str, Any] = self._empty_snapshot()
        self._previews: Dict[str, _Preview] = {}
        self._succ_groups: Dict[Tuple[str, float], Dict[str, Any]] = {}
        self._succ_index: Dict[Tuple[str, float], int] = {}
        self._succ_hashes: Set[str] = set()
        self.on_listing_cancelled: Optional[Callable[[str], None]] = None
        self.on_relist_complete: Optional[Callable[[Dict[str, Any]], None]] = None
        self.account_guard: Optional[Callable[[], Tuple[int, str]]] = None
        self._worker_active = False
        self.worker_registry_lock = threading.RLock()
        self.on_worker_started: Optional[Callable[[threading.Thread], None]] = None
        self.shared_start_lock: Optional[threading.RLock] = None
        self.other_running_check: Optional[Callable[[], bool]] = None
        self.app_id_kwargs_fn: Optional[Callable[[Optional[int]], Dict[str, Any]]] = None
        self.preflight_entry_check: Optional[
            Callable[[RelistPlanEntry], Tuple[bool, Optional[RelistPlanEntry], str]]
        ] = None

    # -- snapshot helpers -------------------------------------------------
    @staticmethod
    def _empty_summary() -> Dict[str, int]:
        return {
            "total": 0,
            "processed": 0,
            "cancelled": 0,
            "repriced": 0,
            "accepted": 0,
            "listed": 0,
            "pending": 0,
            "failed": 0,
            "skipped": 0,
            "unverified": 0,
            "needsReconciliation": 0,
        }

    @classmethod
    def _empty_snapshot(cls) -> Dict[str, Any]:
        return {
            "ok": True,
            "resultSeq": 0,
            "jobId": 0,
            "mode": "recommended",
            "action": "",
            "targetHashName": "",
            "running": False,
            "aborted": False,
            "currentIndex": 0,
            "currentPhase": "idle",
            "currentItem": None,
            "phaseText": "",
            "message": "",
            "requiresConfirmation": False,
            "succeededItemCount": 0,
            "summary": cls._empty_summary(),
            "succeededItems": [],
            "results": [],
        }

    def _advance(self) -> None:
        self._snapshot["resultSeq"] += 1

    def status(self, since_seq: Optional[int] = None,
               max_results: Optional[int] = None) -> Dict[str, Any]:
        with self._lock:
            snap = self._snapshot
            if since_seq == snap["resultSeq"]:
                return {
                    "ok": snap["ok"], "unchanged": True, "jobId": snap["jobId"],
                    "resultSeq": since_seq, "running": snap["running"],
                    "currentPhase": snap["currentPhase"], "summary": dict(snap["summary"]),
                    "results": [], "succeededItems": [],
                }
            if since_seq is None and max_results is None:
                return copy.deepcopy(snap)
            # Slice before copying. Group totals always cover the entire job.
            limit = 100 if max_results is None else max(0, max_results)
            rows = snap["results"]
            succ = snap["succeededItems"]
            return copy.deepcopy({
                **snap,
                "results": rows[-limit:] if limit else [],
                "resultsTruncated": len(rows) > limit,
                "totalResultsCount": len(rows),
                "succeededItems": succ[-limit:] if limit else [],
                "succeededTruncated": len(succ) > limit,
                "totalSucceededGroupCount": len(succ),
            })

    def abort(self) -> Dict[str, Any]:
        with self._lock:
            self._abort_event.set()
            self._advance()
            self._snapshot["aborted"] = True
            self._snapshot["message"] = "已请求中止：当前正在处理的 1 笔完成后停止后续重挂队列"
            return copy.deepcopy(self._snapshot)

    def reset_for_account_change(self) -> None:
        """Abort any running job and clear previous account's snapshot immediately."""
        with self._lock:
            self._abort_event.set()
            self._previews.clear()
            self._abort_event = threading.Event()
            self._job_id += 1
            self._succ_groups = {}
            self._succ_index = {}
            self._succ_hashes = set()
            snap = self._empty_snapshot()
            snap["jobId"] = self._job_id
            snap["resultSeq"] = self._snapshot["resultSeq"] + 1
            self._snapshot = snap

    # -- planning ---------------------------------------------------------
    @staticmethod
    def _to_utc_ts(val: Optional[dt.datetime]) -> float:
        if val is None:
            return 0.0
        try:
            utc_dt = (
                val.astimezone(dt.timezone.utc)
                if val.tzinfo is not None
                else val.replace(tzinfo=dt.timezone.utc)
            )
            return float(utc_dt.timestamp())
        except Exception:
            return 0.0

    def _age_hours(self, listing: Any, now_ts: float) -> Optional[float]:
        l_ts = self._to_utc_ts(getattr(listing, "listed_at", None))
        aid = str(getattr(listing, "asset_id", "") or "").strip()
        if l_ts <= 0 and aid:
            try:
                rec = self.ledger.get_entry_copy(aid)
            except Exception:
                rec = None
            lid = str(getattr(listing, "listing_id", "") or "").strip()
            l_ts = ledger_listing_timestamp(rec, lid)
        if l_ts <= 0:
            return None
        return max(0.0, (now_ts - l_ts) / 3600.0)

    def exclusion_reason(self, hname: str, val: Optional[ItemValuation]) -> str:
        try:
            excluded, _, _, corrupted, _ = PersistenceManager.load_tri_state_prefs_checked(
                self.config.exclusion_file
            )
        except Exception:
            return "exclusionCorrupted"
        if corrupted:
            return "exclusionCorrupted"
        if getattr(getattr(val, "group", None), "excluded_self_use", False):
            return "selfUse"
        return "selfUse" if hname in excluded else ""

    def evaluate_listing_action(
        self,
        listing: Any,
        val: Optional[ItemValuation],
        *,
        mode: str,
        action: str = "",
        target_buyer_cny: float = 0.0,
        now_ts: Optional[float] = None,
    ) -> Tuple[Optional[RelistPlanEntry], str]:
        """Evaluate a single listing under unified safety guards.

        Returns ``(entry, skip_reason_key)``. ``skip_reason_key`` is one of
        ``missingQuote``, ``pumpHalted``, ``belowFloor``, ``alreadyOptimal``,
        ``unactionable``, or ``""`` on success.
        """
        if not valid_target(target_buyer_cny):
            return None, "unactionable"
        now = float(now_ts) if now_ts is not None else time.time()
        lid = str(getattr(listing, "listing_id", "") or "").strip()
        hname = str(getattr(listing, "market_hash_name", "") or "")
        aid = str(getattr(listing, "asset_id", "") or "").strip()
        raw_status = getattr(listing, "status", "")
        status = str(raw_status).strip() if raw_status is not None else ""
        app_id = strict_supported_app_id(getattr(listing, "app_id", None))
        if not _is_real_listing_id(lid) or app_id == 0:
            return None, "unactionable"

        targeted = mode == "targeted"
        if targeted and action == "cancel_only":
            if status not in ("listed", "on_hold"):
                return None, "unactionable"
            name_cn = (
                (val.group.market_name_cn if val is not None else "")
                or str(getattr(listing, "market_name_cn", "") or "")
                or hname
            )
            old_buyer = float(getattr(listing, "buyer_pays_cny", 0.0) or 0.0)
            return (
                RelistPlanEntry(
                    listing_id=lid,
                    asset_id=aid,
                    market_hash_name=hname,
                    market_name_cn=name_cn,
                    app_id=app_id,
                    old_buyer_cny=round(old_buyer, 2),
                    new_buyer_cny=0.0,
                    new_seller_cents=0,
                    action="cancel_only",
                    reason_tag="仅撤回回库存",
                    source_mode=mode,
                ),
                "",
            )

        # Every relist action (targeted or global) requires status == "listed",
        # valid asset_id, real non-placeholder CNY quote, no pump halt, and floor check.
        if status != "listed" or not aid:
            return None, "unactionable"
        reason = self.exclusion_reason(hname, val)
        if reason:
            return None, reason
        if val is None or getattr(val, "quote_is_placeholder", False):
            return None, "missingQuote"
        val_app = strict_supported_app_id(getattr(getattr(val, "group", None), "app_id", None))
        if val_app == 0 or val_app != app_id:
            return None, "unactionable"

        ask1 = float(getattr(val.metrics, "ask1_cny", 0.0) or 0.0)
        if not math.isfinite(ask1) or ask1 <= 0:
            return None, "missingQuote"
        if bool(getattr(val, "halted_by_circuit_breaker", False)):
            return None, "pumpHalted"

        t1 = float(getattr(val, "t1_buyer_cny", 0.0) or ask1)
        if not math.isfinite(t1) or t1 <= 0:
            t1 = ask1
        bid1 = float(getattr(val.metrics, "bid1_cny", 0.0) or 0.0)
        vol = float(getattr(val.metrics, "daily_volume_7d", 0.0) or 0.0)
        cost = float(
            getattr(val, "effective_cost_cny", 0.0)
            or getattr(val.group, "unit_buy_cost_cny", 0.0)
            or 0.0
        )
        old_buyer = float(getattr(listing, "buyer_pays_cny", 0.0) or 0.0)
        name_cn = (
            (val.group.market_name_cn if val is not None else "")
            or str(getattr(listing, "market_name_cn", "") or "")
            or hname
        )
        res_cny = max(self.config.reservation_floor(), float(getattr(val, "reservation_floor_cny", 0.0) or 0.0))
        stale_days = max(0.5, float(getattr(self.config, "stale_reprice_days", 3.0) or 3.0))
        age_h = self._age_hours(listing, now)
        stale_plan: Dict[str, Any] = {}
        if age_h is not None and age_h >= stale_days * 24.0:
            stale_plan = compute_stale_markdown_plan(
                listed_buyer_cny=old_buyer,
                age_hours=age_h,
                current_ask1_cny=ask1,
                current_bid1_cny=bid1,
                t1_buyer_cny=t1,
                stale_days=stale_days,
                daily_volume_7d=vol,
                unit_buy_cost_cny=cost,
                reservation_floor_cny=res_cny,
                is_pump=False,
                quote_is_placeholder=False,
            )

        cand_buyer = 0.0
        plan_action = ""
        reason_tag = ""

        if targeted:
            plan_action = action
            if action == "reprice_custom":
                try:
                    raw_tgt = float(target_buyer_cny)
                except (TypeError, ValueError):
                    raw_tgt = 0.0
                if not math.isfinite(raw_tgt) or raw_tgt <= 0:
                    return None, "unactionable"
                cand_buyer = max(0.03, round(raw_tgt, 2))
                reason_tag = "自定义价格"
            elif action == "reprice_stale":
                sug = float(stale_plan.get("suggested_buyer_cny", 0.0) or 0.0)
                if not stale_plan.get("should_reprice") or not math.isfinite(sug) or sug <= 0:
                    return None, ("belowFloor" if stale_plan.get("blocked_by_floor") else "alreadyOptimal")
                cand_buyer = sug
                reason_tag = "滞销智能调降"
            elif action == "reprice_to_t1":
                cand_buyer = max(0.03, round(t1, 2))
                reason_tag = "改挂T+1价"
            elif action == "reprice_to_ask1":
                cand_buyer = max(0.03, round(ask1, 2))
                reason_tag = "改挂当前卖一"
            else:
                return None, "unactionable"
        else:
            stale_ok = bool(stale_plan.get("should_reprice")) and float(
                stale_plan.get("suggested_buyer_cny", 0.0) or 0.0
            ) > 0
            anchor = max(t1, ask1)
            is_overpriced = (
                old_buyer > round(anchor * 1.05, 2)
                and round(old_buyer - ask1, 2) > max(0.05, round(ask1 * 0.05, 2))
            )
            if mode == "recommended":
                if stale_ok:
                    plan_action, cand_buyer, reason_tag = (
                        "reprice_stale",
                        float(stale_plan["suggested_buyer_cny"]),
                        "滞销智能调降",
                    )
                elif is_overpriced:
                    plan_action, cand_buyer, reason_tag = (
                        "reprice_to_ask1",
                        max(0.03, round(ask1, 2)),
                        "偏高改卖一",
                    )
                else:
                    return None, ("belowFloor" if stale_plan.get("blocked_by_floor") else "alreadyOptimal")
            elif mode == "overpriced":
                if not is_overpriced:
                    return None, "alreadyOptimal"
                plan_action, cand_buyer, reason_tag = (
                    "reprice_to_ask1",
                    max(0.03, round(ask1, 2)),
                    "偏高改卖一",
                )
            elif mode == "stale":
                if not stale_ok:
                    return None, ("belowFloor" if stale_plan.get("blocked_by_floor") else "alreadyOptimal")
                plan_action, cand_buyer, reason_tag = (
                    "reprice_stale",
                    float(stale_plan["suggested_buyer_cny"]),
                    "滞销智能调降",
                )
            elif mode == "all_to_ask1":
                if old_buyer <= ask1 + 0.005:
                    return None, "alreadyOptimal"
                plan_action, cand_buyer, reason_tag = (
                    "reprice_to_ask1",
                    max(0.03, round(ask1, 2)),
                    "改挂当前卖一",
                )
            else:
                return None, "unactionable"

        if not math.isfinite(cand_buyer) or cand_buyer <= 0:
            return None, "unactionable"
        s_cents, _s_yuan, b_yuan = SteamFeeCalculator.buyer_yuan_to_seller(cand_buyer)
        if not math.isfinite(b_yuan) or b_yuan <= 0 or int(s_cents) <= 0:
            return None, "unactionable"
        if bool(getattr(val, "below_reservation_price", False)) or (
            res_cny is not None and res_cny > 0 and b_yuan < float(res_cny)
        ):
            return None, "belowFloor"
        if not targeted and b_yuan >= old_buyer:
            return None, "alreadyOptimal"

        return (
            RelistPlanEntry(
                listing_id=lid,
                asset_id=aid,
                market_hash_name=hname,
                market_name_cn=name_cn,
                app_id=app_id,
                old_buyer_cny=round(old_buyer, 2),
                new_buyer_cny=round(float(b_yuan), 2),
                new_seller_cents=int(s_cents),
                action=plan_action,
                reason_tag=reason_tag,
                source_mode=mode,
            ),
            "",
        )

    def build_plan(
        self,
        active_listings: Sequence[Any],
        val_by_hash: Dict[Any, Any],
        *,
        mode: str = "recommended",
        hash_name: str = "",
        listing_ids: Optional[Sequence[str]] = None,
        action: str = "",
        target_buyer_cny: float = 0.0,
        now_ts: Optional[float] = None,
    ) -> Tuple[List[RelistPlanEntry], int, Dict[str, int]]:
        now = float(now_ts) if now_ts is not None else time.time()
        reasons: Dict[str, int] = {
            "missingQuote": 0,
            "pumpHalted": 0,
            "belowFloor": 0,
            "alreadyOptimal": 0,
            "unactionable": 0,
            "selfUse": 0,
            "exclusionCorrupted": 0,
            "priceDrifted": 0,
        }
        plan: List[RelistPlanEntry] = []
        targeted = mode == "targeted"
        if targeted and action not in TARGETED_ACTIONS:
            return plan, 0, reasons
        if not targeted and mode not in GLOBAL_MODES:
            return plan, 0, reasons

        id_filter: Optional[Set[str]] = None
        if listing_ids is not None:
            id_filter = {str(x).strip() for x in listing_ids if str(x).strip()}
            if not id_filter:
                return plan, 0, reasons

        seen: Set[str] = set()
        h_target = (hash_name or "").strip()
        for listing in active_listings:
            lid = str(getattr(listing, "listing_id", "") or "").strip()
            hname = str(getattr(listing, "market_hash_name", "") or "")
            raw_status = getattr(listing, "status", "")
            st_check = str(raw_status).strip() if raw_status is not None else ""
            if targeted:
                if hname != h_target:
                    continue
                if id_filter is not None and lid not in id_filter:
                    continue
            else:
                if st_check != "listed":
                    continue
                if id_filter is not None and lid not in id_filter:
                    continue
            if lid in seen:
                continue
            app_id = strict_supported_app_id(getattr(listing, "app_id", None))
            val = _resolve_valuation(val_by_hash, app_id, hname) if app_id else None
            entry, skip_key = self.evaluate_listing_action(
                listing,
                val,
                mode=mode,
                action=action,
                target_buyer_cny=target_buyer_cny,
                now_ts=now,
            )
            if entry is None:
                if skip_key in reasons:
                    reasons[skip_key] += 1
                continue
            seen.add(lid)
            plan.append(entry)
        return plan, sum(reasons.values()), reasons

    def _preview_account(self) -> Tuple[int, str]:
        if callable(self.account_guard):
            return self.account_guard()
        return (0, str(self.config.steam_id or ""))

    def preview(
        self,
        active_listings: Sequence[Any],
        val_by_hash: Dict[Any, Any],
        *,
        mode: str = "recommended",
        hash_name: str = "",
        listing_ids: Optional[Sequence[str]] = None,
        action: str = "",
        target_buyer_cny: float = 0.0,
        expected_account: Optional[Tuple[int, str]] = None,
    ) -> Dict[str, Any]:
        if not valid_target(target_buyer_cny):
            return {"ok": False, "message": "目标价格无效"}
        account = self._preview_account()
        if expected_account is not None and account != expected_account:
            return {"ok": False, "message": PLAN_EXPIRED}
        plan, skipped, reasons = self.build_plan(
            active_listings,
            val_by_hash,
            mode=mode,
            hash_name=hash_name,
            listing_ids=listing_ids,
            action=action,
            target_buyer_cny=target_buyer_cny,
        )
        if reasons["exclusionCorrupted"]:
            return {"ok": False, "message": EXCLUSION_ERROR, "total": 0,
                    "skippedReasons": reasons, "listingIds": [], "previewItems": []}
        mode_counts: Dict[str, int] = {}
        for m in GLOBAL_MODES:
            if m == mode and listing_ids is None:
                mode_counts[m] = len(plan)
            else:
                mode_counts[m] = len(
                    self.build_plan(active_listings, val_by_hash, mode=m)[0]
                )
        groups: Dict[Tuple[str, float, str], Dict[str, Any]] = {}
        for e in plan:
            key = (e.market_hash_name, e.new_buyer_cny, e.reason_tag)
            g = groups.get(key)
            if g is None:
                g = {
                    "hashName": e.market_hash_name,
                    "nameCn": e.market_name_cn,
                    "count": 0,
                    "_old": [],
                    "newBuyerCny": e.new_buyer_cny,
                    "action": e.action,
                    "reasonTag": e.reason_tag,
                    "listingIds": [],
                }
                groups[key] = g
            g["count"] += 1
            g["_old"].append(e.old_buyer_cny)
            g["listingIds"].append(e.listing_id)
        preview_items: List[Dict[str, Any]] = []
        for g in groups.values():
            olds = g.pop("_old")
            g["oldBuyerCny"] = round(sum(olds) / len(olds), 2) if olds else 0.0
            preview_items.append(g)
        plan_id = uuid.uuid4().hex
        prices = {e.listing_id: e.new_buyer_cny for e in plan}
        with self._lock:
            if account != self._preview_account():
                return {"ok": False, "message": PLAN_EXPIRED}
            if len(self._previews) >= 64:
                del self._previews[next(iter(self._previews))]
            self._previews[plan_id] = _Preview(
                time.time(), account, mode, action, round(float(target_buyer_cny), 2), tuple(prices.items())
            )
        return {
            "ok": True,
            "planId": plan_id,
            "expectedPrices": prices,
            "mode": mode,
            "total": len(plan),
            "itemCount": len(preview_items),
            "skipped": skipped,
            "skippedReasons": reasons,
            "listingIds": [e.listing_id for e in plan],
            "previewItems": preview_items,
            "modeCounts": mode_counts,
        }

    # -- execution --------------------------------------------------------
    def _fail_snapshot(self, message: str) -> Dict[str, Any]:
        self._job_id += 1
        self._succ_groups = {}
        self._succ_index = {}
        self._succ_hashes = set()
        snap = self._empty_snapshot()
        snap["ok"] = False
        snap["jobId"] = self._job_id
        snap["message"] = message
        snap["resultSeq"] = self._snapshot["resultSeq"] + 1
        self._snapshot = snap
        return copy.deepcopy(snap)

    def reject_start(self, message: str) -> Dict[str, Any]:
        with self._lock:
            if self._snapshot.get("running"):
                return dict(self.status(), ok=False, message=message)
            return self._fail_snapshot(message)

    def bound_preview(
        self, plan_id: str, account: Tuple[int, str], mode: str, action: str,
        target_buyer_cny: float = 0.0,
    ) -> Optional[_Preview]:
        with self._lock:
            preview = self._previews.get(plan_id)
            if (preview is None or not 0 <= time.time() - preview.created_at < 300
                    or preview.account != account or preview.mode != mode or preview.action != action):
                return None
            if mode == "targeted" and action == "reprice_custom" and (
                not valid_target(target_buyer_cny)
                or round(float(target_buyer_cny), 2) != preview.target_buyer_cny
            ):
                return None
            return preview

    def start(
        self,
        active_listings: Sequence[Any],
        val_by_hash: Dict[Any, Any],
        *,
        mode: str = "recommended",
        hash_name: str = "",
        listing_ids: Optional[Sequence[str]] = None,
        action: str = "",
        target_buyer_cny: float = 0.0,
        async_mode: bool = False,
        plan_id: str = "",
        expected_account: Optional[Tuple[int, str]] = None,
    ) -> Dict[str, Any]:
        start_cm = (
            self.shared_start_lock
            if self.shared_start_lock is not None
            else contextlib.nullcontext()
        )
        with start_cm:
            with self._lock:
                if self._worker_active or self._snapshot.get("running"):
                    snap = copy.deepcopy(self._snapshot)
                    snap["ok"] = False
                    snap["message"] = "已有批量重挂任务在运行，请等待完成或先中止"
                    return snap
                if callable(self.other_running_check) and self.other_running_check():
                    return self._fail_snapshot(
                        "当前正在执行批量上架任务，请等待完成或先中止后再执行批量重挂"
                    )
                account = self._preview_account()
                if expected_account is not None and expected_account != account:
                    return self._fail_snapshot(PLAN_EXPIRED)
                expected: Dict[str, float] = {}
                if not isinstance(plan_id, str):
                    return self._fail_snapshot(PLAN_EXPIRED)
                if mode in GLOBAL_MODES and not plan_id.strip():
                    return self._fail_snapshot(PREVIEW_REQUIRED)
                start_acct = account
                start_steam_id = str(start_acct[1]).strip()
                if not start_steam_id:
                    return self._fail_snapshot("SteamID 缺失，请先在账号连接向导完成登录")
                if plan_id:
                    preview = self.bound_preview(plan_id, account, mode, action, target_buyer_cny)
                    if preview is None:
                        return self._fail_snapshot(PLAN_EXPIRED)
                    expected = dict(preview.expected_prices)
                    # A preview can authorize a subset, never newly arrived listings.
                    listing_ids = (list(expected) if listing_ids is None else
                                   [lid for lid in listing_ids if str(lid).strip() in expected])
                if not valid_target(target_buyer_cny):
                    return self._fail_snapshot("目标价格无效")
                if getattr(self.ledger, "load_corrupted", False):
                    return self._fail_snapshot(
                        "挂单台账文件 (listed_assets.json) 已损坏，为防止重复上架已停止撤回重挂；请先检查备份文件"
                    )
                validate = getattr(self.client, "validate_session_credentials", None)
                if callable(validate):
                    valid, valid_msg = validate()
                    if not valid:
                        return self._fail_snapshot(valid_msg)
                elif not (self.config.steam_login_secure and self.config.session_id):
                    return self._fail_snapshot("请先在「账号连接向导」完成登录或配置 Cookie 后再撤单/改价")

                plan, skipped, reasons = self.build_plan(
                    active_listings,
                    val_by_hash,
                    mode=mode,
                    hash_name=hash_name,
                    listing_ids=listing_ids,
                    action=action,
                    target_buyer_cny=target_buyer_cny,
                )
                if reasons["exclusionCorrupted"]:
                    self._fail_snapshot(EXCLUSION_ERROR)
                    self._snapshot["skippedReasons"] = reasons
                    return self.status()
                if expected:
                    kept = [e for e in plan if not _price_drifted(e, expected)]
                    reasons["priceDrifted"] = len(plan) - len(kept)
                    skipped += reasons["priceDrifted"]
                    plan = kept
                self._job_id += 1
                run_job_id = self._job_id
                run_abort_event = threading.Event()
                self._abort_event = run_abort_event
                self._succ_groups = {}
                self._succ_index = {}
                self._succ_hashes = set()
                snap = self._empty_snapshot()
                snap["jobId"] = run_job_id
                snap["mode"] = mode
                snap["action"] = action
                snap["targetHashName"] = hash_name
                snap["running"] = bool(plan)
                snap["currentPhase"] = "cancelling" if plan else "done"
                snap["summary"]["total"] = len(plan)
                snap["summary"]["skipped"] = skipped
                snap["skippedReasons"] = reasons
                if plan:
                    first = plan[0]
                    snap["phaseText"] = f"正在准备撤回重挂队列（共 {len(plan)} 件）：{first.market_name_cn}..."
                snap["resultSeq"] = self._snapshot["resultSeq"] + 1
                self._snapshot = snap
                if not plan:
                    hints: List[str] = []
                    if reasons["priceDrifted"]:
                        hints.append(f"{reasons['priceDrifted']} 件价格较预览下降超过 5%")
                    if reasons["selfUse"]:
                        hints.append(f"{reasons['selfUse']} 件已设为自用")
                    if reasons["exclusionCorrupted"]:
                        hints.append("自用记忆文件已损坏，暂停重挂")
                    if reasons["pumpHalted"]:
                        hints.append(f"{reasons['pumpHalted']} 件触发防卖飞熔断")
                    if reasons["belowFloor"]:
                        hints.append(f"{reasons['belowFloor']} 件新价低于心理底价")
                    if reasons["missingQuote"]:
                        hints.append(f"{reasons['missingQuote']} 件缺少真实盘口")
                    if reasons["alreadyOptimal"]:
                        hints.append(f"{reasons['alreadyOptimal']} 件价格已合理")
                    if reasons["unactionable"]:
                        hints.append(f"{reasons['unactionable']} 件无法操作")
                    snap["message"] = "当前没有需要撤回重挂的挂单" + (
                        "（" + "；".join(hints) + "）" if hints else ""
                    )
                    snap["phaseText"] = snap["message"]
                    return copy.deepcopy(snap)
                self._worker_active = True
                if async_mode:
                    self._thread = threading.Thread(
                        target=self._run,
                        args=(plan, start_acct, start_steam_id, run_job_id, run_abort_event, val_by_hash, expected),
                        daemon=True,
                        name="SteamAutoFlipBatchRelist",
                    )
                    try:
                        with self.worker_registry_lock:
                            self._thread.start()
                            if self.on_worker_started is not None:
                                self.on_worker_started(self._thread)
                    except Exception as exc:
                        if self._thread.ident is not None:
                            raise
                        self._worker_active = False
                        self._thread = None
                        self._advance()
                        self._snapshot.update(ok=False, running=False, aborted=True,
                                              message=f"交易线程启动失败: {exc}")
                    return copy.deepcopy(self._snapshot)
        self._run(plan, start_acct, start_steam_id, run_job_id, run_abort_event, val_by_hash, expected)
        return self.status()

    def _account_matches(self, start_acct: Optional[Tuple[int, str]]) -> bool:
        if start_acct is None or not callable(self.account_guard):
            return True
        return self.account_guard() == start_acct

    def _write_ledger_for_run(
        self,
        start_steam_id: str,
        method_name: str,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        getattr(self.ledger, method_name)(*args, steam_id=start_steam_id, **kwargs)

    def _stop_with_message(
        self, run_job_id: int, run_abort_event: threading.Event, message: str
    ) -> None:
        with self._lock:
            if self._job_id != run_job_id:
                return
            run_abort_event.set()
            self._advance()
            self._snapshot["aborted"] = True
            self._snapshot["message"] = message

    def is_worker_active(self) -> bool:
        with self._lock:
            return self._worker_active

    def _run(self, *args, **kwargs) -> None:
        try:
            self._run_plan(*args, **kwargs)
        finally:
            with self._lock:
                self._worker_active = False
                if self._snapshot["running"]:
                    self._advance()
                    self._snapshot["running"] = False

    def _run_plan(
        self,
        plan: Sequence[RelistPlanEntry],
        start_acct: Optional[Tuple[int, str]],
        start_steam_id: str,
        run_job_id: int,
        run_abort_event: threading.Event,
        val_by_hash: Dict[Any, Any],
        expected: Dict[str, float],
    ) -> None:
        def preflight(entry: RelistPlanEntry):
            if entry.action != "cancel_only":
                val = _resolve_valuation(val_by_hash, entry.app_id, entry.market_hash_name)
                reason = self.exclusion_reason(entry.market_hash_name, val)
                if reason:
                    return False, None, reason
            if callable(self.preflight_entry_check):
                ok, refreshed, reason = self.preflight_entry_check(entry)
                if not ok:
                    return False, None, reason
                entry = refreshed or entry
            if _price_drifted(entry, expected):
                with self._lock:
                    if self._job_id == run_job_id:
                        self._advance()
                        self._snapshot["skippedReasons"]["priceDrifted"] += 1
                return False, None, "priceDrifted：价格较预览下降超过 5%，已跳过"
            return True, entry, ""

        run = new_run()
        record_plan(self.ledger, start_steam_id, run,
                    ((e.app_id, e.market_hash_name, e.asset_id) for e in plan if e.action != "cancel_only"))
        inflight = contextlib.ExitStack()

        def journal(item: RelistPlanEntry, phase: str) -> None:
            if item.asset_id:
                if phase == "cancelling":
                    inflight.enter_context(self.ledger.protect_relist(item.asset_id))
                self.ledger.record_relist_phase(
                    item.asset_id, item.listing_id, item.market_hash_name, phase,
                    steam_id=start_steam_id, app_id=item.app_id, target_buyer_cny=item.new_buyer_cny,
                )

        def clear(item: RelistPlanEntry) -> None:
            if item.asset_id:
                self.ledger.clear_relist_journal(item.asset_id, steam_id=start_steam_id)
                inflight.close()

        total = len(plan)
        try:
            for idx, entry in enumerate(plan, start=1):
                if run_abort_event.is_set():
                    break
                if not self._account_matches(start_acct):
                    self._stop_with_message(
                        run_job_id, run_abort_event, "账号已切换或登出，已中止旧账号批量重挂队列"
                    )
                    break
                if self.ledger.has_unresolved_relist_journal(entry.asset_id, start_steam_id):
                    self._stop_with_message(run_job_id, run_abort_event, "存在未核对的重挂记录，请先同步挂单与库存")
                    break
                ok_pre, refreshed_entry, skip_msg = preflight(entry)
                if not ok_pre:
                    self._record_row(
                        run_job_id,
                        {
                            "listingId": entry.listing_id,
                            "assetId": entry.asset_id,
                            "hashName": entry.market_hash_name,
                            "nameCn": entry.market_name_cn,
                            "oldBuyerCny": entry.old_buyer_cny,
                            "newBuyerCny": entry.new_buyer_cny,
                            "action": entry.action,
                            "reasonTag": entry.reason_tag,
                            "cancelled": False,
                            "repriced": False,
                            "success": False,
                            "skipped": True,
                            "requiresConfirmation": False,
                            "outcomeUnknown": False,
                            "needsReconciliation": False,
                            "status": "skipped",
                            "message": skip_msg or "执行前复核未通过，已保留原挂单",
                        },
                        skipped=True,
                    )
                    continue
                if refreshed_entry is not None:
                    entry = refreshed_entry
                if not self._account_matches(start_acct):
                    self._stop_with_message(
                        run_job_id, run_abort_event, "账号已切换或登出，已中止旧账号批量重挂队列"
                    )
                    break

                with self._lock:
                    if self._job_id != run_job_id:
                        return
                    self._advance()
                    self._snapshot["currentIndex"] = idx
                    self._snapshot["currentPhase"] = "cancelling"
                    self._snapshot["currentItem"] = {
                        "hashName": entry.market_hash_name,
                        "nameCn": entry.market_name_cn,
                        "oldBuyerCny": entry.old_buyer_cny,
                        "newBuyerCny": entry.new_buyer_cny,
                    }
                    self._snapshot["phaseText"] = (
                        f"正在撤回原挂单 ({idx}/{total})：{entry.market_name_cn} "
                        f"(原价 ¥{entry.old_buyer_cny:.2f})..."
                    )
                row: Dict[str, Any] = {
                    "listingId": entry.listing_id,
                    "assetId": entry.asset_id,
                    "hashName": entry.market_hash_name,
                    "nameCn": entry.market_name_cn,
                    "oldBuyerCny": entry.old_buyer_cny,
                    "newBuyerCny": entry.new_buyer_cny,
                    "action": entry.action,
                    "reasonTag": entry.reason_tag,
                    "cancelled": False,
                    "repriced": False,
                    "success": False,
                    "skipped": False,
                    "requiresConfirmation": False,
                    "outcomeUnknown": False,
                    "needsReconciliation": False,
                    "status": "cancel_failed",
                    "message": "",
                }
                if run_abort_event.is_set():
                    break
                journal(entry, "cancelling")
                if run_abort_event.is_set() or not self._account_matches(start_acct):
                    clear(entry)
                    break
                cancel_res = _cancel_listing_structured(self.client, entry.listing_id)
                if not cancel_res.ok:
                    row["message"] = cancel_res.message or "Steam 未确认撤单"
                    try:
                        if cancel_res.outcome_unknown:
                            row.update(status="unverified", outcomeUnknown=True, needsReconciliation=True)
                            if entry.asset_id:
                                self.ledger.mark_unverified(
                                    entry.asset_id, entry.market_hash_name, 0, entry.old_buyer_cny,
                                    row["message"], listing_id=entry.listing_id,
                                    source="cancel_outcome_unknown", steam_id=start_steam_id, app_id=entry.app_id,
                                )
                        else:
                            clear(entry)
                    except Exception as exc:
                        row.update(status="ledger_error", needsReconciliation=True)
                        self._stop_with_message(run_job_id, run_abort_event, f"撤单台账写盘失败，已停止队列: {exc}")
                    self._record_row(run_job_id, row, failed=True)
                    if cancel_res.rate_limited or write_rate_limit_message(row["message"]):
                        self._stop_with_message(run_job_id, run_abort_event, WRITE_PAUSED)
                        break
                    if cancel_res.session_expired:
                        self._stop_with_message(
                            run_job_id, run_abort_event, "登录态已失效，已熔断停止后续队列；请重新登录后再试",
                        )
                        break
                    continue

                row["cancelled"] = True
                try:
                    journal(entry, "cancelled_pending_relist")
                    if entry.asset_id:
                        self._write_ledger_for_run(
                            start_steam_id,
                            "mark_cancelled",
                            entry.asset_id,
                            entry.market_hash_name,
                            "批量撤回重挂",
                            app_id=entry.app_id,
                        )
                except Exception as save_exc:
                    row["status"] = "ledger_error"
                    row["needsReconciliation"] = True
                    row["message"] = f"已撤单，但台账写盘失败，队列已熔断: {save_exc}"
                    self._stop_with_message(
                        run_job_id,
                        run_abort_event,
                        f"挂单台账持久化失败，已熔断停止后续队列: {save_exc}",
                    )
                    with self._lock:
                        if self._job_id == run_job_id:
                            self._advance()
                            self._snapshot["summary"]["cancelled"] += 1
                    self._record_row(run_job_id, row, failed=True)
                    break

                # The backend needs the original listing for the second check.
                # Remove it locally even when a guard now prevents replacement.
                ok_pre = True
                if entry.action != "cancel_only" and self._account_matches(start_acct):
                    try:
                        ok_pre, refreshed_entry, skip_msg = preflight(entry)
                        if ok_pre and refreshed_entry is not None:
                            entry = refreshed_entry
                            row["newBuyerCny"] = entry.new_buyer_cny
                    except Exception:
                        ok_pre, skip_msg = False, "重挂前复核失败"
                if self._account_matches(start_acct) and callable(self.on_listing_cancelled):
                    try:
                        self.on_listing_cancelled(entry.listing_id)
                    except Exception:
                        pass
                with self._lock:
                    if self._job_id == run_job_id:
                        self._advance()
                        self._snapshot["summary"]["cancelled"] += 1

                # Abort stops the next cancellation. Finish the in-flight pair.
                if not ok_pre:
                    clear(entry)
                    row.update(status="cancelled", skipped=True,
                               message=f"原挂单已撤回，已跳过重挂：{skip_msg}")
                    self._record_row(run_job_id, row, skipped=True)
                    continue
                if entry.action == "cancel_only":
                    clear(entry)
                    row["status"] = "cancelled"
                    row["success"] = True
                    row["message"] = "已撤回挂单，饰品已退回库存"
                    self._record_row(run_job_id, row, accepted=True)
                    continue

                if not self._account_matches(start_acct):
                    clear(entry)
                    row["status"] = "cancelled"
                    row["message"] = "账号已切换，原单已撤回但已中止重挂"
                    self._stop_with_message(
                        run_job_id, run_abort_event, "账号已切换或登出，已中止旧账号批量重挂队列"
                    )
                    self._record_row(run_job_id, row, failed=True)
                    break

                with self._lock:
                    if self._job_id != run_job_id:
                        return
                    self._advance()
                    self._snapshot["currentPhase"] = "relisting"
                    self._snapshot["phaseText"] = (
                        f"正在重挂 ({idx}/{total})：{entry.market_name_cn} → ¥{entry.new_buyer_cny:.2f}..."
                    )
                kwargs: Dict[str, Any] = {}
                if callable(self.app_id_kwargs_fn):
                    kwargs = dict(self.app_id_kwargs_fn(entry.app_id) or {})
                elif entry.app_id != int(getattr(self.config, "app_id", 730) or 730):
                    kwargs = {"app_id": entry.app_id}
                try:
                    journal(entry, "sell_requested")
                except Exception as exc:
                    row.update(status="ledger_error", needsReconciliation=True,
                               message=f"已撤单，重挂日志写盘失败，已停止队列: {exc}")
                    self._record_row(run_job_id, row, failed=True)
                    self._stop_with_message(run_job_id, run_abort_event, row["message"])
                    break
                if not self._account_matches(start_acct):
                    clear(entry)
                    break
                context = submission(run, "relist",
                                     _resolve_valuation(val_by_hash, entry.app_id, entry.market_hash_name),
                                     getattr(self.config, "target_sell_by_date", ""))
                try:
                    sell_res = self.client.sell_item_structured(
                        asset_id=entry.asset_id,
                        seller_cents=entry.new_seller_cents,
                        market_hash_name=entry.market_hash_name,
                        buyer_cny=entry.new_buyer_cny,
                        **kwargs,
                    )
                    if not isinstance(sell_res, SellResult):
                        raise ValueError("重挂响应结构异常")
                except Exception as sell_exc:
                    sell_res = SellResult(
                        asset_id=entry.asset_id,
                        market_hash_name=entry.market_hash_name,
                        success=False,
                        outcome_unknown=True,
                        message=f"批量重挂异常（结果未知，已锁定待核对）: {sell_exc}",
                        seller_cents=entry.new_seller_cents,
                        buyer_cny=entry.new_buyer_cny,
                    )
                msg = str(getattr(sell_res, "message", "") or "")
                remote_ok = bool(getattr(sell_res, "success", False))
                req_conf = bool(getattr(sell_res, "requires_confirmation", False))
                outcome_unk = bool(getattr(sell_res, "outcome_unknown", False))
                remote_ok = remote_ok and not outcome_unk
                try:
                    if remote_ok:
                        if req_conf:
                            self._write_ledger_for_run(
                                start_steam_id,
                                "mark_pending",
                                entry.asset_id,
                                entry.market_hash_name,
                                entry.new_seller_cents,
                                entry.new_buyer_cny,
                                msg,
                                app_id=entry.app_id, submission=context,
                            )
                            row["requiresConfirmation"] = True
                            row["status"] = "pending_confirmation"
                            row["message"] = (
                                f"已撤单并按 ¥{entry.new_buyer_cny:.2f} 重挂，待手机 Steam App 确认"
                            )
                        else:
                            self._write_ledger_for_run(
                                start_steam_id,
                                "mark_listed",
                                entry.asset_id,
                                entry.market_hash_name,
                                entry.new_seller_cents,
                                entry.new_buyer_cny,
                                msg,
                                app_id=entry.app_id, submission=context,
                            )
                            row["status"] = "listed"
                            row["message"] = f"已撤单并改挂 ¥{entry.new_buyer_cny:.2f}"
                        row["success"] = True
                        row["repriced"] = True
                    elif outcome_unk:
                        self._write_ledger_for_run(
                            start_steam_id,
                            "mark_unverified",
                            entry.asset_id,
                            entry.market_hash_name,
                            entry.new_seller_cents,
                            entry.new_buyer_cny,
                            msg,
                            source="batch_relist_unknown", app_id=entry.app_id, submission=context,
                        )
                        row["outcomeUnknown"] = True
                        row["status"] = "unverified"
                        row["message"] = f"已撤单，重挂结果未知已锁定待核对: {msg}"
                    else:
                        row["status"] = "relist_failed"
                        row["message"] = f"已撤单，重挂失败: {msg}"
                    if outcome_unk:
                        row["needsReconciliation"] = True
                    else:
                        clear(entry)
                except Exception as save_exc:
                    row["remoteSucceeded"] = remote_ok
                    row["needsReconciliation"] = True
                    row["repriced"] = False
                    row["success"] = False
                    row["status"] = "ledger_error"
                    row["message"] = (
                        f"{'Steam 已受理重挂' if remote_ok else '已撤单'}，"
                        f"但台账写盘失败（需核对，未计入正常成功清单）: {save_exc}"
                    )
                    self._stop_with_message(
                        run_job_id,
                        run_abort_event,
                        f"挂单台账持久化失败，已熔断停止后续队列: {save_exc}",
                    )
                if getattr(sell_res, "session_expired", False):
                    self._stop_with_message(
                        run_job_id,
                        run_abort_event,
                        "登录态已失效，已熔断停止后续队列；请重新登录后再试",
                    )
                self._record_row(run_job_id, row, failed=not row["success"])
                if (getattr(sell_res, "rate_limited", False) or getattr(sell_res, "http_status", 0) == 429
                        or (not remote_ok and write_rate_limit_message(msg))):
                    self._stop_with_message(run_job_id, run_abort_event, WRITE_PAUSED)
                    break
                if not self._account_matches(start_acct):
                    self._stop_with_message(
                        run_job_id, run_abort_event, "账号已切换或登出，已中止旧账号批量重挂队列"
                    )
                    break
        except Exception as exc:
            self._stop_with_message(run_job_id, run_abort_event, f"批量重挂线程异常中断: {exc}")
        finally:
            inflight.close()
            try:
                cb_snapshot: Optional[Dict[str, Any]] = None
                with self._lock:
                    if self._job_id == run_job_id:
                        self._advance()
                        s = self._snapshot["summary"]
                        n_items = len(self._succ_hashes)
                        self._snapshot["succeededItemCount"] = n_items
                        self._snapshot["aborted"] = bool(run_abort_event.is_set())
                        if self._snapshot["aborted"] and self._snapshot["message"]:
                            final = self._snapshot["message"]
                        elif self._snapshot.get("action") == "cancel_only":
                            final = f"已撤回 {s['cancelled']}/{s['total']} 件挂单，饰品已退回你的 Steam 库存"
                            if s["failed"]:
                                final += f"，{s['failed']} 件失败"
                        else:
                            final = (
                                f"已处理 {s['processed']}/{s['total']} 件：撤回 {s['cancelled']} 件，"
                                f"成功重挂 {s['repriced']} 件（{n_items} 种饰品）"
                            )
                            if s["pending"]:
                                final += f"，其中 {s['pending']} 件待手机 Steam App 确认"
                            if s["failed"]:
                                final += f"，{s['failed']} 件失败"
                        if s["needsReconciliation"]:
                            final += f"，{s['needsReconciliation']} 件台账异常需核对"
                        drift_cnt = self._snapshot["skippedReasons"].get("priceDrifted", 0)
                        if drift_cnt:
                            final += f"，另有 {drift_cnt} 件因价格较预览波动超 5% 已跳过"
                        self._snapshot["message"] = final
                        self._snapshot["phaseText"] = final
                        cb_snapshot = copy.deepcopy(self._snapshot)
                # Run cache/valuation rebuild before publishing running=False so a
                # client immediately querying /api/state sees updated valuations.
                cb = self.on_relist_complete
                if cb is not None and cb_snapshot is not None and self._account_matches(start_acct):
                    cb(cb_snapshot)
            except Exception as fin_exc:
                with self._lock:
                    if self._job_id == run_job_id:
                        self._advance()
                        self._snapshot["aborted"] = True
                        if not self._snapshot.get("message"):
                            self._snapshot["message"] = f"批量重挂收尾异常: {fin_exc}"
                            self._snapshot["phaseText"] = self._snapshot["message"]
            finally:
                with self._lock:
                    if self._job_id == run_job_id:
                        self._advance()
                        self._snapshot["running"] = False
                        self._snapshot["currentPhase"] = "done"
                        self._snapshot["currentItem"] = None

    def _record_row(
        self,
        run_job_id: int,
        row: Dict[str, Any],
        failed: bool = False,
        accepted: bool = False,
        skipped: bool = False,
    ) -> None:
        with self._lock:
            if self._job_id != run_job_id:
                return
            self._advance()
            snap = self._snapshot
            snap["results"].append(row)
            s = snap["summary"]
            s["processed"] += 1
            if skipped:
                s["skipped"] += 1
            elif accepted:
                s["accepted"] += 1
            elif row.get("repriced") and not row.get("needsReconciliation"):
                s["repriced"] += 1
                s["accepted"] += 1
                if row.get("requiresConfirmation"):
                    s["pending"] += 1
                    snap["requiresConfirmation"] = True
                else:
                    s["listed"] += 1
                self._append_succeeded_incremental(row)
            elif failed or not row.get("success"):
                s["failed"] += 1
                if row.get("status") == "unverified":
                    s["unverified"] += 1
            if row.get("needsReconciliation"):
                s["needsReconciliation"] += 1
            snap["succeededItemCount"] = len(self._succ_hashes)

    def _append_succeeded_incremental(self, r: Dict[str, Any]) -> None:
        name = _merge_succeeded_row(
            self._succ_groups, self._succ_index, self._snapshot["succeededItems"], r
        )
        if name is not None:
            self._succ_hashes.add(name)
