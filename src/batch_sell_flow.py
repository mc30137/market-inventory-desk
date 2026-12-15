#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Real batch-sell queue coordinator (src/batch_sell_flow.py)
=========================================================
Turns the Apple UI's former fake progress animation into a real, auditable
`POST /market/sellitem/` queue with a four-state ledger, abort support and
structured per-asset results.
"""

from __future__ import annotations

import copy
import inspect
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from src.models import (
    AppConfig,
    ItemValuation,
    PyramidBatch,
    SellResult,
)
from src.storage import ListedAssetLedger


def filter_batches_for_ledger(
    valuation: ItemValuation,
    strategy: str,
    enable_pyramid: bool,
    blocked_asset_ids: Set[str],
    reference: bool = False,
) -> List[PyramidBatch]:
    """Clone batches with already-listed / pending assets removed."""
    source = (
        valuation.get_reference_batches(strategy, enable_pyramid)
        if reference
        else valuation.get_active_batches(strategy, enable_pyramid)
    )
    out: List[PyramidBatch] = []
    for batch in source:
        ids = [aid for aid in batch.asset_ids if aid not in blocked_asset_ids]
        if not ids:
            continue
        out.append(
            PyramidBatch(
                tier_index=batch.tier_index,
                asset_ids=ids,
                buyer_pays_cny=batch.buyer_pays_cny,
                seller_receives_cny=batch.seller_receives_cny,
                seller_receives_cents=batch.seller_receives_cents,
                tier_note=batch.tier_note,
            )
        )
    return out


class BatchSellCoordinator:
    """Thread-safe batch-sell job queue shared by the HTTP API and UI."""

    def __init__(
        self,
        client: Any,
        ledger: ListedAssetLedger,
        config: AppConfig,
    ) -> None:
        self.client = client
        self.ledger = ledger
        self.config = config
        self._lock = threading.RLock()
        self._abort_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._job_id = 0
        self._snapshot: Dict[str, Any] = self._empty_snapshot()
        self.on_batch_complete: Optional[Callable[[Dict[str, Any]], None]] = None

    @staticmethod
    def _empty_snapshot() -> Dict[str, Any]:
        return {
            "ok": True,
            "jobId": 0,
            "running": False,
            "aborted": False,
            "message": "",
            "summary": {
                "total": 0,
                "processed": 0,
                "accepted": 0,
                "pending": 0,
                "listed": 0,
                "failed": 0,
                "skipped": 0,
                "unverified": 0,
            },
            "results": [],
        }

    def status(self) -> Dict[str, Any]:
        with self._lock:
            snap = copy.deepcopy(self._snapshot)
            snap["ok"] = True
            return snap

    def abort(self) -> Dict[str, Any]:
        self._abort_event.set()
        with self._lock:
            self._snapshot["aborted"] = True
            self._snapshot["message"] = "已请求中止：当前正在发送的 1 件完成后停止后续队列"
            return copy.deepcopy(self._snapshot)

    def build_plan(
        self,
        valuations: Sequence[ItemValuation],
        strategy: str,
        enable_pyramid: bool,
        items: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Tuple[List[Tuple[ItemValuation, PyramidBatch, str]], int]:
        """Build (valuation, batch, asset_id) entries without trusting client prices."""
        selected: Optional[Dict[str, Optional[Set[int]]]] = None
        if items is not None:
            selected = {}
            for raw in items:
                if not isinstance(raw, dict):
                    continue
                name = str(raw.get("hashName") or "").strip()
                if not name:
                    continue
                if "tier" not in raw:
                    selected[name] = None
                    continue
                if name not in selected:
                    selected[name] = set()
                bucket = selected[name]
                if bucket is None:
                    continue
                raw_tier = raw.get("tier")
                if isinstance(raw_tier, int) and not isinstance(raw_tier, bool) and raw_tier > 0:
                    bucket.add(raw_tier)

        blocked = self.ledger.get_blocked_asset_ids()
        plan: List[Tuple[ItemValuation, PyramidBatch, str]] = []
        seen: Set[str] = set()
        skipped = 0

        for valuation in valuations:
            group = valuation.group
            has_override = bool(
                valuation.override_buyer_cny and valuation.override_buyer_cny > 0
            )
            if group.excluded_self_use:
                skipped += len(group.asset_ids) + len(
                    getattr(group, "cooldown_asset_ids", [])
                )
                continue
            if (valuation.halted_by_circuit_breaker or valuation.reservation_blocks(strategy)) and not has_override:
                skipped += len(group.asset_ids) + len(
                    getattr(group, "cooldown_asset_ids", [])
                )
                continue

            batches = valuation.get_active_batches(strategy, enable_pyramid)
            if selected is not None and group.market_hash_name not in selected:
                continue
            tiers = selected.get(group.market_hash_name) if selected is not None else None

            for batch in batches:
                if selected is not None and tiers is not None and batch.tier_index not in tiers:
                    continue
                for asset_id in batch.asset_ids:
                    aid = str(asset_id)
                    if aid in blocked or aid in seen:
                        skipped += 1
                        continue
                    seen.add(aid)
                    plan.append((valuation, batch, aid))

        return plan, skipped

    def start(
        self,
        valuations: Sequence[ItemValuation],
        strategy: str = "T1",
        enable_pyramid: bool = True,
        items: Optional[Sequence[Dict[str, Any]]] = None,
        async_mode: bool = False,
    ) -> Dict[str, Any]:
        with self._lock:
            if self._snapshot.get("running"):
                snap = copy.deepcopy(self._snapshot)
                snap["ok"] = False
                snap["message"] = "已有批量上架任务在运行，请等待完成或先中止"
                return snap

            validate = getattr(self.client, "validate_session_credentials", None)
            if callable(validate):
                valid, valid_msg = validate()
                if not valid:
                    self._job_id += 1
                    self._snapshot = self._empty_snapshot()
                    self._snapshot["ok"] = False
                    self._snapshot["jobId"] = self._job_id
                    self._snapshot["message"] = valid_msg
                    return copy.deepcopy(self._snapshot)

            plan, skipped = self.build_plan(
                valuations, strategy, enable_pyramid, items
            )
            self._job_id += 1
            self._abort_event.clear()
            self._snapshot = {
                "ok": True,
                "jobId": self._job_id,
                "running": bool(plan),
                "aborted": False,
                "message": "",
                "summary": {
                    "total": len(plan),
                    "processed": 0,
                    "accepted": 0,
                    "pending": 0,
                    "listed": 0,
                    "failed": 0,
                    "skipped": skipped,
                    "unverified": 0,
                },
                "results": [],
            }

            if not plan:
                self._snapshot["running"] = False
                self._snapshot["message"] = (
                    "当前没有可上架的商品（已全部排除自用、防卖飞锁仓、"
                    "低于心理底价或已在待确认队列中）"
                )
                return copy.deepcopy(self._snapshot)

            if async_mode:
                self._thread = threading.Thread(
                    target=self._run,
                    args=(plan,),
                    daemon=True,
                    name="SteamAutoFlipBatchSell",
                )
                self._thread.start()
                return copy.deepcopy(self._snapshot)

        # Synchronous mode: run outside the lock so status() remains responsive
        # from another HTTP thread (tests use this mode).
        self._run(plan)
        return self.status()

    def _run(
        self,
        plan: Sequence[Tuple[ItemValuation, PyramidBatch, str]],
    ) -> None:
        for valuation, batch, asset_id in plan:
            if self._abort_event.is_set():
                break
            try:
                result = self._sell_one(valuation, batch, asset_id)
            except Exception as exc:
                err_msg = f"上架异常（结果未知，已锁定待核对）: {exc}"
                result = {
                    "assetId": str(asset_id),
                    "hashName": valuation.group.market_hash_name,
                    "nameCn": valuation.group.market_name_cn,
                    "tier": batch.tier_index,
                    "tierLabel": batch.tier_note,
                    "buyerCny": float(batch.buyer_pays_cny),
                    "sellerCents": int(batch.seller_receives_cents),
                    "success": False,
                    "status": ListedAssetLedger.STATUS_UNVERIFIED,
                    "outcomeUnknown": True,
                    "skipped": False,
                    "requiresConfirmation": False,
                    "needsMobileConfirmation": False,
                    "needsEmailConfirmation": False,
                    "httpStatus": 0,
                    "sessionExpired": False,
                    "message": err_msg,
                }
                try:
                    self.ledger.mark_unverified(
                        asset_id,
                        valuation.group.market_hash_name,
                        batch.seller_receives_cents,
                        batch.buyer_pays_cny,
                        err_msg,
                        source="batch_sell_exception",
                    )
                except Exception:
                    pass
            with self._lock:
                self._snapshot["results"].append(result)
                summary = self._snapshot["summary"]
                summary["processed"] += 1
                if result.get("skipped"):
                    summary["skipped"] += 1
                elif result["success"]:
                    summary["accepted"] += 1
                    if result["status"] == ListedAssetLedger.STATUS_PENDING_CONFIRMATION:
                        summary["pending"] += 1
                    else:
                        summary["listed"] += 1
                else:
                    summary["failed"] += 1
                    if result["status"] == ListedAssetLedger.STATUS_UNVERIFIED:
                        summary["unverified"] += 1
                if result.get("sessionExpired"):
                    self._abort_event.set()
                    self._snapshot["aborted"] = True
                    self._snapshot["message"] = (
                        "登录态已失效，已熔断停止后续队列；请重新登录后再试"
                    )

        with self._lock:
            self._snapshot["running"] = False
            summary = self._snapshot["summary"]
            if not self._snapshot["message"]:
                if summary["total"] == 0:
                    self._snapshot["message"] = "没有可上架的商品"
                else:
                    self._snapshot["message"] = (
                        f"已处理 {summary['processed']}/{summary['total']} 件："
                        f"{summary['pending']} 件待手机确认，"
                        f"{summary['listed']} 件已直接上架，"
                        f"{summary['failed']} 件失败"
                    )
            self._snapshot["aborted"] = bool(self._abort_event.is_set())

        callback = self.on_batch_complete
        if callback is not None:
            try:
                callback(self.status())
            except Exception:
                pass

    def _sell_one(
        self,
        valuation: ItemValuation,
        batch: PyramidBatch,
        asset_id: str,
    ) -> Dict[str, Any]:
        group = valuation.group
        if self.ledger.is_blocked(asset_id):
            cur_status = self.ledger.get_status(asset_id)
            return {
                "assetId": str(asset_id),
                "hashName": group.market_hash_name,
                "nameCn": group.market_name_cn,
                "tier": batch.tier_index,
                "tierLabel": batch.tier_note,
                "buyerCny": round(float(batch.buyer_pays_cny), 2),
                "sellerCents": int(batch.seller_receives_cents),
                "success": False,
                "status": cur_status or ListedAssetLedger.STATUS_UNVERIFIED,
                "outcomeUnknown": False,
                "skipped": True,
                "requiresConfirmation": False,
                "needsMobileConfirmation": False,
                "needsEmailConfirmation": False,
                "httpStatus": 0,
                "sessionExpired": False,
                "message": f"资产已在锁仓状态 ({cur_status})，发单前二次复核已跳过",
            }
        sell = getattr(self.client, "sell_item_structured", None)
        if callable(sell):
            extra_kwargs: Dict[str, Any] = {}
            try:
                sig = inspect.signature(sell)
                params = sig.parameters
                accepts_var = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                )
                if accepts_var or "app_id" in params:
                    extra_kwargs["app_id"] = int(getattr(group, "app_id", 730) or 730)
                if accepts_var or "context_id" in params:
                    extra_kwargs["context_id"] = int(getattr(group, "context_id", 2) or 2)
            except (TypeError, ValueError):
                pass
            result: SellResult = sell(
                asset_id,
                batch.seller_receives_cents,
                group.market_hash_name,
                batch.buyer_pays_cny,
                **extra_kwargs,
            )
        else:
            extra_kwargs = {}
            try:
                sig = inspect.signature(self.client.sell_item)
                params = sig.parameters
                accepts_var = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                )
                if accepts_var or "app_id" in params:
                    extra_kwargs["app_id"] = int(getattr(group, "app_id", 730) or 730)
                if accepts_var or "context_id" in params:
                    extra_kwargs["context_id"] = int(getattr(group, "context_id", 2) or 2)
            except (TypeError, ValueError):
                pass
            ok, msg = self.client.sell_item(
                asset_id, batch.seller_receives_cents, **extra_kwargs
            )
            result = SellResult(
                asset_id=str(asset_id),
                market_hash_name=group.market_hash_name,
                success=bool(ok),
                message=str(msg),
                seller_cents=int(batch.seller_receives_cents),
                buyer_cny=float(batch.buyer_pays_cny),
                requires_confirmation=("确认" in str(msg)),
                needs_mobile_confirmation=("确认" in str(msg)),
            )

        status = ListedAssetLedger.STATUS_FAILED
        outcome_unknown = bool(getattr(result, "outcome_unknown", False))
        if result.success:
            if result.requires_confirmation:
                status = ListedAssetLedger.STATUS_PENDING_CONFIRMATION
                self.ledger.mark_pending(
                    asset_id,
                    group.market_hash_name,
                    result.seller_cents,
                    result.buyer_cny,
                    result.message,
                )
            else:
                status = ListedAssetLedger.STATUS_LISTED
                self.ledger.mark_listed(
                    asset_id,
                    group.market_hash_name,
                    result.seller_cents,
                    result.buyer_cny,
                    result.message,
                )
        elif outcome_unknown:
            status = ListedAssetLedger.STATUS_UNVERIFIED
            self.ledger.mark_unverified(
                asset_id,
                group.market_hash_name,
                result.seller_cents,
                result.buyer_cny,
                result.message or "发单结果未知，已锁定待核对",
                source="sell_unknown",
            )
        else:
            self.ledger.mark_failed(
                asset_id,
                group.market_hash_name,
                result.seller_cents,
                result.buyer_cny,
                result.message,
            )

        return {
            "assetId": str(asset_id),
            "hashName": group.market_hash_name,
            "nameCn": group.market_name_cn,
            "tier": batch.tier_index,
            "tierLabel": batch.tier_note,
            "buyerCny": round(float(result.buyer_cny or batch.buyer_pays_cny), 2),
            "sellerCents": int(result.seller_cents or batch.seller_receives_cents),
            "success": bool(result.success),
            "status": status,
            "outcomeUnknown": outcome_unknown,
            "skipped": False,
            "requiresConfirmation": bool(result.requires_confirmation),
            "needsMobileConfirmation": bool(result.needs_mobile_confirmation),
            "needsEmailConfirmation": bool(result.needs_email_confirmation),
            "httpStatus": int(result.http_status),
            "sessionExpired": bool(result.session_expired),
            "message": result.message,
        }
