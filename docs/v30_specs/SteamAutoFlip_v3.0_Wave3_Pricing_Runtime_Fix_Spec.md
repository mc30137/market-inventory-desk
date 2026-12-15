# SteamAutoFlip v3.0 Wave 3 零技术债修复规格（定价算法、历史抽稀、多游戏库存、熔断与桌面打包）

- **目标代码库**：`SteamAutoFlip`（Python 3.8+，零外部 pip 依赖，`steam_autolister_gui.py < 400` 行）
- **覆盖缺陷范围（共 13 项）**：`P1-1`、`P1-2`、`P1-3`、`P1-9`、`P1-10`、`P1-11`、`P1-15`、`P2-1`、`P2-2`、`P2-3`、`P2-5`、`P2-8`、`P2-9`
- **编制日期**：2026-12-15
- **约束红线**：
  1. 全链路仅使用 Python 3.8+ 标准库（零第三方 pip 依赖）。
  2. `steam_autolister_gui.py` 严格 `< 400` 行，完整保留 `tests/test_module_architecture.py` 校验的 10 个核心导出符号。
  3. 不破坏 `SteamFeeCalculator`、`build_pyramid_batches`、`ListedAssetLedger` 等既有红线不变量。

---

## 一、核心算法数学定义与边界证明（`P1-1` / `P1-2` / `P1-3` / `P2-1` / `P2-2`）

### 1.1 成交量加权中位数与 `anchor` 样本门槛（`P1-2` / `P1-3`）

设有效历史点集 $S = \{(t_i, p_i, v_i)\}$，满足 $p_i \in \mathbb{R}_{>0}$ 且有限，按价格升序排列为 $p_{(1)} \le p_{(2)} \le \dots \le p_{(n)}$。定义非负整数权重：
$$w_i = \begin{cases} \max(0, \lfloor v_i \rfloor), & \text{若 } \sum_{j=1}^n \max(0, \lfloor v_j \rfloor) > 0 \\ 1, & \text{否则} \end{cases}$$
剔除 $w_i = 0$ 的点后剩余 $m$ 个有序对，总权重 $W = \sum_{i=1}^m w_i$，累计权重 $C_k = \sum_{i=1}^k w_i$。定义**成交量加权中位数** $\mathrm{WM}(S)$：取首个满足 $C_k \ge W/2$ 的下标 $k$：
$$\mathrm{WM}(S) = \begin{cases} p_{(k)}, & C_k > W/2 \text{ 或 } k = m \\ \frac{p_{(k)} + p_{(k+1)}}{2}, & C_k = W/2 \text{ 且 } k < m \end{cases}$$
当所有样本权重相等时，$\mathrm{WM}(S)$ 与 `statistics.median` 严格恒等。

在 `SmartPricingEngine.evaluate_item` 中，令 $R_{30} = \{x \in \text{history} \mid 0 \le T_{\text{now}} - t_x \le 30\text{d},\; p_x > 0,\; \mathrm{isfinite}(p_x)\}$，$B_7 = \{x \in R_{30} \mid T_{\text{now}} - t_x \le 7\text{d}\}$，$V_7 = \sum_{x \in B_7} \max(0, v_x)$，$V_{30} = \sum_{x \in R_{30}} \max(0, v_x)$：
$$\text{anchor} = \begin{cases} 0, & R_{30} = \emptyset \\ \mathrm{WM}(B_7), & |B_7| \ge 3 \text{ 且 } (V_7 \ge 3 \text{ 或 } V_{30} = 0) \\ \mathrm{WM}(R_{30}), & \text{其他情形} \end{cases}$$
随后 `_filter_price_outliers(R_{30}, anchor)` 仅保留 $p \in [0.25 \cdot \text{anchor},\; 3.5 \cdot \text{anchor}]$ 的点构成 $p_{30}$。

**边界证明**：
1. **全空历史**（$R_{30} = \emptyset$）：$\text{anchor} = 0$，跳过过滤，$p_{30} = \emptyset$，无异常。
2. **单点历史**（$|R_{30}| = 1$）：$|B_7| \le 1 < 3$，回退 $\mathrm{WM}(R_{30}) = p_{(1)}$。因 $0.25 p_{(1)} \le p_{(1)} \le 3.5 p_{(1)}$，唯一成交点必然保留，不会触发误清空。
3. **7 日单笔错价攻击**（7 日内 1 笔 1 件 ¥50，8–30 日 20 笔共 200 件 ¥10）：$|B_7| = 1 < 3$，回退 $\mathrm{WM}(R_{30}) = 10.0$，保留区间 $[2.5, 35.0]$，精准剔除 ¥50 错价并保留全部 ¥10 真实历史。
4. **7 日 3 笔极低量错价 + 高频正常成交**（如 100 件 ¥10 + 1 件 ¥50 + 1 件 ¥60）：即便 $|B_7| = 3$，按成交量加权 $\mathrm{WM}(B_7) = 10.0$，仍完全免疫低量错价污染。

### 1.2 长窗口优先 VWAP 回退链（`P1-1`）

由于时间窗口满足嵌套关系 $p_{24} \subseteq p_7 \subseteq p_{14} \subseteq p_{30}$，先分别计算裸均价 $r_k = \mathrm{VWAP}(p_k)$（空集返回 $0$），再按长窗口优先顺序回退：
$$\begin{aligned}
\mathrm{vwap}_{30\text{d}} &= r_{30} \text{ or } \text{ask}_1 \\
\mathrm{vwap}_{14\text{d}} &= r_{14} \text{ or } \mathrm{vwap}_{30\text{d}} \\
\mathrm{vwap}_{7\text{d}} &= r_{7} \text{ or } \mathrm{vwap}_{14\text{d}} \\
\mathrm{vwap}_{24\text{h}} &= r_{24} \text{ or } \mathrm{vwap}_{7\text{d}}
\end{aligned}$$

**边界与防卖飞不变量证明**：
- **近 7 日无成交、8–30 日有成交**（$p_7 = \emptyset, p_{30} \neq \emptyset$）：必有 $r_{30} > 0$，因此 $\mathrm{vwap}_{7\text{d}} = r_{14} \text{ or } r_{30} > 0$，绝不退化为实时 $\text{ask}_1$。反例中 8–24 日均价 ¥10、突发拉盘 $\text{ask}_1 = 50$ 时，$\mathrm{vwap}_{7\text{d}} = 10.0$，$\text{ask}_1 / \mathrm{vwap}_{7\text{d}} = 5.0 \ge 1.28$，强制触发防卖飞熔断。
- **全空历史**（$p_{30} = \emptyset$）：$r_{30}=r_{14}=r_7=r_{24}=0$，四项均平稳兜底至实时 $\text{ask}_1$。

### 1.3 历史抽稀前清洗、14 天全分辨率、UTC+8 对齐与 400 点预算证明（`P1-3` / `P2-2`）

1. **抽稀前清洗（`P1-3`）**：
   - 设 $T_{\text{now}}$ 为当前 UTC-naive 时间，过滤所有非有限/非正价点以及未来时间戳 $t_i > T_{\text{now}}$。
   - 窗口锚点取 $T_{\text{anchor}} = \min(\max_i t_i,\; T_{\text{now}})$，杜绝未来时间戳拉前窗口下界导致清空真实历史。
   - 仅取 $[T_{\text{anchor}} - 30\text{d},\; T_{\text{anchor}}]$ 内有效点，以 $\mathrm{WM}$ 计算中位数并按 $[0.25 \cdot \text{med},\; 3.5 \cdot \text{med}]$ 剔除单笔错价后再进入分桶，杜绝 6h/4h 桶将单笔 ¥250 错价均摊洗白为 ¥3.06×121 件。
   - `evaluate_item` 将清洗后的 `p30` 写入 `MarketMetrics.history`，与 `decimate_history_for_cache` 形成双层纵深防御。
2. **14 天全分辨率 + 14–30 天 UTC+8 午夜对齐分桶（`P2-2`）**：
   - `HISTORY_CACHE_FULL_RES_DAYS = 14`，保留 $[T_{\text{anchor}} - 14\text{d},\; T_{\text{anchor}}]$ 全小时点（最多 $14 \times 24 + 1 = 337$ 点）。
   - 对 $[T_{\text{anchor}} - 30\text{d},\; T_{\text{anchor}} - 14\text{d})$ 区间，将 UTC 时间戳平移至 UTC+8：$t_{\text{cn}} = t + 8\text{h}$，按桶宽 $B \in \{4, 6, 8, 12, 24\}$ 小时向下对齐后移回 UTC：
     $$\text{slot}_{\text{utc}} = \lfloor t_{\text{cn}} / B\text{h} \rfloor \cdot B\text{h} - 8\text{h}$$
     由于 $B \mid 24$，所有桶边界均严格落在 UTC+8 整除小时上，**绝不跨越 `00:00 UTC+8`（`16:00 UTC`）本地午夜**。
