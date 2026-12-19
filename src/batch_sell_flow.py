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

import contextlib
import copy
import inspect
import threading
from collections import Counter
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from src.feedback_evidence import new_run, record_plan, submission
from src.models import (
    AppConfig,
    ItemValuation,
    PyramidBatch,
    SellResult,
    write_rate_limit_message,
)
from src.storage import ListedAssetLedger, PersistenceManager
from src.trade_preview import PLAN_EXPIRED, TradePreviews

SellPlan = List[Tuple[ItemValuation, PyramidBatch, str]]
PlanKeys = Tuple[Tuple[int, int, str, str, int, int], ...]


def _plan_keys(plan: SellPlan) -> PlanKeys:
    return tuple(sorted(
        (v.group.app_id, v.group.context_id, v.group.market_hash_name, aid,
         b.seller_receives_cents, round(b.buyer_pays_cny * 100))
        for v, b, aid in plan
    ))


def filter_batches_for_ledger(
    valuation: ItemValuation,
    strategy: str,
    enable_pyramid: bool,
    blocked_asset_ids: Set[str],
    reference: bool = False,
    reservation_floor_cny: float = 0.0,
) -> List[PyramidBatch]:
    """Clone batches with already-listed / pending assets removed."""
    source = (
        valuation.get_reference_batches(strategy, enable_pyramid)
        if reference
        else valuation.get_active_batches(strategy, enable_pyramid, reservation_floor_cny)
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
        self._previews: TradePreviews[Tuple[str, bool, PlanKeys]] = TradePreviews()
        self.current_plan: Optional[
            Callable[[], Tuple[str, bool, SellPlan, int]]
        ] = None
        self.on_batch_complete: Optional[Callable[[Dict[str, Any]], None]] = None
        self.account_guard: Optional[Callable[[], Tuple[int, str]]] = None
        self._worker_active = False
        self.worker_registry_lock = threading.RLock()
        self.on_worker_started: Optional[Callable[[threading.Thread], None]] = None
        self.shared_start_lock: Optional[threading.RLock] = None
        self.other_running_check: Optional[Callable[[], bool]] = None
        self.stale_asset_ids_fn: Optional[Callable[[], Set[str]]] = None
        self.preflight_item_check: Optional[
            Callable[[ItemValuation, PyramidBatch, str, str], Optional[str]]
        ] = None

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

    def reset_for_account_change(self) -> None:
        with self._lock:
            self._abort_event.set()
            self._previews.clear()
            self._job_id += 1
            self._snapshot = self._empty_snapshot()
            self._snapshot["jobId"] = self._job_id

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
        stale_fallback_ids: Optional[Set[str]] = None,
        price_ttl_sec: Optional[float] = None,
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

        config_floor = self.config.reservation_floor()
        ttl = self.config.price_cache_ttl_sec if price_ttl_sec is None else price_ttl_sec
        if stale_fallback_ids is None and self.stale_asset_ids_fn is not None:
            stale_fallback_ids = self.stale_asset_ids_fn()
        blocked = blocked.union(stale_fallback_ids or ())
        for valuation in valuations:
            group = valuation.group
            batches = valuation.get_active_batches(
                strategy, enable_pyramid, reservation_floor_cny=config_floor
            )
            if group.excluded_self_use or not batches or not valuation.trade_quote_is_fresh(ttl):
                skipped += len(group.asset_ids) + len(group.cooldown_asset_ids)
                continue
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

    def preview(self) -> Dict[str, Any]:
        with self._lock:
            if self.current_plan is None or self.account_guard is None:
                return {"ok": False, "message": "当前无法预览批量上架"}
            account = self.account_guard()
            if not account[1]:
                return {"ok": False, "message": "请先连接 Steam 账号"}
            strategy, pyramid, plan, _ = self.current_plan()
            if account != self.account_guard():
                return {"ok": False, "message": PLAN_EXPIRED}
            if not plan:
                return {"ok": False, "message": "当前没有报价有效且可上架的饰品"}
            keys = _plan_keys(plan)
            counts = Counter((app, name, net, gross) for app, _, name, _, net, gross in keys)
            quantities = Counter((app, name) for app, _, name, _, _, _ in keys)
            review = {
                (v.group.app_id, v.group.market_hash_name)
                for v, _, _ in plan
                if v.metrics.history_note or (
                    strategy == "DEADLINE" and v.deadline_date
                    and v.metrics.bid1_volume < quantities[(v.group.app_id, v.group.market_hash_name)]
                )
            }
            return {
                "ok": True,
                "planId": self._previews.add(account, (strategy, pyramid, keys)),
                "strategy": strategy,
                "enablePyramid": pyramid,
                "total": len(keys),
                "reviewCount": len(review),
                "sellerTotalCents": sum(key[-2] for key in keys),
                "items": [
                    {"appId": app, "hashName": name, "sellerCents": net,
                     "buyerCents": gross, "count": count}
                    for (app, name, net, gross), count in counts.items()
                ],
            }

    def start(
        self,
        valuations: Sequence[ItemValuation],
        strategy: str = "T1",
        enable_pyramid: bool = True,
        items: Optional[Sequence[Dict[str, Any]]] = None,
        async_mode: bool = False,
        stale_fallback_ids: Optional[Set[str]] = None,
        price_ttl_sec: Optional[float] = None,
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
                    snap["message"] = "已有批量上架任务在运行，请等待完成或先中止"
                    return snap
                if callable(self.other_running_check) and self.other_running_check():
                    self._job_id += 1
                    self._snapshot = self._empty_snapshot()
                    self._snapshot["ok"] = False
                    self._snapshot["jobId"] = self._job_id
                    self._snapshot["message"] = (
                        "当前正在执行批量重挂任务，请等待完成或先中止后再执行批量上架"
                    )
                    return copy.deepcopy(self._snapshot)

                if getattr(self.ledger, "load_corrupted", False):
                    self._job_id += 1
                    self._snapshot = self._empty_snapshot()
                    self._snapshot["ok"] = False
                    self._snapshot["jobId"] = self._job_id
                    self._snapshot["message"] = (
                        "挂单台账文件 (listed_assets.json) 已损坏，为防止重复上架已停止发单；请先检查备份文件"
                    )
                    return copy.deepcopy(self._snapshot)

                excl_corrupted, excl_err = PersistenceManager.is_exclusion_file_corrupted(
                    getattr(self.config, "exclusion_file", "")
                )
                if excl_corrupted:
                    self._job_id += 1
                    self._snapshot = self._empty_snapshot()
                    self._snapshot["ok"] = False
                    self._snapshot["jobId"] = self._job_id
                    self._snapshot["message"] = (
                        "自用记忆文件已损坏，为防止误上架自用饰品已停止发单：" + excl_err
                    )
                    return copy.deepcopy(self._snapshot)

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

                start_acct = self.account_guard() if self.account_guard is not None else None
                if self.current_plan is not None:
                    if start_acct is None or start_acct != expected_account:
                        return dict(self._empty_snapshot(), ok=False, message=PLAN_EXPIRED)
                    preview = self._previews.get(plan_id, start_acct)
                    if preview is None:
                        return dict(self._empty_snapshot(), ok=False, message=PLAN_EXPIRED)
                    strategy, enable_pyramid, plan, skipped = self.current_plan()
                    self._previews.discard(plan_id)
                    if (preview != (strategy, enable_pyramid, _plan_keys(plan))
                            or start_acct != self.account_guard()):
                        return dict(self._empty_snapshot(), ok=False,
                                    message="库存、报价或策略已变化，请重新预览并确认")
                else:
                    plan, skipped = self.build_plan(
                        valuations, strategy, enable_pyramid, items, stale_fallback_ids, price_ttl_sec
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

                run_steam_id = str(getattr(self.ledger, "active_steam_id", "") or "").strip()

                self._worker_active = True
                if async_mode:
                    self._thread = threading.Thread(
                        target=self._run,
                        args=(plan, strategy, start_acct, run_steam_id),
                        daemon=True,
                        name="SteamAutoFlipBatchSell",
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
                        self._snapshot.update(ok=False, running=False, aborted=True,
                                              message=f"交易线程启动失败: {exc}")
                    return copy.deepcopy(self._snapshot)

        # Synchronous mode: run outside the lock so status() remains responsive
        # from another HTTP thread (tests use this mode).
        with self._lock:
            run_job_id = self._job_id
        self._run(plan, strategy, start_acct, run_steam_id)
        with self._lock:
            if self._job_id != run_job_id:
                snap = copy.deepcopy(self._snapshot)
                snap["aborted"] = True
                snap["message"] = "账号已切换或登出，已中止旧账号批量上架队列"
                return snap
            snap = copy.deepcopy(self._snapshot)
            snap["ok"] = True
            return snap

    def is_worker_active(self) -> bool:
        with self._lock:
            return self._worker_active

    def _run(self, *args, **kwargs) -> None:
        try:
            self._run_plan(*args, **kwargs)
        finally:
            with self._lock:
                self._worker_active = False
                self._snapshot["running"] = False

    def _run_plan(
        self,
        plan: Sequence[Tuple[ItemValuation, PyramidBatch, str]],
        strategy: str = "T1",
        start_acct: Optional[Tuple[int, str]] = None,
        run_steam_id: Optional[str] = None,
    ) -> None:
        if run_steam_id is None:
            run_steam_id = str(getattr(self.ledger, "active_steam_id", "") or "").strip()
        run = new_run()
        record_plan(self.ledger, run_steam_id, run,
                    ((v.group.app_id, v.group.market_hash_name, aid,
                      submission(run, strategy, v, getattr(self.config, "target_sell_by_date", "")),
                      batch.buyer_pays_cny) for v, batch, aid in plan))
        for valuation, batch, asset_id in plan:
            if self._abort_event.is_set():
                break
            if (
                start_acct is not None
                and callable(self.account_guard)
                and self.account_guard() != start_acct
            ):
                self._abort_event.set()
                with self._lock:
                    if not self._snapshot["running"]:
                        return
                    self._snapshot["aborted"] = True
                    self._snapshot["message"] = "账号已切换或登出，已中止旧账号批量上架队列"
                break
            context = submission(run, strategy, valuation, getattr(self.config, "target_sell_by_date", ""))
            try:
                result = self._sell_one(
                    valuation, batch, asset_id, strategy=strategy, start_acct=start_acct,
                    run_steam_id=run_steam_id, context=context,
                )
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
                        source="batch_sell_exception", submission=context,
                        steam_id=run_steam_id, app_id=valuation.group.app_id,
                    )
                except Exception as save_exc:
                    self._abort_event.set()
                    with self._lock:
                        if not self._snapshot["running"]:
                            return
                        self._snapshot["aborted"] = True
                        self._snapshot["message"] = (
                            f"挂单台账持久化失败，已熔断停止后续队列: {save_exc}"
                        )
            with self._lock:
                if not self._snapshot["running"]:
                    return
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
                if result.get("rateLimited") or (not result["success"] and write_rate_limit_message(result["message"])):
                    self._abort_event.set()
                    self._snapshot["message"] = "Steam 写入限流 (HTTP 429)，已暂停批量上架，请稍后重试"
                    break
                if result.get("sessionExpired"):
                    self._abort_event.set()
                    self._snapshot["aborted"] = True
                    self._snapshot["message"] = (
                        "登录态已失效，已熔断停止后续队列；请重新登录后再试"
                    )

        with self._lock:
            if not self._snapshot["running"]:
                return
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
        strategy: str = "T1",
        start_acct: Optional[Tuple[int, str]] = None,
        run_steam_id: Optional[str] = None,
        context=None,
    ) -> Dict[str, Any]:
        if run_steam_id is None:
            run_steam_id = str(getattr(self.ledger, "active_steam_id", "") or "").strip()
        group = valuation.group

        def _skip_result(status_str: str, msg: str) -> Dict[str, Any]:
            return {
                "assetId": str(asset_id),
                "hashName": group.market_hash_name,
                "nameCn": group.market_name_cn,
                "tier": batch.tier_index,
                "tierLabel": batch.tier_note,
                "buyerCny": round(float(batch.buyer_pays_cny), 2),
                "sellerCents": int(batch.seller_receives_cents),
                "success": False,
                "status": status_str,
                "outcomeUnknown": False,
                "skipped": True,
                "requiresConfirmation": False,
                "needsMobileConfirmation": False,
                "needsEmailConfirmation": False,
                "httpStatus": 0,
                "sessionExpired": False,
                "message": msg,
            }

        if getattr(self.ledger, "load_corrupted", False):
            self._abort_event.set()
            return _skip_result(
                ListedAssetLedger.STATUS_UNVERIFIED,
                "挂单台账文件已损坏，发单前复核已中止",
            )
        excl_corrupted, excl_err = PersistenceManager.is_exclusion_file_corrupted(
            getattr(self.config, "exclusion_file", "")
        )
        if excl_corrupted:
            self._abort_event.set()
            return _skip_result(
                ListedAssetLedger.STATUS_FAILED,
                "自用记忆文件已损坏，发单前复核已中止：" + excl_err,
            )
        if getattr(valuation, "quote_is_placeholder", False):
            return _skip_result(
                ListedAssetLedger.STATUS_FAILED,
                "缺少真实有效盘口，发单前复核已跳过",
            )
        if (
            start_acct is not None
            and callable(self.account_guard)
            and self.account_guard() != start_acct
        ):
            self._abort_event.set()
            return _skip_result(
                ListedAssetLedger.STATUS_CANCELLED,
                "账号已切换或登出，发单前复核已中止",
            )
        if self.ledger.is_blocked(asset_id):
            cur_status = self.ledger.get_status(asset_id)
            return _skip_result(
                cur_status or ListedAssetLedger.STATUS_UNVERIFIED,
                f"资产已在锁仓状态 ({cur_status})，发单前二次复核已跳过",
            )
        if callable(self.preflight_item_check):
            preflight_err = self.preflight_item_check(
                valuation, batch, str(asset_id), strategy
            )
            if preflight_err:
                return _skip_result(ListedAssetLedger.STATUS_CANCELLED, preflight_err)
        if start_acct is not None and self.account_guard is not None and self.account_guard() != start_acct:
            self._abort_event.set()
            return _skip_result(ListedAssetLedger.STATUS_CANCELLED, "账号已切换或登出，已中止发单")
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
        try:
            if result.success and not outcome_unknown:
                if result.requires_confirmation:
                    status = ListedAssetLedger.STATUS_PENDING_CONFIRMATION
                    self.ledger.mark_pending(
                        asset_id,
                        group.market_hash_name,
                        result.seller_cents,
                        result.buyer_cny,
                        result.message,
                        submission=context, steam_id=run_steam_id, app_id=valuation.group.app_id,
                    )
                else:
                    status = ListedAssetLedger.STATUS_LISTED
                    self.ledger.mark_listed(
                        asset_id,
                        group.market_hash_name,
                        result.seller_cents,
                        result.buyer_cny,
                        result.message,
                        submission=context, steam_id=run_steam_id, app_id=valuation.group.app_id,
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
                    submission=context, steam_id=run_steam_id, app_id=valuation.group.app_id,
                )
            else:
                self.ledger.mark_failed(
                    asset_id,
                    group.market_hash_name,
                    result.seller_cents,
                    result.buyer_cny,
                    result.message,
                    steam_id=run_steam_id, app_id=valuation.group.app_id,
                )
        except Exception as save_exc:
            self._abort_event.set()
            with self._lock:
                if not self._snapshot["running"]:
                    raise
                self._snapshot["aborted"] = True
                self._snapshot["message"] = (
                    f"挂单台账持久化失败，已熔断停止后续队列: {save_exc}"
                )
            result.message = f"{result.message}（台账写盘失败，队列已熔断: {save_exc}）"

        return {
            "assetId": str(asset_id),
            "hashName": group.market_hash_name,
            "nameCn": group.market_name_cn,
            "tier": batch.tier_index,
            "tierLabel": batch.tier_note,
            "buyerCny": round(float(result.buyer_cny or batch.buyer_pays_cny), 2),
            "sellerCents": int(result.seller_cents or batch.seller_receives_cents),
            "success": bool(result.success and not outcome_unknown),
            "status": status,
            "outcomeUnknown": outcome_unknown,
            "skipped": False,
            "requiresConfirmation": bool(result.requires_confirmation),
            "needsMobileConfirmation": bool(result.needs_mobile_confirmation),
            "needsEmailConfirmation": bool(result.needs_email_confirmation),
            "httpStatus": int(result.http_status),
            "rateLimited": bool(getattr(result, "rate_limited", False) or result.http_status == 429),
            "sessionExpired": bool(result.session_expired),
            "message": result.message,
        }
