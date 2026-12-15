# SteamAutoFlip v3.0 Wave 1（资金与交易安全红线）零技术债修复架构规格

- **适用代码基线**：`SteamAutoFlip` v2.9 工作树（Python 3.8+，零外部 `pip` 依赖）
- **覆盖缺陷（共 11 项）**：`P0-1`、`P0-2`、`P0-3`、`P0-4`、`P0-5`、`P1-4`、`P1-5`、`P1-6`、`P1-7`、`P1-8`、`P2-4`
- **涉及源码文件（7 个）**：`src/models.py`、`src/steam_client.py`、`src/listing_patrol_mixin.py`、`src/storage.py`、`src/buff_sync.py`、`src/batch_sell_flow.py`、`src/apple_server.py`
- **配套回归测试**：`tests/test_v30_wave1_trading_safety.py` + 同步更新 `tests/test_v29_unverified_history_reconcile.py` 中 3 处旧断言/前置状态

---

## 一、全局架构契约与核心不变量

1. **CNY 价格强校验契约（`P0-1`）**：当 `config.currency == 23` 时，`fetch_price_overview` 必须在剥离数字前校验原始价格字符串包含 `¥` 或 `￥` 且不含任何外币符号或外币代码（`$`, `€`, `£`, `USD`, `EUR` 等），并验证解析结果满足 `math.isfinite(price) and price > 0`，杜绝外币降级价静默污染定价与汇率基准。
2. **写请求零重放 + 未知态强制锁仓契约（`P0-2`, `P0-3`）**：
   - 所有非 `GET` 写请求（`POST /market/sellitem/`、`POST /market/removelisting/`）在网络超时、断连、5xx 或 HTTP 429 下**严格执行 1 次、绝不自动重放**。
   - `cancel_market_listing` 仅在结构化状态码 `self._listing_http_status(e) in (400, 404, 405)` 时回退 `CancelSellListing`，彻底消除 `listing_id` 含 `"400"/"404"/"405"` 子串触发的误重放。
   - `SellResult` 新增结构化字段 `outcome_unknown: bool = False`（`http_status == 0`、`>= 500` 或 `2xx` 非法 JSON 时置 `True`）；所有发单调用方（批量上架、临期巡检重挂、手动改价重挂）遇 `outcome_unknown` 或未捕获异常一律调用 `ledger.mark_unverified(...)` 锁仓，严禁回退解锁。
3. **三集合对账单调保守契约（`P0-4`）**：
   - 只要任一分类出现结构异常、游标 `< cTotal` 却返回空页、`bMore=True` 却返回空页、或达到 `max_pages` 仍 `bMore=True`，必须同步置 `last_listings_categories_ok[cat] = False` 且 `last_listings_fetch_complete = False`。
   - 分页游标严格按当页实际 `len(raw_rows)` 推进（不再硬编码 `page_size=50` 步长），防止短页跳单。
   - SSR 回退严禁覆盖已标记为不完整的分类状态。
4. **UTC vs Local 双时钟契约（`P1-4`）**：
   - `ActiveListing.listed_at` 语义固定为 **UTC-naive**（或 tz-aware UTC）；`to_cache_dict()` 显式绑定 `dt.timezone.utc` 后取 `.timestamp()`，消除跨重启 `-8h` 漂移。
   - `patrol_decision` 明确区分 `now_utc`（与 `listed_at` 计算挂单时长 `age_hours`/`age_days`）与 `now`（与用户本地截止日 `deadline_dt` 计算 `hours_left`）；测试传入单个 naive `now` 且未传 `now_utc` 时，两者兼容回退为该 `now`。
5. **正向证据优先 + 库存新鲜度 + TOCTOU 屏障（`P1-6`, `P1-7`）**：
   - `reconcile_unverified_with_sold_events` 中 `/market/history` 正向售出证据严格优先于本地库存集合；库存回退仅在 `data_source == "real"` 且 `listed_at < _last_real_inventory_synced_at` 时采信。
   - `_sync_listings_once` 在发网络请求前采样 `fetch_started_at` 与 `_active_listings_revision`：台账对账跳过 `updated_at >= snapshot_ts` 的条目，内存 `active_market_listings` 仅在版本号未变时替换。
   - `BatchSellCoordinator._sell_one` 发单前二次调用 `self.ledger.is_blocked(asset_id)`。
6. **并发锁层次与原子持久化（`P0-5`, `P1-8`, `P2-4`）**：
   - 抽取统一 `_merge_user_overrides_locked` 覆盖全部 5 条估值发布路径；`fetch_real_inventory()` 入口立即递增 `_tier2_generation`。
   - 锁顺序红线：`self._valuations_lock` → `self._active_listings_lock` → `self.listed_ledger._lock` / `self.snapshot_cache._lock` / `self.purchase_ledger._lock`，严禁反向嵌套。
   - `ListedAssetLedger.load()` 损坏时备份 `*.corrupt.<ts>.bak` 并置 `load_corrupted=True` 禁止静默覆写，`save()` 不再吞错；`PurchaseLedger` 补齐 `RLock`、`_atomic_write_json` 与单条脏订单隔离。

---

## 二、既有单测兼容性核查矩阵

| 现有测试文件 | 测试用例 | 是否受影响 | 原因与同步调整方案 |
|---|---|---|---|
| `tests/test_v29_unverified_history_reconcile.py` | `LedgerTests.test_exact_evidence_inventory_priority_and_persistence` (L218-243) | **需要调整断言** | 原用例将 `"104"` 同时放入 `sold_asset_ids` 与 `inventory_asset_ids` 并断言 `"104"` 变为 `cancelled`（旧的错误优先级）。`P1-6` 修复后正向售出证据优先于本地库存：将 `"104"` 从 `sold_asset_ids` 移除以测试纯退回背包，或断言 `"104"` 变为 `sold`（`resolved_sold=3, returned_to_inventory=0`）。 |
| `tests/test_v29_unverified_history_reconcile.py` | `DesktopTests.test_refresh_rechecks_inventory_before_applying_history` (L367-376) 与 `test_http_routes_and_ui` (L574-580) | **需要补充前置状态** | 两处直接 mock `_current_inventory_asset_ids` 但未设置 `data_source="real"` 与 `_last_real_inventory_synced_at`（默认 `0.0`）。需在两处测试补充 `self.backend.data_source = "real"` 与 `self.backend._last_real_inventory_synced_at = 1700000100.0`（晚于 `listed_at = 1700000000`）。 |
| `tests/test_v27_listing_state_safety.py` | `TestV27SteamParsing.test_currency_2023_is_cny_not_zero` (L190) | **完全兼容** | `_parse_query_action_listings_response` 保持返回 2 元组 `(out, has_more)`，当页原始行数存入 `self._last_query_raw_row_count`。 |
| `tests/test_v29_listing_schema_and_ctx16_fix.py` | 全部用例（含 `test_secondary_category_429_after_active_uses_ssr_for_remaining_categories`） | **完全兼容** | `active` 完整拉取时 `categories_ok["active"]` 为 `True`，SSR 补全后 `complete=True` 保持通过。 |
| `tests/test_v29_seamless_refresh.py` | 全部用例 | **完全兼容** | `_merge_user_overrides_locked` 严格保留 `excluded_self_use`/`override_buyer_cny`/`unit_buy_cost_cny`。 |
| `tests/test_listing_patrol.py`、`test_v20_deadline_and_ui_metrics.py`、`test_v22_my_active_listings_and_cooldown_protection.py`、`test_v29_pricing_calibration.py` | 全部用例 | **完全兼容** | 均使用真实 `listing_id`、`status="listed"`，且 `patrol_decision` 兼容单参数 `now`。 |
| `tests/test_low_price_and_batch_sell.py`、`test_v23_listings_and_session_refresh.py`、`test_v25_startup_and_429_optimization.py`、`test_v26_audit_fixes.py` | 全部用例 | **完全兼容** | `SellResult.outcome_unknown` 默认 `False`；`_listing_http_status(RuntimeError("HTTP 404 (removelisting)"))` 返回 `404`；摘要字典保留所有既有键。 |

---

## 三、按文件落地的精确代码方案

### 1. `src/models.py`（`P0-2`）

**锚点**：`src/models.py:395-410`（`class SellResult`）

```python
@dataclass
class SellResult:
    """Structured result of one `POST /market/sellitem/` call."""

    asset_id: str
    market_hash_name: str
    success: bool
    requires_confirmation: bool = False
    needs_mobile_confirmation: bool = False
    needs_email_confirmation: bool = False
    http_status: int = 0
    session_expired: bool = False
    outcome_unknown: bool = False
    message: str = ""
    seller_cents: int = 0
    buyer_cny: float = 0.0
```