3. **400 点预算与零截断证明**：
   - 常规/中低频饰品使用 $B = 4\text{h}$ 桶（最多 96 桶），总点数天然 $\le 400$。
   - 极高频 24/7 满小时饰品（720 小时满点）：14 天全分辨率 337 点 + 16 天 4h 桶 96 点 = 433 点 $> 400$。若直接 `kept[-400:]` 会丢弃最老 33 桶（5.5 天）导致 30 日曲线缩短为 24.5 天。采用**自适应桶宽升档**：按 $B \in (4, 6, 8, 12, 24)$ 顺序尝试，首个满足 $|\text{full\_pts}| + |\text{tail\_buckets}(B)| \le 400$ 即止（720h 满点在 $B = 8\text{h}$ 时为 $337 + 48 = 385 \le 400$，仍完整覆盖 30 天且严格对齐 UTC+8 `00:00 / 08:00 / 16:00`）。
4. **缓存复用前后指标一致性证明**：
   - 近 14 天保持 100% 原始小时点未做任何合并，因此缓存持久化并反序列化后，`vwap_24h`、`vwap_7d`、`vwap_14d`、`p65_24h`、`p85_14d`、`p90_14d`、`drawdown_14d_pct (dd14)` 与 `slope_7d` 均**逐位完全一致（误差为 0）**。
   - 14–30 天内任意本地自然日 $D$ 的桶均为该自然日内小时点的加权子集划分，故聚合后的日加权均价 $\bar{p}(D)$ 与原始小时数据**数学恒等**。

### 1.4 自然日下界裁剪与真实 7 自然日 `ma7`（`P2-2`）

`_build_ui_daily_history(history, days=30, *, now=None)` 先将全部有效非未来点按本地自然日 $d \in \text{date}$ 聚合日加权均价 $\bar{p}(d)$ 与日成交量 $V(d)$。设下界 $d_{\min} = d_{\text{today}} - (\text{days} - 1)$，仅输出 $d_{\min} \le d \le d_{\text{today}}$ 的成交日。对每个输出日 $d$，在**裁剪前全量日桶**上取真实 7 自然日窗口 $W_7(d) = \{d' \mid d - 6\text{d} \le d' \le d\}$：
$$\mathrm{ma7}(d) = \frac{1}{|W_7(d)|}\sum_{d' \in W_7(d)} \bar{p}(d')$$
- **高频饰品**：每日均有成交，$|W_7(d)| = 7$，与标准 7 日均线一致。
- **低频饰品**（如每 7–10 天成交 1 次）：仅统计过去 7 个自然日内的真实成交日，杜绝把过去 49–70 天成交拉成虚假 MA7。

### 1.5 多样本中位数稳健汇率解析（`P2-1`）

- 合理区间由 `[5.5, 9.0]` 收紧为 **`[6.2, 7.8]`**。
- 分子改用 `fetch_price_overview(..., prefer_median=True)`（优先 `median_price`，缺失时回退 `lowest_price`）；分母改用 USD 历史近 24h 成交量加权均价（窗口内不足 2 点时回退末尾至多 24 点加权均价），消除单笔卖一/末笔毛刺。
- 会话内将前 `FX_LOCK_MIN_SAMPLES = 3` 个有效样本存入 `_usd_to_cny_samples`：样本数 $< 3$ 时每次返回当前样本中位数（首笔异常样本无法永久锁死汇率）；样本数 $\ge 3$ 时以 `round(median(samples), 4)` 锁定 `_usd_to_cny_rate` 供全会话复用。

---

## 二、既有单测兼容性核查清单

| 测试文件 | 核查位置 | 兼容结论 | 说明与同步要求 |
|---|---|---|---|
| `tests/test_v26_history_cache_fix.py` | `L306-345` (`test_decimated_cache_covers_30_days_with_under_300_points`) | **需同步断言** | 14 天全小时分辨率本身已达 336–337 点（超出旧 7 天方案 `< 300` 上限）。需将 L333 `self.assertLess(len(rows), 300)` 同步调整为 `self.assertLessEqual(len(rows), 400)`（对齐 `HISTORY_CACHE_MAX_POINTS`）；其余断言（`> 150`、跨度 `>= 29d`、近 7 天 `>= 160`）保持通过。 |
| `tests/test_v29_pricing_calibration.py` | `L27-199` | **完全兼容** | `test_stale_and_future_trades_do_not_advance_clock`（`ask=12, point(20, 10.0)`）在 `P1-1` 下 `vwap_7d=10.0`、`12/10=1.20 < 1.28`，仍保持 `halted=False`；其余用例全部通过。 |
| `tests/test_v24_dota2_support.py` | `L302-324` (`test_history_converts_usd_to_cny_and_drops_when_fx_unavailable`) | **完全兼容** | 测试 `mock.patch.object(client, "fetch_price_overview", return_value=2.10)`，输入 `0.30` USD $\Rightarrow$ 汇率 `7.00` 位于 `[6.2, 7.8]` 内；`_resolve_usd_to_cny_rate` 对 `prefer_median=True` 兼容 `TypeError` 回退。 |
| `tests/test_v25_startup_and_429_optimization.py` | `L223-263` | **完全兼容** | 保留 `listings_breaker_remaining_sec()` 原语义不变，新增 `has_active_listings_breaker()` 与 `preserve_active_breakers=True`。 |
| `tests/test_v29_listing_schema_and_ctx16_fix.py` | `L462-491` | **完全兼容** | 单通道熔断时 `listings_breaker_remaining_sec()` 仍返回 `0`，L490 断言不受影响。 |
| `tests/test_v28_start_menu_pin.py` | `L112-120`, `L247-280` | **完全兼容** | `test_unpin_keeps_shortcut_file` 复核返回 `ok=True, pinned=False`，`unpin_launch_icon` 仍返回 `ok=True`；`build_powershell_command` 仅检查参数标志。 |
| `tests/test_app_launch.py` | `L29-50` | **完全兼容** | `launch_apple_webview_window` 使用幂等 `_shutdown_once()`，保证 `fake_server.shutdown()` 严格调用 1 次，并补齐 `server_close()` 与 `join_background_workers()`。 |
| `tests/test_gui_smoke.py` | `L31-59` | **完全兼容** | 所有边界用例均为有限正数（`0.03`–`100.00`），`P2-3` 仅拒绝 `<= 0` 或非有限值。 |
| `tests/test_module_architecture.py` | `L28-49` | **完全兼容** | `steam_autolister_gui.py` 修改后约 364 行（严格 `< 400` 行），10 个核心符号导出不变。 |

---

## 三、按文件组织的完整替换代码方案

### 文件 1：`src/models.py`（`P1-3`、`P2-2`、`P2-3`）

#### 锚点 1：`src/models.py:253-304`（历史抽稀常量与 `decimate_history_for_cache`）

