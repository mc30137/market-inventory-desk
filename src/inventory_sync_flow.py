#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Thread-safe inventory synchronization coordinator (src/inventory_sync_flow.py)
==============================================================================
One background job owns every inventory pull (startup, manual button, wizard).
The HTTP API can therefore return immediately and the UI can render a real
`fetching_inventory` / `fetching_market` state instead of an empty inventory.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Callable, Dict, Optional

from src.models import supported_kwargs

ProgressCallback = Callable[[str, int, int, str], None]


class InventorySyncCoordinator:
    """Single-flight inventory sync with a small, serializable state snapshot."""

    STATE_IDLE = "idle"
    STATE_RESTORING_SESSION = "restoring_session"
    STATE_SYNCING_BUFF = "syncing_buff"
    STATE_FETCHING_INVENTORY = "fetching_inventory"
    STATE_FETCHING_MARKET = "fetching_market"
    STATE_READY = "ready"
    STATE_RATE_LIMITED = "rate_limited"
    STATE_ERROR = "error"

    def __init__(self, backend: Any) -> None:
        self.backend = backend
        self._lock = threading.RLock()
        self._cancel_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started_at: float = 0.0
        self._finished_at: float = 0.0
        self._job_id: int = 0
        self._account_gen: int = -1
        self._snapshot: Dict[str, Any] = self._empty_snapshot()

    @staticmethod
    def _empty_snapshot() -> Dict[str, Any]:
        return {
            "ok": True,
            "started": False,
            "state": InventorySyncCoordinator.STATE_IDLE,
            "inProgress": False,
            "phaseText": "",
            "currentIndex": 0,
            "totalGroups": 0,
            "currentItemName": "",
            "startedAt": 0.0,
            "finishedAt": 0.0,
            "elapsedSec": 0.0,
            "error": "",
            "rateLimitRetryAfterSec": 0,
        }

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            snap = dict(self._snapshot)
            if snap.get("inProgress") and self._started_at > 0:
                snap["elapsedSec"] = round(time.time() - self._started_at, 1)
            return snap

    def is_running(self) -> bool:
        with self._lock:
            return bool(self._snapshot.get("inProgress"))

    def cancel(self) -> None:
        self._cancel_event.set()
        with self._lock:
            if self._snapshot.get("inProgress"):
                self._snapshot["phaseText"] = "正在请求中止当前库存同步..."

    def _set(self, job_id: Optional[int] = None, **updates: Any) -> None:
        with self._lock:
            if job_id is not None and job_id != self._job_id:
                return
            self._snapshot.update(updates)

    def _progress(
        self,
        state: str,
        index: int,
        total: int,
        name: str,
        job_id: Optional[int] = None,
    ) -> None:
        if state == self.STATE_FETCHING_MARKET:
            phase = (
                f"正在分析第 {index}/{total} 款：{name}"
                if total > 0
                else f"正在加载库存行情：{name}"
            )
        else:
            phase = name or "正在加载真实库存..."
        self._set(
            job_id=job_id,
            state=state,
            inProgress=True,
            phaseText=phase,
            currentIndex=int(index),
            totalGroups=int(total),
            currentItemName=name,
        )

    @staticmethod
    def _is_rate_limit_message(message: str) -> bool:
        text = str(message or "")
        lower = text.lower()
        return bool(
            re.search(r"\b429\b", lower)
            or "限速" in text
            or "限流" in text
            or "too many requests" in lower
            or re.search(r"\brate[\s_-]*limit", lower)
        )

    def _run(
        self,
        sync_buff: bool,
        incremental: bool = True,
        force_listing_sync: bool = False,
        job_id: Optional[int] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        ev = cancel_event if cancel_event is not None else self._cancel_event
        jid = job_id if job_id is not None else self._job_id

        def _prog_cb(state: str, index: int, total: int, name: str) -> None:
            self._progress(state, index, total, name, job_id=jid)

        try:
            if sync_buff:
                self._set(
                    job_id=jid,
                    state=self.STATE_SYNCING_BUFF,
                    inProgress=True,
                    phaseText="正在同步 BUFF 买单成本...",
                )
                try:
                    self.backend.sync_buff_orders("")
                except Exception as exc:
                    # BUFF failure must never prevent Steam inventory loading.
                    warning = f"BUFF 成本同步失败 ({type(exc).__name__})"
                    logging.getLogger(__name__).warning(warning)
                    self._set(job_id=jid, warning=warning)

            if ev.is_set():
                self._finish_cancelled(job_id=jid)
                return

            self._set(
                job_id=jid,
                state=self.STATE_FETCHING_INVENTORY,
                inProgress=True,
                phaseText=(
                    "正在核对库存变化（增量同步）..."
                    if incremental
                    else "正在全量刷新盘口行情..."
                ),
                currentIndex=0,
                totalGroups=0,
                currentItemName="",
            )
            fetch = self.backend.fetch_real_inventory
            ok, message = fetch(
                progress_cb=_prog_cb,
                cancel_event=ev,
                incremental=incremental,
                **supported_kwargs(fetch, force_listing_sync=force_listing_sync),
            )
            if ev.is_set():
                self._finish_cancelled(job_id=jid)
                return

            if not ok and self._is_rate_limit_message(message):
                self._set(
                    job_id=jid,
                    state=self.STATE_RATE_LIMITED,
                    ok=False,
                    inProgress=False,
                    phaseText=f"Steam 限速：{message}",
                    error=str(message or ""),
                    rateLimitRetryAfterSec=30,
                    finishedAt=time.time(),
                )
            elif ok:
                self._set(
                    job_id=jid,
                    state=self.STATE_READY,
                    ok=True,
                    inProgress=False,
                    phaseText=str(message or "真实库存已加载"),
                    error="",
                    finishedAt=time.time(),
                )
            else:
                self._set(
                    job_id=jid,
                    state=self.STATE_ERROR,
                    ok=False,
                    inProgress=False,
                    phaseText=str(message or "库存加载失败"),
                    error=str(message or "库存加载失败"),
                    finishedAt=time.time(),
                )
        except Exception as exc:
            self._set(
                job_id=jid,
                state=self.STATE_ERROR,
                ok=False,
                inProgress=False,
                phaseText=f"库存加载失败：{exc}",
                error=str(exc),
                finishedAt=time.time(),
            )
        finally:
            with self._lock:
                if jid == self._job_id:
                    if self._snapshot.get("inProgress"):
                        self._snapshot["inProgress"] = False
                    if self._started_at > 0:
                        self._snapshot["elapsedSec"] = round(
                            time.time() - self._started_at, 1
                        )

    def _finish_cancelled(self, job_id: Optional[int] = None) -> None:
        self._set(
            job_id=job_id,
            state=self.STATE_IDLE,
            inProgress=False,
            phaseText="库存同步已取消",
            error="",
            finishedAt=time.time(),
        )

    def start(
        self,
        async_mode: bool = True,
        sync_buff: bool = False,
        force_restart: bool = False,
        incremental: bool = True,
        force_listing_sync: bool = False,
    ) -> Dict[str, Any]:
        """Start one sync job.  A second caller reuses the in-flight job."""
        with self._lock:
            cur_acct_gen = int(getattr(self.backend, "_account_generation", 0) or 0)
            running = bool(self._snapshot.get("inProgress"))
            thread_alive = bool(self._thread and self._thread.is_alive())
            if running or thread_alive:
                if self._account_gen == cur_acct_gen:
                    if not force_restart:
                        snap = self.snapshot()
                        snap["ok"] = True
                        snap["started"] = False
                        snap["message"] = "库存同步正在进行中，已复用当前任务"
                        return snap
                    self._cancel_event.set()
                    snap = self.snapshot()
                    snap["ok"] = True
                    snap["started"] = False
                    snap["message"] = "已请求中止旧任务；请稍后再次点击刷新"
                    return snap
                # Account changed/logged out: cancel old job and start a fresh one immediately.
                self._cancel_event.set()

            self._cancel_event = threading.Event()
            job_ev = self._cancel_event
            self._job_id += 1
            job_id = self._job_id
            self._account_gen = cur_acct_gen
            self._started_at = time.time()
            self._finished_at = 0.0
            self._snapshot = self._empty_snapshot()
            self._snapshot.update(
                {
                    "started": True,
                    "state": self.STATE_RESTORING_SESSION,
                    "inProgress": True,
                    "phaseText": "正在恢复登录会话并准备拉取库存...",
                    "startedAt": self._started_at,
                    "jobId": job_id,
                }
            )
            self._thread = threading.Thread(
                target=self._run,
                args=(
                    bool(sync_buff),
                    bool(incremental),
                    bool(force_listing_sync),
                    job_id,
                    job_ev,
                ),
                daemon=True,
                name="SteamAutoFlipInventorySync",
            )

        if async_mode:
            self._thread.start()
            return self.snapshot()

        self._run(
            bool(sync_buff),
            bool(incremental),
            bool(force_listing_sync),
            job_id,
            job_ev,
        )
        return self.snapshot()