**不变量**：`outcome_unknown=True` 表示远端可能已受理该笔挂单但本地无法确认，所有调用方必须锁仓为 `STATUS_UNVERIFIED`。

---

### 2. `src/steam_client.py`（`P0-1`, `P0-2`, `P0-3`）

#### 2.1 顶部导入与外币正则常量
在 `src/steam_client.py` 顶部确认已 `import math`，并新增常量：
```python
_FOREIGN_CURRENCY_RE = re.compile(
    r"[$€£₽₩₺₴₫฿]|\b(?:USD|EUR|GBP|RUB|HKD|TWD|JPY|KRW|AUD|CAD|SGD|BRL|MXN|PLN|CHF|INR|MYR|PHP|THB|VND|IDR)\b",
    re.IGNORECASE,
)
```

#### 2.2 `request_text` 429 分支禁止写请求重放（`P0-3`）
**锚点**：`src/steam_client.py:392-405`

```python
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    if attempt < retries and not is_write:
                        base_backoff = (
                            float(backoff_429_override)
                            if backoff_429_override is not None
                            else float(self.config.backoff_429_sec)
                        )
                        wait_s = min(90.0, base_backoff * attempt)
                        time.sleep(wait_s)
                        continue
                    raise RuntimeError(f"HTTP 429 ({url})") from e
                raise RuntimeError(f"HTTP {e.code} ({url})") from e
```

#### 2.3 `fetch_price_overview` CNY 币种强校验（`P0-1`）
**锚点**：`src/steam_client.py:1360-1374`

```python
        if not data.get("success"):
            raise RuntimeError(f"价格概览查询失败: {market_hash_name}")
        raw_orig = str(data.get("lowest_price") or data.get("median_price") or "").strip()
        if not raw_orig:
            raise RuntimeError(f"价格概览无有效价格: {market_hash_name}")
        if int(getattr(self.config, "currency", 23) or 23) == 23:
            has_cny_symbol = ("¥" in raw_orig) or ("￥" in raw_orig)
            has_foreign = bool(_FOREIGN_CURRENCY_RE.search(raw_orig))
            if not has_cny_symbol or has_foreign:
                raise RuntimeError(
                    f"价格概览返回非 CNY 币种 ({raw_orig!r})，已拒绝以防错价: {market_hash_name}"
                )
        raw = raw_orig.replace("¥", "").replace("￥", "").replace(" ", "").strip()
        if "," in raw and "." in raw:
            raw = raw.replace(",", "")  # 1,234.56 -> 1234.56
        elif "," in raw:
            raw = raw.replace(",", ".")  # 0,95 -> 0.95
        match = re.search(r"\d+(?:\.\d+)?", raw)
        if not match:
            raise RuntimeError(f"价格概览无有效价格: {market_hash_name}")
        price = float(match.group(0).replace(",", "."))
        if not math.isfinite(price) or price <= 0:
            raise RuntimeError(f"价格概览价格无效: {market_hash_name}")
        return price
```

#### 2.4 `_post_form_with_status` 彻底移除重试循环（`P0-3`）
**锚点**：`src/steam_client.py:1658-1680`

```python
        opener = self._build_opener()
        self._throttle(write=True, url=url)
        req = urllib.request.Request(
            url, data=body, headers=headers, method="POST"
        )
        try:
            with opener.open(req, timeout=20) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                text = resp.read().decode("utf-8", errors="replace")
                return status, text
        except urllib.error.HTTPError as e:
            status = int(e.code)
            try:
                text = e.read().decode("utf-8", errors="replace")
            except Exception:
                text = str(e)
            # Never replay mutating POST (even on HTTP 429 / 5xx).
            return status, text
        except Exception as e:
            # Never blindly replay mutating POST /market/sellitem/ on ambiguous
            # network/timeout exceptions; surface the error for reconciliation.
            return 0, f"网络/超时异常（未重放以防重复上架）: {e}"
```

#### 2.5 `sell_item_structured` 标记 `outcome_unknown`（`P0-2`）
**锚点**：`src/steam_client.py:1725-1749`

```python
        status, text = self._post_form_with_status(url, form, hdr)
        result.http_status = status

        if status == 0:
            result.outcome_unknown = True
            result.message = text or "上架请求超时或断连，结果未知，已锁定待核对"
            return result

        if status in (301, 302, 303, 307, 308) or status in (401, 403):
            result.session_expired = True
            result.message = "Steam 登录态已过期，请在账号连接向导重新登录"
            return result

        if status >= 500:
            result.outcome_unknown = True
            result.message = f"Steam 服务异常 (HTTP {status})，上架结果未知，已锁定待核对"
            return result

        stripped = (text or "").lstrip()
        if stripped.startswith("<"):
            result.session_expired = True
            result.message = "Steam 返回登录页/HTML，登录态已过期，请重新登录"
            return result

        try:
            data = json.loads(text)
        except Exception:
            if 200 <= status < 300:
                result.outcome_unknown = True
                result.message = (
                    f"Steam 返回 2xx 非 JSON 响应 (HTTP {status})，上架结果未知，已锁定待核对"
                )
            else:
                result.message = (
                    f"Steam 返回非 JSON 响应 (HTTP {status})，请检查登录态或加速器"
                )
            return result
        if not isinstance(data, dict):
            if 200 <= status < 300:
                result.outcome_unknown = True
                result.message = (
                    f"Steam 返回 2xx 异常结构 (HTTP {status})，上架结果未知，已锁定待核对"
                )
            else:
                result.message = f"Steam 返回结构异常 (HTTP {status})"
            return result
```

---

### 3. `src/listing_patrol_mixin.py`（`P0-3`, `P0-4`, `P1-4`, `P2-4`）

#### 3.1 `ActiveListing.age_days` 与 `to_cache_dict()`（`P1-4`）
**锚点**：`src/listing_patrol_mixin.py:68-89`

```python
    @property
    def age_days(self) -> float:
        if not self.listed_at:
            return 0.0
        listed_utc = (
            self.listed_at.astimezone(dt.timezone.utc).replace(tzinfo=None)
            if self.listed_at.tzinfo is not None
            else self.listed_at
        )
        return (dt.datetime.utcnow() - listed_utc).total_seconds() / 86400.0

    def to_cache_dict(self) -> Dict[str, Any]:
        """v2.5 (Scheme C): serializable snapshot for inventory_cache.json."""
        if self.listed_at is None:
            listed_at_ts = 0
        elif self.listed_at.tzinfo is not None:
            listed_at_ts = int(self.listed_at.astimezone(dt.timezone.utc).timestamp())
        else:
            # listed_at is UTC-naive (from utcfromtimestamp); bind UTC explicitly
            # so local-timezone .timestamp() never shifts by -UTC_OFFSET per restart.
            listed_at_ts = int(self.listed_at.replace(tzinfo=dt.timezone.utc).timestamp())
        return {
            "listing_id": str(self.listing_id or ""),
            "asset_id": str(self.asset_id or ""),
            "market_hash_name": str(self.market_hash_name or ""),
            "buyer_pays_cny": round(float(self.buyer_pays_cny or 0.0), 2),
            "listed_at_ts": listed_at_ts,
            "market_name_cn": str(self.market_name_cn or ""),
            "seller_receives_cny": round(float(self.seller_receives_cny or 0.0), 2),
            "status": str(self.status or "listed"),
            "item_type": str(self.item_type or ""),
            "is_commodity": bool(self.is_commodity),
            "market_low_cny": round(float(self.market_low_cny or 0.0), 2),
            "app_id": int(self.app_id or 730),
        }
```

#### 3.2 `patrol_decision` 完整双时钟实现（`P1-4`）
**锚点**：`src/listing_patrol_mixin.py:111-241`