```python
# -- v3.0 layered history decimation -----------------------------------------
# Keep the last 14 days at full hourly resolution so vwap_7d / vwap_14d /
# p85_14d / p90_14d / dd14 / slope_7d remain bit-identical across cache
# round-trips. Fold days 14..30 into UTC+8 midnight-aligned 4h buckets
# (adaptively stepping up to 6h/8h/12h/24h only when total points exceed
# HISTORY_CACHE_MAX_POINTS so full 30-day span is never truncated).
HISTORY_CACHE_WINDOW_DAYS = 30
HISTORY_CACHE_FULL_RES_DAYS = 14
HISTORY_CACHE_BUCKET_HOURS = 4
HISTORY_CACHE_MAX_POINTS = 400
_UTC_PLUS_8 = dt.timedelta(hours=8)


def _utc_naive(ts: dt.datetime) -> dt.datetime:
    if ts.tzinfo is not None:
        return ts.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return ts


def weighted_median_price(pts: List[PricePoint]) -> float:
    """Volume-weighted median price over finite positive PricePoints."""
    valid = [
        p for p in pts
        if isinstance(p.price_cny, (int, float))
        and math.isfinite(float(p.price_cny))
        and float(p.price_cny) > 0.0
    ]
    if not valid:
        return 0.0
    sp = sorted(valid, key=lambda p: float(p.price_cny))
    weighted = [
        (float(p.price_cny), max(0, int(p.volume)))
        for p in sp
        if int(p.volume or 0) > 0
    ]
    if not weighted:
        weighted = [(float(p.price_cny), 1) for p in sp]
    total_w = sum(w for _, w in weighted)
    half = total_w / 2.0
    cum = 0
    for idx, (price, w) in enumerate(weighted):
        cum += w
        if cum > half:
            return price
        if cum == half:
            if idx + 1 < len(weighted):
                return (price + weighted[idx + 1][0]) / 2.0
            return price
    return weighted[-1][0]


def _bucket_tail_utc8(
    tail_pts: List[PricePoint], bucket_hours: int
) -> List[PricePoint]:
    """Fold tail points into UTC+8 midnight-aligned `bucket_hours` VWAP buckets."""
    buckets: Dict[dt.datetime, List[PricePoint]] = {}
    for p in tail_pts:
        ts_cn = p.timestamp + _UTC_PLUS_8
        slot_cn = ts_cn.replace(
            hour=(ts_cn.hour // bucket_hours) * bucket_hours,
            minute=0,
            second=0,
            microsecond=0,
        )
        slot_utc = slot_cn - _UTC_PLUS_8
        buckets.setdefault(slot_utc, []).append(p)
    out: List[PricePoint] = []
    for slot in sorted(buckets):
        group = buckets[slot]
        vol = sum(max(0, int(p.volume or 0)) for p in group)
        if vol > 0:
            price = (
                sum(float(p.price_cny) * max(0, int(p.volume or 0)) for p in group)
                / vol
            )
        else:
            price = sum(float(p.price_cny) for p in group) / len(group)
        out.append(PricePoint(timestamp=slot, price_cny=price, volume=vol))
    return out


def decimate_history_for_cache(
    history: List[PricePoint], *, now: Optional[dt.datetime] = None
) -> List[PricePoint]:
    """Layered 30-day decimation used when persisting `metrics.history`."""
    if not history:
        return []
    now_ts = _utc_naive(now) if now is not None else dt.datetime.utcnow()
    valid: List[PricePoint] = []
    for p in history:
        try:
            price = float(p.price_cny)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(price) and price > 0.0):
            continue
        ts = _utc_naive(p.timestamp)
        if ts > now_ts:
            continue
        valid.append(
            PricePoint(
                timestamp=ts,
                price_cny=price,
                volume=max(0, int(p.volume or 0)),
            )
        )
    if not valid:
        return []
    valid.sort(key=lambda p: p.timestamp)
    anchor_ts = min(valid[-1].timestamp, now_ts)
    window_start = anchor_ts - dt.timedelta(days=HISTORY_CACHE_WINDOW_DAYS)
    full_res_start = anchor_ts - dt.timedelta(days=HISTORY_CACHE_FULL_RES_DAYS)

    in_win = [p for p in valid if p.timestamp >= window_start]
    if not in_win:
        return []
    med = weighted_median_price(in_win)
    if med > 0.0:
        lo, hi = med * 0.25, med * 3.5
        cleaned = [p for p in in_win if lo <= p.price_cny <= hi]
        if cleaned:
            in_win = cleaned

    full_pts = [p for p in in_win if p.timestamp >= full_res_start]
    tail_pts = [p for p in in_win if p.timestamp < full_res_start]

    chosen_tail: List[PricePoint] = []
    for bh in (HISTORY_CACHE_BUCKET_HOURS, 6, 8, 12, 24):
        chosen_tail = _bucket_tail_utc8(tail_pts, bh)
        if len(full_pts) + len(chosen_tail) <= HISTORY_CACHE_MAX_POINTS:
            break

    kept = chosen_tail + full_pts
    kept.sort(key=lambda p: p.timestamp)
    if len(kept) > HISTORY_CACHE_MAX_POINTS:
        kept = kept[-HISTORY_CACHE_MAX_POINTS:]
    return kept
```

#### 锚点 2：`src/models.py:919-928`（`SteamFeeCalculator.buyer_yuan_to_seller`）

```python
    @classmethod
    def buyer_yuan_to_seller(
        cls, buyer_yuan: float, fee_min_cents: Optional[int] = None
    ) -> Tuple[int, float, float]:
        try:
            val = float(buyer_yuan)
        except (TypeError, ValueError):
            raise ValueError(f"buyer_yuan must be finite and > 0, got {buyer_yuan!r}")
        if not (math.isfinite(val) and val > 0.0):
            raise ValueError(f"buyer_yuan must be finite and > 0, got {buyer_yuan!r}")
        target_cents = max(1, int(round(val * 100)))
        seller_cents, actual_buyer_cents = cls.buyer_to_seller_cents(
            target_cents, fee_min_cents=fee_min_cents
        )
        return seller_cents, seller_cents / 100.0, actual_buyer_cents / 100.0
```

---

### 文件 2：`src/pricing.py`（`P1-1`、`P1-2`、`P1-3`、`P2-3`）

#### 锚点 1：`src/pricing.py:13-34`（导入与 `_finite_pos` 护栏）

```python
import datetime as dt
import math
import time
from itertools import groupby
from typing import Any, Dict, List, Optional, Tuple

from src.models import (
    GAP_THRESHOLDS,
    build_pyramid_batches,
    weighted_median_price,
    AppConfig,
    InventoryGroup,
    ItemValuation,
    MarketMetrics,
    OrderTier,
    PricePoint,
    PyramidBatch,
    SteamFeeCalculator,
)

# Legacy floor for callers using a one-cent fee minimum.
STEAM_ABS_MIN_BUYER_CNY = 0.03


def _finite_pos(val: Any) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return 0.0
    return f if (math.isfinite(f) and f > 0.0) else 0.0
```

#### 锚点 2：`src/pricing.py:227-257`（`evaluate_item` 输入护栏、`P1-2` 锚点、`P1-1` 长窗口优先回退）

```python
        _min_buyer_cny = SteamFeeCalculator.min_buyer_cny()
        tiers = [t for t in (tiers or []) if _finite_pos(t.price_cny) > 0.0]
        ask1 = _finite_pos(tiers[0].price_cny) if tiers else 0.0
        bid1_clean = _finite_pos(bid1)
        bid1 = bid1_clean if bid1_clean > 0.0 else round(ask1 * 0.85, 2)
        ext_cash_clean = _finite_pos(ext_cash)
        ext_cash = ext_cash_clean if ext_cash_clean > 0.0 else None
        # PricePoint times and the optional replay clock are UTC. Deadlines are local.
        now_ts = _to_utc_naive(now) if now is not None else dt.datetime.utcnow()

        def in_window(p: PricePoint, seconds: int) -> bool:
            return 0 <= (now_ts - _to_utc_naive(p.timestamp)).total_seconds() <= seconds

        recent = sorted(
            (
                p for p in (history or [])
                if in_window(p, 30 * 86400) and _finite_pos(p.price_cny) > 0.0
            ),
            key=lambda p: _to_utc_naive(p.timestamp),
        )
        # P1-2: Require sufficient 7d sample (>=3 prints and >=3 total volume)
        # before using 7d baseline; otherwise fall back to 30d volume-weighted median.
        baseline_pts = [p for p in recent if in_window(p, 7 * 86400)]
        baseline_vol = sum(max(0, int(p.volume or 0)) for p in baseline_pts)
        recent_vol = sum(max(0, int(p.volume or 0)) for p in recent)
        if not recent:
            anchor = 0.0
        elif len(baseline_pts) >= 3 and (baseline_vol >= 3 or recent_vol == 0):
            anchor = weighted_median_price(baseline_pts)
        else:
            anchor = weighted_median_price(recent)

        p30 = self._filter_price_outliers(recent, anchor)
        p14 = [p for p in p30 if in_window(p, 14 * 86400)]
        p7 = [p for p in p14 if in_window(p, 7 * 86400)]
        p24 = [p for p in p7 if in_window(p, 86400)]

        # P1-1: Long-window-first fallback (vwap_30d -> vwap_14d -> vwap_7d -> vwap_24h),
        # only falling back to live ask1 when ALL 30-day history is empty.
        raw_30d = self._vwap(p30)
        raw_14d = self._vwap(p14)
        raw_7d = self._vwap(p7)
        raw_24h = self._vwap(p24)

        vwap_30d = raw_30d or ask1
        vwap_14d = raw_14d or vwap_30d
        vwap_7d = raw_7d or vwap_14d
        vwap_24h = raw_24h or vwap_7d

        p65_24h = self._percentile(p24 or p7 or p14 or p30, 0.65) or ask1
        p85_14d = self._percentile(p14 or p30, 0.85) or ask1
        p90_14d = self._percentile(p14 or p30, 0.90) or ask1
```

#### 锚点 3：`src/pricing.py:310-348` 与 `src/pricing.py:422-427`（成本护栏、清洗后 `p30` 落盘与底价护栏）

