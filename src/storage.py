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

import json
import os
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Set, Tuple

from src.models import AppConfig, InventoryGroup, ItemValuation

class PersistenceManager:
    @staticmethod
    def load_config(path: str = "config.json") -> AppConfig:
        cfg = AppConfig(config_file=path)
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    for k, v in data.items():
                        if hasattr(cfg, k):
                            setattr(cfg, k, v)
            except Exception:
                pass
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
        return cfg

    @staticmethod
    def save_config(cfg: AppConfig, include_secrets: bool = True) -> None:
        """Persist config.json.

        `include_secrets=False` keeps the in-memory cookies intact for the
        current session but writes blank cookie fields to disk, so a user who
        turns off "记住登录" does not leave credentials behind.
        """
        data = {
            "steam_id": cfg.steam_id,
            "session_id": cfg.session_id if include_secrets else "",
            "steam_login_secure": cfg.steam_login_secure if include_secrets else "",
            "remember_login": cfg.remember_login,
            "login_session_saved_at": cfg.login_session_saved_at if include_secrets else "",
            "proxy_url": cfg.proxy_url,
            "buff_session": cfg.buff_session if include_secrets else "",
            "buff_device_id": cfg.buff_device_id if include_secrets else "",
            "strategy": cfg.strategy,
            "target_sell_by_date": getattr(cfg, "target_sell_by_date", ""),
            "deadline_urgent_hours": getattr(cfg, "deadline_urgent_hours", 36.0),
            "max_listings_per_item": cfg.max_listings_per_item,
            "enable_pyramid": cfg.enable_pyramid,
            "pyramid_min_qty": cfg.pyramid_min_qty,
            "min_price_cny": cfg.min_price_cny,
            "min_acceptable_price_cny": cfg.min_acceptable_price_cny,
            "pricing_floor_ratio": cfg.pricing_floor_ratio,
            "delay_min_sec": cfg.delay_min_sec,
            "delay_max_sec": cfg.delay_max_sec,
            "steamdt_api_key": cfg.steamdt_api_key,
            "csqaq_api_token": cfg.csqaq_api_token,
        }
        with open(cfg.config_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    # ------------------------------------------------------------------
    # Self-use memory (schema v3)
    # ------------------------------------------------------------------
    # v1.9: v2 files written before the trade-protected fix could still carry
    # the old program-generated exclusion list.  Bumping the schema clears it
    # exactly once more (buy costs are preserved and the cleared names are
    # archived under `legacy_cleared_hashes` for reference).
    EXCLUSION_SCHEMA_VERSION = 3

    @staticmethod
    def _read_exclusion_file(path: str) -> Dict[str, Any]:
        if not path or not os.path.exists(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _write_exclusion_file(path: str, data: Dict[str, Any]) -> None:
        payload = {
            "schema_version": PersistenceManager.EXCLUSION_SCHEMA_VERSION,
            "user_excluded_hashes": sorted(set(data.get("user_excluded_hashes") or [])),
            "user_excluded_asset_ids": sorted(
                set(str(a) for a in (data.get("user_excluded_asset_ids") or []))
            ),
            "buy_costs": {
                str(k): round(float(v), 2)
                for k, v in (data.get("buy_costs") or {}).items()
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
        tmp = f"{path}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass

    @staticmethod
    def set_item_self_use(
        hash_name: str, excluded: bool, path: str = "excluded_items.json"
    ) -> None:
        """Persist one explicit user toggle; never touches other entries."""
        name = str(hash_name or "").strip()
        if not name:
            return
        data = PersistenceManager._read_exclusion_file(path)
        try:
            schema = int(data.get("schema_version") or 0)
        except (TypeError, ValueError):
            schema = 0
        hashes = set(data.get("user_excluded_hashes") or [])
        if schema < PersistenceManager.EXCLUSION_SCHEMA_VERSION:
            # Legacy file: the old `excluded` list was program-generated and
            # must not survive the migration.
            hashes = set()
        if excluded:
            hashes.add(name)
        else:
            hashes.discard(name)
        PersistenceManager._write_exclusion_file(
            path,
            {
                "user_excluded_hashes": hashes,
                "user_excluded_asset_ids": data.get("user_excluded_asset_ids") or [],
                "buy_costs": data.get("buy_costs") or {},
                "sell_by_dates": data.get("sell_by_dates") or {},
            },
        )

    @staticmethod
    def save_buy_costs(
        costs: Dict[str, float], path: str = "excluded_items.json"
    ) -> None:
        """Persist purchase costs only; the self-use memory is left untouched."""
        if not costs:
            return
        data = PersistenceManager._read_exclusion_file(path)
        merged = dict(data.get("buy_costs") or {})
        for k, v in costs.items():
            try:
                if float(v or 0) > 0:
                    merged[str(k)] = round(float(v), 2)
            except (TypeError, ValueError):
                continue
        PersistenceManager._write_exclusion_file(
            path,
            {
                "user_excluded_hashes": data.get("user_excluded_hashes") or [],
                "user_excluded_asset_ids": data.get("user_excluded_asset_ids") or [],
                "buy_costs": merged,
                "sell_by_dates": data.get("sell_by_dates") or {},
            },
        )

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
    ) -> None:
        name = str(hash_name or "").strip()
        if not name:
            return
        data = PersistenceManager._read_exclusion_file(path)
        dates = dict(data.get("sell_by_dates") or {})
        clean_date = str(sell_by_date or "").strip()
        if clean_date:
            dates[name] = clean_date
        else:
            dates.pop(name, None)
        PersistenceManager._write_exclusion_file(
            path,
            {
                "user_excluded_hashes": data.get("user_excluded_hashes") or [],
                "user_excluded_asset_ids": data.get("user_excluded_asset_ids") or [],
                "buy_costs": data.get("buy_costs") or {},
                "sell_by_dates": dates,
            },
        )

    @staticmethod
    def load_user_item_prefs(path: str = "excluded_items.json") -> Tuple[set, Dict[str, float]]:
        excluded, _included, costs = PersistenceManager.load_tri_state_prefs(path)
        return excluded, costs

    @staticmethod
    def load_tri_state_prefs(path: str = "excluded_items.json") -> Tuple[set, set, Dict[str, float]]:
        """Return `(user_excluded_hashes, empty_legacy_included, buy_costs)`.

        v1.6 wrote every unseen weapon skin into `excluded`, so a user who had
        never touched the toggle ended up with all play skins locked as
        "自用保留".  Schema v2 files are migrated on read: the program-generated
        legacy list is discarded, `buy_costs` is preserved, and the file is
        rewritten with an empty memory so every item is sellable until the
        user toggles it back to self-use.
        """
        data = PersistenceManager._read_exclusion_file(path)
        if not data:
            return set(), set(), {}
        costs: Dict[str, float] = {}
        for k, v in (data.get("buy_costs") or {}).items():
            try:
                costs[str(k)] = float(v)
            except (TypeError, ValueError):
                continue
        try:
            schema = int(data.get("schema_version") or 0)
        except (TypeError, ValueError):
            schema = 0
        if schema < PersistenceManager.EXCLUSION_SCHEMA_VERSION:
            # One-time cleanup of the pre-v1.9 program-generated list.
            legacy = [
                str(x)
                for x in (
                    data.get("user_excluded_hashes") or data.get("excluded") or []
                )
                if str(x)
            ]
            PersistenceManager._write_exclusion_file(
                path,
                {
                    "user_excluded_hashes": [],
                    "user_excluded_asset_ids": [],
                    "buy_costs": costs,
                    "legacy_cleared_hashes": legacy,
                },
            )
            return set(), set(), costs
        excluded = {
            str(name)
            for name in (data.get("user_excluded_hashes") or [])
            if str(name).strip()
        }
        return excluded, set(), costs

    @staticmethod
    def save_user_item_prefs(
        valuations: List[ItemValuation], path: str = "excluded_items.json"
    ) -> None:
        """Legacy facade (Tkinter UI / old tests): persist toggles + costs.

        New code must call `set_item_self_use()` and `save_buy_costs()`
        separately, so a background inventory pull can never rewrite the
        user's self-use memory.
        """
        if not valuations:
            return
        excluded = [
            v.group.market_hash_name
            for v in valuations
            if v.group.excluded_self_use
        ]
        costs = {
            v.group.market_hash_name: round(v.group.unit_buy_cost_cny, 2)
            for v in valuations
            if v.group.unit_buy_cost_cny > 0
        }
        PersistenceManager._write_exclusion_file(
            path, {"user_excluded_hashes": excluded, "buy_costs": costs}
        )


class InventorySnapshotCache:
    """`assetid`-level inventory + valuation snapshot (`inventory_cache.json`).

    v1.7 incremental sync:
      * startup renders the last snapshot instantly (0 network calls);
      * one `/inventory` request is diffed against `asset_index` to detect
        sold / newly-bought / unfrozen assets;
      * only `market_hash_name`s missing from `valuations` are re-priced.
    """

    SCHEMA_VERSION = 1

    def __init__(self, path: str = "inventory_cache.json", steam_id: str = ""):
        self.path = path
        self.steam_id = str(steam_id or "")
        self.updated_at: float = 0.0
        self.asset_index: Dict[str, Dict[str, Any]] = {}
        self.valuations: Dict[str, Dict[str, Any]] = {}
        self.load()

    # -- persistence ---------------------------------------------------
    def load(self) -> bool:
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
            # Never mix two accounts' inventories.
            self.asset_index = {}
            self.valuations = {}
            self.updated_at = 0.0
            return False
        if not self.steam_id and cached_id:
            self.steam_id = cached_id
        raw_index = data.get("asset_index")
        if isinstance(raw_index, dict):
            self.asset_index = {
                str(k): {
                    "hash_name": str((v or {}).get("hash_name") or ""),
                    "marketable": int((v or {}).get("marketable") or 0),
                }
                for k, v in raw_index.items()
            }
        raw_vals = data.get("valuations_by_hash")
        if isinstance(raw_vals, dict):
            self.valuations = {
                str(k): v for k, v in raw_vals.items() if isinstance(v, dict)
            }
        try:
            self.updated_at = float(data.get("updated_at") or 0.0)
        except (TypeError, ValueError):
            self.updated_at = 0.0
        return bool(self.valuations or self.asset_index)

    def save(self) -> None:
        payload = {
            "schema_version": self.SCHEMA_VERSION,
            "steam_id": self.steam_id,
            "updated_at": float(self.updated_at or time.time()),
            "asset_index": self.asset_index,
            "valuations_by_hash": self.valuations,
        }
        tmp = f"{self.path}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, self.path)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass

    def has_snapshot(self) -> bool:
        return bool(self.valuations)

    def is_valid_for(self, steam_id: str) -> bool:
        sid = str(steam_id or "")
        if not sid:
            return False
        return bool(self.valuations) and (not self.steam_id or self.steam_id == sid)

    def reset(self) -> None:
        self.asset_index = {}
        self.valuations = {}
        self.updated_at = 0.0

    # -- diff engine ---------------------------------------------------
    @staticmethod
    def _current_asset_maps(groups: List[InventoryGroup]) -> Tuple[Dict[str, str], Dict[str, str]]:
        marketable: Dict[str, str] = {}
        cooldown: Dict[str, str] = {}
        for g in groups:
            for aid in g.asset_ids:
                marketable[str(aid)] = g.market_hash_name
            for aid in getattr(g, "cooldown_asset_ids", []) or []:
                cooldown[str(aid)] = g.market_hash_name
        return marketable, cooldown

    def compute_diff(self, groups: List[InventoryGroup]) -> Dict[str, Any]:
        prev_ids: Set[str] = set(self.asset_index)
        curr_marketable, curr_cooldown = self._current_asset_maps(groups)
        curr_ids = set(curr_marketable) | set(curr_cooldown)

        added_ids = sorted(curr_ids - prev_ids)
        removed_ids = sorted(prev_ids - curr_ids)
        unfrozen_ids = sorted(
            aid
            for aid in curr_marketable
            if self.asset_index.get(aid, {}).get("marketable") == 0
        )
        hash_by_id: Dict[str, str] = {}
        hash_by_id.update(curr_cooldown)
        hash_by_id.update(curr_marketable)

        added_hashes = sorted({hash_by_id[a] for a in added_ids if hash_by_id.get(a)})
        removed_hashes = sorted(
            {
                self.asset_index[a].get("hash_name") or ""
                for a in removed_ids
            }
            - {""}
        )
        new_hash_names = sorted(
            {g.market_hash_name for g in groups if g.market_hash_name not in self.valuations}
        )
        cached_hashes = sum(1 for g in groups if g.market_hash_name in self.valuations)
        return {
            "addedAssetIds": added_ids,
            "removedAssetIds": removed_ids,
            "unfrozenAssetIds": unfrozen_ids,
            "addedHashes": added_hashes,
            "removedHashes": removed_hashes,
            "newHashNames": new_hash_names,
            "addedCount": len(added_ids),
            "removedCount": len(removed_ids),
            "unfrozenCount": len(unfrozen_ids),
            "reusedHashCount": cached_hashes,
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
        out: List[ItemValuation] = []
        for g in groups:
            data = self.valuations.get(g.market_hash_name)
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
        groups: List[InventoryGroup] = []
        for hash_name, data in self.valuations.items():
            assets = [str(a) for a in (data.get("assets") or [])]
            cooldown = [str(a) for a in (data.get("cooldown_assets") or [])]
            if not assets and not cooldown:
                continue
            groups.append(
                InventoryGroup(
                    market_hash_name=hash_name,
                    market_name_cn=str(data.get("cn_name") or hash_name),
                    app_id=int(data.get("app_id") or 730),
                    context_id=int(data.get("context_id") or 2),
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

    def history_is_fresh(self, hash_name: str, ttl_sec: float) -> bool:
        data = self.valuations.get(hash_name)
        if not data:
            return False
        try:
            cached_at = float(data.get("cached_at") or 0.0)
        except (TypeError, ValueError):
            return False
        return cached_at > 0 and (time.time() - cached_at) <= float(ttl_sec)

    def sync_from_valuations(self, valuations: List[ItemValuation]) -> None:
        """Rebuild the snapshot from the current valuations and write it."""
        valuations_by_hash: Dict[str, Dict[str, Any]] = {}
        asset_index: Dict[str, Dict[str, Any]] = {}
        for v in valuations:
            g = v.group
            entry = v.to_cache_dict()
            entry.update(
                {
                    "app_id": int(g.app_id),
                    "context_id": int(g.context_id),
                    "assets": [str(a) for a in g.asset_ids],
                    "cooldown_assets": [str(a) for a in g.cooldown_asset_ids],
                    "trade_protected_assets": [
                        str(a) for a in g.trade_protected_asset_ids
                    ],
                }
            )
            valuations_by_hash[g.market_hash_name] = entry
            for aid in g.asset_ids:
                asset_index[str(aid)] = {
                    "hash_name": g.market_hash_name,
                    "marketable": 1,
                }
            for aid in g.cooldown_asset_ids:
                asset_index[str(aid)] = {
                    "hash_name": g.market_hash_name,
                    "marketable": 0,
                }
        self.valuations = valuations_by_hash
        self.asset_index = asset_index
        self.updated_at = time.time()
        self.save()

    def upsert_valuation(self, valuation: ItemValuation) -> None:
        """Persist ONE freshly priced item immediately (v1.8).

        A 6/14 close/crash used to throw away everything already fetched;
        writing per item means the next launch resumes from the remaining ones.
        Only this hash's entries are touched, so previously cached items and
        their price levels survive.
        """
        if valuation is None:
            return
        g = valuation.group
        hash_name = g.market_hash_name
        entry = valuation.to_cache_dict()
        entry.update(
            {
                "app_id": int(g.app_id),
                "context_id": int(g.context_id),
                "assets": [str(a) for a in g.asset_ids],
                "cooldown_assets": [str(a) for a in g.cooldown_asset_ids],
                "trade_protected_assets": [
                    str(a) for a in g.trade_protected_asset_ids
                ],
            }
        )
        self.valuations[hash_name] = entry
        for aid in [
            aid
            for aid, meta in self.asset_index.items()
            if (meta or {}).get("hash_name") == hash_name
        ]:
            self.asset_index.pop(aid, None)
        for aid in g.asset_ids:
            self.asset_index[str(aid)] = {"hash_name": hash_name, "marketable": 1}
        for aid in g.cooldown_asset_ids:
            self.asset_index[str(aid)] = {"hash_name": hash_name, "marketable": 0}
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
    STATUS_FAILED = "failed"
    STATUS_CANCELLED = "cancelled"
    STATUSES = (
        STATUS_PENDING_CONFIRMATION,
        STATUS_LISTED,
        STATUS_FAILED,
        STATUS_CANCELLED,
    )

    def __init__(self, path: str = "listed_assets.json"):
        self.path = path
        self.listed: Dict[str, Dict[str, Any]] = {}
        self.load()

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

    def load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    self.listed = {
                        str(k): self._normalise_entry(str(k), v)
                        for k, v in data.items()
                    }
        except Exception:
            pass

    def save(self) -> None:
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.listed, f, ensure_ascii=False, indent=2)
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
    ) -> None:
        now = self._now()
        aid = str(asset_id)
        old = self.listed.get(aid) or {}
        self.listed[aid] = {
            "asset_id": aid,
            "market_hash_name": market_hash_name or old.get("market_hash_name", ""),
            "seller_cents": int(seller_cents or old.get("seller_cents", 0)),
            "buyer_cny": round(float(buyer_cny or old.get("buyer_cny", 0.0)), 2),
            "status": status,
            "listed_at": float(old.get("listed_at") or now),
            "updated_at": now,
            "message": message or "",
        }
        self.save()

    def mark_pending(
        self,
        asset_id: str,
        market_hash_name: str,
        seller_cents: int,
        buyer_cny: float,
        message: str = "待手机 Steam App 确认",
    ) -> None:
        self._write(
            asset_id,
            market_hash_name,
            seller_cents,
            buyer_cny,
            self.STATUS_PENDING_CONFIRMATION,
            message,
        )

    def mark_listed(
        self,
        asset_id: str,
        market_hash_name: str,
        seller_cents: int,
        buyer_cny: float,
        message: str = "已上架",
    ) -> None:
        self._write(
            asset_id,
            market_hash_name,
            seller_cents,
            buyer_cny,
            self.STATUS_LISTED,
            message,
        )

    def mark_failed(
        self,
        asset_id: str,
        market_hash_name: str,
        seller_cents: int,
        buyer_cny: float,
        message: str = "",
    ) -> None:
        self._write(
            asset_id,
            market_hash_name,
            seller_cents,
            buyer_cny,
            self.STATUS_FAILED,
            message,
        )

    def mark_cancelled(
        self,
        asset_id: str,
        market_hash_name: str = "",
        message: str = "已撤单/下架",
    ) -> None:
        old = self.listed.get(str(asset_id)) or {}
        self._write(
            asset_id,
            market_hash_name or str(old.get("market_hash_name", "")),
            int(old.get("seller_cents", 0)),
            float(old.get("buyer_cny", 0.0)),
            self.STATUS_CANCELLED,
            message,
        )

    def get_status(self, asset_id: str) -> str:
        entry = self.listed.get(str(asset_id))
        return str(entry.get("status", "")) if entry else ""

    def is_listed(self, asset_id: str) -> bool:
        return self.get_status(asset_id) == self.STATUS_LISTED

    def is_blocked(self, asset_id: str, pending_ttl_sec: float = 1800.0) -> bool:
        entry = self.listed.get(str(asset_id))
        if not entry:
            return False
        status = str(entry.get("status", ""))
        if status == self.STATUS_LISTED:
            return True
        if status == self.STATUS_PENDING_CONFIRMATION:
            updated = float(entry.get("updated_at", 0.0) or 0.0)
            return (self._now() - updated) <= float(pending_ttl_sec)
        return False

    def get_blocked_asset_ids(self, pending_ttl_sec: float = 1800.0) -> set:
        """Assets that must not be pushed again (listed or fresh pending)."""
        blocked = set()
        changed = False
        now = self._now()
        for aid, entry in list(self.listed.items()):
            status = str(entry.get("status", ""))
            if status == self.STATUS_LISTED:
                blocked.add(aid)
            elif status == self.STATUS_PENDING_CONFIRMATION:
                updated = float(entry.get("updated_at", 0.0) or 0.0)
                if (now - updated) <= float(pending_ttl_sec):
                    blocked.add(aid)
                else:
                    entry["status"] = self.STATUS_CANCELLED
                    entry["updated_at"] = now
                    entry["message"] = "待手机确认超时，已释放回可售池"
                    changed = True
        if changed:
            self.save()
        return blocked

    def get_status_counts(self) -> Dict[str, int]:
        counts = {status: 0 for status in self.STATUSES}
        for entry in self.listed.values():
            status = str(entry.get("status", self.STATUS_LISTED))
            if status not in counts:
                status = self.STATUS_LISTED
            counts[status] += 1
        return counts

    def reconcile_active_listings(
        self, active_asset_ids: set, pending_expire_sec: float = 1800.0
    ) -> Dict[str, int]:
        """Reconcile local ledger with `/market/mylistings`.

        - pending + visible remotely -> listed
        - pending + expired + not visible -> cancelled (released)
        - listed + not visible -> cancelled
        - active remote asset missing locally -> recorded as listed
        """
        active = {str(a) for a in (active_asset_ids or set())}
        now = self._now()
        changed = 0
        for aid, entry in list(self.listed.items()):
            status = str(entry.get("status", ""))
            if status == self.STATUS_PENDING_CONFIRMATION:
                if aid in active:
                    entry["status"] = self.STATUS_LISTED
                    entry["updated_at"] = now
                    entry["message"] = "对账确认已在售"
                    changed += 1
                else:
                    updated = float(entry.get("updated_at", 0.0) or 0.0)
                    if (now - updated) > float(pending_expire_sec):
                        entry["status"] = self.STATUS_CANCELLED
                        entry["updated_at"] = now
                        entry["message"] = "待确认超时且远端无记录，已释放"
                        changed += 1
            elif status == self.STATUS_LISTED and aid not in active:
                entry["status"] = self.STATUS_CANCELLED
                entry["updated_at"] = now
                entry["message"] = "远端已下架/撤单"
                changed += 1

        for aid in active:
            if aid not in self.listed:
                self.listed[aid] = {
                    "asset_id": aid,
                    "market_hash_name": "",
                    "seller_cents": 0,
                    "buyer_cny": 0.0,
                    "status": self.STATUS_LISTED,
                    "listed_at": now,
                    "updated_at": now,
                    "message": "对账发现在售",
                }
                changed += 1

        if changed:
            self.save()
        return self.get_status_counts()

    def unmark_listed(self, asset_id: str) -> None:
        self.listed.pop(str(asset_id), None)
        self.save()


# ---------------------------------------------------------------------------
# HTTP Client & Pricing Engine
# ---------------------------------------------------------------------------