```python
def patrol_decision(
    listed_at: Optional[dt.datetime],
    is_pump: bool = False,
    relist_after_days: float = 7.0,
    now: Optional[dt.datetime] = None,
    deadline_dt: Optional[dt.datetime] = None,
    listed_buyer_cny: float = 0.0,
    current_ask1_cny: float = 0.0,
    daily_volume_7d: float = 0.0,
    urgent_hours: float = 36.0,
    regime: str = "",
    strategy: str = "",
    vwap_7d_cny: float = 0.0,
    t14_buyer_cny: float = 0.0,
    now_utc: Optional[dt.datetime] = None,
) -> Tuple[bool, str]:
    """Decide whether an active listing should be cancelled and re-priced.

    Clock contract:
    - `listed_at` is UTC (UTC-naive or tz-aware) and is always compared against
      `now_utc` (falling back to `now` when explicitly injected in tests, or
      `dt.datetime.utcnow()` in production).
    - `deadline_dt` is local wall-clock (from user YYYY-MM-DD) when naive, and
      is compared against local `now` (or `dt.datetime.now()`). If `deadline_dt`
      is tz-aware, both sides are normalized to UTC.
    """
    if is_pump:
        return True, "🚨 防卖飞：挂单后出现放量暴涨，立即撤单重挂高位"

    def _to_utc_naive(val: Optional[dt.datetime]) -> Optional[dt.datetime]:
        if val is None:
            return None
        if val.tzinfo is not None:
            return val.astimezone(dt.timezone.utc).replace(tzinfo=None)
        return val

    def _to_local_naive(val: Optional[dt.datetime]) -> Optional[dt.datetime]:
        if val is None:
            return None
        if val.tzinfo is not None:
            return val.astimezone().replace(tzinfo=None)
        return val

    age_now_utc = (
        _to_utc_naive(now_utc)
        if now_utc is not None
        else (_to_utc_naive(now) if now is not None else dt.datetime.utcnow())
    )
    listed_at_utc = _to_utc_naive(listed_at)

    if deadline_dt is not None:
        if deadline_dt.tzinfo is not None:
            dl_utc = _to_utc_naive(deadline_dt)
            hours_left = (dl_utc - age_now_utc).total_seconds() / 3600.0  # type: ignore[operator]
        else:
            deadline_now_local = (
                _to_local_naive(now) if now is not None else dt.datetime.now()
            )
            hours_left = (deadline_dt - deadline_now_local).total_seconds() / 3600.0  # type: ignore[operator]
        if (
            0.0 < hours_left <= 12.0
            and current_ask1_cny > 0
            and listed_buyer_cny > 0
            and listed_buyer_cny > current_ask1_cny
        ):
            return (
                True,
                f"⏰ 临期必出改价：距促销截止仅剩 {max(0.0, hours_left):.1f} 小时仍未成交，主动撤单并降价抢跑",
            )
        if (
            hours_left <= float(urgent_hours)
            and current_ask1_cny > 0
            and listed_buyer_cny > current_ask1_cny
        ):
            return (
                True,
                f"⏰ 临期防滞销：距截止日仅剩 {hours_left:.1f} 小时，挂单价(¥{listed_buyer_cny:.2f})高于卖一(¥{current_ask1_cny:.2f})可能卖不出去，主动撤单改价",
            )
        if (
            hours_left <= 72.0
            and current_ask1_cny > 0
            and listed_buyer_cny > round(current_ask1_cny * 1.04, 2)
        ):
            return (
                True,
                f"⏰ 临期阶梯下调：距截止日剩 {hours_left / 24.0:.1f} 天，高位阶梯单(¥{listed_buyer_cny:.2f})高于卖一超 4%，主动撤单改挂快出价",
            )

    if current_ask1_cny > 0 and listed_buyer_cny > 0:
        diff_cny = listed_buyer_cny - current_ask1_cny
        age_hours = (
            max(0.0, (age_now_utc - listed_at_utc).total_seconds() / 3600.0)
            if listed_at_utc is not None
            else None
        )
        drop_vs_7d = (
            (1.0 - current_ask1_cny / vwap_7d_cny) if vwap_7d_cny > 0 else 0.0
        )
        reg = str(regime or "").upper()
        st = str(strategy or "").upper()

        if (
            reg == "BLEED"
            and diff_cny >= 0.05
            and listed_buyer_cny > round(current_ask1_cny * 1.05, 2)
            and (drop_vs_7d >= 0.07 or age_hours is None or age_hours >= 6.0)
        ):
            return (
                True,
                f"📉 阴跌防砸手里：市场进入阴跌期，挂单(¥{listed_buyer_cny:.2f})高出现卖一(¥{current_ask1_cny:.2f})超5%，主动撤单改挂快出价",
            )
        if (
            drop_vs_7d >= 0.08
            and diff_cny >= 0.05
            and listed_buyer_cny > round(current_ask1_cny * 1.10, 2)
        ):
            return (
                True,
                f"📉 大跌防砸手里：现卖一(¥{current_ask1_cny:.2f})较7日均价已跌{drop_vs_7d*100:.1f}%，挂单(¥{listed_buyer_cny:.2f})偏高超10%，主动撤单止损跟调",
            )
        if st == "T1" and diff_cny >= 0.05 and (
            listed_buyer_cny > round(current_ask1_cny * 1.12, 2)
            or (
                listed_buyer_cny > round(current_ask1_cny * 1.08, 2)
                and (age_hours is None or age_hours >= 4.0)
            )
        ):
            return (
                True,
                f"📉 T+1回落跟调：挂单(¥{listed_buyer_cny:.2f})偏离现卖一(¥{current_ask1_cny:.2f})过多，主动撤单贴近卖一快出",
            )
        if st == "T14" and diff_cny >= 0.05:
            anchor_high = max(
                round(current_ask1_cny * 1.25, 2),
                round(t14_buyer_cny * 1.12, 2) if t14_buyer_cny > 0 else 0.0,
            )
            if listed_buyer_cny > anchor_high and (age_hours is None or age_hours >= 12.0):
                return (
                    True,
                    f"📉 T+14高位脱节：挂单(¥{listed_buyer_cny:.2f})已明显脱离新波峰锚点(¥{anchor_high:.2f})，主动撤单下调防砸手里",
                )

    if not listed_at_utc:
        return False, "缺少挂单时间，无法判断是否滞销"
    age = max(0.0, (age_now_utc - listed_at_utc).total_seconds() / 86400.0)
    if age >= relist_after_days:
        return True, f"⏳ 已挂单 {age:.1f} 天未成交，按新分位数重挂"
    return False, f"在售 {age:.1f} 天，尚未到重挂窗口"
```

#### 3.3 `_parse_query_action_listings_response` 记录实际行数并检测任意页空页（`P0-4`）
**锚点**：`src/listing_patrol_mixin.py:394-404, 550-578`

在 L403 后插入：
```python
        self._last_query_raw_row_count = len(raw_rows)
```

替换 L550-578：
```python
        if not has_known_rows_key:
            self.last_listings_fetch_complete = False
            self.last_listings_error = (
                "QueryMyListings 返回结构变更（缺少 rgItems/rgListings），已跳过对账"
            )
        elif has_c_total and int(cursor) < c_total and not raw_rows:
            self.last_listings_fetch_complete = False
            self.last_listings_error = (
                f"QueryMyListings 返回 cTotal={c_total} 但游标 {cursor} 页为空，已跳过对账"
            )
        elif bool(inner.get("bMore")) and not raw_rows:
            self.last_listings_fetch_complete = False
            self.last_listings_error = (
                f"QueryMyListings 游标 {cursor} 返回空页且 bMore=True，已跳过对账"
            )
        elif matched_app_rows > 0 and (
            not out
            or all(float(getattr(x, "buyer_pays_cny", 0.0) or 0.0) <= 0 for x in out)
        ):
            # Steam returned rows but none had a usable CNY price (schema/
            # currency drift). Never let this masquerade as a verified empty
            # market or a valid 0-price listing.
            self.last_listings_fetch_complete = False
            self.last_listings_error = (
                "QueryMyListings 返回结构或币种异常，已跳过对账"
            )

        if "bMore" in inner:
            has_more = bool(inner.get("bMore"))
        elif has_c_total:
            has_more = len(raw_rows) > 0 and (int(cursor) + len(raw_rows) < c_total)
        else:
            has_more = False
        return out, has_more
```

#### 3.4 `fetch_market_sale_history` SSR 非 401/403 异常保留 JSON 已拉取部分结果（`P2-4`）
**锚点**：`src/listing_patrol_mixin.py:1066-1082`

```python
            except Exception as exc:
                status = self._listing_http_status(exc)
                if status in (401, 403):
                    raise RuntimeError("Steam 登录态已过期 (HTTP 401)，无法读取成交历史") from exc
                if status == 429:
                    self._trip_sale_history_breaker(ssr)
                    if ssr and scanned > 0:
                        return {
                            "ok": True, "rate_limited": False, "partial_rate_limited": True,
                            "complete": False,
                            "sold_asset_ids": set(meta_by_aid), "sold_listing_ids": set(meta_by_lid),
                            "meta_by_aid": meta_by_aid, "meta_by_lid": meta_by_lid,
                            "events_scanned": scanned, "pages_scanned": pages_scanned, "error": "",
                            "source": last_source or "history_ssr",
                        }
                    continue
                if ssr and scanned > 0:
                    return {
                        "ok": True, "rate_limited": False, "partial_rate_limited": False,
                        "complete": False,
                        "sold_asset_ids": set(meta_by_aid), "sold_listing_ids": set(meta_by_lid),
                        "meta_by_aid": meta_by_aid, "meta_by_lid": meta_by_lid,
                        "events_scanned": scanned, "pages_scanned": pages_scanned,
                        "error": str(exc),
                        "source": last_source or "query_my_history",
                    }
                raise
```