```python
        effective_cost = _finite_pos(group.unit_buy_cost_cny)
        cost_is_estimated = False
        if effective_cost <= 0:
            if ext_cash and ext_cash > 0:
                effective_cost = round(ext_cash, 2)
            else:
                effective_cost = round(
                    vwap_7d * self.config.default_assumed_cash_ratio, 2
                )
            cost_is_estimated = True

        metrics = MarketMetrics(
            ask1_cny=ask1,
            bid1_cny=bid1,
            vwap_24h=vwap_24h,
            vwap_7d=vwap_7d,
            vwap_14d=vwap_14d,
            vwap_30d=vwap_30d,
            p65_24h=p65_24h,
            p85_14d=p85_14d,
            p90_14d=p90_14d,
            daily_volume_7d=d_vol,
            evening_peak_volume=ev_vol,
            last_3h_volume=last_3h_vol,
            expected_3h_volume=exp_3h_vol,
            slope_7d_pct_per_day=slope_7d,
            r_squared_7d=r2_7d,
            drawdown_14d_pct=dd14,
            rebound_from_low_pct=reb,
            regime=regime,
            regime_cn=regime_cn,
            is_pump_alert=is_pump,
            pump_reason="；".join(pump_notes),
            external_cash_cny=ext_cash,
            cross_platform_ratio=cross_r,
            history=p30,
            tiers=tiers,
        )
```

```python
        raw_res = (
            self.config.min_acceptable_price_cny
            if self.config.min_acceptable_price_cny is not None
            else self.config.min_price_cny
        )
        reservation_cny = _finite_pos(raw_res) or None
```

---

### 文件 3：`src/steam_client.py`（`P1-9`、`P1-11`、`P2-1`）

#### 锚点 1：顶部导入补充 `from statistics import median`，并在 `__init__`（`L218-224`）新增状态字段

```python
        self.last_protected_context_error: str = ""
        self.last_failed_app_ids: Dict[int, str] = {}
        self.last_inventory_auth_suspected_expired: bool = False
        self.last_session_auth_failed: bool = False
        self._usd_to_cny_rate: float = 0.0
        self._usd_to_cny_samples: List[float] = []
        self.last_ctx2_total_count: int = 0
        self._last_ctx2_asset_count: int = 0
```

#### 锚点 2：`src/steam_client.py:478-532`（`P1-9` 保留未到期单通道 429 冷却期）

```python
    def reset_listings_channel_state(
        self, preserve_active_breakers: bool = False
    ) -> None:
        now = time.time()
        if not preserve_active_breakers or now >= self._listings_breaker_until:
            self._listings_available = None
            self._listings_breaker_until = 0.0
        if not preserve_active_breakers or now >= self._listings_ssr_breaker_until:
            self._listings_ssr_available = None
            self._listings_ssr_breaker_until = 0.0
        if not self.has_active_listings_breaker():
            self.last_listings_rate_limited = False
            self.last_listings_error = ""

    def has_active_listings_breaker(self) -> bool:
        """Return True if EITHER JSON or SSR listings channel has an unexpired 429 cooldown."""
        return (
            not self._listings_query_channel_open()
            or not self._listings_ssr_channel_open()
        )
```

#### 锚点 3：`src/steam_client.py:774-942`（`P1-11` 主游戏判定、次游戏真实失败捕获、`(app_id, asset_id)` 去重）

```python
    def _fetch_context_assets(
        self,
        context_id: int,
        strict: bool = True,
        app_id: Optional[int] = None,
        *,
        is_primary_app: Optional[bool] = None,
        fast_retry: bool = False,
    ) -> Tuple[List[Dict[str, Any]], Dict[Tuple[str, str], Dict[str, Any]]]:
        """Fetch one inventory context (2 = normal, 16 = trade protected)."""
        target_app_id = int(app_id or self.config.app_id)
        if is_primary_app is None:
            is_primary_app = target_app_id == int(self.config.app_id)
        assets_all: List[Dict[str, Any]] = []
        desc_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
        start_assetid: Optional[str] = None
        is_secondary = int(context_id) != int(self.config.context_id)
        if is_secondary and is_primary_app:
            self.last_protected_context_error = ""
        headers = self._inventory_referer()
        headers["X-Requested-With"] = "XMLHttpRequest"
        request_kwargs: Dict[str, Any] = {"extra_headers": headers}
        if not strict or fast_retry:
            request_kwargs.update(
                {
                    "max_retries_override": 2,
                    "backoff_429_override": 3.0,
                    "timeout_override": 10.0,
                }
            )

        while True:
            params: Dict[str, Any] = {"l": self.config.language, "count": 2000}
            if start_assetid:
                params["start_assetid"] = start_assetid
            url = (
                f"https://steamcommunity.com/inventory/"
                f"{self.config.steam_id}/{target_app_id}/{int(context_id)}?"
                + urllib.parse.urlencode(params)
            )
            try:
                data = self.request_json(url, **request_kwargs)
            except Exception as exc:
                if strict:
                    raise
                if is_secondary and is_primary_app:
                    self.last_protected_context_error = str(exc)
                return [], {}
            if not data or not data.get("success"):
                if strict:
                    raise RuntimeError("读取 Steam 库存失败，请检查 Cookie 或加速器状态")
                if is_secondary and is_primary_app:
                    self.last_protected_context_error = (
                        f"success={data.get('success') if isinstance(data, dict) else 'null'}"
                    )
                return [], {}

            if not is_secondary and is_primary_app and isinstance(data, dict):
                try:
                    t_cnt = int(data.get("total_inventory_count") or 0)
                    if t_cnt > self.last_ctx2_total_count:
                        self.last_ctx2_total_count = t_cnt
                except (TypeError, ValueError):
                    pass

            for d in data.get("descriptions", []):
                desc_map[(str(d.get("classid", "")), str(d.get("instanceid", "0")))] = d
            for a in data.get("assets", []):
                assets_all.append(a)

            if is_secondary and is_primary_app and not assets_all:
                if (
                    is_steam_cookie_expired(self.config.steam_login_secure)
                    or getattr(self, "last_session_auth_failed", False)
                    or (self.last_ctx2_total_count > self._last_ctx2_asset_count)
                ):
                    self.last_protected_context_error = (
                        "Steam 登录态已过期，contextid=16 仅返回空结果，7天冷却/交易保护饰品被隐藏"
                    )
                    self.last_inventory_auth_suspected_expired = True

            if data.get("more_items") and data.get("last_assetid"):
                start_assetid = str(data["last_assetid"])
            else:
                break
        return assets_all, desc_map

    def fetch_inventory_groups(
        self,
        excluded_set: set,
        saved_costs: Dict[str, float],
        ledger_latest_ts_by_hash: Optional[Dict[str, float]] = None,
    ) -> List[InventoryGroup]:
        if not self.config.steam_id:
            raise ValueError("请先在【账号与接口设置】中填写 SteamID 或 Cookie")

        self.last_inventory_auth_suspected_expired = False
        self.last_protected_context_error = ""
        self.last_failed_app_ids = {}
        self.last_ctx2_total_count = 0
        self._last_ctx2_asset_count = 0

        enabled_apps = (
            self.config.get_enabled_app_ids()
            if hasattr(self.config, "get_enabled_app_ids")
            else [int(self.config.app_id)]
        )
        primary_app_id = int(enabled_apps[0]) if enabled_apps else int(self.config.app_id)
        desc_by_ctx: Dict[Tuple[int, int, str, str], Dict[str, Any]] = {}
        tagged: List[Tuple[Dict[str, Any], int, int]] = []
        seen: Set[Tuple[int, str]] = set()
        any_app_succeeded = False
        primary_error: Optional[Exception] = None
        protected_ctx = int(getattr(self.config, "trade_protected_context_id", 16) or 16)

        for aid in enabled_apps:
            aid_int = int(aid)
            is_primary = aid_int == primary_app_id
            if is_primary:
                try:
                    assets_all, desc_map = self._fetch_context_assets(
                        int(self.config.context_id),
                        strict=True,
                        app_id=aid_int,
                        is_primary_app=True,
                    )
                    any_app_succeeded = True
                    self._last_ctx2_asset_count = len(assets_all)
                    if self.last_ctx2_total_count > len(assets_all):
                        self.last_inventory_auth_suspected_expired = True
                        self.last_protected_context_error = (
                            f"Steam 登录态可能已过期（库存总数 {self.last_ctx2_total_count} 件，"
                            f"仅返回 {len(assets_all)} 件公开饰品，7天冷却/交易保护饰品被隐藏）"
                        )
                except Exception as exc:
                    primary_error = exc
                    self.last_failed_app_ids[aid_int] = str(exc)
                    assets_all, desc_map = [], {}
            else:
                try:
                    assets_all, desc_map = self._fetch_context_assets(
                        int(self.config.context_id),
                        strict=True,
                        app_id=aid_int,
                        is_primary_app=False,
                        fast_retry=True,
                    )
                    any_app_succeeded = True
                except Exception as exc:
                    self.last_failed_app_ids[aid_int] = str(exc)
                    assets_all, desc_map = [], {}

            for k, v in desc_map.items():
                desc_by_ctx[(aid_int, int(self.config.context_id), k[0], k[1])] = v
            for a in assets_all:
                asset_id_str = str(a.get("assetid"))
                seen_key = (aid_int, asset_id_str)
                if seen_key in seen:
                    continue
                seen.add(seen_key)
                tagged.append((a, aid_int, int(self.config.context_id)))

            # Trade-protected context (contextid=16) applies to CS2 (730) only.
            if aid_int == 730 and protected_ctx and protected_ctx != int(self.config.context_id):
                try:
                    tp_assets, tp_desc = self._fetch_context_assets(
                        protected_ctx, strict=False, app_id=730, is_primary_app=True
                    )
                except Exception:
                    tp_assets, tp_desc = [], {}
                for k, v in tp_desc.items():
                    desc_by_ctx[(aid_int, protected_ctx, k[0], k[1])] = v
                for a in tp_assets:
                    asset_id_str = str(a.get("assetid"))
                    seen_key = (aid_int, asset_id_str)
                    if seen_key in seen:
                        continue
                    seen.add(seen_key)
                    tagged.append((a, aid_int, protected_ctx))

        if not any_app_succeeded and primary_error is not None:
            raise primary_error
```

