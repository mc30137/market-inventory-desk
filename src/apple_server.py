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

import hashlib
import http.cookiejar
import http.server
import json
import logging
import math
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
from collections import Counter
from contextvars import ContextVar
from typing import Any, Dict, List, Optional, Set, Tuple

from src.batch_relist_flow import (
    BatchRelistCoordinator, PLAN_EXPIRED, TARGETED_ACTIONS, strict_supported_app_id, valid_target,
    GLOBAL_MODES, PREVIEW_REQUIRED, _cancel_listing_structured,
)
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
from src.listing_patrol_mixin import (
    ActiveListing,
    ListingFetchResult,
    ListingPatrolMixin,
    compute_stale_markdown_plan,
    format_listing_age_cn,
    patrol_decision,
)
from src import start_menu as start_menu_helper
from src.models import ledger_listing_timestamp, supported_kwargs
from src.models import AppConfig, InventoryGroup, ItemValuation, MarketMetrics, OrderTier, PriceHistory, PricePoint, SellResult, SteamFeeCalculator
from src.pricing import SmartPricingEngine
from src.feedback_evidence import new_run, record_plan, submission
from src.pricing_feedback import PricingFeedback
from src.pricing_replay import HORIZONS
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
_BACKGROUND_WORKERS_LOCK = threading.RLock()