#### 3.5 `_fetch_my_listings_from_ssr_page` 禁止覆盖不完整状态（`P0-4`）
**锚点**：`src/listing_patrol_mixin.py:1142-1188`

```python
        self.last_listings_rate_limited = False
        skip = set(skip_categories or set())
        if not isinstance(getattr(self, "last_listings_categories_ok", None), dict):
            self.last_listings_categories_ok = {
                "active": False,
                "pendingconfirmation": False,
                "onhold": False,
            }
        skipped_all_ok = all(
            bool(self.last_listings_categories_ok.get(c, False)) for c in skip
        )
        self.last_listings_error = "" if skipped_all_ok else str(
            getattr(self, "last_listings_error", "") or ""
        )
        self.last_listings_fetch_complete = skipped_all_ok

        out = list(existing_items or [])
        seen = set(existing_seen or set())

        for cat in ("active", "pendingconfirmation", "onhold"):
            if cat in skip:
                if not self.last_listings_categories_ok.get(cat, False):
                    self.last_listings_fetch_complete = False
                continue
            if cat not in payloads:
                self.last_listings_fetch_complete = False
                self.last_listings_categories_ok[cat] = False
                if not self.last_listings_error:
                    self.last_listings_error = f"挂单页面缺少 {cat} 分类数据，已跳过对账"
                continue
            cat_items, has_more = self._parse_query_action_listings_response(
                payloads[cat], cat, cursor=0
            )
            if cat_items is None or self.last_listings_error:
                self.last_listings_fetch_complete = False
                self.last_listings_categories_ok[cat] = False
                continue
            for item in cat_items:
                if item.listing_id not in seen:
                    seen.add(item.listing_id)
                    out.append(item)
            if has_more:
                self.last_listings_fetch_complete = False
                self.last_listings_categories_ok[cat] = False
                c_total = payloads[cat].get("cTotal") or len(cat_items)
                self.last_listings_error = (
                    f"挂单分类 {cat} 共 {c_total} 件超过首屏 50 件，分页接口限流中，已保留本地挂单不删减"
                )
            else:
                self.last_listings_categories_ok[cat] = True

        if not all(self.last_listings_categories_ok.values()):
            self.last_listings_fetch_complete = False
        return out
```

#### 3.6 `fetch_my_active_listings` 游标按实际 `len(raw_rows)` 推进并修复截断标志（`P0-4`）
**锚点**：`src/listing_patrol_mixin.py:1289-1390`

```python
                # Paginate remaining active pages using actual raw_rows length
                page = 1
                first_step = int(getattr(self, "_last_query_raw_row_count", 0) or 0)
                next_cursor = cursor + first_step
                if b_more and first_step <= 0:
                    self.last_listings_fetch_complete = False
                    self.last_listings_categories_ok["active"] = False
                    if not self.last_listings_error:
                        self.last_listings_error = "QueryMyListings 首屏空页但 bMore=True，已跳过对账"
                    b_more = False
                while b_more and page < max_pages:
                    p_url = self._query_my_listings_url(next_cursor, page_size, "active")
                    p_data = self._request_listings_json(
                        p_url, extra_headers=query_headers, fast_mode=fast_mode
                    )
                    p_items, b_more = self._parse_query_action_listings_response(
                        p_data, "active", cursor=next_cursor
                    )
                    step = int(getattr(self, "_last_query_raw_row_count", 0) or 0)
                    if p_items is None or self.last_listings_error:
                        self.last_listings_fetch_complete = False
                        self.last_listings_categories_ok["active"] = False
                        if not self.last_listings_error:
                            self.last_listings_error = (
                                "QueryMyListings 分页结构异常，已跳过对账"
                            )
                        break
                    for item in p_items:
                        if item.listing_id not in seen:
                            seen.add(item.listing_id)
                            out.append(item)
                    if step <= 0:
                        if b_more:
                            self.last_listings_fetch_complete = False
                            self.last_listings_categories_ok["active"] = False
                            if not self.last_listings_error:
                                self.last_listings_error = "QueryMyListings 分页游标停滞，已跳过对账"
                        break
                    next_cursor += step
                    page += 1
                if b_more:
                    self.last_listings_fetch_complete = False
                    self.last_listings_categories_ok["active"] = False
                    if not self.last_listings_error:
                        self.last_listings_error = (
                            f"QueryMyListings active 超过最大分页上限 ({max_pages} 页)，已跳过对账"
                        )

                # Fetch pendingconfirmation and onhold categories
                if include_secondary_categories:
                    secondary_abort = False
                    for cat in ("pendingconfirmation", "onhold"):
                        cat_cursor = 0
                        cat_page = 0
                        cat_more = True
                        while cat_more and cat_page < max_pages:
                            c_sz = page_size
                            c_url = self._query_my_listings_url(cat_cursor, c_sz, cat)
                            try:
                                c_data = self._request_listings_json(
                                    c_url,
                                    extra_headers=query_headers,
                                    fast_mode=fast_mode,
                                )
                                c_items, cat_more = (
                                    self._parse_query_action_listings_response(
                                        c_data, cat, cursor=cat_cursor
                                    )
                                )
                            except Exception as cat_exc:
                                self.last_listings_fetch_complete = False
                                self.last_listings_categories_ok[cat] = False
                                self.last_listings_error = str(cat_exc)
                                cat_msg = str(cat_exc)
                                if self._listing_http_status(cat_exc) == 429:
                                    if hasattr(self, "_trip_listings_breaker"):
                                        self._trip_listings_breaker(cat_msg)  # type: ignore[attr-defined]
                                    if self._can_use_ssr_listings_fallback():
                                        skip = (
                                            {"active"}
                                            if self.last_listings_categories_ok.get("active")
                                            else None
                                        )
                                        return self._fetch_my_listings_from_ssr_page(
                                            fast_mode=fast_mode,
                                            existing_items=out,
                                            existing_seen=seen,
                                            skip_categories=skip,
                                        )
                                secondary_abort = True
                                break
                            c_step = int(getattr(self, "_last_query_raw_row_count", 0) or 0)
                            if c_items is None or self.last_listings_error:
                                self.last_listings_fetch_complete = False
                                self.last_listings_categories_ok[cat] = False
                                if not self.last_listings_error:
                                    self.last_listings_error = (
                                        f"QueryMyListings {cat} 分类结构异常，已跳过对账"
                                    )
                                secondary_abort = True
                                break
                            for item in c_items:
                                if item.listing_id not in seen:
                                    seen.add(item.listing_id)
                                    out.append(item)
                            if c_step <= 0:
                                if cat_more:
                                    self.last_listings_fetch_complete = False
                                    self.last_listings_categories_ok[cat] = False
                                    if not self.last_listings_error:
                                        self.last_listings_error = (
                                            f"QueryMyListings {cat} 分页游标停滞，已跳过对账"
                                        )
                                    secondary_abort = True
                                break
                            cat_cursor += c_step
                            cat_page += 1
                        if secondary_abort:
                            break
                        if cat_more:
                            self.last_listings_fetch_complete = False
                            self.last_listings_categories_ok[cat] = False
                        else:
                            self.last_listings_categories_ok[cat] = True
                    if secondary_abort:
                        return out
                return out
```

#### 3.7 `cancel_market_listing` 精确状态码判定回退（`P0-3`）
**锚点**：`src/listing_patrol_mixin.py:1488-1504`

```python
        except Exception as e:  # network / HTTP 4xx-5xx
            if hasattr(self, "_mutation_action") and self._listing_http_status(e) in (400, 404, 405):
                try:
                    res = self._mutation_action(  # type: ignore[attr-defined]
                        "/market/actions", "CancelSellListing", str(listing_id)
                    )
                    if res == 1 or (
                        isinstance(res, dict) and int(res.get("eResult") or 0) == 1
                    ):
                        return True, f"已撤回挂单 {listing_id}"
                    return False, f"撤单失败 ({listing_id}): CancelSellListing 返回异常 ({res})"
                except Exception as mut_exc:
                    return False, f"撤单失败 ({listing_id}): {mut_exc}"
            return False, f"撤单失败 ({listing_id}): {e}"
```

---

### 4. `src/storage.py`（`P0-2`, `P1-6`, `P1-7`, `P1-8`, `P2-4`）

顶部补充导入 `import shutil` 与 `import sys`。

#### 4.1 `InventorySnapshotCache` 补齐全部读锁与快照方法（`P2-4`）
**锚点**：`src/storage.py:544-791`

