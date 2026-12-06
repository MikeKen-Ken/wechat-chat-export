# -*- coding: utf-8 -*-
"""Persistent operational event log viewer dialog."""
from __future__ import annotations

import os
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import ui_theme

from event_log import (
    event_log_dir,
    export_events_report,
    format_event_category,
    format_event_detail_text,
    format_event_quantity,
    format_event_status,
    read_events,
    summarize_events,
)
from scheduler import schedule_log_path
from window_utils import place_child_window

_RANGE_CHOICES = [
    ("今天", 0),
    ("近 7 天", 7),
    ("近 30 天", 30),
    ("全部历史", None),
]

_CATEGORY_CHOICES = [
    ("全部类别", "all"),
    ("定时导出", "scheduled_export"),
    ("手动导出", "manual_export"),
    ("定时配置", "schedule_config"),
    ("语音识别", "asr_event"),
    ("缓存与合并", "cache_merge"),
    ("系统异常", "app_error"),
]

_STATUS_CHOICES = [
    ("全部状态", "all"),
    ("仅失败与警告", "errors"),
    ("仅成功与更新", "updated"),
]


class EventLogDialog(tk.Toplevel):
    """Centered modal viewer for append-only persistent operational history logs."""

    def __init__(self, parent, *, initial_category: str = "all", history_dir=None):
        super().__init__(parent)
        self.withdraw()
        self.title("运行历史日志（持久化记录）")
        self.minsize(800, 500)
        self.transient(parent)

        self._history_dir = history_dir
        self._events: list[dict] = []
        self._events_by_iid: dict[str, dict] = {}

        self._range_by_label = {label: val for label, val in _RANGE_CHOICES}
        self._cat_by_label = {label: val for label, val in _CATEGORY_CHOICES}
        self._label_by_cat = {val: label for label, val in _CATEGORY_CHOICES}
        self._status_by_label = {label: val for label, val in _STATUS_CHOICES}

        root = ttk.Frame(self, padding=14)
        root.pack(fill="both", expand=True)
        root.grid_columnconfigure(0, weight=1)
        root.grid_rowconfigure(2, weight=3)
        root.grid_rowconfigure(3, weight=2)

        # Top summary banner
        summary_box = ttk.LabelFrame(root, text="今日运行概况 & 历史统计", padding=10)
        summary_box.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        summary_box.grid_columnconfigure(0, weight=1)

        self.today_label = tk.Label(
            summary_box,
            text="正在读取历史日志…",
            anchor="w",
            justify="left",
            wraplength=880,
            font=("Microsoft YaHei UI", 10, "bold"),
            fg=ui_theme.color("heading"),
        )
        self.today_label.grid(row=0, column=0, sticky="ew")
        summary_box.bind(
            "<Configure>",
            lambda e: self.today_label.configure(wraplength=max(360, e.width - 28)),
            add="+",
        )

        self.range_stat_label = ttk.Label(summary_box, text="", foreground=ui_theme.color("secondary"))
        self.range_stat_label.grid(row=1, column=0, sticky="w", pady=(4, 0))

        # Filter bar
        flt = ttk.Frame(root)
        flt.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        flt.grid_columnconfigure(7, weight=1)

        ttk.Label(flt, text="时间：").grid(row=0, column=0, sticky="w")
        self.range_var = tk.StringVar(value="近 7 天")
        range_cb = ttk.Combobox(
            flt,
            textvariable=self.range_var,
            values=[lbl for lbl, _ in _RANGE_CHOICES],
            state="readonly",
            width=10,
        )
        range_cb.grid(row=0, column=1, padx=(2, 10))
        range_cb.bind("<<ComboboxSelected>>", lambda _e: self._reload())

        ttk.Label(flt, text="类别：").grid(row=0, column=2, sticky="w")
        init_cat_lbl = self._label_by_cat.get(initial_category, "全部类别")
        self.cat_var = tk.StringVar(value=init_cat_lbl)
        cat_cb = ttk.Combobox(
            flt,
            textvariable=self.cat_var,
            values=[lbl for lbl, _ in _CATEGORY_CHOICES],
            state="readonly",
            width=12,
        )
        cat_cb.grid(row=0, column=3, padx=(2, 10))
        cat_cb.bind("<<ComboboxSelected>>", lambda _e: self._reload())

        ttk.Label(flt, text="状态：").grid(row=0, column=4, sticky="w")
        self.status_var = tk.StringVar(value="全部状态")
        st_cb = ttk.Combobox(
            flt,
            textvariable=self.status_var,
            values=[lbl for lbl, _ in _STATUS_CHOICES],
            state="readonly",
            width=14,
        )
        st_cb.grid(row=0, column=5, padx=(2, 10))
        st_cb.bind("<<ComboboxSelected>>", lambda _e: self._reload())

        ttk.Label(flt, text="搜索：").grid(row=0, column=6, sticky="w")
        self.query_var = tk.StringVar()
        self.query_var.trace_add("write", lambda *_: self._reload())
        q_entry = ttk.Entry(flt, textvariable=self.query_var)
        q_entry.grid(row=0, column=7, sticky="ew", padx=(2, 8))

        ttk.Button(flt, text="重置", width=6, command=self._reset_filters).grid(row=0, column=8)

        # Table
        table_box = ttk.Frame(root)
        table_box.grid(row=2, column=0, sticky="nsew", pady=(0, 8))
        table_box.grid_columnconfigure(0, weight=1)
        table_box.grid_rowconfigure(0, weight=1)

        cols = ("ts", "category", "status", "quantity", "summary")
        self.tree = ttk.Treeview(table_box, columns=cols, show="headings", selectmode="browse")
        self.tree.heading("ts", text="时间")
        self.tree.heading("category", text="类别")
        self.tree.heading("status", text="状态")
        self.tree.heading("quantity", text="导出量 / 规模")
        self.tree.heading("summary", text="摘要")
        self.tree.column("ts", width=148, anchor="center", stretch=False)
        self.tree.column("category", width=88, anchor="center", stretch=False)
        self.tree.column("status", width=96, anchor="center", stretch=False)
        self.tree.column("quantity", width=130, anchor="center", stretch=False)
        self.tree.column("summary", width=450, anchor="w")

        self.tree.tag_configure("error", foreground=ui_theme.color("error_strong"), background=ui_theme.color("error_bg"))
        self.tree.tag_configure("warning", foreground=ui_theme.color("warn"), background=ui_theme.color("warn_bg"))
        self.tree.tag_configure("updated", foreground=ui_theme.color("ok"))
        self.tree.tag_configure("idle", foreground=ui_theme.color("muted"))
        self.tree.tag_configure("normal", foreground=ui_theme.color("strong"))

        ys = ttk.Scrollbar(table_box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ys.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self._on_select_row)

        # Detail pane
        detail_box = ttk.LabelFrame(root, text="事件详情（选中上方任意一条查看完整信息）", padding=8)
        detail_box.grid(row=3, column=0, sticky="nsew", pady=(0, 10))
        detail_box.grid_columnconfigure(0, weight=1)
        detail_box.grid_rowconfigure(0, weight=1)

        self.detail_text = tk.Text(
            detail_box,
            height=7,
            wrap="word",
            state="disabled",
            font=("Microsoft YaHei UI", 9),
        )
        ui_theme.style_text_widget(self.detail_text)
        d_scroll = ttk.Scrollbar(detail_box, orient="vertical", command=self.detail_text.yview)
        self.detail_text.configure(yscrollcommand=d_scroll.set)
        self.detail_text.grid(row=0, column=0, sticky="nsew")
        d_scroll.grid(row=0, column=1, sticky="ns")

        # Bottom toolbar (intentionally no delete/clear button)
        bottom = ttk.Frame(root)
        bottom.grid(row=4, column=0, sticky="ew")
        ttk.Button(bottom, text="刷新", command=self._reload).pack(side="left", padx=(0, 6))
        ttk.Button(bottom, text="复制选中详情", command=self._copy_selected).pack(side="left", padx=(0, 6))
        ttk.Button(bottom, text="导出当前日志…", command=self._export_filtered).pack(side="left", padx=(0, 6))
        ttk.Button(bottom, text="打开日志目录", command=self._open_history_dir).pack(side="left", padx=(0, 6))
        ttk.Button(bottom, text="打开定时原日志", command=self._open_raw_schedule_log).pack(side="left")

        ttk.Button(bottom, text="关闭", command=self.destroy).pack(side="right", padx=(8, 0))
        ttk.Label(
            bottom,
            text="按月持久化保存（重启或清缓存不会清空）",
            foreground=ui_theme.color("muted"),
        ).pack(side="right")

        self._reload()
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        place_child_window(
            self,
            parent,
            width=980,
            height=640,
            min_size=(800, 500),
            modal=True,
        )

    def _reset_filters(self):
        self.range_var.set("近 7 天")
        self.cat_var.set("全部类别")
        self.status_var.set("全部状态")
        self.query_var.set("")

    def _row_tag(self, ev: dict) -> str:
        st = str(ev.get("status") or "")
        lvl = str(ev.get("level") or "info")
        if lvl == "error" or st == "error":
            return "error"
        if lvl == "warning" or st in ("partial", "warning", "locked"):
            return "warning"
        if st in ("skipped_no_change", "no_new_messages", "skipped_wechat_not_running", "empty"):
            return "idle"
        m = ev.get("metrics") or {}
        if st == "ok" and (
            int(m.get("added_messages") or 0) > 0
            or int(m.get("total_messages") or 0) > 0
            or int(m.get("exported_chats") or 0) > 0
        ):
            return "updated"
        return "normal"

    def _reload(self):
        # Always compute today's alert summary on unfiltered recent events
        recent_all = read_events(history_dir=self._history_dir, days=2)
        summary = summarize_events(recent_all)
        self.today_label.configure(
            text=summary["headline"],
            fg=ui_theme.color("error") if summary["has_alert"] else ui_theme.color("ok"),
        )

        days = self._range_by_label.get(self.range_var.get(), 7)
        cat = self._cat_by_label.get(self.cat_var.get(), "all")
        st_grp = self._status_by_label.get(self.status_var.get(), "all")
        q = self.query_var.get().strip()

        self._events = read_events(
            history_dir=self._history_dir,
            days=days,
            category=cat,
            status_group=st_grp,
            query=q,
        )

        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self._events_by_iid.clear()

        err_cnt = 0
        warn_cnt = 0
        for idx, ev in enumerate(self._events):
            iid = str(idx)
            self._events_by_iid[iid] = ev
            tag = self._row_tag(ev)
            if tag == "error":
                err_cnt += 1
            elif tag == "warning":
                warn_cnt += 1
            self.tree.insert(
                "",
                "end",
                iid=iid,
                values=(
                    ev.get("ts") or "",
                    format_event_category(ev.get("category") or ""),
                    format_event_status(ev.get("status") or ""),
                    format_event_quantity(ev),
                    ev.get("summary") or "",
                ),
                tags=(tag,),
            )

        self.range_stat_label.configure(
            text=f"当前筛选共 {len(self._events)} 条记录（失败 {err_cnt} 条，警告/部分失败 {warn_cnt} 条）"
        )
        if self._events:
            self.tree.selection_set("0")
            self.tree.focus("0")
            self._show_detail(self._events[0])
        else:
            self._set_detail_text("当前筛选条件下暂无历史记录。")

    def _set_detail_text(self, text: str):
        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", "end")
        self.detail_text.insert("1.0", text)
        self.detail_text.configure(state="disabled")

    def _show_detail(self, ev: dict):
        self._set_detail_text(format_event_detail_text(ev))

    def _current_event(self) -> dict | None:
        sel = self.tree.selection()
        if not sel:
            return None
        return self._events_by_iid.get(sel[0])

    def _on_select_row(self, _event=None):
        ev = self._current_event()
        if ev is not None:
            self._show_detail(ev)

    def _copy_selected(self):
        ev = self._current_event()
        if ev is None:
            messagebox.showinfo("提示", "请先在列表中选中一条日志记录。", parent=self)
            return
        text = format_event_detail_text(ev)
        self.clipboard_clear()
        self.clipboard_append(text)
        self.update()
        messagebox.showinfo("已复制", "已将该条日志详情复制到剪贴板。", parent=self)

    def _export_filtered(self):
        if not self._events:
            messagebox.showinfo("提示", "当前没有可导出的日志记录。", parent=self)
            return
        path = filedialog.asksaveasfilename(
            parent=self,
            title="导出当前筛选日志",
            defaultextension=".csv",
            filetypes=[("CSV 表格（Excel 可直接打开）", "*.csv"), ("纯文本日志", "*.txt")],
            initialfile="wechat_export_history.csv",
        )
        if not path:
            return
        try:
            out = export_events_report(self._events, path)
            messagebox.showinfo("导出成功", f"已导出 {len(self._events)} 条日志到：\n{out}", parent=self)
        except Exception as exc:
            messagebox.showerror("导出失败", f"{type(exc).__name__}: {exc}", parent=self)

    def _open_history_dir(self):
        hdir = self._history_dir if self._history_dir is not None else event_log_dir()
        hdir.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(hdir))
        except Exception as exc:
            messagebox.showerror("无法打开目录", f"{type(exc).__name__}: {exc}", parent=self)

    def _open_raw_schedule_log(self):
        lp = schedule_log_path()
        if not lp.is_file():
            messagebox.showinfo("定时原日志", f"暂无 schedule.log 文件。\n路径：{lp}", parent=self)
            return
        try:
            os.startfile(str(lp))
        except Exception as exc:
            messagebox.showerror("无法打开日志", f"{type(exc).__name__}: {exc}", parent=self)