#### 锚点 4：`src/steam_client.py:1180-1207`、`L1329-1375`、`L1490`、`L1560`（`P2-1`）

```python
    FX_USD_TO_CNY_MIN = 6.2
    FX_USD_TO_CNY_MAX = 7.8
    FX_LOCK_MIN_SAMPLES = 3

    def reset_usd_to_cny_rate(self) -> None:
        self._usd_to_cny_rate = 0.0
        self._usd_to_cny_samples = []

    @staticmethod
    def _recent_usd_ref_price(pts: List[PricePoint]) -> float:
        """Compute recent 24h volume-weighted average USD price to resist single-print spikes."""
        valid = [
            p for p in pts
            if math.isfinite(float(p.price_cny)) and float(p.price_cny) > 0.0
        ]
        if not valid:
            return 0.0
        end_ts = valid[-1].timestamp
        cutoff = end_ts - dt.timedelta(hours=24)
        win = [p for p in valid if p.timestamp >= cutoff]
        if len(win) < 2:
            win = valid[-24:]
        vol = sum(max(0, int(p.volume or 0)) for p in win)
        if vol > 0:
            return (
                sum(float(p.price_cny) * max(0, int(p.volume or 0)) for p in win)
                / vol
            )
        return sum(float(p.price_cny) for p in win) / len(win)

    def _resolve_usd_to_cny_rate(
        self,
        market_hash_name: str,
        usd_ref_price: float,
        app_id: Optional[int] = None,
    ) -> float:
        """Infer live USD->CNY FX rate via median_price / 24h-USD-VWAP and multi-sample median."""
        if (
            self.FX_USD_TO_CNY_MIN <= self._usd_to_cny_rate <= self.FX_USD_TO_CNY_MAX
            and (
                not self._usd_to_cny_samples
                or len(self._usd_to_cny_samples) >= self.FX_LOCK_MIN_SAMPLES
            )
        ):
            return self._usd_to_cny_rate
        if not (math.isfinite(float(usd_ref_price)) and float(usd_ref_price) > 0.0):
            return round(float(median(self._usd_to_cny_samples)), 4) if self._usd_to_cny_samples else 0.0
        try:
            try:
                cny_price = float(
                    self.fetch_price_overview(
                        market_hash_name,
                        fast_mode=True,
                        app_id=app_id,
                        prefer_median=True,
                    )
                    or 0.0
                )
            except TypeError:
                cny_price = float(
                    self.fetch_price_overview(
                        market_hash_name, fast_mode=True, app_id=app_id
                    )
                    or 0.0
                )
        except Exception:
            if self._usd_to_cny_samples:
                return round(float(median(self._usd_to_cny_samples)), 4)
            return 0.0
        if not (math.isfinite(cny_price) and cny_price > 0.0):
            return round(float(median(self._usd_to_cny_samples)), 4) if self._usd_to_cny_samples else 0.0
        rate = cny_price / float(usd_ref_price)
        if self.FX_USD_TO_CNY_MIN <= rate <= self.FX_USD_TO_CNY_MAX:
            self._usd_to_cny_samples.append(round(rate, 4))
            med_rate = round(float(median(self._usd_to_cny_samples)), 4)
            if len(self._usd_to_cny_samples) >= self.FX_LOCK_MIN_SAMPLES:
                self._usd_to_cny_rate = med_rate
            return med_rate
        return round(float(median(self._usd_to_cny_samples)), 4) if self._usd_to_cny_samples else 0.0
```

`fetch_price_overview`（`L1329-1375`）签名与取值行调整：

```python
    def fetch_price_overview(
        self,
        market_hash_name: str,
        fast_mode: bool = False,
        app_id: Optional[int] = None,
        *,
        prefer_median: bool = False,
    ) -> float:
        """Lightweight real ask1 (or median_price) fallback from Steam."""
        if not self._priceoverview_channel_open():
            raise RuntimeError("价格概览通道处于 429 限流保护期")
        target_app_id = int(app_id or self.config.app_id)
        qs = urllib.parse.urlencode(
            {
                "appid": target_app_id,
                "currency": self.config.currency,
                "market_hash_name": market_hash_name,
            }
        )
        kwargs: Dict[str, Any] = {}
        if fast_mode:
            kwargs.update(
                {
                    "max_retries_override": max(1, int(self.config.read_max_retries)),
                    "backoff_429_override": 5.0,
                    "timeout_override": float(self.config.read_timeout_sec),
                }
            )
        try:
            data = self.request_json(
                f"https://steamcommunity.com/market/priceoverview/?{qs}", **kwargs
            )
        except Exception as exc:
            if self._is_429_error(exc):
                self._trip_priceoverview_breaker()
            raise
        if not data.get("success"):
            raise RuntimeError(f"价格概览查询失败: {market_hash_name}")
        if prefer_median:
            raw = str(data.get("median_price") or data.get("lowest_price") or "")
        else:
            raw = str(data.get("lowest_price") or data.get("median_price") or "")
        # Note: Wave 1 P0-1 currency guard applies right here before stripping ¥/￥.
        raw = raw.replace("¥", "").replace("￥", "").replace(" ", "").strip()
        if "," in raw and "." in raw:
            raw = raw.replace(",", "")  # 1,234.56 -> 1234.56
        elif "," in raw:
            raw = raw.replace(",", ".")  # 0,95 -> 0.95
        match = re.search(r"\d+(?:\.\d+)?", raw)
        if not match:
            raise RuntimeError(f"价格概览无有效价格: {market_hash_name}")
        price = float(match.group(0).replace(",", "."))
        if not (math.isfinite(price) and price > 0):
            raise RuntimeError(f"价格概览价格无效: {market_hash_name}")
        return price
```

同时将 `src/steam_client.py:1490` 与 `L1560` 调用改为：

```python
fx = self._resolve_usd_to_cny_rate(
    market_hash_name,
    self._recent_usd_ref_price(pts),
    app_id=target_app_id,
)
```

---

### 文件 4：`src/buff_sync.py`（`P1-15`）

#### 锚点 1：顶部导入新增 `import hashlib`

#### 锚点 2：`src/buff_sync.py:124-139`（修复中文剪贴板记录匹配死代码）

```python
            if m_hash_low and r_hash:
                if r_hash == m_hash_low:
                    matched.append(rec)
                    continue
                # Allow clipboard_paste records (including legacy rows where
                # Chinese names were saved in market_hash_name) to fall through
                # to Chinese name matching.
                if rec.source != "clipboard_paste":
                    continue
            if m_cn_full and r_cn:
                if r_cn == m_cn_full:
                    matched.append(rec)
                elif (
                    rec.source == "clipboard_paste"
                    and m_cn_clean
                    and "(" not in r_cn
                    and r_cn == m_cn_clean
                    and _variant_tag(r_cn) == m_tag
                ):
                    matched.append(rec)
```

#### 锚点 3：`src/buff_sync.py:167-203`（非 ASCII 留空 `market_hash_name` + 确定性哈希 `order_id` 去重）

