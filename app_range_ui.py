# -*- coding: utf-8 -*-
"""Tkinter scope selector panel for date-range and incremental chat export."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from export_range import compute_preset_dates, parse_date_range

_MODE_HINTS = {
    "full": "全部记录：导出该会话全部消息（同时刷新增量断点基线）。",
    "range": "按日期范围：只导出指定起止日期（含）内的消息及附件，输出到独立 range_* 文件夹。",
    "incremental": "仅导出新增：只提取上次断点之后的新消息及附件，直接追加更新到原聊天文件，不新建子文件夹。",
}


class ExportScopePanel(ttk.Frame):
    """Reusable UI section for choosing full, date-range, or incremental export."""

    def __init__(self, parent):
        super().__init__(parent)
        self.grid_columnconfigure(0, weight=1)

        self.mode_var = tk.StringVar(value="full")
        self.start_date_var = tk.StringVar()
        self.end_date_var = tk.StringVar()

        mode_row = ttk.Frame(self)
        mode_row.grid(row=0, column=0, sticky="ew")
        ttk.Label(mode_row, text="导出范围：").pack(side="left")

        for label, value in (
            ("全部记录", "full"),
            ("按日期范围", "range"),
            ("仅导出新增（增量）", "incremental"),
        ):
            ttk.Radiobutton(
                mode_row,
                text=label,
                value=value,
                variable=self.mode_var,
                command=self._sync_state,
            ).pack(side="left", padx=(6, 10))

        date_row = ttk.Frame(self)
        date_row.grid(row=1, column=0, sticky="ew", pady=(6, 0))

        ttk.Label(date_row, text="开始日期：").pack(side="left")
        self.start_entry = ttk.Entry(date_row, textvariable=self.start_date_var, width=13)
        self.start_entry.pack(side="left", padx=(4, 10))

        ttk.Label(date_row, text="结束日期：").pack(side="left")
        self.end_entry = ttk.Entry(date_row, textvariable=self.end_date_var, width=13)
        self.end_entry.pack(side="left", padx=(4, 10))

        for label, preset in (
            ("今天", "today"),
            ("近7天", "last_7_days"),
            ("近30天", "last_30_days"),
            ("本月", "this_month"),
        ):
            ttk.Button(
                date_row,
                text=label,
                width=6,
                command=lambda p=preset: self._apply_preset(p),
            ).pack(side="left", padx=(0, 4))

        ttk.Button(
            date_row,
            text="清空",
            width=5,
            command=self._clear_dates,
        ).pack(side="left", padx=(2, 0))

        self.hint_label = ttk.Label(
            self,
            text=_MODE_HINTS["full"],
            foreground="#6b7280",
        )
        self.hint_label.grid(row=2, column=0, sticky="w", pady=(4, 0))

        self._incremental_custom_hint: str | None = None
        self._sync_state()

    def set_incremental_hint(self, hint: str | None):
        self._incremental_custom_hint = (hint or "").strip() or None
        self._sync_state()

    def _sync_state(self):
        mode = self.mode_var.get()
        entry_state = "normal" if mode == "range" else "disabled"
        self.start_entry.configure(state=entry_state)
        self.end_entry.configure(state=entry_state)
        if mode == "incremental" and self._incremental_custom_hint:
            self.hint_label.configure(text=self._incremental_custom_hint, foreground="#1d4ed8")
        else:
            self.hint_label.configure(text=_MODE_HINTS.get(mode, ""), foreground="#6b7280")

    def _apply_preset(self, preset: str):
        start_str, end_str = compute_preset_dates(preset)
        self.mode_var.set("range")
        self.start_date_var.set(start_str)
        self.end_date_var.set(end_str)
        self._sync_state()

    def _clear_dates(self):
        self.start_date_var.set("")
        self.end_date_var.set("")
        if self.mode_var.get() == "range":
            self.start_entry.focus_set()

    def get_options(self) -> tuple[str | None, str | None, bool]:
        """Return (start_date, end_date, incremental) matching exporter_core API."""
        mode = self.mode_var.get()
        if mode == "incremental":
            return None, None, True
        if mode == "range":
            start = self.start_date_var.get().strip() or None
            end = self.end_date_var.get().strip() or None
            return start, end, False
        return None, None, False

    def validate(self) -> str | None:
        """Validate current selection; return Chinese error string or None."""
        mode = self.mode_var.get()
        if mode != "range":
            return None
        start = self.start_date_var.get().strip() or None
        end = self.end_date_var.get().strip() or None
        if not start and not end:
            return "已选择“按日期范围”，请至少填写开始日期或结束日期（格式 YYYY-MM-DD），或直接点快捷按钮。"
        try:
            parse_date_range(start, end)
        except ValueError as exc:
            return str(exc)
        return None