```python
    def has_snapshot(self) -> bool:
        with self._lock:
            return bool(self.valuations)

    def is_valid_for(self, steam_id: str) -> bool:
        sid = str(steam_id or "")
        if not sid:
            return False
        with self._lock:
            return bool(self.valuations) and (not self.steam_id or self.steam_id == sid)

    def active_listings_are_fresh(self, ttl_sec: float = 600.0) -> bool:
        with self._lock:
            if self.active_listings_updated_at <= 0:
                return False
            return (time.time() - self.active_listings_updated_at) <= float(ttl_sec)

    def get_asset_ids_snapshot(self) -> Set[str]:
        with self._lock:
            return {str(a) for a in self.asset_index.keys()}

    def get_valuation_copy(self, hash_name: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            entry = self.valuations.get(hash_name)
            return dict(entry) if isinstance(entry, dict) else None

    def price_cached_at(self, hash_name: str) -> float:
        with self._lock:
            try:
                return float((self.valuations.get(hash_name) or {}).get("cached_at") or 0.0)
            except (AttributeError, TypeError, ValueError, OverflowError):
                return 0.0

    def price_is_fresh(self, hash_name: str, ttl_sec: float) -> bool:
        with self._lock:
            if ttl_sec <= 0 or hash_name not in self.valuations:
                return False
            cached_at = self.price_cached_at(hash_name)
            return cached_at > 0 and (time.time() - cached_at) <= float(ttl_sec)
```
同时在 `compute_diff`（L603）、`restore_valuations`（L687）、`snapshot_valuations`（L706）、`history_fetched_at`（L749）、`history_is_fresh`（L757）方法体最外层均包裹 `with self._lock:`（因 `self._lock` 是 `threading.RLock`，内部互相调用可重入且无死锁风险）。

#### 4.2 `ListedAssetLedger` 损坏备份保护、写盘不吞错、锁读与快照方法（`P1-8`, `P2-4`）
**锚点**：`src/storage.py:948-1055, 1184-1241`

```python
    def __init__(self, path: str = "listed_assets.json"):
        self._lock = threading.RLock()
        self.path = path
        self.listed: Dict[str, Dict[str, Any]] = {}
        self.load_corrupted: bool = False
        self.corrupt_backup_path: str = ""
        self.last_load_error: str = ""
        self.last_save_error: str = ""
        self.load()
```

替换 `load()` 与 `save()`（L997-1018）：
```python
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
                _atomic_write_json(self.path, self.listed)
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
```

替换 `_write` 中 `listed_at` 计算（L1031-1054）：
```python
        with self._lock:
            now = self._now()
            aid = str(asset_id)
            old = self.listed.get(aid) or {}
            old_listing_id = str(old.get("listing_id") or "")
            new_listing_id = str(listing_id or "")
            prev_status = str(old.get("status") or "")
            if status in self.BLOCKED_STATUSES and prev_status in (
                "", self.STATUS_CANCELLED, self.STATUS_FAILED, self.STATUS_SOLD
            ):
                listed_at_val = now
            else:
                listed_at_val = float(old.get("listed_at") or now)
            self.listed[aid] = {
                "asset_id": aid,
                "market_hash_name": market_hash_name or old.get("market_hash_name", ""),
                "seller_cents": int(seller_cents or old.get("seller_cents", 0)),
                "buyer_cny": round(float(buyer_cny or old.get("buyer_cny", 0.0)), 2),
                "status": status,
                "listing_id": new_listing_id or old_listing_id,
                "source": str(source or old.get("source") or ""),
                "last_verified_at": float(
                    last_verified_at
                    if last_verified_at is not None
                    else (old.get("last_verified_at") or 0.0)
                ),
                "listed_at": listed_at_val,
                "updated_at": now,
                "message": message or "",
            }
            self.save()
```

替换 `mark_cancelled`、`get_status`、`is_blocked`、`is_pending_stale` 并新增 `snapshot_entries` 与 `get_entry_copy`（L1184-1227）：
```python
    def mark_cancelled(
        self,
        asset_id: str,
        market_hash_name: str = "",
        message: str = "已撤单/下架",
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
            )

    def get_status(self, asset_id: str) -> str:
        with self._lock:
            entry = self.listed.get(str(asset_id))
            return str(entry.get("status", "")) if entry else ""

    def is_listed(self, asset_id: str) -> bool:
        return self.get_status(asset_id) == self.STATUS_LISTED

    def is_blocked(self, asset_id: str, pending_ttl_sec: float = 1800.0) -> bool:
        """Pure read: never mutates or persists a terminal state."""
        with self._lock:
            entry = self.listed.get(str(asset_id))
            if not entry:
                return False
            return str(entry.get("status", "")) in self.BLOCKED_STATUSES

    def is_pending_stale(
        self, asset_id: str, pending_ttl_sec: float = 1800.0
    ) -> bool:
        """True when a pending item has waited longer than the reminder TTL."""
        with self._lock:
            entry = self.listed.get(str(asset_id))
            if not entry or str(entry.get("status", "")) != self.STATUS_PENDING_CONFIRMATION:
                return False
            updated = float(entry.get("updated_at", 0.0) or 0.0)
            return (self._now() - updated) > float(pending_ttl_sec)

    def snapshot_entries(self) -> Dict[str, Dict[str, Any]]:
        """Return a thread-safe shallow copy of all ledger entries."""
        with self._lock:
            return {
                str(aid): dict(rec)
                for aid, rec in self.listed.items()
                if isinstance(rec, dict)
            }

    def get_entry_copy(self, asset_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            rec = self.listed.get(str(asset_id))
            return dict(rec) if isinstance(rec, dict) else None
```

#### 4.3 `reconcile_unverified_with_sold_events` 与 `reconcile_active_listings`（`P1-6`, `P1-7`）
**锚点**：`src/storage.py:1252-1302, 1337-1453`

```python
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
        with self._lock:
            now = self._now()
            for aid, entry in self.listed.items():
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
                    else:
                        continue
                entry.update(last_verified_at=now, updated_at=now)
            if sold or returned:
                self.save()
        return {
            "checked": checked,
            "resolved_sold": sold,
            "returned_to_inventory": returned,
            "remaining_unverified": checked - sold - returned,
        }
```

`reconcile_active_listings` 完整更新（L1337-1453）：
```python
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

            def _touch(
                aid: str,
                status: str,
                message: str,
                listing_id: Optional[str] = None,
                source: str = "steam_live",
            ) -> None:
                nonlocal changed
                entry = self.listed.get(aid)
                if entry is None:
                    entry = {
                        "asset_id": aid,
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
                entry["last_verified_at"] = now
                entry["status"] = status
                entry["updated_at"] = now
                entry["message"] = message
                changed += 1

            for aid, entry in list(self.listed.items()):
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
                if (
                    snapshot_ts is not None
                    and float(entry.get("updated_at") or 0.0) >= float(snapshot_ts)
                ):
                    # Entry was written/updated after this Steam snapshot started;
                    # absence in an older snapshot must never downgrade it (TOCTOU).
                    continue

                in_fresh_inv = (
                    inventory is not None
                    and aid in inventory
                    and self._is_inventory_fresh_for_entry(entry, inventory_synced_at)
                )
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
                        )
                elif status == self.STATUS_UNVERIFIED:
                    if in_fresh_inv:
                        _touch(aid, self.STATUS_CANCELLED, "已退回背包，可重新上架")

            for aid in active:
                if aid not in self.listed:
                    _touch(aid, self.STATUS_LISTED, "对账发现在售")
            for aid in on_hold:
                if aid not in self.listed:
                    _touch(aid, self.STATUS_ON_HOLD, "对账发现暂挂中")
            for aid in pending:
                if aid not in self.listed:
                    _touch(aid, self.STATUS_PENDING_CONFIRMATION, "对账发现待手机确认")

            if changed:
                self.save()
            return self.get_status_counts()
```

---

### 5. `src/buff_sync.py`（`P1-8`）

顶部补充导入 `import shutil`、`import sys`、`import threading` 与 `from src.storage import _atomic_write_json`。

#### 5.1 `PurchaseLedger` 引入 `RLock`、原子写与单条脏订单隔离
**锚点**：`src/buff_sync.py:48-140`