```python
    def parse_pasted_orders_text(self, raw_text: str) -> int:
        """
        Parses raw copied text from BUFF / Youpin purchase history webpage.
        Supports lines like:
          '千瓦武器箱 ¥3.85 × 20 购买成功'
          'Kilowatt Case ¥ 4.02 x 25'
        Returns number of NEW records added (re-pasting the same text is idempotent).
        """
        added = 0
        now_ts = int(time.time())
        pattern = re.compile(
            r"([^\n\r¥￥]{2,40}?)\s*[¥￥]\s*(\d+(?:\.\d{1,2})?)"
            r"(?:\s*[xX×*]\s*(\d+))?"
        )
        line_occ: Dict[Tuple[str, str, int], int] = {}
        for idx, match in enumerate(pattern.finditer(raw_text)):
            raw_name = match.group(1).strip(" \t-|·•")
            price = float(match.group(2))
            qty = int(match.group(3)) if match.group(3) else 1
            if price <= 0 or not raw_name:
                continue
            sig = (raw_name.lower(), f"{price:.2f}", qty)
            occ = line_occ.get(sig, 0)
            line_occ[sig] = occ + 1
            digest = hashlib.sha256(
                f"{sig[0]}|{sig[1]}|{sig[2]}|{occ}".encode("utf-8")
            ).hexdigest()[:16]
            oid = f"paste_{digest}"
            is_ascii = all(ord(ch) < 128 for ch in raw_name)
            is_new = self.add_order(
                PurchaseOrderRecord(
                    order_id=oid,
                    market_hash_name=raw_name if is_ascii else "",
                    market_name_cn=raw_name,
                    unit_price_cny=price,
                    quantity=qty,
                    purchased_at=now_ts - idx,
                    source="clipboard_paste",
                )
            )
            if is_new:
                added += 1
        if added > 0:
            self.save()
        return added
```

---

### 文件 5：`src/inventory_sync_flow.py`（`P2-5`）

#### 锚点：顶部新增 `import re`，替换 `L151-162` 并新增静态方法 `_is_rate_limit_message`

```python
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
```

在 `_run()` 内替换 `L151-161`：

```python
            if not ok and self._is_rate_limit_message(message):
                self._set(
                    state=self.STATE_RATE_LIMITED,
                    ok=False,
                    inProgress=False,
                    phaseText=f"Steam 限速：{message}",
                    error=str(message or ""),
                    rateLimitRetryAfterSec=30,
                    finishedAt=time.time(),
                )
```

---

### 文件 6：`src/apple_server.py`（`P1-9`、`P1-10`、`P1-11`、`P2-1`、`P2-2`、`P2-5`）

#### 锚点 1：`src/apple_server.py:1007`（同步清空多样本汇率缓存）

```python
        if hasattr(self.client, "reset_usd_to_cny_rate"):
            self.client.reset_usd_to_cny_rate()
        else:
            self.client._usd_to_cny_rate = 0.0
```

#### 锚点 2：`src/apple_server.py:3793-3801`（`P1-9` 切线保留未到期 JSON/SSR 429 冷却期）

```python
        if previous_route != (self.config.steam_direct, self.config.proxy_url, self.config.steam_proxy_fallback):
            self.client._system_read_until = 0.0
            # A real server cooldown on either JSON or SSR channel still applies after switching routes.
            self.client.reset_listings_channel_state(preserve_active_breakers=True)
            if not self.client.has_active_listings_breaker():
                self._set_listing_sync_state(
                    state="idle", rateLimited=False, lastError="", phaseText="网络设置已更新"
                )
```

#### 锚点 3：`src/apple_server.py:3973-3977`（`P1-11` `test_all_connections` 探测 `enabled_apps[0]`）

```python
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
```

#### 锚点 4：`src/apple_server.py:4204-4244`（`P2-2` 按自然日下界裁剪并下发真实 7 自然日 `ma7`）

```python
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
```

#### 锚点 5：`src/apple_server.py:4361-4390`（`P1-10` 冷却合并清空 `cg.asset_ids` + 按 `enabled_app_ids` 过滤；`P1-11` 次游戏失败保留缓存并告警）

```python
            enabled_app_set = set(
                self.config.get_enabled_app_ids()
                if hasattr(self.config, "get_enabled_app_ids")
                else [int(self.config.app_id)]
            )
            failed_apps: Dict[int, str] = dict(
                getattr(self.client, "last_failed_app_ids", None) or {}
            )
            secondary_app_warnings: List[str] = []
            if failed_apps and self.snapshot_cache.is_valid_for(self.config.steam_id):
                by_key = {(int(g.app_id), g.market_hash_name): g for g in groups}
                for cached_v in self.snapshot_cache.snapshot_valuations(excl_set):
                    cg = cached_v.group
                    aid_int = int(cg.app_id)
                    if aid_int not in failed_apps or aid_int not in enabled_app_set:
                        continue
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
                    if int(cg.app_id) not in enabled_app_set:
                        continue
                    if not cg.cooldown_asset_ids:
                        continue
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
```

并在 `price_warnings: List[str] = list(secondary_app_warnings)` 处初始化告警列表，确保次游戏拉取失败的告警能随本次同步结果完整透传。

#### 锚点 6：`src/apple_server.py:4664-4690`（`P2-5` 保留内层 `priceoverview` 429 异常）

```python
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
                            failed_hashes.add(g.market_hash_name)
                            val = self.engine.evaluate_item(
                                g,
                                [OrderTier(price_cny=10.0, tier_volume=5, cumulative_volume=5)],
                                8.5,
                                [],
                                None,
                            )
                            detail = (
                                f"价格概览: {exc2}；订单簿: {exc}"
                                if str(exc2) and str(exc) and str(exc2) != str(exc)
                                else str(exc2 or exc)
                            )
                            price_warnings.append(
                                f"{g.market_hash_name}: 盘口全部失败 ({detail})"
                            )
```

---

### 文件 7：`ui/apple_stocks_ui.html`（`P2-2` 前端优先消费后端 `ma7`）

#### 锚点：`ui/apple_stocks_ui.html:2871-2880`

```javascript
      // Prefer backend true 7-calendar-day MA7; fall back to local rolling mean only for legacy rows.
      const ma7Series = pts.map((pt, idx) => {
        const backendMa7 = Number(pt && pt.ma7);
        if (Number.isFinite(backendMa7) && backendMa7 > 0) {
          return backendMa7;
        }
        const start = Math.max(0, idx - 6);
        let sum = 0, cnt = 0;
        for (let k = start; k <= idx; k++) {
          const v = Number(pts[k] && pts[k].price);
          if (Number.isFinite(v) && v > 0) {
            sum += v;
            cnt++;
          }
        }
        return cnt > 0 ? sum / cnt : (Number(pt && pt.price) || 0);
      });
```

---

### 文件 8：`src/cdp_auto_auth.py`（`P2-8`）

#### 锚点 1：`src/cdp_auto_auth.py:79-108`（`CdpWebSocket.__init__` 握手失败立即关闭 Socket）

```python
    def __init__(self, ws_url: str, timeout: float = 5.0):
        parsed = urllib.parse.urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or DEFAULT_CDP_PORT
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        self.sock = socket.create_connection((host, port), timeout=timeout)
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            handshake = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            )
            self.sock.sendall(handshake.encode("ascii"))

            resp = b""
            while b"\r\n\r\n" not in resp:
                chunk = self.sock.recv(1024)
                if not chunk:
                    raise RuntimeError("CDP WebSocket handshake closed unexpectedly")
                resp += chunk
            header_part, self._buffer = resp.split(b"\r\n\r\n", 1)
            if b"101" not in header_part.splitlines()[0]:
                raise RuntimeError(f"CDP WebSocket handshake failed: {header_part[:100]!r}")
        except Exception:
            self.close()
            raise
```

#### 锚点 2：`src/cdp_auto_auth.py:296-302`（`extract_cookies_from_cdp` 优先 `page` 目标）

```python
    ws_url = ""
    for t in targets:
        if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
            ws_url = str(t["webSocketDebuggerUrl"])
            break
    if not ws_url:
        for t in targets:
            if t.get("webSocketDebuggerUrl"):
                ws_url = str(t["webSocketDebuggerUrl"])
                break
    if not ws_url:
        return out
```

---

### 文件 9：`src/start_menu.py`（`P2-8`）

#### 锚点 1：`src/start_menu.py:318-328`（`_powershell_exe` 优先 `System32` 绝对路径防 PATH 劫持）

```python
def _powershell_exe() -> Optional[str]:
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    sys32_ps = os.path.join(
        system_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
    )
    if os.path.exists(sys32_ps):
        return sys32_ps
    for cand in ("powershell.exe", "pwsh.exe"):
        found = shutil.which(cand)
        if found:
            return found
    return None
```

#### 锚点 2：`src/start_menu.py:677-691`（`unpin_launch_icon` 如实回报复核失败与仍固定状态）