DESKTOP_BRIDGE_JS = r"""
<script nonce="__SAF_CSP_NONCE__">
(function() {
  if (window.location.hostname !== "127.0.0.1" && window.location.hostname !== "localhost") {
    return;
  }
  // Private closure CSRF token (never exposed on window)
  var _csrfToken = __SAF_CSRF_TOKEN_JSON__;
  window.__safDesktopBridge = true;

  if (typeof window.fetch === "function" && !window.__safFetchWrapped) {
    window.__safFetchWrapped = true;
    var _origFetch = window.fetch.bind(window);
    window.fetch = function(input, init) {
      try {
        var urlStr = typeof input === "string" ? input : ((input && input.url) || "");
        var method = ((init && init.method) || "GET").toUpperCase();
        var isSameOriginApi = (
          urlStr.indexOf("/api/") === 0 ||
          urlStr.indexOf(window.location.origin + "/api/") === 0
        );
        if (method !== "GET" && method !== "HEAD" && isSameOriginApi && _csrfToken) {
          init = Object.assign({}, init || {});
          var hdrs = new Headers(init.headers || {});
          if (!hdrs.has("X-CSRF-Token")) {
            hdrs.set("X-CSRF-Token", _csrfToken);
          }
          init.headers = hdrs;
        }
      } catch (e) {}
      return _origFetch(input, init);
    };
  }

  function bridgePostJson(url, payload) {
    return fetch(url, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload || {})
    }).then(function(r) {
      return r.text().then(function(txt) {
        var data = null;
        try { data = txt ? JSON.parse(txt) : {}; } catch (e) { data = null; }
        if (!r.ok || !data || data.ok === false) {
          var msg = (data && (data.error || data.message)) || ("HTTP " + r.status);
          var err = new Error(msg);
          err.status = r.status;
          err.payload = data;
          throw err;
        }
        return data;
      });
    });
  }
  window.safPostJson = bridgePostJson;

  // 1. Single-path Web Worker Heartbeat (fallback to main-thread only if Worker unavailable)
  var _workerHeartbeatActive = false;
  function sendHeartbeat() {
    fetch("/api/heartbeat", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: "{}",
      keepalive: true
    }).catch(function() {});
  }

  function _parseStateRevSeq(rev) {
    if (typeof rev !== "string") return -1;
    var idx = rev.indexOf(":");
    if (idx <= 0) return -1;
    var n = parseInt(rev.slice(0, idx), 10);
    return isNaN(n) ? -1 : n;
  }

  var _statePollInFlight = false;
  var _lastAppliedStateSeq = -1;
  function pollAutoLoginState() {
    if (typeof state === "undefined" || _statePollInFlight) return;
    _statePollInFlight = true;
    fetch("/api/state")
      .then(function(r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function(res) {
        if (!res || !res.ok || !res.data) return;
        var d = res.data;
        var sig = d.dataRevision || [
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
          (d.listingSync && d.listingSync.state) || "",
          (d.listingSync && d.listingSync.inProgress) ? "1" : "0",
          (d.listingSync && d.listingSync.rateLimited) ? "1" : "0",
          d.backgroundMarketRefreshing ? "1" : "0"
        ].join("|");
        var revSeq = _parseStateRevSeq(d.dataRevision);
        if (revSeq >= 0 && revSeq < _lastAppliedStateSeq) {
          // Drop stale out-of-order poll response
          return;
        }
        // Avoid re-rendering every 1.5s; only apply real changes.
        if (sig !== window.__safLastStateSig) {
          if (revSeq >= 0) _lastAppliedStateSeq = revSeq;
          window.__safLastStateSig = sig;
          window.applyBackendStatePayload(d);
        }
      })
      .catch(function() {})
      .finally(function() {
        _statePollInFlight = false;
      });
  }

  try {
    var workerBlob = new Blob([
      "var cfg = null;" +
      "onmessage = function(e) { if (e && e.data && e.data.origin) cfg = e.data; };" +
      "setInterval(function() {" +
      "  if (cfg && typeof fetch === 'function') {" +
      "    var h = {'Content-Type': 'application/json'};" +
      "    if (cfg.csrf) h['X-CSRF-Token'] = cfg.csrf;" +
      "    fetch(cfg.origin + '/api/heartbeat', {method: 'POST', headers: h, body: '{}'}).catch(function() {});" +
      "  }" +
      "}, 1500);"
    ], {type: "application/javascript"});
    var workerUrl = URL.createObjectURL(workerBlob);
    var hbWorker = new Worker(workerUrl);
    hbWorker.onerror = function() { _workerHeartbeatActive = false; };
    hbWorker.postMessage({origin: window.location.origin, csrf: _csrfToken || ""});
    _workerHeartbeatActive = true;
  } catch (e) {
    _workerHeartbeatActive = false;
  }

  sendHeartbeat();
  setInterval(function() {
    if (!_workerHeartbeatActive) {
      sendHeartbeat();
    }
    pollAutoLoginState();
  }, 1500);

  document.addEventListener("visibilitychange", function() {
    if (!document.hidden) {
      sendHeartbeat();
      if (typeof state !== "undefined" && state.configSummary && state.configSummary.has_steam_cookie) {
        var ttlMs = Math.max(1800, Number(state.priceCacheTtlSec) || 1800) * 1000;
        var lastAt = Number(window.__safLastSyncFinishedAt || 0);
        var syncRunning = Boolean(state.inventorySync && state.inventorySync.inProgress);
        var batchRunning = Boolean(window.__safBatchActive || window.__safRelistActive);
        if (lastAt > 0 && !syncRunning && !batchRunning && (Date.now() - lastAt) >= ttlMs) {
          triggerLivePullRealInventory("incremental", {silent: true});
        }
      }
    }
  });
  window.addEventListener("focus", sendHeartbeat);

  window.addEventListener("pagehide", function() {
    if (navigator.sendBeacon) {
      var payload = JSON.stringify({csrfToken: _csrfToken || ""});
      navigator.sendBeacon("/api/window_closed", new Blob([payload], {type: "application/json"}));
    }
  });

  // 2. Apply backend state payload (including real inventory and empty state)
  window.applyBackendStatePayload = function(data) {
    if (!data || typeof state === "undefined") return;
    var revSeq = _parseStateRevSeq(data.dataRevision);
    if (revSeq >= 0 && revSeq > _lastAppliedStateSeq) {
      _lastAppliedStateSeq = revSeq;
    }
    if (data.dataRevision) {
      window.__safLastStateSig = data.dataRevision;
    }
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
    state.myUnverifiedTotal = data.myUnverifiedTotal || 0;
    state.interruptedRelistCount = Number(data.interruptedRelistCount) || 0;
    state.myStaleTotal = Number(data.myStaleTotal) || 0;
    state.sessionExpired = Boolean(data.sessionExpired);
    state.protectedContextError = data.protectedContextError || "";
    state.connectionStatus = data.connectionStatus || state.connectionStatus;
    state.configSummary = data.configSummary || state.configSummary || {};
    if (data.priceCacheTtlSec !== undefined) {
      state.priceCacheTtlSec = Number(data.priceCacheTtlSec) || 1800;
    }
    if (data.staleRepriceDays !== undefined) {
      state.staleRepriceDays = Number(data.staleRepriceDays) || 3;
      var sdInput = document.getElementById("cfgStaleRepriceDays");
      if (sdInput && document.activeElement !== sdInput) {
        sdInput.value = String(state.staleRepriceDays);
      }
    }
    state.backgroundMarketRefreshing = Boolean(data.backgroundMarketRefreshing);
    var wasInvSyncing = Boolean(state.inventorySync && state.inventorySync.inProgress);
    var nextInvSyncing = Boolean(data.inventorySync && data.inventorySync.inProgress);
    if ((wasInvSyncing && !nextInvSyncing) || (!window.__safLastSyncFinishedAt && data.dataSource === "real" && !nextInvSyncing)) {
      window.__safLastSyncFinishedAt = Date.now();
    }
    var routeEl = document.getElementById("steamRoute");
    if (routeEl) routeEl.textContent = "当前 Steam 连接方式 · " + (state.configSummary.steam_route || "待检测");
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
    // Decouple modal auto-close from background inventorySync.inProgress:
    // only close modalSettings when an actual auto-login flow finishes.
    var wasAutoLoginOnly = Boolean(state.autoLoginOnlyInProgress);
    var nextAutoLoginOnly = data.autoLoginOnlyInProgress !== undefined
      ? Boolean(data.autoLoginOnlyInProgress)
      : Boolean(data.autoLoginInProgress && !(state.inventorySync && state.inventorySync.inProgress));
    state.autoLoginOnlyInProgress = nextAutoLoginOnly;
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
    if (wasAutoLoginOnly && !nextAutoLoginOnly && state.dataSource === "real" && document.getElementById("modalSettings")) {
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
    var proxyEl = document.getElementById("cfgProxy");
    var payload = {
      smart_cookie_paste: (document.getElementById("inputSmartCookiePaste") || {}).value || "",
      steam_login_secure: (document.getElementById("cfgSteamLoginSecure") || {}).value || "",
      session_id: (document.getElementById("cfgSessionId") || {}).value || "",
      proxy_url: (proxyEl || {}).value || "",
      steam_direct: proxyEl ? proxyEl.dataset.direct === "true" : true,
      steam_proxy_fallback: proxyEl ? proxyEl.dataset.strict !== "true" : true,
      remember_login: !!(document.getElementById("chkRememberLogin") || {}).checked
    };
    var staleDaysEl = document.getElementById("cfgStaleRepriceDays");
    if (staleDaysEl) {
      var sd = parseFloat(staleDaysEl.value);
      if (Number.isFinite(sd) && sd > 0) {
        payload.stale_reprice_days = sd;
      }
    }
    // Only include secret fields when non-empty, or pass explicit clear_* flag.
    var secretFieldMap = [
      {elId: "cfgBuffSession", key: "buff_session", clearKey: "clear_buff_session"},
      {elId: "cfgSteamDtKey", key: "steamdt_api_key", clearKey: "clear_steamdt_api_key"},
      {elId: "cfgCsqaqToken", key: "csqaq_api_token", clearKey: "clear_csqaq_api_token"}
    ];
    secretFieldMap.forEach(function(item) {
      var el = document.getElementById(item.elId);
      if (!el) return;
      var val = String(el.value || "").trim();
      if (val) {
        payload[item.key] = val;
      } else if (el.dataset && el.dataset.explicitClear === "true") {
        payload[item.clearKey] = true;
      }
    });
    return payload;
  }

  function saveConfigToBackend() {
    return bridgePostJson("/api/save_config", collectConfigFormPayload()).then(function(res) {
      ["cfgBuffSession", "cfgSteamDtKey", "cfgCsqaqToken"].forEach(function(id) {
        var el = document.getElementById(id);
        if (el && el.dataset) delete el.dataset.explicitClear;
      });
      return res;
    });
  }
  window.saveConfigToBackend = saveConfigToBackend;

  function triggerLivePullRealInventory(mode, options) {
    var opts = options || {};
    var silent = Boolean(opts.silent);
    var syncMode = (mode === "full") ? "full" : ((mode === "smart") ? "smart" : "incremental");
    var hasCookieInput = !!(((document.getElementById("cfgSteamLoginSecure") || {}).value || "").trim() ||
      ((document.getElementById("inputSmartCookiePaste") || {}).value || "").trim());
    var hasSavedCookie = typeof state !== "undefined" && state.configSummary && state.configSummary.has_steam_cookie;
    if (!hasCookieInput && !hasSavedCookie) {
      if (silent) return Promise.resolve();
      var ms = document.getElementById("modalSettings");
      if (ms) ms.classList.remove("hidden");
      if (typeof showToast === "function") showToast("👉 请先登录 Steam 或粘贴 steamLoginSecure 再拉取库存");
      return Promise.resolve();
    }
    if (typeof state !== "undefined" && state.inventorySync && state.inventorySync.inProgress) {
      if (!silent && typeof showToast === "function") showToast("⏳ 正在同步中，请稍候...");
      if (typeof renderAll === "function") renderAll();
      return Promise.resolve();
    }
    if (typeof state !== "undefined") {
      var hasExisting = Array.isArray(state.items) && state.items.some(function(x) { return !x.isMarketWatch; });
      state.inventorySync = {
        state: "fetching_inventory",
        inProgress: true,
        phaseText: syncMode === "full"
          ? "正在全量刷新盘口行情..."
          : "正在按需同步库存、挂单与过期行情...",
        currentIndex: 0,
        totalGroups: 0,
        elapsedSec: 0
      };
      if (!hasExisting) {
        state.lastSyncMessage = state.inventorySync.phaseText;
      }
      if (typeof renderAll === "function") renderAll();
    }
    if (!silent && typeof showToast === "function") {
      if (syncMode === "full") {
        showToast("🔄 正在强制全量刷新全部盘口行情，请稍候...");
      } else if (!(typeof state !== "undefined" && Array.isArray(state.items) && state.items.some(function(x) { return !x.isMarketWatch; }))) {
        showToast("⚡ 正在连接 Steam 加载真实库存...");
      }
    }
    var reqPromise = silent
      ? Promise.resolve()
      : saveConfigToBackend();
    return reqPromise
      .then(function() {
        return bridgePostJson("/api/fetch_inventory", {async_mode: true, mode: syncMode});
      })
      .then(function(res) {
        if (res && res.state) window.applyBackendStatePayload(res.state);
        if (!silent && document.getElementById("modalSettings")) {
          document.getElementById("modalSettings").classList.add("hidden");
        }
      })
      .catch(function(err) {
        var errPayload = err && err.payload;
        if (errPayload && errPayload.state) window.applyBackendStatePayload(errPayload.state);
        if (typeof state !== "undefined" && state.inventorySync) {
          state.inventorySync.inProgress = false;
          state.inventorySync.state = "error";
          state.inventorySync.phaseText = "拉取库存请求异常: " + ((err && err.message) || err);
          if (typeof renderAll === "function") renderAll();
        }
        if (!silent && typeof showToast === "function") {
          showToast("⚠️ 拉取库存失败: " + ((err && err.message) || err));
        }
        if (!silent && document.getElementById("modalSettings")) {
          document.getElementById("modalSettings").classList.remove("hidden");
        }
      });
  }
  window.triggerLivePullRealInventory = triggerLivePullRealInventory;

  function triggerLiveTestConnections() {
    if (typeof showToast === "function") showToast("📡 正在实测四路接口连通性...");
    return saveConfigToBackend()
      .then(function() {
        return bridgePostJson("/api/test_connections", {});
      })
      .then(function(res) {
        if (res && res.state) window.applyBackendStatePayload(res.state);
        var st = (res && res.connectionStatus && res.connectionStatus.steam) || {};
        if (typeof showToast === "function") {
          showToast(st.ok ? ("✅ Steam 接口连通成功: " + st.message) : ("⚠️ Steam 接口未连通: " + (st.message || "")));
        }
      })
      .catch(function(err) {
        if (typeof showToast === "function") showToast("⚠️ 接口诊断异常: " + ((err && err.message) || err));
      });
  }

  window.addEventListener("DOMContentLoaded", function() {
    fetch("/api/state")
      .then(function(r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function(res) {
        if (res && res.ok && res.data) {
          window.applyBackendStatePayload(res.data);
          var cs = res.data.configSummary || {};
          if (typeof window.setSteamProxyForm === "function") {
            window.setSteamProxyForm(cs.proxy_url || "", cs.steam_direct !== false && !cs.proxy_url, cs.steam_proxy_fallback === false);
          }
          if (cs.session_id && document.getElementById("cfgSessionId")) {
            document.getElementById("cfgSessionId").value = cs.session_id;
          }
          if (cs.stale_reprice_days && document.getElementById("cfgStaleRepriceDays")) {
            document.getElementById("cfgStaleRepriceDays").value = String(cs.stale_reprice_days);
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
          triggerLivePullRealInventory("smart");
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
            if (typeof showToast === "function") showToast("⚠️ 配置保存失败: " + ((err && err.message) || err));
          });
      });
    }

    var btnSaveLogin = document.getElementById("btnSaveLoginSession");
    if (btnSaveLogin) {
      btnSaveLogin.addEventListener("click", function() {
        saveConfigToBackend()
          .then(function() {
            return bridgePostJson("/api/save_login_session", {});
          })
          .then(function(res) {
            if (res && res.state) window.applyBackendStatePayload(res.state);
            if (res && res.message && typeof showToast === "function") showToast(res.message);
          })
          .catch(function(err) {
            if (typeof showToast === "function") showToast("⚠️ 保存登录状态失败: " + ((err && err.message) || err));
          });
      });
    }

        var btnClearLogin = document.getElementById("btnClearLoginSession");
    if (btnClearLogin) {
      btnClearLogin.addEventListener("click", function() {
        if (!window.confirm("确定清除已保存的 Steam 登录状态？下次启动需要重新登录。")) return;
        bridgePostJson("/api/clear_login_session", {})
          .then(function(res) {
            ["inputSmartCookiePaste", "cfgSteamLoginSecure", "cfgSessionId", "cfgBuffSession", "inputSteamPassword", "inputSteamGuardCode"].forEach(function(id) {
              var el = document.getElementById(id);
              if (el) el.value = "";
            });
            var chkRem = document.getElementById("chkRememberLogin");
            if (chkRem) chkRem.checked = false;
            var recBanner = document.getElementById("steamRecognizeBanner");
            var recTxt = document.getElementById("steamRecText");
            if (recBanner && recTxt) {
              recBanner.className = "p-3 rounded-xl bg-[#F5F5F7] border border-black/[0.05] flex items-center justify-between";
              recTxt.className = "font-medium text-[#86868B]";
              recTxt.textContent = "等待识别 SteamID...";
            }
            if (res && res.state) window.applyBackendStatePayload(res.state);
            if (res && res.message && typeof showToast === "function") showToast(res.message);
          })
          .catch(function(err) {
            if (typeof showToast === "function") showToast("⚠️ 清除登录状态失败: " + ((err && err.message) || err));
          });
      });
    }

    var btnAutoLogin = document.getElementById("btnStartAutoLogin");
    if (btnAutoLogin) {
      btnAutoLogin.addEventListener("click", function() {
        var u = (document.getElementById("inputSteamUsername") || {}).value || "";
        var p = (document.getElementById("inputSteamPassword") || {}).value || "";
        var g = (document.getElementById("inputSteamGuardCode") || {}).value || "";
        saveConfigToBackend()
          .then(function() {
            return bridgePostJson("/api/auto_login", {username: u, password: p, guardCode: g});
          })
          .then(function(res) {
            if (res && res.state) window.applyBackendStatePayload(res.state);
            if (res && res.message && typeof showToast === "function") showToast(res.message);
          })
          .catch(function(err) {
            if (typeof showToast === "function") showToast("⚠️ 启动自动登录失败: " + ((err && err.message) || err));
          });
      });
    }

    ["btnRunBuffAutoSync", "btnWizardBuffAutoLogin"].forEach(function(id) {
      var el = document.getElementById(id);
      if (el) {
        el.addEventListener("click", function() {
          saveConfigToBackend()
            .then(function() {
              return bridgePostJson("/api/sync_buff", {pastedText: ""});
            })
            .then(function(res) {
              if (res && res.state) window.applyBackendStatePayload(res.state);
              if (res && res.message && typeof showToast === "function") showToast(res.message);
            })
            .catch(function(err) {
              if (typeof showToast === "function") showToast("⚠️ 同步 BUFF 买单失败: " + ((err && err.message) || err));
            });
        });
      }
    });

    var btnParseOrders = document.getElementById("btnParsePastedOrders");
    if (btnParseOrders) {
      btnParseOrders.addEventListener("click", function() {
        var txt = (document.getElementById("txtPasteOrders") || {}).value || "";
        if (txt.trim()) {
          bridgePostJson("/api/sync_buff", {pastedText: txt})
            .then(function(res) {
              if (res && res.state) window.applyBackendStatePayload(res.state);
              if (res && res.message && typeof showToast === "function") showToast(res.message);
            })
            .catch(function(err) {
              if (typeof showToast === "function") showToast("⚠️ 解析 BUFF 账单失败: " + ((err && err.message) || err));
            });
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


# Only the automatic history read gets a request budget. Inventory and manual
# reads on other threads continue to use the client's normal retry policy.
_auto_history_gets_left: ContextVar[Optional[int]] = ContextVar(
    "auto_history_gets_left", default=None
)


class _DesktopSteamClient(SteamClient):
    def request_text(self, url: str, *args: Any, **kwargs: Any) -> str:
        remaining = _auto_history_gets_left.get()
        if remaining is not None:
            if not remaining:
                raise RuntimeError("自动核销不重试")
            _auto_history_gets_left.set(0)
            kwargs["max_retries_override"] = 1
        return super().request_text(url, *args, **kwargs)

    def _trip_sale_history_breaker(self, ssr: bool = False) -> None:
        super()._trip_sale_history_breaker(ssr)
        # max_pages limits pagination, but the client also falls back to SSR
        # after a JSON 429. Keep the breaker and stop before that second GET.
        if _auto_history_gets_left.get() is not None:
            raise RuntimeError("HTTP 429")


logger = logging.getLogger(__name__)


def _finite_number(key: str, raw: Any, *, allow_zero: bool = False) -> float:
    if not valid_target(raw):
        raise ValueError(f"{key} must be a finite number")
    number = float(raw)
    if number < 0 or (not allow_zero and number == 0):
        raise ValueError(f"{key} out of range")
    return number


def _validated_settings(payload: Dict[str, Any]) -> Dict[str, Any]:
    # Validate the entire patch before changing live settings or credentials.
    out = dict(payload)
    for key in ("steam_direct", "steam_proxy_fallback", "remember_login",
                "enable_pyramid", "patrol_enabled"):
        if key in out and not isinstance(out[key], bool):
            raise ValueError(f"{key} must be a JSON boolean")
    for key in ("deadline_urgent_hours", "stale_reprice_days", "price_cache_ttl_sec"):
        if key in out:
            out[key] = _finite_number(key, out[key])
    for key in ("min_price_cny", "min_acceptable_price_cny", "pricing_floor_ratio"):
        if key not in out:
            continue
        if key != "pricing_floor_ratio" and out[key] in (None, ""):
            out[key] = None if key == "min_acceptable_price_cny" else 0.0
        else:
            out[key] = _finite_number(key, out[key], allow_zero=True)
    if "enabled_app_ids" in out:
        apps = out["enabled_app_ids"]
        if not isinstance(apps, list) or not apps:
            raise ValueError("enabled_app_ids must be a nonempty JSON array")
        ids = list(dict.fromkeys(strict_supported_app_id(app) for app in apps))
        if 0 in ids:
            raise ValueError("enabled_app_ids supports only 730 and 570")
        out["enabled_app_ids"] = ids
    return out


class AppleDesktopBackend:
    """
    State & API controller backing the Apple Cupertino Light HTML5/WebView2 UI.
    Tracks heartbeat timestamps so the server stays alive even when msedge.exe
    launcher delegates to a background Edge process and exits immediately.
    """

    AUTO_HISTORY_VERIFY_COOLDOWN_SEC = 300.0

    def __init__(self, config: AppConfig):
        self.config = config
        self.client = _DesktopSteamClient(config)
        self.engine = SmartPricingEngine(config)
        self.purchase_ledger = PurchaseLedger(config.purchase_ledger_file)
        self.listed_ledger = ListedAssetLedger(
            config.listed_assets_file, steam_id=str(config.steam_id or "")
        )
        self.pricing_feedback = PricingFeedback(config.listed_assets_file)
        self.listed_ledger.on_feedback = self._observe_listing_feedback
        self.listed_ledger.on_feedback_plan = self._observe_feedback_plan
        self._trade_queue_lock = threading.RLock()
        self._patrol_active = False
        self.batch_coordinator = BatchSellCoordinator(
            self.client, self.listed_ledger, config
        )
        self.batch_coordinator.on_batch_complete = self._on_batch_sell_complete
        self.batch_coordinator.account_guard = self._current_account_guard
        self.batch_coordinator.current_plan = self._current_batch_sell_plan
        self.batch_coordinator.worker_registry_lock = _BACKGROUND_WORKERS_LOCK
        self.batch_coordinator.shared_start_lock = self._trade_queue_lock
        self.batch_coordinator.on_worker_started = lambda thread: self._register_background_worker(thread)
        self.batch_coordinator.other_running_check = (
            lambda: self._patrol_active or self.batch_relist_coordinator.is_worker_active()
            or self.batch_relist_coordinator.status().get("running")
        )
        self.batch_coordinator.preflight_item_check = self._preflight_batch_sell_item
        self.batch_coordinator.stale_asset_ids_fn = lambda: set(self._stale_fallback_asset_ids)
        self.batch_relist_coordinator = BatchRelistCoordinator(
            self.client, self.listed_ledger, config
        )
        self.batch_relist_coordinator.on_listing_cancelled = self._on_batch_relist_listing_cancelled
        self.batch_relist_coordinator.on_relist_complete = self._on_batch_relist_complete
        self.batch_relist_coordinator.account_guard = self._current_account_guard
        self.batch_relist_coordinator.worker_registry_lock = _BACKGROUND_WORKERS_LOCK
        self.batch_relist_coordinator.shared_start_lock = self._trade_queue_lock
        self.batch_relist_coordinator.on_worker_started = lambda thread: self._register_background_worker(thread)
        self.batch_relist_coordinator.other_running_check = (
            lambda: self._patrol_active or self.batch_coordinator.is_worker_active()
            or self.batch_coordinator.status().get("running")
        )
        self.batch_relist_coordinator.app_id_kwargs_fn = self._app_id_kwargs
        self.batch_relist_coordinator.preflight_entry_check = self._preflight_batch_relist_entry
        self.buff_client = BuffOrderSyncClient(
            ledger=self.purchase_ledger,
            steam_session_id=config.session_id,
            steam_login_secure=config.steam_login_secure,
            buff_session=config.buff_session,
            buff_device_id=config.buff_device_id,
            proxy_url=config.proxy_url,
        )
        self._valuations_lock = threading.RLock()
        self._active_listings_lock = threading.RLock()
        self._active_listings_revision: int = 0
        self._last_real_inventory_synced_at: float = 0.0
        self._account_generation: int = 0
        self._logout_generation: int = 0
        self._stale_fallback_asset_ids: Set[str] = set()
        self.exclusion_file_corrupted: bool = False
        self.exclusion_file_error: str = ""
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
        self._listing_request_lock = threading.Lock()
        self._history_verify_lock = threading.Lock()
        self._last_auto_history_verify_at: float = 0.0
        self._last_feedback_verify_at: float = 0.0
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
        self._tier2_in_progress: bool = False
        self._listing_price_refresh_lock = threading.RLock()
        self._listing_price_refresh_generation: int = 0
        self._listing_price_refresh_thread: Optional[threading.Thread] = None
        self._listing_price_refresh_in_progress: bool = False
        self._item_quote_lock = threading.Lock()
        self._item_quote_inflight: Set[str] = set()
        self.data_source: str = "empty"  # "empty" / "cache" / "real"
        self.last_sync_message: str = "尚未加载真实库存，请点击「拉取真实库存」连接你的 Steam 账号。"
        self.last_diff: Dict[str, Any] = {}
        self.last_patrol_report: Dict[str, Any] = {}
        self._wallet_fee_synced: bool = False
        self._wallet_fee_synced_session: Optional[Tuple[str, str, str]] = None

        # v1.7: mount the previous inventory snapshot before any network call,
        # so the window paints the real list in ~0.05s instead of going blank
        # for minutes.
        self.snapshot_cache = InventorySnapshotCache(
            getattr(config, "inventory_cache_file", "inventory_cache.json"),
            config.steam_id,
        )
        self._restore_fallback_assets()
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
        self.started_at: float = time.monotonic()
        self.last_active_ts: float = time.monotonic()
        self.has_connected: bool = False
        self.close_requested_ts: Optional[float] = None
        self._state_seq: int = 0
        self._state_seq_lock = threading.Lock()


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

    def _restore_fallback_assets(self) -> None:
        self._stale_fallback_asset_ids = {
            aid for ids in self.snapshot_cache.stale_fallback_assets.values() for aid in ids
        }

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
            manual = PersistenceManager.load_manual_buy_costs(self.config.exclusion_file)
            for v in vals:
                self._apply_manual_cost(v, manual)
                v.group.target_sell_by_date = sell_dates.get(v.group.market_hash_name, "")
                self._apply_current_settings_to_valuation(v)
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
        self.last_active_ts = time.monotonic()
        self.has_connected = True
        self.close_requested_ts = None

    def mark_window_closed(self) -> None:
        self.close_requested_ts = time.monotonic()

    def _next_state_seq(self) -> int:
        with self._state_seq_lock:
            self._state_seq += 1
            return self._state_seq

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
            reservation_floor_cny=self.config.reservation_floor(),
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
        for aid, rec in self.listed_ledger.snapshot_entries().items():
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
        cooldown_raw = [
            str(aid)
            for aid in list(getattr(group, "cooldown_asset_ids", []) or [])
        ]
        if cooldown_raw:
            cooldown_effective = sum(1 for aid in cooldown_raw if aid not in locked_ids)
        else:
            cooldown_effective = int(getattr(group, "cooldown_quantity", 0) or 0)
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
            "cooldownQuantity": cooldown_effective,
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
        except Exception as exc:
            self._warn_local_failure("售出后估值重建失败", exc)

        def _delayed_inventory_refresh() -> None:
            try:
                if self.inventory_sync.is_running():
                    return
                self.inventory_sync.start(
                    async_mode=True, sync_buff=False, incremental=True
                )
            except Exception as exc:
                self._warn_local_failure("延迟库存刷新失败", exc)

        timer = threading.Timer(4.0, _delayed_inventory_refresh)
        timer.daemon = True
        timer.start()

    def _current_inventory_asset_ids(self) -> set:
        """Best-known fresh backpack asset ids for ledger reconciliation."""
        ids: set = set()
        with self._valuations_lock:
            vals = list(self.valuations)
            stale_fallback = set(getattr(self, "_stale_fallback_asset_ids", set()) or set())
        for v in vals:
            g = getattr(v, "group", None)
            if g is None:
                continue
            ids.update(str(a) for a in list(getattr(g, "asset_ids", []) or []))
            ids.update(
                str(a) for a in list(getattr(g, "cooldown_asset_ids", []) or [])
            )
        if not ids:
            ids.update(self.snapshot_cache.get_asset_ids_snapshot())
        if stale_fallback:
            ids.difference_update(stale_fallback)
        return ids

    def _current_account_guard(self) -> Tuple[int, str]:
        with self._valuations_lock:
            return (int(self._account_generation), str(self.config.steam_id or ""))

    def _preflight_batch_sell_item(
        self,
        valuation: ItemValuation,
        batch: Any,
        asset_id: str,
        strategy: str,
    ) -> Optional[str]:
        h = valuation.group.market_hash_name
        aid = str(asset_id)
        with self._valuations_lock:
            live_val = next(
                (v for v in self.valuations if v.group.market_hash_name == h
                 and v.group.app_id == valuation.group.app_id
                 and v.group.context_id == valuation.group.context_id),
                None,
            )
            if live_val is None:
                return "饰品已不在当前库存中，发单前复核已跳过"
            if live_val.group.excluded_self_use:
                return "饰品已切换为自用保留，发单前复核已跳过"
            if aid not in {str(a) for a in (live_val.group.asset_ids or [])}:
                return "资产已不在可售背包中，发单前复核已跳过"
            if aid in map(str, live_val.group.cooldown_asset_ids + live_val.group.trade_protected_asset_ids):
                return "资产处于冷却或交易保护中，发单前复核已跳过"
            if aid in self._stale_fallback_asset_ids:
                return "上轮库存拉取不完整（兜底保留资产），刷新前禁止上架"
            if not live_val.trade_quote_is_fresh(self.config.price_cache_ttl_sec):
                return "行情缓存已过期，请刷新盘口后再上架"
            if getattr(live_val, "quote_is_placeholder", False):
                return "缺少真实有效盘口，发单前复核已跳过"
            floor = max(self.config.reservation_floor(), live_val.reservation_floor_cny)
            allowed = live_val.get_active_batches(
                strategy, self.config.enable_pyramid, reservation_floor_cny=floor
            )
            if not any(aid in map(str, b.asset_ids) for b in allowed) or (
                batch is not None and batch.buyer_pays_cny < floor
            ):
                return "已触发防卖飞熔断或低于心理底价，发单前复核已跳过"
            if batch is not None and not any(
                aid in map(str, b.asset_ids)
                and b.seller_receives_cents == batch.seller_receives_cents
                and round(b.buyer_pays_cny * 100) == round(batch.buyer_pays_cny * 100)
                for b in allowed
            ):
                return "报价已变化，请重新预览并确认"
        return None

    @staticmethod
    def _is_real_listing_id(listing_id: str) -> bool:
        lid = str(listing_id or "").strip()
        return bool(lid) and not lid.startswith("confirm_") and not lid.startswith("relisted_")

    def _current_inventory_sync_ts(self) -> float:
        if self.data_source != "real":
            return 0.0
        return float(getattr(self, "_last_real_inventory_synced_at", 0.0) or 0.0)

    def _reset_auth_and_channel_state(self) -> None:
        self._wallet_fee_synced = False
        self._wallet_fee_synced_session = None
        self.client.clear_wallet_currency()
        self.client.last_session_auth_failed = False
        if hasattr(self.client, "reset_usd_to_cny_rate"):
            self.client.reset_usd_to_cny_rate()
        else:
            self.client._usd_to_cny_rate = 0.0
        self.client.reset_market_channel_state()
        self.client.reset_history_channel_state()

    def _ensure_wallet_fee_synced(self) -> None:
        start_acct = self._current_account_guard()
        session = self.client.wallet_session_key()
        if not all(session):
            return
        if self._wallet_fee_synced and self._wallet_fee_synced_session == session:
            return
        try:
            wallet = self.client.fetch_wallet_fee_info()
            with self._valuations_lock:
                if (not isinstance(wallet, dict) or start_acct != self._current_account_guard()
                        or session != self.client.wallet_session_key()):
                    return
                self.client.remember_wallet_currency(session, wallet.get("wallet_currency"))
                if self.client.wallet_trade_error() is None:
                    SteamFeeCalculator.configure_from_wallet_info(wallet)
                    self._wallet_fee_synced = True
                    self._wallet_fee_synced_session = session
        except Exception:
            pass

    def _require_cny_wallet(self) -> Optional[str]:
        self._ensure_wallet_fee_synced()
        return self.client.wallet_trade_error()

    @staticmethod
    def _strict_relist_app_id(raw: Any) -> int:
        return strict_supported_app_id(raw)

    @staticmethod
    def _is_fresh_quote_val(val: Any, price_ttl: float) -> bool:
        if val is None or getattr(val, "quote_is_placeholder", False):
            return False
        raw_ts = getattr(val, "cached_at", None)
        if isinstance(raw_ts, bool) or raw_ts is None:
            return False
        try:
            ts = float(raw_ts)
        except (TypeError, ValueError):
            return False
        age = time.time() - ts
        return math.isfinite(ts) and ts > 0 and 0.0 <= age <= price_ttl

    def _collect_relist_context(
        self,
    ) -> Tuple[List[Any], Dict[Tuple[int, str], ItemValuation]]:
        with self._active_listings_lock:
            listings = list(self.active_market_listings)
        val_by_key: Dict[Tuple[int, str], Tuple[Tuple[int, int, float, int], ItemValuation]] = {}

        floors: Dict[Tuple[int, str], float] = {}

        def _consider(v: ItemValuation, priority: int) -> None:
            g = getattr(v, "group", None)
            if g is None:
                return
            app_id = self._strict_relist_app_id(getattr(g, "app_id", None))
            if app_id == 0:
                return
            key = (app_id, str(g.market_hash_name))
            floors[key] = max(floors.get(key, 0.0), getattr(v, "reservation_floor_cny", 0.0))
            try:
                cached_at = float(getattr(v, "cached_at", 0.0) or 0.0)
            except (TypeError, ValueError):
                cached_at = 0.0
            valid_ts = 1 if (math.isfinite(cached_at) and cached_at > 0) else 0
            is_real = 0 if getattr(v, "quote_is_placeholder", False) else 1
            score = (is_real, valid_ts, cached_at if valid_ts else 0.0, priority)
            cur = val_by_key.get(key)
            if cur is None or score > cur[0]:
                val_by_key[key] = (score, v)

        with self._valuations_lock:
            for v in self.market_watch_valuations.values():
                if (v.quote_source == "orderbook" and not v.watch_is_display_only
                        and not v.quote_is_placeholder):
                    _consider(v, 1)
            for v in self.my_listing_valuations.values():
                _consider(v, 2)
            for v in self.valuations:
                _consider(v, 3)
                # A newer watch quote cannot lift an inventory safety lock.
                if getattr(v.group, "excluded_self_use", False) or v.halted_by_circuit_breaker:
                    key = (v.group.app_id, v.group.market_hash_name)
                    if key in val_by_key:
                        val_by_key[key] = (val_by_key[key][0], v)
            for key, (score, selected) in val_by_key.items():
                if floors[key] > getattr(selected, "reservation_floor_cny", 0.0):
                    selected = copy.copy(selected)
                    selected.reservation_floor_cny = floors[key]
                    self._apply_current_settings_to_valuation(selected)
                    val_by_key[key] = (score, selected)
        return listings, {k: tup[1] for k, tup in val_by_key.items()}

    def _preflight_batch_relist_entry(
        self, entry: Any
    ) -> Tuple[bool, Optional[Any], str]:
        if entry.action == "cancel_only":
            return True, entry, ""
        listings, val_map = self._collect_relist_context()
        live_listing = next(
            (
                x
                for x in listings
                if str(getattr(x, "listing_id", "") or "").strip() == entry.listing_id
            ),
            None,
        )
        if live_listing is None:
            return False, None, "挂单已不存在或已撤回，已跳过"
        key = (int(entry.app_id), entry.market_hash_name)
        live_val = val_map.get(key)
        reason = self.batch_relist_coordinator.exclusion_reason(entry.market_hash_name, live_val)
        if reason:
            return False, None, reason
        price_ttl = float(getattr(self.config, "price_cache_ttl_sec", 1800) or 1800)
        if live_val is not None and not self._is_fresh_quote_val(live_val, price_ttl):
            rep = self.refresh_item_quote_if_stale(
                entry.market_hash_name, app_id=entry.app_id, force=True
            )
            if not rep.get("refreshed"):
                return False, None, "盘口已过期或缺少有效时间戳且刷新失败，已跳过以保留原挂单"
            listings, val_map = self._collect_relist_context()
            live_listing = next(
                (
                    x
                    for x in listings
                    if str(getattr(x, "listing_id", "") or "").strip() == entry.listing_id
                ),
                None,
            )
            if live_listing is None:
                return False, None, "挂单已不存在或已撤回，已跳过"
            live_val = val_map.get(key)
            if not self._is_fresh_quote_val(live_val, price_ttl):
                return False, None, "盘口刷新后仍无有效新鲜时间戳，已跳过以保留原挂单"
        mode = str(getattr(entry, "source_mode", "") or "targeted")
        re_entry, skip_key = self.batch_relist_coordinator.evaluate_listing_action(
            live_listing,
            live_val,
            mode=mode,
            action=entry.action,
            target_buyer_cny=entry.new_buyer_cny if entry.action == "reprice_custom" else 0.0,
        )
        if re_entry is not None and (
            re_entry.asset_id != entry.asset_id or re_entry.app_id != entry.app_id
            or re_entry.market_hash_name != entry.market_hash_name
        ):
            return False, None, "挂单资产已变化，已跳过"
        if re_entry is None:
            reason_map = {
                "selfUse": "已设为自用，已跳过",
                "exclusionCorrupted": "自用记忆损坏，已跳过",
                "pumpHalted": "执行前复核触发防卖飞熔断，已保留原挂单",
                "belowFloor": "执行前复核新价低于心理底价，已保留原挂单",
                "missingQuote": "执行前复核缺少真实有效盘口，已保留原挂单",
                "alreadyOptimal": "执行前复核最新价格已无需下调，已保留原挂单",
                "unactionable": "执行前复核挂单状态不可重挂，已跳过",
            }
            return False, None, reason_map.get(skip_key, "执行前复核未通过，已跳过")
        return True, re_entry, ""

    def _on_batch_relist_listing_cancelled(self, listing_id: str) -> None:
        lid = str(listing_id or "")
        with self._active_listings_lock:
            self.active_market_listings = [
                x for x in self.active_market_listings
                if str(getattr(x, "listing_id", "")) != lid
            ]
            self._active_listings_revision += 1

    def _warn_local_failure(self, operation: str, exc: Optional[Exception] = None) -> None:
        self._last_local_warning = f"{operation} ({type(exc).__name__})" if exc else operation
        logger.warning(self._last_local_warning)

    def _on_batch_relist_complete(self, snapshot: Dict[str, Any]) -> None:
        summary = (snapshot or {}).get("summary", {}) or {}
        if int(summary.get("cancelled", 0) or 0) <= 0 and int(summary.get("repriced", 0) or 0) <= 0:
            return
        with self._active_listings_lock:
            snapshot_copy = list(self.active_market_listings)
        try:
            self.snapshot_cache.steam_id = self.config.steam_id
            self.snapshot_cache.save_active_listings(snapshot_copy)
        except Exception as exc:
            self._warn_local_failure("重挂快照保存失败", exc)
        try:
            self._rebuild_my_listing_valuations_from_sources(fetch_market_metrics=False)
        except Exception as exc:
            self._warn_local_failure("重挂估值重建失败", exc)

    @staticmethod
    def _relist_args(payload: Dict[str, Any]) -> Dict[str, Any]:
        if "listingIds" in payload:
            raw_ids = payload["listingIds"]
            if not isinstance(raw_ids, list):
                raise ValueError("listingIds must be a JSON array")
            listing_ids: Optional[List[str]] = list(raw_ids)
        else:
            listing_ids = None
        tgt = _finite_number("targetBuyerCny", payload.get("targetBuyerCny", 0.0), allow_zero=True)
        return {
            "mode": str(payload.get("mode") or "recommended"),
            "hash_name": str(payload.get("hashName") or "").strip(),
            "listing_ids": listing_ids,
            "action": str(payload.get("action") or ""),
            "target_buyer_cny": tgt,
        }

    def preview_batch_relist(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.touch_heartbeat()
        if not valid_target(payload.get("targetBuyerCny", 0.0)):
            return {"ok": False, "message": "目标价格无效"}
        account = self._current_account_guard()
        args = self._relist_args(payload)
        listings, val_by_hash = self._collect_relist_context()
        return self.batch_relist_coordinator.preview(
            listings, val_by_hash, expected_account=account, **args
        )

    def start_batch_relist(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.touch_heartbeat()
        if not valid_target(payload.get("targetBuyerCny", 0.0)):
            return self.batch_relist_coordinator.reject_start("目标价格无效")
        args = self._relist_args(payload)
        account = self._current_account_guard()
        plan_id = payload.get("planId", "")
        if args["mode"] in GLOBAL_MODES and (not isinstance(plan_id, str) or not plan_id.strip()):
            return self.batch_relist_coordinator.reject_start(PREVIEW_REQUIRED)
        if not isinstance(plan_id, str) or (plan_id and self.batch_relist_coordinator.bound_preview(
            plan_id, account, args["mode"], args["action"], args["target_buyer_cny"]
        ) is None):
            return self.batch_relist_coordinator.reject_start(PLAN_EXPIRED)
        wallet_error = self._require_cny_wallet()
        if wallet_error:
            return self.batch_relist_coordinator.reject_start(wallet_error)
        listings, val_by_hash = self._collect_relist_context()
        if args["mode"] == "targeted" and (
            args["listing_ids"] is None or len(args["listing_ids"]) > 0
        ):
            wanted = set(str(x) for x in (args["listing_ids"] or []))
            has_candidate = any(
                x.market_hash_name == args["hash_name"]
                and (not wanted or str(x.listing_id) in wanted)
                for x in listings
            )
            if not has_candidate and self.config.steam_login_secure and self.config.session_id:
                with self._active_listings_lock:
                    revision = self._active_listings_revision
                try:
                    with self._listing_request_lock:
                        result = self._fetch_listings_locked()
                        if not result.complete or result.rate_limited or result.error:
                            return {"ok": False, "message": result.error or "挂单拉取不完整，请刷新后重试"}
                        with self._valuations_lock, self._active_listings_lock:
                            if (account != self._current_account_guard()
                                    or revision != self._active_listings_revision):
                                return {"ok": False, "message": "账号或挂单已变化，请重新预览"}
                            self.active_market_listings = list(result.listings)
                            self._active_listings_revision += 1
                    listings, val_by_hash = self._collect_relist_context()
                except Exception as exc:
                    return {"ok": False, "message": f"读取在售挂单失败: {exc}"}
        return self.batch_relist_coordinator.start(
            listings,
            val_by_hash,
            async_mode=bool(payload.get("async_mode", False)),
            plan_id=plan_id,
            expected_account=account,
            **args,
        )

    def _current_batch_sell_plan(self):
        with self._valuations_lock:
            strategy = self.config.strategy
            pyramid = self.config.enable_pyramid
            plan, skipped = self.batch_coordinator.build_plan(self.valuations, strategy, pyramid)
            # A live inventory replacement or edit must not alter an enqueued payload.
            frozen = []
            for valuation, batch, asset_id in plan:
                sent = copy.copy(valuation)
                sent.group = copy.copy(valuation.group)
                frozen.append((sent, copy.copy(batch), asset_id))
            return strategy, pyramid, frozen, skipped

    def preview_batch_sell(self) -> Dict[str, Any]:
        self.touch_heartbeat()
        wallet_error = self._require_cny_wallet()
        if wallet_error:
            return {"ok": False, "message": wallet_error}
        return self.batch_coordinator.preview()

    def start_batch_sell(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.touch_heartbeat()
        plan_id = payload.get("planId")
        if not isinstance(plan_id, str) or not plan_id:
            return {"ok": False, "message": "请先预览并确认上架方案"}
        account = self._current_account_guard()
        wallet_error = self._require_cny_wallet()
        if wallet_error:
            return {"ok": False, "message": wallet_error}
        return self.batch_coordinator.start(
            [], plan_id=plan_id, expected_account=account,
            async_mode=bool(payload.get("async_mode", False)),
        )


    def run_deadline_and_pump_patrol(
        self, relist_after_cancel: bool = True, now: Optional[dt.datetime] = None
    ) -> Dict[str, Any]:
        self.touch_heartbeat()
        account = self._current_account_guard()
        with self._trade_queue_lock:
            if self._patrol_active or any(c.is_worker_active() or c.status().get("running") for c in (
                self.batch_coordinator, self.batch_relist_coordinator
            )):
                return self._patrol_error("批量交易正在运行，请稍后重试")
            if self.listed_ledger.load_corrupted:
                return self._patrol_error("挂单台账已损坏，已暂停操作")
            self._patrol_active = True
        try:
            return self._run_patrol(account, relist_after_cancel, now)
        finally:
            with self._trade_queue_lock:
                self._patrol_active = False

    @staticmethod
    def _patrol_error(message: str) -> Dict[str, Any]:
        return {"ok": False, "inspected": 0, "cancelled": 0, "repriced": 0,
                "actions": [], "message": message}

    def _run_patrol(
        self, account: Tuple[int, str], relist_after_cancel: bool, now: Optional[dt.datetime]
    ) -> Dict[str, Any]:
        sid = account[1]
        if now is None:
            now_local = dt.datetime.now()
            now_utc = dt.datetime.utcnow()
        elif now.tzinfo is not None:
            now_utc = now.astimezone(dt.timezone.utc).replace(tzinfo=None)
            now_local = now.astimezone().replace(tzinfo=None)
        else:
            now_local = now
            now_utc = now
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
        wallet_error = self._require_cny_wallet()
        if wallet_error:
            return self._patrol_error(wallet_error)
        try:
            with self._listing_request_lock:
                fetched = self._fetch_listings_locked()
            if account != self._current_account_guard():
                return self._patrol_error("账号已切换，巡检已停止")
            if not fetched.complete or fetched.error or fetched.rate_limited:
                return self._patrol_error(fetched.error or "挂单拉取不完整，巡检已停止")
            active_listings = fetched.listings
            _, vals = self._collect_relist_context()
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
        inspected_cnt = 0
        cancelled_cnt = 0
        cancelled_lids: Set[str] = set()
        repriced_cnt = 0
        pending_confirmation_cnt = 0
        urgent_h = float(getattr(self.config, "deadline_urgent_hours", 36.0) or 36.0)
        stale_days = float(getattr(self.config, "stale_reprice_days", 3.0) or 3.0)
        strategy = str(getattr(self.config, "strategy", "T1") or "T1").upper()
        relist_days = stale_days

        def live_quote(app_id, name):
            _, current = self._collect_relist_context()
            value = current.get((app_id, name))
            if (value is None
                    or not ItemValuation.live_quote(value, self.config.price_cache_ttl_sec)
                    or self.batch_relist_coordinator.exclusion_reason(name, value)):
                return None
            floor = max(self.config.reservation_floor(), float(getattr(value, "reservation_floor_cny", 0.0) or 0.0))
            return value if value.metrics.ask1_cny >= floor else None

        journal_skips = 0
        unknown_count = 0
        paused = False

        feedback_run = new_run()
        for listing in active_listings:
            if str(getattr(listing, "status", "listed") or "listed") != "listed":
                continue
            if not self._is_real_listing_id(getattr(listing, "listing_id", "")):
                continue
            inspected_cnt += 1
            item_app_id = self._strict_relist_app_id(listing.app_id)
            if not item_app_id:
                continue
            val = vals.get((item_app_id, listing.market_hash_name))
            res_cny = self.config.reservation_floor()
            if val:
                res_cny = max(res_cny, float(getattr(val, "reservation_floor_cny", 0.0) or 0.0))
            is_pump = bool(val and val.halted_by_circuit_breaker)
            val_ask1 = (
                float(val.metrics.ask1_cny)
                if (val and not getattr(val, "quote_is_placeholder", False) and val.metrics.ask1_cny > 0)
                else 0.0
            )
            ask1 = float(
                val_ask1
                if val_ask1 > 0
                else (getattr(listing, "market_low_cny", 0.0) or 0.0)
            )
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
                relist_after_days=relist_days,
                now=now_local,
                now_utc=now_utc,
                deadline_dt=dl_dt,
                listed_buyer_cny=listing.buyer_pays_cny,
                current_ask1_cny=ask1,
                daily_volume_7d=d_vol,
                urgent_hours=urgent_h,
                regime=(val.metrics.regime if val else ""),
                strategy=strategy,
                vwap_7d_cny=float(val.metrics.vwap_7d if val else 0.0),
                t14_buyer_cny=float(val.t14_buyer_cny if val else 0.0),
            )
            if not should_cancel:
                continue

            excluded = self.batch_relist_coordinator.exclusion_reason(listing.market_hash_name, val)
            protective = is_pump or "临期" in reason or bool(val is not None and getattr(val, "below_reservation_price", False))
            # An expired listing without any price can only be withdrawn.
            protective = protective or ("已挂单" in reason and ask1 <= 0 and val is None)
            live_v = live_quote(item_app_id, listing.market_hash_name) if val is not None else None
            can_replace = bool(listing.asset_id and not excluded and live_v is not None
                               and live_v.metrics.ask1_cny == ask1)
            if not protective and not can_replace:
                continue
            if can_replace:
                val = live_v
                res_cny = max(res_cny, float(getattr(val, "reservation_floor_cny", 0.0) or 0.0))
            precomputed_stale_buyer = 0.0
            if relist_after_cancel and can_replace and "已挂单" in reason:
                l_at = getattr(listing, "listed_at", None)
                if l_at is not None:
                    l_utc = (
                        l_at.astimezone(dt.timezone.utc).replace(tzinfo=None)
                        if l_at.tzinfo is not None
                        else l_at
                    )
                    age_h = max(0.0, (now_utc - l_utc).total_seconds() / 3600.0)
                else:
                    age_h = None
                stale_plan = compute_stale_markdown_plan(
                    listed_buyer_cny=float(listing.buyer_pays_cny or 0.0),
                    age_hours=age_h,
                    current_ask1_cny=ask1,
                    current_bid1_cny=float(val.metrics.bid1_cny or 0.0) if val is not None else 0.0,
                    t1_buyer_cny=float(val.t1_buyer_cny or 0.0) if val is not None else 0.0,
                    daily_volume_7d=d_vol,
                    stale_days=relist_days,
                    unit_buy_cost_cny=float(val.effective_cost_cny or val.group.unit_buy_cost_cny or 0.0) if val is not None else 0.0,
                    reservation_floor_cny=res_cny,
                    is_pump=is_pump,
                    quote_is_placeholder=(
                        bool(getattr(val, "quote_is_placeholder", False))
                        if val is not None
                        else (ask1 <= 0)
                    ),
                )
                if not stale_plan.get("should_reprice") or stale_plan.get("suggested_buyer_cny", 0.0) <= 0:
                    continue
                precomputed_stale_buyer = float(stale_plan["suggested_buyer_cny"])

            should_relist = relist_after_cancel and can_replace and not is_pump
            if should_relist:
                undercut = max(
                    SteamFeeCalculator.min_buyer_cny(),
                    round((ask1 or listing.buyer_pays_cny) - 0.01, 2),
                )
                skip_relist = False
                cand_buyer = undercut
                if val is not None:
                    if val.below_reservation_price or (
                        res_cny and res_cny > 0 and ask1 > 0 and ask1 < res_cny
                    ):
                        skip_relist = True
                    elif dl_dt is not None and "临期" in reason:
                        self.engine.recompute_deadline_for_valuation(val, now=now_local)
                        # Keep the deadline engine's fee-aware limit. Subtracting
                        # another cent here can jump multiple wallet steps.
                        ask_ceiling = SteamFeeCalculator.attainable_buyer_at_least(round(ask1 * 100)) / 100
                        cand_buyer = min(val.deadline_buyer_cny, ask_ceiling)
                        if cand_buyer <= 0 or val.deadline_below_reservation:
                            skip_relist = True
                            cand_buyer = ask1
                    elif "阴跌" in reason or "大跌" in reason:
                        cand_buyer = (
                            min(val.t1_buyer_cny, undercut)
                            if val.t1_buyer_cny > 0
                            else undercut
                        )
                    elif "已挂单" in reason:
                        if precomputed_stale_buyer > 0:
                            cand_buyer = precomputed_stale_buyer
                        else:
                            skip_relist = True
                    else:
                        cand_buyer = (
                            min(val.t1_buyer_cny, ask1)
                            if (val.t1_buyer_cny > 0 and ask1 > 0)
                            else undercut
                        )

                s_cents, _s_yuan, b_yuan = SteamFeeCalculator.buyer_yuan_to_seller(cand_buyer)
                if skip_relist or b_yuan < res_cny:
                    should_relist = False
                if not protective and not should_relist:
                    continue

            if should_relist:
                current = live_quote(item_app_id, listing.market_hash_name)
                if (current is None or current.metrics.ask1_cny != ask1
                        or b_yuan < max(self.config.reservation_floor(), float(getattr(current, "reservation_floor_cny", 0.0) or 0.0))):
                    if not protective:
                        continue
                    should_relist = False
            if account != self._current_account_guard():
                break
            if self.listed_ledger.has_unresolved_relist_journal(listing.asset_id, sid):
                journal_skips += 1
                continue
            cancel_res = _cancel_listing_structured(self.client, listing.listing_id)
            ok_c, msg_c = cancel_res.ok, cancel_res.message
            if cancel_res.outcome_unknown:
                unknown_count += 1
                if listing.asset_id:
                    self.listed_ledger.mark_unverified(
                        listing.asset_id, listing.market_hash_name, 0, listing.buyer_pays_cny, msg_c,
                        listing_id=listing.listing_id, source="cancel_outcome_unknown",
                        steam_id=sid, app_id=item_app_id,
                    )
            paused = cancel_res.rate_limited or cancel_res.session_expired
            action_row: Dict[str, Any] = {
                "listingId": listing.listing_id,
                "assetId": listing.asset_id,
                "hashName": listing.market_hash_name,
                "oldBuyerCny": listing.buyer_pays_cny,
                "cancelled": ok_c,
                "outcomeUnknown": cancel_res.outcome_unknown,
                "needsReconciliation": cancel_res.outcome_unknown,
                "reason": reason,
                "repriced": False,
                "requiresConfirmation": False,
                "newBuyerCny": 0.0,
                "newSellerCents": 0,
                "message": msg_c,
            }
            if ok_c:
                cancelled_cnt += 1
                cancelled_lids.add(str(listing.listing_id))
                if listing.asset_id:
                    self.listed_ledger.mark_cancelled(
                        listing.asset_id, listing.market_hash_name, reason,
                        steam_id=sid, app_id=item_app_id,
                    )
                if should_relist:
                    _, live_raw_map = self._collect_relist_context()
                    live_raw_val = live_raw_map.get((item_app_id, listing.market_hash_name))
                    live = live_quote(item_app_id, listing.market_hash_name)
                    if excluded or self.batch_relist_coordinator.exclusion_reason(listing.market_hash_name, live_raw_val or val):
                        action_row["message"] = "已撤单，自用保留或自用记忆损坏，暂停自动重挂"
                    elif self.listed_ledger.has_unresolved_relist_journal(listing.asset_id, sid):
                        journal_skips += 1
                        action_row["message"] = "存在未核对的重挂记录，已停止补挂"
                    elif (live is None or live.metrics.ask1_cny != ask1
                          or b_yuan < max(res_cny, self.config.reservation_floor(), float(getattr(live, "reservation_floor_cny", 0.0) or 0.0))):
                        action_row["message"] = "已撤单，触发价格保护或缺少实时卖一，暂停自动重挂"
                    elif account != self._current_account_guard():
                        action_row["message"] = "账号已切换，已停止重挂"
                    else:
                        context = submission(feedback_run, "patrol", deadline=raw_dl)
                        try:
                            sell_res = self.client.sell_item_structured(
                                asset_id=listing.asset_id,
                                seller_cents=s_cents,
                                market_hash_name=listing.market_hash_name,
                                buyer_cny=b_yuan,
                                **self._app_id_kwargs(item_app_id),
                            )
                            if not isinstance(sell_res, SellResult):
                                raise ValueError("重挂响应结构异常")
                        except Exception as sell_exc:
                            sell_res = SellResult(
                                asset_id=listing.asset_id,
                                market_hash_name=listing.market_hash_name,
                                success=False,
                                outcome_unknown=True,
                                message=f"巡检重挂异常（结果未知，已锁定待核对）: {sell_exc}",
                                seller_cents=s_cents,
                                buyer_cny=b_yuan,
                            )
                        paused = bool(getattr(sell_res, "rate_limited", False))
                        action_row["newBuyerCny"] = b_yuan
                        action_row["newSellerCents"] = s_cents
                        if sell_res.success and not sell_res.outcome_unknown:
                            repriced_cnt += 1
                            action_row["repriced"] = True
                            if sell_res.requires_confirmation:
                                pending_confirmation_cnt += 1
                                action_row["requiresConfirmation"] = True
                                action_row["message"] = (
                                    f"已撤单并按 ¥{b_yuan:.2f} 重挂操作成功，待手机 Steam App 确认"
                                )
                                self.listed_ledger.mark_pending(
                                    listing.asset_id,
                                    listing.market_hash_name,
                                    s_cents,
                                    b_yuan,
                                    sell_res.message, submission=context, steam_id=sid, app_id=item_app_id,
                                )
                            else:
                                action_row["message"] = (
                                    f"已主动撤单并改挂 ¥{b_yuan:.2f} ({sell_res.message})"
                                )
                                self.listed_ledger.mark_listed(
                                    listing.asset_id,
                                    listing.market_hash_name,
                                    s_cents,
                                    b_yuan,
                                    sell_res.message, submission=context, steam_id=sid, app_id=item_app_id,
                                )
                        elif getattr(sell_res, "outcome_unknown", False):
                            # Patrol itself completed, but the replacement still needs reconciliation.
                            action_row.update(outcomeUnknown=True, needsReconciliation=True)
                            action_row["message"] = f"已撤单，重挂结果未知已锁定待核对: {sell_res.message}"
                            self.listed_ledger.mark_unverified(
                                listing.asset_id,
                                listing.market_hash_name,
                                s_cents,
                                b_yuan,
                                sell_res.message,
                                source="patrol_relist_unknown", submission=context, steam_id=sid, app_id=item_app_id,
                            )
                        else:
                            action_row["message"] = f"已撤单，重挂失败: {sell_res.message}"
            actions.append(action_row)
            if paused:
                break

        self._publish_cancelled_listings(cancelled_lids, account)

        summary_msg = (
            f"巡检完成：共检查 {inspected_cnt} 笔在售挂单，"
            f"主动撤下 {cancelled_cnt} 笔，自动改价重挂 {repriced_cnt} 笔"
        )
        if pending_confirmation_cnt > 0:
            summary_msg += f"（其中 {pending_confirmation_cnt} 笔重挂操作成功，待手机 Steam App 确认）"
        if paused:
            summary_msg += "，交易已暂停，请检查限流或登录状态"
        if unknown_count:
            summary_msg += f"，{unknown_count} 件交易结果未知，需核对"
        if journal_skips:
            summary_msg += f"，{journal_skips} 件存在未核对的重挂记录，已跳过"
        report = {
            "ok": not paused and not unknown_count and not journal_skips,
            "needsReconciliation": sum(bool(row["needsReconciliation"]) for row in actions),
            "inspected": inspected_cnt,
            "cancelled": cancelled_cnt,
            "repriced": repriced_cnt,
            "pendingConfirmation": pending_confirmation_cnt,
            "requiresConfirmation": pending_confirmation_cnt > 0,
            "message": summary_msg,
            "actions": actions,
        }
        with self._valuations_lock:
            if account != self._current_account_guard():
                report.update(ok=False, message="账号已切换，巡检已停止")
            else:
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

    def _publish_cancelled_listings(self, cancelled_lids: Set[str], account: Tuple[int, str]) -> None:
        if not cancelled_lids:
            return
        with self._valuations_lock, self._active_listings_lock:
            if account != self._current_account_guard():
                return
            self.active_market_listings = [
                x for x in self.active_market_listings
                if str(getattr(x, "listing_id", "")) not in cancelled_lids
            ]
            self._active_listings_revision += 1
            try:
                self.snapshot_cache.steam_id = account[1]
                self.snapshot_cache.save_active_listings(list(self.active_market_listings))
            except Exception as exc:
                self._warn_local_failure("撤单快照保存失败", exc)
        self._rebuild_my_listing_valuations_from_sources(fetch_market_metrics=False)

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
        if not str(self.config.steam_id or "").strip():
            return by_hash
        seen_asset_ids: set = set()
        seen_listing_ids: set = set()
        now_ts = time.time()

        with self._active_listings_lock:
            current_active_copy = list(self.active_market_listings)
        for act in current_active_copy:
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
            listed_at_dt = getattr(act, "listed_at", None)
            listed_at_ts = 0.0
            listed_at_estimated = False
            if listed_at_dt is not None:
                try:
                    utc_dt = (
                        listed_at_dt.astimezone(dt.timezone.utc)
                        if listed_at_dt.tzinfo is not None
                        else listed_at_dt.replace(tzinfo=dt.timezone.utc)
                    )
                    listed_at_ts = float(utc_dt.timestamp())
                except Exception:
                    listed_at_ts = 0.0
            if listed_at_ts <= 0 and aid:
                rec = self.listed_ledger.get_entry_copy(aid)
                listed_at_ts = ledger_listing_timestamp(rec, lid)
                listed_at_estimated = listed_at_ts > 0
            age_hours = max(0.0, (now_ts - listed_at_ts) / 3600.0) if listed_at_ts > 0 else None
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
                    "listedAtTs": listed_at_ts,
                    "ageHours": round(age_hours, 2) if age_hours is not None else None,
                    "ageDays": round(age_hours / 24.0, 2) if age_hours is not None else None,
                    "listedAtEstimated": listed_at_estimated,
                }
            )

        raw_map = self.listed_ledger.snapshot_entries()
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
            listed_at_ts = float(rec.get("listed_at") or 0.0)
            age_hours = max(0.0, (now_ts - listed_at_ts) / 3600.0) if listed_at_ts > 0 else None
            by_hash.setdefault(h, []).append(
                {
                    "listingId": str(rec.get("listing_id") or ""),
                    "assetId": aid,
                    "appId": strict_supported_app_id(rec.get("app_id")),
                    "hashName": h,
                    "cnName": h,
                    "buyerCny": buyer_cny,
                    "sellerNetCny": seller_cny,
                    "status": r_status,
                    "listedAtTs": listed_at_ts,
                    "ageHours": round(age_hours, 2) if age_hours is not None else None,
                    "ageDays": round(age_hours / 24.0, 2) if age_hours is not None else None,
                    "listedAtEstimated": True,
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
        *,
        bid1_cny: float = 0.0,
        daily_volume_7d: float = 0.0,
        unit_buy_cost_cny: float = 0.0,
        is_pump: bool = False,
        quote_is_placeholder: bool = False,
    ) -> Dict[str, Any]:
        """Builds detailed breakdown of the user's own active market listings for `hash_name`."""
        by_hash = by_hash_cache if by_hash_cache is not None else self._collect_my_listings_by_hash()
        entries = by_hash.get(hash_name) or []
        stale_days = max(0.5, float(getattr(self.config, "stale_reprice_days", 3.0) or 3.0))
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
                "myMaxAgeHours": None,
                "myMaxAgeDays": None,
                "myMaxAgeText": "",
                "myAgeEstimated": False,
                "myStaleCount": 0,
                "myStaleStage": "normal",
                "myStaleListingIds": [],
                "myStaleSuggestedBuyerCny": 0.0,
                "staleThresholdDays": stale_days,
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
                    "_ages": [],
                }
            tier_groups[key]["count"] += 1
            lid_str = str(e.get("listingId") or "")
            if lid_str:
                tier_groups[key]["listingIds"].append(lid_str)
            if e.get("assetId"):
                tier_groups[key]["assetIds"].append(str(e["assetId"]))
            if e.get("ageHours") is not None:
                tier_groups[key]["_ages"].append(
                    (
                        float(e["ageHours"]),
                        bool(e.get("listedAtEstimated", False)),
                        lid_str,
                    )
                )

        tiers_out: List[Dict[str, Any]] = []
        overpriced_cnt = 0
        ask1 = float(current_ask1_cny or 0.0)
        t1 = float(t1_buyer_cny or ask1 or 0.0)
        vwap = float(vwap_7d_cny or ask1 or 0.0)
        res_cny = (
            self.config.min_acceptable_price_cny
            if self.config.min_acceptable_price_cny is not None
            else self.config.min_price_cny
        )
        anchor = max(t1, ask1)
        premium_cap = round(anchor * 1.05, 2)
        high_gap = max(0.05, round(ask1 * 0.05, 2))
        stale_hours_threshold = stale_days * 24.0
        item_max_age_h: Optional[float] = None
        item_max_age_est = False
        item_stale_cnt = 0
        item_stale_stage = "normal"
        item_stale_lids: List[str] = []
        item_stale_suggested_buyer = 0.0
        for (b_cny, st), tg in sorted(tier_groups.items(), key=lambda x: x[0][0]):
            ages_list = tg.pop("_ages", [])
            max_age_h: Optional[float] = None
            min_age_h: Optional[float] = None
            max_age_est = False
            stale_lids_tier: List[str] = []
            stale_cnt_tier = 0
            if ages_list:
                oldest = max(ages_list, key=lambda x: x[0])
                youngest = min(ages_list, key=lambda x: x[0])
                max_age_h = round(oldest[0], 2)
                min_age_h = round(youngest[0], 2)
                max_age_est = bool(oldest[1])
                for a_h, _a_est, a_lid in ages_list:
                    if a_h >= stale_hours_threshold:
                        stale_cnt_tier += 1
                        if a_lid and self._is_real_listing_id(a_lid):
                            stale_lids_tier.append(a_lid)
            age_text = format_listing_age_cn(max_age_h, estimated=max_age_est) if max_age_h is not None else ""
            if st == ListedAssetLedger.STATUS_LISTED and max_age_h is not None:
                if item_max_age_h is None or max_age_h > item_max_age_h:
                    item_max_age_h = max_age_h
                    item_max_age_est = max_age_est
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
                diag = "⚠️ 尚未确认在售或退回背包，核对前暂不重复上架"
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
            stale_plan: Dict[str, Any] = {
                "is_stale": False,
                "stage": "normal",
                "should_reprice": False,
                "suggested_buyer_cny": 0.0,
                "suggested_seller_net_cny": 0.0,
                "net_delta_cny": 0.0,
                "current_discount_10": 0.0,
                "suggested_discount_10": 0.0,
                "blocked_by_floor": False,
                "blocked_reason": "",
                "reason": "",
            }
            suggestions: List[float] = []
            blocked_cnt_tier = 0
            actionable_lids_tier: List[str] = []
            if st == ListedAssetLedger.STATUS_LISTED and stale_cnt_tier:
                representative_age = -1.0
                best_actionable_age = -1.0
                best_actionable_plan = None
                for age, _, listing_id in ages_list:
                    if age < stale_hours_threshold:
                        continue
                    plan = compute_stale_markdown_plan(
                        listed_buyer_cny=b_cny,
                        age_hours=age,
                        current_ask1_cny=ask1,
                        current_bid1_cny=float(bid1_cny or 0.0),
                        t1_buyer_cny=t1,
                        daily_volume_7d=float(daily_volume_7d or 0.0),
                        stale_days=stale_days,
                        unit_buy_cost_cny=float(unit_buy_cost_cny or 0.0),
                        reservation_floor_cny=res_cny,
                        is_pump=is_pump,
                        quote_is_placeholder=quote_is_placeholder,
                    )
                    if age > representative_age:
                        representative_age, stale_plan = age, plan
                    if plan.get("should_reprice"):
                        if age > best_actionable_age:
                            best_actionable_age, best_actionable_plan = age, plan
                        price = float(plan["suggested_buyer_cny"])
                        suggestions.append(price)
                        if listing_id and self._is_real_listing_id(listing_id):
                            actionable_lids_tier.append(listing_id)
                            item_stale_lids.append(listing_id)
                            if item_stale_suggested_buyer <= 0:
                                item_stale_suggested_buyer = price
                    elif plan.get("blocked_by_floor"):
                        blocked_cnt_tier += 1
                if best_actionable_plan is not None:
                    stale_plan = best_actionable_plan
                    stale_lids_tier = actionable_lids_tier
                elif blocked_cnt_tier > 0:
                    stale_lids_tier = []
                item_stale_cnt += stale_cnt_tier
                if stale_plan["stage"] == "deep_stale":
                    item_stale_stage = "deep_stale"
                elif item_stale_stage != "deep_stale" and stale_plan["stage"] == "stale":
                    item_stale_stage = "stale"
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
                    "maxAgeHours": max_age_h,
                    "minAgeHours": min_age_h,
                    "maxAgeDays": round(max_age_h / 24.0, 2) if max_age_h is not None else None,
                    "ageText": age_text,
                    "ageEstimated": max_age_est,
                    "staleCount": stale_cnt_tier,
                    "staleStage": stale_plan["stage"],
                    "staleListingIds": stale_lids_tier,
                    "staleSuggestedMinBuyerCny": min(suggestions, default=0.0),
                    "staleSuggestedMaxBuyerCny": max(suggestions, default=0.0),
                    "staleMixedPrices": len(set(suggestions)) > 1,
                    "stalePlansCount": len(suggestions),
                    "staleBlockedCount": blocked_cnt_tier,
                    "staleSuggestedBuyerCny": float(stale_plan.get("suggested_buyer_cny") or 0.0),
                    "staleSuggestedSellerNetCny": float(stale_plan.get("suggested_seller_net_cny") or 0.0),
                    "staleNetDeltaCny": float(stale_plan.get("net_delta_cny") or 0.0),
                    "staleCurrentDiscount10": float(stale_plan.get("current_discount_10") or 0.0),
                    "staleSuggestedDiscount10": float(stale_plan.get("suggested_discount_10") or 0.0),
                    "staleBlockedByFloor": bool(stale_plan.get("blocked_by_floor", False)),
                    "staleReason": str(stale_plan.get("reason") or stale_plan.get("blocked_reason") or ""),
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
            "myMaxAgeHours": item_max_age_h,
            "myMaxAgeDays": round(item_max_age_h / 24.0, 2) if item_max_age_h is not None else None,
            "myMaxAgeText": format_listing_age_cn(item_max_age_h, estimated=item_max_age_est) if item_max_age_h is not None else "",
            "myAgeEstimated": item_max_age_est,
            "myStaleCount": item_stale_cnt,
            "myStaleStage": item_stale_stage,
            "myStaleListingIds": item_stale_lids,
            "myStaleSuggestedBuyerCny": item_stale_suggested_buyer,
            "staleThresholdDays": stale_days,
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
        start_acct = self._current_account_guard()
        manual = PersistenceManager.load_manual_buy_costs(self.config.exclusion_file)
        by_hash = self._collect_my_listings_by_hash()
        inventory_keys = {(v.group.app_id, v.group.market_hash_name) for v in self.valuations}
        excl_set, _incl, saved_costs = PersistenceManager.load_tri_state_prefs(
            self.config.exclusion_file
        )
        saved_deadlines = PersistenceManager.load_sell_by_dates(
            self.config.exclusion_file
        )
        cat_by_hash = {str(e["hashName"]): dict(e) for e in HOT_MARKET_CATALOG}

        price_ttl = float(getattr(self.config, "price_cache_ttl_sec", 1800) or 1800)
        new_my_vals: Dict[str, ItemValuation] = {}
        for h, entries in by_hash.items():
            item_apps = {strict_supported_app_id(e.get("appId")) for e in entries}
            known_app = next(iter(item_apps)) if len(item_apps) == 1 else 0
            item_app_id = known_app or self.config.app_id or 730
            if (item_app_id, h) in inventory_keys:
                continue
            existing = self.my_listing_valuations.get(h)
            if known_app and existing and existing.group.app_id == known_app and not fetch_market_metrics:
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

            # Never infer a listing's game from a same-name cached item.
            cached_entry = self.snapshot_cache.get_valuation_copy(h, app_id=known_app)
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
            if h in manual:
                grp.unit_buy_cost_cny = manual[h]
                src_note = "手动设置成本"
            else:
                ledger_cost, src_note = self.purchase_ledger.compute_weighted_unit_cost(
                    market_hash_name=h,
                    market_name_cn=grp.market_name_cn,
                    inventory_qty=max(1, len(entries)),
                    fallback_cost=grp.unit_buy_cost_cny,
                )
                if ledger_cost > 0:
                    grp.unit_buy_cost_cny = ledger_cost

            if cached_entry and (
                not fetch_market_metrics
                or self.snapshot_cache.price_is_fresh(h, price_ttl, app_id=known_app)
                or self.client.is_market_rate_limited()
            ):
                try:
                    val = ItemValuation.from_cache_dict(cached_entry, grp)
                    if existing and existing.group.app_id == item_app_id:
                        val.reservation_floor_cny = existing.reservation_floor_cny
                    self._apply_current_settings_to_valuation(val)
                    new_my_vals[h] = val
                    continue
                except Exception:
                    pass

            tiers: List[OrderTier] = []
            bid1 = 0.0
            ask1 = 0.0
            price_refreshed = False
            using_cached_quote = False
            has_verified_ask1 = False
            quote_source = "catalog_default"
            if known_app and fetch_market_metrics and not self.client.is_market_rate_limited():
                try:
                    tiers, bid1 = self.client.fetch_orderbook(
                        h, fast_mode=True, **self._app_id_kwargs(item_app_id)
                    )
                    if tiers:
                        ask1 = tiers[0].price_cny
                        if ask1 > 0:
                            price_refreshed = True
                            has_verified_ask1 = True
                            quote_source = "orderbook"
                except Exception:
                    tiers, bid1 = [], 0.0
                if ask1 <= 0 and not self.client.is_market_rate_limited():
                    try:
                        ask1 = float(
                            self.client.fetch_price_overview(
                                h, fast_mode=True, **self._app_id_kwargs(item_app_id)
                            )
                            or 0.0
                        )
                        if ask1 > 0:
                            price_refreshed = True
                            has_verified_ask1 = True
                            quote_source = "priceoverview_lowest"
                    except Exception:
                        ask1 = 0.0
            if ask1 <= 0:
                if cached_entry and isinstance(cached_entry.get("metrics"), dict):
                    ask1 = float(cached_entry["metrics"].get("ask1_cny") or 0.0)
                    bid1 = 0.0  # no live buy side on a fallback quote
                    if ask1 > 0:
                        using_cached_quote = True
                        has_verified_ask1 = (
                            cached_entry.get("currency_verified") is True
                            and not cached_entry.get("quote_is_placeholder")
                        )
                        quote_source = str(cached_entry.get("quote_source") or "cache")
                if ask1 <= 0:
                    entry_mkt_low = next(
                        (
                            float(e.get("marketLowCny") or 0.0)
                            for e in entries
                            if float(e.get("marketLowCny") or 0.0) > 0
                        ),
                        0.0,
                    )
                    if entry_mkt_low > 0:
                        has_verified_ask1 = True
                        quote_source = "market_low"
                    ask1 = float(
                        entry_mkt_low
                        or cat_meta.get("defaultAskCny")
                        or avg_listed_buyer
                        or 5.0
                    )
            if not tiers:
                tiers = [
                    OrderTier(price_cny=round(ask1, 2), tier_volume=20, cumulative_volume=20),
                    OrderTier(price_cny=round(ask1 + 0.05, 2), tier_volume=35, cumulative_volume=55),
                    OrderTier(price_cny=round(ask1 + 0.12, 2), tier_volume=60, cumulative_volume=115),
                ]
            if known_app and fetch_market_metrics and not self.client.is_market_rate_limited():
                hist, hist_fetched_at, hist_fresh = self._resolve_history(h, item_app_id)
            else:
                hist = self._stored_history(h, known_app)
                hist_fetched_at = self.snapshot_cache.history_fetched_at(h, app_id=known_app)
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
            val.quote_is_placeholder = not has_verified_ask1
            val.quote_source = quote_source
            if using_cached_quote:
                val.restored_from_cache = True
                val.cached_at = self.snapshot_cache.price_cached_at(h, app_id=known_app)
            with self._valuations_lock:
                if self._current_account_guard() != start_acct:
                    return
                previous = self.my_listing_valuations.get(h)
                if previous and previous.group.app_id == item_app_id:
                    val.reservation_floor_cny = previous.reservation_floor_cny
                elif cached_entry and cached_entry.get("app_id") == item_app_id:
                    val.reservation_floor_cny = float(cached_entry.get("reservation_floor_cny") or 0)
                self._apply_current_settings_to_valuation(val)
                self._apply_manual_cost(val, manual)
                self._remember_fresh_history(h, hist, hist_fresh, app_id=known_app)
                if price_refreshed:
                    try:
                        if self._current_account_guard() != start_acct:
                            return
                        self.snapshot_cache.steam_id = start_acct[1]
                        self.snapshot_cache.upsert_valuation(val)
                    except Exception as exc:
                        self._warn_local_failure("估值保存失败", exc)
            new_my_vals[h] = val

        with self._valuations_lock:
            if self._current_account_guard() != start_acct:
                return
            manual = PersistenceManager.load_manual_buy_costs(self.config.exclusion_file)
            for val in new_my_vals.values():
                self._apply_manual_cost(val, manual)
            self.my_listing_valuations = new_my_vals

    @staticmethod
    def _register_background_worker(thread: threading.Thread) -> None:
        with _BACKGROUND_WORKERS_LOCK:
            _BACKGROUND_WORKERS[:] = [w for w in _BACKGROUND_WORKERS if w.is_alive()]
            _BACKGROUND_WORKERS.append(thread)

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
                    rep = self.sync_my_active_listings(
                        fetch_market_metrics=fetch_market_metrics,
                        fast_mode=True,
                        force_probe=force_probe,
                    )
                    if (
                        not fetch_market_metrics
                        and isinstance(rep, dict)
                        and rep.get("ok")
                        and not rep.get("rateLimited")
                        and not rep.get("partial")
                        and not self.listing_sync_state.get("lastError")
                    ):
                        self._start_background_stale_listing_pricing()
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

    def _observe_feedback_plan(self, sid, run, members):
        if self.config.currency == 23 and sid == self.config.steam_id:
            self.pricing_feedback.observe_plan(sid, run, members)

    def _observe_listing_feedback(self, entry: dict) -> None:
        # Called under the ledger lock. Do not take the valuations or trade queue lock here.
        if self.config.currency == 23 and entry["steam_id"] == self.config.steam_id:
            self.pricing_feedback.observe_listing(entry, self.config.price_cache_ttl_sec)

    def _observe_price_feedback(self, val: ItemValuation) -> None:
        if self.config.currency == 23:
            self.pricing_feedback.observe_quote(
                self.config.steam_id, val, self.config.strategy, self.config.reservation_floor())

    def _apply_current_settings_to_valuation(self, v: ItemValuation) -> None:
        """Recompute deadline and reservation floor guard for `v` against current config."""
        self.engine.recompute_deadline_for_valuation(v)
        res_cny = max(v.reservation_floor_cny, self.config.reservation_floor())
        if 0 < v.deadline_buyer_cny < res_cny:
            v.deadline_below_reservation = True
        ask1 = float(getattr(v.metrics, "ask1_cny", 0.0) or 0.0)
        if ask1 <= 0:
            v.below_reservation_price = True
            v.reservation_reason = "缺少实时盘口卖一价，已跳过上架"
        elif res_cny is not None and res_cny > 0 and (
            ask1 < res_cny
            or (v.t1_buyer_cny > 0 and v.t1_buyer_cny < res_cny)
        ):
            v.below_reservation_price = True
            ref_p = min(ask1, v.t1_buyer_cny)
            v.reservation_reason = (
                f"市场可成交价 ¥{ref_p:.2f} 低于设定底价 ¥{res_cny:.2f}，已跳过上架"
            )
        else:
            v.below_reservation_price = False
            v.reservation_reason = ""

    def _start_background_tier2_pricing(self, target_keys: List[Tuple[int, str]]) -> None:
        """Asynchronously price deferred 7-day cooldown / self-use items after READY."""
        if not target_keys:
            return
        with self._valuations_lock:
            self._tier2_generation += 1
            self._tier2_in_progress = True
            my_gen = self._tier2_generation
            start_rev = self._settings_revision

        def _worker() -> None:
            try:
                self._run_tier2_pricing_worker(target_keys, my_gen, start_rev)
            finally:
                with self._valuations_lock:
                    if my_gen == self._tier2_generation:
                        self._tier2_in_progress = False

        self._tier2_pricing_thread = threading.Thread(
            target=_worker, daemon=True, name="SteamAutoFlipTier2Pricing"
        )
        with _BACKGROUND_WORKERS_LOCK:
            _BACKGROUND_WORKERS[:] = [w for w in _BACKGROUND_WORKERS if w.is_alive()]
            _BACKGROUND_WORKERS.append(self._tier2_pricing_thread)
        self._tier2_pricing_thread.start()

    def _merge_user_overrides_locked(
        self,
        target_val: ItemValuation,
        live_cur: Optional[ItemValuation],
        *,
        disk_excl_set: Optional[Set[str]] = None,
        disk_costs: Optional[Dict[str, float]] = None,
        disk_sell_dates: Optional[Dict[str, str]] = None,
        initial_costs: Optional[Dict[str, float]] = None,
    ) -> None:
        """Preserve real-time user edits (self_use, cost, override price, deadline).

        Must be called while holding `self._valuations_lock`.
        """
        h = target_val.group.market_hash_name
        if live_cur is not None:
            if live_cur.group.app_id == target_val.group.app_id:
                target_val.reservation_floor_cny = live_cur.reservation_floor_cny
            target_val.group.excluded_self_use = bool(live_cur.group.excluded_self_use)
            if live_cur.override_buyer_cny and live_cur.override_buyer_cny > 0:
                target_val.override_buyer_cny = live_cur.override_buyer_cny
            if live_cur.group.target_sell_by_date != target_val.group.target_sell_by_date:
                target_val.group.target_sell_by_date = live_cur.group.target_sell_by_date
                self.engine.recompute_deadline_for_valuation(target_val)
            user_edited_cost = (
                live_cur.cost_source == "手动设置成本"
                or (
                    initial_costs is not None
                    and disk_costs is not None
                    and disk_costs.get(h) != initial_costs.get(h)
                )
                or (initial_costs is None and not live_cur.cost_is_estimated)
            )
            if user_edited_cost:
                target_val.group.unit_buy_cost_cny = live_cur.group.unit_buy_cost_cny
                target_val.effective_cost_cny = live_cur.group.unit_buy_cost_cny
                target_val.cost_is_estimated = False
                if live_cur.cost_source:
                    target_val.cost_source = live_cur.cost_source
        else:
            if disk_excl_set is not None:
                target_val.group.excluded_self_use = h in disk_excl_set
            if disk_costs is not None and h in disk_costs and (
                initial_costs is None or disk_costs.get(h) != initial_costs.get(h)
            ):
                c = float(disk_costs[h] or 0.0)
                target_val.group.unit_buy_cost_cny = c
                target_val.effective_cost_cny = c
                target_val.cost_is_estimated = False
                if c > 0:
                    target_val.cost_source = "手动设置成本"
            if disk_sell_dates is not None and h in disk_sell_dates:
                new_dl = str(disk_sell_dates.get(h) or "").strip()
                if new_dl != target_val.group.target_sell_by_date:
                    target_val.group.target_sell_by_date = new_dl
                    self.engine.recompute_deadline_for_valuation(target_val)

    def _run_tier2_pricing_worker(
        self, target_keys: List[Tuple[int, str]], my_gen: int, start_rev: int
    ) -> None:
            for app_id, h in target_keys:
                with self._valuations_lock:
                    if my_gen != self._tier2_generation:
                        return
                    existing = next(
                        (v for v in self.valuations if (v.group.app_id, v.group.market_hash_name) == (app_id, h)),
                        None,
                    )
                    if existing is None:
                        continue
                    g_snapshot = copy.deepcopy(existing.group)
                hist, hist_fetched_at, hist_fresh = self._resolve_history(
                    h,
                    g_snapshot.app_id,
                    skip_history=bool(
                        g_snapshot.excluded_self_use
                        and getattr(self.config, "skip_history_for_excluded_items", True)
                    ),
                )
                quote_source = "orderbook"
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
                        quote_source = "priceoverview_lowest"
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
                    if hist_fresh and hist and len(hist) >= 2:
                        with self._valuations_lock:
                            if my_gen != self._tier2_generation:
                                return
                            live_cur = next(
                                (v for v in self.valuations if (v.group.app_id, v.group.market_hash_name) == (app_id, h)),
                                None,
                            )
                            if live_cur is not None:
                                live_cur.metrics.history = list(hist)
                                live_cur.history_fetched_at = hist_fetched_at
                        self._remember_fresh_history(h, hist, True, app_id=app_id)
                    continue
                new_val.quote_source = quote_source
                new_val.history_fetched_at = hist_fetched_at
                with self._valuations_lock:
                    if my_gen != self._tier2_generation:
                        return
                    cur_idx = next(
                        (
                            i
                            for i, v in enumerate(self.valuations)
                            if (v.group.app_id, v.group.market_hash_name) == (app_id, h)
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
                    self._merge_user_overrides_locked(new_val, live_cur)
                    self._apply_current_settings_to_valuation(new_val)
                    self.valuations[cur_idx] = new_val
                    self._observe_price_feedback(new_val)
                    try:
                        self.snapshot_cache.steam_id = self.config.steam_id
                        self.snapshot_cache.upsert_valuation(new_val)
                    except Exception as exc:
                        self._warn_local_failure("估值保存失败", exc)

    def _start_background_stale_listing_pricing(self) -> None:
        """Asynchronously refresh expired market quotes for listing-only items."""
        if not self.config.steam_id or self.client.is_market_rate_limited():
            return
        price_ttl = float(getattr(self.config, "price_cache_ttl_sec", 1800) or 1800)
        start_acct_gen, _ = self._current_account_guard()
        by_hash = self._collect_my_listings_by_hash()
        if not by_hash:
            return
        with self._valuations_lock:
            inventory_keys = {(v.group.app_id, v.group.market_hash_name) for v in self.valuations}
            stale_hashes = [
                (h, v.group.app_id)
                for h, v in self.my_listing_valuations.items()
                if (v.group.app_id, h) not in inventory_keys and h in by_hash
                and {strict_supported_app_id(e.get("appId")) for e in by_hash[h]} == {v.group.app_id}
                and not self.snapshot_cache.price_is_fresh(h, price_ttl, app_id=v.group.app_id)
            ]
        if not stale_hashes:
            return
        with self._valuations_lock, self._listing_price_refresh_lock:
            if self._account_generation != start_acct_gen:
                return
            self._listing_price_refresh_generation += 1
            self._listing_price_refresh_in_progress = True
            my_gen = self._listing_price_refresh_generation

        def _current() -> bool:
            return (self._account_generation == start_acct_gen
                    and self._listing_price_refresh_generation == my_gen)

        def _worker() -> None:
            try:
                for h, app_id in stale_hashes:
                    with self._listing_price_refresh_lock:
                        if not _current():
                            return
                    if self.client.is_market_rate_limited():
                        return
                    with self._valuations_lock:
                        existing = self.my_listing_valuations.get(h)
                        if existing is None or existing.group.app_id != app_id:
                            continue
                        g_snapshot = copy.deepcopy(existing.group)
                    hist, hist_fetched_at, hist_fresh = self._resolve_history(
                        h, g_snapshot.app_id, skip_history=False
                    )
                    quote_source = "orderbook"
                    new_val: Optional[ItemValuation] = None
                    try:
                        tiers, bid1 = self.client.fetch_orderbook(
                            h, fast_mode=True, **self._app_id_kwargs(g_snapshot.app_id)
                        )
                        ext = self.client.fetch_external_cash_price(
                            h, **self._app_id_kwargs(g_snapshot.app_id)
                        )
                        new_val = self.engine.evaluate_item(
                            g_snapshot, tiers, bid1, hist, ext
                        )
                    except Exception:
                        try:
                            quote_source = "priceoverview_lowest"
                            ask1 = float(
                                self.client.fetch_price_overview(
                                    h,
                                    fast_mode=True,
                                    **self._app_id_kwargs(g_snapshot.app_id),
                                )
                                or 0.0
                            )
                            if ask1 > 0:
                                new_val = self.engine.evaluate_item(
                                    g_snapshot,
                                    [
                                        OrderTier(
                                            price_cny=ask1,
                                            tier_volume=1,
                                            cumulative_volume=1,
                                        )
                                    ],
                                    0.0,
                                    hist,
                                    None,
                                )
                        except Exception:
                            new_val = None
                    if new_val is None:
                        if hist_fresh and hist and len(hist) >= 2:
                            with self._valuations_lock:
                                if not _current():
                                    return
                                live_cur = self.my_listing_valuations.get(h)
                                if live_cur is not None and live_cur.group.app_id == app_id:
                                    live_cur.metrics.history = list(hist)
                                    live_cur.history_fetched_at = hist_fetched_at
                                    self._remember_fresh_history(h, hist, True, app_id=app_id)
                        continue
                    new_val.quote_source = quote_source
                    new_val.history_fetched_at = hist_fetched_at
                    with self._valuations_lock:
                        if not _current():
                            return
                        live_cur = self.my_listing_valuations.get(h)
                        if live_cur is None or live_cur.group.app_id != app_id:
                            continue
                        if new_val.history_fetched_at <= 0:
                            new_val.history_fetched_at = float(
                                getattr(live_cur, "history_fetched_at", 0.0) or 0.0
                            )
                        self._merge_user_overrides_locked(new_val, live_cur)
                        self._apply_current_settings_to_valuation(new_val)
                        self.my_listing_valuations[h] = new_val
                        try:
                            self.snapshot_cache.steam_id = self.config.steam_id
                            self.snapshot_cache.upsert_valuation(new_val)
                        except Exception as exc:
                            self._warn_local_failure("估值保存失败", exc)
            finally:
                with self._listing_price_refresh_lock:
                    if _current():
                        self._listing_price_refresh_in_progress = False

        self._listing_price_refresh_thread = threading.Thread(
            target=_worker,
            daemon=True,
            name="SteamAutoFlipStaleListingPricing",
        )
        with _BACKGROUND_WORKERS_LOCK:
            _BACKGROUND_WORKERS[:] = [w for w in _BACKGROUND_WORKERS if w.is_alive()]
            _BACKGROUND_WORKERS.append(self._listing_price_refresh_thread)
        self._listing_price_refresh_thread.start()

    def refresh_item_quote_if_stale(
        self,
        hash_name: str,
        app_id: Optional[int] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Silently refresh a single item's market quote when its cache is stale."""
        self.touch_heartbeat()
        h = str(hash_name or "").strip()
        if not h:
            return {"ok": False, "refreshed": False, "skippedReason": "invalid_name"}

        def find_inventory():
            return next((i for i, v in enumerate(self.valuations)
                         if v.group.market_hash_name == h and
                         (not app_id or v.group.app_id == app_id)), None)

        with self._valuations_lock:
            start_gen, start_sid = self._current_account_guard()
            inv_idx = find_inventory()
            live_cur = (self.valuations[inv_idx] if inv_idx is not None
                        else self.my_listing_valuations.get(h))
            if live_cur is None or (app_id and live_cur.group.app_id != app_id):
                return {"ok": False, "refreshed": False, "skippedReason": "not_found"}
            target_app_id = live_cur.group.app_id
            start_cached_at = live_cur.cached_at

        if self.client.is_market_rate_limited():
            return {"ok": True, "refreshed": False, "skippedReason": "rate_limited"}

        price_ttl = float(getattr(self.config, "price_cache_ttl_sec", 1800) or 1800)
        if not force and self.snapshot_cache.price_is_fresh(h, price_ttl, app_id=target_app_id):
            return {"ok": True, "refreshed": False, "skippedReason": "fresh"}

        if not self._item_quote_lock.acquire(blocking=False):
            return {"ok": True, "refreshed": False, "skippedReason": "busy"}

        try:
            self._item_quote_inflight.add(h)
            hist, hist_fetched_at, hist_fresh = self._resolve_history(
                h, target_app_id, skip_history=False
            )
            kwargs = self._app_id_kwargs(target_app_id)
            quote_source = "orderbook"
            last_err = ""
            try:
                tiers, bid1 = self.client.fetch_orderbook(h, fast_mode=True, **kwargs)
                if not tiers or not tiers[0].price_cny > 0:
                    raise ValueError("缺少有效卖一价")
                ext = self.client.fetch_external_cash_price(h, **kwargs)
            except Exception:
                quote_source = "priceoverview_lowest"
                tiers, bid1, ext = [], 0.0, None
                try:
                    ask1 = float(self.client.fetch_price_overview(h, fast_mode=True, **kwargs))
                    if math.isfinite(ask1) and ask1 > 0:
                        tiers = [OrderTier(ask1, 1, 1)]
                except Exception as exc:
                    last_err = str(exc)

            with self._valuations_lock:
                if self._current_account_guard() != (start_gen, start_sid):
                    return {"ok": False, "refreshed": False, "skippedReason": "accountChanged"}
                cur_idx = next((i for i, v in enumerate(self.valuations)
                                if v.group.market_hash_name == h
                                and v.group.app_id == target_app_id), None)
                if cur_idx is not None:
                    current = self.valuations[cur_idx]
                elif inv_idx is None:
                    current = self.my_listing_valuations.get(h)
                else:
                    current = None
                if current is None or current.group.app_id != target_app_id:
                    return {"ok": False, "refreshed": False, "skippedReason": "not_found"}
                if current.cached_at > start_cached_at and self._is_fresh_quote_val(current, price_ttl):
                    return {"ok": True, "refreshed": False, "skippedReason": "fresh"}
                if not tiers:
                    if hist_fresh and hist and len(hist) >= 2:
                        current.metrics.history = list(hist)
                        current.history_fetched_at = hist_fetched_at
                        self._remember_fresh_history(h, hist, True, app_id=target_app_id)
                    return {"ok": False, "refreshed": False, "skippedReason": "fetch_failed",
                            "error": last_err or "盘口拉取失败"}
                if current.history_fetched_at > hist_fetched_at:
                    hist, hist_fetched_at = current.metrics.history, current.history_fetched_at
                elif len(hist) < 2 and current.metrics.history:
                    hist = PriceHistory(current.metrics.history, getattr(hist, "status", "unavailable"))
                new_val = self.engine.evaluate_item(current.group, tiers, bid1, hist, ext)
                new_val.quote_source = quote_source
                new_val.history_fetched_at = hist_fetched_at
                self._merge_user_overrides_locked(new_val, current)
                self._apply_current_settings_to_valuation(new_val)
                if cur_idx is not None:
                    self.valuations[cur_idx] = new_val
                    self._observe_price_feedback(new_val)
                else:
                    self.my_listing_valuations[h] = new_val
                try:
                    self.snapshot_cache.steam_id = self.config.steam_id
                    self.snapshot_cache.upsert_valuation(new_val)
                except Exception as exc:
                    self._warn_local_failure("估值保存失败", exc)

            return {
                "ok": True,
                "refreshed": True,
                "hashName": h,
                "ask1": float(new_val.metrics.ask1_cny),
                "priceCachedAt": float(new_val.cached_at),
                "state": self.get_state_payload(),
            }
        finally:
            self._item_quote_inflight.discard(h)
            self._item_quote_lock.release()

    def sync_my_active_listings(
        self,
        fetch_market_metrics: bool = True,
        fast_mode: bool = True,
        force_probe: bool = False,
    ) -> Dict[str, Any]:
        return self._sync_listings_once(fetch_market_metrics, fast_mode, force_probe)

    def _fetch_listings_locked(self, **kwargs: Any) -> ListingFetchResult:
        """Called with _listing_request_lock held, including for legacy adapters."""
        legacy = getattr(self.client, "fetch_my_active_listings", None)
        fetch = getattr(self.client, "fetch_my_active_listings_result", None)
        if (callable(fetch) and (not callable(legacy)
                or getattr(legacy, "__func__", None) is ListingPatrolMixin.fetch_my_active_listings
                or "fetch_my_active_listings_result" in vars(self.client))):
            return fetch(**supported_kwargs(fetch, **kwargs))
        # Older adapters signal success with the completion flag and may
        # leave the preceding request's error string untouched.
        old_error = getattr(self.client, "last_listings_error", "")
        rows = legacy(**supported_kwargs(legacy, **kwargs))
        result = ListingFetchResult.capture(self.client, rows)
        if result.complete and result.error and result.error == old_error and not result.rate_limited:
            return ListingFetchResult(result.listings, True, "", False,
                                      result.categories_ok, result.raw_row_count)
        return result

    def _sync_listings_once(
        self, fetch_market_metrics: bool, fast_mode: bool, force_probe: bool
    ) -> Dict[str, Any]:
        if not self._listing_request_lock.acquire(blocking=False):
            return {"ok": True, "inProgress": True, "message": "正在同步挂单，已合并重复刷新"}
        try:
            return self._sync_listings_locked(fetch_market_metrics, fast_mode, force_probe)
        finally:
            self._listing_request_lock.release()

    def _maybe_auto_verify_unverified_after_listing_sync(
        self, *, live_fetched: bool, rate_limited: bool, live_error: str, unverified_total: int,
        account=None,
    ) -> Dict[str, int]:
        empty = {"resolved_sold": 0, "returned_to_inventory": 0}
        if (not live_fetched or rate_limited or live_error
                or not self.config.steam_login_secure or not self.config.session_id):
            return empty
        if unverified_total <= 0:
            # A vanished listing can be closed in the ledger but unknown in the review.
            if account and account == self._current_account_guard() and self.config.currency == 23:
                token = _auto_history_gets_left.set(1)
                try:
                    self._verify_feedback_sales(account, automatic=True)
                except Exception:
                    pass  # A feedback lookup cannot invalidate a successful listing sync.
                finally:
                    _auto_history_gets_left.reset(token)
            return empty
        if not self._history_verify_lock.acquire(blocking=False):
            return empty
        try:
            if time.time() - max(self._last_auto_history_verify_at, self._last_feedback_verify_at) < self.AUTO_HISTORY_VERIFY_COOLDOWN_SEC:
                return empty
            query_open = getattr(self.client, "_sale_history_channel_open", None)
            ssr_open = getattr(self.client, "_sale_history_ssr_channel_open", None)
            if not (callable(query_open) and query_open()):
                if callable(ssr_open):
                    if not ssr_open():
                        return empty
                elif callable(query_open) and not query_open(ssr=True):
                    return empty

            try:
                result = self.verify_unverified_listings(max_pages=1, _from_auto_sync=True)
            finally:
                self._last_auto_history_verify_at = time.time()
            if not result.get("ok") or result.get("rateLimited"):
                return empty
            return {
                "resolved_sold": int(result.get("resolvedSold") or 0),
                "returned_to_inventory": int(result.get("returnedToInventory") or 0),
            }
        except Exception:
            # A history failure must never invalidate a successful listing sync.
            return empty
        finally:
            self._history_verify_lock.release()

    def _sync_listings_locked(
        self, fetch_market_metrics: bool, fast_mode: bool, force_probe: bool
    ) -> Dict[str, Any]:
        """Fetches the user's current active market listings from Steam
        `/market/actions?q=QueryMyListings`, reconciles `listed_assets.json` with
        exact listed prices, persists `active_listings_snapshot` (Scheme C), and
        gracefully degrades to cached listings when Steam returns 429 (Scheme A).
        """
        self.touch_heartbeat()
        live_error = ""
        had_listing_error = False
        live_fetched = False
        rate_limited = False
        partial_protected = False
        fetch_complete = False
        # Successful SSR fallback clears last_listings_rate_limited. Remember
        # whether this particular refresh tripped the JSON listings breaker.
        prior_breaker = getattr(self.client, "_listings_breaker_until", 0.0)
        local_open_cnt = sum(
            1
            for rec in self.listed_ledger.snapshot_entries().values()
            if isinstance(rec, dict)
            and str(rec.get("status") or "") in ListedAssetLedger.BLOCKED_STATUSES
        )

        has_non_active_in_ledger = any(
            isinstance(rec, dict)
            and str(rec.get("status") or "")
            in (
                ListedAssetLedger.STATUS_PENDING_CONFIRMATION,
                ListedAssetLedger.STATUS_ON_HOLD,
                ListedAssetLedger.STATUS_UNVERIFIED,
            )
            for rec in self.listed_ledger.snapshot_entries().values()
        )
        include_secondary = bool(
            force_probe or fetch_market_metrics or has_non_active_in_ledger
        )

        self._set_listing_sync_state(
            state="fetching",
            rateLimited=False,
            inProgress=True,
            phaseText="正在后台核对 Steam 在售挂单...",
            lastError="",
        )

        if self.config.steam_login_secure and self.config.session_id:
            if is_steam_cookie_expired(self.config.steam_login_secure):
                self.ensure_fresh_steam_session()
            my_acct_gen, my_sid = self._current_account_guard()
            queried_app_ids = set(self.config.get_enabled_app_ids())
            try:
                with self._active_listings_lock:
                    listings_rev_before = self._active_listings_revision
                fetch_started_at = time.time()
                fetch_result = self._fetch_listings_locked(
                    fast_mode=fast_mode, force_probe=force_probe,
                    include_secondary_categories=include_secondary,
                )
                live_listings = list(fetch_result.listings)
                live_fetched = True
                self.client.last_session_auth_failed = False
            except Exception as exc:
                had_listing_error = True
                err_txt = str(exc)
                lower_err = err_txt.lower()
                if (
                    self.client._listing_http_status(exc) == 429
                    or self.client.listings_breaker_remaining_sec() > 0
                ):
                    rate_limited = True
                    live_listings = []
                    live_error = err_txt
                elif any(tok in lower_err for tok in ("401", "403", "过期", "login")):
                    if parse_steam_jwt_expiry(self.config.steam_login_secure) is not None:
                        self.client.last_session_auth_failed = True
                    if self.try_sync_cookies_from_cdp(allow_refresh=True):
                        try:
                            with self._active_listings_lock:
                                listings_rev_before = self._active_listings_revision
                            fetch_started_at = time.time()
                            fetch_result = self._fetch_listings_locked(
                                fast_mode=fast_mode, force_probe=force_probe,
                                include_secondary_categories=include_secondary,
                            )
                            live_listings = list(fetch_result.listings)
                            live_fetched = True
                            self.client.last_session_auth_failed = False
                        except Exception as retry_exc:
                            live_listings = []
                            live_error = str(retry_exc)
                            rate_limited = (
                                self.client._listing_http_status(retry_exc) == 429
                                or self.client.listings_breaker_remaining_sec() > 0
                            )
                    else:
                        live_listings = []
                        live_error = err_txt
                else:
                    live_listings = []
                    live_error = err_txt

            if live_fetched:
                rate_limited = fetch_result.rate_limited
                live_error = fetch_result.error
                if rate_limited and not live_error:
                    live_error = "Steam 挂单接口触发 429 限流"
                fetch_complete = fetch_result.complete and not rate_limited and not live_error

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
                    cur_acct_gen, cur_sid = self._current_account_guard()
                    if cur_acct_gen != my_acct_gen or cur_sid != my_sid:
                        self._set_listing_sync_state(
                            state="idle",
                            inProgress=False,
                            rateLimited=False,
                            phaseText="账号已切换或登出，已丢弃旧账号挂单快照",
                            lastError="",
                        )
                        return {
                            "ok": False,
                            "rateLimited": False,
                            "totalListings": 0,
                            "message": "账号已切换或登出，已丢弃旧账号挂单快照",
                        }
                    with self._valuations_lock, self._active_listings_lock:
                        stale_vs_local_mutation = (
                            self._active_listings_revision != listings_rev_before
                            or self._current_account_guard() != (my_acct_gen, my_sid)
                        )
                        if not stale_vs_local_mutation:
                            if fetch_complete:
                                merged_listings = list(live_listings)
                            else:
                                merged_listings = list(live_listings)
                                seen_keys = {
                                    (
                                        str(getattr(x, "listing_id", "") or ""),
                                        str(getattr(x, "asset_id", "") or ""),
                                    )
                                    for x in merged_listings
                                }
                                for old in list(self.active_market_listings):
                                    key = (
                                        str(getattr(old, "listing_id", "") or ""),
                                        str(getattr(old, "asset_id", "") or ""),
                                    )
                                    if key not in seen_keys:
                                        merged_listings.append(old)
                            self.active_market_listings = merged_listings
                            if fetch_complete:
                                try:
                                    self.snapshot_cache.steam_id = my_sid
                                    self.snapshot_cache.save_active_listings(list(merged_listings))
                                except Exception as exc:
                                    self._warn_local_failure("挂单快照保存失败", exc)

                    if not stale_vs_local_mutation:
                        # Update listed_ledger with classified Steam statuses.
                        active_aids: set = set()
                        pending_aids: set = set()
                        on_hold_aids: set = set()
                        for item in live_listings:
                            aid = str(item.asset_id or "").strip()
                            if not aid:
                                continue
                            existing_entry = self.listed_ledger.get_entry_copy(aid)
                            if (
                                existing_entry is not None
                                and float(existing_entry.get("updated_at") or 0.0) >= fetch_started_at
                            ):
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
                                    last_verified_at=verified_at, app_id=item.app_id, steam_id=my_sid,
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
                                    last_verified_at=verified_at, app_id=item.app_id, steam_id=my_sid,
                                )
                            else:
                                active_aids.add(aid)
                                self.listed_ledger.mark_listed(
                                    aid,
                                    item.market_hash_name,
                                    s_cents,
                                    item.buyer_pays_cny,
                                    f"Steam在售 (#{lid})" if lid else "Steam在售",
                                    buyer_price_estimated=getattr(item, "buyer_price_estimated", False),
                                    listing_id=lid,
                                    source="steam_live",
                                    last_verified_at=verified_at, app_id=item.app_id, steam_id=my_sid,
                                )

                        with self._valuations_lock:
                            if self._current_account_guard() != (my_acct_gen, my_sid):
                                return {"ok": False, "message": "账号已切换，已跳过旧账号对账"}
                            self.listed_ledger.reconcile_active_listings(
                                active_aids,
                                pending_asset_ids=pending_aids,
                                on_hold_asset_ids=on_hold_aids,
                                inventory_asset_ids=self._current_inventory_asset_ids(),
                                complete=fetch_complete,
                                queried_app_ids=queried_app_ids.intersection(self.config.get_enabled_app_ids()),
                                snapshot_ts=fetch_started_at,
                                inventory_synced_at=self._current_inventory_sync_ts(),
                            )

        should_fetch_listing_metrics = bool(
            fetch_market_metrics and not rate_limited and not partial_protected and not live_error
        )
        self._rebuild_my_listing_valuations_from_sources(
            fetch_market_metrics=should_fetch_listing_metrics
        )

        def listing_counts():
            by_hash = self._collect_my_listings_by_hash()
            counts = Counter(e.get("status") for entries in by_hash.values() for e in entries)
            return len(by_hash), counts

        item_count, counts = listing_counts()
        current_breaker = getattr(self.client, "_listings_breaker_until", 0.0)
        listing_hit_429 = bool(current_breaker and current_breaker != prior_breaker)
        auto = self._maybe_auto_verify_unverified_after_listing_sync(
            live_fetched=live_fetched and fetch_complete and not had_listing_error,
            rate_limited=rate_limited or listing_hit_429, live_error=live_error,
            unverified_total=counts[ListedAssetLedger.STATUS_UNVERIFIED],
            account=(my_acct_gen, my_sid) if live_fetched else None,
        )
        auto_sold = auto["resolved_sold"]
        auto_ret = auto["returned_to_inventory"]
        if auto_sold or auto_ret:
            self._rebuild_my_listing_valuations_from_sources(fetch_market_metrics=False)
            item_count, counts = listing_counts()
        total_listings = sum(counts.values())
        active_total = counts[ListedAssetLedger.STATUS_LISTED]
        on_hold_total = counts[ListedAssetLedger.STATUS_ON_HOLD]
        pending_total = counts[ListedAssetLedger.STATUS_PENDING_CONFIRMATION]
        unverified_total = counts[ListedAssetLedger.STATUS_UNVERIFIED]

        if partial_protected and not rate_limited and not live_error:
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
            remaining = self.client.listings_breaker_remaining_sec()
            wait_note = f"，剩余 {remaining} 秒" if remaining else ""
            msg = f"⚠️ Steam 挂单接口临时限流 (429){wait_note} · {cached_note}"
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

        if live_error:
            route = self.client.steam_route_label()
            detail = re.sub(r"https?://[^\s)]+", "[Steam]", live_error)
            msg = f"挂单同步失败 · {route} · {detail}"
            if total_listings:
                msg += f" · 保留 {total_listings} 件本地挂单，价格可能过期"
            self._set_listing_sync_state(
                state="error",
                inProgress=False,
                rateLimited=False,
                usingCachedSnapshot=bool(total_listings),
                phaseText=msg,
                lastError=live_error,
                updatedAt=time.time(),
            )
            return {
                "ok": False,
                "rateLimited": False,
                "totalListings": total_listings,
                "itemCount": item_count,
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
        if auto_sold:
            msg += f" · 已自动核销 {auto_sold} 件已售出"
        if auto_ret:
            msg += f" · 退回背包 {auto_ret} 件"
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
            "autoHistoryResolvedSold": auto_sold,
            "autoHistoryReturned": auto_ret,
            "message": msg,
        }

    def pricing_feedback_action(self, body: dict) -> dict:
        """Only aggregate data leaves this endpoint. Read reports have no Steam side effects."""
        action, horizon = body.get("action", "report"), body.get("horizon", "T1")
        account = self._current_account_guard()
        generation, sid = account
        changed = {"ok": False, "message": "账号已切换，请重新打开定价复盘"}
        if not sid or self.config.currency != 23:
            return {"ok": False, "message": "请先连接人民币 Steam 账号"}
        if horizon not in HORIZONS or action not in (
                "enable", "pause", "clear", "report", "verify", "auto_on", "auto_off", "stop_shadow"):
            return {"ok": False, "message": "复盘参数无效"}
        if action != "report" and (type(body.get("generation")) is not int
                                   or body["generation"] != generation):
            return changed
        message = ""
        try:
            if action == "verify":
                message = self._verify_feedback_sales(account)
            elif action != "report":
                with self._valuations_lock:
                    if self._current_account_guard() != account:
                        return changed
                    self.pricing_feedback.configure(sid, action, horizon)
            report = self.pricing_feedback.report(sid, horizon)
        except Exception:
            return {"ok": False, "message": "无法访问本地复盘记录，请检查文件权限或稍后重试"}
        if self._current_account_guard() != account:
            return changed
        return dict(report, ok=True, generation=generation, message=message)

    def _feedback_session_matches(self, sid: str) -> bool:
        cookie = urllib.parse.unquote(self.config.steam_login_secure or "")
        return bool(sid and self.config.session_id and cookie.startswith(sid + "||"))

    def _verify_feedback_sales(self, account, *, automatic=False) -> str:
        """Explicit read-only action for feedback, including vanished non-pending listings."""
        sid = account[1]
        first = self.pricing_feedback.oldest_open(sid, automatic=automatic)
        if first is None:
            return "当前没有需要核对的复盘记录"
        if not self._feedback_session_matches(sid):
            return "请先确认当前 Steam 登录账号"
        if not self._history_verify_lock.acquire(blocking=False):
            return "成交历史正在核对，请稍后再试"
        try:
            last_check = max(self._last_feedback_verify_at, self._last_auto_history_verify_at)
            if (time.time() - last_check < self.AUTO_HISTORY_VERIFY_COOLDOWN_SEC
                    or self.client.is_market_rate_limited()):
                return "成交历史查询正在冷却，请稍后再试"
            if self._current_account_guard() != account:
                return "账号已切换"
            self._last_feedback_verify_at = time.time()
            try:
                history = self.client.fetch_market_sale_history(
                    max_pages=1 if automatic else 5, min_event_ts=max(0, first - 86400), fast_mode=True)
            except Exception:
                return "读取 Steam 成交历史失败，保留原记录"
            if history.get("ok") is not True or history.get("rate_limited") or history.get("rateLimited"):
                return "成交历史不可用或已限流，保留原记录"
            with self._valuations_lock:
                if (self._current_account_guard() != account or not self._feedback_session_matches(sid)
                        or self.config.currency != 23):
                    return "账号已切换"
                count = self.pricing_feedback.observe_sales(sid, history, automatic=automatic)
            suffix = ("，仅核对已返回的部分历史" if history.get("partial_rate_limited")
                      or history.get("complete") is False else "")
            return f"本次新增确认成交 {count} 件{suffix}"
        finally:
            self._history_verify_lock.release()

    def verify_unverified_listings(
        self, max_pages: int = 5, *, _from_auto_sync: bool = False
    ) -> Dict[str, Any]:
        if _from_auto_sync:
            # The automatic caller already holds the lock and rebuilds on change.
            token = _auto_history_gets_left.set(1)
            try:
                return self._verify_unverified_history(1, allow_session_retry=False)
            finally:
                _auto_history_gets_left.reset(token)
        with self._history_verify_lock:
            result = self._verify_unverified_history(max_pages, allow_session_retry=True)
            if result["ok"] and not result["rateLimited"]:
                self._last_auto_history_verify_at = time.time()
                if result["checked"]:
                    self._rebuild_my_listing_valuations_from_sources(fetch_market_metrics=False)
            return result

    def _verify_unverified_history(
        self, max_pages: int, *, allow_session_retry: bool
    ) -> Dict[str, Any]:
        ledger = self.listed_ledger
        with ledger._lock:
            timestamps = [
                float(entry.get("listed_at") or 0)
                for entry in ledger.listed.values()
                if entry.get("status") == ledger.STATUS_UNVERIFIED
            ]
        rep = {
            "ok": False, "checked": 0, "resolvedSold": 0, "returnedToInventory": 0,
            "remainingUnverified": len(timestamps), "eventsScanned": 0,
            "rateLimited": False, "source": "",
        }
        if not (self.config.steam_login_secure and self.config.session_id):
            return dict(rep, message="请先登录 Steam 并配置 Cookie，再查询成交历史")
        if not timestamps:
            return dict(rep, ok=True, message="当前没有待核对的挂单")

        def redact_error(err_txt):
            return re.sub(r"https?://[^\s)]+", "[Steam]", str(err_txt))

        account = self._current_account_guard()
        min_event_ts = max(0.0, min(timestamps) - 86400)
        for attempt in range(2):
            try:
                history = self.client.fetch_market_sale_history(
                    max_pages=max_pages, min_event_ts=min_event_ts, fast_mode=True,
                )
                break
            except Exception as exc:
                if "401" in str(exc):
                    if (allow_session_retry and not attempt and "不一致" not in str(exc)
                            and self.try_sync_cookies_from_cdp(allow_refresh=True)):
                        continue
                    return dict(rep, message="Steam 登录失效或账号不一致 (HTTP 401)，请检查登录账号")
                return dict(rep, message=f"读取 Steam 成交历史失败，未核销：{redact_error(exc)}")
        rate_limited = bool(history.get("rate_limited") or history.get("rateLimited"))
        if not history.get("ok") or rate_limited:
            return dict(rep, rateLimited=rate_limited,
                        message=redact_error(history.get("error") or "读取 Steam 成交历史失败，未核销"))
        with self._valuations_lock:
            if account != self._current_account_guard():
                return dict(rep, message="查询期间 Steam 账号已切换，未核销")
            if self.config.currency == 23 and self._feedback_session_matches(account[1]):
                self.pricing_feedback.observe_sales(account[1], history)
            stats = ledger.reconcile_unverified_with_sold_events(
                history["sold_asset_ids"], history["sold_listing_ids"],
                sold_meta_by_aid=history.get("meta_by_aid"),
                sold_meta_by_lid=history.get("meta_by_lid"),
                inventory_asset_ids=self._current_inventory_asset_ids(),
                inventory_synced_at=self._current_inventory_sync_ts(),
            )
        pages_scanned = int(
            history.get("pages_scanned") or (1 if history.get("events_scanned") else 0)
        )
        partial_rl = bool(history.get("partial_rate_limited"))
        rep.update(ok=True, checked=stats["checked"], resolvedSold=stats["resolved_sold"],
                   returnedToInventory=stats["returned_to_inventory"],
                   remainingUnverified=stats["remaining_unverified"],
                   eventsScanned=history.get("events_scanned", 0),
                   pagesScanned=pages_scanned, partialRateLimited=partial_rl,
                   source=history.get("source", ""))
        if rep["source"] == "history_ssr" and pages_scanned <= 1 and not history.get("complete"):
            scope = "首屏"
        elif pages_scanned > 1:
            scope = f" {pages_scanned} 页"
        else:
            scope = ""
        suffix = "（后续分页触发 429 限流，已先核销已拉取部分）" if partial_rl else ""
        rep["message"] = (
            f"已查{scope}成交历史 {rep['eventsScanned']} 条，确认售出 {rep['resolvedSold']} 件，"
            f"退回背包 {rep['returnedToInventory']} 件，仍待核对 {rep['remainingUnverified']} 件"
            f"{suffix}"
        )
        return rep

    def resolve_unverified_listings(
        self, asset_ids=None, hash_name="", resolution="sold",
    ) -> Dict[str, Any]:
        if (not isinstance(asset_ids, list) or not asset_ids
                or any(not isinstance(a, str) or not a.strip() for a in asset_ids)):
            return {"ok": False, "error": "请指定具体的待核对资产 ID"}
        if resolution not in ("sold", "cancelled"):
            raise ValueError("仅支持 sold 或 cancelled")
        with self._valuations_lock:
            stats = self.listed_ledger.resolve_unverified(
                asset_ids=asset_ids, market_hash_name=hash_name, resolution=resolution,
                inventory_asset_ids=self._current_inventory_asset_ids(),
            )
        self._rebuild_my_listing_valuations_from_sources(fetch_market_metrics=False)
        action = "确认售出" if resolution == "sold" else "清理待核对"
        return {
            "ok": True, "updated": stats["updated"],
            "skippedInInventory": stats["skipped_in_inventory"],
            "remainingUnverified": stats["remaining_unverified"],
            "message": (
                f"已{action} {stats['updated']} 件，跳过背包内 {stats['skipped_in_inventory']} 件，"
                f"仍待核对 {stats['remaining_unverified']} 件"
            ),
        }

    def reprice_or_cancel_my_listings(
        self,
        hash_name: str,
        listing_ids: Optional[List[str]] = None,
        action: str = "reprice_to_ask1",
        target_buyer_cny: float = 0.0,
    ) -> Dict[str, Any]:
        self.touch_heartbeat()
        h = str(hash_name or "").strip()
        if not h or action not in TARGETED_ACTIONS:
            return self._reprice_error("无效的饰品或挂单操作")
        if listing_ids is not None and (
            not isinstance(listing_ids, list) or not listing_ids
            or any(not self._is_real_listing_id(lid) for lid in listing_ids)
        ):
            return self._reprice_error("缺少真实挂单号，请先刷新挂单")
        if isinstance(target_buyer_cny, bool):
            return self._reprice_error("目标价格无效")
        try:
            target = float(target_buyer_cny)
        except (ValueError, TypeError, OverflowError):
            return self._reprice_error("目标价格无效")
        if (not math.isfinite(target) or (action == "reprice_custom" and target <= 0)
                or (action == "cancel_only" and target != 0)):
            return self._reprice_error("目标价格与挂单操作不符")
        with self._trade_queue_lock:
            if self._patrol_active or any(c.is_worker_active() or c.status().get("running") for c in (
                self.batch_coordinator, self.batch_relist_coordinator
            )):
                return self._reprice_error("批量交易正在运行，请稍后重试")
            if not self.config.steam_login_secure or not self.config.session_id:
                return self._reprice_error("请先在「账号连接向导」完成登录或配置 Cookie 后再撤单/改价")
            if self.listed_ledger.load_corrupted:
                return self._reprice_error("挂单台账已损坏，已暂停操作")
            wallet_error = self._require_cny_wallet()
            if wallet_error:
                return self._reprice_error(wallet_error)
            return self._execute_listing_action(h, listing_ids, action, target)

    @staticmethod
    def _reprice_error(message: str) -> Dict[str, Any]:
        return {
            "ok": False, "cancelled": 0, "repriced": 0, "pendingConfirmation": 0,
            "requiresConfirmation": False, "newBuyerCny": 0.0,
            "errors": [message], "message": message,
        }

    def _execute_listing_action(
        self, h: str, listing_ids: Optional[List[str]], action: str, target: float
    ) -> Dict[str, Any]:
        account = self._current_account_guard()
        sid = account[1]
        listings, vals = self._collect_relist_context()
        if action != "cancel_only" and not any(
            name == h and not getattr(v, "quote_is_placeholder", False)
            and v.metrics.ask1_cny > 0 for (_, name), v in vals.items()
        ):
            return self._reprice_error("缺少真实市场卖一价，请先刷新行情")
        ids = None if listing_ids is None else {str(x).strip() for x in listing_ids}
        candidates = [copy.copy(x) for x in listings if x.market_hash_name == h
                      and (ids is None or str(x.listing_id).strip() in ids)]
        if not candidates:
            return self._reprice_error(f"未找到「{h}」可撤回的在售挂单，请先点击「刷新挂单」同步最新状态")
        reasons = {
            "missingQuote": "缺少真实市场卖一价，请先刷新行情",
            "pumpHalted": "已触发防卖飞熔断",
            "belowFloor": "新价低于心理底价",
            "selfUse": "已设为自用保留",
            "exclusionCorrupted": "自用记忆文件已损坏",
            "alreadyOptimal": "该挂单未达到滞销降价条件",
            "unactionable": "挂单状态或资产编号无效，请刷新挂单",
            "stale": "行情缓存已过期，请刷新盘口后再改价",
        }

        def evaluate(act):
            key = (self._strict_relist_app_id(act.app_id), h)
            for attempt in range(2):
                live, live_vals = self._collect_relist_context()
                current = next((x for x in live if x.listing_id == act.listing_id
                                and x.asset_id == act.asset_id and x.market_hash_name == h
                                and self._strict_relist_app_id(x.app_id) == key[0]), None)
                if current is None:
                    return None, "unactionable"
                val = live_vals.get(key)
                if (action == "cancel_only" or val is None
                        or ItemValuation.trade_quote_is_fresh(val, self.config.price_cache_ttl_sec)):
                    return self.batch_relist_coordinator.evaluate_listing_action(
                        current, val, mode="targeted", action=action, target_buyer_cny=target
                    )
                if attempt or account != self._current_account_guard():
                    break
                try:
                    refreshed = self.refresh_item_quote_if_stale(h, app_id=key[0], force=True)
                except Exception:
                    break
                if not refreshed.get("refreshed"):
                    break
            return None, "stale"

        cancelled_cnt = 0
        repriced_cnt = 0
        pending_confirmation_cnt = 0
        unknown_count = 0
        cancel_errors: List[str] = []
        relist_errors: List[str] = []
        cancelled_lids: Set[str] = set()
        effective_buyer = 0.0
        seen = set()
        feedback_run = new_run()
        if action != "cancel_only":
            record_plan(self.listed_ledger, sid, feedback_run,
                        ((act.app_id, h, act.asset_id) for act in candidates))
        for act in candidates:
            lid = str(act.listing_id or "").strip()
            if lid in seen:
                continue
            seen.add(lid)
            entry, reason = evaluate(act)
            if entry is None:
                cancel_errors.append(reasons[reason])
                continue
            if account != self._current_account_guard():
                cancel_errors.append("账号已切换，操作已停止")
                break
            aid = entry.asset_id
            if self.listed_ledger.has_unresolved_relist_journal(aid, sid):
                cancel_errors.append("存在未核对的重挂记录，请先同步挂单与库存")
                continue
            cancel_res = _cancel_listing_structured(self.client, lid)
            if not cancel_res.ok:
                if cancel_res.outcome_unknown:
                    unknown_count += 1
                    if aid:
                        self.listed_ledger.mark_unverified(
                            aid, h, 0, entry.old_buyer_cny, cancel_res.message, listing_id=lid,
                            source="cancel_outcome_unknown", steam_id=sid, app_id=entry.app_id,
                        )
                    cancel_errors.append(
                        f"撤单结果未知，请同步核对 ({cancel_res.message})"
                        if cancel_res.message else "撤单结果未知，请同步核对"
                    )
                else:
                    cancel_errors.append(cancel_res.message or "Steam 未确认撤单")
                if cancel_res.rate_limited or cancel_res.session_expired:
                    break
                continue
            cancelled_cnt += 1
            cancelled_lids.add(lid)
            if aid:
                self.listed_ledger.mark_cancelled(
                    aid, h, "用户手动撤回偏高挂单", steam_id=sid, app_id=entry.app_id
                )
            if action != "cancel_only":
                entry, reason = evaluate(act)
                if account != self._current_account_guard():
                    relist_errors.append("账号已切换，原单已撤回但已中止重挂")
                    break
                if entry is None:
                    relist_errors.append(reasons[reason])
                    continue
                if self.listed_ledger.has_unresolved_relist_journal(aid, sid):
                    relist_errors.append("存在未核对的重挂记录，已停止补挂")
                    continue
                item_app_id = entry.app_id
                s_cents, b_yuan = entry.new_seller_cents, entry.new_buyer_cny
                effective_buyer = b_yuan
                context = submission(feedback_run, "targeted", vals.get((item_app_id, h)),
                                     getattr(self.config, "target_sell_by_date", ""))
                try:
                    sell_res = self.client.sell_item_structured(
                        asset_id=aid,
                        seller_cents=s_cents,
                        market_hash_name=h,
                        buyer_cny=b_yuan,
                        **self._app_id_kwargs(item_app_id),
                    )
                    if not isinstance(sell_res, SellResult):
                        raise ValueError("重挂响应结构异常")
                except Exception as sell_exc:
                    sell_res = SellResult(
                        asset_id=aid,
                        market_hash_name=h,
                        success=False,
                        outcome_unknown=True,
                        message=f"改价重挂异常（结果未知，已锁定待核对）: {sell_exc}",
                        seller_cents=s_cents,
                        buyer_cny=b_yuan,
                    )
                if sell_res.success and not sell_res.outcome_unknown:
                    repriced_cnt += 1
                    if sell_res.requires_confirmation:
                        pending_confirmation_cnt += 1
                        self.listed_ledger.mark_pending(
                            aid, h, s_cents, b_yuan, sell_res.message, submission=context, steam_id=sid, app_id=item_app_id
                        )
                    else:
                        self.listed_ledger.mark_listed(
                            aid, h, s_cents, b_yuan, sell_res.message, submission=context, steam_id=sid, app_id=item_app_id
                        )
                elif getattr(sell_res, "outcome_unknown", False):
                    unknown_count += 1
                    self.listed_ledger.mark_unverified(
                        aid, h, s_cents, b_yuan, sell_res.message, source="reprice_relist_unknown",
                        submission=context, steam_id=sid, app_id=item_app_id,
                    )
                    relist_errors.append(str(sell_res.message or "重挂结果未知"))
                else:
                    relist_errors.append(str(sell_res.message or "Steam 未接受重挂"))
                if getattr(sell_res, "rate_limited", False):
                    break

        self._publish_cancelled_listings(cancelled_lids, account)
        if cancelled_cnt == 0:
            detail = (
                cancel_errors[0]
                if cancel_errors
                else (relist_errors[0] if relist_errors else "Steam 未确认撤单")
            )
            msg = f"⚠️ 撤回「{h}」挂单失败（{len(candidates)} 笔均未成功）：{detail}"
        elif action == "cancel_only":
            if cancel_errors:
                msg = f"⚠️ 已撤回 {cancelled_cnt}/{len(candidates)} 笔「{h}」挂单（失败原因：{cancel_errors[0]}）"
            else:
                msg = f"✅ 已撤回 {cancelled_cnt} 笔「{h}」挂单，饰品已退回你的 Steam 库存"
        else:
            if repriced_cnt == cancelled_cnt and not cancel_errors:
                if pending_confirmation_cnt > 0 and pending_confirmation_cnt == repriced_cnt:
                    msg = (
                        f"📱 重挂操作成功：已撤回 {cancelled_cnt} 笔挂单并按 ¥{effective_buyer:.2f} "
                        f"重挂 {repriced_cnt} 笔，待手机 Steam App 确认"
                    )
                elif pending_confirmation_cnt > 0:
                    msg = (
                        f"📱 重挂操作成功：已撤回 {cancelled_cnt} 笔挂单并按 ¥{effective_buyer:.2f} "
                        f"重挂 {repriced_cnt} 笔（其中 {pending_confirmation_cnt} 笔待手机 Steam App 确认）"
                    )
                else:
                    msg = f"✅ 已撤回 {cancelled_cnt} 笔偏高挂单，并按 ¥{effective_buyer:.2f} 重新上架 {repriced_cnt} 笔"
            else:
                err_hint = relist_errors[0] if relist_errors else (cancel_errors[0] if cancel_errors else "")
                notes: List[str] = []
                if pending_confirmation_cnt > 0:
                    notes.append(f"{pending_confirmation_cnt} 笔重挂操作成功，待手机 Steam App 确认")
                if err_hint:
                    notes.append(err_hint)
                suffix = f"（{'；'.join(notes)}）" if notes else ""
                msg = f"⚠️ 已撤回 {cancelled_cnt}/{len(candidates)} 笔偏高挂单，并按 ¥{effective_buyer:.2f} 重新上架 {repriced_cnt} 笔{suffix}"
        return {
            "ok": cancelled_cnt > 0 and not cancel_errors and not relist_errors,
            "outcomeUnknown": bool(unknown_count),
            "needsReconciliation": bool(unknown_count),
            "cancelled": cancelled_cnt,
            "repriced": repriced_cnt,
            "pendingConfirmation": pending_confirmation_cnt,
            "requiresConfirmation": pending_confirmation_cnt > 0,
            "newBuyerCny": effective_buyer if action != "cancel_only" else 0.0,
            "errors": cancel_errors + relist_errors,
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

        with self._valuations_lock:
            account = self._current_account_guard()
            target_app_id = int(app_id or next(
                (v.group.app_id for v in self.valuations if v.group.market_hash_name == h),
                self.config.app_id or 730,
            ))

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
                ask1 = float(ask1 or 0.0)
        except Exception:
            tiers, bid1, ask1 = [], 0.0, 0.0
        quote_is_real = math.isfinite(ask1) and ask1 > 0
        quote_source = "orderbook"
        if not quote_is_real:
            tiers, bid1 = [], 0.0
            try:
                po_res = self.client.fetch_price_overview(
                    h, fast_mode=True, **self._app_id_kwargs(target_app_id)
                )
                if isinstance(po_res, tuple):
                    ask1 = float(po_res[0] or 0.0)
                else:
                    ask1 = float(po_res or 0.0)
            except Exception:
                ask1 = 0.0
            quote_is_real = math.isfinite(ask1) and ask1 > 0
            quote_source = "priceoverview_lowest"
        real_orderbook = quote_source == "orderbook" and bool(tiers)
        real_tiers = tiers or [OrderTier(ask1, 1, 1)]
        real_bid = bid1
        if not quote_is_real:
            quote_source = "catalog_default"
            ask1 = float(cat_meta.get("defaultAskCny") or 6.50)
            bid1 = 0.0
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
        real_history = history if history and len(history) >= 2 else []
        if not real_history:
            hist_fresh = False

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

        # Synthetic display data and simulated costs never enter the sell queue.
        with self._valuations_lock:
            if account != self._current_account_guard():
                return {}
            self._remember_fresh_history(h, real_history, hist_fresh, app_id=target_app_id)
            for idx, existing in enumerate(self.valuations):
                if not quote_is_real or (existing.group.app_id, existing.group.market_hash_name) != (target_app_id, h):
                    continue
                history_for_trade = history
                if not real_history and existing.metrics.history:
                    history_for_trade = PriceHistory(
                        existing.metrics.history, getattr(history, "status", "unavailable")
                    )
                updated = self.engine.evaluate_item(
                    existing.group, real_tiers, real_bid, history_for_trade, ext_min
                )
                updated.quote_source = quote_source
                updated.history_fetched_at = hist_fetched_at if real_history else existing.history_fetched_at
                updated.cost_source = existing.cost_source
                updated.cost_is_estimated = existing.cost_is_estimated
                updated.effective_cost_cny = existing.effective_cost_cny
                updated.override_buyer_cny = existing.override_buyer_cny
                updated.reservation_floor_cny = existing.reservation_floor_cny
                self._apply_current_settings_to_valuation(updated)
                self.valuations[idx] = updated
                self._observe_price_feedback(updated)
                break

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
        val.quote_is_placeholder = not quote_is_real
        val.quote_source = quote_source
        val.watch_is_display_only = not (real_orderbook and real_history and (hist_fresh or hist_fetched_at > 0))
        self._apply_current_settings_to_valuation(val)
        with self._valuations_lock:
            if account != self._current_account_guard():
                return {}
            self.market_watch_valuations[h] = val
        return self.get_state_payload(_watch_item=val)["items"][0]

    def get_state_payload(self, *, _watch_item: Optional[ItemValuation] = None) -> Dict[str, Any]:
        self.touch_heartbeat()
        strat = self.config.strategy.upper()
        pyr = self.config.enable_pyramid
        blocked = self.listed_ledger.get_blocked_asset_ids()
        items_out: List[Dict[str, Any]] = []
        sellable_total = 0
        cooldown_total = 0
        by_hash_listings = self._collect_my_listings_by_hash()
        if _watch_item is None and any(h not in {v.group.market_hash_name for v in self.valuations} for h in by_hash_listings):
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
        if _watch_item is not None:
            combined_entries = [(True, False, _watch_item)]
        my_listed_total = 0
        my_active_listed_total = 0
        my_pending_total = 0
        my_unverified_total = 0
        my_overpriced_total = 0
        my_stale_total = 0
        for idx, (is_market_watch, is_my_listed_only, v) in enumerate(combined_entries):
            g = v.group
            m = v.metrics
            # Illustrative data belongs only to the watch chart, never to
            # valuation metrics, the inventory cache or relist decisions.
            illustrative = is_market_watch and len(m.history) < 2
            chart_history = self._synthesize_fallback_history(m.ask1_cny) if illustrative else m.history
            unit_cost = (
                getattr(v, "effective_cost_cny", 0.0)
                or g.unit_buy_cost_cny
            )
            config_floor = self.config.reservation_floor()
            has_override = bool(v.override_buyer_cny and v.override_buyer_cny > 0)
            blocked_by_guard = bool(
                g.excluded_self_use
                or getattr(v, "quote_is_placeholder", False)
                or v.halted_by_circuit_breaker
                or (has_override and not v.override_allowed(config_floor))
            )
            active_for_sell = [] if blocked_by_guard else filter_batches_for_ledger(
                v, strat, pyr, blocked, reference=False, reservation_floor_cny=config_floor
            )
            quantities = self._item_quantities(g, active_for_sell)
            if not is_market_watch:
                sellable_total += quantities["sellableQuantity"]
                cooldown_total += quantities["cooldownQuantity"]
            matrix = self._batches_matrix(v, blocked, unit_cost)
            current_batches = [] if blocked_by_guard else self._state_batches(
                v, strat, pyr, blocked, unit_cost, reference=False
            )
            below_reservation = bool(
                not v.override_allowed(config_floor) if has_override else v.reservation_blocks(strat)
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
                bid1_cny=float(m.bid1_cny or 0.0),
                daily_volume_7d=float(m.daily_volume_7d or 0.0),
                unit_buy_cost_cny=float(unit_cost or 0.0),
                is_pump=bool(v.halted_by_circuit_breaker),
                quote_is_placeholder=bool(getattr(v, "quote_is_placeholder", False)),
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
                my_stale_total += int(my_summary.get("myStaleCount") or 0)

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
                    "myMaxAgeHours": my_summary.get("myMaxAgeHours"),
                    "myMaxAgeDays": my_summary.get("myMaxAgeDays"),
                    "myMaxAgeText": my_summary.get("myMaxAgeText", ""),
                    "myAgeEstimated": bool(my_summary.get("myAgeEstimated", False)),
                    "myStaleCount": int(my_summary.get("myStaleCount") or 0),
                    "myStaleStage": my_summary.get("myStaleStage", "normal"),
                    "myStaleListingIds": my_summary.get("myStaleListingIds", []),
                    "myStaleSuggestedBuyerCny": float(my_summary.get("myStaleSuggestedBuyerCny") or 0.0),
                    "staleThresholdDays": float(my_summary.get("staleThresholdDays") or 3.0),
                    "myListingTiers": my_summary["myListingTiers"],
                    "hashName": g.market_hash_name,
                    "priceCachedAt": float(getattr(v, "cached_at", 0.0) or 0.0),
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
                    "tradeProtectedQuantity": (
                        sum(
                            1
                            for a in list(getattr(g, "trade_protected_asset_ids", []) or [])
                            if str(a) not in blocked
                        )
                        if getattr(g, "trade_protected_asset_ids", None)
                        else int(getattr(g, "trade_protected_quantity", 0) or 0)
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
                    "reservationReason": (v.reservation_reason or v.deadline_reason) if below_reservation else "",
                    "notSellableReason": not_sellable_reason,
                    "notSellableText": not_sellable_text,
                    "unitBuyCost": unit_cost,
                    "costSource": getattr(v, "cost_source", "") or "估算成本",
                    "ask1": m.ask1_cny,
                    "bid1": m.bid1_cny,
                    "bid1Volume": m.bid1_volume,
                    "historyStatus": m.history_status,
                    "historyNote": m.history_note,
                    "limitUpside": m.limit_upside,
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
                    "quoteIsPlaceholder": bool(getattr(v, "quote_is_placeholder", False)),
                    "quoteSource": v.quote_source,
                    "batches": current_batches,
                    "batchesMatrix": matrix,
                    "historyIsIllustrative": illustrative,
                    "history": self._build_ui_daily_history(chart_history, days=30),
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
        bg_market_refreshing = bool(
            self._tier2_in_progress or self._listing_price_refresh_in_progress
        )
        price_cache_ttl_sec = int(getattr(self.config, "price_cache_ttl_sec", 1800) or 1800)
        session_expired = bool(
            is_steam_cookie_expired(self.config.steam_login_secure)
            or getattr(self.client, "last_session_auth_failed", False)
        )
        protected_ctx_err = getattr(self.client, "last_protected_context_error", "")
        listing_sync_snap = copy.deepcopy(self.listing_sync_state)
        interrupted_count = len(self.listed_ledger.get_interrupted_relists())
        local_warning = getattr(self, "_last_local_warning", "")
        cache_warning = getattr(self.snapshot_cache, "last_save_warning", "")
        rev_payload = {
            "lastLocalWarning": local_warning,
            "lastCacheWarning": cache_warning,
            "interruptedRelistCount": interrupted_count,
            "dataSource": self.data_source,
            "strategy": strat,
            "staleRepriceDays": float(getattr(self.config, "stale_reprice_days", 3.0) or 3.0),
            "enablePyramid": pyr,
            "patrolEnabled": bool(self.config.patrol_enabled),
            "targetSellByDate": getattr(self.config, "target_sell_by_date", "") or "",
            "lastSyncMessage": last_sync_message,
            "sessionExpired": session_expired,
            "protectedContextError": protected_ctx_err,
            "ledgerOrderCount": len(self.purchase_ledger.orders),
            "inventorySync": {
                "state": sync.get("state", ""),
                "inProgress": sync_in_progress,
                "currentIndex": int(sync.get("currentIndex") or 0),
                "totalGroups": int(sync.get("totalGroups") or 0),
                "phaseText": sync_phase,
            },
            "listingSync": {
                "state": listing_sync_snap.get("state", ""),
                "inProgress": bool(listing_sync_snap.get("inProgress")),
                "rateLimited": bool(listing_sync_snap.get("rateLimited")),
                "updatedAt": float(listing_sync_snap.get("updatedAt") or 0.0),
                "phaseText": str(listing_sync_snap.get("phaseText") or ""),
            },
            "backgroundMarketRefreshing": bg_market_refreshing,
            "items": [
                (
                    it["id"],
                    it["quantity"],
                    it["sellableQuantity"],
                    it["cooldownQuantity"],
                    it["excludedSelfUse"],
                    it["myListedCount"],
                    it["myActiveListedCount"],
                    it["myPendingCount"],
                    it["myUnverifiedCount"],
                    round(float(it["ask1"] or 0.0), 4),
                    it["bid1"], it["bid1Volume"], it["historyStatus"],
                    it["deadlineBuyer"], it["t14Buyer"],
                    int(float(it["priceCachedAt"] or 0.0)),
                    round(float(it["unitBuyCost"] or 0.0), 4),
                    round(float(it["overrideBuyer"] or 0.0), 4),
                )
                for it in items_out
            ],
        }
        rev_hash = hashlib.sha1(
            json.dumps(rev_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]
        with self._state_seq_lock:
            if getattr(self, "_last_rev_hash", None) != rev_hash:
                self._state_seq += 1
                self._last_rev_hash = rev_hash
            seq_num = self._state_seq
        data_revision = f"{seq_num}:{rev_hash}"
        return {
            "lastLocalWarning": local_warning,
            "lastCacheWarning": cache_warning,
            "interruptedRelistCount": interrupted_count,
            "strategy": strat,
            "staleRepriceDays": float(getattr(self.config, "stale_reprice_days", 3.0) or 3.0),
            "targetSellByDate": getattr(self.config, "target_sell_by_date", "") or "",
            "deadlineUrgentHours": float(getattr(self.config, "deadline_urgent_hours", 36.0) or 36.0),
            "lastPatrolReport": copy.deepcopy(self.last_patrol_report),
            "enablePyramid": pyr,
            "patrolEnabled": self.config.patrol_enabled,
            "dataSource": self.data_source,
            "dataRevision": data_revision,
            "priceCacheTtlSec": price_cache_ttl_sec,
            "backgroundMarketRefreshing": bg_market_refreshing,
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
            "autoLoginOnlyInProgress": bool(self.auto_login_in_progress),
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
            "myStaleTotal": my_stale_total,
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
                "steam_direct": self.config.steam_direct and not self.config.proxy_url,
                "steam_proxy_fallback": self.config.steam_proxy_fallback,
                "steam_route": self.client.steam_route_label(),
                "has_buff_session": bool(self.config.buff_session),
                "has_steamdt_key": bool(self.config.steamdt_api_key),
                "has_csqaq_token": bool(self.config.csqaq_api_token),
                "min_price_cny": self.config.min_price_cny,
                "min_acceptable_price_cny": self.config.min_acceptable_price_cny,
                "stale_reprice_days": float(getattr(self.config, "stale_reprice_days", 3.0) or 3.0),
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
                    new_cost = (
                        round(float(unit_cost), 2)
                        if unit_cost >= 0
                        else v.group.unit_buy_cost_cny
                    )
                    new_sell_date = (
                        str(sell_by_date).strip()
                        if sell_by_date is not None
                        else None
                    )
                    if new_sell_date is not None:
                        if not PersistenceManager.save_item_sell_by_date(
                            hash_name, new_sell_date, self.config.exclusion_file
                        ):
                            return False
                    if unit_cost == 0:
                        if not PersistenceManager.clear_manual_buy_cost(
                            hash_name, self.config.exclusion_file
                        ):
                            return False
                    elif unit_cost > 0:
                        if not PersistenceManager.save_manual_buy_cost(
                            hash_name, new_cost, self.config.exclusion_file
                        ):
                            return False

                    if unit_cost >= 0:
                        v.group.unit_buy_cost_cny = new_cost
                        v.effective_cost_cny = new_cost
                        v.cost_is_estimated = False
                        v.cost_source = "手动设置成本" if unit_cost > 0 else ""
                    v.override_buyer_cny = (
                        round(float(override_buyer), 2)
                        if (override_buyer and override_buyer > 0)
                        else None
                    )
                    if new_sell_date is not None:
                        v.group.target_sell_by_date = new_sell_date
                    self.engine.recompute_deadline_for_valuation(v)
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
        elif not re.search(r"steamRefresh_steam\b", text, re.I):
            first_tok = re.split(r"[;\s\"']", text)[0].strip()
            if re.match(r"^7656119\d{10}(?:(?:\|\||%7C%7C)[^\s;\"'=]+)?$", first_tok, re.I):
                out["steam_login_secure"] = first_tok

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

    def _sync_account_identity(
        self, prev_sid: str, new_sid: str, prev_sec: str = "", new_sec: str = ""
    ) -> None:
        prev_s = str(prev_sid or "").strip()
        new_s = str(new_sid or "").strip()
        if prev_s != new_s:
            self._clear_account_runtime_state(new_steam_id=new_s)
        elif str(new_sec or "") != str(prev_sec or ""):
            self._reset_auth_and_channel_state()

    def _clear_account_runtime_state(self, new_steam_id: str = "") -> None:
        """Reset all in-memory account-scoped valuations, active listings, and snapshot caches.

        Called on explicit logout (`clear_login_session`) and whenever `steam_id`
        changes to a different account, preventing cross-account state leakage.
        """
        with self._valuations_lock:
            self._account_generation = getattr(self, "_account_generation", 0) + 1
            self._listing_price_refresh_generation = getattr(self, "_listing_price_refresh_generation", 0) + 1
            self._listing_price_refresh_in_progress = False
            SteamFeeCalculator.reset_defaults()
            self._tier2_generation = getattr(self, "_tier2_generation", 0) + 1
            self._tier2_in_progress = False
            self.valuations = []
            self.market_watch_valuations = {}
            self.my_listing_valuations = {}
            self._last_real_inventory_synced_at = 0.0
            self._stale_fallback_asset_ids = set()
            self.data_source = "empty"
            self.last_sync_message = "账号已切换或已登出，等待拉取新账号库存"
            self.last_diff = {}
            self.last_patrol_report = None
            self.session_expired = False
            self.protected_context_error = ""
            self._settings_revision += 1
        with self._active_listings_lock:
            self.active_market_listings = []
            self._active_listings_revision += 1
        try:
            self.inventory_sync.cancel()
        except Exception:
            pass
        try:
            self.batch_coordinator.reset_for_account_change()
        except Exception:
            pass
        try:
            self.batch_relist_coordinator.reset_for_account_change()
        except Exception:
            pass
        self.client.last_protected_context_error = ""
        self.client.last_inventory_auth_suspected_expired = False
        self.listed_ledger.active_steam_id = str(new_steam_id or "").strip()
        self._set_listing_sync_state(
            state="idle",
            inProgress=False,
            rateLimited=False,
            usingCachedSnapshot=False,
            phaseText="",
            lastError="",
            updatedAt=0.0,
        )
        self.snapshot_cache = InventorySnapshotCache(
            getattr(self.config, "inventory_cache_file", "inventory_cache.json"),
            str(new_steam_id or ""),
        )
        self._reset_auth_and_channel_state()
        self._restore_fallback_assets()

    def save_config_dict(self, payload: Dict[str, Any]) -> None:
        self.touch_heartbeat()
        payload = _validated_settings(payload)
        previous_route = (self.config.steam_direct, self.config.proxy_url, self.config.steam_proxy_fallback)
        for key in ("remember_login", "enable_pyramid", "patrol_enabled", "enabled_app_ids"):
            if key in payload:
                setattr(self.config, key, payload[key])
        if "strategy" in payload and payload.get("strategy"):
            st = str(payload.get("strategy")).strip().upper()
            if st in ("T1", "T14", "DEADLINE"):
                self.config.strategy = st
        if "target_sell_by_date" in payload:
            self.config.target_sell_by_date = str(payload.get("target_sell_by_date") or "").strip()
            with self._valuations_lock:
                self._settings_revision += 1
                for v in [*self.valuations, *self.my_listing_valuations.values(),
                          *self.market_watch_valuations.values()]:
                    self._apply_current_settings_to_valuation(v)
        if "deadline_urgent_hours" in payload:
            self.config.deadline_urgent_hours = max(0.1, round(payload["deadline_urgent_hours"], 1))
        if "price_cache_ttl_sec" in payload:
            self.config.price_cache_ttl_sec = payload["price_cache_ttl_sec"]
        if "stale_reprice_days" in payload:
            self.config.stale_reprice_days = max(0.5, min(90.0, round(payload["stale_reprice_days"], 1)))
            with self._valuations_lock:
                self._settings_revision += 1

        prev_sec = str(self.config.steam_login_secure or "")
        prev_sid = str(self.config.steam_id or "")
        smart_parsed_sec = False
        raw_smart = str(payload.get("smart_cookie_paste") or payload.get("steam_login_secure") or "").strip()
        if raw_smart:
            parsed = self.smart_parse_cookie_input(raw_smart)
            if parsed["steam_login_secure"]:
                self.config.steam_login_secure = parsed["steam_login_secure"]
                smart_parsed_sec = True
            if parsed["session_id"] and not payload.get("session_id"):
                self.config.session_id = parsed["session_id"]
            if parsed["steam_id"]:
                self.config.steam_id = parsed["steam_id"]

        # P1-12: Only proxy_url may be cleared by an empty string; secrets require
        # non-empty values or an explicit `clear_<key>: true` flag.
        for key in (
            "steam_login_secure",
            "session_id",
            "proxy_url",
            "buff_session",
            "steamdt_api_key",
            "csqaq_api_token",
        ):
            # P1-17: Never let raw multi-cookie paste overwrite smart_parse_cookie_input().
            if key in payload and payload[key] is not None:
                val = str(payload[key]).strip()
                if key == "steam_login_secure":
                    if smart_parsed_sec:
                        continue
                    if val and (
                        re.search(r"steamRefresh_steam\b", val, re.I)
                        or "=" in val
                        or not re.match(
                            r"^7656119\d{10}(?:(?:\|\||%7C%7C)[^\s;\"'=]+)?$", val, re.I
                        )
                    ):
                        continue
                if key == "proxy_url" or val:
                    setattr(self.config, key, val)

        for secret_key, clear_flag in (
            ("buff_session", "clear_buff_session"),
            ("steamdt_api_key", "clear_steamdt_api_key"),
            ("csqaq_api_token", "clear_csqaq_api_token"),
        ):
            if payload.get(clear_flag) is True and not str(payload.get(secret_key) or "").strip():
                setattr(self.config, secret_key, "")

        if "steam_direct" in payload:
            self.config.steam_direct = payload["steam_direct"]
            if self.config.steam_direct:
                self.config.proxy_url = ""
        elif payload.get("proxy_url"):
            self.config.steam_direct = False
        if "steam_proxy_fallback" in payload:
            self.config.steam_proxy_fallback = payload["steam_proxy_fallback"]
        if previous_route != (self.config.steam_direct, self.config.proxy_url, self.config.steam_proxy_fallback):
            self.client._system_read_until = 0.0
            # A real server cooldown on either JSON or SSR channel still applies after switching routes.
            self.client.reset_listings_channel_state(preserve_active_breakers=True)
            if not self.client.has_active_listings_breaker():
                self._set_listing_sync_state(
                    state="idle", rateLimited=False, lastError="", phaseText="网络设置已更新"
                )

        floor_changed = False
        for key in ("min_price_cny", "min_acceptable_price_cny", "pricing_floor_ratio"):
            if key in payload:
                val = payload[key]
                setattr(self.config, key, None if val is None else round(val, 2))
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

        new_sid = str(self.config.steam_id or "")
        self._sync_account_identity(prev_sid, new_sid, prev_sec, self.config.steam_login_secure)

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
        prev_sid = self.config.steam_id
        sec = self.config.steam_login_secure
        m_id = re.match(r"^(7656119\d{10})(?:\|\||$)", urllib.parse.unquote(sec))
        if m_id:
            self.config.steam_id = m_id.group(1)
        self._sync_account_identity(prev_sid, self.config.steam_id, sec, sec)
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
        """Remove persisted and in-memory Steam/BUFF cookies and clear account runtime state."""
        self.touch_heartbeat()
        with self._valuations_lock:
            self._logout_generation = getattr(self, "_logout_generation", 0) + 1
        prev_sid, prev_sec = self.config.steam_id, self.config.steam_login_secure
        self.config.steam_login_secure = ""
        self.config.session_id = ""
        self.config.steam_id = ""
        self.config.buff_session = ""
        self.config.buff_device_id = ""
        self.config.login_session_saved_at = ""
        self.config.remember_login = False
        PersistenceManager.save_config(self.config, include_secrets=False)
        self.buff_client.steam_session_id = ""
        self.buff_client.steam_login_secure = ""
        self.buff_client.buff_session = ""
        self.buff_client.buff_device_id = ""
        self.buff_client.cookie_jar = http.cookiejar.CookieJar()
        self._sync_account_identity(prev_sid, "", prev_sec, "")
        if not str(prev_sid or "").strip():
            self._clear_account_runtime_state(new_steam_id="")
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
        return True, "已清除登录状态；当前会话的 Cookie 与内存缓存均已移除。"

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

        with self._valuations_lock:
            manual = PersistenceManager.load_manual_buy_costs(self.config.exclusion_file)
            for v in self.valuations:
                if self._apply_manual_cost(v, manual):
                    continue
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
            if not PersistenceManager.save_buy_costs(
                {
                    v.group.market_hash_name: v.group.unit_buy_cost_cny
                    for v in self.valuations
                },
                self.config.exclusion_file,
            ):
                self._warn_local_failure("BUFF 购入成本保存失败")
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
                enabled_apps = (
                    self.config.get_enabled_app_ids()
                    if hasattr(self.config, "get_enabled_app_ids")
                    else [int(self.config.app_id)]
                )
                probe_app_id = int(enabled_apps[0]) if enabled_apps else int(self.config.app_id)
                url = (
                    f"https://steamcommunity.com/inventory/"
                    f"{self.config.steam_id}/{probe_app_id}/{self.config.context_id}?l=schinese&count=20"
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
    def _apply_manual_cost(v: ItemValuation, manual: Dict[str, float]) -> bool:
        cost = manual.get(v.group.market_hash_name, 0.0)
        if cost <= 0:
            return False
        v.group.unit_buy_cost_cny = v.effective_cost_cny = cost
        v.cost_source = "手动设置成本"
        v.cost_is_estimated = False
        return True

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
        force_listing_sync: bool = False,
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
        start = self.inventory_sync.start
        return start(
            async_mode=async_mode,
            sync_buff=sync_buff,
            force_restart=force_restart,
            incremental=incremental,
            **supported_kwargs(start, force_listing_sync=force_listing_sync),
        )

    def _stored_history(self, hash_name: str, app_id: int) -> List[Any]:
        """Last persisted curve for this item, regardless of freshness."""
        data = self.snapshot_cache.get_valuation_copy(hash_name, app_id=app_id) or {}
        metrics = data.get("metrics") or {}
        try:
            metrics_obj = MarketMetrics.from_cache_dict(metrics)
        except Exception:
            return []
        return list(metrics_obj.history)

    def _cached_history(self, hash_name: str, app_id: int) -> List[Any]:
        """Reuse the cached 30-day curve when it is younger than the TTL."""
        if not self.snapshot_cache.history_is_fresh(
            hash_name,
            self.config.market_cache_ttl_sec,
            stale_tail_sec=float(getattr(self.config, "history_stale_tail_sec", 86400)),
            app_id=app_id,
        ):
            return []
        return self._stored_history(hash_name, app_id)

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
        app_id = self.config.app_id if app_id is None else app_id
        prev_fetched = self.snapshot_cache.history_fetched_at(hash_name, app_id=app_id)
        cached = self._cached_history(hash_name, app_id)
        if cached and not force_refresh:
            return cached, prev_fetched, False
        if skip_history:
            return cached, prev_fetched, False
        account = self._current_account_guard()
        try:
            hist = self.client.fetch_history(
                hash_name, fast_mode=True, **self._app_id_kwargs(app_id)
            )
        except Exception:
            hist = []
        if hist and len(hist) >= 2:
            if self.config.currency == 23 and account == self._current_account_guard():
                self.pricing_feedback.observe_history(account[1], app_id, hash_name, hist)
            return list(hist), time.time(), True
        # Failure: keep the previous curve AND its previous fetch time, so the
        # next sync still sees it as stale and retries (never "renewed").
        status = "sparse" if hist else getattr(hist, "status", "unavailable")
        curve = cached or self._stored_history(hash_name, app_id) or hist or []
        return PriceHistory(curve, status), prev_fetched, False

    def _remember_fresh_history(
        self, hash_name: str, history: List[Any], freshly_fetched: bool, *, app_id: int
    ) -> None:
        """Persist a real fetch made by the explorer / listing paths."""
        if not freshly_fetched or not history:
            return
        try:
            self.snapshot_cache.steam_id = self.config.steam_id
            self.snapshot_cache.record_history(hash_name, history, app_id=app_id)
        except Exception as exc:
            self._warn_local_failure("历史曲线保存失败", exc)

    @staticmethod
    def _build_ui_daily_history(
        history: List[Any],
        days: int = 30,
        *,
        now: Optional[dt.datetime] = None,
    ) -> List[Dict[str, Any]]:
        """Aggregate UTC prints into local calendar days clipped by calendar lower bound,
        and attach true 7-calendar-day `ma7` per bar."""
        if not history:
            return []
        if now is not None:
            now_local = now.astimezone() if now.tzinfo is not None else now
            now_utc = (
                now.astimezone(dt.timezone.utc).replace(tzinfo=None)
                if now.tzinfo is not None
                else dt.datetime.utcnow()
            )
        else:
            now_local = dt.datetime.now()
            now_utc = dt.datetime.utcnow()
        today_local = now_local.date()
        min_day = today_local - dt.timedelta(days=max(1, int(days)) - 1)

        buckets: Dict[dt.date, List[Any]] = {}
        for p in history:
            ts = getattr(p, "timestamp", None)
            if ts is None:
                continue
            try:
                price_f = float(getattr(p, "price_cny", 0.0))
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(price_f) and price_f > 0.0):
                continue
            ts_utc_naive = (
                ts.astimezone(dt.timezone.utc).replace(tzinfo=None)
                if ts.tzinfo is not None
                else ts
            )
            if ts_utc_naive > now_utc:
                continue
            local_date = ts_utc_naive.replace(tzinfo=dt.timezone.utc).astimezone().date()
            if local_date > today_local:
                continue
            buckets.setdefault(local_date, []).append(p)

        day_stats: Dict[dt.date, Tuple[float, int]] = {}
        for d, pts in buckets.items():
            vol = sum(max(0, int(getattr(p, "volume", 0) or 0)) for p in pts)
            if vol > 0:
                price = (
                    sum(
                        float(p.price_cny) * max(0, int(getattr(p, "volume", 0) or 0))
                        for p in pts
                    )
                    / vol
                )
            else:
                price = sum(float(p.price_cny) for p in pts) / len(pts)
            day_stats[d] = (price, vol)

        all_days = sorted(day_stats.keys())
        out: List[Dict[str, Any]] = []
        for d in all_days:
            if d < min_day:
                continue
            price, vol = day_stats[d]
            win_start = d - dt.timedelta(days=6)
            ma7_prices = [day_stats[x][0] for x in all_days if win_start <= x <= d]
            ma7 = sum(ma7_prices) / len(ma7_prices) if ma7_prices else price
            out.append(
                {
                    "date": d.isoformat(),
                    "label": d.strftime("%m-%d"),
                    "price": round(price, 4),
                    "ma7": round(ma7, 4),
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
        refreshed = int(diff.get("refreshedPriceCount") or 0)
        if incremental and refreshed > 0:
            text += f" · 刷新行情 {refreshed} 款"
        if warnings:
            text += f" · {warnings} 件盘口降级"
        return text

    def fetch_real_inventory(
        self,
        _allow_cookie_refresh: bool = True,
        progress_cb: Optional[Any] = None,
        cancel_event: Optional[Any] = None,
        incremental: bool = True,
        force_listing_sync: bool = False,
    ) -> Tuple[bool, str]:
        """Pull the real CS2 inventory and rebuild `self.valuations`.

        `incremental=True` (default) prices missing or stale market data and
        restores the remaining valuations from `inventory_cache.json`.
        `incremental=False` re-prices every sellable item and force-pulls the
        30-day curve when the last real fetch is older than
        `history_force_refresh_min_gap_sec` (v2.6 anti-double-click guard).
        """
        self.touch_heartbeat()
        if not self.config.steam_id or not self.config.steam_login_secure:
            return False, "请先在【账号连接向导】第 ① 步粘贴你的 steamLoginSecure Cookie！"
        started_at = time.time()
        with self._valuations_lock:
            my_acct_gen = int(getattr(self, "_account_generation", 0) or 0)
            my_steam_id = str(self.config.steam_id or "")
            self._tier2_generation += 1
            self._tier2_in_progress = False

        def _account_stale() -> bool:
            with self._valuations_lock:
                return (
                    int(getattr(self, "_account_generation", 0) or 0) != my_acct_gen
                    or str(self.config.steam_id or "") != my_steam_id
                )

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

            (
                excl_set,
                incl_set,
                saved_costs,
                excl_corrupted,
                excl_err,
            ) = PersistenceManager.load_tri_state_prefs_checked(
                self.config.exclusion_file
            )
            self.exclusion_file_corrupted = bool(excl_corrupted)
            self.exclusion_file_error = str(excl_err or "")
            if excl_corrupted:
                with self._valuations_lock:
                    excl_set = {
                        v.group.market_hash_name
                        for v in self.valuations
                        if getattr(v.group, "excluded_self_use", False)
                    }
            saved_sell_dates = PersistenceManager.load_sell_by_dates(
                self.config.exclusion_file
            )
            setattr(self.client, "_included_set", incl_set)
            ledger_latest: Dict[str, float] = {}
            for rec in self.purchase_ledger.snapshot_orders():
                rec_hash = str(getattr(rec, "market_hash_name", "") or "").strip().lower()
                rec_ts = int(getattr(rec, "purchased_at", 0) or 0)
                if rec_ts > 10**12:
                    rec_ts //= 1000
                if rec_hash and rec_ts > 0:
                    ledger_latest[rec_hash] = max(
                        ledger_latest.get(rec_hash, 0.0), float(rec_ts)
                    )
            inventory_fetch_started_at = time.time()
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
            except Exception as exc:
                self._warn_local_failure("挂单账本迁移失败", exc)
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
            enabled_app_set = set(
                self.config.get_enabled_app_ids()
                if hasattr(self.config, "get_enabled_app_ids")
                else [int(self.config.app_id)]
            )
            failed_apps: Dict[int, str] = dict(
                getattr(self.client, "last_failed_app_ids", None) or {}
            )
            fallback = {app: set(ids) for app, ids in self.snapshot_cache.stale_fallback_assets.items()}
            incomplete_apps = set(failed_apps)
            if getattr(self.client, "last_protected_context_error", ""):
                incomplete_apps.add(730)
            if (getattr(self.client, "last_inventory_auth_suspected_expired", False)
                    or getattr(self.client, "last_session_auth_failed", False)):
                incomplete_apps.update(enabled_app_set)
            secondary_app_warnings: List[str] = []
            if failed_apps and self.snapshot_cache.is_valid_for(self.config.steam_id):
                by_key = {(int(g.app_id), g.market_hash_name): g for g in groups}
                for cached_v in self.snapshot_cache.snapshot_valuations(excl_set):
                    cg = cached_v.group
                    aid_int = int(cg.app_id)
                    if aid_int not in failed_apps or aid_int not in enabled_app_set:
                        continue
                    for stale_aid in list(cg.asset_ids or []) + list(cg.cooldown_asset_ids or []):
                        if stale_aid:
                            fallback.setdefault(str(aid_int), set()).add(str(stale_aid))
                    key = (aid_int, cg.market_hash_name)
                    if key not in by_key:
                        groups.append(cg)
                        by_key[key] = cg
                for aid_int, err_txt in failed_apps.items():
                    if aid_int in enabled_app_set:
                        secondary_app_warnings.append(
                            f"AppID {aid_int} 库存拉取失败，已暂留上次缓存 ({err_txt})"
                        )

            # Guardrail: if contextid=16 (7-day trade-protected cooldown bucket) had a
            # transient HTTP/429 failure or suspected auth expiry, merge back cached
            # 7-day cooldown assets from self.snapshot_cache so 7-day CD items never vanish!
            if (
                getattr(self.client, "last_protected_context_error", "")
                or getattr(self.client, "last_inventory_auth_suspected_expired", False)
                or getattr(self.client, "last_session_auth_failed", False)
            ) and self.snapshot_cache.is_valid_for(self.config.steam_id):
                by_key = {(int(g.app_id), g.market_hash_name): g for g in groups}
                for cached_v in self.snapshot_cache.snapshot_valuations(excl_set):
                    cg = cached_v.group
                    if int(cg.app_id) not in enabled_app_set or int(cg.app_id) not in incomplete_apps:
                        continue
                    if not cg.cooldown_asset_ids:
                        continue
                    for caid in cg.cooldown_asset_ids:
                        if caid:
                            fallback.setdefault(str(cg.app_id), set()).add(str(caid))
                    key = (int(cg.app_id), cg.market_hash_name)
                    if key not in by_key:
                        # Fresh contextid=2 did not return marketable assets for this group;
                        # never resurrect stale marketable asset_ids from cache.
                        cg.asset_ids = []
                        groups.append(cg)
                        by_key[key] = cg
                    else:
                        eg = by_key[key]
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
            price_ttl = float(getattr(self.config, "price_cache_ttl_sec", 1800) or 1800)
            cd_price_ttl = float(
                getattr(self.config, "cooldown_price_cache_ttl_sec", 21600) or 21600
            )
            diff = self.snapshot_cache.compute_diff(
                groups, price_ttl_sec=price_ttl, cooldown_price_ttl_sec=cd_price_ttl
            )
            self.last_diff = diff

            # Only newly bought items need a fresh BUFF ledger pull (one page).
            if diff.get("addedCount") and self.config.buff_session:
                try:
                    self.sync_buff_orders("")
                    saved_costs = PersistenceManager.load_tri_state_prefs(
                        self.config.exclusion_file
                    )[2]
                except Exception as exc:
                    self._warn_local_failure("增量 BUFF 买单同步失败", exc)

            # Sellable items first so the user's real queue is ready first.
            for g in groups:
                g.target_sell_by_date = saved_sell_dates.get(g.market_hash_name, "")
            ordered = sorted(
                groups,
                key=lambda g: (bool(g.excluded_self_use), g.market_hash_name),
            )
            new_keys = set(diff.get("newItemKeys") or [])
            stale_currency_keys = set(diff.get("staleCurrencyItemKeys") or [])
            stale_price_keys = set()
            if incremental:
                stale_price_keys = set(diff.get("stalePriceItemKeys") or [])
                all_fetch_targets = new_keys | stale_currency_keys | stale_price_keys
            else:
                # Full refresh: every sellable item, plus excluded items that
                # have never been priced.
                all_fetch_targets = {
                    (g.app_id, g.market_hash_name)
                    for g in ordered
                    if (not g.excluded_self_use) or (g.app_id, g.market_hash_name) in new_keys
                } | stale_currency_keys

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
                key = (g.app_id, g.market_hash_name)
                if key not in all_fetch_targets:
                    continue
                is_sellable_now = bool(len(g.asset_ids) > 0 and not g.excluded_self_use)
                if not defer_tier2 or is_sellable_now:
                    tier1_targets.add(key)
                else:
                    tier2_deferred_targets.add(key)

            manual = PersistenceManager.load_manual_buy_costs(self.config.exclusion_file)
            real_vals: List[ItemValuation] = []
            price_warnings: List[str] = list(secondary_app_warnings)
            hardcoded_failures = 0
            refreshed_price_count = 0
            failed_keys: set = set()
            fetched_groups = 0
            total_to_fetch = len(tier1_targets)
            cat_by_hash = {str(e["hashName"]): dict(e) for e in HOT_MARKET_CATALOG}
            with self._valuations_lock:
                had_existing_valuations = bool(self.valuations)
                # Protect fallback assets before publishing incremental inventory.
                if not _account_stale():
                    pending_fallback = {app: sorted(ids) for app, ids in fallback.items()}
                    if self.snapshot_cache.stale_fallback_assets != pending_fallback:
                        self.snapshot_cache.stale_fallback_assets = pending_fallback
                        self._restore_fallback_assets()
                        self.snapshot_cache.save()

            def _publish_live_valuation(published_val: ItemValuation) -> None:
                key = (published_val.group.app_id, published_val.group.market_hash_name)
                with self._valuations_lock:
                    if (
                        int(getattr(self, "_account_generation", 0) or 0) != my_acct_gen
                        or str(self.config.steam_id or "") != my_steam_id
                    ):
                        return
                    cur_list = list(self.valuations)
                    rep_idx = next(
                        (
                            i
                            for i, item_v in enumerate(cur_list)
                            if (item_v.group.app_id, item_v.group.market_hash_name) == key
                        ),
                        None,
                    )
                    live_cur = cur_list[rep_idx] if rep_idx is not None else None
                    self._merge_user_overrides_locked(
                        published_val, live_cur, initial_costs=saved_costs
                    )
                    self._apply_current_settings_to_valuation(published_val)
                    if published_val.quote_source and not published_val.restored_from_cache:
                        self._observe_price_feedback(published_val)
                    if live_cur is None or live_cur.cost_source != "手动设置成本":
                        self._apply_manual_cost(published_val, manual)
                    if not had_existing_valuations:
                        self.valuations = list(real_vals)
                    else:
                        if rep_idx is not None:
                            cur_list[rep_idx] = published_val
                        else:
                            cur_list.append(published_val)
                        self.valuations = cur_list
                    self.data_source = "real"
            for index, g in enumerate(ordered, start=1):
                key = (g.app_id, g.market_hash_name)
                if cancel_event is not None and cancel_event.is_set():
                    return False, "库存同步已取消"

                if g.market_hash_name in manual:
                    g.unit_buy_cost_cny = manual[g.market_hash_name]
                    cost_source = "手动设置成本"
                else:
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

                cached_entry = self.snapshot_cache.get_valuation_copy(g.market_hash_name, app_id=g.app_id)
                is_verified_cny_cache = bool(cached_entry) and (
                    key not in stale_currency_keys
                )
                is_deferred = key in tier2_deferred_targets
                if is_verified_cny_cache and (key not in all_fetch_targets or is_deferred):
                    try:
                        val = ItemValuation.from_cache_dict(cached_entry, g)
                        self.engine.recompute_deadline_for_valuation(val)
                        if val.cached_at <= 0:
                            val.cached_at = 1.0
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
                        _publish_live_valuation(val)
                        continue
                    except Exception:
                        # corrupted cache entry -> re-price in the foreground
                        cached_entry = None
                        tier1_targets.add(key)
                        total_to_fetch = len(tier1_targets)

                if is_deferred:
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
                    prov_val = self.engine.evaluate_item(
                        g,
                        [OrderTier(price_cny=est_ask1, tier_volume=10, cumulative_volume=10)],
                        0.0,
                        [],
                        None,
                    )
                    prov_val.cost_source = cost_source
                    prov_val.quote_is_placeholder = True
                    # Keep the placeholder out of inventory_cache.json until the
                    # background worker produces a real price.
                    failed_keys.add(key)
                    real_vals.append(prov_val)
                    if not _account_stale():
                        _publish_live_valuation(prov_val)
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
                    last_fetch = self.snapshot_cache.history_fetched_at(g.market_hash_name, app_id=g.app_id)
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
                price_refreshed = False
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
                    val.quote_source = "orderbook"
                    price_refreshed = True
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
                        val.quote_source = "priceoverview_lowest"
                        price_refreshed = True
                        price_warnings.append(
                            f"{g.market_hash_name}: 订单簿失败，已用最低挂单价 ¥{ask1:.2f}"
                        )
                    except Exception as exc2:
                        if is_verified_cny_cache:
                            val = ItemValuation.from_cache_dict(cached_entry, g)
                            self.engine.recompute_deadline_for_valuation(val)
                            if g.asset_ids and not val.batches_t1:
                                val.batches_t1, val.batches_t14 = self.engine.rebuild_batches(
                                    g, val.metrics, val.t1_buyer_cny, val.t14_buyer_cny
                                )
                            if val.cached_at <= 0:
                                val.cached_at = 1.0
                            if hist_is_fresh_fetch:
                                val.metrics.history = hist
                            price_warnings.append(
                                f"{g.market_hash_name}: 实时盘口限流/失败 ({exc2})，暂沿用上次缓存价"
                            )
                        else:
                            hardcoded_failures += 1
                            failed_keys.add(key)
                            val = self.engine.evaluate_item(
                                g,
                                [],
                                0.0,
                                [],
                                None,
                            )
                            val.quote_is_placeholder = True
                            detail = (
                                f"价格概览: {exc2}；订单簿: {exc}"
                                if str(exc2) and str(exc) and str(exc2) != str(exc)
                                else str(exc2 or exc)
                            )
                            price_warnings.append(
                                f"{g.market_hash_name}: 盘口全部失败 ({detail})"
                            )
                if _account_stale():
                    return False, "账号已切换，已中止旧账号库存同步"
                if val is not None:
                    if price_refreshed and key in stale_price_keys:
                        refreshed_price_count += 1
                    val.cost_source = cost_source
                    val.history_fetched_at = hist_fetched_at
                    real_vals.append(val)
                    _publish_live_valuation(val)
                    # v1.8: real-time per-item persistence. Closing the window
                    # at 6/14 no longer throws away the 6 priced items.
                    if key not in failed_keys and not _account_stale():
                        try:
                            self.snapshot_cache.steam_id = self.config.steam_id
                            self.snapshot_cache.upsert_valuation(val)
                        except Exception as exc:
                            self._warn_local_failure("库存估值保存失败", exc)

            diff["refreshedPriceCount"] = refreshed_price_count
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

            (
                latest_excl,
                _,
                latest_costs,
                latest_excl_corrupted,
                latest_excl_err,
            ) = PersistenceManager.load_tri_state_prefs_checked(
                self.config.exclusion_file
            )
            if latest_excl_corrupted:
                self.exclusion_file_corrupted = True
                self.exclusion_file_error = str(latest_excl_err or "")
                latest_excl = excl_set
            latest_sell_dates = PersistenceManager.load_sell_by_dates(
                self.config.exclusion_file
            )
            with self._valuations_lock:
                if (
                    int(getattr(self, "_account_generation", 0) or 0) != my_acct_gen
                    or str(self.config.steam_id or "") != my_steam_id
                ):
                    return False, "账号已切换，已中止旧账号库存同步"
                live_by_key = {
                    (v.group.app_id, v.group.market_hash_name): v for v in self.valuations
                }
                manual = PersistenceManager.load_manual_buy_costs(self.config.exclusion_file)
                for rv in real_vals:
                    self._merge_user_overrides_locked(
                        rv,
                        live_by_key.get((rv.group.app_id, rv.group.market_hash_name)),
                        disk_excl_set=latest_excl,
                        disk_costs=latest_costs,
                        disk_sell_dates=latest_sell_dates,
                        initial_costs=saved_costs,
                    )
                    self._apply_current_settings_to_valuation(rv)
                    self._apply_manual_cost(rv, manual)
                self._tier2_generation += 1
                self.valuations = real_vals
                self.data_source = "real"
                self._last_real_inventory_synced_at = inventory_fetch_started_at
                for app in enabled_app_set - incomplete_apps:
                    self.snapshot_cache.stale_fallback_assets.pop(str(app), None)
                self._restore_fallback_assets()
                # Publish the clean app flags and their inventory together, under the account guard.
                self.snapshot_cache.steam_id = my_steam_id
                cache_vals = [v for v in real_vals if (v.group.app_id, v.group.market_hash_name) not in failed_keys]
                if cache_vals:
                    self.snapshot_cache.sync_from_valuations(cache_vals)
                else:
                    self.snapshot_cache.save()
            # Only buy costs are written here: the user's self-use memory must
            # never be rebuilt from a background inventory pull.
            if not PersistenceManager.save_buy_costs(
                {
                    v.group.market_hash_name: v.group.unit_buy_cost_cny
                    for v in real_vals
                },
                self.config.exclusion_file,
            ):
                self._warn_local_failure("库存购入成本保存失败")
            # v2.5 (Scheme B): rebuild listing valuations from local snapshot /
            # ledger with zero network calls, then reconcile Steam listings in a
            # background thread so a QueryMyListings 429 never blocks READY.
            self._rebuild_my_listing_valuations_from_sources(fetch_market_metrics=False)
            should_sync_listings = bool(
                force_listing_sync
                or diff.get("removedCount")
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
            else:
                self._start_background_stale_listing_pricing()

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

    def try_sync_cookies_from_cdp(
        self,
        allow_refresh: bool = False,
        allow_account_switch: bool = False,
        force_extract: bool = False,
    ) -> bool:
        """Attempts to pull logged-in Steam & BUFF cookies directly from Edge memory via CDP."""
        if not allow_refresh and not force_extract and not self.config.remember_login:
            return False
        extracted = (
            refresh_steam_session_via_cdp(self.cdp_port)
            if allow_refresh
            else extract_cookies_from_cdp(self.cdp_port)
        )
        changed = False
        new_sec = str(extracted.get("steam_login_secure") or "")
        extracted_sid = str(extracted.get("steam_id") or "").strip()
        prefix = re.match(r"^(7656119\d{10})(?:\|\||$)", urllib.parse.unquote(new_sec))
        if prefix:
            if extracted_sid and prefix.group(1) != extracted_sid:
                return False
            extracted_sid = prefix.group(1)
        prev_sid = str(self.config.steam_id or "")

        # P0-8: Enforce same-account steam_id validation on ALL paths unless
        # caller explicitly allows switching accounts (e.g. interactive login).
        if (
            prev_sid
            and extracted_sid
            and extracted_sid != prev_sid
            and not allow_account_switch
        ):
            return False

        account_switched = bool(
            allow_account_switch and prev_sid and extracted_sid and extracted_sid != prev_sid
        )

        if new_sec:
            cur_sec = str(self.config.steam_login_secure or "")
            # Never overwrite a valid non-expired cookie with an expired one
            # (unless explicitly switching to a different account with a valid cookie).
            if (
                account_switched
                or not cur_sec
                or is_steam_cookie_expired(cur_sec)
                or not is_steam_cookie_expired(new_sec)
            ):
                self.config.steam_login_secure = new_sec
                self.config.steam_id = extracted_sid or self.config.steam_id
                if extracted.get("session_id"):
                    self.config.session_id = extracted["session_id"]
                self._sync_account_identity(prev_sid, self.config.steam_id, cur_sec, new_sec)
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
        2. Injects username, password, and optional 5-digit guard code automatically
           (only on verified official Steam HTTPS origin; stops sending password once submitted).
        3. Polls CDP `Network.getAllCookies` until a fresh `steamLoginSecure` appears.
        4. Automatically navigates the tab to `buff.163.com/account/login/steam` and
           auto-clicks `#imageLogin` on Steam OpenID to capture BUFF `session`.
        5. Always closes the auxiliary login tab in `finally` and triggers
           `sync_buff_orders()` + `fetch_real_inventory()` automatically.
        """
        self.touch_heartbeat()
        if self.auto_login_in_progress:
            return True, "自动登录流程已在运行中，请稍候..."

        self.auto_login_in_progress = True
        self.auto_login_status = "🚀 正在拉起内置登录通道并自动填入账号密码..."

        start_logout_gen = int(getattr(self, "_logout_generation", 0) or 0)

        def _worker() -> None:
            tab_id = ""
            ws_url = ""
            try:
                prev_sec = str(self.config.steam_login_secure or "")
                has_explicit_creds = bool(username.strip() and password)

                # 1. Open Steam login page in CDP (retry while Edge finishes booting)
                login_url = "https://steamcommunity.com/login/home/?goto=my%2Finventory%2F"
                tab_info = None
                cdp_deadline = time.monotonic() + 8.0
                while time.monotonic() < cdp_deadline:
                    tab_info = open_cdp_tab(self.cdp_port, login_url)
                    if tab_info:
                        break
                    time.sleep(0.5)
                if not tab_info:
                    self.auto_login_status = (
                        "⚠️ 未检测到内置浏览器的调试端口 (127.0.0.1:%d)。"
                        "请关闭残留的 SteamAutoLister 窗口后重新打开软件再试。" % self.cdp_port
                    )
                    return
                tab_id = str(tab_info.get("id", ""))
                ws_url = str(tab_info.get("webSocketDebuggerUrl", ""))

                autofill_js = build_steam_autofill_js(
                    username=username.strip(),
                    password=password,
                    two_factor_code=guard_code.strip(),
                )
                guard_only_js = build_steam_autofill_js(
                    username="",
                    password="",
                    two_factor_code=guard_code.strip(),
                )

                # 2. Poll up to 90s for steamLoginSecure to appear in browser memory
                deadline = time.monotonic() + 90.0
                steam_logged_in = False
                credentials_submitted = False
                while time.monotonic() < deadline:
                    if int(getattr(self, "_logout_generation", 0) or 0) != start_logout_gen:
                        self.auto_login_status = "已清除登录状态，自动登录已中止"
                        return
                    if ws_url:
                        if has_explicit_creds and not credentials_submitted:
                            step_res = evaluate_js_on_tab(ws_url, autofill_js)
                            if step_res == "CREDENTIALS_SUBMITTED":
                                credentials_submitted = True
                                self.auto_login_status = (
                                    "📱 已自动提交账号密码！若有手机令牌提示，请在手机 Steam App 点击「批准」..."
                                )
                            elif step_res == "UNSAFE_ORIGIN":
                                self.auto_login_status = (
                                    "⚠️ 登录页已跳转至非 Steam 官方域名，已停止自动填表以保护账号安全"
                                )
                        elif guard_code.strip():
                            evaluate_js_on_tab(ws_url, guard_only_js)

                    synced = self.try_sync_cookies_from_cdp(
                        allow_refresh=False,
                        allow_account_switch=True,
                        force_extract=True,
                    )
                    cur_sec = str(self.config.steam_login_secure or "")
                    if synced and cur_sec:
                        # If user submitted explicit credentials while a previous session existed,
                        # require the cookie to actually change so an old Edge session cannot short-circuit.
                        if has_explicit_creds and prev_sec and cur_sec == prev_sec:
                            pass
                        else:
                            steam_logged_in = True
                            break
                    time.sleep(1.0)

                if not steam_logged_in:
                    self.auto_login_status = (
                        "⚠️ 登录等待超时（90秒），请重新点击登录并在弹出页完成验证"
                    )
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
                    buff_deadline = time.monotonic() + 10.0
                    while time.monotonic() < buff_deadline:
                        evaluate_js_on_tab(ws_url, openid_js)
                        self.try_sync_cookies_from_cdp(
                            allow_refresh=False,
                            allow_account_switch=False,
                            force_extract=True,
                        )
                        if (
                            self.config.buff_session
                            and self.config.buff_session != session_before
                        ):
                            break
                        time.sleep(1.0)

                if tab_id:
                    close_cdp_tab(self.cdp_port, tab_id)
                    tab_id = ""

                if int(getattr(self, "_logout_generation", 0) or 0) != start_logout_gen:
                    self.auto_login_status = "已清除登录状态，自动登录已中止"
                    return
                # 4. Automatically pull BUFF orders and real Steam inventory!
                self.auto_login_status = "📦 正在全自动拉取 BUFF 历史买单与 Steam 真实库存（约 1-3 分钟）..."
                try:
                    self.sync_buff_orders("")
                except Exception as exc:
                    self._warn_local_failure("自动登录 BUFF 买单同步失败", exc)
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
                if tab_id:
                    close_cdp_tab(self.cdp_port, tab_id)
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
            raw_host = self.headers.get("Host")
            if raw_host is None:
                return False, 403, "Missing Host"
            host_hdr = str(raw_host).strip()
            if not host_hdr or "@" in host_hdr or any(ch.isspace() for ch in host_hdr):
                return False, 403, "Invalid Host"
            if "/" in host_hdr or "\\" in host_hdr or "?" in host_hdr or "#" in host_hdr:
                return False, 403, "Invalid Host"
            try:
                parsed_host = urllib.parse.urlparse(f"http://{host_hdr}")
                if parsed_host.username is not None or parsed_host.password is not None:
                    return False, 403, "Invalid Host"
                hh = (parsed_host.hostname or "").lower()
                if hh not in ("127.0.0.1", "localhost"):
                    return False, 403, "Forbidden Host"
                if exp_port > 0:
                    if parsed_host.port is None or parsed_host.port != exp_port:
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

            # P0-10: Unconditionally require X-CSRF-Token on all POST endpoints
            # (with JSON body fallback solely for sendBeacon on /api/window_closed).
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
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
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
                csp_nonce = secrets.token_urlsafe(16)
                if os.path.exists(html_path):
                    with open(html_path, "r", encoding="utf-8") as f:
                        html_str = f.read()
                    # Attach per-request nonce to inline <script> blocks (leaving external <script src=...> intact)
                    html_str = re.sub(
                        r"<script(?=\s*>)",
                        f'<script nonce="{csp_nonce}"',
                        html_str,
                    )
                    bridge_script = (
                        DESKTOP_BRIDGE_JS
                        .replace("__SAF_CSP_NONCE__", csp_nonce)
                        .replace("__SAF_CSRF_TOKEN_JSON__", json.dumps(csrf_token))
                    )
                    if "</body>" in html_str and "/api/heartbeat" not in html_str:
                        html_str = html_str.replace("</body>", bridge_script + "</body>", 1)
                    content = html_str.encode("utf-8")
                else:
                    content = b"<h1>Apple UI HTML not found</h1>"
                csp_header = (
                    "default-src 'none'; "
                    f"script-src 'self' 'nonce-{csp_nonce}' https://cdn.tailwindcss.com https://unpkg.com; "
                    "style-src 'self' 'unsafe-inline'; "
                    "img-src 'self' data:; "
                    "font-src 'self' data:; "
                    "connect-src 'self'; "
                    "worker-src blob:; "
                    "child-src blob:; "
                    "object-src 'none'; "
                    "base-uri 'self'; "
                    "form-action 'self'; "
                    "frame-ancestors 'none'"
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Content-Security-Policy", csp_header)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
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
            elif self.path.startswith("/api/batch_relist/status"):
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, keep_blank_values=True)
                status = backend.batch_relist_coordinator.status
                options = {}
                for name, key in (("sinceSeq", "since_seq"), ("maxResults", "max_results")):
                    if name not in query:
                        continue
                    try:
                        value = int(query[name][0])
                    except ValueError:
                        self._send_json({"ok": False, "error": "invalid " + name}, status=400)
                        return
                    if name == "maxResults" and value < 0:
                        self._send_json({"ok": False, "error": "invalid maxResults"}, status=400)
                        return
                    options[key] = value
                self._send_json(status(**options))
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
            elif self.path == "/api/pricing_feedback":
                self._send_json(backend.pricing_feedback_action(body))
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
                force_probe = bool(body.get("forceProbe", False))
                async_mode = bool(body.get("async_mode", False))
                if async_mode:
                    backend._start_background_listing_sync(
                        fetch_market_metrics=fetch_metrics,
                        force_probe=force_probe,
                    )
                    self._send_json(
                        {
                            "ok": True,
                            "started": True,
                            "state": backend.get_state_payload(),
                        }
                    )
                    return
                rep = backend.sync_my_active_listings(
                    fetch_market_metrics=fetch_metrics,
                    fast_mode=True,
                    force_probe=force_probe,
                )
                rep["state"] = backend.get_state_payload()
                self._send_json(rep)
            elif self.path == "/api/refresh_item_quote":
                hash_name = str(body.get("hashName") or body.get("hash_name") or "").strip()
                raw_app_id = body.get("appId", body.get("app_id"))
                try:
                    item_app_id = int(raw_app_id) if raw_app_id else None
                except Exception:
                    item_app_id = None
                rep = backend.refresh_item_quote_if_stale(
                    hash_name=hash_name,
                    app_id=item_app_id,
                    force=bool(body.get("force", False)),
                )
                self._send_json(rep)
            elif self.path == "/api/verify_unverified_listings":
                pages = body.get("maxPages", body.get("max_pages", 5))
                if type(pages) is not int or pages <= 0:
                    self._send_json({"ok": False, "error": "maxPages 必须为正整数"}, status=400)
                    return
                rep = backend.verify_unverified_listings(max_pages=pages)
                rep["state"] = backend.get_state_payload()
                self._send_json(rep)
            elif self.path == "/api/resolve_unverified_listings":
                ids = body.get("assetIds")
                name = body.get("hashName", body.get("hash_name", ""))
                resolution = body.get("resolution", "sold")
                if not isinstance(name, str) or resolution not in ("sold", "cancelled"):
                    self._send_json({"ok": False, "error": "请指定有效的待核对资产和处理方式"}, status=400)
                    return
                rep = backend.resolve_unverified_listings(
                    asset_ids=ids, hash_name=name, resolution=resolution,
                )
                if not rep["ok"]:
                    self._send_json(rep, status=400)
                    return
                rep["state"] = backend.get_state_payload()
                self._send_json(rep)
            elif self.path == "/api/reprice_my_listing":
                rep = backend.reprice_or_cancel_my_listings(
                    hash_name=body.get("hashName"),
                    listing_ids=body.get("listingIds"),
                    action=body.get("action"),
                    target_buyer_cny=body.get("targetBuyerCny", 0.0),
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
                is_smart = mode == "smart"
                is_full = not bool(incremental)
                force_listing_sync = bool(
                    body.get("force_listing_sync", is_smart or is_full)
                )
                sync_buff = bool(
                    body.get(
                        "sync_buff",
                        is_smart
                        and bool(backend.config.buff_session)
                        and len(backend.purchase_ledger.orders) == 0,
                    )
                )
                sync_result = backend.start_inventory_sync(
                    async_mode=async_mode,
                    sync_buff=sync_buff,
                    force_restart=bool(body.get("force_restart", False)),
                    incremental=bool(incremental),
                    force_listing_sync=force_listing_sync,
                )
                sync_result["state"] = backend.get_state_payload()
                self._send_json(sync_result)
            elif self.path == "/api/batch_sell/preview":
                self._send_json(backend.preview_batch_sell())
            elif self.path == "/api/batch_sell":
                self._send_json(backend.start_batch_sell(body))
            elif self.path == "/api/batch_sell/abort":
                self._send_json(backend.batch_coordinator.abort())
            elif self.path == "/api/batch_relist/preview":
                try:
                    self._send_json(backend.preview_batch_relist(body))
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
            elif self.path == "/api/batch_relist":
                try:
                    self._send_json(backend.start_batch_relist(body))
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=400)
            elif self.path == "/api/batch_relist/abort":
                self._send_json(backend.batch_relist_coordinator.abort())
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
    heartbeat_timeout_sec: float = 45.0,
    close_grace_sec: float = 2.0,
    poll_interval_sec: float = 0.25,
    sleep_resume_grace_sec: float = 25.0,
) -> None:
    """
    Keeps the local HTTP server alive even when msedge.exe delegates the window
    to a background Edge process and exits in 0.1s.

    Uses `time.monotonic()` exclusively and detects OS sleep/hibernation resume
    jumps (`tick_gap > max(5.0, poll_interval_sec * 10)`) to grant a recovery
    grace window so waking a laptop never prematurely kills the local backend.
    """
    start_wait = time.monotonic()
    prev_tick = start_wait
    resume_grace_until = 0.0
    sleep_jump_threshold = max(5.0, float(poll_interval_sec) * 10.0)
    effective_resume_grace = min(
        float(sleep_resume_grace_sec),
        max(5.0, float(heartbeat_timeout_sec) * 0.6),
    )

    while True:
        now = time.monotonic()
        tick_gap = now - prev_tick
        prev_tick = now
        if tick_gap > sleep_jump_threshold:
            resume_grace_until = max(resume_grace_until, now + effective_resume_grace)
            if not backend.has_connected:
                # Shift startup deadline forward by the sleep gap so startup never times out across sleep.
                start_wait += tick_gap

        if not backend.has_connected:
            if (now - start_wait) >= startup_grace_sec:
                break
        else:
            close_ts = backend.close_requested_ts
            if close_ts is not None and (now - close_ts) >= close_grace_sec:
                break
            if now >= resume_grace_until and (now - backend.last_active_ts) >= heartbeat_timeout_sec:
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


