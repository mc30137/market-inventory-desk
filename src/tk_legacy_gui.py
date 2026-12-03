#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Classic Dark-Theme Tkinter Fallback GUI (src/tk_legacy_gui.py)
==============================================================
Used when `--ui tk` is passed or when WebView2/Edge is unavailable.
"""

from __future__ import annotations

import queue
import threading
import urllib.parse
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import tkinter as tk
    from tkinter import messagebox, ttk
    TK_AVAILABLE = True
except Exception:
    TK_AVAILABLE = False

from src.models import THEME, AppConfig, InventoryGroup, ItemValuation, OrderTier, PyramidBatch, SteamFeeCalculator
from src.pricing import SmartPricingEngine
from src.steam_client import SteamClient
from src.storage import PersistenceManager

class SteamAutoListerApp:
    def __init__(self, root: tk.Tk, config: AppConfig):
        self.root = root
        self.config = config
        self.client = SteamClient(config)
        self.engine = SmartPricingEngine(config)
        self.valuations: List[ItemValuation] = []
        self.selected_idx: int = 0
        self.is_selling: bool = False
        self.stop_requested: bool = False
        self.ui_queue: queue.Queue = queue.Queue()

        self.root.title("Steam 倒余额智能定价与批量上架助手 v1.0")
        self.root.geometry("1380x860")
        self.root.minsize(1180, 740)
        self.root.configure(bg=THEME["bg_root"])

        self._setup_styles()
        self._build_layout()

        # 真实库存由「拉取我的真实库存」按钮加载；不再注入演示数据。
        self.valuations = []
        self._refresh_all_views()
        self.root.after(100, self._poll_ui_queue)

    def _setup_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass

        style.configure(
            "Treeview",
            background=THEME["bg_panel"],
            foreground=THEME["text_primary"],
            fieldbackground=THEME["bg_panel"],
            rowheight=32,
            borderwidth=0,
            font=("Microsoft YaHei UI", 10),
        )
        style.configure(
            "Treeview.Heading",
            background=THEME["bg_card"],
            foreground=THEME["text_secondary"],
            borderwidth=0,
            font=("Microsoft YaHei UI", 10, "bold"),
            padding=(6, 8),
        )
        style.map(
            "Treeview",
            background=[("selected", "#1D4ED8")],
            foreground=[("selected", "#FFFFFF")],
        )
        style.configure(
            "TProgressbar",
            troughcolor=THEME["bg_input"],
            background=THEME["accent"],
            borderwidth=0,
            thickness=10,
        )

    def _build_layout(self) -> None:
        # 1. Top Header & Action Bar
        header = tk.Frame(self.root, bg=THEME["bg_panel"], height=62, padx=18, pady=10)
        header.pack(fill=tk.X, side=tk.TOP)

        title_box = tk.Frame(header, bg=THEME["bg_panel"])
        title_box.pack(side=tk.LEFT)
        tk.Label(
            title_box,
            text="STEAM 倒余额智能定价与批量上架台",
            bg=THEME["bg_panel"],
            fg=THEME["text_primary"],
            font=("Microsoft YaHei UI", 14, "bold"),
        ).pack(anchor="w")
        self.lbl_subtitle = tk.Label(
            title_box,
            text="当前数据源：尚未加载真实库存（点击右上角「拉取我的真实库存」）",
            bg=THEME["bg_panel"],
            fg=THEME["text_secondary"],
            font=("Microsoft YaHei UI", 9),
        )
        self.lbl_subtitle.pack(anchor="w")

        ctrl_box = tk.Frame(header, bg=THEME["bg_panel"])
        ctrl_box.pack(side=tk.RIGHT)

        # Strategy radio toggle
        tk.Label(
            ctrl_box,
            text="定价策略:",
            bg=THEME["bg_panel"],
            fg=THEME["text_secondary"],
            font=("Microsoft YaHei UI", 10),
        ).pack(side=tk.LEFT, padx=(0, 6))

        self.var_strategy = tk.StringVar(value=self.config.strategy.upper())
        for code, text in [
            ("T1", "T+1 (24h内卖出最大化)"),
            ("T14", "T+14 (1~2周卖出最大化)"),
        ]:
            rb = tk.Radiobutton(
                ctrl_box,
                text=text,
                variable=self.var_strategy,
                value=code,
                command=self._on_strategy_change,
                bg=THEME["bg_card"],
                fg=THEME["text_primary"],
                selectcolor=THEME["accent_dark"],
                activebackground=THEME["bg_card_hover"],
                activeforeground=THEME["text_primary"],
                indicatoron=False,
                font=("Microsoft YaHei UI", 9, "bold"),
                padx=10,
                pady=5,
                bd=0,
            )
            rb.pack(side=tk.LEFT, padx=3)

        self.var_pyramid = tk.BooleanVar(value=self.config.enable_pyramid)
        cb_pyr = tk.Checkbutton(
            ctrl_box,
            text="金字塔阶梯分批挂单",
            variable=self.var_pyramid,
            command=self._on_strategy_change,
            bg=THEME["bg_panel"],
            fg=THEME["accent"],
            selectcolor=THEME["bg_input"],
            activebackground=THEME["bg_panel"],
            activeforeground=THEME["accent"],
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        cb_pyr.pack(side=tk.LEFT, padx=(10, 12))

        self._make_button(
            ctrl_box, "⚙ 账号与接口设置", self._open_settings_dialog, THEME["bg_card"]
        ).pack(side=tk.LEFT, padx=4)
        self._make_button(
            ctrl_box, "🔄 拉取我的真实库存", self._start_fetch_real_inventory, THEME["accent_dark"]
        ).pack(side=tk.LEFT, padx=4)

        # 2. Top 4 Summary KPI Cards
        kpi_row = tk.Frame(self.root, bg=THEME["bg_root"], padx=18, pady=10)
        kpi_row.pack(fill=tk.X, side=tk.TOP)
        for i in range(4):
            kpi_row.columnconfigure(i, weight=1)

        self.kpi_net_balance = self._create_kpi_card(
            kpi_row, 0, "预计到手总净余额 (已排除自用 & 扣15%税)", "¥0.00", "无脑卖一基准: ¥0.00", THEME["accent"]
        )
        self.kpi_discount_ratio = self._create_kpi_card(
            kpi_row, 1, "综合倒余额折数 (越低越划算)", "0.00 折", "待售总购入成本: ¥0.00", THEME["green"]
        )
        self.kpi_algo_alpha = self._create_kpi_card(
            kpi_row, 2, "智能定价较无脑卖一多赚余额", "+¥0.00", "平均溢价率: +0.0%", THEME["green"]
        )
        self.kpi_inventory_counts = self._create_kpi_card(
            kpi_row, 3, "待上架件数 / 已排除自用 / 防卖飞锁仓", "0 / 0 / 0", "点击列表可一键切换自用保留", THEME["amber"]
        )

        # 3. Main Split Workspace (Left: Inventory & Self-Use Table; Right: Trend Chart & Pyramid Inspector)
        main_body = tk.Frame(self.root, bg=THEME["bg_root"], padx=18, pady=4)
        main_body.pack(fill=tk.BOTH, expand=True)
        main_body.columnconfigure(0, weight=58)
        main_body.columnconfigure(1, weight=42)
        main_body.rowconfigure(0, weight=1)

        # Left Panel: Inventory Table + Self-Use Filter Controls
        left_panel = tk.Frame(
            main_body, bg=THEME["bg_panel"], highlightbackground=THEME["border"], highlightthickness=1
        )
        left_panel.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        left_toolbar = tk.Frame(left_panel, bg=THEME["bg_panel"], padx=12, pady=8)
        left_toolbar.pack(fill=tk.X)

        tk.Label(
            left_toolbar,
            text="📦 库存饰品清单与自用排除管理",
            bg=THEME["bg_panel"],
            fg=THEME["text_primary"],
            font=("Microsoft YaHei UI", 11, "bold"),
        ).pack(side=tk.LEFT)

        self._make_button(
            left_toolbar,
            "🔒 切换选中项 [自用保留 / 参与出售]",
            self._toggle_selected_self_use,
            THEME["accent_dark"],
            font_size=9,
        ).pack(side=tk.RIGHT, padx=3)
        self._make_button(
            left_toolbar,
            "🛡 仅卖箱子贴纸 (一键排除武器皮肤)",
            self._exclude_all_non_commodities,
            THEME["bg_card"],
            font_size=9,
        ).pack(side=tk.RIGHT, padx=3)
        self._make_button(
            left_toolbar,
            "✏ 修改购入成本/指定价",
            self._edit_selected_cost_or_price,
            THEME["bg_card"],
            font_size=9,
        ).pack(side=tk.RIGHT, padx=3)

        # Treeview Table
        cols = (
            "status",
            "name",
            "qty",
            "regime",
            "cost",
            "ask1",
            "target_buyer",
            "net_unit",
            "ratio",
            "net_total",
        )
        tree_frame = tk.Frame(left_panel, bg=THEME["bg_panel"], padx=8, pady=4)
        tree_frame.pack(fill=tk.BOTH, expand=True)

        self.tree = ttk.Treeview(
            tree_frame, columns=cols, show="headings", selectmode="browse"
        )
        headings = [
            ("status", "出售状态", 105, "center"),
            ("name", "饰品名称", 210, "w"),
            ("qty", "数量", 52, "center"),
            ("regime", "行情诊断", 95, "center"),
            ("cost", "购入成本", 76, "e"),
            ("ask1", "当前卖一", 76, "e"),
            ("target_buyer", "建议挂单价", 86, "e"),
            ("net_unit", "税后单件", 78, "e"),
            ("ratio", "倒余额折数", 86, "center"),
            ("net_total", "预计总余额", 92, "e"),
        ]
        for col_id, title, width, anchor in headings:
            self.tree.heading(col_id, text=title)
            self.tree.column(col_id, width=width, anchor=anchor)

        self.tree.tag_configure("active_good", foreground="#34D399")
        self.tree.tag_configure("active_normal", foreground="#F8FAFC")
        self.tree.tag_configure("excluded", foreground="#64748B")
        self.tree.tag_configure("pump_alert", foreground="#F87171")

        vsb = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree.bind("<Double-1>", lambda e: self._toggle_selected_self_use())
        self.tree.bind("<space>", lambda e: self._toggle_selected_self_use())

        # Right Panel: 30-Day Interactive Trend Chart + Pyramid Breakdown
        right_panel = tk.Frame(
            main_body, bg=THEME["bg_panel"], highlightbackground=THEME["border"], highlightthickness=1
        )
        right_panel.grid(row=0, column=1, sticky="nsew")

        chart_hdr = tk.Frame(right_panel, bg=THEME["bg_panel"], padx=12, pady=8)
        chart_hdr.pack(fill=tk.X)
        self.lbl_chart_title = tk.Label(
            chart_hdr,
            text="📈 近期30天量价走势图与挂单档位线",
            bg=THEME["bg_panel"],
            fg=THEME["text_primary"],
            font=("Microsoft YaHei UI", 11, "bold"),
        )
        self.lbl_chart_title.pack(side=tk.LEFT)
        self.lbl_chart_hover = tk.Label(
            chart_hdr,
            text="鼠标移入图表查看对应时刻价格与折数",
            bg=THEME["bg_panel"],
            fg=THEME["accent"],
            font=("Microsoft YaHei UI", 9),
        )
        self.lbl_chart_hover.pack(side=tk.RIGHT)

        self.chart_canvas = tk.Canvas(
            right_panel,
            bg=THEME["bg_card"],
            height=290,
            highlightthickness=0,
        )
        self.chart_canvas.pack(fill=tk.X, padx=12, pady=(0, 8))
        self.chart_canvas.bind("<Configure>", lambda e: self._draw_trend_chart())
        self.chart_canvas.bind("<Motion>", self._on_chart_hover)
        self.chart_canvas.bind("<Leave>", lambda e: self._draw_trend_chart())

        # Detail & Pyramid Inspector Card
        detail_box = tk.Frame(right_panel, bg=THEME["bg_panel"], padx=12, pady=4)
        detail_box.pack(fill=tk.BOTH, expand=True)

        self.lbl_strategy_reason = tk.Label(
            detail_box,
            text="",
            bg=THEME["bg_card"],
            fg=THEME["text_primary"],
            font=("Microsoft YaHei UI", 9),
            justify=tk.LEFT,
            anchor="w",
            padx=10,
            pady=8,
            wraplength=510,
        )
        self.lbl_strategy_reason.pack(fill=tk.X, pady=(0, 6))

        tk.Label(
            detail_box,
            text="🪜 金字塔阶梯分批上架明细 & 盘口前5档卖单墙",
            bg=THEME["bg_panel"],
            fg=THEME["text_secondary"],
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(anchor="w", pady=(0, 4))

        self.txt_pyramid = tk.Text(
            detail_box,
            bg=THEME["bg_input"],
            fg=THEME["text_primary"],
            font=("Consolas", 9),
            height=10,
            bd=0,
            padx=10,
            pady=8,
            state=tk.DISABLED,
        )
        self.txt_pyramid.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        # 4. Bottom Execution Bar & Anti-429 Progress Console
        footer = tk.Frame(self.root, bg=THEME["bg_panel"], padx=18, pady=10)
        footer.pack(fill=tk.X, side=tk.BOTTOM)

        self.progress_var = tk.DoubleVar(value=0.0)
        self.progressbar = ttk.Progressbar(
            footer, variable=self.progress_var, maximum=100.0, mode="determinate"
        )
        self.progressbar.pack(fill=tk.X, pady=(0, 8))

        bot_row = tk.Frame(footer, bg=THEME["bg_panel"])
        bot_row.pack(fill=tk.X)

        self.lbl_status = tk.Label(
            bot_row,
            text="就绪 | 双击任意饰品可切换【🔒自用保留】与【✅参与出售】，自用饰品不会计入预计总余额，也不会被上架。",
            bg=THEME["bg_panel"],
            fg=THEME["text_secondary"],
            font=("Microsoft YaHei UI", 9),
        )
        self.lbl_status.pack(side=tk.LEFT)

        self.btn_stop = self._make_button(
            bot_row, "⏹ 停止队列", self._request_stop_selling, THEME["red_bg"]
        )
        self.btn_stop.pack(side=tk.RIGHT, padx=(6, 0))
        self.btn_stop.configure(state=tk.DISABLED)

        self.btn_execute = self._make_button(
            bot_row,
            "🚀 按当前策略一键批量上架 (防429安全队列)",
            self._start_batch_selling,
            THEME["green"],
            fg="#062E22",
            font_size=10,
        )
        self.btn_execute.pack(side=tk.RIGHT)

    def _make_button(
        self,
        parent: tk.Widget,
        text: str,
        cmd: Callable[[], None],
        bg_color: str,
        fg: str = "#F8FAFC",
        font_size: int = 9,
    ) -> tk.Button:
        return tk.Button(
            parent,
            text=text,
            command=cmd,
            bg=bg_color,
            fg=fg,
            activebackground=THEME["bg_card_hover"],
            activeforeground="#FFFFFF",
            font=("Microsoft YaHei UI", font_size, "bold"),
            bd=0,
            padx=12,
            pady=6,
            cursor="hand2",
        )

    def _create_kpi_card(
        self,
        parent: tk.Widget,
        col: int,
        title: str,
        main_val: str,
        sub_val: str,
        accent_color: str,
    ) -> Tuple[tk.Label, tk.Label]:
        card = tk.Frame(
            parent,
            bg=THEME["bg_card"],
            padx=14,
            pady=10,
            highlightbackground=THEME["border"],
            highlightthickness=1,
        )
        card.grid(row=0, column=col, sticky="nsew", padx=5)
        tk.Label(
            card,
            text=title,
            bg=THEME["bg_card"],
            fg=THEME["text_secondary"],
            font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w")
        lbl_main = tk.Label(
            card,
            text=main_val,
            bg=THEME["bg_card"],
            fg=accent_color,
            font=("Microsoft YaHei UI", 18, "bold"),
        )
        lbl_main.pack(anchor="w", pady=(2, 2))
        lbl_sub = tk.Label(
            card,
            text=sub_val,
            bg=THEME["bg_card"],
            fg=THEME["text_muted"],
            font=("Microsoft YaHei UI", 9),
        )
        lbl_sub.pack(anchor="w")
        return lbl_main, lbl_sub

    # -----------------------------------------------------------------------
    # View Refresh & Interactive Table / Chart Logic
    # -----------------------------------------------------------------------
    def _on_strategy_change(self) -> None:
        self.config.strategy = self.var_strategy.get()
        self.config.enable_pyramid = bool(self.var_pyramid.get())
        self._refresh_all_views()

    def _refresh_all_views(self) -> None:
        strat = self.config.strategy
        pyr = self.config.enable_pyramid

        # Clear & repopulate Treeview
        for item in self.tree.get_children():
            self.tree.delete(item)

        total_active_items = 0
        total_excluded_items = 0
        total_halted_items = 0
        total_net_balance = 0.0
        total_naive_balance = 0.0
        total_buy_cost = 0.0

        for idx, val in enumerate(self.valuations):
            g = val.group
            m = val.metrics
            _, naive_net_unit, _ = SteamFeeCalculator.buyer_yuan_to_seller(m.ask1_cny)
            unit_buyer = val.get_unit_buyer_price(strat)
            unit_net = val.get_unit_seller_net(strat, pyr)
            item_total_net = unit_net * g.quantity
            ratio_10 = val.get_discount_ratio_10(strat, pyr)

            if g.excluded_self_use:
                status_txt = "🔒 自用保留"
                tag = "excluded"
                total_excluded_items += g.quantity
            elif val.halted_by_circuit_breaker:
                status_txt = "🚨 防卖飞锁仓"
                tag = "pump_alert"
                total_halted_items += g.quantity
            else:
                status_txt = "✅ 参与出售"
                tag = "active_good" if (0 < ratio_10 <= 7.8) else "active_normal"
                active_q = sum(len(b.asset_ids) for b in val.get_active_batches(strat, pyr))
                total_active_items += active_q
                total_net_balance += val.get_total_seller_net(strat, pyr)
                total_naive_balance += naive_net_unit * active_q
                total_buy_cost += g.unit_buy_cost_cny * active_q

            ratio_str = f"{ratio_10:.2f} 折" if ratio_10 > 0 else "--"
            self.tree.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(
                    status_txt,
                    g.market_name_cn,
                    f"{g.quantity} 件",
                    m.regime_cn,
                    f"¥{g.unit_buy_cost_cny:.2f}",
                    f"¥{m.ask1_cny:.2f}",
                    f"¥{unit_buyer:.2f}",
                    f"¥{unit_net:.2f}",
                    ratio_str,
                    f"¥{item_total_net:.2f}" if not g.excluded_self_use else "(已排除)",
                ),
                tags=(tag,),
            )

        # Update Top 4 KPI Cards
        self.kpi_net_balance[0].configure(text=f"¥{total_net_balance:,.2f}")
        self.kpi_net_balance[1].configure(
            text=f"若按卖一最低价挂单: ¥{total_naive_balance:,.2f}"
        )

        if total_net_balance > 0 and total_buy_cost > 0:
            overall_ratio = (total_buy_cost / total_net_balance) * 10.0
            r_color = (
                THEME["green"]
                if overall_ratio <= 7.8
                else (THEME["accent"] if overall_ratio <= 8.4 else THEME["amber"])
            )
            self.kpi_discount_ratio[0].configure(
                text=f"{overall_ratio:.2f} 折", fg=r_color
            )
            self.kpi_discount_ratio[1].configure(
                text=f"待售总成本: ¥{total_buy_cost:,.2f} (100元换{1000/overall_ratio:.0f}余额)"
            )
        else:
            self.kpi_discount_ratio[0].configure(text="-- 折", fg=THEME["text_secondary"])
            self.kpi_discount_ratio[1].configure(text="双击饰品可填入购入成本")

        diff_bal = total_net_balance - total_naive_balance
        diff_pct = (
            (diff_bal / total_naive_balance) * 100.0
            if total_naive_balance > 0
            else 0.0
        )
        self.kpi_algo_alpha[0].configure(text=f"{diff_bal:+,.2f} 元")
        self.kpi_algo_alpha[1].configure(
            text=f"策略({strat})平均溢价增益: {diff_pct:+.2f}%"
        )

        self.kpi_inventory_counts[0].configure(
            text=f"{total_active_items} / {total_excluded_items} / {total_halted_items} 件"
        )

        # Restore selection
        if self.valuations:
            self.selected_idx = max(0, min(self.selected_idx, len(self.valuations) - 1))
            self.tree.selection_set(str(self.selected_idx))
            self._update_right_inspector()

    def _on_tree_select(self, _event: Any = None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        self.selected_idx = int(sel[0])
        self._update_right_inspector()

    def _update_right_inspector(self) -> None:
        if not self.valuations or not (0 <= self.selected_idx < len(self.valuations)):
            return
        val = self.valuations[self.selected_idx]
        g = val.group
        m = val.metrics
        strat = self.config.strategy
        pyr = self.config.enable_pyramid

        self.lbl_chart_title.configure(
            text=f"📈 {g.market_name_cn[:22]} | 30天走势与挂单档位线"
        )
        self._draw_trend_chart()

        reason_line = (
            f"【行情诊断】{m.regime_cn} | 7日均价 ¥{m.vwap_7d:.2f} | 14日P85波峰 ¥{m.p85_14d:.2f} | "
            f"7日趋势斜率 {m.slope_7d_pct_per_day*100:+.2f}%/日 (R²={m.r_squared_7d:.2f})\n"
            f"【T+1  逻辑】买家价 ¥{val.t1_buyer_cny:.2f} (实收 ¥{val.t1_seller_cny:.2f}) → {val.t1_reason}\n"
            f"【T+14 逻辑】买家价 ¥{val.t14_buyer_cny:.2f} (实收 ¥{val.t14_seller_cny:.2f}) → {val.t14_reason}"
        )
        if val.halted_by_circuit_breaker:
            reason_line += f"\n🚨【防卖飞锁仓拦截】{val.halt_reason}"
        self.lbl_strategy_reason.configure(
            text=reason_line,
            fg=THEME["red"] if val.halted_by_circuit_breaker else THEME["text_primary"],
        )

        # Populate pyramid text breakdown
        lines: List[str] = []
        if g.excluded_self_use:
            lines.append("🔒 当前饰品已标记为【自用保留】，不会参与自动上架，也不会计入预计总余额。")
            lines.append("   （如需出售，请双击列表中的该行或点击上方【切换自用保留】按钮）\n")
        elif val.halted_by_circuit_breaker:
            lines.append(f"🚨 {val.halt_reason}")
            lines.append("   程序已自动拦截常规上架以防被扫货机器人秒光！若仍要强行上架请手动指定挂单价。\n")

        batches = val.get_active_batches(strat, pyr)
        lines.append(f"▶ 当前启用策略 [{strat}] 拆单计划 (购入单价成本: ¥{g.unit_buy_cost_cny:.2f}):")
        for b in batches:
            b_ratio = (
                (g.unit_buy_cost_cny / b.seller_receives_cny) * 10.0
                if b.seller_receives_cny > 0 and g.unit_buy_cost_cny > 0
                else 0.0
            )
            r_tag = f"折合 {b_ratio:.2f} 折" if b_ratio > 0 else ""
            lines.append(
                f"  • 第{b.tier_index}档 [{b.tier_note:<16}]: {len(b.asset_ids):>2} 件 × "
                f"买家付 ¥{b.buyer_pays_cny:<6.2f} → 税后实收 ¥{b.seller_receives_cny:<6.2f} ({r_tag})"
            )

        lines.append("\n▶ 当前 Steam 市场前 5 档卖单墙深度 (itemordershistogram):")
        for idx, t in enumerate(m.tiers[:5], start=1):
            lines.append(
                f"  档位 {idx}: 售价 ¥{t.price_cny:<6.2f} | 当档挂单 {t.tier_volume:>4} 件 | 累计排队 {t.cumulative_volume:>4} 件"
            )

        self.txt_pyramid.configure(state=tk.NORMAL)
        self.txt_pyramid.delete("1.0", tk.END)
        self.txt_pyramid.insert(tk.END, "\n".join(lines))
        self.txt_pyramid.configure(state=tk.DISABLED)

    # -----------------------------------------------------------------------
    # Custom Anti-Aliased 30-Day Price & Volume Trend Chart on tk.Canvas
    # -----------------------------------------------------------------------
    def _draw_trend_chart(self, hover_x: Optional[int] = None) -> None:
        c = self.chart_canvas
        c.delete("all")
        w = max(360, c.winfo_width())
        h = max(240, c.winfo_height())

        if not self.valuations or not (0 <= self.selected_idx < len(self.valuations)):
            return
        val = self.valuations[self.selected_idx]
        pts = val.metrics.history
        if not pts:
            c.create_text(
                w // 2, h // 2, text="暂无历史价格序列数据", fill=THEME["text_muted"]
            )
            return

        pad_l, pad_r, pad_t, pad_b = 54, 64, 24, 58
        plot_w = w - pad_l - pad_r
        plot_h = h - pad_t - pad_b - 36  # Top section for price, bottom 36px for volume

        prices = [p.price_cny for p in pts]
        all_ref_prices = prices + [
            val.metrics.ask1_cny,
            val.t1_buyer_cny,
            val.t14_buyer_cny,
        ]
        p_min = min(all_ref_prices) * 0.97
        p_max = max(all_ref_prices) * 1.03
        if p_max <= p_min:
            p_max = p_min + 1.0

        vols = [max(1, p.volume) for p in pts]
        v_max = max(vols)

        def x_of(i: int) -> float:
            if len(pts) <= 1:
                return float(pad_l)
            return pad_l + (i / (len(pts) - 1)) * plot_w

        def y_of(price: float) -> float:
            return pad_t + (1.0 - (price - p_min) / (p_max - p_min)) * plot_h

        # Draw horizontal price grid lines
        for step in range(5):
            frac = step / 4.0
            gy = pad_t + frac * plot_h
            gp = p_max - frac * (p_max - p_min)
            c.create_line(pad_l, gy, w - pad_r, gy, fill="#1E293B", width=1)
            c.create_text(
                pad_l - 6,
                gy,
                text=f"¥{gp:.2f}",
                anchor="e",
                fill=THEME["text_muted"],
                font=("Consolas", 8),
            )

        # Draw bottom volume bars
        vol_top = pad_t + plot_h + 10
        vol_bot = h - 22
        bar_step = max(2.0, plot_w / max(1, len(pts)))
        for i, p in enumerate(pts):
            vx = x_of(i)
            vh = (p.volume / v_max) * (vol_bot - vol_top)
            bar_color = (
                THEME["red"]
                if p.volume >= val.metrics.expected_3h_volume * 2.5
                else "#334155"
            )
            c.create_line(vx, vol_bot, vx, vol_bot - vh, fill=bar_color, width=max(1, int(bar_step * 0.65)))

        # Draw X-axis date labels
        for step in range(5):
            idx = int(round((step / 4.0) * (len(pts) - 1)))
            dx = x_of(idx)
            d_str = pts[idx].timestamp.strftime("%m-%d")
            c.create_text(
                dx,
                h - 10,
                text=d_str,
                fill=THEME["text_muted"],
                font=("Consolas", 8),
            )

        # Draw horizontal reference lines for Ask1, T+1, and T+14
        ref_lines = [
            (val.metrics.ask1_cny, "#94A3B8", "卖一"),
            (val.t1_buyer_cny, THEME["green"], "T+1"),
            (val.t14_buyer_cny, THEME["purple"], "T+14"),
        ]
        for ref_p, color, tag_lbl in ref_lines:
            ry = y_of(ref_p)
            if pad_t <= ry <= pad_t + plot_h:
                c.create_line(
                    pad_l, ry, w - pad_r, ry, fill=color, dash=(4, 3), width=1
                )
                c.create_text(
                    w - pad_r + 4,
                    ry,
                    text=f"{tag_lbl} ¥{ref_p:.2f}",
                    anchor="w",
                    fill=color,
                    font=("Microsoft YaHei UI", 8, "bold"),
                )

        # Draw 30-day price polyline
        coords: List[float] = []
        for i, p in enumerate(pts):
            coords.extend([x_of(i), y_of(p.price_cny)])
        if len(coords) >= 4:
            c.create_line(*coords, fill=THEME["accent"], width=2, smooth=True)

        # Draw interactive hover crosshair
        if hover_x is not None and pad_l <= hover_x <= w - pad_r:
            rel = (hover_x - pad_l) / max(1.0, plot_w)
            h_idx = max(0, min(len(pts) - 1, int(round(rel * (len(pts) - 1)))))
            hp = pts[h_idx]
            hx = x_of(h_idx)
            hy = y_of(hp.price_cny)
            c.create_line(hx, pad_t, hx, vol_bot, fill="#475569", dash=(2, 2))
            c.create_oval(
                hx - 4, hy - 4, hx + 4, hy + 4, fill=THEME["accent"], outline="#FFFFFF"
            )
            _, net_s, _ = SteamFeeCalculator.buyer_yuan_to_seller(hp.price_cny)
            cost = val.group.unit_buy_cost_cny
            r10 = (cost / net_s) * 10.0 if (net_s > 0 and cost > 0) else 0.0
            r_txt = f" | 折合 {r10:.2f} 折" if r10 > 0 else ""
            self.lbl_chart_hover.configure(
                text=f"{hp.timestamp.strftime('%m-%d %H:00')} | 成交价 ¥{hp.price_cny:.2f} (实收 ¥{net_s:.2f}{r_txt}) | 量 {hp.volume}"
            )

    def _on_chart_hover(self, event: Any) -> None:
        self._draw_trend_chart(hover_x=event.x)

    # -----------------------------------------------------------------------
    # Self-Use Exclusion & Manual Cost / Price Editing
    # -----------------------------------------------------------------------
    def _toggle_selected_self_use(self) -> None:
        if not self.valuations or not (0 <= self.selected_idx < len(self.valuations)):
            return
        v = self.valuations[self.selected_idx]
        v.group.excluded_self_use = not v.group.excluded_self_use
        PersistenceManager.save_user_item_prefs(
            self.valuations, self.config.exclusion_file
        )
        self._refresh_all_views()

    def _exclude_all_non_commodities(self) -> None:
        count = 0
        for v in self.valuations:
            if not v.group.is_commodity:
                v.group.excluded_self_use = True
                count += 1
        PersistenceManager.save_user_item_prefs(
            self.valuations, self.config.exclusion_file
        )
        self._refresh_all_views()
        self.lbl_status.configure(
            text=f"已自动将 {count} 款非箱子/贴纸的武器皮肤标记为【🔒自用保留】，仅保留同质商品参与倒余额计算。"
        )

    def _edit_selected_cost_or_price(self) -> None:
        if not self.valuations or not (0 <= self.selected_idx < len(self.valuations)):
            return
        v = self.valuations[self.selected_idx]

        dlg = tk.Toplevel(self.root)
        dlg.title(f"调整成本与挂单价 - {v.group.market_name_cn}")
        dlg.geometry("420x250")
        dlg.configure(bg=THEME["bg_panel"])
        dlg.transient(self.root)
        dlg.grab_set()

        tk.Label(
            dlg,
            text=f"饰品：{v.group.market_name_cn} ({v.group.quantity} 件)",
            bg=THEME["bg_panel"],
            fg=THEME["text_primary"],
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(anchor="w", padx=18, pady=(14, 8))

        f1 = tk.Frame(dlg, bg=THEME["bg_panel"], padx=18, pady=4)
        f1.pack(fill=tk.X)
        tk.Label(
            f1,
            text="单件购入现金成本 (¥):",
            bg=THEME["bg_panel"],
            fg=THEME["text_secondary"],
            width=20,
            anchor="w",
        ).pack(side=tk.LEFT)
        ent_cost = tk.Entry(
            f1, bg=THEME["bg_input"], fg=THEME["text_primary"], insertbackground="#FFFFFF"
        )
        ent_cost.insert(0, f"{v.group.unit_buy_cost_cny:.2f}")
        ent_cost.pack(side=tk.LEFT, fill=tk.X, expand=True)

        f2 = tk.Frame(dlg, bg=THEME["bg_panel"], padx=18, pady=4)
        f2.pack(fill=tk.X)
        tk.Label(
            f2,
            text="手动指定买家价 (留空走算法):",
            bg=THEME["bg_panel"],
            fg=THEME["text_secondary"],
            width=20,
            anchor="w",
        ).pack(side=tk.LEFT)
        ent_override = tk.Entry(
            f2, bg=THEME["bg_input"], fg=THEME["text_primary"], insertbackground="#FFFFFF"
        )
        if v.override_buyer_cny:
            ent_override.insert(0, f"{v.override_buyer_cny:.2f}")
        ent_override.pack(side=tk.LEFT, fill=tk.X, expand=True)

        def save_edit() -> None:
            try:
                c_val = float(ent_cost.get().strip() or 0.0)
                if c_val >= 0:
                    v.group.unit_buy_cost_cny = c_val
                ov_str = ent_override.get().strip()
                v.override_buyer_cny = float(ov_str) if ov_str else None
                if v.override_buyer_cny and v.override_buyer_cny > 0:
                    # Bypass pump halt if user explicitly set manual price
                    v.halted_by_circuit_breaker = False
                PersistenceManager.save_user_item_prefs(
                    self.valuations, self.config.exclusion_file
                )
                self._refresh_all_views()
                dlg.destroy()
            except ValueError:
                messagebox.showerror("格式错误", "请输入有效的数字金额", parent=dlg)

        btn_f = tk.Frame(dlg, bg=THEME["bg_panel"], padx=18, pady=18)
        btn_f.pack(fill=tk.X)
        self._make_button(btn_f, "保存修改", save_edit, THEME["accent_dark"]).pack(
            side=tk.RIGHT
        )

    def _open_settings_dialog(self) -> None:
        dlg = tk.Toplevel(self.root)
        dlg.title("账号 Cookie 与开放平台接口设置")
        dlg.geometry("560x430")
        dlg.configure(bg=THEME["bg_panel"])
        dlg.transient(self.root)
        dlg.grab_set()

        fields = [
            ("steam_id", "64位 SteamID (可由 Cookie 自动解析):", self.config.steam_id),
            ("session_id", "浏览器 Cookie [sessionid]:", self.config.session_id),
            (
                "steam_login_secure",
                "浏览器 Cookie [steamLoginSecure]:",
                self.config.steam_login_secure,
            ),
            ("proxy_url", "本地代理地址 (如 http://127.0.0.1:7890):", self.config.proxy_url),
            (
                "steamdt_api_key",
                "SteamDT 开放平台 API Key (可选, 零BUFF封号风险):",
                self.config.steamdt_api_key,
            ),
            (
                "csqaq_api_token",
                "CSQAQ 数据开放 API Token (可选, 零BUFF封号风险):",
                self.config.csqaq_api_token,
            ),
        ]
        entries: Dict[str, tk.Entry] = {}

        tk.Label(
            dlg,
            text="💡 安全说明：复用本机已登录浏览器的 Cookie，不走密码登录；第三方比价仅使用开放平台独立 Token，与你的个人 BUFF 账号完全物理隔离。",
            bg=THEME["bg_card"],
            fg=THEME["accent"],
            font=("Microsoft YaHei UI", 9),
            wraplength=510,
            justify=tk.LEFT,
            padx=10,
            pady=8,
        ).pack(fill=tk.X, padx=18, pady=(14, 10))

        for key, label_txt, val in fields:
            row = tk.Frame(dlg, bg=THEME["bg_panel"], padx=18, pady=4)
            row.pack(fill=tk.X)
            tk.Label(
                row,
                text=label_txt,
                bg=THEME["bg_panel"],
                fg=THEME["text_secondary"],
                width=34,
                anchor="w",
                font=("Microsoft YaHei UI", 9),
            ).pack(side=tk.LEFT)
            ent = tk.Entry(
                row,
                bg=THEME["bg_input"],
                fg=THEME["text_primary"],
                insertbackground="#FFFFFF",
            )
            ent.insert(0, str(val or ""))
            ent.pack(side=tk.LEFT, fill=tk.X, expand=True)
            entries[key] = ent

        def on_save() -> None:
            for k, ent in entries.items():
                setattr(self.config, k, ent.get().strip())
            if not self.config.steam_id and self.config.steam_login_secure:
                raw = urllib.parse.unquote(self.config.steam_login_secure)
                if "||" in raw:
                    cid = raw.split("||")[0].strip()
                    if cid.isdigit() and len(cid) == 17:
                        self.config.steam_id = cid
            PersistenceManager.save_config(
                self.config, include_secrets=self.config.remember_login
            )
            self.lbl_status.configure(text="配置已保存至本地 config.json。")
            dlg.destroy()

        btn_row = tk.Frame(dlg, bg=THEME["bg_panel"], padx=18, pady=16)
        btn_row.pack(fill=tk.X)
        self._make_button(btn_row, "💾 保存配置", on_save, THEME["accent_dark"]).pack(
            side=tk.RIGHT
        )

    # -----------------------------------------------------------------------
    # Background Workers (Real Inventory Fetch & Rate-Limited Batch Selling)
    # -----------------------------------------------------------------------
    def _start_fetch_real_inventory(self) -> None:
        if not self.config.steam_id and not self.config.steam_login_secure:
            self._open_settings_dialog()
            return
        if self.is_selling:
            return

        self.lbl_status.configure(text="正在后台拉取 Steam 库存并按品种合并查询 30 天量价走势...")
        self.progress_var.set(5.0)

        def worker() -> None:
            try:
                excl_set, saved_costs = PersistenceManager.load_user_item_prefs(
                    self.config.exclusion_file
                )
                groups = self.client.fetch_inventory_groups(excl_set, saved_costs)
                if not groups:
                    self.ui_queue.put(("error", "未在库存中找到可交易的饰品。"))
                    return

                vals: List[ItemValuation] = []
                total_g = len(groups)
                for idx, g in enumerate(groups, start=1):
                    pct = (idx / total_g) * 100.0
                    self.ui_queue.put(
                        (
                            "progress",
                            (
                                pct,
                                f"正在查价 [{idx}/{total_g}]: {g.market_name_cn} ({g.quantity} 件)...",
                            ),
                        )
                    )
                    try:
                        try:
                            tiers, bid1 = self.client.fetch_orderbook(g.market_hash_name)
                        except Exception:
                            ask1 = self.client.fetch_price_overview(g.market_hash_name)
                            tiers = [
                                OrderTier(
                                    price_cny=ask1,
                                    tier_volume=1,
                                    cumulative_volume=1,
                                )
                            ]
                            bid1 = 0.0
                        hist = self.client.fetch_history(g.market_hash_name)
                        ext = self.client.fetch_external_cash_price(g.market_hash_name)
                        v = self.engine.evaluate_item(g, tiers, bid1, hist, ext)
                        vals.append(v)
                    except Exception as ie:
                        self.ui_queue.put(
                            ("status", f"跳过 {g.market_name_cn}: {ie}")
                        )

                self.ui_queue.put(("loaded_valuations", vals))
            except Exception as e:
                self.ui_queue.put(("error", str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def _start_batch_selling(self) -> None:
        if self.is_selling:
            return
        strat = self.config.strategy
        pyr = self.config.enable_pyramid

        tasks: List[Tuple[InventoryGroup, PyramidBatch, str]] = []
        total_expected_net = 0.0
        for v in self.valuations:
            if v.group.excluded_self_use or v.halted_by_circuit_breaker:
                continue
            for b in v.get_active_batches(strat, pyr):
                for aid in b.asset_ids:
                    tasks.append((v.group, b, aid))
                    total_expected_net += b.seller_receives_cny

        if not tasks:
            messagebox.showinfo(
                "无待上架饰品",
                "当前没有勾选【参与出售】的饰品（或全部处于防卖飞锁仓状态）。",
                parent=self.root,
            )
            return

        if not self.config.session_id or not self.config.steam_login_secure:
            messagebox.showwarning(
                "当前未配置账号",
                f"已为你生成 {len(tasks)} 件饰品的 {strat} 阶梯上架队列（预计税后到手净余额 ¥{total_expected_net:.2f}）。\n\n"
                "若要真正向 Steam 发送上架请求，请先点击右上角【⚙ 账号与接口设置】填入浏览器 Cookie。",
                parent=self.root,
            )
            return

        confirm = messagebox.askyesno(
            "确认批量上架",
            f"即将按【{strat} 策略】推送上架 {len(tasks)} 件饰品（已自动跳过你标记为自用保留的饰品）：\n\n"
            f"• 预计税后到手总净余额：¥{total_expected_net:,.2f}\n"
            f"• 队列防 429 间隔：{self.config.delay_min_sec}~{self.config.delay_max_sec} 秒/件\n\n"
            "是否立即开始推送？",
            parent=self.root,
        )
        if not confirm:
            return

        self.is_selling = True
        self.stop_requested = False
        self.btn_execute.configure(state=tk.DISABLED)
        self.btn_stop.configure(state=tk.NORMAL)

        def sell_worker() -> None:
            ok_cnt = 0
            fail_cnt = 0
            tot = len(tasks)
            for idx, (grp, batch, aid) in enumerate(tasks, start=1):
                if self.stop_requested:
                    self.ui_queue.put(("status", f"已手动中止队列（已完成 {ok_cnt}/{tot} 件）"))
                    break
                ok, msg = self.client.sell_item(aid, batch.seller_receives_cents)
                if ok:
                    ok_cnt += 1
                else:
                    fail_cnt += 1
                pct = (idx / tot) * 100.0
                self.ui_queue.put(
                    (
                        "progress",
                        (
                            pct,
                            f"[{idx}/{tot}] {grp.market_name_cn} -> 买家价 ¥{batch.buyer_pays_cny:.2f} "
                            f"(实收 ¥{batch.seller_receives_cny:.2f}) [{'成功' if ok else '失败'}: {msg}]",
                        ),
                    )
                )
            self.ui_queue.put(("sell_done", (ok_cnt, fail_cnt)))

        threading.Thread(target=sell_worker, daemon=True).start()

    def _request_stop_selling(self) -> None:
        self.stop_requested = True

    def _poll_ui_queue(self) -> None:
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "progress":
                    pct, txt = payload
                    self.progress_var.set(pct)
                    self.lbl_status.configure(text=txt)
                elif kind == "status":
                    self.lbl_status.configure(text=str(payload))
                elif kind == "loaded_valuations":
                    self.valuations = payload
                    self.progress_var.set(100.0)
                    self.lbl_subtitle.configure(
                        text=f"当前数据源：真实 Steam 库存 (SteamID: {self.config.steam_id}) | 共 {len(self.valuations)} 个品种"
                    )
                    self._refresh_all_views()
                    self.lbl_status.configure(text="真实库存与 30 天量价数据加载完毕！")
                elif kind == "sell_done":
                    ok_cnt, fail_cnt = payload
                    self.is_selling = False
                    self.btn_execute.configure(state=tk.NORMAL)
                    self.btn_stop.configure(state=tk.DISABLED)
                    messagebox.showinfo(
                        "批量上架推送完成",
                        f"成功推送：{ok_cnt} 件 | 失败：{fail_cnt} 件\n\n"
                        "👉 请打开手机【官方 Steam App -> 确认页】，勾选顶部全选框，点击【一键确认】完成最终上架！",
                        parent=self.root,
                    )
                elif kind == "error":
                    self.is_selling = False
                    self.btn_execute.configure(state=tk.NORMAL)
                    self.btn_stop.configure(state=tk.DISABLED)
                    messagebox.showerror("操作异常", str(payload), parent=self.root)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_ui_queue)


# ---------------------------------------------------------------------------
# Headless Smoke Test & CLI Entrypoint
# ---------------------------------------------------------------------------