```python
class PurchaseLedger:
    """Persistent local ledger of purchased items (`purchase_ledger.json`)."""

    def __init__(self, ledger_path: str = "purchase_ledger.json"):
        self._lock = threading.RLock()
        self.ledger_path = ledger_path
        self.orders: Dict[str, PurchaseOrderRecord] = {}
        self.load_corrupted: bool = False
        self.corrupt_backup_path: str = ""
        self.load()

    def load(self) -> None:
        with self._lock:
            self.load_corrupted = False
            self.corrupt_backup_path = ""
            if not os.path.exists(self.ledger_path):
                return
            try:
                with open(self.ledger_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if not isinstance(raw, dict):
                    raise ValueError("purchase_ledger.json 根节点不是 JSON 对象")
            except Exception as exc:
                self.load_corrupted = True
                bak = f"{self.ledger_path}.corrupt.{int(time.time())}.bak"
                try:
                    shutil.copy2(self.ledger_path, bak)
                    self.corrupt_backup_path = bak
                except Exception:
                    pass
                try:
                    sys.stderr.write(
                        f"[SteamAutoFlip] WARNING: PurchaseLedger load failed ({exc})\n"
                    )
                except Exception:
                    pass
                return
            raw_orders = raw.get("orders")
            if not isinstance(raw_orders, dict):
                return
            for oid, item in raw_orders.items():
                if not isinstance(item, dict):
                    continue
                try:
                    self.orders[str(oid)] = PurchaseOrderRecord(
                        order_id=str(item.get("order_id", oid)),
                        market_hash_name=str(item.get("market_hash_name", "")),
                        market_name_cn=str(item.get("market_name_cn", "")),
                        unit_price_cny=float(item.get("unit_price_cny", 0.0)),
                        quantity=max(1, int(item.get("quantity", 1))),
                        purchased_at=int(item.get("purchased_at", 0)),
                        source=str(item.get("source", "buff_history")),
                    )
                except (TypeError, ValueError):
                    continue

    def save(self) -> None:
        with self._lock:
            payload = {
                "updated_at": int(time.time()),
                "orders": {k: asdict(v) for k, v in self.orders.items()},
            }
            _atomic_write_json(self.ledger_path, payload, indent=2)

    def has_order(self, order_id: str) -> bool:
        with self._lock:
            return str(order_id) in self.orders

    def add_order(self, rec: PurchaseOrderRecord) -> bool:
        with self._lock:
            is_new = rec.order_id not in self.orders
            self.orders[rec.order_id] = rec
            return is_new

    def order_count(self) -> int:
        with self._lock:
            return len(self.orders)

    def snapshot_orders(self) -> List[PurchaseOrderRecord]:
        with self._lock:
            return list(self.orders.values())
```
在 `compute_weighted_unit_cost`（L119）将 `for rec in self.orders.values():` 改为 `for rec in self.snapshot_orders():`。

#### 5.2 `sync_recent_buy_orders` 单条脏订单解析隔离
**锚点**：`src/buff_sync.py:415-420`

```python
                    try:
                        price = float(row.get("price") or 0.0)
                        qty = max(1, int(row.get("num") or 1))
                        ts = int(row.get("created_at") or row.get("updated_at") or time.time())
                    except (TypeError, ValueError):
                        continue
```

---

### 6. `src/batch_sell_flow.py`（`P0-2`, `P1-7`）

#### 6.1 摘要新增 `unverified` + `_run` 未捕获异常强制锁仓（`P0-2`）
**锚点**：`src/batch_sell_flow.py:85-94, 215-224, 250-305`

1. 在 `_empty_snapshot()` 与 `start()` 的 `summary` 字典中增加 `"unverified": 0`。
2. 替换 `_run` 主循环（L254-305）：
```python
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
```

#### 6.2 `_sell_one` 发单前二次 `is_blocked` 检查 + `outcome_unknown` 强制锁仓（`P0-2`, `P1-7`）
**锚点**：`src/batch_sell_flow.py:328-430`

在 L334（`group = valuation.group`）之后立即插入二次验锁：
```python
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
```

替换 L385-430：
```python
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
```

---

### 7. `src/apple_server.py`（`P0-2`, `P0-5`, `P1-4`, `P1-5`, `P1-6`, `P1-7`, `P2-4`）

#### 7.1 初始化锁、版本号与库存同步时间戳（`P1-6`, `P1-7`）
**锚点**：`src/apple_server.py:678-715`（`AppleDesktopBackend.__init__`）

```python
        self._active_listings_lock = threading.RLock()
        self._active_listings_revision: int = 0
        self._last_real_inventory_synced_at: float = 0.0
```

#### 7.2 辅助方法与无锁读替换（`P1-5`, `P1-6`, `P2-4`）
**锚点**：`src/apple_server.py:901, 983-1002, 1342, 1374, 2355, 2368, 4321`

- L901、L1374、L2355、L2368：全部将 `(getattr(self.listed_ledger, "listed", {}) or {})` 替换为 `self.listed_ledger.snapshot_entries()`。
- L1342：读取 `self.active_market_listings` 时加 `with self._active_listings_lock: live_copy = list(self.active_market_listings)`。
- L4321：`self.purchase_ledger.orders.values()` 替换为 `self.purchase_ledger.snapshot_orders()`。
- L997-1000：`_current_inventory_asset_ids` 内无锁访问 `self.snapshot_cache.asset_index` 替换为 `self.snapshot_cache.get_asset_ids_snapshot()`。
- 在 `_current_inventory_asset_ids` 后新增：
```python
    @staticmethod
    def _is_real_listing_id(listing_id: str) -> bool:
        lid = str(listing_id or "").strip()
        return bool(lid) and not lid.startswith("confirm_") and not lid.startswith("relisted_")

    def _current_inventory_sync_ts(self) -> float:
        if self.data_source != "real":
            return 0.0
        return float(getattr(self, "_last_real_inventory_synced_at", 0.0) or 0.0)
```

#### 7.3 统一用户编辑合并 helper `_merge_user_overrides_locked`（`P0-5`）
**锚点**：新增于 `AppleDesktopBackend`（L1856 前），并接入 `_run_tier2_pricing_worker`（L1961-1975）、`_start_background_stale_listing_pricing`（L2079-2092）、`refresh_item_quote_if_stale`（L2222+）、`_publish_live_valuation`（L4498-4520）及 `fetch_real_inventory` 结尾（L4723-4745）。

```python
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
```

在 `fetch_real_inventory`（L4299, L4330, L4498-4520, L4723-4745）：
1. 入口（L4299 后）立即递增 `_tier2_generation`：
```python
        started_at = time.time()
        with self._valuations_lock:
            self._tier2_generation += 1
            self._tier2_in_progress = False
```
2. 拉取背包前（L4330 前）采样：`inventory_fetch_started_at = time.time()`。
3. `_publish_live_valuation`（L4498-4520）替换：
```python
            def _publish_live_valuation(published_val: ItemValuation) -> None:
                target_h = published_val.group.market_hash_name
                with self._valuations_lock:
                    cur_list = list(self.valuations)
                    rep_idx = next(
                        (
                            i
                            for i, item_v in enumerate(cur_list)
                            if item_v.group.market_hash_name == target_h
                        ),
                        None,
                    )
                    live_cur = cur_list[rep_idx] if rep_idx is not None else None
                    self._merge_user_overrides_locked(
                        published_val, live_cur, initial_costs=saved_costs
                    )
                    if not had_existing_valuations:
                        self.valuations = list(real_vals)
                    else:
                        if rep_idx is not None:
                            cur_list[rep_idx] = published_val
                        else:
                            cur_list.append(published_val)
                        self.valuations = cur_list
                    self.data_source = "real"
```
4. 结尾发布（L4723-4726）替换：
```python
            latest_excl, _, latest_costs = PersistenceManager.load_tri_state_prefs(
                self.config.exclusion_file
            )
            latest_sell_dates = PersistenceManager.load_sell_by_dates(
                self.config.exclusion_file
            )
            with self._valuations_lock:
                live_by_hash = {
                    v.group.market_hash_name: v for v in self.valuations
                }
                for rv in real_vals:
                    self._merge_user_overrides_locked(
                        rv,
                        live_by_hash.get(rv.group.market_hash_name),
                        disk_excl_set=latest_excl,
                        disk_costs=latest_costs,
                        disk_sell_dates=latest_sell_dates,
                        initial_costs=saved_costs,
                    )
                self._tier2_generation += 1
                self.valuations = real_vals
                self.data_source = "real"
                self._last_real_inventory_synced_at = inventory_fetch_started_at
```

#### 7.4 `run_deadline_and_pump_patrol` 时钟分离、非 `listed` 过滤、`outcome_unknown` 锁仓与状态同步（`P0-2`, `P1-4`, `P1-5`）
**锚点**：`src/apple_server.py:1051-1253`

