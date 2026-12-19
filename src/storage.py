#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Local Configuration, Self-Use Memory & Inventory Snapshot Cache (src/storage.py)
================================================================================
Handles reading/writing `config.json`, `excluded_items.json` (schema v2 user
self-use memory), `listed_assets.json`, and `inventory_cache.json` (v1.7
`assetid`-level inventory + valuation snapshot used by the incremental diff).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import math
from decimal import Decimal, InvalidOperation
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Set, Tuple

from src.models import (
    AppConfig,
    InventoryGroup,
    ItemValuation,
    PricePoint,
    history_to_cache_rows,
    strict_supported_app_id,
    valid_sell_inventory,
)

_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: Dict[str, threading.RLock] = {}


def _get_path_lock(path: str) -> threading.RLock:
    key = os.path.abspath(str(path or "default.json"))
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def _atomic_write_json(
    path: str,
    payload: Any,
    *,
    indent: Optional[int] = 2,
    separators: Optional[Tuple[str, str]] = None,
) -> None:
    if not path:
        return
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path) or "."
    os.makedirs(parent, exist_ok=True)
    lock = _get_path_lock(abs_path)
    with lock:
        tmp_path = ""
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=parent,
                prefix=os.path.basename(abs_path) + ".",
                suffix=".tmp",
                delete=False,
            ) as tf:
                tmp_path = tf.name
                json.dump(
                    payload,
                    tf,
                    ensure_ascii=False,
                    indent=indent,
                    separators=separators,
                )
                tf.flush()
                os.fsync(tf.fileno())
            os.replace(tmp_path, abs_path)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass

class PersistenceManager:
    @staticmethod
    def load_config(path: str = "config.json") -> AppConfig:
        cfg = AppConfig(config_file=path)
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    # Preserve fractional digits until each setting's type is known.
                    data = json.load(f, parse_float=str)
                    for k, v in data.items():
                        if k not in vars(cfg) or k == "config_file":
                            continue
                        default = getattr(cfg, k)
                        if k == "app_id":
                            v = strict_supported_app_id(v)
                            if not v:
                                continue
                        elif k == "min_acceptable_price_cny" and v is None:
                            pass
                        elif isinstance(default, bool):
                            if not isinstance(v, bool):
                                token = str(v).strip().lower()
                                if token not in ("true", "1", "yes", "false", "0", "no"):
                                    continue
                                v = token in ("true", "1", "yes")
                        elif isinstance(default, int):
                            if isinstance(v, bool):
                                continue
                            try:
                                if isinstance(v, int):
                                    iv = v
                                else:
                                    number = Decimal(str(v).strip())
                                    if (not number.is_finite() or not math.isfinite(float(number))
                                            or number != number.to_integral_value()):
                                        continue
                                    iv = int(number)
                            except (InvalidOperation, TypeError, ValueError, OverflowError):
                                continue
                            min_int = 0 if k == "read_max_retries" else 1
                            if iv < min_int:
                                continue
                            v = iv
                        elif isinstance(default, float) or k == "min_acceptable_price_cny":
                            if isinstance(v, bool):
                                continue
                            try:
                                fv = float(v)
                            except (TypeError, ValueError, OverflowError):
                                continue
                            strict_pos = k in (
                                "deadline_urgent_hours", "stale_reprice_days",
                                "price_cache_ttl_sec", "cooldown_price_cache_ttl_sec",
                                "pricing_floor_ratio", "median_floor_ratio",
                                "default_assumed_cash_ratio", "read_timeout_sec",
                            )
                            if not math.isfinite(fv) or fv < 0 or (strict_pos and fv == 0):
                                continue
                            v = fv
                        setattr(cfg, k, v)
            except (OSError, ValueError, AttributeError) as exc:
                logging.getLogger(__name__).warning("配置读取失败 (%s)", type(exc).__name__)
        if cfg.delay_max_sec < cfg.delay_min_sec:
            cfg.delay_max_sec = cfg.delay_min_sec
        # "记住登录"关闭时，不把磁盘上的历史 Cookie 再恢复进内存。
        if not bool(getattr(cfg, "remember_login", True)):
            cfg.steam_login_secure = ""
            cfg.session_id = ""
            cfg.buff_session = ""
            cfg.buff_device_id = ""
            cfg.login_session_saved_at = ""
        if not cfg.steam_id and cfg.steam_login_secure:
            raw = urllib.parse.unquote(cfg.steam_login_secure)
            if "||" in raw:
                cid = raw.split("||")[0].strip()
                if cid.isdigit() and len(cid) == 17:
                    cfg.steam_id = cid
        if isinstance(getattr(cfg, "enabled_app_ids", None), (list, tuple, set)):
            normalized_apps: List[int] = []
            for item in cfg.enabled_app_ids:
                val = strict_supported_app_id(item)
                if val and val not in normalized_apps:
                    normalized_apps.append(val)
            cfg.enabled_app_ids = normalized_apps or [730, 570]
        else:
            cfg.enabled_app_ids = [730, 570]
        return cfg

    @staticmethod
    def save_config(cfg: AppConfig, include_secrets: Optional[bool] = None) -> None:
        """Persist config.json.

        `include_secrets=False` (or `cfg.remember_login=False`) keeps the
        in-memory cookies intact for the current session but writes blank
        cookie fields to disk, so turning off "记住登录" never leaves
        credentials behind.
        """
        write_secrets = (
            bool(cfg.remember_login)
            if include_secrets is None
            else (bool(include_secrets) and bool(cfg.remember_login))
        )
        data = {
            "steam_id": cfg.steam_id,
            "enabled_app_ids": cfg.get_enabled_app_ids(),
            "session_id": cfg.session_id if write_secrets else "",
            "steam_login_secure": cfg.steam_login_secure if write_secrets else "",
            "remember_login": cfg.remember_login,
            "login_session_saved_at": cfg.login_session_saved_at if write_secrets else "",
            "proxy_url": cfg.proxy_url,
            "steam_direct": cfg.steam_direct,
            "steam_proxy_fallback": cfg.steam_proxy_fallback,
            "buff_session": cfg.buff_session if write_secrets else "",
            "buff_device_id": cfg.buff_device_id if write_secrets else "",
            "strategy": cfg.strategy,
            "target_sell_by_date": getattr(cfg, "target_sell_by_date", ""),
            "deadline_urgent_hours": getattr(cfg, "deadline_urgent_hours", 36.0),
            "stale_reprice_days": float(getattr(cfg, "stale_reprice_days", 3.0) or 3.0),
            "max_listings_per_item": cfg.max_listings_per_item,
            "price_cache_ttl_sec": cfg.price_cache_ttl_sec,
            "enable_pyramid": cfg.enable_pyramid,
            "patrol_enabled": bool(getattr(cfg, "patrol_enabled", False)),
            "pyramid_min_qty": cfg.pyramid_min_qty,
            "min_price_cny": cfg.min_price_cny,
            "min_acceptable_price_cny": cfg.min_acceptable_price_cny,
            "pricing_floor_ratio": cfg.pricing_floor_ratio,
            "delay_min_sec": cfg.delay_min_sec,
            "delay_max_sec": cfg.delay_max_sec,
            "steamdt_api_key": cfg.steamdt_api_key,
            "csqaq_api_token": cfg.csqaq_api_token,
        }
        _atomic_write_json(cfg.config_file, data)

    # ------------------------------------------------------------------
    # Self-use memory (schema v3)
    # ------------------------------------------------------------------
    # v1.9: v2 files written before the trade-protected fix could still carry
    # the old program-generated exclusion list.  Bumping the schema clears it
    # exactly once more (buy costs are preserved and the cleared names are
    # archived under `legacy_cleared_hashes` for reference).
    EXCLUSION_SCHEMA_VERSION = 3
    last_exclusion_load_error: str = ""

    @classmethod
    def _read_exclusion_state(cls, path: str) -> Tuple[Dict[str, Any], bool]:
        """Return `(parsed_dict, is_corrupted)`. Never clobbers an unreadable file."""
        if not path or not os.path.exists(path):
            cls.last_exclusion_load_error = ""
            return {}, False
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                cls.last_exclusion_load_error = f"{path} 格式异常（非 JSON 对象）"
                return {}, True
            for key in ("buy_costs", "manual_buy_costs", "sell_by_dates"):
                if key in data and not isinstance(data[key], dict):
                    cls.last_exclusion_load_error = f"自用记忆字段 {key} 格式异常"
                    return {}, True
            cls.last_exclusion_load_error = ""
            return data, False
        except Exception as exc:
            cls.last_exclusion_load_error = f"读取自用记忆失败 ({path}): {exc}"
            return {}, True

    @staticmethod
    def _read_exclusion_file(path: str) -> Dict[str, Any]:
        data, _corrupted = PersistenceManager._read_exclusion_state(path)
        return data

    @classmethod
    def _migrate_exclusion_dict(cls, data: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
        """Apply one-time v2->v3 cleanup while preserving costs, dates & archives."""
        if not data:
            return {
                "schema_version": cls.EXCLUSION_SCHEMA_VERSION,
                "user_excluded_hashes": [],
                "user_excluded_asset_ids": [],
                "buy_costs": {},
                "manual_buy_costs": {},
                "sell_by_dates": {},
                "legacy_cleared_hashes": [],
            }, False
        try:
            schema = int(data.get("schema_version") or 0)
        except (TypeError, ValueError):
            schema = 0

        costs: Dict[str, float] = {}
        for k, v in (data.get("buy_costs") or {}).items():
            try:
                fv = float(v or 0)
                if fv > 0:
                    costs[str(k)] = round(fv, 2)
            except (TypeError, ValueError):
                continue

        manual: Dict[str, float] = {}
        for k, v in (data.get("manual_buy_costs") or {}).items():
            try:
                cost = round(float(v), 2)
            except (ValueError, TypeError, OverflowError):
                continue
            if math.isfinite(cost) and cost > 0 and not isinstance(v, bool):
                manual[str(k)] = cost
        costs.update(manual)

        dates: Dict[str, str] = {}
        for k, v in (data.get("sell_by_dates") or {}).items():
            s = str(v or "").strip()
            if s:
                dates[str(k)] = s

        existing_cleared = [
            str(x) for x in (data.get("legacy_cleared_hashes") or []) if str(x)
        ]

        if schema < cls.EXCLUSION_SCHEMA_VERSION:
            legacy = [
                str(x)
                for x in (
                    data.get("user_excluded_hashes") or data.get("excluded") or []
                )
                if str(x)
            ]
            return {
                "schema_version": cls.EXCLUSION_SCHEMA_VERSION,
                "user_excluded_hashes": [],
                "user_excluded_asset_ids": [],
                "buy_costs": costs,
                "manual_buy_costs": manual,
                "sell_by_dates": dates,
                "legacy_cleared_hashes": sorted(set(existing_cleared + legacy)),
            }, True

        return {
            "schema_version": cls.EXCLUSION_SCHEMA_VERSION,
            "user_excluded_hashes": sorted(
                {str(x) for x in (data.get("user_excluded_hashes") or []) if str(x).strip()}
            ),
            "user_excluded_asset_ids": sorted(
                {str(a) for a in (data.get("user_excluded_asset_ids") or []) if str(a).strip()}
            ),
            "buy_costs": costs,
            "manual_buy_costs": manual,
            "sell_by_dates": dates,
            "legacy_cleared_hashes": sorted(set(existing_cleared)),
        }, False

    @staticmethod
    def _write_exclusion_file(path: str, data: Dict[str, Any]) -> None:
        payload = {
            "schema_version": PersistenceManager.EXCLUSION_SCHEMA_VERSION,
            "user_excluded_hashes": sorted(
                {str(x) for x in (data.get("user_excluded_hashes") or []) if str(x).strip()}
            ),
            "user_excluded_asset_ids": sorted(
                {str(a) for a in (data.get("user_excluded_asset_ids") or []) if str(a).strip()}
            ),
            "manual_buy_costs": dict(data.get("manual_buy_costs") or {}),
            "buy_costs": {
                str(k): round(float(v), 2)
                for k, v in {**data.get("buy_costs", {}), **data.get("manual_buy_costs", {})}.items()
                if float(v or 0) > 0
            },
            "sell_by_dates": {
                str(k): str(v).strip()
                for k, v in (data.get("sell_by_dates") or {}).items()
                if str(v or "").strip()
            },
        }
        cleared = [str(x) for x in (data.get("legacy_cleared_hashes") or []) if str(x)]
        if cleared:
            payload["legacy_cleared_hashes"] = sorted(set(cleared))
        _atomic_write_json(path, payload)

    @staticmethod
    def set_item_self_use(
        hash_name: str, excluded: bool, path: str = "excluded_items.json"
    ) -> bool:
        """Persist one explicit user toggle; returns False if persistence failed."""
        name = str(hash_name or "").strip()
        if not name:
            return False
        with _get_path_lock(path):
            raw, corrupted = PersistenceManager._read_exclusion_state(path)
            if corrupted:
                return False
            state, _ = PersistenceManager._migrate_exclusion_dict(raw)
            hashes = set(state["user_excluded_hashes"])
            if excluded:
                hashes.add(name)
            else:
                hashes.discard(name)
            state["user_excluded_hashes"] = sorted(hashes)
            try:
                PersistenceManager._write_exclusion_file(path, state)
                return True
            except Exception as exc:
                PersistenceManager.last_exclusion_load_error = (
                    f"写入自用记忆失败 ({path}): {exc}"
                )
                return False

    @staticmethod
    def load_manual_buy_costs(path: str = "excluded_items.json") -> Dict[str, float]:
        with _get_path_lock(path):
            raw, corrupted = PersistenceManager._read_exclusion_state(path)
            if corrupted:
                return {}
            return PersistenceManager._migrate_exclusion_dict(raw)[0]["manual_buy_costs"]

    @staticmethod
    def save_manual_buy_cost(hash_name: str, cost: float, path: str = "excluded_items.json") -> bool:
        name = str(hash_name or "").strip()
        if not name or isinstance(cost, bool) or not math.isfinite(cost) or round(cost, 2) <= 0:
            return False
        with _get_path_lock(path):
            raw, corrupted = PersistenceManager._read_exclusion_state(path)
            if corrupted:
                return False
            state, _ = PersistenceManager._migrate_exclusion_dict(raw)
            state["manual_buy_costs"][name] = state["buy_costs"][name] = round(cost, 2)
            try:
                PersistenceManager._write_exclusion_file(path, state)
                return True
            except Exception:
                return False

    @staticmethod
    def clear_manual_buy_cost(hash_name: str, path: str = "excluded_items.json") -> bool:
        return PersistenceManager.clear_buy_cost(hash_name, path)

    @staticmethod
    def clear_buy_cost(hash_name: str, path: str = "excluded_items.json") -> bool:
        """Explicitly remove a user's saved buy cost for `hash_name`."""
        name = str(hash_name or "").strip()
        if not name:
            return False
        with _get_path_lock(path):
            raw, corrupted = PersistenceManager._read_exclusion_state(path)
            if corrupted:
                return False
            state, _ = PersistenceManager._migrate_exclusion_dict(raw)
            costs = dict(state["buy_costs"])
            costs.pop(name, None)
            state["manual_buy_costs"].pop(name, None)
            state["buy_costs"] = costs
            try:
                PersistenceManager._write_exclusion_file(path, state)
                return True
            except Exception:
                return False

    @staticmethod
    def save_buy_costs(
        costs: Dict[str, float], path: str = "excluded_items.json"
    ) -> bool:
        """Persist purchase costs only; the self-use memory is left untouched."""
        if not costs:
            return True
        with _get_path_lock(path):
            raw, corrupted = PersistenceManager._read_exclusion_state(path)
            if corrupted:
                return False
            state, _ = PersistenceManager._migrate_exclusion_dict(raw)
            merged = dict(state["buy_costs"])
            for k, v in costs.items():
                try:
                    if float(v or 0) > 0:
                        merged[str(k)] = round(float(v), 2)
                except (TypeError, ValueError):
                    continue
            state["buy_costs"] = merged
            try:
                PersistenceManager._write_exclusion_file(path, state)
                return True
            except Exception as exc:
                PersistenceManager.last_exclusion_load_error = (
                    f"写入购入成本失败 ({path}): {exc}"
                )
                return False

    @staticmethod
    def load_sell_by_dates(path: str = "excluded_items.json") -> Dict[str, str]:
        data = PersistenceManager._read_exclusion_file(path)
        out: Dict[str, str] = {}
        for k, v in (data.get("sell_by_dates") or {}).items():
            s = str(v or "").strip()
            if s:
                out[str(k)] = s
        return out

    @staticmethod
    def save_item_sell_by_date(
        hash_name: str, sell_by_date: str, path: str = "excluded_items.json"
    ) -> bool:
        name = str(hash_name or "").strip()
        if not name:
            return False
        with _get_path_lock(path):
            raw, corrupted = PersistenceManager._read_exclusion_state(path)
            if corrupted:
                return False
            state, _ = PersistenceManager._migrate_exclusion_dict(raw)
            dates = dict(state["sell_by_dates"])
            clean_date = str(sell_by_date or "").strip()
            if clean_date:
                dates[name] = clean_date
            else:
                dates.pop(name, None)
            state["sell_by_dates"] = dates
            try:
                PersistenceManager._write_exclusion_file(path, state)
                return True
            except Exception as exc:
                PersistenceManager.last_exclusion_load_error = (
                    f"写入卖出截止日失败 ({path}): {exc}"
                )
                return False

    @staticmethod
    def is_exclusion_file_corrupted(
        path: str = "excluded_items.json",
    ) -> Tuple[bool, str]:
        """Return `(corrupted, error_message)` without mutating the file."""
        with _get_path_lock(path):
            _raw, corrupted = PersistenceManager._read_exclusion_state(path)
            return corrupted, (PersistenceManager.last_exclusion_load_error if corrupted else "")

    @staticmethod
    def load_user_item_prefs(path: str = "excluded_items.json") -> Tuple[set, Dict[str, float]]:
        excluded, _included, costs = PersistenceManager.load_tri_state_prefs(path)
        return excluded, costs

    @staticmethod
    def load_tri_state_prefs_checked(
        path: str = "excluded_items.json",
    ) -> Tuple[set, set, Dict[str, float], bool, str]:
        """Return `(user_excluded_hashes, empty_legacy_included, buy_costs, corrupted, error)`."""
        with _get_path_lock(path):
            raw, corrupted = PersistenceManager._read_exclusion_state(path)
            if corrupted:
                return set(), set(), {}, True, PersistenceManager.last_exclusion_load_error
            if not raw:
                return set(), set(), {}, False, ""
            state, migrated = PersistenceManager._migrate_exclusion_dict(raw)
            if migrated:
                PersistenceManager._write_exclusion_file(path, state)
            return (
                set(state["user_excluded_hashes"]),
                set(),
                dict(state["buy_costs"]),
                False,
                "",
            )

    @staticmethod
    def load_tri_state_prefs(path: str = "excluded_items.json") -> Tuple[set, set, Dict[str, float]]:
        """Return `(user_excluded_hashes, empty_legacy_included, buy_costs)`."""
        excl, incl, costs, _corrupted, _err = PersistenceManager.load_tri_state_prefs_checked(path)
        return excl, incl, costs

    @staticmethod
    def save_user_item_prefs(
        valuations: List[ItemValuation], path: str = "excluded_items.json"
    ) -> None:
        """Legacy facade (Tkinter UI / old tests): persist toggles + costs."""
        if not valuations:
            return
        with _get_path_lock(path):
            raw, corrupted = PersistenceManager._read_exclusion_state(path)
            if corrupted:
                return
            state, _ = PersistenceManager._migrate_exclusion_dict(raw)
            hashes = set(state["user_excluded_hashes"])
            costs = dict(state["buy_costs"])
            for v in valuations:
                h = v.group.market_hash_name
                if v.group.excluded_self_use:
                    hashes.add(h)
                else:
                    hashes.discard(h)
                if v.group.unit_buy_cost_cny > 0:
                    costs[h] = round(v.group.unit_buy_cost_cny, 2)
            state["user_excluded_hashes"] = sorted(hashes)
            state["buy_costs"] = costs
            try:
                PersistenceManager._write_exclusion_file(path, state)
            except Exception:
                pass


class InventorySnapshotCache:
    """`assetid`-level inventory + valuation snapshot (`inventory_cache.json`).

    v1.7 incremental sync:
      * startup renders the last snapshot instantly (0 network calls);
      * one `/inventory` request is diffed against `asset_index` to detect
        sold / newly-bought / unfrozen assets;
      * only `market_hash_name`s missing from `valuations` are re-priced.
    """

    SCHEMA_VERSION = 2

    def __init__(self, path: str = "inventory_cache.json", steam_id: str = ""):
        self._lock = threading.RLock()
        self.path = path
        self.steam_id = str(steam_id or "")
        self.updated_at: float = 0.0
        self.asset_index: Dict[Tuple[int, str], Dict[str, Any]] = {}
        self.valuations: Dict[Tuple[int, str], Dict[str, Any]] = {}
        # v2.5 (Scheme C): persisted active-market-listings snapshot so a
        # QueryMyListings 429 shows the last known listings instead of 0.
        self.stale_fallback_assets: Dict[str, List[str]] = {}
        self.active_listings: List[Dict[str, Any]] = []
        self.active_listings_updated_at: float = 0.0
        self.last_save_warning = ""
        self.load()

    @staticmethod
    def _verified_cny(entry: Dict[str, Any]) -> bool:
        currency = entry.get("currency")
        return entry.get("currency_verified") is True and (
            (type(currency) is int and currency == 23) or currency == "23"
        )

    @classmethod
    def _loaded_entry(cls, entry: Dict[str, Any]) -> Dict[str, Any]:
        # A partial snapshot may list a protected ID only in the sellable
        # array. Reconcile before building either the index or offline groups.
        def ids(field: str) -> List[str]:
            values = entry.get(field)
            if not isinstance(values, list):
                return []
            return list(dict.fromkeys(str(a) for a in values if type(a) in (int, str) and a))

        assets = ids("assets")
        cooldown = ids("cooldown_assets")
        protected = set(ids("trade_protected_assets"))
        locked = set(cooldown) | protected
        if not valid_sell_inventory(entry.get("app_id"), entry.get("context_id")):
            locked.update(assets)
            entry["context_id"] = 16 if entry.get("context_id") in (16, "16") else 0
            if entry["context_id"] == 16:
                protected.update(locked)
        entry["assets"] = [aid for aid in assets if aid not in locked]
        entry["cooldown_assets"] = list(dict.fromkeys(cooldown + [aid for aid in assets if aid in locked]))
        entry["trade_protected_assets"] = [aid for aid in entry["cooldown_assets"] if aid in protected]
        if cls._verified_cny(entry):
            return entry
        # Startup can precede the first inventory diff. Keep the assets and
        # user preferences but never interpret an unknown currency as CNY.
        metadata = (
            "app_id", "context_id", "assets", "cooldown_assets", "trade_protected_assets",
            "cn_name", "item_type", "is_commodity", "cooldown_until",
            "cooldown_remaining_days", "cooldown_is_estimated", "unit_buy_cost_cny",
            "reservation_floor_cny",
        )
        return dict(
            {field: entry[field] for field in metadata if field in entry},
            currency_verified=False, quote_is_placeholder=True, metrics={},
        )

    # -- persistence ---------------------------------------------------
    def load(self) -> bool:
        with self._lock:
            if not self.path or not os.path.exists(self.path):
                return False
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                return False
            if not isinstance(data, dict):
                return False
            cached_id = str(data.get("steam_id") or "")
            if cached_id and self.steam_id and cached_id != self.steam_id:
                # Never mix two accounts' inventories or active listings.
                self.asset_index = {}
                self.valuations = {}
                self.stale_fallback_assets = {}
                self.active_listings = []
                self.updated_at = 0.0
                self.active_listings_updated_at = 0.0
                return False
            if not self.steam_id and cached_id:
                self.steam_id = cached_id
            fallback = data.get("stale_fallback_assets", {})
            self.stale_fallback_assets = {
                str(app): [str(aid) for aid in ids if aid]
                for app, ids in fallback.items() if isinstance(ids, list)
            } if isinstance(fallback, dict) else {}
            self.valuations = {}
            raw_by_app = data.get("valuations_by_app")
            if data.get("schema_version") == self.SCHEMA_VERSION:
                if isinstance(raw_by_app, dict):
                    for raw_app, items in raw_by_app.items():
                        app = strict_supported_app_id(raw_app)
                        if not app or not isinstance(items, dict):
                            continue
                        for name, entry in items.items():
                            if name and isinstance(entry, dict) and strict_supported_app_id(entry.get("app_id")) == app:
                                self.valuations[app, name] = self._loaded_entry(entry)
            elif data.get("schema_version") in (None, 1):
                legacy = data.get("valuations_by_hash")
                if isinstance(legacy, dict):
                    for name, entry in legacy.items():
                        app = strict_supported_app_id(entry.get("app_id")) if isinstance(entry, dict) else 0
                        if name and app:
                            self.valuations[app, name] = self._loaded_entry(entry)
            # Derive the index from the same (validated) entries used for offline
            # restore. Old name-only index rows cannot identify a game.
            self.asset_index = {}
            for key, entry in self.valuations.items():
                self._index_assets(key, entry)
            try:
                self.updated_at = float(data.get("updated_at") or 0.0)
            except (TypeError, ValueError):
                self.updated_at = 0.0
            raw_listings = data.get("active_listings_snapshot")
            if isinstance(raw_listings, list):
                self.active_listings = [
                    dict(x) for x in raw_listings if isinstance(x, dict)
                ]
            try:
                self.active_listings_updated_at = float(
                    data.get("active_listings_updated_at") or 0.0
                )
            except (TypeError, ValueError):
                self.active_listings_updated_at = 0.0
            return bool(self.valuations or self.asset_index)

    def save(self) -> None:
        with self._lock:
            by_app: Dict[str, Dict[str, Any]] = {}
            for (app, name), entry in self.valuations.items():
                by_app.setdefault(str(app), {})[name] = entry
            payload = {
                "schema_version": self.SCHEMA_VERSION,
                "steam_id": self.steam_id,
                "updated_at": float(self.updated_at or time.time()),
                "stale_fallback_assets": self.stale_fallback_assets,
                "valuations_by_app": by_app,
                "active_listings_snapshot": self.active_listings,
                "active_listings_updated_at": float(self.active_listings_updated_at or 0.0),
            }
            try:
                _atomic_write_json(
                    self.path, payload, indent=None, separators=(",", ":")
                )
            except Exception as exc:
                self.last_save_warning = "库存快照写入失败 (%s)" % type(exc).__name__
                logging.getLogger(__name__).warning(self.last_save_warning)
            else:
                self.last_save_warning = ""

    def has_snapshot(self) -> bool:
        with self._lock:
            return bool(self.valuations)

    def is_valid_for(self, steam_id: str) -> bool:
        sid = str(steam_id or "")
        if not sid:
            return False
        with self._lock:
            return bool(self.valuations) and (not self.steam_id or self.steam_id == sid)

    def reset(self) -> None:
        with self._lock:
            self.asset_index = {}
            self.valuations = {}
            self.stale_fallback_assets = {}
            self.active_listings = []
            self.updated_at = 0.0
            self.active_listings_updated_at = 0.0

    def save_active_listings(self, listings: List[Any]) -> None:
        """v2.5 (Scheme C): persist the last known active listings snapshot."""
        with self._lock:
            serialized: List[Dict[str, Any]] = []
            for item in listings or []:
                if hasattr(item, "to_cache_dict"):
                    serialized.append(item.to_cache_dict())
                elif isinstance(item, dict):
                    serialized.append(dict(item))
            self.active_listings = serialized
            self.active_listings_updated_at = time.time()
            self.save()

    def active_listings_are_fresh(self, ttl_sec: float = 600.0) -> bool:
        with self._lock:
            if self.active_listings_updated_at <= 0:
                return False
            return (time.time() - self.active_listings_updated_at) <= float(ttl_sec)

    def get_asset_ids_snapshot(self) -> Set[str]:
        with self._lock:
            return {asset for _, asset in self.asset_index}

    def get_valuation_copy(self, hash_name: str, *, app_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            entry = self.valuations.get((app_id, hash_name))
            return dict(entry) if isinstance(entry, dict) else None

    def price_cached_at(self, hash_name: str, *, app_id: int) -> float:
        with self._lock:
            try:
                return float((self.valuations.get((app_id, hash_name)) or {}).get("cached_at") or 0.0)
            except (AttributeError, TypeError, ValueError, OverflowError):
                return 0.0

    def price_is_fresh(self, hash_name: str, ttl_sec: float, *, app_id: int) -> bool:
        with self._lock:
            entry = self.valuations.get((app_id, hash_name))
            if ttl_sec <= 0 or not entry or not self._verified_cny(entry) or entry.get("quote_is_placeholder"):
                return False
            cached_at = self.price_cached_at(hash_name, app_id=app_id)
            return math.isfinite(cached_at) and cached_at > 0 and -300 <= time.time() - cached_at <= float(ttl_sec)

    # -- diff engine ---------------------------------------------------
    @staticmethod
    def _current_asset_maps(groups: List[InventoryGroup]):
        rows = {}
        for g in groups:
            name = g.market_hash_name
            for marketable, assets in ((0, g.cooldown_asset_ids), (1, g.asset_ids)):
                for asset in assets:
                    rows[g.app_id, str(asset)] = {"hash_name": name, "marketable": marketable}
        return rows

    def _index_assets(self, key: Tuple[int, str], entry: Dict[str, Any]) -> None:
        app, name = key
        for marketable, field in ((0, "cooldown_assets"), (1, "assets")):
            assets = entry.get(field)
            if not isinstance(assets, list):
                continue
            for asset in assets:
                if asset:
                    self.asset_index[app, str(asset)] = {"hash_name": name, "marketable": marketable}

    def compute_diff(
        self,
        groups: List[InventoryGroup],
        price_ttl_sec: Optional[float] = None,
        cooldown_price_ttl_sec: Optional[float] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            prev_ids = set(self.asset_index)
            current = self._current_asset_maps(groups)
            curr_ids = set(current)
            added_ids = curr_ids - prev_ids
            removed_ids = prev_ids - curr_ids
            unfrozen_ids = {
                key for key in curr_ids & prev_ids
                if current[key]["marketable"] and not self.asset_index[key]["marketable"]
            }
            new_keys, stale_currency_keys, stale_price_keys = set(), set(), set()
            for g in groups:
                key = (g.app_id, g.market_hash_name)
                entry = self.valuations.get(key)
                if entry is None:
                    new_keys.add(key)
                elif not self._verified_cny(entry) or entry.get("quote_is_placeholder"):
                    stale_currency_keys.add(key)
                elif price_ttl_sec is not None and not g.excluded_self_use:
                    if g.asset_ids:
                        ttl = price_ttl_sec
                    elif g.cooldown_asset_ids:
                        ttl = cooldown_price_ttl_sec
                    else:
                        continue
                    if ttl is not None and not self.price_is_fresh(key[1], ttl, app_id=key[0]):
                        stale_price_keys.add(key)

            stale_or_missing = new_keys | stale_currency_keys | stale_price_keys
            return {
                "addedAssetIds": sorted(asset for _, asset in added_ids),
                "removedAssetIds": sorted(asset for _, asset in removed_ids),
                "unfrozenAssetIds": sorted(asset for _, asset in unfrozen_ids),
                "addedHashes": sorted({current[key]["hash_name"] for key in added_ids}),
                "removedHashes": sorted({self.asset_index[key]["hash_name"] for key in removed_ids}),
                "newItemKeys": sorted(new_keys),
                "staleCurrencyItemKeys": sorted(stale_currency_keys),
                "stalePriceItemKeys": sorted(stale_price_keys),
                "stalePriceCount": len(stale_price_keys),
                "addedCount": len(added_ids),
                "removedCount": len(removed_ids),
                "unfrozenCount": len(unfrozen_ids),
                "reusedHashCount": sum((g.app_id, g.market_hash_name) not in stale_or_missing for g in groups),
                "totalHashCount": len(groups),
                "firstRun": not prev_ids,
            }

    # -- restore / persist ---------------------------------------------
    def restore_valuations(
        self,
        groups: List[InventoryGroup],
        excluded_hashes: Optional[Set[str]] = None,
    ) -> List[ItemValuation]:
        """Rebuild valuations from cache for the given (fresh) groups."""
        with self._lock:
            out: List[ItemValuation] = []
            for g in groups:
                data = self.valuations.get((g.app_id, g.market_hash_name))
                if not data:
                    continue
                if excluded_hashes is not None:
                    g.excluded_self_use = g.market_hash_name in excluded_hashes
                try:
                    out.append(ItemValuation.from_cache_dict(data, g))
                except Exception:
                    continue
            return out

    def snapshot_valuations(
        self, excluded_hashes: Optional[Set[str]] = None
    ) -> List[ItemValuation]:
        """Offline restore used at T+0.05s (before `/inventory` returns)."""
        with self._lock:
            groups: List[InventoryGroup] = []
            for (app, hash_name), data in self.valuations.items():
                assets = [str(a) for a in (data.get("assets") or [])]
                cooldown = [str(a) for a in (data.get("cooldown_assets") or [])]
                if not assets and not cooldown:
                    continue
                groups.append(
                    InventoryGroup(
                        market_hash_name=hash_name,
                        market_name_cn=str(data.get("cn_name") or hash_name),
                        app_id=app,
                        context_id=int(data.get("context_id") or 0),
                        is_commodity=bool(data.get("is_commodity")),
                        item_type=str(data.get("item_type") or ""),
                        asset_ids=assets,
                        cooldown_asset_ids=cooldown,
                        trade_protected_asset_ids=[
                            str(a)
                            for a in (data.get("trade_protected_assets") or [])
                            if str(a) in cooldown
                        ],
                        excluded_self_use=(
                            hash_name in (excluded_hashes or set())
                        ),
                        unit_buy_cost_cny=float(data.get("unit_buy_cost_cny") or 0.0),
                        cooldown_until=str(data.get("cooldown_until") or ""),
                        cooldown_remaining_days=float(
                            data.get("cooldown_remaining_days") or 0.0
                        ),
                        cooldown_is_estimated=bool(data.get("cooldown_is_estimated")),
                    )
                )
            vals = self.restore_valuations(groups, excluded_hashes)
            return sorted(
                vals,
                key=lambda v: (not v.group.excluded_self_use, v.group.quantity),
                reverse=True,
            )

    def history_fetched_at(self, hash_name: str, *, app_id: int) -> float:
        """v2.6: wall-clock of the last successful 30-day curve fetch."""
        with self._lock:
            data = self.valuations.get((app_id, hash_name)) or {}
            try:
                return float(data.get("history_fetched_at") or 0.0)
            except (TypeError, ValueError, OverflowError):
                return 0.0

    def history_is_fresh(
        self, hash_name: str, ttl_sec: float, stale_tail_sec: float = 86400.0,
        sparse_stale_tail_sec: float = 604800.0, *, app_id: int,
    ) -> bool:
        """v2.6: freshness of the CURVE, not of the valuation.

        `cached_at` is rewritten by every `evaluate_item()` call, so using it
        here made the reuse window self-renewing: any refresh cadence shorter
        than the TTL froze the curve forever (the "stuck at 12-04" bug).
        """
        with self._lock:
            data = self.valuations.get((app_id, hash_name))
            if not data:
                return False
            fetched_at = self.history_fetched_at(hash_name, app_id=app_id)
            if not math.isfinite(fetched_at) or fetched_at <= 0:
                # Legacy cache without the field, or a fetch that never succeeded.
                return False
            if (time.time() - fetched_at) > float(ttl_sec):
                return False
            metrics = data.get("metrics") or {}
            if not isinstance(metrics, dict):
                return False
            history = metrics.get("history") or []
            if not isinstance(history, list) or len(history) < 2:
                return False
            try:
                last_ts = dt.datetime.strptime(history[-1].get("ts"), "%Y-%m-%d %H:%M:%S")
            except (TypeError, ValueError, AttributeError):
                return False
            lag = (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - last_ts).total_seconds()
            return lag <= float(stale_tail_sec if len(history) >= 24 else sparse_stale_tail_sec)

    def record_history(self, hash_name: str, history: List[PricePoint], *, app_id: int) -> bool:
        """v2.6: persist ONLY this item's freshly fetched curve + fetch time.

        Used by the market explorer / active-listing paths so a real fetch is
        not thrown away.  Never touches another `market_hash_name` entry.
        """
        if not history or len(history) < 2:
            return False
        with self._lock:
            entry = self.valuations.get((app_id, hash_name))
            if not isinstance(entry, dict):
                return False
            metrics = entry.get("metrics")
            if not isinstance(metrics, dict):
                metrics = {}
                entry["metrics"] = metrics
            metrics["history"] = history_to_cache_rows(history)
            entry["history_fetched_at"] = time.time()
            self.updated_at = time.time()
            self.save()
            return True

    def _snapshot_entry(self, key: Tuple[int, str], val: ItemValuation) -> Dict[str, Any]:
        g = val.group
        entry = val.to_cache_dict()
        previous = self.valuations.get(key) or {}
        if float(entry.get("cached_at") or 0) <= 0 < float(previous.get("cached_at") or 0):
            entry["cached_at"] = previous["cached_at"]
        # An in-flight quote can finish after a newer history fetch. Keep the
        # curve and its timestamp together, independently of the quote.
        old_time = self.history_fetched_at(key[1], app_id=key[0])
        new_time = float(entry.get("history_fetched_at") or 0)
        old_metrics = previous.get("metrics")
        curve = old_metrics.get("history") if isinstance(old_metrics, dict) else None
        if not math.isfinite(new_time) or new_time < 0 or len(entry["metrics"]["history"]) < 2:
            new_time = entry["history_fetched_at"] = 0.0
        if (math.isfinite(old_time) and old_time > new_time
                and isinstance(curve, list) and len(curve) >= 2):
            entry["history_fetched_at"] = old_time
            entry["metrics"]["history"] = curve
        entry.update(
            app_id=key[0],
            context_id=g.context_id,
            currency=23,
            currency_verified=not bool(val.quote_is_placeholder),
            assets=[str(a) for a in g.asset_ids],
            cooldown_assets=[str(a) for a in g.cooldown_asset_ids],
            trade_protected_assets=[str(a) for a in g.trade_protected_asset_ids],
        )
        return entry

    def sync_from_valuations(self, valuations: List[ItemValuation]) -> None:
        """Replace the snapshot with fully scoped inventory and valuation data."""
        with self._lock:
            updated = {}
            for val in valuations:
                key = (val.group.app_id, val.group.market_hash_name)
                if strict_supported_app_id(key[0]) and key[1]:
                    updated[key] = self._snapshot_entry(key, val)
            self.valuations = updated
            self.asset_index = {}
            for key, entry in updated.items():
                self._index_assets(key, entry)
            self.updated_at = time.time()
            self.save()

    def upsert_valuation(self, valuation: ItemValuation) -> None:
        """Persist one freshly priced item without replacing another game's entry."""
        if valuation is None:
            return
        with self._lock:
            key = (valuation.group.app_id, valuation.group.market_hash_name)
            if not strict_supported_app_id(key[0]) or not key[1]:
                return
            entry = self._snapshot_entry(key, valuation)
            self.valuations[key] = entry
            app, name = key
            for existing in [
                existing for existing, meta in self.asset_index.items()
                if existing[0] == app and meta["hash_name"] == name
            ]:
                self.asset_index.pop(existing)
            self._index_assets(key, entry)
            self.updated_at = time.time()
            self.save()


class ListedAssetLedger:
    """
    Tracks every asset pushed to the Steam Market (`listed_assets.json`).

    v1.5 state machine:
      pending_confirmation -> listed / failed / cancelled

    Older files (plain dict entries without `status`) are migrated to
    `listed` on load, so existing users keep their duplicate-push protection.
    """

    STATUS_PENDING_CONFIRMATION = "pending_confirmation"
    STATUS_LISTED = "listed"
    STATUS_ON_HOLD = "on_hold"
    STATUS_UNVERIFIED = "unverified"
    STATUS_FAILED = "failed"
    STATUS_CANCELLED = "cancelled"
    STATUS_SOLD = "sold"
    STATUSES = (
        STATUS_PENDING_CONFIRMATION,
        STATUS_LISTED,
        STATUS_ON_HOLD,
        STATUS_UNVERIFIED,
        STATUS_FAILED,
        STATUS_CANCELLED,
        STATUS_SOLD,
    )
    BLOCKED_STATUSES = (
        STATUS_LISTED,
        STATUS_PENDING_CONFIRMATION,
        STATUS_ON_HOLD,
        STATUS_UNVERIFIED,
    )

    def __init__(self, path: str = "listed_assets.json", steam_id: str = ""):
        self._lock = threading.RLock()
        self.path = path
        self.active_steam_id: str = str(steam_id or "").strip()
        self.on_feedback = None
        self.on_feedback_plan = None
        self._inflight_relists: Set[str] = set()
        self.relist_journal: Dict[str, Dict[str, Any]] = {}
        self.listed: Dict[str, Dict[str, Any]] = {}
        self.load_corrupted: bool = False
        self.corrupt_backup_path: str = ""
        self.last_load_error: str = ""
        self.last_save_error: str = ""
        self.load()

    def _entry_matches_account(
        self, entry: Dict[str, Any], steam_id: Optional[str] = None
    ) -> bool:
        cur = str(self.active_steam_id if steam_id is None else steam_id).strip()
        ent = str(entry.get("steam_id") or "").strip()
        return not ent or cur == ent

    @staticmethod
    def _now() -> float:
        return float(time.time())

    @staticmethod
    def _normalise_entry(asset_id: str, raw: Any) -> Dict[str, Any]:
        now = float(time.time())
        if not isinstance(raw, dict):
            return {
                "asset_id": str(asset_id),
                "market_hash_name": "",
                "seller_cents": 0,
                "buyer_cny": 0.0,
                "status": ListedAssetLedger.STATUS_LISTED,
                "listing_id": "",
                "source": "",
                "last_verified_at": 0.0,
                "listed_at": now,
                "updated_at": now,
                "message": "",
            }
        entry = dict(raw)
        entry.setdefault("asset_id", str(asset_id))
        entry.setdefault("market_hash_name", "")
        entry.setdefault("seller_cents", 0)
        entry.setdefault("buyer_cny", 0.0)
        entry.setdefault("message", "")
        entry.setdefault("listing_id", "")
        entry.setdefault("source", "")
        entry.setdefault("last_verified_at", 0.0)
        entry.setdefault("steam_id", "")
        status = str(entry.get("status") or "").strip()
        if status not in ListedAssetLedger.STATUSES:
            status = ListedAssetLedger.STATUS_LISTED
        entry["status"] = status
        listed_at = entry.get("listed_at")
        updated_at = entry.get("updated_at", listed_at)
        if not isinstance(updated_at, (int, float)) or float(updated_at) <= 0:
            updated_at = now
        entry["updated_at"] = float(updated_at)
        if not isinstance(listed_at, (int, float)) or float(listed_at) <= 0:
            entry["listed_at"] = float(updated_at)
        return entry

    def _backup_corrupt_file_locked(self) -> str:
        if not self.path or not os.path.exists(self.path):
            return ""
        bak_path = f"{self.path}.corrupt.{int(time.time())}.bak"
        try:
            shutil.copy2(self.path, bak_path)
            return bak_path
        except Exception:
            return ""

    def load(self) -> None:
        with self._lock:
            self.load_corrupted = False
            self.corrupt_backup_path = ""
            self.last_load_error = ""
            if not os.path.exists(self.path):
                return
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    raise ValueError("listed_assets.json 根节点不是 JSON 对象")
                journal = data.pop("relist_journal", {})
                if not isinstance(journal, dict) or any(
                    not isinstance(row, dict) or row.get("phase") not in self.RELIST_PHASES
                    for row in journal.values()
                ):
                    raise ValueError("重挂日志格式错误")
                self.relist_journal = journal
                self.listed = {
                    str(k): self._normalise_entry(str(k), v)
                    for k, v in data.items()
                }
            except Exception as exc:
                self.load_corrupted = True
                self.last_load_error = str(exc)
                self.corrupt_backup_path = self._backup_corrupt_file_locked()
                try:
                    sys.stderr.write(
                        f"[SteamAutoFlip] WARNING: ListedAssetLedger load failed "
                        f"({exc}); backup={self.corrupt_backup_path}\n"
                    )
                except Exception:
                    pass

    def save(self, *, force: bool = False) -> None:
        with self._lock:
            if self.load_corrupted and not force:
                msg = (
                    f"台账文件加载损坏，已拒绝静默覆写原文件"
                    f"（备份：{self.corrupt_backup_path or self.path}）"
                )
                self.last_save_error = msg
                raise RuntimeError(msg)
            try:
                _atomic_write_json(self.path, dict(self.listed, relist_journal=self.relist_journal))
                self.last_save_error = ""
            except Exception as exc:
                self.last_save_error = str(exc)
                try:
                    sys.stderr.write(
                        f"[SteamAutoFlip] ERROR: ListedAssetLedger save failed: {exc}\n"
                    )
                except Exception:
                    pass
                raise

    RELIST_PHASES = ("cancelling", "cancelled_pending_relist", "sell_requested")

    @contextlib.contextmanager
    def protect_relist(self, asset_id: str):
        """A concurrent inventory snapshot cannot settle an outstanding write."""
        with self._lock:
            if asset_id in self._inflight_relists:
                raise RuntimeError("该资产正在重挂")
            self._inflight_relists.add(asset_id)
        try:
            yield
        finally:
            with self._lock:
                self._inflight_relists.discard(asset_id)

    def record_relist_phase(
        self, asset_id, listing_id, hash_name, phase, *,
        steam_id=None, app_id=0, target_buyer_cny=0.0,
    ) -> None:
        aid = str(asset_id or "").strip()
        if not aid or phase not in self.RELIST_PHASES:
            raise ValueError("重挂日志资产或阶段无效")
        with self._lock:
            old = self.relist_journal.get(aid)
            if old and (phase == "cancelling" or not self._entry_matches_account(old, steam_id)):
                raise RuntimeError("存在未核对的重挂记录，请先同步挂单与库存")
            self.relist_journal[aid] = {
                "asset_id": aid, "listing_id": str(listing_id), "market_hash_name": hash_name,
                "steam_id": self.active_steam_id if steam_id is None else str(steam_id).strip(),
                "app_id": int(app_id), "phase": phase, "updated_at": self._now(),
                "target_buyer_cny": float(target_buyer_cny),
            }
            try:
                self.save()
            except Exception:
                if old is None:
                    del self.relist_journal[aid]
                else:
                    self.relist_journal[aid] = old
                raise

    def clear_relist_journal(self, asset_id, *, steam_id=None) -> None:
        with self._lock:
            aid = str(asset_id)
            row = self.relist_journal.get(aid)
            if row and self._entry_matches_account(row, steam_id):
                del self.relist_journal[aid]
                try:
                    self.save()
                except Exception:
                    self.relist_journal[aid] = row
                    raise

    def has_unresolved_relist_journal(self, asset_id, steam_id=None) -> bool:
        with self._lock:
            row = self.relist_journal.get(str(asset_id))
            return bool(row and row.get("phase") in self.RELIST_PHASES
                        and self._entry_matches_account(row, steam_id))

    def get_interrupted_relists(self, steam_id=None) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(row, asset_id=aid) for aid, row in self.relist_journal.items()
                    if aid not in self._inflight_relists and self._entry_matches_account(row, steam_id)]

    def _notify_feedback(self, entry, *, missing=False, submission=None, observed_buyer_cny=None,
                         submitted_seller=None):
        """Best effort, only after ledger persistence. No callback may change trade results."""
        if (self.on_feedback is None or not entry.get("steam_id")
                or not self._entry_matches_account(entry)):
            return
        try:
            event = {k: entry.get(k) for k in (
                "steam_id", "app_id", "asset_id", "market_hash_name", "listing_id",
                "listed_at", "status", "buyer_cny", "source",
            )}
            if missing:
                event["status"] = self.STATUS_UNVERIFIED
            event["submission"] = submission
            event["observed_buyer_cny"] = observed_buyer_cny
            event["submitted_seller"] = submitted_seller
            self.on_feedback(event)
        except Exception:
            pass

    def _write(
        self,
        asset_id: str,
        market_hash_name: str,
        seller_cents: int,
        buyer_cny: float,
        status: str,
        message: str = "",
        listing_id: Optional[str] = None,
        source: Optional[str] = None,
        last_verified_at: Optional[float] = None,
        steam_id: Optional[str] = None,
        app_id: Optional[int] = None,
        submission=None,
        buyer_price_estimated=False,
    ) -> None:
        with self._lock:
            now = self._now()
            aid = str(asset_id)
            old = self.listed.get(aid) or {}
            old_listing_id = str(old.get("listing_id") or "")
            new_listing_id = str(listing_id or "")
            prev_status = str(old.get("status") or "")
            id_replaced = bool(
                status in self.BLOCKED_STATUSES
                and old_listing_id and new_listing_id and old_listing_id != new_listing_id
            )
            new_lifecycle = (status in self.BLOCKED_STATUSES and prev_status in (
                self.STATUS_CANCELLED, self.STATUS_FAILED, self.STATUS_SOLD
            )) or id_replaced
            if status in self.BLOCKED_STATUSES and (
                prev_status in ("", self.STATUS_CANCELLED, self.STATUS_FAILED, self.STATUS_SOLD)
                or id_replaced
            ):
                listed_at_val = now
            else:
                listed_at_val = float(old.get("listed_at") or now)
            effective_sid = (
                str(steam_id).strip()
                if steam_id is not None
                else str(self.active_steam_id or old.get("steam_id") or "")
            )
            verified = float(last_verified_at or 0.0)
            if not new_lifecycle and last_verified_at is None:
                verified = float(old.get("last_verified_at") or old.get("verified_at") or 0.0)
            if not math.isfinite(verified) or verified < 0:
                verified = 0.0
            self.listed[aid] = {
                "asset_id": aid,
                "market_hash_name": market_hash_name or old.get("market_hash_name", ""),
                "seller_cents": int(seller_cents or old.get("seller_cents", 0)),
                "buyer_cny": round(float(buyer_cny or old.get("buyer_cny", 0.0)), 2),
                "status": status,
                "listing_id": new_listing_id or ("" if new_lifecycle else old_listing_id),
                "prev_listing_id": (old_listing_id if new_lifecycle else "") or old.get("prev_listing_id", ""),
                "verified_at": verified,
                "source": str(source or old.get("source") or ""),
                "steam_id": effective_sid,
                "app_id": app_id or old.get("app_id", 0),
                "last_verified_at": verified,
                "listed_at": listed_at_val,
                "updated_at": now,
                "message": message or "",
            }
            self.save()
            if status in self.BLOCKED_STATUSES or status == self.STATUS_CANCELLED:
                self._notify_feedback(self.listed[aid], submission=submission,
                                      observed_buyer_cny=None if buyer_price_estimated else buyer_cny,
                                      submitted_seller=seller_cents if submission else None)

    def mark_pending(
        self,
        asset_id: str,
        market_hash_name: str,
        seller_cents: int,
        buyer_cny: float,
        message: str = "待手机 Steam App 确认",
        listing_id: Optional[str] = None,
        source: Optional[str] = None,
        last_verified_at: Optional[float] = None,
        steam_id: Optional[str] = None,
        app_id: Optional[int] = None,
        submission=None,
    ) -> None:
        self._write(
            asset_id,
            market_hash_name,
            seller_cents,
            buyer_cny,
            self.STATUS_PENDING_CONFIRMATION,
            message,
            listing_id=listing_id,
            source=source,
            last_verified_at=last_verified_at,
            steam_id=steam_id,
            app_id=app_id,
            submission=submission,
        )

    def mark_listed(
        self,
        asset_id: str,
        market_hash_name: str,
        seller_cents: int,
        buyer_cny: float,
        message: str = "已上架",
        listing_id: Optional[str] = None,
        source: Optional[str] = None,
        last_verified_at: Optional[float] = None,
        steam_id: Optional[str] = None,
        app_id: Optional[int] = None,
        submission=None,
        buyer_price_estimated=False,
    ) -> None:
        self._write(
            asset_id,
            market_hash_name,
            seller_cents,
            buyer_cny,
            self.STATUS_LISTED,
            message,
            listing_id=listing_id,
            source=source,
            last_verified_at=last_verified_at,
            steam_id=steam_id,
            app_id=app_id,
            submission=submission,
            buyer_price_estimated=buyer_price_estimated,
        )

    def mark_on_hold(
        self,
        asset_id: str,
        market_hash_name: str,
        seller_cents: int,
        buyer_cny: float,
        message: str = "Steam 暂挂中",
        listing_id: Optional[str] = None,
        source: Optional[str] = None,
        last_verified_at: Optional[float] = None,
        steam_id: Optional[str] = None,
        app_id: Optional[int] = None,
    ) -> None:
        self._write(
            asset_id,
            market_hash_name,
            seller_cents,
            buyer_cny,
            self.STATUS_ON_HOLD,
            message,
            listing_id=listing_id,
            source=source,
            last_verified_at=last_verified_at,
            steam_id=steam_id,
            app_id=app_id,
        )

    def mark_unverified(
        self,
        asset_id: str,
        market_hash_name: str,
        seller_cents: int,
        buyer_cny: float,
        message: str = "待核对 Steam 挂单状态",
        listing_id: Optional[str] = None,
        source: Optional[str] = None,
        last_verified_at: Optional[float] = None,
        steam_id: Optional[str] = None,
        app_id: Optional[int] = None,
        submission=None,
    ) -> None:
        self._write(
            asset_id,
            market_hash_name,
            seller_cents,
            buyer_cny,
            self.STATUS_UNVERIFIED,
            message,
            listing_id=listing_id,
            source=source,
            last_verified_at=last_verified_at,
            steam_id=steam_id,
            app_id=app_id,
            submission=submission,
        )

    def mark_sold(
        self,
        asset_id: str,
        market_hash_name: str = "",
        seller_cents: int = 0,
        buyer_cny: float = 0.0,
        message: str = "已确认售出",
        listing_id: Optional[str] = None,
        source: Optional[str] = None,
        last_verified_at: Optional[float] = None,
    ) -> None:
        with self._lock:
            if self.get_status(asset_id) not in ("", self.STATUS_UNVERIFIED, self.STATUS_SOLD):
                return
            self._write(
                asset_id, market_hash_name, seller_cents, buyer_cny,
                self.STATUS_SOLD, message, listing_id, source, last_verified_at,
            )

    def mark_failed(
        self,
        asset_id: str,
        market_hash_name: str,
        seller_cents: int,
        buyer_cny: float,
        message: str = "",
        steam_id: Optional[str] = None,
        app_id: Optional[int] = None,
    ) -> None:
        self._write(
            asset_id,
            market_hash_name,
            seller_cents,
            buyer_cny,
            self.STATUS_FAILED,
            message,
            steam_id=steam_id,
            app_id=app_id,
        )

    def mark_cancelled(
        self,
        asset_id: str,
        market_hash_name: str = "",
        message: str = "已撤单/下架",
        steam_id: Optional[str] = None,
        app_id: Optional[int] = None,
    ) -> None:
        with self._lock:
            old = self.listed.get(str(asset_id)) or {}
            self._write(
                asset_id,
                market_hash_name or str(old.get("market_hash_name", "")),
                int(old.get("seller_cents", 0)),
                float(old.get("buyer_cny", 0.0)),
                self.STATUS_CANCELLED,
                message,
                steam_id=steam_id,
                app_id=app_id,
            )

    def get_status(self, asset_id: str) -> str:
        with self._lock:
            entry = self.listed.get(str(asset_id))
            if not entry or not self._entry_matches_account(entry):
                return ""
            return str(entry.get("status", ""))

    def is_listed(self, asset_id: str) -> bool:
        return self.get_status(asset_id) == self.STATUS_LISTED

    def is_blocked(self, asset_id: str, pending_ttl_sec: float = 1800.0) -> bool:
        """Pure read: never mutates or persists a terminal state."""
        with self._lock:
            row = self.relist_journal.get(str(asset_id))
            if row and self._entry_matches_account(row):
                return True
            entry = self.listed.get(str(asset_id))
            if not entry or not self._entry_matches_account(entry):
                return False
            return str(entry.get("status", "")) in self.BLOCKED_STATUSES

    def is_pending_stale(
        self, asset_id: str, pending_ttl_sec: float = 1800.0
    ) -> bool:
        """True when a pending item has waited longer than the reminder TTL."""
        with self._lock:
            entry = self.listed.get(str(asset_id))
            if (
                not entry
                or not self._entry_matches_account(entry)
                or str(entry.get("status", "")) != self.STATUS_PENDING_CONFIRMATION
            ):
                return False
            updated = float(entry.get("updated_at", 0.0) or 0.0)
            return (self._now() - updated) > float(pending_ttl_sec)

    def snapshot_entries(self) -> Dict[str, Dict[str, Any]]:
        """Return a thread-safe shallow copy of all ledger entries."""
        with self._lock:
            return {
                str(aid): dict(rec)
                for aid, rec in self.listed.items()
                if isinstance(rec, dict) and self._entry_matches_account(rec)
            }

    def get_entry_copy(self, asset_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            rec = self.listed.get(str(asset_id))
            if not isinstance(rec, dict) or not self._entry_matches_account(rec):
                return None
            return dict(rec)

    def get_blocked_asset_ids(self, pending_ttl_sec: float = 1800.0) -> set:
        """Assets that must not be pushed again.  Pure read-only.

        v2.7: pending_confirmation / unverified are always blocked; local TTL
        never rewrites them to `cancelled`.  Only a verified Steam response (or
        an explicit user action) may move them to a terminal state.
        """
        with self._lock:
            return {
                str(aid)
                for aid, entry in self.listed.items()
                if isinstance(entry, dict)
                and self._entry_matches_account(entry)
                and str(entry.get("status", "")) in self.BLOCKED_STATUSES
            } | {aid for aid, row in self.relist_journal.items() if self._entry_matches_account(row)}

    def get_status_counts(self) -> Dict[str, int]:
        with self._lock:
            counts = {status: 0 for status in self.STATUSES}
            for entry in self.listed.values():
                if not isinstance(entry, dict) or not self._entry_matches_account(entry):
                    continue
                status = str(entry.get("status", self.STATUS_LISTED))
                if status not in counts:
                    status = self.STATUS_LISTED
                counts[status] += 1
            return counts

    @staticmethod
    def _is_inventory_fresh_for_entry(
        entry: Dict[str, Any], inventory_synced_at: Optional[float]
    ) -> bool:
        if inventory_synced_at is None:
            return True
        sync_ts = float(inventory_synced_at or 0.0)
        if sync_ts <= 0.0:
            return False
        listed_at = float(entry.get("listed_at") or 0.0)
        return listed_at < sync_ts

    def reconcile_unverified_with_sold_events(
        self, sold_asset_ids, sold_listing_ids, sold_meta_by_aid=None,
        sold_meta_by_lid=None, inventory_asset_ids=None,
        inventory_synced_at: Optional[float] = None,
    ) -> Dict[str, int]:
        """Only positive evidence can release an unverified asset, even on partial pages.

        Positive `/market/history` sold evidence always takes precedence over
        local backpack membership, and backpack membership is only trusted when
        the real inventory snapshot was synced strictly after `listed_at`.
        """
        assets = {str(a) for a in sold_asset_ids if a and str(a) != "0"}
        listings = {str(lid) for lid in sold_listing_ids if lid and str(lid) != "0"}
        inventory = {str(a) for a in (inventory_asset_ids or ())}
        checked = sold = returned = 0
        returns = []
        with self._lock:
            now = self._now()
            for aid, entry in self.listed.items():
                if not isinstance(entry, dict) or not self._entry_matches_account(entry):
                    continue
                if entry.get("status") != self.STATUS_UNVERIFIED:
                    continue
                checked += 1
                lid = str(entry.get("listing_id") or "")
                matched_by_aid = aid in assets
                matched_by_lid = bool(lid and lid in listings)
                sold_verified = False
                if matched_by_aid or matched_by_lid:
                    meta = (
                        ((sold_meta_by_lid or {}).get(lid) if matched_by_lid else None)
                        or ((sold_meta_by_aid or {}).get(aid) if matched_by_aid else None)
                        or {}
                    )
                    event_lid = str(meta.get("listing_id") or "")
                    event_name = meta.get("market_hash_name")
                    name = entry.get("market_hash_name")
                    event_ts = float(meta.get("time_event_sec") or 0)
                    listed_at = float(entry.get("listed_at") or 0)
                    if not (
                        (not matched_by_aid and lid and event_lid and lid != event_lid)
                        or (name and event_name and name != event_name)
                        or (listed_at > 0 and 0 < event_ts < listed_at - 120)
                    ):
                        entry.update(
                            status=self.STATUS_SOLD,
                            source="steam_history",
                            message="成交历史核销：已确认售出",
                        )
                        if event_lid:
                            entry["listing_id"] = event_lid
                        if event_ts > 0:
                            entry["sold_at"] = event_ts
                        sold += 1
                        sold_verified = True
                if not sold_verified:
                    if aid in inventory and self._is_inventory_fresh_for_entry(
                        entry, inventory_synced_at
                    ):
                        entry.update(
                            status=self.STATUS_CANCELLED,
                            source="inventory",
                            message="已退回背包，可重新上架",
                        )
                        returned += 1
                        returns.append(entry)
                    else:
                        continue
                entry.update(last_verified_at=now, verified_at=now, updated_at=now)
            if sold or returned:
                self.save()
                if inventory_synced_at is not None:
                    for entry in returns:
                        self._notify_feedback(entry)
        return {
            "checked": checked,
            "resolved_sold": sold,
            "returned_to_inventory": returned,
            "remaining_unverified": checked - sold - returned,
        }

    def resolve_unverified(
        self, asset_ids=None, market_hash_name="", resolution="sold", inventory_asset_ids=None,
    ) -> Dict[str, int]:
        if not isinstance(asset_ids, (list, set, frozenset)) or not asset_ids:
            raise ValueError("必须指定至少一个待核对资产 ID")
        if resolution not in (self.STATUS_SOLD, self.STATUS_CANCELLED):
            raise ValueError("仅支持 sold 或 cancelled")
        targets = {str(a) for a in asset_ids}
        inventory = {str(a) for a in (inventory_asset_ids or ())}
        if resolution == self.STATUS_SOLD:
            source, message = "manual_confirmed", "用户手动确认已售出"
        else:
            source, message = "manual_cleared", "用户手动清理待核对"
        updated = skipped = total = 0
        with self._lock:
            now = self._now()
            for aid, entry in self.listed.items():
                if not isinstance(entry, dict) or not self._entry_matches_account(entry):
                    continue
                if entry.get("status") != self.STATUS_UNVERIFIED:
                    continue
                total += 1
                if aid not in targets:
                    continue
                if aid in inventory:
                    skipped += 1
                    continue
                entry.update(status=resolution, source=source, message=message,
                             last_verified_at=now, verified_at=now, updated_at=now)
                updated += 1
            if updated:
                self.save()
        return {"updated": updated, "skipped_in_inventory": skipped,
                "remaining_unverified": total - updated}

    def reconcile_active_listings(
        self,
        active_asset_ids: set,
        pending_expire_sec: float = 1800.0,
        complete: bool = True,
        pending_asset_ids: Optional[set] = None,
        on_hold_asset_ids: Optional[set] = None,
        inventory_asset_ids: Optional[set] = None,
        snapshot_ts: Optional[float] = None,
        inventory_synced_at: Optional[float] = None,
        queried_app_ids: Optional[Set[int]] = None,
    ) -> Dict[str, int]:
        """Reconcile the local ledger with a *classified* Steam response."""
        with self._lock:
            active = {str(a) for a in (active_asset_ids or set())}
            pending_classified = pending_asset_ids is not None
            pending = {str(a) for a in (pending_asset_ids or set())}
            on_hold = {str(a) for a in (on_hold_asset_ids or set())}
            inventory = (
                {str(a) for a in (inventory_asset_ids or set())}
                if inventory_asset_ids is not None
                else None
            )
            now = self._now()
            changed = 0
            transitions = []

            def _touch(
                aid: str,
                status: str,
                message: str,
                listing_id: Optional[str] = None,
                source: str = "steam_live",
                missing: bool = False,
            ) -> None:
                nonlocal changed
                entry = self.listed.get(aid)
                if entry is None:
                    entry = {
                        "asset_id": aid,
                        "steam_id": self.active_steam_id,
                        "market_hash_name": "",
                        "seller_cents": 0,
                        "buyer_cny": 0.0,
                        "listed_at": now,
                    }
                    self.listed[aid] = entry
                old_listing_id = str(entry.get("listing_id") or "")
                new_listing_id = str(listing_id or "").strip()
                entry["listing_id"] = new_listing_id or old_listing_id
                entry["source"] = source
                entry["verified_at"] = entry["last_verified_at"] = now
                entry["status"] = status
                entry["updated_at"] = now
                entry["message"] = message
                changed += 1
                if status in (self.STATUS_CANCELLED, self.STATUS_UNVERIFIED):
                    transitions.append((entry, missing or inventory_synced_at is None))

            resolved = {}
            if complete:
                for aid, row in self.relist_journal.items():
                    if aid in self._inflight_relists or not self._entry_matches_account(row):
                        continue
                    updated = float(row.get("updated_at") or 0)
                    if snapshot_ts is not None and updated >= snapshot_ts:
                        continue
                    if queried_app_ids is not None and row.get("app_id") and row["app_id"] not in queried_app_ids:
                        continue
                    returned = (inventory and aid in inventory and aid not in pending and aid not in on_hold
                                and (inventory_synced_at is None or inventory_synced_at > updated))
                    if aid in active or returned:
                        resolved[aid] = row

            restricted = queried_app_ids is not None and not {730, 570}.issubset(queried_app_ids)
            for aid, entry in list(self.listed.items()):
                if not isinstance(entry, dict) or not self._entry_matches_account(entry):
                    continue
                in_fresh_inv = (
                    inventory is not None
                    and aid in inventory
                    and self._is_inventory_fresh_for_entry(entry, inventory_synced_at)
                )
                if queried_app_ids is not None:
                    try:
                        app_id = int(entry.get("app_id") or 0)
                    except (TypeError, ValueError):
                        continue
                    if restricted and app_id <= 0 and not in_fresh_inv:
                        continue
                    if app_id > 0 and app_id not in queried_app_ids:
                        continue
                if (
                    snapshot_ts is not None
                    and float(entry.get("updated_at") or 0.0) >= float(snapshot_ts)
                ):
                    # Entry was written/updated after this Steam snapshot started;
                    # an older snapshot must never overwrite or downgrade it (TOCTOU).
                    continue
                status = str(entry.get("status", ""))
                if aid in pending:
                    _touch(aid, self.STATUS_PENDING_CONFIRMATION, "Steam待手机确认")
                    continue
                if aid in on_hold:
                    _touch(aid, self.STATUS_ON_HOLD, "Steam暂挂中")
                    continue
                if aid in active:
                    if (
                        status == self.STATUS_PENDING_CONFIRMATION
                        and not pending_classified
                    ):
                        continue
                    _touch(aid, self.STATUS_LISTED, "对账确认已在售")
                    continue
                if not complete:
                    continue

                if status == self.STATUS_PENDING_CONFIRMATION:
                    if in_fresh_inv:
                        _touch(aid, self.STATUS_CANCELLED, "已退回背包，可重新上架")
                    else:
                        _touch(
                            aid,
                            self.STATUS_UNVERIFIED,
                            "完整查询未返回该挂单且背包无此资产，待核对",
                        )
                elif status in (self.STATUS_LISTED, self.STATUS_ON_HOLD):
                    if in_fresh_inv:
                        _touch(aid, self.STATUS_CANCELLED, "已退回背包，可重新上架")
                    else:
                        _touch(
                            aid,
                            self.STATUS_CANCELLED,
                            "完整查询无记录，远端已下架/撤单（或已售出）",
                            missing=True,
                        )
                elif status == self.STATUS_UNVERIFIED:
                    if in_fresh_inv:
                        _touch(aid, self.STATUS_CANCELLED, "已退回背包，可重新上架")
                elif (status == self.STATUS_CANCELLED and in_fresh_inv
                      and entry.get("source") == "steam_live" and inventory_synced_at is not None
                      and float(inventory_synced_at) > float(entry.get("updated_at") or 0)):
                    # A later inventory can resolve a previous disappearance for reporting.
                    transitions.append((entry, False))

            for aid in active:
                if aid not in self.listed:
                    _touch(aid, self.STATUS_LISTED, "对账发现在售")
            for aid in on_hold:
                if aid not in self.listed:
                    _touch(aid, self.STATUS_ON_HOLD, "对账发现暂挂中")
            for aid in pending:
                if aid not in self.listed:
                    _touch(aid, self.STATUS_PENDING_CONFIRMATION, "对账发现待手机确认")

            if changed or resolved:
                for aid in resolved:
                    del self.relist_journal[aid]
                try:
                    self.save()
                except Exception:
                    self.relist_journal.update(resolved)
                    raise
            for entry, missing in transitions:
                self._notify_feedback(entry, missing=missing)
            return self.get_status_counts()

    def migrate_false_timeout_cancellations(self, inventory_asset_ids: set) -> int:
        """One-off v2.7 repair for the 2026-12-08 false 30-minute timeout.

        Records cancelled with the legacy timeout message are split by the
        latest real backpack snapshot: present -> stay cancelled; absent ->
        unverified (locked from re-listing until Steam confirms).
        Returns the number of records migrated.
        """
        inventory = {str(a) for a in (inventory_asset_ids or set())}
        legacy_message = "待手机确认超时，已释放回可售池"
        migrated = 0
        with self._lock:
            now = self._now()
            for aid, entry in list(self.listed.items()):
                if str(entry.get("status", "")) != self.STATUS_CANCELLED:
                    continue
                if str(entry.get("message") or "") != legacy_message:
                    continue
                if aid in inventory:
                    entry["message"] = "已确认回到背包，可重新上架"
                    entry["verified_at"] = entry["last_verified_at"] = now
                else:
                    entry["status"] = self.STATUS_UNVERIFIED
                    entry["source"] = "migration"
                    entry["message"] = (
                        "上次确认超时但不在背包中，等待 Steam 挂单接口核对"
                    )
                    entry["updated_at"] = now
                    entry["verified_at"] = entry["last_verified_at"] = now
                migrated += 1
            if migrated:
                self.save()
        return migrated

    def unmark_listed(self, asset_id: str) -> None:
        with self._lock:
            self.listed.pop(str(asset_id), None)
            self.save()


# ---------------------------------------------------------------------------
# HTTP Client & Pricing Engine
# ---------------------------------------------------------------------------
