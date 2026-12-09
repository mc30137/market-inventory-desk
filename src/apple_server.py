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
import secrets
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
    is_steam_cookie_expired,
    navigate_tab,
    open_cdp_tab,
    parse_steam_jwt_expiry,
    refresh_steam_session_via_cdp,
)
from src.listing_patrol_mixin import ActiveListing, patrol_decision
from src import start_menu as start_menu_helper
from src.models import AppConfig, InventoryGroup, ItemValuation, MarketMetrics, OrderTier, PricePoint, SteamFeeCalculator
from src.pricing import SmartPricingEngine
from src.steam_client import HOT_MARKET_CATALOG, SteamClient
from src.storage import (
    InventorySnapshotCache,
    ListedAssetLedger,
    PersistenceManager,
)

DEFAULT_APPLE_PORT = 28473

# v2.5: background workers (listing reconcile / Tier-2 pricing) are registered
# here so tests and the launcher can join them instead of racing file cleanup.
_BACKGROUND_WORKERS: List[Any] = []
_BACKGROUND_WORKERS_LOCK = threading.Lock()

DESKTOP_BRIDGE_JS = r"""
<script>
(function() {
  if (window.location.hostname !== "127.0.0.1" && window.location.hostname !== "localhost") {
    return;
  }
  window.__safDesktopBridge = true;
  if (typeof window.fetch === "function" && !window.__safFetchWrapped) {
    window.__safFetchWrapped = true;
    var _origFetch = window.fetch.bind(window);
    window.fetch = function(input, init) {
      try {
        var urlStr = typeof input === "string" ? input : ((input && input.url) || "");
        var method = ((init && init.method) || "GET").toUpperCase();
        if (method !== "GET" && method !== "HEAD" && urlStr.indexOf("/api/") !== -1 && window.__SAF_CSRF_TOKEN__) {
          init = Object.assign({}, init || {});
          var hdrs = new Headers(init.headers || {});
          if (!hdrs.has("X-CSRF-Token")) {
            hdrs.set("X-CSRF-Token", window.__SAF_CSRF_TOKEN__);
          }
          init.headers = hdrs;
        }
      } catch (e) {}
      return _origFetch(input, init);
    };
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
          d.strategy || "",
          d.enablePyramid ? "1" : "0",
          d.patrolEnabled ? "1" : "0",
          d.targetSellByDate || "",
          (d.items || []).length,
          d.sellableTotal || 0,
          (d.items || []).filter(function(x) { return x.excludedSelfUse; }).length,
          (d.items || []).reduce(function(a, x) { return a + (x.pendingQuantity || 0); }, 0),
          (d.items || []).reduce(function(a, x) { return a + (x.listedQuantity || 0) + (x.myListedCount || 0); }, 0),
          d.cooldownTotal || 0,
          d.myListedTotal || 0,
          d.sessionExpired ? "1" : "0",
          d.protectedContextError || "",
          d.lastSyncMessage || "",
          d.autoLoginStatus || "",
          d.autoLoginInProgress ? "1" : "0",
          (d.inventorySync && d.inventorySync.state) || "",
          (d.inventorySync && d.inventorySync.inProgress) ? "1" : "0",
          (d.inventorySync && d.inventorySync.currentIndex) || 0,
          (d.inventorySync && d.inventorySync.totalGroups) || 0,
          (d.inventorySync && d.inventorySync.phaseText) || "",
          Math.floor((d.inventorySync && d.inventorySync.elapsedSec) || 0),
          (d.listingSync && d.listingSync.state) || "",
          (d.listingSync && d.listingSync.inProgress) ? "1" : "0",
          (d.listingSync && d.listingSync.rateLimited) ? "1" : "0"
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
      var payload = JSON.stringify({csrfToken: window.__SAF_CSRF_TOKEN__ || ""});
      navigator.sendBeacon("/api/window_closed", new Blob([payload], {type: "application/json"}));
    }
  });

  // 2. Apply backend state payload (including real inventory and empty state)
  window.applyBackendStatePayload = function(data) {
    if (!data || typeof state === "undefined") return;
    if (data.feeConfig && typeof state !== "undefined") {
      state.feeConfig = data.feeConfig;
    }
    state.strategy = data.strategy || state.strategy;
    if (data.targetSellByDate !== undefined) state.targetSellByDate = data.targetSellByDate || "";
    if (data.lastPatrolReport !== undefined) state.lastPatrolReport = data.lastPatrolReport;
    state.enablePyramid = data.enablePyramid !== undefined ? data.enablePyramid : state.enablePyramid;
    state.patrolEnabled = data.patrolEnabled !== undefined ? data.patrolEnabled : state.patrolEnabled;
    state.dataSource = data.dataSource || "empty";
    state.lastSyncMessage = data.lastSyncMessage || "";
    state.steamId = data.steamId || "";
    state.ledgerOrderCount = data.ledgerOrderCount || 0;
    state.sellableTotal = data.sellableTotal || 0;
    state.cooldownTotal = data.cooldownTotal || 0;
    state.myListedTotal = data.myListedTotal || 0;
    state.sessionExpired = Boolean(data.sessionExpired);
    state.protectedContextError = data.protectedContextError || "";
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
    state.listingSync = data.listingSync || state.listingSync || {
      state: "idle",
      inProgress: false,
      rateLimited: false,
      usingCachedSnapshot: false,
      phaseText: "",
      lastError: ""
    };

    if (Array.isArray(data.manifestCatalog || data.marketCatalog)) {
      state.marketCatalog = data.marketCatalog || data.manifestCatalog;
    }
    if (Array.isArray(data.items)) {
      var prevItem = (state.items || []).find(function(x) { return x.id === state.selectedId; });
      var prevHash = prevItem ? prevItem.hashName : (state.selectedHashName || "");
      state.items = data.items;
      var matchedByHash = prevHash ? state.items.find(function(x) { return x.hashName === prevHash; }) : null;
      if (matchedByHash) {
        state.selectedId = matchedByHash.id;
        state.selectedHashName = matchedByHash.hashName;
      } else if (!state.items.some(function(x) { return x.id === state.selectedId; })) {
        state.selectedId = state.items.length ? state.items[0].id : "";
        state.selectedHashName = state.items.length ? state.items[0].hashName : "";
      }
    }
    var wasAutoLoginRunning = Boolean(state.autoLoginInProgress);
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
    if (wasAutoLoginRunning && !state.autoLoginInProgress && state.dataSource === "real" && document.getElementById("modalSettings")) {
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
    var hasCookieInput = !!(((document.getElementById("cfgSteamLoginSecure") || {}).value || "").trim() ||
      ((document.getElementById("inputSmartCookiePaste") || {}).value || "").trim());
    var hasSavedCookie = typeof state !== "undefined" && state.configSummary && state.configSummary.has_steam_cookie;
    if (!hasCookieInput && !hasSavedCookie) {
      var ms = document.getElementById("modalSettings");
      if (ms) ms.classList.remove("hidden");
      if (typeof showToast === "function") showToast("👉 请先登录 Steam 或粘贴 steamLoginSecure 再拉取库存");
      return Promise.resolve();
    }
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
    module_dir = os.path.dirname(os.path.abspath(__file__))
    bases = []
    if getattr(sys, "_MEIPASS", None):
        bases.append(sys._MEIPASS)  # type: ignore[attr-defined]
    bases.append(os.path.dirname(module_dir))
    bases.append(module_dir)
    for base_dir in bases:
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
        self.batch_coordinator.on_batch_complete = self._on_batch_sell_complete
        self.buff_client = BuffOrderSyncClient(
            ledger=self.purchase_ledger,
            steam_session_id=config.session_id,
            steam_login_secure=config.steam_login_secure,
            buff_session=config.buff_session,
            buff_device_id=config.buff_device_id,
            proxy_url=config.proxy_url,
        )
        self._valuations_lock = threading.RLock()
        self._tier2_generation: int = 0
        self._settings_revision: int = 0
        self.valuations: List[ItemValuation] = []
        self.active_market_listings: List[Any] = []
        self.my_listing_valuations: Dict[str, ItemValuation] = {}
        self.market_watch_valuations: Dict[str, ItemValuation] = {}
        self.inventory_sync = InventorySyncCoordinator(self)
        # v2.5 (Scheme B): active-listings reconciliation runs off the inventory
        # critical path, with its own visible sub-state.
        self._listing_sync_lock = threading.RLock()
        self._listing_sync_thread: Optional[threading.Thread] = None
        self.listing_sync_state: Dict[str, Any] = {
            "state": "idle",  # idle | fetching | ready | rate_limited | error
            "inProgress": False,
            "rateLimited": False,
            "usingCachedSnapshot": False,
            "phaseText": "",
            "lastError": "",
            "updatedAt": 0.0,
        }
        self._tier2_pricing_thread: Optional[threading.Thread] = None
        self.data_source: str = "empty"  # "empty" / "cache" / "real"
        self.last_sync_message: str = "尚未加载真实库存，请点击「拉取真实库存」连接你的 Steam 账号。"
        self.last_diff: Dict[str, Any] = {}
        self.last_patrol_report: Dict[str, Any] = {}
        self._wallet_fee_synced: bool = False
        self._wallet_fee_synced_cookie: str = ""

        # v1.7: mount the previous inventory snapshot before any network call,
        # so the window paints the real list in ~0.05s instead of going blank
        # for minutes.
        self.snapshot_cache = InventorySnapshotCache(
            getattr(config, "inventory_cache_file", "inventory_cache.json"),
            config.steam_id,
        )
        self._restore_snapshot_on_startup()
        self._restore_my_listings_from_ledger_on_startup()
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


    def _restore_my_listings_from_ledger_on_startup(self) -> None:
        """Restores persisted active market listings snapshot & local ledger at T+0.05s."""
        try:
            if (
                self.config.steam_id
                and self.snapshot_cache.steam_id == self.config.steam_id
                and self.snapshot_cache.active_listings
            ):
                restored: List[ActiveListing] = []
                for raw in self.snapshot_cache.active_listings:
                    try:
                        restored.append(ActiveListing.from_cache_dict(raw))
                    except Exception:
                        continue
                if restored:
                    self.active_market_listings = restored
                    self.listing_sync_state.update(
                        {
                            "state": "ready",
                            "inProgress": False,
                            "usingCachedSnapshot": True,
                            "phaseText": "已挂载上次在售挂单快照",
                            "updatedAt": float(
                                self.snapshot_cache.active_listings_updated_at or 0.0
                            ),
                        }
                    )
            self._rebuild_my_listing_valuations_from_sources(fetch_market_metrics=False)
        except Exception:
            pass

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
            sell_dates = PersistenceManager.load_sell_by_dates(
                self.config.exclusion_file
            )
            vals = self.snapshot_cache.snapshot_valuations(excl_set)
            for v in vals:
                v.group.target_sell_by_date = sell_dates.get(v.group.market_hash_name, "")
                self.engine.recompute_deadline_for_valuation(v)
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
        for strategy in ("T1", "T14", "DEADLINE"):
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
        hash_name = str(getattr(group, "market_hash_name", "") or "")
        inventory_ids = {
            str(aid)
            for aid in list(getattr(group, "asset_ids", []) or [])
        } | {
            str(aid)
            for aid in list(getattr(group, "cooldown_asset_ids", []) or [])
        }
        ledger_status: Dict[str, str] = {}
        for aid, rec in (getattr(self.listed_ledger, "listed", {}) or {}).items():
            if not isinstance(rec, dict):
                continue
            if str(rec.get("market_hash_name") or rec.get("hash_name") or "") != hash_name:
                continue
            status = str(rec.get("status") or "")
            if status in ListedAssetLedger.BLOCKED_STATUSES:
                ledger_status[str(aid)] = status
        listed_ids = {a for a, s in ledger_status.items() if s == ListedAssetLedger.STATUS_LISTED}
        on_hold_ids = {a for a, s in ledger_status.items() if s == ListedAssetLedger.STATUS_ON_HOLD}
        pending_ids = {
            a for a, s in ledger_status.items()
            if s == ListedAssetLedger.STATUS_PENDING_CONFIRMATION
        }
        unverified_ids = {
            a for a, s in ledger_status.items()
            if s == ListedAssetLedger.STATUS_UNVERIFIED
        }
        locked_ids = set(ledger_status)
        # Same asset must not be counted both as backpack stock and as listed.
        backpack_available = {
            str(aid)
            for aid in list(getattr(group, "asset_ids", []) or [])
            if str(aid) not in locked_ids
        }
        sellable = sum(len(b.asset_ids) for b in active_batches)
        return {
            "totalQuantity": int(
                max(
                    len(inventory_ids | locked_ids),
                    int(getattr(group, "quantity", 0) or 0),
                )
            ),
            "backpackQuantity": len(backpack_available),
            "marketableQuantity": len(group.asset_ids),
            "cooldownQuantity": int(getattr(group, "cooldown_quantity", 0) or 0),
            "listedQuantity": len(listed_ids),
            "onHoldQuantity": len(on_hold_ids),
            "pendingQuantity": len(pending_ids),
            "unverifiedQuantity": len(unverified_ids),
            "sellableQuantity": sellable,
        }

    def _on_batch_sell_complete(self, snapshot: Dict[str, Any]) -> None:
        """Refresh ledger-derived valuations immediately, inventory after 4s."""
        try:
            accepted = int((snapshot or {}).get("summary", {}).get("accepted", 0) or 0)
        except (TypeError, ValueError):
            accepted = 0
        if accepted <= 0:
            return
        if not (self.config.steam_login_secure and self.config.session_id):
            return
        try:
            self._rebuild_my_listing_valuations_from_sources(
                fetch_market_metrics=False
            )
        except Exception:
            pass

        def _delayed_inventory_refresh() -> None:
            try:
                if self.inventory_sync.is_running():
                    return
                self.inventory_sync.start(
                    async_mode=True, sync_buff=False, incremental=True
                )
            except Exception:
                pass

        timer = threading.Timer(4.0, _delayed_inventory_refresh)
        timer.daemon = True
        timer.start()

    def _current_inventory_asset_ids(self) -> set:
        """Best-known backpack asset ids for ledger reconciliation."""
        ids: set = set()
        with self._valuations_lock:
            vals = list(self.valuations)
        for v in vals:
            g = getattr(v, "group", None)
            if g is None:
                continue
            ids.update(str(a) for a in list(getattr(g, "asset_ids", []) or []))
            ids.update(
                str(a) for a in list(getattr(g, "cooldown_asset_ids", []) or [])
            )
        if not ids:
            ids.update(
                str(a)
                for a in list(getattr(self.snapshot_cache, "asset_index", {}) or {})
            )
        return ids

    def _reset_auth_and_channel_state(self) -> None:
        self._wallet_fee_synced = False
        self._wallet_fee_synced_cookie = ""
        self.client.last_session_auth_failed = False
        self.client._usd_to_cny_rate = 0.0
        self.client.reset_market_channel_state()
        self.client.reset_history_channel_state()

    def _ensure_wallet_fee_synced(self) -> None:
        cur_cookie = str(self.config.steam_login_secure or "")
        if not cur_cookie:
            return
        if self._wallet_fee_synced and self._wallet_fee_synced_cookie == cur_cookie:
            return
        try:
            if self.client.fetch_wallet_fee_info():
                self._wallet_fee_synced = True
                self._wallet_fee_synced_cookie = cur_cookie
        except Exception:
            pass

    def start_batch_sell(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.touch_heartbeat()
        self._ensure_wallet_fee_synced()
        strategy = str(payload.get("strategy") or self.config.strategy).upper()
        if strategy not in ("T1", "T14", "DEADLINE"):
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


    def run_deadline_and_pump_patrol(
        self, relist_after_cancel: bool = True, now: Optional[dt.datetime] = None
    ) -> Dict[str, Any]:
        """Proactively inspect active Steam listings, cancel listings that risk
        missing the user's target sell-by deadline (or flash-pumped / stale items),
        and automatically re-list deadline-cancelled items at the updated fast-exit price!"""
        self.touch_heartbeat()
        now_dt = now or dt.datetime.now()
        val_by_hash: Dict[str, ItemValuation] = {
            v.group.market_hash_name: v for v in self.valuations
        }
        if not self.config.steam_login_secure or not self.config.session_id:
            report = {
                "ok": False,
                "inspected": 0,
                "cancelled": 0,
                "repriced": 0,
                "message": "请先在「账号连接向导」完成 Steam 登录并配置 Cookie 后再执行临期巡检",
                "actions": [],
            }
            self.last_patrol_report = copy.deepcopy(report)
            return report
        try:
            active_listings = self.client.fetch_my_active_listings()
        except Exception as e:
            report = {
                "ok": False,
                "inspected": 0,
                "cancelled": 0,
                "repriced": 0,
                "message": f"读取在售挂单失败: {e}",
                "actions": [],
            }
            self.last_patrol_report = copy.deepcopy(report)
            return report

        actions: List[Dict[str, Any]] = []
        cancelled_cnt = 0
        repriced_cnt = 0
        urgent_h = float(getattr(self.config, "deadline_urgent_hours", 36.0) or 36.0)

        for listing in active_listings:
            val = val_by_hash.get(listing.market_hash_name)
            is_pump = bool(val and val.halted_by_circuit_breaker)
            ask1 = float(val.metrics.ask1_cny if val else 0.0)
            d_vol = float(val.metrics.daily_volume_7d if val else 0.0)
            raw_dl = (
                (val.deadline_date if val else "")
                or getattr(self.config, "target_sell_by_date", "")
                or ""
            )
            dl_dt = self.engine.parse_deadline_datetime(raw_dl) if raw_dl else None

            should_cancel, reason = patrol_decision(
                listed_at=listing.listed_at,
                is_pump=is_pump,
                relist_after_days=7.0,
                now=now_dt,
                deadline_dt=dl_dt,
                listed_buyer_cny=listing.buyer_pays_cny,
                current_ask1_cny=ask1,
                daily_volume_7d=d_vol,
                urgent_hours=urgent_h,
            )
            if not should_cancel:
                continue

            ok_c, msg_c = self.client.cancel_market_listing(listing.listing_id)
            action_row: Dict[str, Any] = {
                "listingId": listing.listing_id,
                "assetId": listing.asset_id,
                "hashName": listing.market_hash_name,
                "oldBuyerCny": listing.buyer_pays_cny,
                "cancelled": ok_c,
                "reason": reason,
                "repriced": False,
                "newBuyerCny": 0.0,
                "newSellerCents": 0,
                "message": msg_c,
            }
            if ok_c:
                cancelled_cnt += 1
                if listing.asset_id:
                    self.listed_ledger.mark_cancelled(
                        listing.asset_id, listing.market_hash_name, reason
                    )
                if relist_after_cancel and not is_pump and listing.asset_id and val is not None:
                    self.engine.recompute_deadline_for_valuation(val, now=now_dt)
                    undercut = max(0.03, round((ask1 or listing.buyer_pays_cny) - 0.01, 2))
                    cand_buyer = (
                        min(val.deadline_buyer_cny, undercut)
                        if val.deadline_buyer_cny > 0
                        else undercut
                    )
                    s_cents, _s_yuan, b_yuan = SteamFeeCalculator.buyer_yuan_to_seller(cand_buyer)
                    item_app_id = int(
                        getattr(listing, "app_id", 0)
                        or (val.group.app_id if val else self.config.app_id)
                        or 730
                    )
                    sell_res = self.client.sell_item_structured(
                        asset_id=listing.asset_id,
                        seller_cents=s_cents,
                        market_hash_name=listing.market_hash_name,
                        buyer_cny=b_yuan,
                        **self._app_id_kwargs(item_app_id),
                    )
                    action_row["newBuyerCny"] = b_yuan
                    action_row["newSellerCents"] = s_cents
                    if sell_res.success:
                        repriced_cnt += 1
                        action_row["repriced"] = True
                        action_row["message"] = (
                            f"已主动撤单并改挂 ¥{b_yuan:.2f} ({sell_res.message})"
                        )
                        if sell_res.requires_confirmation:
                            self.listed_ledger.mark_pending(
                                listing.asset_id,
                                listing.market_hash_name,
                                s_cents,
                                b_yuan,
                                sell_res.message,
                            )
                        else:
                            self.listed_ledger.mark_listed(
                                listing.asset_id,
                                listing.market_hash_name,
                                s_cents,
                                b_yuan,
                                sell_res.message,
                            )
                    else:
                        action_row["message"] = f"已撤单，重挂失败: {sell_res.message}"
            actions.append(action_row)

        summary_msg = (
            f"巡检完成：共检查 {len(active_listings)} 笔在售挂单，"
            f"主动撤下 {cancelled_cnt} 笔，自动改价重挂 {repriced_cnt} 笔"
        )
        report = {
            "ok": True,
            "inspected": len(active_listings),
            "cancelled": cancelled_cnt,
            "repriced": repriced_cnt,
            "message": summary_msg,
            "actions": actions,
        }
        self.last_patrol_report = copy.deepcopy(report)
        return report

    def reconcile_listed_assets(self) -> Dict[str, int]:
        """Best-effort reconciliation; delegates to the v2.7 safe sync path."""
        try:
            self.sync_my_active_listings(
                fetch_market_metrics=False,
                fast_mode=True,
                force_probe=True,
            )
        except Exception:
            pass
        return self.listed_ledger.get_status_counts()

    def _app_id_kwargs(self, app_id: Optional[int]) -> Dict[str, Any]:
        if app_id:
            aid = int(app_id)
            if aid != int(getattr(self.config, "app_id", 730) or 730):
                return {"app_id": aid}
        return {}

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
            return prefix + (
                f"冷却时间已到但 Steam 尚未解冻，以背包实际可售为准（{until}）"
            )
        if days < 1:
            return prefix + f"冷却中 · 约 {max(1, int(round(days * 24)))} 小时后可售"
        return prefix + f"冷却中 · 约 {days:.1f} 天后可售（{until}）"


    def _serialize_order_tiers(self, m: MarketMetrics) -> List[Dict[str, Any]]:
        """Serializes top 6 live Steam market sell order tiers (卖一 ~ 卖六)."""
        tiers_out: List[Dict[str, Any]] = []
        raw_tiers = list(getattr(m, "tiers", []) or [])[:6]
        prev_cum = 0
        for idx, t in enumerate(raw_tiers):
            buyer_cny = round(float(getattr(t, "price_cny", 0.0) or 0.0), 2)
            if buyer_cny <= 0:
                continue
            cum_vol = max(prev_cum, int(getattr(t, "cumulative_volume", 0) or 0))
            tier_vol = max(1, cum_vol - prev_cum) if cum_vol > prev_cum else max(1, cum_vol)
            prev_cum = cum_vol
            _, seller_net, _ = SteamFeeCalculator.buyer_yuan_to_seller(buyer_cny)
            tiers_out.append(
                {
                    "rank": idx + 1,
                    "label": f"卖{['一','二','三','四','五','六'][idx]}",
                    "priceCny": buyer_cny,
                    "sellerNetCny": round(seller_net, 2),
                    "tierVolume": tier_vol,
                    "cumulativeVolume": cum_vol,
                }
            )
        if not tiers_out and float(getattr(m, "ask1_cny", 0.0) or 0.0) > 0:
            ask1 = round(float(m.ask1_cny), 2)
            _, seller_net, _ = SteamFeeCalculator.buyer_yuan_to_seller(ask1)
            tiers_out.append(
                {
                    "rank": 1,
                    "label": "卖一",
                    "priceCny": ask1,
                    "sellerNetCny": round(seller_net, 2),
                    "tierVolume": 1,
                    "cumulativeVolume": 1,
                }
            )
        return tiers_out

    def _collect_my_listings_by_hash(self) -> Dict[str, List[Dict[str, Any]]]:
        """Combines live `/market/mylistings` (`self.active_market_listings`) and
        local `self.listed_ledger.listed` (`listed_assets.json`), deduplicating by
        `listing_id` and `asset_id` so every item the user listed on the market has
        its exact listed price (`buyerCny`), after-tax net (`sellerNetCny`), and status.
        """
        by_hash: Dict[str, List[Dict[str, Any]]] = {}
        seen_asset_ids: set = set()
        seen_listing_ids: set = set()

        for act in list(getattr(self, "active_market_listings", []) or []):
            h = str(getattr(act, "market_hash_name", "") or "").strip()
            if not h:
                continue
            lid = str(getattr(act, "listing_id", "") or "").strip()
            aid = str(getattr(act, "asset_id", "") or "").strip()
            buyer_cny = round(float(getattr(act, "buyer_pays_cny", 0.0) or 0.0), 2)
            if buyer_cny <= 0:
                continue
            if lid and lid in seen_listing_ids:
                continue
            if lid:
                seen_listing_ids.add(lid)
            if aid:
                seen_asset_ids.add(aid)
            seller_cny = float(getattr(act, "seller_receives_cny", 0.0) or 0.0)
            if seller_cny <= 0:
                _, seller_cny, _ = SteamFeeCalculator.buyer_yuan_to_seller(buyer_cny)
            by_hash.setdefault(h, []).append(
                {
                    "listingId": lid,
                    "assetId": aid,
                    "appId": int(getattr(act, "app_id", 730) or 730),
                    "hashName": h,
                    "cnName": str(getattr(act, "market_name_cn", "") or h),
                    "buyerCny": buyer_cny,
                    "sellerNetCny": round(seller_cny, 2),
                    "status": str(getattr(act, "status", "listed") or "listed"),
                    "marketLowCny": round(float(getattr(act, "market_low_cny", 0.0) or 0.0), 2),
                }
            )

        raw_map = getattr(self.listed_ledger, "listed", {}) or {}
        for aid_key, rec in raw_map.items():
            if not isinstance(rec, dict):
                continue
            aid = str(aid_key or "").strip()
            if aid and aid in seen_asset_ids:
                continue
            r_status = str(rec.get("status") or "")
            if r_status not in (
                ListedAssetLedger.STATUS_LISTED,
                ListedAssetLedger.STATUS_PENDING_CONFIRMATION,
                ListedAssetLedger.STATUS_ON_HOLD,
                ListedAssetLedger.STATUS_UNVERIFIED,
            ):
                continue
            if r_status == "pending_confirmation" and not self.listed_ledger.is_blocked(aid):
                continue
            h = str(rec.get("hash_name") or rec.get("market_hash_name") or "").strip()
            buyer_cny = round(float(rec.get("buyer_cny") or 0.0), 2)
            if not h or buyer_cny <= 0:
                continue
            seller_cents = int(rec.get("seller_cents") or 0)
            if seller_cents > 0:
                seller_cny = round(seller_cents / 100.0, 2)
            else:
                _, seller_cny, _ = SteamFeeCalculator.buyer_yuan_to_seller(buyer_cny)
            by_hash.setdefault(h, []).append(
                {
                    "listingId": str(rec.get("listing_id") or ""),
                    "assetId": aid,
                    "hashName": h,
                    "cnName": h,
                    "buyerCny": buyer_cny,
                    "sellerNetCny": seller_cny,
                    "status": r_status,
                }
            )
        return by_hash

    def _build_my_listing_summary(
        self,
        hash_name: str,
        current_ask1_cny: float,
        t1_buyer_cny: float,
        vwap_7d_cny: float = 0.0,
        by_hash_cache: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    ) -> Dict[str, Any]:
        """Builds detailed breakdown of the user's own active market listings for `hash_name`."""
        by_hash = by_hash_cache if by_hash_cache is not None else self._collect_my_listings_by_hash()
        entries = by_hash.get(hash_name) or []
        if not entries:
            return {
                "myListedCount": 0,
                "myActiveListedCount": 0,
                "myOnHoldCount": 0,
                "myPendingCount": 0,
                "myUnverifiedCount": 0,
                "myListedPrices": [],
                "myAvgListedBuyerCny": 0.0,
                "myAvgListedSellerCny": 0.0,
                "myAvgActiveListedBuyerCny": 0.0,
                "myOverpricedCount": 0,
                "myListingTiers": [],
            }

        prices = [float(e["buyerCny"]) for e in entries if float(e["buyerCny"]) > 0]
        nets = [float(e["sellerNetCny"]) for e in entries if float(e["sellerNetCny"]) > 0]
        unique_sorted = sorted({round(p, 2) for p in prices})
        avg_buyer = round(sum(prices) / len(prices), 2) if prices else 0.0
        avg_seller = round(sum(nets) / len(nets), 2) if nets else 0.0
        status_counts = {
            ListedAssetLedger.STATUS_LISTED: 0,
            ListedAssetLedger.STATUS_ON_HOLD: 0,
            ListedAssetLedger.STATUS_PENDING_CONFIRMATION: 0,
            ListedAssetLedger.STATUS_UNVERIFIED: 0,
        }
        for e in entries:
            st = str(e.get("status") or "listed")
            if st in status_counts:
                status_counts[st] += 1
        active_prices = [
            float(e["buyerCny"])
            for e in entries
            if str(e.get("status") or "") == ListedAssetLedger.STATUS_LISTED
            and float(e["buyerCny"]) > 0
        ]
        avg_active_buyer = (
            round(sum(active_prices) / len(active_prices), 2)
            if active_prices
            else 0.0
        )

        # Group by (buyerCny, status)
        tier_groups: Dict[Tuple[float, str], Dict[str, Any]] = {}
        for e in entries:
            b_cny = round(float(e["buyerCny"]), 2)
            st = str(e.get("status") or "listed")
            key = (b_cny, st)
            if key not in tier_groups:
                tier_groups[key] = {
                    "buyerCny": b_cny,
                    "sellerNetCny": round(float(e["sellerNetCny"]), 2),
                    "count": 0,
                    "status": st,
                    "listingIds": [],
                    "assetIds": [],
                }
            tier_groups[key]["count"] += 1
            if e.get("listingId"):
                tier_groups[key]["listingIds"].append(str(e["listingId"]))
            if e.get("assetId"):
                tier_groups[key]["assetIds"].append(str(e["assetId"]))

        tiers_out: List[Dict[str, Any]] = []
        overpriced_cnt = 0
        ask1 = float(current_ask1_cny or 0.0)
        t1 = float(t1_buyer_cny or ask1 or 0.0)
        vwap = float(vwap_7d_cny or ask1 or 0.0)
        anchor = max(t1, ask1)
        premium_cap = round(anchor * 1.05, 2)
        high_gap = max(0.05, round(ask1 * 0.05, 2))
        for (b_cny, st), tg in sorted(tier_groups.items(), key=lambda x: x[0][0]):
            diff_ask = round(b_cny - ask1, 2) if ask1 > 0 else 0.0
            diff_ask_pct = round((diff_ask / ask1) * 100.0, 1) if ask1 > 0 else 0.0
            diff_t1 = round(b_cny - t1, 2) if t1 > 0 else 0.0
            diff_vwap = round(b_cny - vwap, 2) if vwap > 0 else 0.0
            is_overpriced = False
            if st == ListedAssetLedger.STATUS_PENDING_CONFIRMATION:
                diag = (
                    "📱 待手机 Steam App 确认，确认前不会出现在在售列表；"
                    "请先确认或点击「刷新挂单」核对"
                )
                level = "pending"
            elif st == ListedAssetLedger.STATUS_UNVERIFIED:
                diag = (
                    "⚠️ 待核对：上次状态中断，既未见在售也未回背包；"
                    "刷新挂单接口后再定性，暂不重复上架"
                )
                level = "unverified"
            elif ask1 <= 0:
                diag = "等待读取当前市场卖一价"
                level = "neutral"
            elif b_cny <= round(ask1 + 0.02, 2):
                if diff_ask >= -0.02:
                    diag = f"✅ 贴近当前市场卖一(¥{ask1:.2f})，处于前排极易成交"
                    level = "optimal"
                else:
                    diag = f"🔥 低于当前市场卖一(¥{ask1:.2f}) ¥{abs(diff_ask):.2f}，将优先秒出"
                    level = "low"
            elif b_cny <= premium_cap:
                diag = (
                    f"📈 策略溢价：比当前卖一(¥{ask1:.2f})高 +¥{diff_ask:.2f} "
                    f"(+{diff_ask_pct:.1f}%)，仍在 T+1/卖一锚点 ¥{anchor:.2f} 的 5% 阶梯内，"
                    "等晚间波峰消化，不算定价过高"
                )
                level = "strategy_premium"
            elif diff_ask > high_gap:
                is_overpriced = True
                overpriced_cnt += int(tg["count"])
                diag = (
                    f"⚠️ 定价偏高（明显高于卖一）：比当前卖一(¥{ask1:.2f})高 +¥{diff_ask:.2f} "
                    f"(+{diff_ask_pct:.1f}%)，也超过策略锚点 ¥{anchor:.2f} 的 5%；"
                    "市场可能已回落，想快出可一键改挂卖一"
                )
                level = "high"
            else:
                diag = (
                    f"📈 策略阶梯价：比当前卖一高 +¥{diff_ask:.2f}，"
                    f"仍在锚点 ¥{anchor:.2f} 附近，等待波峰消化"
                )
                level = "strategy_premium"
            tiers_out.append(
                {
                    **tg,
                    "diffVsAsk1Cny": diff_ask,
                    "diffVsAsk1Pct": diff_ask_pct,
                    "diffVsT1Cny": diff_t1,
                    "diffVsVwap7dCny": diff_vwap,
                    "isOverpriced": is_overpriced,
                    "diagnosisLevel": level,
                    "diagnosisText": diag,
                }
            )

        return {
            "myListedCount": len(entries),
            "myActiveListedCount": status_counts[ListedAssetLedger.STATUS_LISTED],
            "myOnHoldCount": status_counts[ListedAssetLedger.STATUS_ON_HOLD],
            "myPendingCount": status_counts[ListedAssetLedger.STATUS_PENDING_CONFIRMATION],
            "myUnverifiedCount": status_counts[ListedAssetLedger.STATUS_UNVERIFIED],
            "myListedPrices": unique_sorted,
            "myAvgListedBuyerCny": avg_buyer,
            "myAvgListedSellerCny": avg_seller,
            "myAvgActiveListedBuyerCny": avg_active_buyer,
            "myOverpricedCount": overpriced_cnt,
            "myListingTiers": tiers_out,
        }

    def _get_my_listed_prices(self, hash_name: str) -> Tuple[List[float], float]:
        """Backward-compatible wrapper returning (unique_sorted_prices, avg_buyer_cny)."""
        summary = self._build_my_listing_summary(hash_name, 0.0, 0.0)
        return summary["myListedPrices"], summary["myAvgListedBuyerCny"]

    def _rebuild_my_listing_valuations_from_sources(
        self, fetch_market_metrics: bool = False
    ) -> None:
        """Ensures every item the user has listed on the market (even if 0 remain
        in their backpack!) has an `ItemValuation` so it appears in the list & chart.
        """
        by_hash = self._collect_my_listings_by_hash()
        inv_hashes = {v.group.market_hash_name for v in self.valuations}
        excl_set, _incl, saved_costs = PersistenceManager.load_tri_state_prefs(
            self.config.exclusion_file
        )
        saved_deadlines = PersistenceManager.load_sell_by_dates(
            self.config.exclusion_file
        )
        cat_by_hash = {str(e["hashName"]): dict(e) for e in HOT_MARKET_CATALOG}

        new_my_vals: Dict[str, ItemValuation] = {}
        for h, entries in by_hash.items():
            if h in inv_hashes:
                continue
            existing = self.my_listing_valuations.get(h)
            if existing is not None and not fetch_market_metrics:
                new_my_vals[h] = existing
                continue

            cn_name = next(
                (str(e.get("cnName")) for e in entries if e.get("cnName") and e.get("cnName") != h),
                cat_by_hash.get(h, {}).get("cnName") or h,
            )
            cat_meta = cat_by_hash.get(h, {})
            avg_listed_buyer = round(
                sum(float(e["buyerCny"]) for e in entries) / max(1, len(entries)), 2
            )

            # Check snapshot cache first
            cached_entry = self.snapshot_cache.valuations.get(h)
            item_app_id = next(
                (int(e.get("appId") or 0) for e in entries if e.get("appId")),
                0,
            ) or int((cached_entry or {}).get("app_id") or self.config.app_id or 730)
            grp = InventoryGroup(
                market_hash_name=h,
                market_name_cn=str(cn_name),
                app_id=item_app_id,
                context_id=self.config.context_id,
                is_commodity=bool(cat_meta.get("isCommodity", True)),
                item_type=str(cat_meta.get("itemType") or "市场在售饰品"),
                asset_ids=[],
                cooldown_asset_ids=[],
                excluded_self_use=(h in excl_set),
                unit_buy_cost_cny=float(saved_costs.get(h) or 0.0),
                target_sell_by_date=saved_deadlines.get(h, ""),
            )
            ledger_cost, src_note = self.purchase_ledger.compute_weighted_unit_cost(
                market_hash_name=h,
                market_name_cn=grp.market_name_cn,
                inventory_qty=max(1, len(entries)),
                fallback_cost=grp.unit_buy_cost_cny,
            )
            if ledger_cost > 0:
                grp.unit_buy_cost_cny = ledger_cost

            if cached_entry and not fetch_market_metrics:
                try:
                    val = ItemValuation.from_cache_dict(cached_entry, grp)
                    self.engine.recompute_deadline_for_valuation(val)
                    new_my_vals[h] = val
                    continue
                except Exception:
                    pass

            tiers: List[OrderTier] = []
            bid1 = 0.0
            ask1 = 0.0
            if fetch_market_metrics:
                try:
                    tiers, bid1 = self.client.fetch_orderbook(
                        h, fast_mode=True, **self._app_id_kwargs(item_app_id)
                    )
                    if tiers:
                        ask1 = tiers[0].price_cny
                except Exception:
                    tiers, bid1 = [], 0.0
                if ask1 <= 0:
                    try:
                        ask1 = float(
                            self.client.fetch_price_overview(
                                h, fast_mode=True, **self._app_id_kwargs(item_app_id)
                            )
                            or 0.0
                        )
                    except Exception:
                        ask1 = 0.0
            if ask1 <= 0:
                if cached_entry and isinstance(cached_entry.get("metrics"), dict):
                    ask1 = float(cached_entry["metrics"].get("ask1_cny") or 0.0)
                    bid1 = float(cached_entry["metrics"].get("bid1_cny") or 0.0)
                if ask1 <= 0:
                    entry_mkt_low = next(
                        (
                            float(e.get("marketLowCny") or 0.0)
                            for e in entries
                            if float(e.get("marketLowCny") or 0.0) > 0
                        ),
                        0.0,
                    )
                    ask1 = float(
                        entry_mkt_low
                        or cat_meta.get("defaultAskCny")
                        or avg_listed_buyer
                        or 5.0
                    )
            if bid1 <= 0:
                bid1 = round(ask1 * 0.94, 2)
            if not tiers:
                tiers = [
                    OrderTier(price_cny=round(ask1, 2), tier_volume=20, cumulative_volume=20),
                    OrderTier(price_cny=round(ask1 + 0.05, 2), tier_volume=35, cumulative_volume=55),
                    OrderTier(price_cny=round(ask1 + 0.12, 2), tier_volume=60, cumulative_volume=115),
                ]
            if fetch_market_metrics:
                hist, hist_fetched_at, hist_fresh = self._resolve_history(h, item_app_id)
            else:
                hist = self._cached_history(h)
                hist_fetched_at = self.snapshot_cache.history_fetched_at(h)
                hist_fresh = False
            if not hist or len(hist) < 2:
                hist = self._synthesize_fallback_history(ask1)
                hist_fresh = False

            if grp.unit_buy_cost_cny <= 0:
                grp.unit_buy_cost_cny = float(cat_meta.get("suggestedBuffCost") or round(ask1 * 0.68, 2))
                cost_source = f"按均价估算 ¥{grp.unit_buy_cost_cny:.2f}"
                cost_is_est = True
            else:
                cost_source = self._cost_source_label(src_note, True)
                cost_is_est = False

            ext_min = (
                self.client.fetch_external_cash_price(
                    h, **self._app_id_kwargs(item_app_id)
                )
                if fetch_market_metrics
                else None
            )
            val = self.engine.evaluate_item(
                group=grp,
                tiers=tiers,
                bid1=bid1,
                history=hist,
                ext_cash=ext_min,
            )
            val.cost_source = cost_source
            val.cost_is_estimated = cost_is_est
            val.effective_cost_cny = grp.unit_buy_cost_cny
            val.history_fetched_at = hist_fetched_at
            self._remember_fresh_history(h, hist, hist_fresh)
            new_my_vals[h] = val

        self.my_listing_valuations = new_my_vals

    @classmethod
    def join_background_workers(cls, timeout: float = 5.0) -> None:
        """Join v2.5 background workers (Shutdown / unit-test hygiene)."""
        deadline = time.time() + float(timeout)
        with _BACKGROUND_WORKERS_LOCK:
            workers = list(_BACKGROUND_WORKERS)
        for t in workers:
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            if t.is_alive():
                t.join(remaining)

    def _set_listing_sync_state(self, **updates: Any) -> None:
        with self._listing_sync_lock:
            self.listing_sync_state.update(updates)

    def _start_background_listing_sync(
        self, fetch_market_metrics: bool = False, force_probe: bool = False
    ) -> None:
        """Scheme B: reconcile active market listings off the inventory path."""
        if not self.config.steam_login_secure or not self.config.session_id:
            return
        if not force_probe and hasattr(self.client, "_listings_channel_open"):
            if not self.client._listings_channel_open(force_probe=False):
                rem = self.client.listings_breaker_remaining_sec()
                by_hash = self._collect_my_listings_by_hash()
                cached_items = len(by_hash)
                cached_units = sum(len(v) for v in by_hash.values())
                cached_note = (
                    f"，当前展示本地缓存 {cached_items} 款（{cached_units} 件）挂单"
                    if cached_units > 0
                    else ""
                )
                self._set_listing_sync_state(
                    state="rate_limited",
                    inProgress=False,
                    rateLimited=True,
                    usingCachedSnapshot=bool(cached_units > 0),
                    phaseText=(
                        "⚠️ Steam 挂单接口临时限流"
                        f"（{rem}s 后自动恢复）{cached_note}"
                    ),
                    updatedAt=time.time(),
                )
                return
        with self._listing_sync_lock:
            if (
                self._listing_sync_thread is not None
                and self._listing_sync_thread.is_alive()
            ):
                return

            def _worker() -> None:
                try:
                    self.sync_my_active_listings(
                        fetch_market_metrics=fetch_market_metrics,
                        fast_mode=True,
                        force_probe=force_probe,
                    )
                except Exception:
                    pass

            self._listing_sync_thread = threading.Thread(
                target=_worker,
                daemon=True,
                name="SteamAutoFlipListingSync",
            )
            with _BACKGROUND_WORKERS_LOCK:
                _BACKGROUND_WORKERS.append(self._listing_sync_thread)
            self._listing_sync_thread.start()

    def _apply_current_settings_to_valuation(self, v: ItemValuation) -> None:
        """Recompute deadline and reservation floor guard for `v` against current config."""
        self.engine.recompute_deadline_for_valuation(v)
        res_cny = (
            self.config.min_acceptable_price_cny
            if self.config.min_acceptable_price_cny is not None
            else self.config.min_price_cny
        )
        ask1 = float(getattr(v.metrics, "ask1_cny", 0.0) or 0.0)
        strat = str(self.config.strategy or "T1").strip().upper()
        dl_price = float(getattr(v, "deadline_buyer_cny", 0.0) or 0.0)
        if ask1 <= 0:
            v.below_reservation_price = True
            v.reservation_reason = "缺少实时盘口卖一价，已跳过上架"
        elif res_cny is not None and res_cny > 0 and (
            ask1 < res_cny
            or (v.t1_buyer_cny > 0 and v.t1_buyer_cny < res_cny)
            or (strat == "DEADLINE" and dl_price > 0 and dl_price < res_cny)
        ):
            v.below_reservation_price = True
            ref_p = dl_price if (strat == "DEADLINE" and dl_price > 0) else v.t1_buyer_cny
            v.reservation_reason = (
                f"市场可成交价 ¥{ref_p:.2f} 低于设定底价 ¥{res_cny:.2f}，已跳过上架"
            )
        else:
            v.below_reservation_price = False
            v.reservation_reason = ""

    def _start_background_tier2_pricing(self, target_hashes: List[str]) -> None:
        """Asynchronously price deferred 7-day cooldown / self-use items after READY."""
        if not target_hashes:
            return
        with self._valuations_lock:
            self._tier2_generation += 1
            my_gen = self._tier2_generation
            start_rev = self._settings_revision

        def _worker() -> None:
            for h in target_hashes:
                with self._valuations_lock:
                    if my_gen != self._tier2_generation:
                        return
                    existing = next(
                        (v for v in self.valuations if v.group.market_hash_name == h),
                        None,
                    )
                    if existing is None:
                        continue
                    g_snapshot = copy.deepcopy(existing.group)
                hist, hist_fetched_at, _hist_fresh = self._resolve_history(
                    h,
                    g_snapshot.app_id,
                    skip_history=bool(
                        g_snapshot.excluded_self_use
                        and getattr(self.config, "skip_history_for_excluded_items", True)
                    ),
                )
                new_val: Optional[ItemValuation] = None
                try:
                    tiers, bid1 = self.client.fetch_orderbook(
                        h, fast_mode=True, **self._app_id_kwargs(g_snapshot.app_id)
                    )
                    ext = self.client.fetch_external_cash_price(
                        h, **self._app_id_kwargs(g_snapshot.app_id)
                    )
                    new_val = self.engine.evaluate_item(g_snapshot, tiers, bid1, hist, ext)
                except Exception:
                    try:
                        ask1 = self.client.fetch_price_overview(
                            h, fast_mode=True, **self._app_id_kwargs(g_snapshot.app_id)
                        )
                        new_val = self.engine.evaluate_item(
                            g_snapshot,
                            [OrderTier(price_cny=ask1, tier_volume=1, cumulative_volume=1)],
                            0.0,
                            hist,
                            None,
                        )
                    except Exception:
                        new_val = None
                if new_val is None:
                    continue
                new_val.history_fetched_at = hist_fetched_at
                with self._valuations_lock:
                    if my_gen != self._tier2_generation:
                        return
                    cur_idx = next(
                        (
                            i
                            for i, v in enumerate(self.valuations)
                            if v.group.market_hash_name == h
                        ),
                        None,
                    )
                    if cur_idx is None:
                        continue
                    live_cur = self.valuations[cur_idx]
                    if new_val.history_fetched_at <= 0:
                        new_val.history_fetched_at = float(
                            getattr(live_cur, "history_fetched_at", 0.0) or 0.0
                        )
                    # Preserve any user edits made while background pricing ran
                    new_val.group.excluded_self_use = live_cur.group.excluded_self_use
                    if not live_cur.cost_is_estimated:
                        new_val.group.unit_buy_cost_cny = live_cur.group.unit_buy_cost_cny
                        new_val.effective_cost_cny = live_cur.group.unit_buy_cost_cny
                        new_val.cost_is_estimated = False
                    if live_cur.cost_source:
                        new_val.cost_source = live_cur.cost_source
                    if live_cur.override_buyer_cny and live_cur.override_buyer_cny > 0:
                        new_val.override_buyer_cny = live_cur.override_buyer_cny
                    if live_cur.group.target_sell_by_date != new_val.group.target_sell_by_date:
                        new_val.group.target_sell_by_date = live_cur.group.target_sell_by_date
                        self.engine.recompute_deadline_for_valuation(new_val)
                    if self._settings_revision != start_rev:
                        self._apply_current_settings_to_valuation(new_val)
                    self.valuations[cur_idx] = new_val
                    try:
                        self.snapshot_cache.steam_id = self.config.steam_id
                        self.snapshot_cache.upsert_valuation(new_val)
                    except Exception:
                        pass

        self._tier2_pricing_thread = threading.Thread(
            target=_worker, daemon=True, name="SteamAutoFlipTier2Pricing"
        )
        with _BACKGROUND_WORKERS_LOCK:
            _BACKGROUND_WORKERS[:] = [w for w in _BACKGROUND_WORKERS if w.is_alive()]
            _BACKGROUND_WORKERS.append(self._tier2_pricing_thread)
        self._tier2_pricing_thread.start()

    def sync_my_active_listings(
        self,
        fetch_market_metrics: bool = True,
        fast_mode: bool = True,
        force_probe: bool = False,
    ) -> Dict[str, Any]:
        """Fetches the user's current active market listings from Steam
        `/market/actions?q=QueryMyListings`, reconciles `listed_assets.json` with
        exact listed prices, persists `active_listings_snapshot` (Scheme C), and
        gracefully degrades to cached listings when Steam returns 429 (Scheme A).
        """
        self.touch_heartbeat()
        live_error = ""
        live_fetched = False
        rate_limited = False
        partial_protected = False
        fetch_complete = False
        local_open_cnt = sum(
            1
            for rec in (getattr(self.listed_ledger, "listed", {}) or {}).values()
            if isinstance(rec, dict)
            and str(rec.get("status") or "") in ListedAssetLedger.BLOCKED_STATUSES
        )

        has_pending_in_ledger = any(
            isinstance(rec, dict)
            and str(rec.get("status") or "") == "pending_confirmation"
            for rec in (getattr(self.listed_ledger, "listed", {}) or {}).values()
        )
        include_secondary = bool(
            force_probe or fetch_market_metrics or has_pending_in_ledger
        )

        self._set_listing_sync_state(
            state="fetching",
            inProgress=True,
            phaseText="正在后台核对 Steam 在售挂单...",
            lastError="",
        )

        if self.config.steam_login_secure and self.config.session_id:
            if is_steam_cookie_expired(self.config.steam_login_secure):
                self.ensure_fresh_steam_session()
            try:
                try:
                    live_listings = self.client.fetch_my_active_listings(
                        fast_mode=fast_mode,
                        force_probe=force_probe,
                        include_secondary_categories=include_secondary,
                    )
                except TypeError:
                    # Backward compatibility with test doubles taking 0 args.
                    live_listings = self.client.fetch_my_active_listings()
                live_fetched = True
                self.client.last_session_auth_failed = False
            except Exception as exc:
                err_txt = str(exc)
                lower_err = err_txt.lower()
                if (
                    "429" in lower_err
                    or "限流" in lower_err
                    or "冷却保护" in lower_err
                    or getattr(self.client, "last_listings_rate_limited", False)
                ):
                    rate_limited = True
                    live_listings = []
                    live_error = err_txt
                elif any(tok in lower_err for tok in ("401", "403", "过期", "login")):
                    if parse_steam_jwt_expiry(self.config.steam_login_secure) is not None:
                        self.client.last_session_auth_failed = True
                    if self.try_sync_cookies_from_cdp(allow_refresh=True):
                        try:
                            try:
                                live_listings = self.client.fetch_my_active_listings(
                                    fast_mode=fast_mode,
                                    force_probe=force_probe,
                                    include_secondary_categories=include_secondary,
                                )
                            except TypeError:
                                live_listings = self.client.fetch_my_active_listings()
                            live_fetched = True
                            self.client.last_session_auth_failed = False
                        except Exception as retry_exc:
                            live_listings = []
                            live_error = str(retry_exc)
                    else:
                        live_listings = []
                        live_error = err_txt
                else:
                    live_listings = []
                    live_error = err_txt

            if live_fetched:
                fetch_complete = bool(
                    getattr(self.client, "last_listings_fetch_complete", True)
                ) and not rate_limited and not live_error

                if (
                    not live_listings
                    and local_open_cnt > 0
                    and not fetch_complete
                ):
                    # A partial/limited/empty response is not proof that the
                    # user's market listings vanished. Keep the last-known
                    # snapshot and the ledger untouched.
                    partial_protected = True
                else:
                    if fetch_complete:
                        merged_listings = list(live_listings)
                    else:
                        # Incremental merge: never drop previously seen listings
                        # just because this partial pass did not return them.
                        merged_listings = list(live_listings)
                        seen_keys = {
                            (
                                str(getattr(x, "listing_id", "") or ""),
                                str(getattr(x, "asset_id", "") or ""),
                            )
                            for x in merged_listings
                        }
                        for old in list(getattr(self, "active_market_listings", []) or []):
                            key = (
                                str(getattr(old, "listing_id", "") or ""),
                                str(getattr(old, "asset_id", "") or ""),
                            )
                            if key not in seen_keys:
                                merged_listings.append(old)
                    self.active_market_listings = merged_listings
                    if fetch_complete:
                        try:
                            self.snapshot_cache.steam_id = self.config.steam_id
                            self.snapshot_cache.save_active_listings(
                                self.active_market_listings
                            )
                        except Exception:
                            pass

                    # Update listed_ledger with classified Steam statuses.
                    active_aids: set = set()
                    pending_aids: set = set()
                    on_hold_aids: set = set()
                    for item in live_listings:
                        aid = str(item.asset_id or "").strip()
                        if not aid:
                            continue
                        s_cents, _, b_yuan = SteamFeeCalculator.buyer_yuan_to_seller(
                            item.buyer_pays_cny
                        )
                        if item.seller_receives_cny > 0:
                            s_cents = int(round(item.seller_receives_cny * 100))
                        lid = str(getattr(item, "listing_id", "") or "")
                        verified_at = time.time()
                        if item.status == "pending_confirmation":
                            pending_aids.add(aid)
                            self.listed_ledger.mark_pending(
                                aid,
                                item.market_hash_name,
                                s_cents,
                                item.buyer_pays_cny,
                                "Steam待手机确认",
                                listing_id=lid,
                                source="steam_live",
                                last_verified_at=verified_at,
                            )
                        elif item.status == "on_hold":
                            on_hold_aids.add(aid)
                            self.listed_ledger.mark_on_hold(
                                aid,
                                item.market_hash_name,
                                s_cents,
                                item.buyer_pays_cny,
                                f"Steam暂挂中 (#{lid})" if lid else "Steam暂挂中",
                                listing_id=lid,
                                source="steam_live",
                                last_verified_at=verified_at,
                            )
                        else:
                            active_aids.add(aid)
                            self.listed_ledger.mark_listed(
                                aid,
                                item.market_hash_name,
                                s_cents,
                                item.buyer_pays_cny,
                                f"Steam在售 (#{lid})" if lid else "Steam在售",
                                listing_id=lid,
                                source="steam_live",
                                last_verified_at=verified_at,
                            )

                    self.listed_ledger.reconcile_active_listings(
                        active_aids,
                        pending_asset_ids=pending_aids,
                        on_hold_asset_ids=on_hold_aids,
                        inventory_asset_ids=self._current_inventory_asset_ids(),
                        complete=fetch_complete,
                    )

        self._rebuild_my_listing_valuations_from_sources(
            fetch_market_metrics=fetch_market_metrics
        )
        by_hash = self._collect_my_listings_by_hash()
        total_listings = sum(len(v) for v in by_hash.values())
        item_count = len(by_hash)
        active_total = sum(
            1
            for entries in by_hash.values()
            for e in entries
            if str(e.get("status") or "") == ListedAssetLedger.STATUS_LISTED
        )
        on_hold_total = sum(
            1
            for entries in by_hash.values()
            for e in entries
            if str(e.get("status") or "") == ListedAssetLedger.STATUS_ON_HOLD
        )
        pending_total = sum(
            1
            for entries in by_hash.values()
            for e in entries
            if str(e.get("status") or "")
            == ListedAssetLedger.STATUS_PENDING_CONFIRMATION
        )
        unverified_total = sum(
            1
            for entries in by_hash.values()
            for e in entries
            if str(e.get("status") or "") == ListedAssetLedger.STATUS_UNVERIFIED
        )

        if partial_protected:
            msg = (
                "⚠️ Steam 挂单接口未完整返回（限流/次分类失败/解析异常），"
                f"已保留上次挂单快照；本地仍有 {local_open_cnt} 件待核对，"
                "暂不做任何删除或取消"
            )
            self._set_listing_sync_state(
                state="partial_or_unverified",
                inProgress=False,
                rateLimited=False,
                usingCachedSnapshot=True,
                phaseText=msg,
                lastError=live_error,
                updatedAt=time.time(),
            )
            return {
                "ok": True,
                "partial": True,
                "rateLimited": False,
                "totalListings": total_listings,
                "itemCount": item_count,
                "activeListings": active_total,
                "pendingListings": pending_total,
                "unverifiedListings": unverified_total,
                "message": msg,
            }

        if rate_limited:
            cached_note = (
                f"当前展示本地缓存的 {item_count} 款（{total_listings} 件）在售挂单"
                if total_listings > 0
                else "暂无法拉取实时挂单"
            )
            msg = (
                "⚠️ Steam 挂单接口临时限流 (429)，已启用 10 分钟熔断保护 · "
                f"{cached_note}"
            )
            self._set_listing_sync_state(
                state="rate_limited",
                inProgress=False,
                rateLimited=True,
                usingCachedSnapshot=bool(total_listings > 0),
                phaseText=msg,
                lastError=live_error,
                updatedAt=time.time(),
            )
            return {
                "ok": bool(total_listings > 0),
                "rateLimited": True,
                "totalListings": total_listings,
                "itemCount": item_count,
                "message": msg,
            }

        if live_error and total_listings == 0:
            msg = f"读取 Steam 在售挂单失败：{live_error}"
            self._set_listing_sync_state(
                state="error",
                inProgress=False,
                rateLimited=False,
                usingCachedSnapshot=False,
                phaseText=msg,
                lastError=live_error,
                updatedAt=time.time(),
            )
            return {
                "ok": False,
                "rateLimited": False,
                "totalListings": 0,
                "itemCount": 0,
                "message": msg,
            }

        src_tag = "Steam 实时挂单接口" if live_fetched else "本地缓存/上架台账"
        split = (
            f"在售 {active_total} · 暂挂 {on_hold_total} · 待确认 {pending_total} · 待核对 {unverified_total}"
            if total_listings > 0
            else "0 件"
        )
        msg = (
            f"✅ 已同步你挂在市场上的饰品（{src_tag}）：共 {item_count} 款、"
            f"{total_listings} 件（{split}），右侧图表已标注你挂上去的价格与当前市场卖一对比"
            if total_listings > 0
            else "当前没有检测到你挂在 Steam 市场上的在售饰品"
        )
        self._set_listing_sync_state(
            state="ready",
            inProgress=False,
            rateLimited=False,
            usingCachedSnapshot=not live_fetched,
            phaseText=msg,
            lastError=live_error,
            updatedAt=time.time(),
        )
        if not self.inventory_sync.is_running():
            self.last_sync_message = msg
        return {
            "ok": True,
            "rateLimited": False,
            "totalListings": total_listings,
            "itemCount": item_count,
            "activeListings": active_total,
            "pendingListings": pending_total,
            "unverifiedListings": unverified_total,
            "message": msg,
        }

    def reprice_or_cancel_my_listings(
        self,
        hash_name: str,
        listing_ids: Optional[List[str]] = None,
        action: str = "reprice_to_ask1",
        target_buyer_cny: float = 0.0,
    ) -> Dict[str, Any]:
        """Cancels selected active listings for `hash_name` on Steam Market and
        optionally re-lists them at `ask1`, `t1`, or `target_buyer_cny`.
        """
        self.touch_heartbeat()
        self._ensure_wallet_fee_synced()
        if not self.config.steam_login_secure or not self.config.session_id:
            return {
                "ok": False,
                "cancelled": 0,
                "repriced": 0,
                "message": "请先在「账号连接向导」完成登录或配置 Cookie 后再撤单/改价",
            }
        h = (hash_name or "").strip()
        val = next(
            (v for v in self.valuations if v.group.market_hash_name == h),
            self.my_listing_valuations.get(h) or self.market_watch_valuations.get(h),
        )
        ask1 = float(val.metrics.ask1_cny if val else 0.0)
        t1 = float(val.t1_buyer_cny if val else ask1)
        if action == "reprice_to_ask1":
            new_buyer = max(0.03, round(ask1, 2)) if ask1 > 0 else target_buyer_cny
        elif action == "reprice_to_t1":
            new_buyer = max(0.03, round(t1, 2)) if t1 > 0 else ask1
        elif action == "reprice_custom" and target_buyer_cny > 0:
            new_buyer = max(0.03, round(float(target_buyer_cny), 2))
        else:
            new_buyer = 0.0

        target_lids = {str(x).strip() for x in (listing_ids or []) if str(x).strip()}
        candidates = [
            act
            for act in list(self.active_market_listings)
            if act.market_hash_name == h
            and (not target_lids or str(act.listing_id) in target_lids)
        ]
        # Fallback: if self.active_market_listings is empty, fetch live from Steam first
        if not candidates:
            try:
                self.active_market_listings = list(self.client.fetch_my_active_listings())
                candidates = [
                    act
                    for act in list(self.active_market_listings)
                    if act.market_hash_name == h
                    and (not target_lids or str(act.listing_id) in target_lids)
                ]
            except Exception:
                candidates = []

        cancelled_cnt = 0
        repriced_cnt = 0
        remaining_active = list(self.active_market_listings)
        for act in candidates:
            lid = str(act.listing_id or "").strip()
            aid = str(act.asset_id or "").strip()
            if lid and not lid.startswith("confirm_"):
                ok_c, _ = self.client.cancel_market_listing(lid)
            else:
                ok_c = True
            if not ok_c:
                continue
            cancelled_cnt += 1
            remaining_active = [x for x in remaining_active if str(x.listing_id) != lid]
            if aid:
                self.listed_ledger.mark_cancelled(aid, h, "用户手动撤回偏高挂单")
            if action != "cancel_only" and new_buyer > 0 and aid:
                item_app_id = int(
                    getattr(act, "app_id", 0)
                    or (val.group.app_id if val else self.config.app_id)
                    or 730
                )
                s_cents, _s_yuan, b_yuan = SteamFeeCalculator.buyer_yuan_to_seller(new_buyer)
                sell_res = self.client.sell_item_structured(
                    asset_id=aid,
                    seller_cents=s_cents,
                    market_hash_name=h,
                    buyer_cny=b_yuan,
                    **self._app_id_kwargs(item_app_id),
                )
                if sell_res.success:
                    repriced_cnt += 1
                    status_str = "pending_confirmation" if sell_res.requires_confirmation else "listed"
                    if sell_res.requires_confirmation:
                        self.listed_ledger.mark_pending(aid, h, s_cents, b_yuan, sell_res.message)
                    else:
                        self.listed_ledger.mark_listed(aid, h, s_cents, b_yuan, sell_res.message)
                    remaining_active.append(
                        type(act)(
                            listing_id=f"relisted_{aid}",
                            asset_id=aid,
                            market_hash_name=h,
                            buyer_pays_cny=b_yuan,
                            listed_at=dt.datetime.utcnow(),
                            market_name_cn=getattr(act, "market_name_cn", h),
                            seller_receives_cny=round(s_cents / 100.0, 2),
                            status=status_str,
                            app_id=item_app_id,
                        )
                    )

        self.active_market_listings = remaining_active
        self._rebuild_my_listing_valuations_from_sources(fetch_market_metrics=False)
        if action == "cancel_only":
            msg = f"✅ 已撤回 {cancelled_cnt} 笔「{h}」挂单，饰品已退回你的 Steam 库存"
        else:
            msg = f"✅ 已撤回 {cancelled_cnt} 笔偏高挂单，并按 ¥{new_buyer:.2f} 重新上架 {repriced_cnt} 笔"
        return {
            "ok": cancelled_cnt > 0,
            "cancelled": cancelled_cnt,
            "repriced": repriced_cnt,
            "newBuyerCny": new_buyer,
            "message": msg,
        }

    def _synthesize_fallback_history(self, base_ask_cny: float) -> List[PricePoint]:
        """Builds a 30-day market transaction curve when offline or rate-limited."""
        base = max(0.50, float(base_ask_cny or 5.0))
        # v2.6: anchor on UTC-naive like every real Steam curve (12:00 UTC =
        # 20:00 Beijing evening peak); the UI converts to local calendar days.
        now = dt.datetime.now(dt.timezone.utc).replace(
            tzinfo=None, hour=12, minute=0, second=0, microsecond=0
        )
        pts: List[PricePoint] = []
        for d in range(30, -1, -1):
            ts = now - dt.timedelta(days=d)
            t = 30 - d
            wave = 0.022 * ((t % 7) - 3) / 3.0
            drift = -0.015 if (16 <= t <= 20) else (0.0025 * (t - 15))
            price = round(max(0.05, base * (1.0 + wave + drift)), 2)
            vol = max(25, int(240 + 45 * ((t % 5) - 2)))
            pts.append(PricePoint(timestamp=ts, price_cny=price, volume=vol))
        return pts

    def search_market_catalog(
        self, query: str = "", live_network: bool = True, app_id: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """Searches current Steam market items and enriches with local inventory/watch status."""
        self.touch_heartbeat()
        target_app_id = int(app_id or self.config.app_id or 730)
        raw_results = (
            self.client.search_market_items(
                query=query, count=12, **self._app_id_kwargs(target_app_id)
            )
            if live_network
            else self.client.get_default_market_catalog()
        )
        inv_by_hash = {v.group.market_hash_name: v for v in self.valuations}
        _, saved_costs = PersistenceManager.load_user_item_prefs(self.config.exclusion_file)
        enriched: List[Dict[str, Any]] = []
        for item in raw_results:
            h = str(item.get("hashName") or "").strip()
            if not h:
                continue
            v = inv_by_hash.get(h) or self.market_watch_valuations.get(h)
            ask1 = round(
                float(v.metrics.ask1_cny)
                if v and v.metrics.ask1_cny > 0
                else float(item.get("ask1Cny") or 0.0),
                2,
            )
            cost = float(saved_costs.get(h) or 0.0)
            if cost <= 0 and v:
                cost = float(getattr(v, "effective_cost_cny", 0.0) or v.group.unit_buy_cost_cny or 0.0)
            if cost <= 0:
                cost = float(item.get("suggestedBuffCost") or 0.0)
            enriched.append(
                {
                    "appId": int(item.get("appId") or target_app_id),
                    "hashName": h,
                    "cnName": str(item.get("cnName") or (v.group.market_name_cn if v else h)),
                    "itemType": str(item.get("itemType") or (v.group.item_type if v else "市场饰品")),
                    "isCommodity": bool(item.get("isCommodity", True)),
                    "ask1Cny": ask1,
                    "t1Buyer": round(float(v.t1_buyer_cny), 2) if v else ask1,
                    "t14Buyer": round(float(v.t14_buyer_cny), 2) if v else round(ask1 * 1.05, 2),
                    "unitBuyCost": round(cost, 2),
                    "sellListings": int(item.get("sellListings") or 0),
                    "inInventory": h in inv_by_hash,
                    "isWatched": h in self.market_watch_valuations,
                    "source": str(item.get("source") or "catalog"),
                }
            )
        return enriched

    def inspect_market_item(
        self,
        market_hash_name: str,
        cn_name: str = "",
        assumed_buy_cost_cny: float = 0.0,
        app_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Fetches live Steam market orderbook (卖一~卖五) + 30-day transaction history
        for any market item, evaluates T+1 / T+14 / Deadline selling prices,
        stores it in self.market_watch_valuations, and returns its serialized state item.
        """
        self.touch_heartbeat()
        h = (market_hash_name or "").strip()
        if not h:
            return {}

        cat_meta: Dict[str, Any] = {}
        for entry in HOT_MARKET_CATALOG:
            if str(entry["hashName"]).lower() == h.lower() or str(entry["cnName"]) == h:
                cat_meta = dict(entry)
                h = str(entry["hashName"])
                break

        display_cn = (cn_name or str(cat_meta.get("cnName") or h)).strip()
        item_type = str(cat_meta.get("itemType") or "市场看盘饰品")
        is_commodity = bool(cat_meta.get("isCommodity", True))

        existing_inv_pre = next(
            (v for v in self.valuations if v.group.market_hash_name == h), None
        )
        target_app_id = int(
            app_id
            or (existing_inv_pre.group.app_id if existing_inv_pre else 0)
            or self.config.app_id
            or 730
        )

        # 1. Fetch live orderbook (tiers, bid1) -> fallback priceoverview -> catalog default
        tiers: List[OrderTier] = []
        bid1 = 0.0
        ask1 = 0.0
        try:
            ob_res = self.client.fetch_orderbook(
                h, fast_mode=True, **self._app_id_kwargs(target_app_id)
            )
            if isinstance(ob_res, tuple) and len(ob_res) == 2:
                tiers, bid1 = ob_res
                if tiers:
                    ask1 = float(tiers[0].price_cny or 0.0)
            elif isinstance(ob_res, tuple) and len(ob_res) == 3:
                ask1, bid1, tiers = ob_res
        except Exception:
            tiers, bid1, ask1 = [], 0.0, 0.0
        if ask1 <= 0:
            try:
                po_res = self.client.fetch_price_overview(
                    h, fast_mode=True, **self._app_id_kwargs(target_app_id)
                )
                if isinstance(po_res, tuple):
                    ask1 = float(po_res[0] or po_res[1] or 0.0)
                else:
                    ask1 = float(po_res or 0.0)
            except Exception:
                ask1 = 0.0
            if ask1 > 0 and bid1 <= 0:
                bid1 = round(ask1 * 0.94, 2)
        if ask1 <= 0:
            ask1 = float(cat_meta.get("defaultAskCny") or 6.50)
            bid1 = round(ask1 * 0.95, 2)
        if not tiers and ask1 > 0:
            tiers = [
                OrderTier(price_cny=round(ask1, 2), tier_volume=18, cumulative_volume=18),
                OrderTier(price_cny=round(ask1 + 0.05, 2), tier_volume=28, cumulative_volume=46),
                OrderTier(price_cny=round(ask1 + 0.12, 2), tier_volume=49, cumulative_volume=95),
                OrderTier(price_cny=round(ask1 + 0.25, 2), tier_volume=85, cumulative_volume=180),
                OrderTier(price_cny=round(ask1 + 0.45, 2), tier_volume=130, cumulative_volume=310),
            ]

        # 2. Fetch 30-day market price trend history
        history, hist_fetched_at, hist_fresh = self._resolve_history(h, target_app_id)
        if not history or len(history) < 2:
            history = self._synthesize_fallback_history(ask1)
            hist_fresh = False
        self._remember_fresh_history(h, history, hist_fresh)

        # 3. Resolve BUFF / manual / estimated purchase cost for discount ratio comparison
        _, saved_costs = PersistenceManager.load_user_item_prefs(self.config.exclusion_file)
        saved_deadlines = PersistenceManager.load_sell_by_dates(self.config.exclusion_file)
        ledger_cost, ledger_src = self.purchase_ledger.compute_weighted_unit_cost(h, display_cn, 1)
        if assumed_buy_cost_cny and assumed_buy_cost_cny > 0:
            unit_cost = round(float(assumed_buy_cost_cny), 2)
            cost_source = f"模拟/手动买价 ¥{unit_cost:.2f}"
            cost_is_est = False
        elif h in saved_costs and saved_costs[h] > 0:
            unit_cost = round(float(saved_costs[h]), 2)
            cost_source = f"手动设置成本 ¥{unit_cost:.2f}"
            cost_is_est = False
        elif ledger_cost and ledger_cost > 0:
            unit_cost = round(float(ledger_cost), 2)
            cost_source = ledger_src
            cost_is_est = False
        elif float(cat_meta.get("suggestedBuffCost") or 0.0) > 0:
            unit_cost = round(float(cat_meta["suggestedBuffCost"]), 2)
            cost_source = f"BUFF参考买价 ¥{unit_cost:.2f}"
            cost_is_est = True
        else:
            unit_cost = round(ask1 * 0.65, 2)
            cost_source = f"参考65%估算买价 ¥{unit_cost:.2f}"
            cost_is_est = True

        ext_min = self.client.fetch_external_cash_price(
            h, **self._app_id_kwargs(target_app_id)
        )

        # If already in user's inventory, refresh its live market metrics in-place too
        existing_inv = next((v for v in self.valuations if v.group.market_hash_name == h), None)
        if existing_inv is not None:
            grp = existing_inv.group
            if assumed_buy_cost_cny and assumed_buy_cost_cny > 0:
                grp.unit_buy_cost_cny = unit_cost
            updated_val = self.engine.evaluate_item(
                group=grp,
                tiers=tiers,
                bid1=bid1,
                history=history,
                ext_cash=ext_min,
            )
            updated_val.cost_source = cost_source if (assumed_buy_cost_cny and assumed_buy_cost_cny > 0) else existing_inv.cost_source
            updated_val.cost_is_estimated = cost_is_est if (assumed_buy_cost_cny and assumed_buy_cost_cny > 0) else existing_inv.cost_is_estimated
            updated_val.effective_cost_cny = grp.unit_buy_cost_cny
            updated_val.override_buyer_cny = existing_inv.override_buyer_cny
            updated_val.history_fetched_at = hist_fetched_at or float(
                getattr(existing_inv, "history_fetched_at", 0.0) or 0.0
            )
            idx = self.valuations.index(existing_inv)
            self.valuations[idx] = updated_val
            state_payload = self.get_state_payload()
            matched = next((it for it in state_payload["items"] if it["hashName"] == h), {})
            return matched

        # Otherwise build a dedicated market-watch valuation (holding quantity=0, simulated 1 unit for curve & pricing)
        watch_group = InventoryGroup(
            market_hash_name=h,
            market_name_cn=display_cn,
            app_id=target_app_id,
            context_id=self.config.context_id,
            is_commodity=is_commodity,
            item_type=item_type,
            asset_ids=[],
            cooldown_asset_ids=[],
            unit_buy_cost_cny=unit_cost,
            excluded_self_use=False,
            target_sell_by_date=saved_deadlines.get(h, ""),
        )
        val = self.engine.evaluate_item(
            group=watch_group,
            tiers=tiers,
            bid1=bid1,
            history=history,
            ext_cash=ext_min,
        )
        val.cost_source = cost_source
        val.cost_is_estimated = cost_is_est
        val.effective_cost_cny = unit_cost
        val.history_fetched_at = hist_fetched_at
        self.market_watch_valuations[h] = val
        state_payload = self.get_state_payload()
        matched = next((it for it in state_payload["items"] if it["hashName"] == h), {})
        return matched

    def get_state_payload(self) -> Dict[str, Any]:
        self.touch_heartbeat()
        strat = self.config.strategy.upper()
        pyr = self.config.enable_pyramid
        blocked = self.listed_ledger.get_blocked_asset_ids()
        items_out: List[Dict[str, Any]] = []
        sellable_total = 0
        cooldown_total = 0
        by_hash_listings = self._collect_my_listings_by_hash()
        if any(h not in {v.group.market_hash_name for v in self.valuations} for h in by_hash_listings):
            self._rebuild_my_listing_valuations_from_sources(fetch_market_metrics=False)
        with self._valuations_lock:
            valuations_snap = list(self.valuations)
        inv_hashes = {v.group.market_hash_name for v in valuations_snap}
        my_listed_hashes = set(self.my_listing_valuations.keys())
        combined_entries: List[Tuple[bool, bool, ItemValuation]] = (
            [(False, False, v) for v in valuations_snap]
            + [
                (False, True, lv)
                for lh, lv in self.my_listing_valuations.items()
                if lh not in inv_hashes
            ]
            + [
                (True, False, mv)
                for mh, mv in self.market_watch_valuations.items()
                if mh not in inv_hashes and mh not in my_listed_hashes
            ]
        )
        my_listed_total = 0
        my_active_listed_total = 0
        my_pending_total = 0
        my_unverified_total = 0
        my_overpriced_total = 0
        for idx, (is_market_watch, is_my_listed_only, v) in enumerate(combined_entries):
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
            if not is_market_watch:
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
            order_tiers = self._serialize_order_tiers(m)
            my_summary = self._build_my_listing_summary(
                g.market_hash_name,
                current_ask1_cny=float(m.ask1_cny or 0.0),
                t1_buyer_cny=float(v.t1_buyer_cny or 0.0),
                vwap_7d_cny=float(m.vwap_7d or 0.0),
                by_hash_cache=by_hash_listings,
            )
            my_listed_cnt = int(my_summary["myListedCount"])
            ledger_open_qty = (
                int(quantities["listedQuantity"])
                + int(quantities["onHoldQuantity"])
                + int(quantities["pendingQuantity"])
                + int(quantities["unverifiedQuantity"])
            )
            if quantities["sellableQuantity"] > 0:
                not_sellable_reason = "sellable"
                not_sellable_text = ""
            elif g.excluded_self_use:
                not_sellable_reason = "self_use"
                not_sellable_text = "已设为自用保留（打开右侧开关即可查看出售估值）"
            elif ledger_open_qty > 0:
                not_sellable_reason = "ledger_blocked"
                parts = []
                if int(quantities["listedQuantity"]) > 0:
                    parts.append(
                        f"🏷️ 在售 {int(quantities['listedQuantity'])} 件"
                        f"（均价 ¥{my_summary['myAvgActiveListedBuyerCny']:.2f}）"
                    )
                if int(quantities["onHoldQuantity"]) > 0:
                    parts.append(f"⏸️ 暂挂 {int(quantities['onHoldQuantity'])} 件")
                if int(quantities["pendingQuantity"]) > 0:
                    parts.append(f"📱 待确认 {int(quantities['pendingQuantity'])} 件")
                if int(quantities["unverifiedQuantity"]) > 0:
                    parts.append(f"⚠️ 待核对 {int(quantities['unverifiedQuantity'])} 件")
                not_sellable_text = " · ".join(parts)
                if cooldown_qty > 0:
                    not_sellable_text += f" · ❄️ 冷却 {cooldown_qty} 件"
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
            elif is_market_watch:
                not_sellable_reason = "market_watch"
                not_sellable_text = "🌐 市场看盘饰品（未持有或仅查看市场价走势与建议卖价）"
            else:
                not_sellable_reason = "no_assets"
                not_sellable_text = "暂无可售库存"

            if not is_market_watch:
                my_listed_total += max(ledger_open_qty, my_listed_cnt)
                my_active_listed_total += max(
                    int(quantities["listedQuantity"]),
                    int(my_summary["myActiveListedCount"]),
                )
                my_pending_total += max(
                    int(quantities["pendingQuantity"]),
                    int(my_summary["myPendingCount"]),
                )
                my_unverified_total += max(
                    int(quantities["unverifiedQuantity"]),
                    int(my_summary["myUnverifiedCount"]),
                )
                my_overpriced_total += int(my_summary["myOverpricedCount"])

            items_out.append(
                {
                    "id": f"market_{idx}" if is_market_watch else (f"mylisted_{idx}" if is_my_listed_only else f"item_{idx}"),
                    "isMarketWatch": bool(is_market_watch),
                    "isMyListedOnly": bool(is_my_listed_only),
                    "orderTiers": order_tiers,
                    "myListedCount": my_listed_cnt,
                    "myActiveListedCount": int(my_summary["myActiveListedCount"]),
                    "myOnHoldCount": int(my_summary["myOnHoldCount"]),
                    "myPendingCount": int(my_summary["myPendingCount"]),
                    "myUnverifiedCount": int(my_summary["myUnverifiedCount"]),
                    "myListedPrices": my_summary["myListedPrices"],
                    "myAvgListedBuyerCny": my_summary["myAvgListedBuyerCny"],
                    "myAvgActiveListedBuyerCny": my_summary["myAvgActiveListedBuyerCny"],
                    "myAvgListedSellerCny": my_summary["myAvgListedSellerCny"],
                    "myOverpricedCount": my_summary["myOverpricedCount"],
                    "myListingTiers": my_summary["myListingTiers"],
                    "hashName": g.market_hash_name,
                    "cnName": g.market_name_cn,
                    "appId": int(getattr(g, "app_id", 730) or 730),
                    "gameName": "Dota 2" if int(getattr(g, "app_id", 730) or 730) == 570 else "CS2",
                    "itemType": g.item_type,
                    "isCommodity": g.is_commodity,
                    "quantity": int(quantities["backpackQuantity"]),
                    "totalQuantity": quantities["totalQuantity"],
                    "backpackQuantity": int(quantities["backpackQuantity"]),
                    "marketableQuantity": marketable_qty,
                    "cooldownQuantity": cooldown_qty,
                    "tradeProtectedQuantity": int(
                        getattr(g, "trade_protected_quantity", 0) or 0
                    ),
                    "listedQuantity": quantities["listedQuantity"],
                    "onHoldQuantity": quantities["onHoldQuantity"],
                    "pendingQuantity": quantities["pendingQuantity"],
                    "unverifiedQuantity": quantities["unverifiedQuantity"],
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
                    "itemSellByDate": getattr(g, "target_sell_by_date", "") or "",
                    "deadlineDate": getattr(v, "deadline_date", "") or "",
                    "deadlineEffectiveDays": float(getattr(v, "deadline_effective_days", 0.0) or 0.0),
                    "deadlineMissedByCooldown": bool(getattr(v, "deadline_missed_by_cooldown", False)),
                    "deadlineBuyer": float(getattr(v, "deadline_buyer_cny", 0.0) or v.t1_buyer_cny),
                    "deadlineSeller": float(getattr(v, "deadline_seller_cny", 0.0) or v.t1_seller_cny),
                    "deadlineReason": getattr(v, "deadline_reason", "") or "",
                    "overrideBuyer": v.override_buyer_cny,
                    "batches": current_batches,
                    "batchesMatrix": matrix,
                    "history": self._build_ui_daily_history(m.history, days=30),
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
            "targetSellByDate": getattr(self.config, "target_sell_by_date", "") or "",
            "deadlineUrgentHours": float(getattr(self.config, "deadline_urgent_hours", 36.0) or 36.0),
            "lastPatrolReport": copy.deepcopy(self.last_patrol_report),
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
            "listingSync": copy.deepcopy(self.listing_sync_state),
            "steamId": self.config.steam_id,
            "ledgerOrderCount": len(self.purchase_ledger.orders),
            "sellableTotal": sellable_total,
            "cooldownTotal": cooldown_total,
            "myListedTotal": my_listed_total,
            "myActiveListedTotal": my_active_listed_total,
            "myPendingTotal": my_pending_total,
            "myUnverifiedTotal": my_unverified_total,
            "myOverpricedTotal": my_overpriced_total,
            "sessionExpired": bool(
                is_steam_cookie_expired(self.config.steam_login_secure)
                or getattr(self.client, "last_session_auth_failed", False)
            ),
            "protectedContextError": getattr(self.client, "last_protected_context_error", ""),
            "feeConfig": SteamFeeCalculator.get_fee_config(),
            "enabledAppIds": self.config.get_enabled_app_ids(),
            "connectionStatus": connection_status,
            "configSummary": {
                "steam_id": self.config.steam_id,
                "enabled_app_ids": self.config.get_enabled_app_ids(),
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
            "marketCatalog": self.search_market_catalog("", live_network=False),
            "items": items_out,
        }

    def toggle_self_use(self, hash_name: str, excluded: bool) -> bool:
        self.touch_heartbeat()
        with self._valuations_lock:
            all_vals = list(self.valuations) + [
                mv for mh, mv in self.market_watch_valuations.items()
                if all(iv.group.market_hash_name != mh for iv in self.valuations)
            ]
            for v in all_vals:
                if v.group.market_hash_name == hash_name:
                    saved = PersistenceManager.set_item_self_use(
                        hash_name, bool(excluded), self.config.exclusion_file
                    )
                    if not saved:
                        # Fail closed: keep item protected in memory if disk write failed.
                        v.group.excluded_self_use = True
                        return False
                    v.group.excluded_self_use = bool(excluded)
                    return True
        return False

    def batch_toggle_self_use(self, hash_names: List[str], excluded: bool) -> int:
        self.touch_heartbeat()
        targets = {str(h).strip() for h in (hash_names or []) if str(h).strip()}
        if not targets:
            return 0
        updated = 0
        with self._valuations_lock:
            for v in self.valuations:
                if v.group.market_hash_name in targets:
                    saved = PersistenceManager.set_item_self_use(
                        v.group.market_hash_name, bool(excluded), self.config.exclusion_file
                    )
                    if not saved:
                        v.group.excluded_self_use = True
                        continue
                    v.group.excluded_self_use = bool(excluded)
                    updated += 1
        return updated

    def update_item_cost(
        self,
        hash_name: str,
        unit_cost: float,
        override_buyer: Optional[float] = None,
        sell_by_date: Optional[str] = None,
    ) -> bool:
        self.touch_heartbeat()
        with self._valuations_lock:
            candidates = (
                list(self.valuations)
                + [
                    lv
                    for lh, lv in self.my_listing_valuations.items()
                    if all(iv.group.market_hash_name != lh for iv in self.valuations)
                ]
                + [
                    mv
                    for mh, mv in self.market_watch_valuations.items()
                    if all(iv.group.market_hash_name != mh for iv in self.valuations)
                ]
            )
            for v in candidates:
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
                    if sell_by_date is not None:
                        v.group.target_sell_by_date = str(sell_by_date).strip()
                        PersistenceManager.save_item_sell_by_date(
                            hash_name, v.group.target_sell_by_date, self.config.exclusion_file
                        )
                    self.engine.recompute_deadline_for_valuation(v)
                    if unit_cost == 0:
                        if not PersistenceManager.clear_buy_cost(
                            hash_name, self.config.exclusion_file
                        ):
                            return False
                    elif unit_cost > 0:
                        PersistenceManager.save_buy_costs(
                            {hash_name: v.group.unit_buy_cost_cny}, self.config.exclusion_file
                        )
                    if v in self.valuations:
                        self.snapshot_cache.steam_id = self.config.steam_id
                        self.snapshot_cache.upsert_valuation(v)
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
            raw_rem = payload.get("remember_login")
            if not isinstance(raw_rem, bool):
                raise ValueError("remember_login must be a JSON boolean")
            self.config.remember_login = raw_rem
        if "strategy" in payload and payload.get("strategy"):
            st = str(payload.get("strategy")).strip().upper()
            if st in ("T1", "T14", "DEADLINE"):
                self.config.strategy = st
        if "enable_pyramid" in payload:
            self.config.enable_pyramid = bool(payload.get("enable_pyramid"))
        if "patrol_enabled" in payload:
            self.config.patrol_enabled = bool(payload.get("patrol_enabled"))
        if "enabled_app_ids" in payload and isinstance(payload.get("enabled_app_ids"), list):
            parsed_apps: List[int] = []
            for raw_aid in payload["enabled_app_ids"]:
                try:
                    aid_v = int(raw_aid)
                except (TypeError, ValueError):
                    continue
                if aid_v > 0 and aid_v not in parsed_apps:
                    parsed_apps.append(aid_v)
            if parsed_apps:
                self.config.enabled_app_ids = parsed_apps
        if "target_sell_by_date" in payload:
            self.config.target_sell_by_date = str(payload.get("target_sell_by_date") or "").strip()
            with self._valuations_lock:
                self._settings_revision += 1
                for v in self.valuations:
                    self._apply_current_settings_to_valuation(v)
        if "deadline_urgent_hours" in payload:
            try:
                uh = float(payload.get("deadline_urgent_hours") or 36.0)
                if uh > 0:
                    self.config.deadline_urgent_hours = round(uh, 1)
            except (TypeError, ValueError):
                pass

        prev_sec = str(self.config.steam_login_secure or "")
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
                if key in ("proxy_url", "buff_session", "steamdt_api_key", "csqaq_api_token") or val:
                    setattr(self.config, key, val)

        floor_changed = False
        for key in ("min_price_cny", "min_acceptable_price_cny", "pricing_floor_ratio"):
            if key not in payload:
                continue
            raw_val = payload.get(key)
            if raw_val is None or raw_val == "":
                if key == "min_acceptable_price_cny":
                    setattr(self.config, key, None)
                    floor_changed = True
                continue
            try:
                val = float(raw_val)
            except (TypeError, ValueError):
                continue
            if val >= 0:
                setattr(self.config, key, round(val, 2))
                floor_changed = True

        if floor_changed:
            with self._valuations_lock:
                self._settings_revision += 1
                for v in self.valuations:
                    self._apply_current_settings_to_valuation(v)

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
        if str(self.config.steam_login_secure or "") != prev_sec:
            self._reset_auth_and_channel_state()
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
            buff_games: List[str] = []
            for aid in self.config.get_enabled_app_ids():
                if aid == 730 and "csgo" not in buff_games:
                    buff_games.append("csgo")
                elif aid == 570 and "dota2" not in buff_games:
                    buff_games.append("dota2")
            if not buff_games:
                buff_games = ["csgo"]
            cnt, msg = self.buff_client.sync_recent_buy_orders(
                max_pages=3, games=buff_games
            )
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

    # ------------------------------------------------------------------
    # Start Screen / Start Menu launch icon (v2.8)
    # ------------------------------------------------------------------
    def get_start_pin_status(self) -> Dict[str, Any]:
        """Read-only: is the launch icon present in Start Menu and pinned?"""
        self.touch_heartbeat()
        try:
            return start_menu_helper.get_pin_status()
        except Exception as exc:  # pragma: no cover - defensive
            return {
                "ok": False,
                "supported": start_menu_helper.is_supported(),
                "pinned": False,
                "shortcut_path": "",
                "shortcut_exists": False,
                "message": f"读取开始屏幕固定状态失败: {exc}",
            }

    def pin_to_start_screen(self) -> Dict[str, Any]:
        """Create the Start Menu shortcut and best-effort pin it to Start."""
        self.touch_heartbeat()
        try:
            return start_menu_helper.pin_launch_icon()
        except Exception as exc:  # pragma: no cover - defensive
            return {
                "ok": False,
                "supported": start_menu_helper.is_supported(),
                "pinned": False,
                "shortcut_path": "",
                "shortcut_exists": False,
                "message": f"固定到开始屏幕失败: {exc}",
            }

    def unpin_from_start_screen(self) -> Dict[str, Any]:
        """Best-effort unpin; the Start Menu shortcut itself is kept."""
        self.touch_heartbeat()
        try:
            return start_menu_helper.unpin_launch_icon()
        except Exception as exc:  # pragma: no cover - defensive
            return {
                "ok": False,
                "supported": start_menu_helper.is_supported(),
                "pinned": True,
                "shortcut_path": "",
                "shortcut_exists": False,
                "message": f"取消开始屏幕固定失败: {exc}",
            }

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

    def _stored_history(self, hash_name: str) -> List[Any]:
        """Last persisted curve for this item, regardless of freshness."""
        data = self.snapshot_cache.valuations.get(hash_name) or {}
        metrics = data.get("metrics") or {}
        try:
            metrics_obj = MarketMetrics.from_cache_dict(metrics)
        except Exception:
            return []
        return list(metrics_obj.history)

    def _cached_history(self, hash_name: str) -> List[Any]:
        """Reuse the cached 30-day curve when it is younger than the TTL."""
        if not self.snapshot_cache.history_is_fresh(
            hash_name,
            self.config.market_cache_ttl_sec,
            stale_tail_sec=float(getattr(self.config, "history_stale_tail_sec", 86400)),
        ):
            return []
        return self._stored_history(hash_name)

    def _resolve_history(
        self,
        hash_name: str,
        app_id: Optional[int] = None,
        skip_history: bool = False,
        force_refresh: bool = False,
    ) -> Tuple[List[Any], float, bool]:
        """Single gate for all four history call sites (v2.6).

        Returns `(history, history_fetched_at, freshly_fetched)`.
        A failed / empty / breaker-skipped fetch NEVER renews the timestamp:
        it falls back to the previous curve with its previous fetch time.
        """
        prev_fetched = self.snapshot_cache.history_fetched_at(hash_name)
        cached = self._cached_history(hash_name)
        if cached and not force_refresh:
            return cached, prev_fetched, False
        if skip_history:
            return cached, prev_fetched, False
        try:
            hist = self.client.fetch_history(
                hash_name, fast_mode=True, **self._app_id_kwargs(app_id)
            )
        except Exception:
            hist = []
        if hist and len(hist) >= 2:
            return list(hist), time.time(), True
        # Failure: keep the previous curve AND its previous fetch time, so the
        # next sync still sees it as stale and retries (never "renewed").
        return (cached or self._stored_history(hash_name)), prev_fetched, False

    def _remember_fresh_history(
        self, hash_name: str, history: List[Any], freshly_fetched: bool
    ) -> None:
        """Persist a real fetch made by the explorer / listing paths."""
        if not freshly_fetched or not history:
            return
        try:
            self.snapshot_cache.steam_id = self.config.steam_id
            self.snapshot_cache.record_history(hash_name, history)
        except Exception:
            pass

    @staticmethod
    def _build_ui_daily_history(
        history: List[Any], days: int = 30
    ) -> List[Dict[str, Any]]:
        """UTC-naive hourly prints -> last `days` LOCAL calendar days.

        The old `m.history[-31:]` sent 31 HOURLY points, so the "30-day" chart
        spanned ~1.3 days and the frontend's `idx - 6` MA7 was a 7-HOUR mean.
        Daily bars make that formula a real 7-day moving average again.
        """
        if not history:
            return []
        buckets: Dict[str, List[Any]] = {}
        for p in history:
            ts = getattr(p, "timestamp", None)
            if ts is None:
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=dt.timezone.utc)
            local_day = ts.astimezone().strftime("%Y-%m-%d")
            buckets.setdefault(local_day, []).append(p)
        out: List[Dict[str, Any]] = []
        for day in sorted(buckets)[-int(days):]:
            pts = buckets[day]
            vol = sum(max(0, int(getattr(p, "volume", 0) or 0)) for p in pts)
            if vol > 0:
                price = sum(
                    float(p.price_cny) * max(0, int(getattr(p, "volume", 0) or 0))
                    for p in pts
                ) / vol
            else:
                price = sum(float(p.price_cny) for p in pts) / len(pts)
            out.append(
                {
                    "label": dt.datetime.strptime(day, "%Y-%m-%d").strftime("%m-%d"),
                    "price": round(price, 4),
                    "volume": vol,
                }
            )
        return out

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
                f" · 背包减少 {diff.get('removedCount', 0)} 件（含上架/退回/售出）"
                f" · 复用缓存 {diff.get('reusedHashCount', 0)} 款"
            )
        else:
            text = (
                f"✅ 全量行情已刷新 ({elapsed:.1f}s)：{diff.get('totalHashCount', total_groups)} 款"
                f" · 新增 {diff.get('addedCount', 0)} 件"
                f" · 背包减少 {diff.get('removedCount', 0)} 件（含上架/退回/售出）"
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
        `incremental=False` re-prices every sellable item and force-pulls the
        30-day curve when the last real fetch is older than
        `history_force_refresh_min_gap_sec` (v2.6 anti-double-click guard).
        """
        self.touch_heartbeat()
        if not self.config.steam_id or not self.config.steam_login_secure:
            return False, "请先在【账号连接向导】第 ① 步粘贴你的 steamLoginSecure Cookie！"
        started_at = time.time()

        try:
            if parse_steam_jwt_expiry(self.config.steam_login_secure) is not None:
                self._ensure_wallet_fee_synced()
            if _allow_cookie_refresh and (
                is_steam_cookie_expired(self.config.steam_login_secure)
                or getattr(self.client, "last_session_auth_failed", False)
            ):
                prev_sec_pre = self.config.steam_login_secure
                self.ensure_fresh_steam_session()
                if self.config.steam_login_secure != prev_sec_pre:
                    self._ensure_wallet_fee_synced()

            excl_set, incl_set, saved_costs = PersistenceManager.load_tri_state_prefs(
                self.config.exclusion_file
            )
            saved_sell_dates = PersistenceManager.load_sell_by_dates(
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
            try:
                inventory_ids = {
                    str(aid)
                    for g in groups
                    for aid in (
                        list(getattr(g, "asset_ids", []) or [])
                        + list(getattr(g, "cooldown_asset_ids", []) or [])
                    )
                }
                self.listed_ledger.migrate_false_timeout_cancellations(inventory_ids)
            except Exception:
                pass
            if (
                _allow_cookie_refresh
                and getattr(self.client, "last_inventory_auth_suspected_expired", False)
            ):
                prev_sec = self.config.steam_login_secure
                if self.try_sync_cookies_from_cdp(allow_refresh=True):
                    if (
                        self.config.steam_login_secure != prev_sec
                        and not is_steam_cookie_expired(self.config.steam_login_secure)
                    ):
                        return self.fetch_real_inventory(
                            _allow_cookie_refresh=False,
                            progress_cb=progress_cb,
                            cancel_event=cancel_event,
                            incremental=incremental,
                        )
            # Guardrail: if contextid=16 (7-day trade-protected cooldown bucket) had a
            # transient HTTP/429 failure or suspected auth expiry, merge back cached
            # 7-day cooldown assets from self.snapshot_cache so 7-day CD items never vanish!
            if (
                getattr(self.client, "last_protected_context_error", "")
                or getattr(self.client, "last_inventory_auth_suspected_expired", False)
                or getattr(self.client, "last_session_auth_failed", False)
            ) and self.snapshot_cache.is_valid_for(self.config.steam_id):
                by_h = {g.market_hash_name: g for g in groups}
                for cached_v in self.snapshot_cache.snapshot_valuations(excl_set):
                    cg = cached_v.group
                    if not cg.cooldown_asset_ids:
                        continue
                    if cg.market_hash_name not in by_h:
                        groups.append(cg)
                        by_h[cg.market_hash_name] = cg
                    else:
                        eg = by_h[cg.market_hash_name]
                        existing_cd = set(eg.cooldown_asset_ids) | set(eg.asset_ids)
                        for caid in cg.cooldown_asset_ids:
                            if caid not in existing_cd:
                                eg.cooldown_asset_ids.append(caid)
                                if caid in cg.trade_protected_asset_ids:
                                    eg.trade_protected_asset_ids.append(caid)
                        if not eg.cooldown_until and cg.cooldown_until:
                            eg.cooldown_until = cg.cooldown_until
                            eg.cooldown_remaining_days = cg.cooldown_remaining_days
                            eg.cooldown_is_estimated = cg.cooldown_is_estimated

            if cancel_event is not None and cancel_event.is_set():
                return False, "库存同步已取消"
            if not groups:
                # Even if backpack has 0 items (e.g. all items are listed on the Steam Market),
                # check active market listings before declaring the account empty!
                self.sync_my_active_listings(fetch_market_metrics=True)
                if self.my_listing_valuations:
                    msg = (
                        f"✅ 背包库存为 0，但检测到你挂在 Steam 市场上有 "
                        f"{len(self.my_listing_valuations)} 款在售饰品，已加载挂单价与市场走势"
                    )
                    self.data_source = "real"
                    self.last_sync_message = msg
                    self.connection_status["steam"] = {
                        "ok": True,
                        "configured": True,
                        "message": msg,
                    }
                    return True, msg
                message = (
                    f"SteamID ({self.config.steam_id}) 库存为空，"
                    "未找到可估值或 7 天冷却中的 CS2 / Dota 2 饰品。"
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
            for g in groups:
                g.target_sell_by_date = saved_sell_dates.get(g.market_hash_name, "")
            ordered = sorted(
                groups,
                key=lambda g: (bool(g.excluded_self_use), g.market_hash_name),
            )
            new_hashes = set(diff.get("newHashNames") or [])
            stale_currency_hashes = set(diff.get("staleCurrencyHashNames") or [])
            if incremental:
                all_fetch_targets = set(new_hashes) | stale_currency_hashes
            else:
                # Full refresh: every sellable item, plus excluded items that
                # have never been priced.
                all_fetch_targets = {
                    g.market_hash_name
                    for g in ordered
                    if (not g.excluded_self_use) or g.market_hash_name in new_hashes
                } | stale_currency_hashes

            # v2.5 Tier-1 / Tier-2 split: only items that are sellable *right
            # now* block the startup path. Pure 7-day cooldown buckets and
            # self-use items get a provisional valuation and are re-priced by
            # a background worker after READY.
            defer_tier2 = bool(
                incremental
                and getattr(self.config, "defer_cooldown_pricing_on_startup", True)
            )
            tier1_targets: set = set()
            tier2_deferred_targets: set = set()
            for g in ordered:
                h = g.market_hash_name
                if h not in all_fetch_targets:
                    continue
                is_sellable_now = bool(len(g.asset_ids) > 0 and not g.excluded_self_use)
                if not defer_tier2 or is_sellable_now:
                    tier1_targets.add(h)
                else:
                    tier2_deferred_targets.add(h)

            real_vals: List[ItemValuation] = []
            price_warnings: List[str] = []
            hardcoded_failures = 0
            failed_hashes: set = set()
            fetched_groups = 0
            total_to_fetch = len(tier1_targets)
            cat_by_hash = {str(e["hashName"]): dict(e) for e in HOT_MARKET_CATALOG}
            for index, g in enumerate(ordered, start=1):
                if cancel_event is not None and cancel_event.is_set():
                    return False, "库存同步已取消"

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
                if g.market_hash_name not in all_fetch_targets and cached_entry:
                    try:
                        val = ItemValuation.from_cache_dict(cached_entry, g)
                        self.engine.recompute_deadline_for_valuation(val)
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
                        # corrupted cache entry -> re-price in the foreground
                        tier1_targets.add(g.market_hash_name)
                        total_to_fetch = len(tier1_targets)

                if g.market_hash_name in tier2_deferred_targets:
                    # Tier-2 (7-day cooldown only or self-use excluded): build a
                    # provisional valuation so READY is instant; the background
                    # worker re-prices it with real orderbook/history right after.
                    cat_meta = cat_by_hash.get(g.market_hash_name, {})
                    est_ask1 = float(
                        cat_meta.get("defaultAskCny")
                        or (
                            round(g.unit_buy_cost_cny / 0.68, 2)
                            if g.unit_buy_cost_cny > 0
                            else 10.0
                        )
                    )
                    est_bid1 = round(est_ask1 * 0.92, 2)
                    prov_val = self.engine.evaluate_item(
                        g,
                        [OrderTier(price_cny=est_ask1, tier_volume=10, cumulative_volume=10)],
                        est_bid1,
                        self._synthesize_fallback_history(est_ask1),
                        None,
                    )
                    prov_val.cost_source = cost_source
                    # Keep the placeholder out of inventory_cache.json until the
                    # background worker produces a real price.
                    failed_hashes.add(g.market_hash_name)
                    real_vals.append(prov_val)
                    self.valuations = list(real_vals)
                    self.data_source = "real"
                    continue

                fetched_groups += 1
                if progress_cb is not None:
                    try:
                        progress_cb(
                            "fetching_market",
                            fetched_groups,
                            max(fetched_groups, total_to_fetch),
                            g.market_name_cn or g.market_hash_name,
                        )
                    except Exception:
                        pass
                # 1) history first, exactly once; the orderbook fallback below
                #    must never issue a second QueryPriceHistory call.
                #    v2.6: reuse is measured against `history_fetched_at`, and a
                #    manual full refresh bypasses the window (>= 1h apart).
                skip_history = bool(
                    g.excluded_self_use
                    and getattr(self.config, "skip_history_for_excluded_items", True)
                )
                force_hist = False
                if not incremental:
                    last_fetch = self.snapshot_cache.history_fetched_at(g.market_hash_name)
                    force_hist = (time.time() - last_fetch) > float(
                        getattr(self.config, "history_force_refresh_min_gap_sec", 3600)
                    )
                hist, hist_fetched_at, hist_is_fresh_fetch = self._resolve_history(
                    g.market_hash_name,
                    g.app_id,
                    skip_history=skip_history,
                    force_refresh=force_hist,
                )
                if cancel_event is not None and cancel_event.is_set():
                    return False, "库存同步已取消"

                val: Optional[ItemValuation] = None
                try:
                    tiers, bid1 = self.client.fetch_orderbook(
                        g.market_hash_name,
                        fast_mode=True,
                        **self._app_id_kwargs(g.app_id),
                    )
                    ext = self.client.fetch_external_cash_price(
                        g.market_hash_name, **self._app_id_kwargs(g.app_id)
                    )
                    val = self.engine.evaluate_item(g, tiers, bid1, hist, ext)
                except Exception as exc:
                    # Fallback: real lowest listing price (never hard-coded ¥10)
                    try:
                        ask1 = self.client.fetch_price_overview(
                            g.market_hash_name,
                            fast_mode=True,
                            **self._app_id_kwargs(g.app_id),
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
                    val.history_fetched_at = hist_fetched_at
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

            if fetched_groups > 0:
                self._ensure_wallet_fee_synced()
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

            with self._valuations_lock:
                self._tier2_generation += 1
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
            # v2.5 (Scheme B): rebuild listing valuations from local snapshot /
            # ledger with zero network calls, then reconcile Steam listings in a
            # background thread so a QueryMyListings 429 never blocks READY.
            self._rebuild_my_listing_valuations_from_sources(fetch_market_metrics=False)
            should_sync_listings = bool(
                diff.get("removedCount")
                or not incremental
                or not self.active_market_listings
                or not self.snapshot_cache.active_listings_are_fresh(
                    getattr(self.config, "active_listings_cache_ttl_sec", 600)
                )
            )
            if should_sync_listings:
                self._start_background_listing_sync(
                    fetch_market_metrics=not incremental, force_probe=False
                )

            if tier2_deferred_targets:
                self._start_background_tier2_pricing(sorted(tier2_deferred_targets))
            self.last_sync_message = self._diff_message(
                diff,
                time.time() - started_at,
                len(real_vals),
                len(price_warnings),
                incremental=incremental,
            )
            if (
                getattr(self.client, "last_inventory_auth_suspected_expired", False)
                or getattr(self.client, "last_session_auth_failed", False)
                or is_steam_cookie_expired(self.config.steam_login_secure)
            ):
                self.last_sync_message += " · ⚠️ Steam 24小时登录令牌已过期，7天冷却与市场挂单需刷新会话"
                self.connection_status["steam"] = {
                    "ok": False,
                    "configured": True,
                    "message": self.last_sync_message,
                }
            else:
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

    def try_sync_cookies_from_cdp(self, allow_refresh: bool = False) -> bool:
        """Attempts to pull logged-in Steam & BUFF cookies directly from Edge memory via CDP."""
        if not allow_refresh and not self.config.remember_login:
            return False
        extracted = (
            refresh_steam_session_via_cdp(self.cdp_port)
            if allow_refresh
            else extract_cookies_from_cdp(self.cdp_port)
        )
        changed = False
        new_sec = str(extracted.get("steam_login_secure") or "")
        extracted_sid = str(extracted.get("steam_id") or "")
        if (
            allow_refresh
            and self.config.steam_id
            and extracted_sid
            and extracted_sid != self.config.steam_id
        ):
            return False
        if new_sec:
            cur_sec = str(self.config.steam_login_secure or "")
            # Never overwrite a valid non-expired cookie with an expired one.
            if not cur_sec or is_steam_cookie_expired(cur_sec) or not is_steam_cookie_expired(new_sec):
                self.config.steam_login_secure = new_sec
                self.config.steam_id = extracted.get("steam_id") or self.config.steam_id
                if extracted.get("session_id"):
                    self.config.session_id = extracted["session_id"]
                if new_sec != cur_sec:
                    self._reset_auth_and_channel_state()
                changed = True
        if extracted.get("buff_session"):
            self.config.buff_session = extracted["buff_session"]
            if extracted.get("buff_device_id"):
                self.config.buff_device_id = extracted["buff_device_id"]
            changed = True
        if changed:
            if self.config.remember_login:
                self.config.login_session_saved_at = dt.datetime.now().strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
            PersistenceManager.save_config(
                self.config, include_secrets=self.config.remember_login
            )
        return bool(new_sec)

    def ensure_fresh_steam_session(self) -> Tuple[bool, str]:
        """Renew an expired 24h `steamLoginSecure` via Edge CDP if possible."""
        if not self.config.steam_login_secure:
            return False, "未配置 Steam Cookie"
        if not is_steam_cookie_expired(self.config.steam_login_secure) and not getattr(
            self.client, "last_session_auth_failed", False
        ):
            return True, ""
        self.try_sync_cookies_from_cdp(allow_refresh=True)
        if not is_steam_cookie_expired(self.config.steam_login_secure):
            return True, "已自动通过内置浏览器续期 Steam 登录态"
        return (
            False,
            "Steam 登录凭证 (24小时令牌) 已过期，无法读取 7 天冷却饰品与市场在售挂单；请打开「账号连接向导」重新登录或点击刷新会话",
        )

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
    csrf_token = secrets.token_urlsafe(24)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _expected_port(self) -> int:
            try:
                return int(self.server.server_address[1])
            except Exception:
                return 0

        def _is_valid_local_host_port(self, raw_url: str) -> bool:
            try:
                parsed = urllib.parse.urlparse(raw_url)
                h = (parsed.hostname or "").lower()
                if h not in ("127.0.0.1", "localhost"):
                    return False
                exp_port = self._expected_port()
                if exp_port > 0 and parsed.port != exp_port:
                    return False
                return parsed.scheme in ("http", "https")
            except Exception:
                return False

        def _validate_host_header(self) -> Tuple[bool, int, str]:
            exp_port = self._expected_port()
            host_hdr = str(self.headers.get("Host") or "").strip()
            if host_hdr:
                try:
                    parsed_host = urllib.parse.urlparse(f"http://{host_hdr}")
                    hh = (parsed_host.hostname or "").lower()
                    if hh not in ("127.0.0.1", "localhost"):
                        return False, 403, "Forbidden Host"
                    if parsed_host.port is not None and exp_port > 0 and parsed_host.port != exp_port:
                        return False, 403, "Forbidden Host Port"
                except Exception:
                    return False, 403, "Invalid Host"
            return True, 200, ""

        def _validate_post_security(self, body: Dict[str, Any]) -> Tuple[bool, int, str]:
            ok_host, host_status, host_err = self._validate_host_header()
            if not ok_host:
                return False, host_status, host_err

            origin_hdr = str(self.headers.get("Origin") or "").strip()
            if origin_hdr:
                if origin_hdr == "null" or not self._is_valid_local_host_port(origin_hdr):
                    return False, 403, "Forbidden Origin"

            sec_site = str(self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_site and sec_site not in ("same-origin", "none"):
                return False, 403, "Forbidden Cross-Site Request"

            ref_hdr = str(self.headers.get("Referer") or "").strip()
            if ref_hdr and not self._is_valid_local_host_port(ref_hdr):
                return False, 403, "Forbidden Referer"

            has_browser_context = bool(
                origin_hdr
                or sec_site
                or ref_hdr
                or self.headers.get("Sec-Fetch-Mode")
            )
            if has_browser_context:
                req_tok = str(self.headers.get("X-CSRF-Token") or "").strip()
                if not req_tok and self.path == "/api/window_closed" and isinstance(body, dict):
                    req_tok = str(body.get("csrfToken") or "").strip()
                if not req_tok or not secrets.compare_digest(req_tok, csrf_token):
                    return False, 403, "Invalid or missing CSRF token"
            return True, 200, ""

        def _send_json(self, data: Dict[str, Any], status: int = 200) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            ok_host, host_status, host_err = self._validate_host_header()
            if not ok_host:
                self._send_json({"ok": False, "error": host_err}, status=host_status)
                return
            backend.touch_heartbeat()
            if self.path in ("/", "/index.html") or self.path.startswith("/?"):
                if os.path.exists(html_path):
                    with open(html_path, "r", encoding="utf-8") as f:
                        html_str = f.read()
                    csrf_script = f"<script>window.__SAF_CSRF_TOKEN__ = {json.dumps(csrf_token)};</script>"
                    if "</body>" in html_str:
                        inject = (
                            csrf_script + DESKTOP_BRIDGE_JS
                            if "/api/heartbeat" not in html_str
                            else csrf_script
                        )
                        html_str = html_str.replace("</body>", inject + "</body>", 1)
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
            elif self.path.startswith("/api/start_pin_status"):
                self._send_json(backend.get_start_pin_status())
            else:
                self._send_json({"ok": False, "error": "Not found"}, status=404)

        def do_POST(self) -> None:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except (TypeError, ValueError):
                self._send_json({"ok": False, "error": "Invalid Content-Length"}, status=400)
                return
            if length < 0 or length > 4 * 1024 * 1024:
                self._send_json({"ok": False, "error": "Payload too large"}, status=413)
                return
            if length > 0:
                raw_body = self.rfile.read(length).decode("utf-8", errors="replace")
                if not raw_body.strip():
                    self._send_json({"ok": False, "error": "Invalid JSON body"}, status=400)
                    return
                try:
                    body = json.loads(raw_body)
                except Exception:
                    self._send_json({"ok": False, "error": "Invalid JSON body"}, status=400)
                    return
                if not isinstance(body, dict):
                    self._send_json({"ok": False, "error": "JSON body must be an object"}, status=400)
                    return
            else:
                body = {}

            ok_sec, sec_status, sec_err = self._validate_post_security(body)
            if not ok_sec:
                self._send_json({"ok": False, "error": sec_err}, status=sec_status)
                return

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
            elif self.path == "/api/batch_toggle_self_use":
                raw_names = body.get("hashNames")
                names = raw_names if isinstance(raw_names, list) else []
                updated = backend.batch_toggle_self_use(
                    names, bool(body.get("excluded", True))
                )
                self._send_json(
                    {"ok": True, "updated": updated, "state": backend.get_state_payload()}
                )
            elif self.path == "/api/update_cost":
                try:
                    u_cost = float(body.get("unitCost", 0.0))
                    ov_buyer = (
                        float(body["overrideBuyer"])
                        if body.get("overrideBuyer") not in (None, "", 0, "0")
                        else None
                    )
                except (TypeError, ValueError):
                    self._send_json({"ok": False, "error": "Invalid numeric field"}, status=400)
                    return
                ok = backend.update_item_cost(
                    str(body.get("hashName", "")),
                    u_cost,
                    ov_buyer,
                    sell_by_date=body.get("sellByDate"),
                )
                self._send_json({"ok": ok, "state": backend.get_state_payload()})
            elif self.path == "/api/run_patrol":
                relist = bool(body.get("relist_after_cancel", True))
                rep = dict(backend.run_deadline_and_pump_patrol(relist_after_cancel=relist))
                rep["state"] = backend.get_state_payload()
                self._send_json(rep)
            elif self.path == "/api/sync_my_listings":
                fetch_metrics = bool(body.get("fetchMarketMetrics", True))
                force_probe = bool(body.get("forceProbe", True))
                rep = backend.sync_my_active_listings(
                    fetch_market_metrics=fetch_metrics,
                    fast_mode=True,
                    force_probe=force_probe,
                )
                rep["state"] = backend.get_state_payload()
                self._send_json(rep)
            elif self.path == "/api/reprice_my_listing":
                try:
                    tgt_buyer = float(body.get("targetBuyerCny") or 0.0)
                except (TypeError, ValueError):
                    self._send_json({"ok": False, "error": "Invalid targetBuyerCny"}, status=400)
                    return
                rep = backend.reprice_or_cancel_my_listings(
                    hash_name=str(body.get("hashName") or ""),
                    listing_ids=body.get("listingIds") if isinstance(body.get("listingIds"), list) else None,
                    action=str(body.get("action") or "reprice_to_ask1"),
                    target_buyer_cny=tgt_buyer,
                )
                rep["state"] = backend.get_state_payload()
                self._send_json(rep)
            elif self.path == "/api/market_search":
                q = str(body.get("query") or "").strip()
                raw_appid = body.get("appId") or body.get("appid")
                try:
                    req_appid = int(raw_appid) if raw_appid else None
                except (TypeError, ValueError):
                    self._send_json({"ok": False, "error": "Invalid appId"}, status=400)
                    return
                results = backend.search_market_catalog(q, app_id=req_appid)
                self._send_json({"ok": True, "results": results})
            elif self.path == "/api/market_inspect":
                h_name = str(body.get("hashName") or "").strip()
                c_name = str(body.get("cnName") or "").strip()
                try:
                    u_cost = float(body.get("unitBuyCost") or 0.0)
                    raw_appid = body.get("appId") or body.get("appid")
                    req_appid = int(raw_appid) if raw_appid else None
                except (TypeError, ValueError):
                    self._send_json({"ok": False, "error": "Invalid numeric field"}, status=400)
                    return
                item_payload = backend.inspect_market_item(
                    market_hash_name=h_name,
                    cn_name=c_name,
                    assumed_buy_cost_cny=u_cost,
                    app_id=req_appid,
                )
                self._send_json(
                    {
                        "ok": bool(item_payload),
                        "item": item_payload,
                        "state": backend.get_state_payload(),
                    }
                )
            elif self.path == "/api/save_config":
                try:
                    backend.save_config_dict(body)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
                    return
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
            elif self.path == "/api/pin_to_start":
                self._send_json(backend.pin_to_start_screen())
            elif self.path == "/api/unpin_from_start":
                self._send_json(backend.unpin_from_start_screen())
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
    setattr(server, "csrf_token", csrf_token)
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