```python
    verify = get_pin_status()
    if not verify.get("ok"):
        return {
            "ok": False,
            "supported": True,
            "pinned": True,
            "shortcut_path": shortcut_path,
            "shortcut_exists": True,
            "verbs": verbs,
            "message": "已发出取消固定指令，但复核状态失败（%s）。请在开始屏幕确认。"
            % (verify.get("message") or "未知错误"),
        }
    still_pinned = bool(verify.get("pinned"))
    return {
        "ok": not still_pinned,
        "supported": True,
        "pinned": still_pinned,
        "shortcut_path": shortcut_path,
        "shortcut_exists": True,
        "verbs": verify.get("verbs") or verbs,
        "message": (
            "已取消开始屏幕固定（开始菜单快捷方式保留）。"
            if not still_pinned
            else "已发出取消固定指令，但系统仍显示为已固定；请在开始屏幕手动右键取消固定。"
        ),
    }
```

---

### 文件 10：`steam_autolister_gui.py`（`P2-9`，严格 `< 400` 行且保留全部 10 个核心符号）

#### 锚点 1：`steam_autolister_gui.py:69-93`（`_self_test_stream` 使用 `sys.__stdout__ is not None`）

```python
def _self_test_stream() -> Tuple[Any, bool]:
    """Return ``(stream, should_close)`` for the self-test report.

    * Console run (``python steam_autolister_gui.py --headless-self-test``):
      use stdout but relax the error handler, so the '•' bullets cannot raise
      ``UnicodeEncodeError`` on a GBK (cp936) Windows console.
    * Windowed ``.exe`` (``console=False`` => ``sys.__stdout__ is None``): write
      ``self_test.log`` next to the executable even after
      ``_ensure_safe_stdio_for_windowed_exe()`` binds ``sys.stdout`` to StringIO.
    """
    stream = sys.stdout
    if sys.__stdout__ is not None and stream is not None:
        try:
            stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
        return stream, False

    base = (
        os.path.dirname(os.path.abspath(sys.executable))
        if getattr(sys, "frozen", False)
        else os.getcwd()
    )
    return open(os.path.join(base, "self_test.log"), "w", encoding="utf-8"), True
```

#### 锚点 2：`steam_autolister_gui.py:189-284`（`launch_apple_webview_window` 补齐幂等 `shutdown()` + `server_close()` + `join_background_workers()`）

```python
def launch_apple_webview_window(config: AppConfig) -> int:
    cdp_port = find_free_cdp_port(DEFAULT_CDP_PORT)
    backend = AppleDesktopBackend(config)
    backend.cdp_port = cdp_port
    backend.start_startup_auto_pull_if_ready()
    server, port = create_apple_http_server(backend, "127.0.0.1", 0)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    closed = False

    def _shutdown_once() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
        try:
            AppleDesktopBackend.join_background_workers(timeout=3.0)
        except Exception:
            pass

    try:
        is_real_server = isinstance(server, http.server.HTTPServer)
        if is_real_server:
            _WaitUntilServerReady("127.0.0.1", port, timeout_sec=3.0)

        url = f"http://127.0.0.1:{port}/"

        # 1. Try pywebview if installed
        try:
            import webview  # type: ignore
            webview.create_window(
                "Steam AutoFlip v1.6.0 — Apple Cupertino",
                url,
                width=1420,
                height=880,
                min_size=(1120, 720),
            )
            webview.start()
            return 0
        except Exception:
            pass

        # 2. On Windows 11, launch native Edge WebView2 App Mode (--app=...)
        if sys.platform == "win32":
            edge_candidates = [
                shutil.which("msedge"),
                r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            ]
            for exe in edge_candidates:
                if exe and os.path.exists(exe):
                    try:
                        base_dir = (
                            os.environ.get("LOCALAPPDATA")
                            or os.environ.get("TEMP")
                            or os.getcwd()
                        )
                        profile_dir = os.path.join(
                            base_dir, "SteamAutoFlip", "edge-app-profile"
                        )
                        os.makedirs(profile_dir, exist_ok=True)
                        proc = subprocess.Popen(
                            [
                                exe,
                                f"--app={url}",
                                "--window-size=1420,880",
                                "--disable-extensions",
                                "--no-first-run",
                                "--no-default-browser-check",
                                "--no-service-autorun",
                                "--disable-background-mode",
                                "--disable-background-timer-throttling",
                                "--disable-renderer-backgrounding",
                                "--disable-features=msEdgeStartupBoost",
                                "--proxy-bypass-list=<-loopback>",
                                f"--remote-debugging-port={cdp_port}",
                                f"--remote-allow-origins=http://127.0.0.1:{cdp_port}",
                                f"--user-data-dir={profile_dir}",
                            ]
                        )
                        proc.wait()
                        if is_real_server:
                            wait_for_window_lifecycle(backend)
                        return 0
                    except Exception:
                        pass

        # 3. Fallback to Tkinter or default browser
        if TK_AVAILABLE:
            _shutdown_once()
            import tkinter as tk

            root = tk.Tk()
            _app = SteamAutoListerApp(root, config)
            root.mainloop()
            return 0

        webbrowser.open(url)
        if is_real_server:
            wait_for_window_lifecycle(backend, startup_grace_sec=60.0)
        return 0
    finally:
        _shutdown_once()
```

---

### 文件 11：`build_exe.py`（`P2-9`）

#### 锚点 1：`build_exe.py:38-50`（移除硬编码个人路径，改用 `%LOCALAPPDATA%` 动态发现）

```python
# Candidate interpreters, most specific first.
_LOCAL_PYTHON_ROOT = os.path.join(
    os.environ.get("LOCALAPPDATA", ""), "Programs", "Python"
)
CANDIDATES = [
    sys.executable,
    "python",
    "python3",
    "py",
] + (
    [
        os.path.join(_LOCAL_PYTHON_ROOT, ver, "python.exe")
        for ver in ("Python312", "Python311", "Python310", "Python39", "Python38")
    ]
    if os.environ.get("LOCALAPPDATA")
    else []
) + [
    r"C:\Python38\python.exe",
    r"C:\Python311\python.exe",
    r"C:\Python312\python.exe",
    r"C:\Program Files\Python311\python.exe",
]
```

#### 锚点 2：`build_exe.py:101-135`（将 `taskkill` 移至 `--check` 与 `--headless-self-test` 之后）

```python
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--python", help="显式指定带 tkinter 的 Python 解释器")
    ap.add_argument("--check", action="store_true", help="仅检测环境，不打包")
    ap.add_argument("--skip-test", action="store_true", help="跳过打包前自检")
    args = ap.parse_args()

    exe = os.path.abspath(args.python) if args.python else find_interpreter()
    if not _has_tkinter(exe):
        raise SystemExit(f"[!] 指定解释器缺少 tkinter: {exe}")
    print(f"[1/4] 使用解释器: {exe}  (Python {_version(exe)})")
    if args.check:
        return 0

    if not args.skip_test:
        print("[2/4] 运行无头自检 (--headless-self-test)...")
        r = subprocess.run([exe, GUI_FILE, "--headless-self-test"], cwd=PROJECT_ROOT)
        if r.returncode != 0:
            print("[!] 自检失败，已中止打包。")
            return 1
    else:
        print("[2/4] 已跳过自检")

    ensure_pyinstaller(exe)

    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/IM", "SteamAutoLister.exe"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    print("[3/4] 编译 SteamAutoLister.exe ...")
```

---

## 四、配套单测规格：`tests/test_v30_wave3_pricing_and_runtime.py`

新增离线单元测试文件 `tests/test_v30_wave3_pricing_and_runtime.py`（零真实网络请求、使用 `tempfile.TemporaryDirectory` 隔离落盘），覆盖全部 13 项缺陷：

### 1. `TestWave3PricingAndDecimation`（覆盖 `P1-1` / `P1-2` / `P1-3` / `P2-2` / `P2-3`）
- `test_p1_1_long_window_vwap_fallback_triggers_pump_breaker`
  - **构造**：近 7 日无成交，8–24 日共 10 笔均价 ¥10.00，实时 `ask1 = 50.00`。
  - **断言**：`val.metrics.vwap_30d == 10.0`、`val.metrics.vwap_7d == 10.0`、`val.halted_by_circuit_breaker is True`；全空历史时 `vwap_7d == ask1`。
- `test_p1_2_sparse_7d_bad_print_falls_back_to_30d_weighted_median`
  - **构造**：近 7 日仅 1 笔 1 件 ¥50.00 错价，8–30 日 20 笔共 200 件 ¥10.00。
  - **断言**：¥50.00 被剔除、全部 ¥10.00 保留，`vwap_30d == 10.0`；另测单点历史（1 笔 ¥12.00）正常保留不崩溃。