1. 替换 L1052：
```python
        if now is None:
            now_local = dt.datetime.now()
            now_utc = dt.datetime.utcnow()
        elif now.tzinfo is not None:
            now_utc = now.astimezone(dt.timezone.utc).replace(tzinfo=None)
            now_local = now.astimezone().replace(tzinfo=None)
        else:
            now_local = now
            now_utc = now
```
2. 替换 L1094 循环开头：
```python
        inspected_cnt = 0
        cancelled_lids: Set[str] = set()
        for listing in active_listings:
            if str(getattr(listing, "status", "listed") or "listed") != "listed":
                continue
            if not self._is_real_listing_id(getattr(listing, "listing_id", "")):
                continue
            inspected_cnt += 1
```
3. `patrol_decision` 调用传 `now=now_local, now_utc=now_utc`（L1114）；`recompute_deadline_for_valuation` 传 `now=now_local`（L1161）。
4. `if ok_c:` 记录 `cancelled_lids.add(str(listing.listing_id))`，并将 L1196-1234 替换为：
```python
                        try:
                            sell_res = self.client.sell_item_structured(
                                asset_id=listing.asset_id,
                                seller_cents=s_cents,
                                market_hash_name=listing.market_hash_name,
                                buyer_cny=b_yuan,
                                **self._app_id_kwargs(item_app_id),
                            )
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
                        action_row["newBuyerCny"] = b_yuan
                        action_row["newSellerCents"] = s_cents
                        if sell_res.success:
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
                                    sell_res.message,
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
                                    sell_res.message,
                                )
                        elif getattr(sell_res, "outcome_unknown", False):
                            action_row["outcomeUnknown"] = True
                            action_row["message"] = f"已撤单，重挂结果未知已锁定待核对: {sell_res.message}"
                            self.listed_ledger.mark_unverified(
                                listing.asset_id,
                                listing.market_hash_name,
                                s_cents,
                                b_yuan,
                                sell_res.message,
                                source="patrol_relist_unknown",
                            )
                        else:
                            action_row["message"] = f"已撤单，重挂失败: {sell_res.message}"
```
5. 循环结束后（L1236 前）同步内存与快照，并将 `report["inspected"]` 设为 `inspected_cnt`：
```python
        if cancelled_lids:
            with self._active_listings_lock:
                self.active_market_listings = [
                    x for x in self.active_market_listings
                    if str(getattr(x, "listing_id", "")) not in cancelled_lids
                ]
                self._active_listings_revision += 1
                snapshot_copy = list(self.active_market_listings)
            try:
                self.snapshot_cache.steam_id = self.config.steam_id
                self.snapshot_cache.save_active_listings(snapshot_copy)
            except Exception:
                pass
            self._rebuild_my_listing_valuations_from_sources(fetch_market_metrics=False)
```

#### 7.5 `_sync_listings_once` 与 `verify_unverified_listings` TOCTOU 屏障与库存新鲜度（`P1-6`, `P1-7`）
**锚点**：`src/apple_server.py:2385-2549, 2761-2767`

1. 在 `fetch_my_active_listings` 前（L2385 及 L2412 CDP 重试前）采样：
```python
            with self._active_listings_lock:
                listings_rev_before = self._active_listings_revision
            fetch_started_at = time.time()
```
2. 替换 L2461-2489 写 `self.active_market_listings`：
```python
                    with self._active_listings_lock:
                        stale_vs_local_mutation = (
                            self._active_listings_revision != listings_rev_before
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
                            snapshot_to_save = list(merged_listings) if fetch_complete else None
                        else:
                            snapshot_to_save = None
                    if snapshot_to_save is not None:
                        try:
                            self.snapshot_cache.steam_id = self.config.steam_id
                            self.snapshot_cache.save_active_listings(snapshot_to_save)
                        except Exception:
                            pass
```
3. 在 L2495 遍历 `live_listings` 写台账前跳过在 `fetch_started_at` 之后已本地变更的条目：
```python
                        existing_entry = self.listed_ledger.get_entry_copy(aid)
                        if (
                            existing_entry is not None
                            and float(existing_entry.get("updated_at") or 0.0) >= fetch_started_at
                        ):
                            continue
```
4. L2543 对账调用补充 `snapshot_ts` 与 `inventory_synced_at`：
```python
                    self.listed_ledger.reconcile_active_listings(
                        active_aids,
                        pending_asset_ids=pending_aids,
                        on_hold_asset_ids=on_hold_aids,
                        inventory_asset_ids=self._current_inventory_asset_ids(),
                        complete=fetch_complete,
                        snapshot_ts=fetch_started_at,
                        inventory_synced_at=self._current_inventory_sync_ts(),
                    )
```
5. `verify_unverified_listings`（L2762）补充 `inventory_synced_at=self._current_inventory_sync_ts()`。

#### 7.6 `reprice_or_cancel_my_listings` 拒绝假撤单、移除 `relisted_`、加锁与 `outcome_unknown` 锁仓（`P0-2`, `P1-5`, `P1-7`）
**锚点**：`src/apple_server.py:2854-2940`

```python
        target_lids = {str(x).strip() for x in (listing_ids or []) if str(x).strip()}
        with self._active_listings_lock:
            current_active = list(self.active_market_listings)
        candidates = [
            act
            for act in current_active
            if act.market_hash_name == h
            and (not target_lids or str(act.listing_id) in target_lids)
        ]
        if not candidates:
            try:
                fetched_live = list(self.client.fetch_my_active_listings())
                with self._active_listings_lock:
                    self.active_market_listings = fetched_live
                    self._active_listings_revision += 1
                    current_active = list(self.active_market_listings)
                candidates = [
                    act
                    for act in current_active
                    if act.market_hash_name == h
                    and (not target_lids or str(act.listing_id) in target_lids)
                ]
            except Exception:
                candidates = []

        cancelled_cnt = 0
        repriced_cnt = 0
        pending_confirmation_cnt = 0
        cancel_errors: List[str] = []
        relist_errors: List[str] = []
        cancelled_lids: Set[str] = set()
        for act in candidates:
            lid = str(act.listing_id or "").strip()
            aid = str(act.asset_id or "").strip()
            if not self._is_real_listing_id(lid):
                cancel_errors.append(
                    "该挂单尚未同步真实挂单号（待手机确认或刚重挂），请先点击「刷新挂单」后再操作"
                )
                continue
            ok_c, cancel_msg = self.client.cancel_market_listing(lid)
            if not ok_c:
                if cancel_msg:
                    cancel_errors.append(str(cancel_msg))
                continue
            cancelled_cnt += 1
            cancelled_lids.add(lid)
            if aid:
                self.listed_ledger.mark_cancelled(aid, h, "用户手动撤回偏高挂单")
            if action != "cancel_only" and new_buyer > 0 and aid:
                item_app_id = int(
                    getattr(act, "app_id", 0)
                    or (val.group.app_id if val else self.config.app_id)
                    or 730
                )
                s_cents, _s_yuan, b_yuan = SteamFeeCalculator.buyer_yuan_to_seller(new_buyer)
                try:
                    sell_res = self.client.sell_item_structured(
                        asset_id=aid,
                        seller_cents=s_cents,
                        market_hash_name=h,
                        buyer_cny=b_yuan,
                        **self._app_id_kwargs(item_app_id),
                    )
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
                if sell_res.success:
                    repriced_cnt += 1
                    if sell_res.requires_confirmation:
                        pending_confirmation_cnt += 1
                        self.listed_ledger.mark_pending(aid, h, s_cents, b_yuan, sell_res.message)
                    else:
                        self.listed_ledger.mark_listed(aid, h, s_cents, b_yuan, sell_res.message)
                elif getattr(sell_res, "outcome_unknown", False):
                    self.listed_ledger.mark_unverified(
                        aid, h, s_cents, b_yuan, sell_res.message, source="reprice_relist_unknown"
                    )
                    relist_errors.append(str(sell_res.message))
                elif sell_res.message:
                    relist_errors.append(str(sell_res.message))

        if cancelled_lids:
            with self._active_listings_lock:
                self.active_market_listings = [
                    x for x in self.active_market_listings
                    if str(getattr(x, "listing_id", "")) not in cancelled_lids
                ]
                self._active_listings_revision += 1
                snapshot_copy = list(self.active_market_listings)
            try:
                self.snapshot_cache.steam_id = self.config.steam_id
                self.snapshot_cache.save_active_listings(snapshot_copy)
            except Exception:
                pass
```

---

## 四、配套单测规格：`tests/test_v30_wave1_trading_safety.py`

全部用例纯离线执行，仅使用标准库 `unittest`、`unittest.mock`、`tempfile`、`threading`、`urllib.error`：

1. **`test_p01_fetch_price_overview_rejects_foreign_currency_and_accepts_cny`**（覆盖 `P0-1`）
   - **输入 / Mock**：`SteamClient(AppConfig(currency=23))`；Mock `request_json` 依次返回 `{"success": True, "lowest_price": "$10.00 USD"}`、`{"success": True, "lowest_price": "10,00€"}`、`{"success": True, "lowest_price": "10.00"}`、`{"success": True, "lowest_price": "¥ 12.50"}`、`{"success": True, "lowest_price": "￥1,234.56"}`。
   - **断言**：前 3 组抛出 `RuntimeError` 且消息含 `"非 CNY"`；后 2 组精确返回 `12.5` 与 `1234.56`。

