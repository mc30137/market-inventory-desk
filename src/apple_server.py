#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Apple Cupertino Light Desktop HTTP Server & Lifecycle Watchdog (src/apple_server.py)
====================================================================================
Provides `AppleDesktopBackend`, `ReusableThreadingHTTPServer`, `create_apple_http_server`,
and `wait_for_window_lifecycle` (with Web Worker unthrottled heartbeat and SO_REUSEADDR
zombie port isolation).
"""

from __future__ import annotations

import http.server
import json
import os
import random
import re
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
import datetime as dt
import copy
from typing import Any, Dict, List, Optional, Tuple

from src.batch_sell_flow import BatchSellCoordinator, filter_batches_for_ledger
from src.buff_sync import BuffOrderSyncClient, PurchaseLedger
from src.inventory_sync_flow import InventorySyncCoordinator
from src.cdp_auto_auth import (
    DEFAULT_CDP_PORT,
    build_steam_autofill_js,
    close_cdp_tab,
    evaluate_js_on_tab,
    extract_cookies_from_cdp,
    navigate_tab,
    open_cdp_tab,
)
from src.models import AppConfig, ItemValuation, MarketMetrics, OrderTier
from src.pricing import SmartPricingEngine
from src.steam_client import SteamClient
from src.storage import (
    InventorySnapshotCache,
    ListedAssetLedger,
    PersistenceManager,
)

DEFAULT_APPLE_PORT = 28473

DESKTOP_BRIDGE_JS = r"""
<script>
(function() {
  if (window.location.hostname !== "127.0.0.1" && window.location.hostname !== "localhost") {
    return;
  }
  // 1. Unthrottled Web Worker Heartbeat + pagehide Beacon
  function sendHeartbeat() {
    fetch("/api/heartbeat", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: "{}",
      keepalive: true
    }).catch(function() {});
  }
  function pollAutoLoginState() {
    if (typeof state === "undefined") return;
    fetch("/api/state")
      .then(function(r) { return r.json(); })
      .then(function(res) {
        if (!res || !res.ok || !res.data) return;
        var d = res.data;
        var sig = [
          d.dataSource || "",
          (d.items || []).length,
          d.sellableTotal || 0,
          (d.items || []).filter(function(x) { return x.excludedSelfUse; }).length,
          (d.items || []).reduce(function(a, x) { return a + (x.pendingQuantity || 0); }, 0),
          (d.items || []).reduce(function(a, x) { return a + (x.listedQuantity || 0); }, 0),
          d.lastSyncMessage || "",
          d.autoLoginStatus || "",
          d.autoLoginInProgress ? "1" : "0",
          (d.inventorySync && d.inventorySync.state) || "",
          (d.inventorySync && d.inventorySync.inProgress) ? "1" : "0",
          (d.inventorySync && d.inventorySync.currentIndex) || 0,
          (d.inventorySync && d.inventorySync.totalGroups) || 0,
          (d.inventorySync && d.inventorySync.phaseText) || "",
          Math.floor((d.inventorySync && d.inventorySync.elapsedSec) || 0)
        ].join("|");
        // Avoid re-rendering every 1.5s; only apply real changes (e.g. the
        // background startup pull finishing and replacing the empty state).
        if (sig !== window.__safLastStateSig) {
          window.__safLastStateSig = sig;
          window.applyBackendStatePayload(d);
        }
      })
      .catch(function() {});
  }
  sendHeartbeat();
  setInterval(function() {
    sendHeartbeat();
    pollAutoLoginState();
  }, 1500);
  try {
    var workerBlob = new Blob([
      "setInterval(function(){ postMessage('tick'); }, 1500);"
    ], {type: "application/javascript"});
    var hbWorker = new Worker(URL.createObjectURL(workerBlob));
    hbWorker.onmessage = function() { sendHeartbeat(); };
  } catch (e) {}

  window.addEventListener("pagehide", function() {
    if (navigator.sendBeacon) {
      navigator.sendBeacon("/api/window_closed", "{}");
    }
  });

  // 2. Apply backend state payload (including real inventory and empty state)
  window.applyBackendStatePayload = function(data) {
    if (!data || typeof state === "undefined") return;
    state.strategy = data.strategy || state.strategy;
    state.enablePyramid = data.enablePyramid !== undefined ? data.enablePyramid : state.enablePyramid;
    state.patrolEnabled = data.patrolEnabled !== undefined ? data.patrolEnabled : state.patrolEnabled;
    state.dataSource = data.dataSource || "empty";
    state.lastSyncMessage = data.lastSyncMessage || "";
    state.steamId = data.steamId || "";
    state.ledgerOrderCount = data.ledgerOrderCount || 0;
    state.sellableTotal = data.sellableTotal || 0;
    state.cooldownTotal = data.cooldownTotal || 0;
    state.connectionStatus = data.connectionStatus || state.connectionStatus;
    state.configSummary = data.configSummary || state.configSummary || {};
    state.inventorySync = data.inventorySync || state.inventorySync || {
      state: "idle",
      inProgress: false,
      phaseText: "",
      currentIndex: 0,
      totalGroups: 0,
      elapsedSec: 0
    };

    if (Array.isArray(data.items)) {
      state.items = data.items;
      if (!state.items.some(function(x) { return x.id === state.selectedId; })) {
        state.selectedId = state.items.length ? state.items[0].id : "";
      }
    }
    state.autoLoginInProgress = Boolean(data.autoLoginInProgress || (state.inventorySync && state.inventorySync.inProgress));
    state.autoLoginStatus = data.autoLoginStatus || "";
    var bannerEl = document.getElementById("autoLoginLiveBanner");
    var bannerTxt = document.getElementById("autoLoginLiveText");
    if (bannerEl && bannerTxt) {
      if (state.autoLoginInProgress && state.autoLoginStatus) {
        bannerEl.classList.remove("hidden");
        bannerTxt.textContent = state.autoLoginStatus;
      } else {
        bannerEl.classList.add("hidden");
      }
    }
    if (!state.autoLoginInProgress && state.dataSource === "real" && document.getElementById("modalSettings")) {
      document.getElementById("modalSettings").classList.add("hidden");
    }
    if (typeof updateDataSourceBadges === "function") {
      updateDataSourceBadges();
    }
    if (typeof updateLoginSessionUI === "function") {
      updateLoginSessionUI();
    }
    if (typeof renderAll === "function") {
      renderAll();
    }
  };

  function collectConfigFormPayload() {
    return {
      smart_cookie_paste: (document.getElementById("inputSmartCookiePaste") || {}).value || "",
      steam_login_secure: (document.getElementById("cfgSteamLoginSecure") || {}).value || "",
      session_id: (document.getElementById("cfgSessionId") || {}).value || "",
      proxy_url: (document.getElementById("cfgProxy") || {}).value || "",
      buff_session: (document.getElementById("cfgBuffSession") || {}).value || "",
      steamdt_api_key: (document.getElementById("cfgSteamDtKey") || {}).value || "",
      csqaq_api_token: (document.getElementById("cfgCsqaqToken") || {}).value || "",
      remember_login: !!(document.getElementById("chkRememberLogin") || {}).checked
    };
  }

  function saveConfigToBackend() {
    return fetch("/api/save_config", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(collectConfigFormPayload())
    }).then(function(r) { return r.json(); });
  }
  window.saveConfigToBackend = saveConfigToBackend;

  function triggerLivePullRealInventory(mode) {
    var syncMode = (mode === "full") ? "full" : "incremental";
    if (typeof state !== "undefined" && state.inventorySync && state.inventorySync.inProgress) {
      if (typeof showToast === "function") showToast("⏳ 库存正在加载中，请稍候...");
      if (typeof renderAll === "function") renderAll();
      return Promise.resolve();
    }
    if (typeof state !== "undefined") {
      state.inventorySync = {
        state: "fetching_inventory",
        inProgress: true,
        phaseText: syncMode === "full"
          ? "正在全量刷新盘口行情..."
          : "正在核对库存变化（增量同步）...",
        currentIndex: 0,
        totalGroups: 0,
        elapsedSec: 0
      };
      state.lastSyncMessage = state.inventorySync.phaseText;
      if (typeof renderAll === "function") renderAll();
    }
    if (typeof showToast === "function") {
      showToast(syncMode === "full"
        ? "🔄 正在全量刷新所有老库存的最新盘口，耗时较长..."
        : "⚡ 正在对比与上次库存的增删变化...");
    }
    return saveConfigToBackend()
      .then(function() {
        return fetch("/api/fetch_inventory", {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({async_mode: true, mode: syncMode})
        });
      })
      .then(function(r) { return r.json(); })
      .then(function(res) {
        if (res && res.state) window.applyBackendStatePayload(res.state);
        if (res && res.message && typeof showToast === "function") showToast(res.message);
        if (res && !res.ok && document.getElementById("modalSettings")) {
          document.getElementById("modalSettings").classList.remove("hidden");
        }
      })
      .catch(function(err) {
        if (typeof state !== "undefined" && state.inventorySync) {
          state.inventorySync.inProgress = false;
          state.inventorySync.state = "error";
          state.inventorySync.phaseText = "拉取库存请求异常: " + err;
          if (typeof renderAll === "function") renderAll();
        }
        if (typeof showToast === "function") showToast("拉取库存请求异常: " + err);
      });
  }
  window.triggerLivePullRealInventory = triggerLivePullRealInventory;

  function triggerLiveTestConnections() {
    if (typeof showToast === "function") showToast("📡 正在实测四路接口连通性...");
    return saveConfigToBackend()
      .then(function() {
        return fetch("/api/test_connections", {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: "{}"
        });
      })
      .then(function(r) { return r.json(); })
      .then(function(res) {
        if (res && res.state) window.applyBackendStatePayload(res.state);
        var st = (res && res.connectionStatus && res.connectionStatus.steam) || {};
        if (typeof showToast === "function") {
          showToast(st.ok ? ("✅ Steam 接口连通成功: " + st.message) : ("⚠️ Steam 接口未连通: " + (st.message || "")));
        }
      })
      .catch(function(err) {
        if (typeof showToast === "function") showToast("接口诊断异常: " + err);
      });
  }

  window.addEventListener("DOMContentLoaded", function() {
    fetch("/api/state")
      .then(function(r) { return r.json(); })
      .then(function(res) {
        if (res && res.ok && res.data) {
          window.applyBackendStatePayload(res.data);
          var cs = res.data.configSummary || {};
          if (cs.proxy_url && document.getElementById("cfgProxy")) {
            document.getElementById("cfgProxy").value = cs.proxy_url;
          }
          if (cs.session_id && document.getElementById("cfgSessionId")) {
            document.getElementById("cfgSessionId").value = cs.session_id;
          }
          if (cs.steam_id && cs.has_steam_cookie) {
            var recBanner = document.getElementById("steamRecognizeBanner");
            var recTxt = document.getElementById("steamRecText");
            if (recBanner && recTxt) {
              recBanner.className = "p-3 rounded-xl bg-[#34C759]/12 border border-[#34C759]/25 flex items-center justify-between";
              recTxt.className = "font-semibold text-[#248A3D]";
              recTxt.textContent = "已读取本地保存的 SteamID: " + cs.steam_id + " (可直接点击拉取真实库存)";
            }
          }
        }
      })
      .catch(function() {});

    ["btnPullRealInventory", "btnStripLoadReal", "btnSaveAndPullReal"].forEach(function(id) {
      var el = document.getElementById(id);
      if (el) {
        el.addEventListener("click", function() {
          triggerLivePullRealInventory("incremental");
        });
      }
    });

    ["btnFullRefreshMarket", "btnStripFullRefresh"].forEach(function(id) {
      var el = document.getElementById(id);
      if (el) {
        el.addEventListener("click", function() {
          triggerLivePullRealInventory("full");
        });
      }
    });

    var btnTestConn = document.getElementById("btnTestAllConnections");
    if (btnTestConn) {
      btnTestConn.addEventListener("click", function() {
        triggerLiveTestConnections();
      });
    }

    var btnSaveCfg = document.getElementById("btnSaveSettings");
    if (btnSaveCfg) {
      btnSaveCfg.addEventListener("click", function() {
        saveConfigToBackend()
          .then(function(res) {
            if (res && res.state) window.applyBackendStatePayload(res.state);
            if (typeof showToast === "function") showToast("💾 账号配置已保存；登录状态按「记住登录」设置处理");
          })
          .catch(function(err) {
            if (typeof showToast === "function") showToast("配置保存失败: " + err);
          });
      });
    }

    var btnSaveLogin = document.getElementById("btnSaveLoginSession");
    if (btnSaveLogin) {
      btnSaveLogin.addEventListener("click", function() {
        saveConfigToBackend()
          .then(function() {
            return fetch("/api/save_login_session", {
              method: "POST",
              headers: {"Content-Type": "application/json"},
              body: "{}"
            });
          })
          .then(function(r) { return r.json(); })
          .then(function(res) {
            if (res && res.state) window.applyBackendStatePayload(res.state);
            if (res && res.message && typeof showToast === "function") showToast(res.message);
          })
          .catch(function(err) {
            if (typeof showToast === "function") showToast("保存登录状态失败: " + err);
          });
      });
    }

    var btnClearLogin = document.getElementById("btnClearLoginSession");
    if (btnClearLogin) {
      btnClearLogin.addEventListener("click", function() {
        if (!window.confirm("确定清除已保存的 Steam 登录状态？下次启动需要重新登录。")) return;
        fetch("/api/clear_login_session", {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: "{}"
        })
          .then(function(r) { return r.json(); })
          .then(function(res) {
            if (res && res.state) window.applyBackendStatePayload(res.state);
            if (res && res.message && typeof showToast === "function") showToast(res.message);
          })
          .catch(function(err) {
            if (typeof showToast === "function") showToast("清除登录状态失败: " + err);
          });
      });
    }

    var btnAutoLogin = document.getElementById("btnStartAutoLogin");
    if (btnAutoLogin) {
      btnAutoLogin.addEventListener("click", function() {
        var u = (document.getElementById("inputSteamUsername") || {}).value || "";
        var p = (document.getElementById("inputSteamPassword") || {}).value || "";
        var g = (document.getElementById("inputSteamGuardCode") || {}).value || "";
        saveConfigToBackend().then(function() {
          return fetch("/api/auto_login", {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({username: u, password: p, guardCode: g})
          });
        })
        .then(function(r) { return r.json(); })
        .then(function(res) {
          if (res && res.state) window.applyBackendStatePayload(res.state);
          if (res && res.message && typeof showToast === "function") showToast(res.message);
        })
        .catch(function() {});
      });
    }

    document.addEventListener("change", function(e) {
      var t = e.target;
      if (t && t.classList && t.classList.contains("toggle-self-use") && typeof state !== "undefined") {
        var id = t.getAttribute("data-id");
        var item = state.items.find(function(x) { return x.id === id; });
        if (item) {
          fetch("/api/toggle_self_use", {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({hashName: item.hashName, excluded: !t.checked})
          })
            .then(function(r) { return r.json(); })
            .then(function(res) {
              if (res && res.state) window.applyBackendStatePayload(res.state);
            })
            .catch(function() {});
        }
      }
    });

    ["btnRunBuffAutoSync", "btnWizardBuffAutoLogin"].forEach(function(id) {
      var el = document.getElementById(id);
      if (el) {
        el.addEventListener("click", function() {
          saveConfigToBackend().then(function() {
            return fetch("/api/sync_buff", {
              method: "POST",
              headers: {"Content-Type": "application/json"},
              body: JSON.stringify({pastedText: ""})
            });
          })
          .then(function(r) { return r.json(); })
          .then(function(res) {
            if (res && res.state) window.applyBackendStatePayload(res.state);
            if (res && res.message && typeof showToast === "function") showToast(res.message);
          })
          .catch(function() {});
        });
      }
    });

    var btnParseOrders = document.getElementById("btnParsePastedOrders");
    if (btnParseOrders) {
      btnParseOrders.addEventListener("click", function() {
        var txt = (document.getElementById("txtPasteOrders") || {}).value || "";
        if (txt.trim()) {
          fetch("/api/sync_buff", {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({pastedText: txt})
          })
          .then(function(r) { return r.json(); })
          .then(function(res) {
            if (res && res.state) window.applyBackendStatePayload(res.state);
            if (res && res.message && typeof showToast === "function") showToast(res.message);
          })
          .catch(function() {});
        }
      });
    }
  });
})();
</script>
"""


def resolve_resource_path(rel_path: str) -> str:
    """Resolves bundled resource path for both source run and PyInstaller _MEIPASS."""
    base_dir = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    cand = os.path.join(base_dir, rel_path)
    if os.path.exists(cand):
        return cand
    return os.path.abspath(rel_path)


class ReusableThreadingHTTPServer(http.server.HTTPServer):
    """Multi-threaded HTTP server with address reuse and safe error handling for console=False .exe."""
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        # In PyInstaller console=False (.exe), sys.stderr can be None or invalid handle;
        # never allow default BaseServer.handle_error() to crash the server thread.
        pass

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            try:
                self.shutdown_request(request)
            except Exception:
                pass

    def process_request(self, request: Any, client_address: Any) -> None:
        t = threading.Thread(
            target=self.process_request_thread,
            args=(request, client_address),
            daemon=True,
        )
        t.start()


class AppleDesktopBackend:
    """
    State & API controller backing the Apple Cupertino Light HTML5/WebView2 UI.
    Tracks heartbeat timestamps so the server stays alive even when msedge.exe
    launcher delegates to a background Edge process and exits immediately.
    """

    def __init__(self, config: AppConfig):
        self.config = config
        self.client = SteamClient(config)
        self.engine = SmartPricingEngine(config)
        self.purchase_ledger = PurchaseLedger(config.purchase_ledger_file)
        self.listed_ledger = ListedAssetLedger(config.listed_assets_file)
        self.batch_coordinator = BatchSellCoordinator(
            self.client, self.listed_ledger, config
        )
        self.buff_client = BuffOrderSyncClient(
            ledger=self.purchase_ledger,
            steam_session_id=config.session_id,
            steam_login_secure=config.steam_login_secure,
            buff_session=config.buff_session,
            buff_device_id=config.buff_device_id,
            proxy_url=config.proxy_url,
        )
        self.valuations: List[ItemValuation] = []
        self.inventory_sync = InventorySyncCoordinator(self)
        self.data_source: str = "empty"  # "empty" / "cache" / "real"
        self.last_sync_message: str = "尚未加载真实库存，请点击「拉取真实库存」连接你的 Steam 账号。"
        self.last_diff: Dict[str, Any] = {}

        # v1.7: mount the previous inventory snapshot before any network call,
        # so the window paints the real list in ~0.05s instead of going blank
        # for minutes.
        self.snapshot_cache = InventorySnapshotCache(
            getattr(config, "inventory_cache_file", "inventory_cache.json"),
            config.steam_id,
        )
        self._restore_snapshot_on_startup()
        self.connection_status: Dict[str, Dict[str, Any]] = {
            "steam": {
                "ok": False,
                "configured": bool(config.steam_login_secure and config.steam_id),
                "message": "已保存登录状态，待拉取库存" if config.steam_login_secure else "未配置 Steam Cookie",
            },
            "buff": {
                "ok": len(self.purchase_ledger.orders) > 0,
                "configured": bool(config.buff_session or len(self.purchase_ledger.orders) > 0),
                "message": f"本地账本已有 {len(self.purchase_ledger.orders)} 笔买单" if len(self.purchase_ledger.orders) > 0 else "未同步 BUFF 买单（当前使用估算买价）",
            },
            "steamdt": {
                "ok": False,
                "configured": bool(config.steamdt_api_key),
                "message": "已配置 Key" if config.steamdt_api_key else "未配置 (可选)",
            },
            "csqaq": {
                "ok": False,
                "configured": bool(config.csqaq_api_token),
                "message": "已配置 Token" if config.csqaq_api_token else "未配置 (可选)",
            },
        }
        self.cdp_port: int = DEFAULT_CDP_PORT
        self.auto_login_in_progress: bool = False
        self.auto_login_status: str = ""
        self.started_at: float = time.time()
        self.last_active_ts: float = time.time()
        self.has_connected: bool = False
        self.close_requested_ts: Optional[float] = None

    def _restore_snapshot_on_startup(self) -> None:
        """Paint the previous inventory snapshot before touching the network."""
        if not self.snapshot_cache.has_snapshot():
            return
        # Only mount when the snapshot provably belongs to the configured
        # account, so a logged-out or switched account never sees stale data.
        if not self.config.steam_id or not self.snapshot_cache.is_valid_for(
            self.config.steam_id
        ):
            return
        try:
            excl_set, _incl, _costs = PersistenceManager.load_tri_state_prefs(
                self.config.exclusion_file
            )
            vals = self.snapshot_cache.snapshot_valuations(excl_set)
        except Exception:
            return
        if not vals:
            return
        self.valuations = vals
        self.data_source = "cache"
        try:
            cached_at = time.strftime(
                "%m-%d %H:%M",
                time.localtime(self.snapshot_cache.updated_at or time.time()),
            )
        except Exception:
            cached_at = ""
        self.last_sync_message = (
            f"🟢 已加载本地快照{(' (' + cached_at + ')') if cached_at else ''}"
            " · 正在后台核对库存变化..."
        )

    def touch_heartbeat(self) -> None:
        self.last_active_ts = time.time()
        self.has_connected = True
        self.close_requested_ts = None

    def mark_window_closed(self) -> None:
        self.close_requested_ts = time.time()

    @staticmethod
    def _batch_to_payload(batch: Any, unit_cost: float) -> Dict[str, Any]:
        seller = float(batch.seller_receives_cny or 0.0)
        discount = (
            round(unit_cost / seller * 10.0, 2)
            if unit_cost > 0 and seller > 0
            else 0.0
        )
        return {
            "tier": int(batch.tier_index),
            "label": str(batch.tier_note),
            "count": len(batch.asset_ids),
            "buyerYuan": float(batch.buyer_pays_cny),
            "sellerYuan": seller,
            "sellerCents": int(batch.seller_receives_cents),
            "sellerCny": round(seller, 2),
            "discount": discount,
        }

    def _state_batches(
        self,
        valuation: ItemValuation,
        strategy: str,
        enable_pyramid: bool,
        blocked: set,
        unit_cost: float,
        reference: bool = True,
    ) -> List[Dict[str, Any]]:
        batches = filter_batches_for_ledger(
            valuation,
            strategy,
            enable_pyramid,
            blocked,
            reference=reference,
        )
        return [self._batch_to_payload(b, unit_cost) for b in batches]

    def _batches_matrix(
        self, valuation: ItemValuation, blocked: set, unit_cost: float
    ) -> Dict[str, List[Dict[str, Any]]]:
        matrix: Dict[str, List[Dict[str, Any]]] = {}
        for strategy in ("T1", "T14"):
            for pyramid in (True, False):
                key = f"{strategy}_{'pyramid' if pyramid else 'flat'}"
                matrix[key] = self._state_batches(
                    valuation,
                    strategy,
                    pyramid,
                    blocked,
                    unit_cost,
                    reference=True,
                )
        return matrix

    def _item_quantities(
        self, group: Any, active_batches: List[Any]
    ) -> Dict[str, int]:
        listed = 0
        pending = 0
        for asset_id in group.asset_ids:
            status = self.listed_ledger.get_status(asset_id)
            if status == ListedAssetLedger.STATUS_LISTED:
                listed += 1
            elif status == ListedAssetLedger.STATUS_PENDING_CONFIRMATION:
                if self.listed_ledger.is_blocked(asset_id):
                    pending += 1
        sellable = sum(len(b.asset_ids) for b in active_batches)
        return {
            "totalQuantity": int(getattr(group, "quantity", len(group.asset_ids))),
            "marketableQuantity": len(group.asset_ids),
            "cooldownQuantity": int(getattr(group, "cooldown_quantity", 0)),
            "listedQuantity": listed,
            "pendingQuantity": pending,
            "sellableQuantity": sellable,
        }

    def start_batch_sell(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.touch_heartbeat()
        strategy = str(payload.get("strategy") or self.config.strategy).upper()
        if strategy not in ("T1", "T14"):
            strategy = "T1"
        enable_pyramid = payload.get(
            "enable_pyramid", self.config.enable_pyramid
        )
        async_mode = bool(payload.get("async_mode", False))
        raw_items = payload.get("items")
        items = raw_items if isinstance(raw_items, list) else None
        return self.batch_coordinator.start(
            self.valuations,
            strategy=strategy,
            enable_pyramid=bool(enable_pyramid),
            items=items,
            async_mode=async_mode,
        )

    def reconcile_listed_assets(self) -> Dict[str, int]:
        """Best-effort reconciliation against `/market/mylistings`."""
        try:
            listings = self.client.fetch_my_active_listings()
            active = {str(x.asset_id) for x in listings if x.asset_id}
            return self.listed_ledger.reconcile_active_listings(active)
        except Exception:
            return self.listed_ledger.get_status_counts()

    @staticmethod
    def _cooldown_remaining_text(group: Any) -> str:
        qty = int(getattr(group, "cooldown_quantity", 0) or 0)
        if qty <= 0:
            return ""
        protected = int(getattr(group, "trade_protected_quantity", 0) or 0)
        prefix = "🛡️ 受到交易保护 · " if protected > 0 else ""
        until = str(getattr(group, "cooldown_until", "") or "")
        if not until:
            return prefix + "7 天冷却中（具体解冻时间以 Steam 为准）"
        days = float(getattr(group, "cooldown_remaining_days", 0.0) or 0.0)
        if days <= 0:
            return prefix + f"冷却即将结束（{until}）"
        if days < 1:
            return prefix + f"冷却中 · 约 {max(1, int(round(days * 24)))} 小时后可售"
        return prefix + f"冷却中 · 约 {days:.1f} 天后可售（{until}）"

    def get_state_payload(self) -> Dict[str, Any]:
        self.touch_heartbeat()
        strat = self.config.strategy.upper()
        pyr = self.config.enable_pyramid
        blocked = self.listed_ledger.get_blocked_asset_ids()
        items_out: List[Dict[str, Any]] = []
        sellable_total = 0
        cooldown_total = 0
        for idx, v in enumerate(self.valuations):
            g = v.group
            m = v.metrics
            unit_cost = (
                getattr(v, "effective_cost_cny", 0.0)
                or g.unit_buy_cost_cny
            )
            active_for_sell = [] if (
                g.excluded_self_use or v.halted_by_circuit_breaker
            ) else filter_batches_for_ledger(
                v, strat, pyr, blocked, reference=False
            )
            quantities = self._item_quantities(g, active_for_sell)
            sellable_total += quantities["sellableQuantity"]
            cooldown_total += quantities["cooldownQuantity"]
            matrix = self._batches_matrix(v, blocked, unit_cost)
            current_batches = [] if (
                g.excluded_self_use or v.halted_by_circuit_breaker
            ) else self._state_batches(
                v, strat, pyr, blocked, unit_cost, reference=False
            )
            below_reservation = bool(
                v.below_reservation_price
                and not (v.override_buyer_cny and v.override_buyer_cny > 0)
            )
            forecast = v.get_forecast_summary()
            cooldown_qty = quantities["cooldownQuantity"]
            marketable_qty = quantities["marketableQuantity"]
            if quantities["sellableQuantity"] > 0:
                not_sellable_reason = "sellable"
                not_sellable_text = ""
            elif g.excluded_self_use:
                not_sellable_reason = "self_use"
                not_sellable_text = "已设为自用保留（打开右侧开关即可查看出售估值）"
            elif cooldown_qty > 0:
                not_sellable_reason = "trade_cooldown"
                if int(getattr(g, "trade_protected_quantity", 0) or 0) > 0:
                    not_sellable_text = (
                        "🛡️ 受到交易保护（contextid=16）· 下方为解冻后 T+1 / T+14 预估到手"
                    )
                else:
                    not_sellable_text = (
                        "❄️ 处于 7 天交易冷却期（下方为解冻后 T+1 / T+14 预估到手）"
                    )
            elif v.halted_by_circuit_breaker:
                not_sellable_reason = "halted_by_pump"
                not_sellable_text = "🚨 触发跨平台防卖飞熔断锁仓"
            elif below_reservation:
                not_sellable_reason = "below_reservation"
                not_sellable_text = "⚠️ 市场最低价低于你的设定底价，已自动跳过"
            elif quantities["listedQuantity"] > 0 or quantities["pendingQuantity"] > 0:
                not_sellable_reason = "ledger_blocked"
                not_sellable_text = "⏳ 已在售或等待手机 Steam App 确认中"
            else:
                not_sellable_reason = "no_assets"
                not_sellable_text = "暂无可售库存"

            items_out.append(
                {
                    "id": f"item_{idx}",
                    "hashName": g.market_hash_name,
                    "cnName": g.market_name_cn,
                    "itemType": g.item_type,
                    "isCommodity": g.is_commodity,
                    "quantity": g.quantity,
                    "totalQuantity": quantities["totalQuantity"],
                    "marketableQuantity": marketable_qty,
                    "cooldownQuantity": cooldown_qty,
                    "tradeProtectedQuantity": int(
                        getattr(g, "trade_protected_quantity", 0) or 0
                    ),
                    "listedQuantity": quantities["listedQuantity"],
                    "pendingQuantity": quantities["pendingQuantity"],
                    "sellableQuantity": quantities["sellableQuantity"],
                    "tradeLocked": bool(cooldown_qty > 0 and marketable_qty == 0),
                    "cooldownUntil": str(getattr(g, "cooldown_until", "") or ""),
                    "cooldownRemainingDays": float(
                        getattr(g, "cooldown_remaining_days", 0.0) or 0.0
                    ),
                    "cooldownRemainingText": self._cooldown_remaining_text(g),
                    "cooldownIsEstimated": bool(
                        getattr(g, "cooldown_is_estimated", False)
                    ),
                    "excludedSelfUse": g.excluded_self_use,
                    "haltedByPump": v.halted_by_circuit_breaker,
                    "haltReason": v.halt_reason,
                    "belowReservation": below_reservation,
                    "reservationReason": v.reservation_reason if below_reservation else "",
                    "notSellableReason": not_sellable_reason,
                    "notSellableText": not_sellable_text,
                    "unitBuyCost": unit_cost,
                    "costSource": getattr(v, "cost_source", "") or "估算成本",
                    "ask1": m.ask1_cny,
                    "bid1": m.bid1_cny,
                    "vwap7d": m.vwap_7d,
                    "p85_14d": m.p85_14d,
                    "dailyVol": m.daily_volume_7d,
                    "eveningVol": m.evening_peak_volume,
                    "slope7dPct": round(m.slope_7d_pct_per_day * 100.0, 2),
                    "r2": round(m.r_squared_7d, 2),
                    "regime": m.regime,
                    "regimeCn": m.regime_cn,
                    "t1Buyer": v.t1_buyer_cny,
                    "t1Reason": v.t1_reason,
                    "t14Buyer": v.t14_buyer_cny,
                    "t14Reason": v.t14_reason,
                    "overrideBuyer": v.override_buyer_cny,
                    "batches": current_batches,
                    "batchesMatrix": matrix,
                    "history": [
                        {
                            "label": pt.timestamp.strftime("%m-%d"),
                            "price": pt.price_cny,
                            "volume": pt.volume,
                        }
                        for pt in m.history[-31:]
                    ],
                    **forecast,
                }
            )
        sync = self.inventory_sync.snapshot()
        sync_in_progress = bool(sync.get("inProgress"))
        sync_phase = str(sync.get("phaseText") or "").strip()
        connection_status = copy.deepcopy(self.connection_status)
        if sync_in_progress and sync_phase:
            connection_status.setdefault("steam", {})["message"] = sync_phase
        last_sync_message = sync_phase if sync_in_progress else self.last_sync_message
        if sync_in_progress and not last_sync_message:
            last_sync_message = "正在加载真实库存..."
        auto_login_status = (
            sync_phase
            if sync_in_progress or sync.get("state") in ("ready", "error", "rate_limited")
            else self.auto_login_status
        )
        return {
            "strategy": strat,
            "enablePyramid": pyr,
            "patrolEnabled": self.config.patrol_enabled,
            "dataSource": self.data_source,
            "lastSyncMessage": last_sync_message,
            "lastDiff": {
                key: self.last_diff.get(key)
                for key in (
                    "addedCount",
                    "removedCount",
                    "unfrozenCount",
                    "reusedHashCount",
                    "totalHashCount",
                    "firstRun",
                )
                if key in self.last_diff
            },
            "autoLoginInProgress": bool(self.auto_login_in_progress or sync_in_progress),
            "autoLoginStatus": auto_login_status,
            "inventorySync": sync,
            "steamId": self.config.steam_id,
            "ledgerOrderCount": len(self.purchase_ledger.orders),
            "sellableTotal": sellable_total,
            "cooldownTotal": cooldown_total,
            "connectionStatus": connection_status,
            "configSummary": {
                "steam_id": self.config.steam_id,
                "has_steam_cookie": bool(self.config.steam_login_secure),
                "has_session_id": bool(self.config.session_id),
                "remember_login": bool(self.config.remember_login),
                "login_session_saved_at": self.config.login_session_saved_at,
                "proxy_url": self.config.proxy_url,
                "has_buff_session": bool(self.config.buff_session),
                "has_steamdt_key": bool(self.config.steamdt_api_key),
                "has_csqaq_token": bool(self.config.csqaq_api_token),
                "min_price_cny": self.config.min_price_cny,
                "min_acceptable_price_cny": self.config.min_acceptable_price_cny,
            },
            "items": items_out,
        }

    def toggle_self_use(self, hash_name: str, excluded: bool) -> bool:
        self.touch_heartbeat()
        for v in self.valuations:
            if v.group.market_hash_name == hash_name:
                v.group.excluded_self_use = bool(excluded)
                # v1.7: only an explicit user toggle writes the self-use memory.
                PersistenceManager.set_item_self_use(
                    hash_name, bool(excluded), self.config.exclusion_file
                )
                return True
        return False

    def update_item_cost(
        self, hash_name: str, unit_cost: float, override_buyer: Optional[float] = None
    ) -> bool:
        self.touch_heartbeat()
        for v in self.valuations:
            if v.group.market_hash_name == hash_name:
                if unit_cost >= 0:
                    v.group.unit_buy_cost_cny = round(float(unit_cost), 2)
                    v.effective_cost_cny = v.group.unit_buy_cost_cny
                    v.cost_is_estimated = False
                    v.cost_source = "手动设置成本" if unit_cost > 0 else ""
                v.override_buyer_cny = (
                    round(float(override_buyer), 2)
                    if (override_buyer and override_buyer > 0)
                    else None
                )
                if v.override_buyer_cny:
                    v.halted_by_circuit_breaker = False
                PersistenceManager.save_buy_costs(
                    {hash_name: v.group.unit_buy_cost_cny}, self.config.exclusion_file
                )
                return True
        return False

    @staticmethod
    def smart_parse_cookie_input(raw_text: str) -> Dict[str, str]:
        """
        Extracts steam_login_secure, session_id, and 17-digit steam_id from any
        raw user paste (single value, document.cookie, F12 row, or cURL command).
        Automatically generates a paired 24-char hex session_id if omitted.
        """
        text = (raw_text or "").strip()
        out: Dict[str, str] = {"steam_id": "", "steam_login_secure": "", "session_id": ""}
        if not text:
            return out

        m_login = re.search(r"steamLoginSecure\s*[=:\t]\s*([^;\s\"']+)", text, re.I)
        if m_login:
            out["steam_login_secure"] = m_login.group(1).strip()
        elif "%7C%7C" in text or "||" in text or re.match(r"^7656119\d{10}", text):
            out["steam_login_secure"] = re.split(r"[;\s\"']", text)[0].strip()

        m_sess = re.search(r"sessionid\s*[=:\t]\s*([a-fA-F0-9]{16,32})", text, re.I)
        if m_sess:
            out["session_id"] = m_sess.group(1).strip()

        if out["steam_login_secure"]:
            decoded = urllib.parse.unquote(out["steam_login_secure"])
            m_id = re.search(r"(7656119\d{10})", decoded)
            if m_id:
                out["steam_id"] = m_id.group(1)
            if not out["session_id"]:
                out["session_id"] = "".join(random.choice("0123456789abcdef") for _ in range(24))
        return out

    def save_config_dict(self, payload: Dict[str, Any]) -> None:
        self.touch_heartbeat()
        if "remember_login" in payload:
            self.config.remember_login = bool(payload.get("remember_login"))

        raw_smart = str(payload.get("smart_cookie_paste") or payload.get("steam_login_secure") or "").strip()
        if raw_smart:
            parsed = self.smart_parse_cookie_input(raw_smart)
            if parsed["steam_login_secure"]:
                self.config.steam_login_secure = parsed["steam_login_secure"]
            if parsed["session_id"] and not payload.get("session_id"):
                self.config.session_id = parsed["session_id"]
            if parsed["steam_id"]:
                self.config.steam_id = parsed["steam_id"]

        for key in (
            "steam_login_secure",
            "session_id",
            "proxy_url",
            "buff_session",
            "steamdt_api_key",
            "csqaq_api_token",
        ):
            if key in payload and payload[key] is not None:
                val = str(payload[key]).strip()
                if key == "proxy_url" or val:
                    setattr(self.config, key, val)

        for key in ("min_price_cny", "min_acceptable_price_cny", "pricing_floor_ratio"):
            if key not in payload:
                continue
            raw_val = payload.get(key)
            if raw_val is None or raw_val == "":
                if key == "min_acceptable_price_cny":
                    setattr(self.config, key, None)
                continue
            try:
                val = float(raw_val)
            except (TypeError, ValueError):
                continue
            if val >= 0:
                setattr(self.config, key, round(val, 2))

        if self.config.steam_login_secure:
            decoded = urllib.parse.unquote(self.config.steam_login_secure)
            m_id = re.search(r"(7656119\d{10})", decoded)
            if m_id:
                self.config.steam_id = m_id.group(1)
            if not self.config.session_id:
                self.config.session_id = "".join(
                    random.choice("0123456789abcdef") for _ in range(24)
                )
            if self.config.remember_login:
                self.config.login_session_saved_at = dt.datetime.now().strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
        if not self.config.remember_login:
            self.config.login_session_saved_at = ""
        PersistenceManager.save_config(
            self.config, include_secrets=self.config.remember_login
        )

    def save_login_session(self) -> Tuple[bool, str]:
        """Persist the current Steam/BUFF cookies for the next launch."""
        self.touch_heartbeat()
        if not self.config.steam_login_secure:
            return False, "当前没有可保存的 Steam 登录状态，请先完成登录或粘贴 Cookie。"
        if not self.config.session_id:
            self.config.session_id = "".join(
                random.choice("0123456789abcdef") for _ in range(24)
            )
        if not self.config.steam_id:
            decoded = urllib.parse.unquote(self.config.steam_login_secure)
            m_id = re.search(r"(7656119\d{10})", decoded)
            if m_id:
                self.config.steam_id = m_id.group(1)
        self.config.remember_login = True
        self.config.login_session_saved_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        PersistenceManager.save_config(self.config, include_secrets=True)
        self.connection_status["steam"] = {
            "ok": bool(self.valuations),
            "configured": True,
            "message": "登录状态已保存，下次启动会自动恢复",
        }
        return True, "已保存登录状态，下次启动无需重复登录。"

    def clear_login_session(self) -> Tuple[bool, str]:
        """Remove persisted and in-memory Steam/BUFF cookies."""
        self.touch_heartbeat()
        self.config.steam_login_secure = ""
        self.config.session_id = ""
        self.config.steam_id = ""
        self.config.buff_session = ""
        self.config.buff_device_id = ""
        self.config.login_session_saved_at = ""
        PersistenceManager.save_config(self.config, include_secrets=False)
        self.buff_client.steam_session_id = ""
        self.buff_client.steam_login_secure = ""
        self.buff_client.buff_session = ""
        self.buff_client.buff_device_id = ""
        self.connection_status["steam"] = {
            "ok": False,
            "configured": False,
            "message": "已清除登录状态",
        }
        self.connection_status["buff"] = {
            "ok": len(self.purchase_ledger.orders) > 0,
            "configured": len(self.purchase_ledger.orders) > 0,
            "message": f"本地账本已有 {len(self.purchase_ledger.orders)} 笔买单"
            if len(self.purchase_ledger.orders) > 0
            else "未配置 BUFF 会话或账单",
        }
        return True, "已清除登录状态；当前会话的 Cookie 也已从内存移除。"

    def sync_buff_orders(self, pasted_text: str = "") -> Tuple[int, str]:
        self.touch_heartbeat()
        # Auto-login refreshes self.config *after* this backend was constructed, but
        # BuffOrderSyncClient keeps copies of the cookies/proxy. Without this refresh
        # the OpenID handshake keeps using the stale (or dead-proxy) startup snapshot.
        self.buff_client.steam_session_id = self.config.session_id
        self.buff_client.steam_login_secure = self.config.steam_login_secure
        self.buff_client.buff_session = self.config.buff_session
        self.buff_client.buff_device_id = self.config.buff_device_id
        self.buff_client.proxy_url = self.config.proxy_url
        if pasted_text.strip():
            cnt = self.purchase_ledger.parse_pasted_orders_text(pasted_text)
            msg = f"已从粘贴文本解析 {cnt} 笔买单"
        else:
            cnt, msg = self.buff_client.sync_recent_buy_orders(max_pages=3)
            if self.buff_client.buff_session:
                self.config.buff_session = self.buff_client.buff_session
                PersistenceManager.save_config(
                    self.config, include_secrets=self.config.remember_login
                )

        for v in self.valuations:
            new_c, _src = self.purchase_ledger.compute_weighted_unit_cost(
                market_hash_name=v.group.market_hash_name,
                market_name_cn=v.group.market_name_cn,
                inventory_qty=v.group.quantity,
                fallback_cost=v.group.unit_buy_cost_cny,
            )
            if new_c > 0:
                v.group.unit_buy_cost_cny = new_c
                v.effective_cost_cny = new_c
                if (_src or "").startswith("BUFF账单"):
                    v.cost_source = "BUFF账单加权"
                    v.cost_is_estimated = False
        PersistenceManager.save_buy_costs(
            {
                v.group.market_hash_name: v.group.unit_buy_cost_cny
                for v in self.valuations
            },
            self.config.exclusion_file,
        )
        self.connection_status["buff"] = {
            "ok": len(self.purchase_ledger.orders) > 0 or cnt > 0,
            "configured": True,
            "message": f"{msg} (账本共 {len(self.purchase_ledger.orders)} 笔买单)",
        }
        return cnt, msg

    def test_all_connections(self) -> Dict[str, Dict[str, Any]]:
        """
        Tests live connectivity for Steam Inventory, BUFF Order History,
        SteamDT Open API, and CSQAQ Open API, updating `self.connection_status`.
        """
        self.touch_heartbeat()
        # 1. Test Steam Inventory endpoint
        if not self.config.steam_id or not self.config.steam_login_secure:
            self.connection_status["steam"] = {
                "ok": False,
                "configured": False,
                "message": "未填入 steamLoginSecure（请在向导第 ① 步粘贴）",
            }
        else:
            t0 = time.time()
            try:
                url = (
                    f"https://steamcommunity.com/inventory/"
                    f"{self.config.steam_id}/{self.config.app_id}/{self.config.context_id}?l=schinese&count=20"
                )
                data = self.client.request_json(url)
                ms = int((time.time() - t0) * 1000)
                if data and data.get("success"):
                    total_cnt = int(data.get("total_inventory_count") or len(data.get("assets") or []))
                    self.connection_status["steam"] = {
                        "ok": True,
                        "configured": True,
                        "message": f"已连通 (SteamID: {self.config.steam_id} · 检测到库存 {total_cnt} 件 · {ms}ms)",
                    }
                else:
                    self.connection_status["steam"] = {
                        "ok": False,
                        "configured": True,
                        "message": f"Steam 返回失败: {data}",
                    }
            except Exception as e:
                self.connection_status["steam"] = {
                    "ok": False,
                    "configured": True,
                    "message": f"连接失败: {e} (请检查 Watt Toolkit 或第 ③ 步代理端口)",
                }

        # 2. Test BUFF personal order history or local ledger
        if self.config.buff_session or (self.config.steam_login_secure and self.config.session_id):
            self.buff_client.steam_session_id = self.config.session_id
            self.buff_client.steam_login_secure = self.config.steam_login_secure
            self.buff_client.buff_session = self.config.buff_session
            self.buff_client.proxy_url = self.config.proxy_url
            cnt, msg = self.buff_client.sync_recent_buy_orders(max_pages=1)
            has_data = len(self.purchase_ledger.orders) > 0
            self.connection_status["buff"] = {
                "ok": has_data or ("成功" in msg),
                "configured": True,
                "message": f"{msg} (本地账本共 {len(self.purchase_ledger.orders)} 笔)",
            }
        else:
            has_data = len(self.purchase_ledger.orders) > 0
            self.connection_status["buff"] = {
                "ok": has_data,
                "configured": has_data,
                "message": f"本地账本已有 {len(self.purchase_ledger.orders)} 笔买单" if has_data else "未配置 BUFF 会话或账单",
            }

        # 3. Test SteamDT Open Platform Key (optional)
        if not self.config.steamdt_api_key:
            self.connection_status["steamdt"] = {
                "ok": False,
                "configured": False,
                "message": "未配置 (可选接口，不填不影响核心功能)",
            }
        else:
            p = self.client.fetch_external_cash_price("Kilowatt Case")
            self.connection_status["steamdt"] = {
                "ok": p is not None and p > 0,
                "configured": True,
                "message": f"已连通 (千瓦武器箱场外底价 ¥{p:.2f})" if (p and p > 0) else "Key 校验失败或配额耗尽",
            }

        # 4. Test CSQAQ Open Token (optional)
        if not self.config.csqaq_api_token:
            self.connection_status["csqaq"] = {
                "ok": False,
                "configured": False,
                "message": "未配置 (可选接口，不填不影响核心功能)",
            }
        else:
            p = self.client.fetch_external_cash_price("Kilowatt Case")
            self.connection_status["csqaq"] = {
                "ok": p is not None and p > 0,
                "configured": True,
                "message": f"已连通 (场外参考底价 ¥{p:.2f})" if (p and p > 0) else "Token 校验失败或连接异常",
            }

        return self.connection_status

    @staticmethod
    def _cost_source_label(src_note: str, has_saved_cost: bool) -> str:
        if (src_note or "").startswith("BUFF账单"):
            return "BUFF账单加权"
        if has_saved_cost:
            return "自填/估算成本"
        return "按7日均价估算"

    def start_inventory_sync(
        self,
        async_mode: bool = True,
        sync_buff: bool = False,
        force_restart: bool = False,
        incremental: bool = True,
    ) -> Dict[str, Any]:
        """Unified entry point for startup, manual pull, and wizard pull."""
        self.touch_heartbeat()
        if not self.config.steam_id or not self.config.steam_login_secure:
            return {
                "ok": False,
                "started": False,
                "message": "请先在【账号连接向导】第 ① 步粘贴你的 steamLoginSecure Cookie！",
                "state": self.get_state_payload(),
            }
        return self.inventory_sync.start(
            async_mode=async_mode,
            sync_buff=sync_buff,
            force_restart=force_restart,
            incremental=incremental,
        )

    def _cached_history(self, hash_name: str) -> List[Any]:
        """Reuse the cached 30-day curve when it is younger than the TTL."""
        if not self.snapshot_cache.history_is_fresh(
            hash_name, self.config.market_cache_ttl_sec
        ):
            return []
        data = self.snapshot_cache.valuations.get(hash_name) or {}
        metrics = data.get("metrics") or {}
        try:
            metrics_obj = MarketMetrics.from_cache_dict(metrics)
        except Exception:
            return []
        return list(metrics_obj.history)

    @staticmethod
    def _diff_message(
        diff: Dict[str, Any],
        elapsed: float,
        total_groups: int,
        warnings: int,
        incremental: bool = True,
    ) -> str:
        if diff.get("firstRun"):
            text = (
                f"真实库存已加载 ({elapsed:.1f}s · {total_groups} 个品种 · "
                f"{diff.get('addedCount', 0)} 件饰品)"
            )
        elif incremental:
            text = (
                f"✅ 库存已同步 ({elapsed:.1f}s)：新增 {diff.get('addedCount', 0)} 件"
                f" · 已售出/减少 {diff.get('removedCount', 0)} 件"
                f" · 复用缓存 {diff.get('reusedHashCount', 0)} 款"
            )
        else:
            text = (
                f"✅ 全量行情已刷新 ({elapsed:.1f}s)：{diff.get('totalHashCount', total_groups)} 款"
                f" · 新增 {diff.get('addedCount', 0)} 件"
                f" · 已售出/减少 {diff.get('removedCount', 0)} 件"
            )
        frozen = int(diff.get("unfrozenCount") or 0)
        if frozen > 0:
            text += f" · {frozen} 件冷却解冻"
        if warnings:
            text += f" · {warnings} 件盘口降级"
        return text

    def fetch_real_inventory(
        self,
        _allow_cookie_refresh: bool = True,
        progress_cb: Optional[Any] = None,
        cancel_event: Optional[Any] = None,
        incremental: bool = True,
    ) -> Tuple[bool, str]:
        """Pull the real CS2 inventory and rebuild `self.valuations`.

        v1.7 `incremental=True` (default) only prices `market_hash_name`s that
        are missing from `inventory_cache.json`; everything else is restored
        from the snapshot, so a routine startup is one `/inventory` request.
        `incremental=False` re-prices every sellable item (the 30-day history
        curve is still reused for up to `market_cache_ttl_sec`).
        """
        self.touch_heartbeat()
        if not self.config.steam_id or not self.config.steam_login_secure:
            return False, "请先在【账号连接向导】第 ① 步粘贴你的 steamLoginSecure Cookie！"
        started_at = time.time()

        try:
            excl_set, incl_set, saved_costs = PersistenceManager.load_tri_state_prefs(
                self.config.exclusion_file
            )
            setattr(self.client, "_included_set", incl_set)
            ledger_latest: Dict[str, float] = {}
            for rec in self.purchase_ledger.orders.values():
                rec_hash = str(getattr(rec, "market_hash_name", "") or "").strip().lower()
                rec_ts = int(getattr(rec, "purchased_at", 0) or 0)
                if rec_ts > 10**12:
                    rec_ts //= 1000
                if rec_hash and rec_ts > 0:
                    ledger_latest[rec_hash] = max(
                        ledger_latest.get(rec_hash, 0.0), float(rec_ts)
                    )
            groups = self.client.fetch_inventory_groups(
                excl_set, saved_costs, ledger_latest
            )
            if cancel_event is not None and cancel_event.is_set():
                return False, "库存同步已取消"
            if not groups:
                message = (
                    f"SteamID ({self.config.steam_id}) 库存为空，"
                    "未找到可估值或 7 天冷却中的 CS2 饰品。"
                )
                self.last_sync_message = message
                self.connection_status["steam"] = {
                    "ok": False,
                    "configured": True,
                    "message": message,
                }
                return False, message

            # A different account must never reuse another account's snapshot.
            if not self.snapshot_cache.is_valid_for(self.config.steam_id):
                if self.snapshot_cache.steam_id != self.config.steam_id:
                    self.snapshot_cache.reset()
                self.snapshot_cache.steam_id = self.config.steam_id
            diff = self.snapshot_cache.compute_diff(groups)
            self.last_diff = diff

            # Only newly bought items need a fresh BUFF ledger pull (one page).
            if diff.get("addedCount") and self.config.buff_session:
                try:
                    self.sync_buff_orders("")
                    saved_costs = PersistenceManager.load_tri_state_prefs(
                        self.config.exclusion_file
                    )[2]
                except Exception:
                    pass

            # Sellable items first so the user's real queue is ready first.
            ordered = sorted(
                groups,
                key=lambda g: (bool(g.excluded_self_use), g.market_hash_name),
            )
            new_hashes = set(diff.get("newHashNames") or [])
            if incremental:
                fetch_targets = set(new_hashes)
            else:
                # Full refresh: every sellable item, plus excluded items that
                # have never been priced.
                fetch_targets = {
                    g.market_hash_name
                    for g in ordered
                    if (not g.excluded_self_use) or g.market_hash_name in new_hashes
                }

            real_vals: List[ItemValuation] = []
            price_warnings: List[str] = []
            hardcoded_failures = 0
            failed_hashes: set = set()
            fetched_groups = 0
            total = len(ordered)
            for index, g in enumerate(ordered, start=1):
                if cancel_event is not None and cancel_event.is_set():
                    return False, "库存同步已取消"
                if progress_cb is not None:
                    try:
                        progress_cb(
                            "fetching_market",
                            index,
                            total,
                            g.market_name_cn or g.market_hash_name,
                        )
                    except Exception:
                        pass

                had_saved_cost = g.unit_buy_cost_cny > 0
                ledger_cost, src_note = self.purchase_ledger.compute_weighted_unit_cost(
                    market_hash_name=g.market_hash_name,
                    market_name_cn=g.market_name_cn,
                    inventory_qty=g.quantity,
                    fallback_cost=g.unit_buy_cost_cny,
                )
                if ledger_cost > 0:
                    g.unit_buy_cost_cny = ledger_cost
                cost_source = self._cost_source_label(
                    src_note, had_saved_cost or ledger_cost > 0
                )

                cached_entry = self.snapshot_cache.valuations.get(g.market_hash_name)
                if g.market_hash_name not in fetch_targets and cached_entry:
                    try:
                        val = ItemValuation.from_cache_dict(cached_entry, g)
                        if g.asset_ids and not val.batches_t1:
                            # e.g. the item was fully on 7-day cooldown when it
                            # was cached and has just unfrozen: rebuild the
                            # pyramid from the cached price levels, no network.
                            val.batches_t1, val.batches_t14 = self.engine.rebuild_batches(
                                g,
                                val.metrics,
                                val.t1_buyer_cny,
                                val.t14_buyer_cny,
                            )
                        val.cost_source = cost_source
                        real_vals.append(val)
                        self.valuations = list(real_vals)
                        self.data_source = "real"
                        continue
                    except Exception:
                        pass  # corrupted cache entry -> fall through and re-price

                fetched_groups += 1
                # 1) history first, exactly once; the orderbook fallback below
                #    must never issue a second QueryPriceHistory call.
                #    v1.8: reuse the cached 6h-old curve in BOTH modes, and skip
                #    the slow 30-day pull for self-use items (reference price only).
                hist: List[Any] = self._cached_history(g.market_hash_name)
                skip_history = bool(
                    g.excluded_self_use
                    and getattr(self.config, "skip_history_for_excluded_items", True)
                )
                if not hist and not skip_history:
                    try:
                        hist = self.client.fetch_history(
                            g.market_hash_name, fast_mode=True
                        )
                    except Exception:
                        hist = []
                if cancel_event is not None and cancel_event.is_set():
                    return False, "库存同步已取消"

                val: Optional[ItemValuation] = None
                try:
                    tiers, bid1 = self.client.fetch_orderbook(
                        g.market_hash_name, fast_mode=True
                    )
                    ext = self.client.fetch_external_cash_price(g.market_hash_name)
                    val = self.engine.evaluate_item(g, tiers, bid1, hist, ext)
                except Exception as exc:
                    # Fallback: real lowest listing price (never hard-coded ¥10)
                    try:
                        ask1 = self.client.fetch_price_overview(
                            g.market_hash_name, fast_mode=True
                        )
                        val = self.engine.evaluate_item(
                            g,
                            [OrderTier(price_cny=ask1, tier_volume=1, cumulative_volume=1)],
                            0.0,
                            hist,
                            None,
                        )
                        price_warnings.append(
                            f"{g.market_hash_name}: 订单簿失败，已用最低挂单价 ¥{ask1:.2f}"
                        )
                    except Exception:
                        hardcoded_failures += 1
                        failed_hashes.add(g.market_hash_name)
                        val = self.engine.evaluate_item(
                            g,
                            [OrderTier(price_cny=10.0, tier_volume=5, cumulative_volume=5)],
                            8.5,
                            [],
                            None,
                        )
                        price_warnings.append(f"{g.market_hash_name}: 盘口全部失败 ({exc})")
                if val is not None:
                    val.cost_source = cost_source
                    real_vals.append(val)
                    self.valuations = list(real_vals)
                    self.data_source = "real"
                    # v1.8: real-time per-item persistence. Closing the window
                    # at 6/14 no longer throws away the 6 priced items.
                    if g.market_hash_name not in failed_hashes:
                        try:
                            self.snapshot_cache.steam_id = self.config.steam_id
                            self.snapshot_cache.upsert_valuation(val)
                        except Exception:
                            pass

            if cancel_event is not None and cancel_event.is_set():
                return False, "库存同步已取消"
            if not real_vals:
                message = "拉取库存成功但未能完成任何饰品的盘口查价，请检查网络或加速器。"
                self.last_sync_message = message
                return False, message
            if fetched_groups > 0 and hardcoded_failures == fetched_groups:
                message = (
                    "盘口接口全部失败，已停止生成估值以避免显示假价格："
                    + (price_warnings[0] if price_warnings else "")
                )
                self.last_sync_message = message
                return False, message

            self.valuations = real_vals
            self.data_source = "real"
            self.snapshot_cache.steam_id = self.config.steam_id
            # Never persist a ¥10 placeholder: it would be replayed as a real
            # cached price on the next launch.
            cache_vals = [
                v
                for v in real_vals
                if v.group.market_hash_name not in failed_hashes
            ]
            if cache_vals:
                self.snapshot_cache.sync_from_valuations(cache_vals)
            # Only buy costs are written here: the user's self-use memory must
            # never be rebuilt from a background inventory pull.
            PersistenceManager.save_buy_costs(
                {
                    v.group.market_hash_name: v.group.unit_buy_cost_cny
                    for v in real_vals
                },
                self.config.exclusion_file,
            )
            # A quick incremental sync should stay ~1s; only reconcile the
            # ledger when something was actually sold / on an explicit refresh.
            if diff.get("removedCount") or not incremental:
                try:
                    self.reconcile_listed_assets()
                except Exception:
                    pass
            self.last_sync_message = self._diff_message(
                diff,
                time.time() - started_at,
                len(real_vals),
                len(price_warnings),
                incremental=incremental,
            )
            self.connection_status["steam"] = {
                "ok": True,
                "configured": True,
                "message": self.last_sync_message,
            }
            return True, self.last_sync_message
        except Exception as e:
            message = str(e)
            # A stale steamLoginSecure often surfaces as 401/403 or a login
            # redirect. Before asking the user to type a password again, try
            # one silent refresh from the already-logged-in Edge profile.
            if _allow_cookie_refresh and self.config.remember_login and any(
                token in message.lower()
                for token in ("401", "403", "login", "unauthorized", "forbidden")
            ):
                if self.try_sync_cookies_from_cdp():
                    return self.fetch_real_inventory(
                        _allow_cookie_refresh=False,
                        progress_cb=progress_cb,
                        cancel_event=cancel_event,
                        incremental=incremental,
                    )
            self.connection_status["steam"] = {
                "ok": False,
                "configured": True,
                "message": f"拉取真实库存失败: {e}",
            }
            self.last_sync_message = f"拉取真实库存失败: {e}"
            return False, f"拉取真实库存失败: {e}"

    def try_sync_cookies_from_cdp(self) -> bool:
        """Attempts to pull logged-in Steam & BUFF cookies directly from Edge memory via CDP."""
        if not self.config.remember_login:
            return False
        extracted = extract_cookies_from_cdp(self.cdp_port)
        changed = False
        if extracted.get("steam_login_secure"):
            self.config.steam_login_secure = extracted["steam_login_secure"]
            self.config.steam_id = extracted.get("steam_id") or self.config.steam_id
            if extracted.get("session_id"):
                self.config.session_id = extracted["session_id"]
            changed = True
        if extracted.get("buff_session"):
            self.config.buff_session = extracted["buff_session"]
            if extracted.get("buff_device_id"):
                self.config.buff_device_id = extracted["buff_device_id"]
            changed = True
        if changed:
            self.config.login_session_saved_at = dt.datetime.now().strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            PersistenceManager.save_config(self.config, include_secrets=True)
        return bool(extracted.get("steam_login_secure"))

    def _sniff_session_cookies_async(self) -> None:
        """Read Steam/BUFF cookies from the Edge profile without blocking startup."""

        def _worker() -> None:
            try:
                self.try_sync_cookies_from_cdp()
            except Exception:
                pass

        threading.Thread(
            target=_worker, daemon=True, name="SteamAutoFlipCDPSniff"
        ).start()

    def start_startup_auto_pull_if_ready(self) -> None:
        """
        Called automatically when the desktop window starts:
        If config.json already has credentials (or Edge profile already has logged-in
        cookies in CDP), automatically pulls the real Steam inventory in the
        background so the user doesn't have to click anything!

        v1.8: with a saved session the diff starts after 0.1s (no 2s of blind
        sleeps); the BUFF cookie sniff runs in its own background thread.
        """

        def _start_sync() -> None:
            self.auto_login_status = (
                "🔄 正在后台增量核对库存变化（无新增饰品时约 1 秒完成）..."
            )
            self.start_inventory_sync(
                async_mode=True, sync_buff=False, incremental=True
            )

        def _bg() -> None:
            if not self.config.remember_login:
                return

            # Fast path: a persisted session is enough to run the diff now.
            if self.config.steam_login_secure and self.config.steam_id:
                if not self.config.buff_session:
                    self._sniff_session_cookies_async()
                time.sleep(0.1)
                _start_sync()
                return

            # Slow path: no cookie on disk, wait for the Edge CDP endpoint
            # (it needs 1-3s to come up after the window opens).
            deadline = time.time() + 8.0
            while time.time() < deadline and not self.config.steam_login_secure:
                if self.try_sync_cookies_from_cdp():
                    break
                time.sleep(0.5)
            if self.config.steam_login_secure and self.config.steam_id:
                if not self.config.buff_session:
                    self._sniff_session_cookies_async()
                _start_sync()

        threading.Thread(
            target=_bg, daemon=True, name="SteamAutoFlipStartupPull"
        ).start()

    def start_automated_account_login(
        self, username: str = "", password: str = "", guard_code: str = ""
    ) -> Tuple[bool, str]:
        """
        Zero-manual-cookie login pipeline:
        1. Opens Steam official login tab in the same Edge profile via CDP.
        2. Injects username, password, and optional 5-digit guard code automatically.
        3. Polls CDP `Network.getAllCookies` until `steamLoginSecure` appears.
        4. Automatically navigates the tab to `buff.163.com/account/login/steam` and
           auto-clicks `#imageLogin` on Steam OpenID to capture BUFF `session`.
        5. Closes the auxiliary login tab and triggers `sync_buff_orders()` +
           `fetch_real_inventory()` automatically!
        """
        self.touch_heartbeat()
        if self.auto_login_in_progress:
            return True, "自动登录流程已在运行中，请稍候..."

        self.auto_login_in_progress = True
        self.auto_login_status = "🚀 正在拉起内置登录通道并自动填入账号密码..."

        def _worker() -> None:
            tab_id = ""
            ws_url = ""
            try:
                # 1. Open Steam login page in CDP (retry while Edge finishes booting)
                login_url = "https://steamcommunity.com/login/home/?goto=my%2Finventory%2F"
                tab_info = None
                cdp_deadline = time.time() + 8.0
                while time.time() < cdp_deadline:
                    tab_info = open_cdp_tab(self.cdp_port, login_url)
                    if tab_info:
                        break
                    time.sleep(0.5)
                if not tab_info:
                    self.auto_login_status = (
                        "⚠️ 未检测到内置浏览器的调试端口 (127.0.0.1:%d)。"
                        "请关闭残留的 SteamAutoLister 窗口后重新打开软件再试。" % self.cdp_port
                    )
                    self.auto_login_in_progress = False
                    return
                tab_id = str(tab_info.get("id", ""))
                ws_url = str(tab_info.get("webSocketDebuggerUrl", ""))

                autofill_js = build_steam_autofill_js(
                    username=username.strip(),
                    password=password,
                    two_factor_code=guard_code.strip(),
                )

                # 2. Poll up to 90s for steamLoginSecure to appear in browser memory
                deadline = time.time() + 90.0
                steam_logged_in = False
                while time.time() < deadline:
                    if ws_url and username.strip() and password:
                        step_res = evaluate_js_on_tab(ws_url, autofill_js)
                        if step_res == "CREDENTIALS_SUBMITTED":
                            self.auto_login_status = (
                                "📱 已自动提交账号密码！若有手机令牌提示，请在手机 Steam App 点击「批准」..."
                            )
                    if self.try_sync_cookies_from_cdp():
                        steam_logged_in = True
                        break
                    time.sleep(1.0)

                if not steam_logged_in:
                    self.auto_login_status = (
                        "⚠️ 登录等待超时（90秒），若窗口仍在请完成登录，程序会自动继续捕获"
                    )
                    self.auto_login_in_progress = False
                    return

                # 3. Chain automatic BUFF Steam OpenID login
                self.auto_login_status = (
                    f"✅ Steam 登录成功 (ID: {self.config.steam_id})！正在自动免密授权 BUFF..."
                )
                if ws_url:
                    navigate_tab(
                        ws_url,
                        "https://buff.163.com/account/login/steam?back_url=/market/buy_order/history",
                    )
                    openid_js = build_steam_autofill_js("", "", "")
                    session_before = self.config.buff_session
                    buff_deadline = time.time() + 10.0
                    while time.time() < buff_deadline:
                        evaluate_js_on_tab(ws_url, openid_js)
                        self.try_sync_cookies_from_cdp()
                        # Only stop early when this run actually refreshed the session;
                        # a stale saved session must not short-circuit the OpenID dance.
                        if (
                            self.config.buff_session
                            and self.config.buff_session != session_before
                        ):
                            break
                        time.sleep(1.0)

                if tab_id:
                    close_cdp_tab(self.cdp_port, tab_id)

                # 4. Automatically pull BUFF orders and real Steam inventory!
                self.auto_login_status = "📦 正在全自动拉取 BUFF 历史买单与 Steam 真实库存（约 1-3 分钟）..."
                try:
                    self.sync_buff_orders("")
                except Exception:
                    pass
                sync_result = self.start_inventory_sync(
                    async_mode=False, sync_buff=False
                )
                if sync_result.get("state") == "ready":
                    self.auto_login_status = (
                        f"🎉 全自动登录与库存拉取完成：{sync_result.get('phaseText', '')}"
                    )
                else:
                    self.auto_login_status = (
                        "⚠️ 已自动保存 Cookie，但拉取库存遇到网络提示："
                        + str(sync_result.get("phaseText") or sync_result.get("message") or "未知错误")
                    )
            except Exception as e:
                self.auto_login_status = f"⚠️ 自动登录流程异常: {e}"
            finally:
                self.auto_login_in_progress = False

        threading.Thread(target=_worker, daemon=True).start()
        return True, self.auto_login_status



def create_apple_http_server(
    backend: AppleDesktopBackend, host: str = "127.0.0.1", port: int = 0
) -> Tuple[http.server.HTTPServer, int]:
    html_path = resolve_resource_path(os.path.join("ui", "apple_stocks_ui.html"))

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _send_json(self, data: Dict[str, Any], status: int = 200) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            backend.touch_heartbeat()
            if self.path in ("/", "/index.html") or self.path.startswith("/?"):
                if os.path.exists(html_path):
                    with open(html_path, "r", encoding="utf-8") as f:
                        html_str = f.read()
                    if "</body>" in html_str and "/api/heartbeat" not in html_str:
                        html_str = html_str.replace(
                            "</body>", DESKTOP_BRIDGE_JS + "</body>", 1
                        )
                    content = html_str.encode("utf-8")
                else:
                    content = b"<h1>Apple UI HTML not found</h1>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
            elif self.path in ("/favicon.ico", "/assets/app_icon.ico"):
                ico_p = resolve_resource_path(os.path.join("assets", "app_icon.ico"))
                if os.path.exists(ico_p):
                    with open(ico_p, "rb") as f:
                        ico_bytes = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/x-icon")
                    self.send_header("Content-Length", str(len(ico_bytes)))
                    self.end_headers()
                    self.wfile.write(ico_bytes)
                else:
                    self.send_response(404)
                    self.end_headers()
            elif self.path == "/assets/app_icon.png":
                png_p = resolve_resource_path(os.path.join("assets", "app_icon.png"))
                if os.path.exists(png_p):
                    with open(png_p, "rb") as f:
                        png_bytes = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(png_bytes)))
                    self.end_headers()
                    self.wfile.write(png_bytes)
                else:
                    self.send_response(404)
                    self.end_headers()
            elif self.path.startswith("/api/batch_sell/status"):
                self._send_json(backend.batch_coordinator.status())
            elif self.path.startswith("/api/state"):
                self._send_json({"ok": True, "data": backend.get_state_payload()})
            elif self.path.startswith("/api/heartbeat"):
                self._send_json({"ok": True, "app": "SteamAutoFlip"})
            else:
                self._send_json({"ok": False, "error": "Not found"}, status=404)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = (
                self.rfile.read(length).decode("utf-8", errors="replace")
                if length > 0
                else "{}"
            )
            try:
                body = json.loads(raw_body)
            except Exception:
                body = {}

            if self.path == "/api/heartbeat":
                backend.touch_heartbeat()
                self._send_json({"ok": True, "app": "SteamAutoFlip"})
            elif self.path == "/api/window_closed":
                backend.mark_window_closed()
                self._send_json({"ok": True})
            elif self.path == "/api/toggle_self_use":
                ok = backend.toggle_self_use(
                    str(body.get("hashName", "")), bool(body.get("excluded", False))
                )
                self._send_json({"ok": ok, "state": backend.get_state_payload()})
            elif self.path == "/api/update_cost":
                ok = backend.update_item_cost(
                    str(body.get("hashName", "")),
                    float(body.get("unitCost", 0.0)),
                    float(body["overrideBuyer"]) if body.get("overrideBuyer") else None,
                )
                self._send_json({"ok": ok})
            elif self.path == "/api/save_config":
                backend.save_config_dict(body)
                self._send_json({"ok": True, "state": backend.get_state_payload()})
            elif self.path == "/api/save_login_session":
                ok, msg = backend.save_login_session()
                self._send_json({"ok": ok, "message": msg, "state": backend.get_state_payload()})
            elif self.path == "/api/clear_login_session":
                ok, msg = backend.clear_login_session()
                self._send_json({"ok": ok, "message": msg, "state": backend.get_state_payload()})
            elif self.path == "/api/sync_buff":
                cnt, msg = backend.sync_buff_orders(str(body.get("pastedText", "")))
                self._send_json({"ok": True, "added": cnt, "message": msg, "state": backend.get_state_payload()})
            elif self.path == "/api/test_connections":
                status_map = backend.test_all_connections()
                self._send_json({"ok": True, "connectionStatus": status_map, "state": backend.get_state_payload()})
            elif self.path == "/api/fetch_inventory":
                async_mode = bool(body.get("async_mode", True))
                mode = str(body.get("mode") or "").strip().lower()
                incremental = body.get("incremental")
                if incremental is None:
                    incremental = mode not in ("full", "refresh", "full_refresh")
                sync_result = backend.start_inventory_sync(
                    async_mode=async_mode,
                    sync_buff=False,
                    force_restart=bool(body.get("force_restart", False)),
                    incremental=bool(incremental),
                )
                sync_result["state"] = backend.get_state_payload()
                self._send_json(sync_result)
            elif self.path == "/api/batch_sell":
                self._send_json(backend.start_batch_sell(body))
            elif self.path == "/api/batch_sell/abort":
                self._send_json(backend.batch_coordinator.abort())
            elif self.path == "/api/reconcile_listings":
                counts = backend.reconcile_listed_assets()
                self._send_json(
                    {
                        "ok": True,
                        "counts": counts,
                        "state": backend.get_state_payload(),
                    }
                )
            elif self.path == "/api/auto_login":
                ok, msg = backend.start_automated_account_login(
                    username=str(body.get("username", "")),
                    password=str(body.get("password", "")),
                    guard_code=str(body.get("guardCode", "")),
                )
                self._send_json({"ok": ok, "message": msg, "state": backend.get_state_payload()})
            else:
                self._send_json({"ok": False, "error": "Unknown endpoint"}, status=404)

    # Prefer deterministic port DEFAULT_APPLE_PORT when port == 0 so browser refresh
    # always hits the same port, falling back to any free OS port if occupied.
    #
    # CAUTION: allow_reuse_address = True means SO_REUSEADDR, so on Windows a
    # SECOND socket can bind an already-listening port without OSError -- and
    # incoming connections then keep landing on the OLD instance. That is exactly
    # the "window opens but every request 404s / goes stale" failure (and makes
    # the unit tests non-deterministic). Probe before binding: if the port already
    # has a live listener, take an ephemeral port instead of hijacking it.
    def _port_has_listener(h: str, p: int) -> bool:
        try:
            with socket.create_connection((h, p), timeout=0.25):
                return True
        except OSError:
            return False

    if port == 0:
        target_port = (
            0 if _port_has_listener(host, DEFAULT_APPLE_PORT) else DEFAULT_APPLE_PORT
        )
        try:
            server: http.server.HTTPServer = ReusableThreadingHTTPServer(
                (host, target_port), Handler
            )
        except OSError:
            server = ReusableThreadingHTTPServer((host, 0), Handler)
    else:
        server = ReusableThreadingHTTPServer((host, port), Handler)

    actual_port = server.server_address[1]
    return server, actual_port


def wait_for_window_lifecycle(
    backend: AppleDesktopBackend,
    startup_grace_sec: float = 45.0,
    heartbeat_timeout_sec: float = 12.0,
    close_grace_sec: float = 2.0,
    poll_interval_sec: float = 0.25,
) -> None:
    """
    Keeps the local HTTP server alive even when msedge.exe delegates the window
    to a background Edge process and exits in 0.1s!
    1. Waits up to `startup_grace_sec` (25s) for the browser window to make its
       first connection (`backend.has_connected`).
    2. Once connected, stays alive as long as `/api/heartbeat` pings arrive within
       `heartbeat_timeout_sec` (8s).
    3. Exits cleanly `close_grace_sec` (2s) after `/api/window_closed` is received
       (if no F5 refresh heartbeat arrived in the meantime).
    """
    start_wait = time.time()
    while True:
        now = time.time()
        if not backend.has_connected:
            if (now - start_wait) >= startup_grace_sec:
                break
        else:
            if (
                backend.close_requested_ts is not None
                and (now - backend.close_requested_ts) >= close_grace_sec
            ):
                break
            if (now - backend.last_active_ts) >= heartbeat_timeout_sec:
                break
        time.sleep(poll_interval_sec)


def _WaitUntilServerReady(host: str, port: int, timeout_sec: float = 3.0) -> bool:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.2):
                return True
        except OSError:
            time.sleep(0.05)
    return False


def _is_steam_autoflip_alive(host: str, port: int) -> bool:
    try:
        url = f"http://{host}:{port}/api/heartbeat"
        with urllib.request.urlopen(url, timeout=0.4) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return bool(data.get("ok") and data.get("app") == "SteamAutoFlip")
    except Exception:
        return False