- `test_p1_3_decimate_scrubs_future_ts_and_bad_print_before_bucketing`
  - **构造**：30 天 ¥2.00 正常历史中混入 `now + 10d` 未来点（¥99.0）与 20 天前 1 笔 1 件 ¥250.00 错价点。
  - **断言**：`decimate_history_for_cache(hist, now=now)` 结果非空、无 `ts > now` 点、无价格 `> 10.0` 的洗白桶；`evaluate_item` 产出的 `val.metrics.history` 同样不含未来点与错价点。
- `test_p2_2_14d_full_res_roundtrip_consistency_and_utc8_alignment`
  - **构造**：720 小时含波动的完整 30 日历史。
  - **断言**：
    1. `rows = decimate_history_for_cache(hist, now=now)` 满足 `len(rows) <= 400` 且时间跨度 `>= 29d`。
    2. 14–30 天区段每个桶的 `(ts + 8h).hour` 整除其桶宽，无跨 UTC+8 午夜错归。
    3. 原始 `hist` 与 `rows` 分别送入 `evaluate_item` 后，`p85_14d`、`p90_14d`、`drawdown_14d_pct`、`vwap_7d`、`vwap_14d` 差值 `< 1e-9`。
- `test_p2_2_ui_daily_history_calendar_clip_and_true_7d_ma7`
  - **构造**：低频饰品在 `today - 40d`（¥5）、`today - 20d`（¥10）、`today - 10d`（¥14）、`today - 2d`（¥18）、`today`（¥20）各成交 1 次。
  - **断言**：`_build_ui_daily_history(hist, days=30, now=now)` 剔除 `today - 40d`；输出 4 条均含 `date` 与 `ma7` 字段；`today` 行的 `ma7` 等于 `(18 + 20) / 2 = 19.0`（仅统计近 7 自然日，未混入 `today - 10d` 的 ¥14）。
- `test_p2_3_non_finite_prices_guarded_without_overflow`
  - **构造**：对 `SteamFeeCalculator.buyer_yuan_to_seller` 依次传入 `float("inf")`、`float("-inf")`、`float("nan")`、`0.0`、`-1.5`；对 `evaluate_item` 传入含 `inf`/`nan` 的 `tiers`、`bid1`、`history`、`ext_cash`、`unit_buy_cost_cny`。
  - **断言**：`buyer_yuan_to_seller` 一律抛出 `ValueError`（非 `OverflowError`）；`evaluate_item` 安全降级无未捕获异常。

### 2. `TestWave3MultiGameBreakerAndBuff`（覆盖 `P1-9` / `P1-10` / `P1-11` / `P1-15` / `P2-1` / `P2-5`）
- `test_p1_9_route_switch_preserves_single_channel_429_cooldown`
  - **构造**：仅触发 JSON 通道 `_trip_listings_breaker()`（SSR 保持打开，此时 `listings_breaker_remaining_sec() == 0`），调用 `backend.save_config_dict({"steam_direct": True})` 切线。
  - **断言**：`backend.client.has_active_listings_breaker() is True`，`_listings_breaker_until` 保持未清零；待冷却过期后再切线才清空状态。
- `test_p1_10_ctx16_merge_clears_stale_asset_ids_and_filters_disabled_apps`
  - **构造**：`snapshot_cache` 存有 CS2 物品（同时含 `asset_ids=["old_sold"]` 与 `cooldown_asset_ids=["cd1"]`）及 Dota 2 冷却物品（`app_id=570`）；`config.enabled_app_ids = [730]`，`730/2` 未返回该 CS2 物品，`730/16` 失败。
  - **断言**：合并后 CS2 冷却物品 `asset_ids == []`、`cooldown_asset_ids == ["cd1"]`，且 Dota 2 物品未混入结果。
- `test_p1_11_dota2_only_primary_strict_secondary_preserve_and_seen_key`
  - **构造与断言**：
    1. `enabled_app_ids = [570]` 且 `570/2` 抛 429 $\Rightarrow$ `fetch_inventory_groups` 直接抛出异常（不误报空库存）。
    2. `enabled_app_ids = [730, 570]` 且 `730/2` 成功、`570/2` 超时 $\Rightarrow$ `client.last_failed_app_ids` 包含 `570`，`fetch_real_inventory` 从缓存保留 Dota 2 物品并输出告警。
    3. `730/2` 与 `570/2` 返回相同 `assetid="1001"` $\Rightarrow$ 两者均保留无覆盖。
    4. `enabled_app_ids = [570]` 时 `test_all_connections` 请求 URL 包含 `/570/2?`。
- `test_p1_15_chinese_clipboard_paste_matches_and_deduplicates`
  - **构造**：对 `PurchaseLedger` 连续两次调用 `parse_pasted_orders_text("千瓦武器箱 ¥3.85 × 20 购买成功\n千瓦武器箱 ¥3.85 × 20 购买成功")`。
  - **断言**：首次 `added == 2`、第二次 `added == 0`；落盘记录 `market_hash_name == ""`；调用 `compute_weighted_unit_cost("Kilowatt Case", "千瓦武器箱", 20)` 命中返回 `(3.85, ...)`；另测旧版已将中文写入 `market_hash_name` 的 `clipboard_paste` 记录仍可命中。
- `test_p2_1_fx_rate_tight_bounds_median_price_and_multisample_lock`
  - **构造**：
    1. `fetch_price_overview` 返回换算汇率 `5.8` 或 `8.5` $\Rightarrow$ 拒绝返回 `0.0`。
    2. 传入多点 USD 历史（末笔毛刺拉高 +30%，24h 均价平稳）并验证 `prefer_median=True` 被传递。
    3. 连续 3 个饰品测得样本 `[7.60, 7.10, 7.20]` $\Rightarrow$ 锁定 `_usd_to_cny_rate == 7.2`，第 4 次调用不再请求 `fetch_price_overview`。
- `test_p2_5_preserves_inner_priceoverview_429_and_tightens_keywords`
  - **构造**：订单簿已熔断且 `fetch_price_overview` 抛 `RuntimeError("HTTP 429")` $\Rightarrow$ `price_warnings` 与返回消息包含 `429`；另测 `InventorySyncCoordinator._is_rate_limit_message` 对 `"crate error"` / `"separate issue"` / `"Errno 4290"` 返回 `False`，对 `"HTTP 429"` / `"Too Many Requests"` / `"rate-limited"` / `"限流"` 返回 `True`。

### 3. `TestWave3CdpStartMenuAndPackaging`（覆盖 `P2-8` / `P2-9`）
- `test_p2_8_cdp_socket_close_and_page_target_priority`
  - **断言**：① `CdpWebSocket` 握手收到 `HTTP/1.1 403 Forbidden` 时底层 `sock.close()` 被调用且抛出 `RuntimeError`；② `list_cdp_targets` 返回 `[service_worker, page]` 时优先连接 `page` 的 `webSocketDebuggerUrl`。
- `test_p2_8_start_menu_system32_priority_and_unpin_verify_failure`
  - **断言**：① `System32\WindowsPowerShell\v1.0\powershell.exe` 存在时 `_powershell_exe()` 优先返回该绝对路径而不调用 `shutil.which` 覆盖；② `unpin_launch_icon` 在 `get_pin_status()` 返回 `ok=False` 或 `pinned=True` 时均返回 `ok=False`。
- `test_p2_9_windowed_self_test_log_shutdown_cleanup_and_build_check`
  - **断言**：① `mock.patch.object(sys, "__stdout__", None)` 且 `sys.stdout = io.StringIO()` 时 `_self_test_stream()` 打开 `self_test.log` 并返回 `should_close=True`；② `launch_apple_webview_window` 退出时 `server.shutdown()`、`server.server_close()`、`AppleDesktopBackend.join_background_workers()` 均精确调用 1 次；③ `build_exe.py --check` 不调用 `taskkill`，且 `build_exe.py` 源码不含个人硬编码路径。

---

## 五、Wave 3 验收门禁顺序

1. 同步更新 `tests/test_v26_history_cache_fix.py:333`（`< 300` $\to$ `<= 400`）并新增 `tests/test_v30_wave3_pricing_and_runtime.py`。
2. 最小回归集：`python -m unittest tests.test_v30_wave3_pricing_and_runtime tests.test_v29_pricing_calibration tests.test_v26_history_cache_fix tests.test_v24_dota2_support tests.test_v25_startup_and_429_optimization tests.test_v28_start_menu_pin tests.test_app_launch tests.test_module_architecture -v`。
3. 全量回归：`python -m unittest discover -s tests -v`（要求 0 fail / 0 error）。
4. 无头自检与打包环境检测：`python steam_autolister_gui.py --headless-self-test` && `python build_exe.py --check`。