2. **`test_p02_sell_unknown_outcome_locks_unverified_in_all_callers`**（覆盖 `P0-2`）
   - **输入 / Mock**：分别构造 `_post_form_with_status` 返回 `(0, "timed out")`、`(502, "Bad Gateway")`、`(200, "not-json")`，以及 `sell_item_structured` 抛出 `TimeoutError`；依次通过 `SteamClient.sell_item_structured`、`BatchSellCoordinator.start`、`AppleDesktopBackend.run_deadline_and_pump_patrol`、`AppleDesktopBackend.reprice_or_cancel_my_listings` 调用。
   - **断言**：`SellResult.outcome_unknown is True`；4 处路径均将资产落入 `ListedAssetLedger.STATUS_UNVERIFIED` 且 `ledger.is_blocked(aid) is True`；`BatchSellCoordinator` 返回 `summary["unverified"] == 1`。

3. **`test_p03_write_requests_zero_replay_on_429_and_exact_cancel_status`**（覆盖 `P0-3`）
   - **输入 / Mock**：(a) `AppConfig(max_retries=3)`，Mock `opener.open` 抛出 `urllib.error.HTTPError(url, 429, "Too Many Requests", {}, io.BytesIO(b""))`，分别调用 `_post_form_with_status` 与 `request_text(..., method="POST")` 并 Mock `time.sleep`；(b) `listing_id = "123404567890123456"`，Mock `request_text` 抛出 `RuntimeError("HTTP 500 (https://steamcommunity.com/market/removelisting/123404567890123456)")` 并监视 `_mutation_action`。
   - **断言**：(a) `opener.open.call_count == 1`、`time.sleep.assert_not_called()`；(b) `_mutation_action.assert_not_called()`；再将异常改为 `RuntimeError("HTTP 404 (...)")` 时 `_mutation_action` 恰好调用 1 次。

4. **`test_p04_three_set_reconcile_truncation_empty_page_and_short_page_cursor`**（覆盖 `P0-4`）
   - **输入 / Mock**：(a) `active` 返回 `cTotal=120, bMore=True` 且 `max_pages=1`，随后 `pendingconfirmation` 抛 `HTTP 429` 回退 SSR；(b) `active` 第 1 页返回 50 条 `cTotal=80`，第 2 页 `cursor=50` 返回 `rgItems=[]`；(c) `active` 第 1 页 `cTotal=60` 返回短页 30 条，第 2 页返回剩余 30 条。
   - **断言**：(a) `last_listings_categories_ok["active"] is False` 且 `last_listings_fetch_complete is False`；(b) `last_listings_fetch_complete is False` 且错误含 `游标 50`；(c) 第 2 页请求 URL 中游标参数为 `[30,50,...]`、总条数 `60` 且 `complete is True`。

5. **`test_p05_seamless_refresh_preserves_live_user_edits_and_bumps_tier2_gen_early`**（覆盖 `P0-5`）
   - **输入 / Mock**：预置 `val_a`（`excluded_self_use=False, unit_buy_cost_cny=10.0`），记录入口前 `_tier2_generation`；在 Mock `fetch_inventory_groups` 内断言 `_tier2_generation` 已递增；在 Mock `fetch_orderbook` 回调内调用 `backend.toggle_self_use(hash_a, True)` 与 `backend.update_item_cost(hash_a, 88.0, override_buyer=120.0, sell_by_date="2026-12-30")`。
   - **断言**：刷新完成后内存估值保持 `excluded_self_use is True`、`unit_buy_cost_cny == 88.0`、`override_buyer_cny == 120.0`、`target_sell_by_date == "2026-12-30"`，且磁盘 `excluded_items.json` 中成本为 `88.0`、自用集合仍含 `hash_a`。

6. **`test_p14_patrol_utc_local_clock_contract_and_cache_roundtrip`**（覆盖 `P1-4`）
   - **输入 / Mock**：(a) 构造 UTC-naive `ActiveListing(listed_at=dt.datetime(2026, 12, 15, 10, 0, 0))` 执行 3 次 `from_cache_dict(item.to_cache_dict())` 往返；(b) `patrol_decision` 传入 `listed_at=dt.datetime(2026, 12, 15, 10, 0, 0)`、`now_utc=dt.datetime(2026, 12, 15, 11, 0, 0)`（挂单仅 1h）、`now=dt.datetime(2026, 12, 15, 19, 0, 0)`（本地 UTC+8）、`regime="BLEED"`、`listed_buyer_cny=11.0`、`current_ask1_cny=10.0`。
   - **断言**：(a) 3 次往返后 `listed_at == dt.datetime(2026, 12, 15, 10, 0, 0)`；(b) `should_cancel is False`（不因 +8h 时差穿透 6h 冷却窗）。

7. **`test_p15_rejects_synthetic_listing_ids_and_patrol_filters_non_listed`**（覆盖 `P1-5`）
   - **输入 / Mock**：(a) `active_market_listings` 含 `listing_id=""`、`confirm_1`、`relisted_1`，调用 `reprice_or_cancel_my_listings`；(b) 真实 `listing_id="88001"` 改价成功后检查 `active_market_listings`；(c) `run_deadline_and_pump_patrol` 传入 3 条超期挂单（`status` 分别为 `listed`、`pending_confirmation`、`on_hold`）。
   - **断言**：(a) `ok is False, cancelled == 0`，`cancel_market_listing` 与 `sell_item_structured` 零调用；(b) 改价后列表中不含 `relisted_`；(c) `report["inspected"] == 1, report["cancelled"] == 1`，且 `active_market_listings` 与缓存快照已移除该笔。

8. **`test_p16_sold_evidence_precedence_and_inventory_freshness_guard`**（覆盖 `P1-6`）
   - **输入 / Mock**：(a) `unverified` 资产 `"A1"` 同时位于 `sold_asset_ids` 与 `inventory_asset_ids`；(b) `unverified` 资产 `"A2"`（`listed_at=2000`）仅位于 `inventory_asset_ids`，先后传入 `inventory_synced_at=0.0`、`1500.0`、`2500.0`。
   - **断言**：(a) `"A1"` 变为 `STATUS_SOLD`；(b) `inventory_synced_at` 为 `0.0` 与 `1500.0` 时 `"A2"` 保持 `STATUS_UNVERIFIED` 且 `is_blocked("A2") is True`；仅在 `2500.0` 时变为 `STATUS_CANCELLED`。

9. **`test_p17_sync_toctou_guard_and_batch_sell_double_check`**（覆盖 `P1-7`）
   - **输入 / Mock**：(a) 在 Mock `fetch_my_active_listings` 回调中模拟新上架 `"NEW1"`（`updated_at > fetch_started_at`）并递增 `_active_listings_revision`，回调返回空列表 `[]`；(b) `BatchSellCoordinator` 生成计划后在 `_sell_one` 执行前将 `"asset_0"` 标记为 `pending_confirmation`。
   - **断言**：(a) `"NEW1"` 保持 `STATUS_LISTED` 未被降级，且旧空快照未覆写 `active_market_listings`；(b) `_sell_one` 不调用 `sell_item_structured`，返回 `skipped=True` 且 `summary["skipped"] += 1`。

10. **`test_p18_ledger_corrupt_backup_no_overwrite_and_purchase_ledger_safety`**（覆盖 `P1-8`）
    - **输入 / Mock**：(a) 写入损坏 JSON 至 `listed_assets.json`，实例化 `ListedAssetLedger` 后调用 `save()`；(b) 写入含 1 条脏订单（`unit_price_cny="bad"`）+ 1 条正常订单的 `purchase_ledger.json` 并启动多线程并发 `add_order` 与 `compute_weighted_unit_cost`；(c) `BuffOrderSyncClient.sync_recent_buy_orders` 返回 1 条脏行 + 1 条正常行。
    - **断言**：(a) `load_corrupted is True`、存在 `.corrupt.*.bak` 备份文件、`save()` 抛出 `RuntimeError` 且原文件内容未被清空覆写；(b) 正常订单加载成功且多线程并发 0 异常；(c) 脏行跳过、正常行成功原子落盘。

11. **`test_p24_sale_history_keeps_partial_on_ssr_error_and_cache_lock_safety`**（覆盖 `P2-4`）
    - **输入 / Mock**：(a) `fetch_market_sale_history` 第 1 页 JSON 返回 50 条（含 `"A1"`），第 2 页抛 `HTTP 429` 回退 SSR 时抛 `RuntimeError("网络错误: timed out")`；(b) 多线程并发执行 `ListedAssetLedger.snapshot_entries()`/`mark_listed()` 与 `InventorySnapshotCache.compute_diff()`/`upsert_valuation()`。
    - **断言**：(a) 返回 `ok=True, complete=False, sold_asset_ids={"A1"}, events_scanned=50`（而 SSR 抛 `HTTP 401` 时仍抛出 `RuntimeError`）；(b) 并发读写全程 0 异常。
