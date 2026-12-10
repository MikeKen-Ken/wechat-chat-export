# -*- coding: utf-8 -*-
from __future__ import annotations

import base64
import inspect
import os
import queue
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import psutil

import ui_theme
from app_config import load_settings, record_recent_chat, save_settings
from asr_engine import (
    ASR_MODELS,
    DEFAULT_ASR_MODEL,
    close_all_active_gpu_recognizers,
    default_asr_model,
    normalize_model_id,
)
from export_range import estimate_incremental_window, list_export_history
from exporter_core import (
    ExportCancelledError,
    clear_current_sensitive_cache,
    clear_sensitive_cache,
    export_all_chats,
    export_chat,
    export_selected_chats,
    install_local_asr_model,
    install_rust_silk,
    list_available_chats,
    local_asr_status,
    merge_chat_exports_dir,
    rust_silk_status,
)
from preview import open_chat_preview
from app_log_ui import EventLogDialog
from app_range_ui import ExportScopePanel
from app_schedule_ui import ScheduleDialog
from app_triage_ui import open_triage_dialog
from event_log import append_event, event_log_dir, read_events, summarize_events
from scheduler import (
    describe_schedule_triggers,
    format_schedule_button_label,
    format_schedule_run_lines,
    load_schedule,
    read_recent_schedule_runs,
    run_scheduled_export,
    schedule_config_path,
    schedule_log_path,
)
from wechat_data_dirs import choose_wechat_data_dir
from window_utils import (
    capture_window_bounds,
    clamp_tooltip_position,
    format_tk_geometry,
    place_child_window,
    place_main_window,
    resolve_active_modal_parent,
)

APP_TITLE = "微信聊天导出给大模型"
WECHAT_PROCESS_NAMES = {"weixin.exe", "wechat.exe"}

SPLIT_CHAR_CHOICES = [
    ("每5万字一段（推荐·AI用）", 50000),
    ("每10万字一段", 100000),
    ("按自然月分段", -1),
    ("不分段", 0),
]


class _ToolTip:
    """Lightweight hover tooltip for Tkinter/ttk controls."""

    def __init__(self, widget, text: str, delay_ms: int = 300):
        self.widget = widget
        self.text = text
        self.delay_ms = delay_ms
        self._after_id = None
        self._tip_win = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event=None):
        self._cancel()
        self._after_id = self.widget.after(self.delay_ms, self._show)

    def _cancel(self):
        if self._after_id is not None:
            try:
                self.widget.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def _show(self):
        if self._tip_win is not None or not self.widget.winfo_viewable():
            return
        x = self.widget.winfo_rootx() + 12
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
        win = tk.Toplevel(self.widget)
        win.wm_overrideredirect(True)
        label = tk.Label(
            win,
            text=self.text,
            justify="left",
            wraplength=360,
            background=ui_theme.color("tooltip_bg"),
            foreground=ui_theme.color("tooltip_fg"),
            relief="solid",
            borderwidth=1,
            padx=10,
            pady=6,
            font=("Microsoft YaHei UI", 9),
        )
        label.pack()
        win.update_idletasks()
        cx, cy = clamp_tooltip_position(
            x,
            y,
            win.winfo_reqwidth(),
            win.winfo_reqheight(),
            anchor_x=self.widget.winfo_rootx(),
            anchor_y=self.widget.winfo_rooty(),
        )
        win.wm_geometry(format_tk_geometry(win.winfo_reqwidth(), win.winfo_reqheight(), cx, cy))
        self._tip_win = win

    def _hide(self, _event=None):
        self._cancel()
        if self._tip_win is not None:
            try:
                self._tip_win.destroy()
            except Exception:
                pass
            self._tip_win = None

# 与 EXE 文件图标使用同一套图形。
WINDOW_ICON_PNG_BASE64 = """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"""


def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def is_wechat_running() -> bool:
    """检测 Windows 微信是否正在运行。"""
    try:
        for proc in psutil.process_iter(["name"]):
            name = (proc.info.get("name") or "").lower()
            if name in WECHAT_PROCESS_NAMES:
                return True
    except (psutil.Error, OSError):
        # 检测本身异常时不阻断导出，让底层给出真实错误。
        return True
    return False


def _chat_identity_key(name: str, username: str) -> tuple[str, str]:
    uname = str(username or "").strip()
    if uname:
        return ("u", uname)
    return ("n", str(name or "").strip().casefold())


def _matches_identity_keys(
    name: str,
    username: str,
    keys: set[tuple[str, str]] | None,
) -> bool:
    if not keys:
        return False
    uname = str(username or "").strip()
    cname = str(name or "").strip()
    if uname and ("u", uname) in keys:
        return True
    if cname and (("n", cname) in keys or ("n", cname.casefold()) in keys):
        return True
    return False


class _ChatPickerDialog(tk.Toplevel):
    """Searchable multi-select modal dialog for choosing local private/group chats."""

    def __init__(
        self,
        parent,
        chats: list[dict],
        existing_keys: set[tuple[str, str]] | None = None,
        scheduled_keys: set[tuple[str, str]] | None = None,
    ):
        super().__init__(parent)
        self.withdraw()
        self.title("选择微信会话（支持多选）")
        self.minsize(580, 400)
        self.transient(parent)

        self.all_chats = list(chats)
        self.filtered_indices: list[int] = []
        self.selected = None
        self.selected_list: list[dict] = []
        self._checked: set[int] = set()
        self._scheduled_indices: list[int] = []

        existing = existing_keys or set()
        scheduled = scheduled_keys or set()
        for idx, c in enumerate(self.all_chats):
            uname = str(c.get("username") or "").strip()
            name = str(c.get("name") or "").strip()
            if _matches_identity_keys(name, uname, existing):
                self._checked.add(idx)
            if _matches_identity_keys(name, uname, scheduled):
                self._scheduled_indices.append(idx)

        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)

        search_row = ttk.Frame(self, padding=(12, 12, 12, 6))
        search_row.grid(row=0, column=0, sticky="ew")
        search_row.grid_columnconfigure(1, weight=1)
        ttk.Label(search_row, text="搜索：").grid(row=0, column=0, sticky="w")
        self.query_var = tk.StringVar()
        self.query_var.trace_add("write", lambda *_: self._refresh_filter())
        search_entry = ttk.Entry(search_row, textvariable=self.query_var)
        search_entry.grid(row=0, column=1, sticky="ew", padx=(6, 8))
        col_idx = 2
        if self._scheduled_indices:
            ttk.Button(
                search_row,
                text=f"勾选定时({len(self._scheduled_indices)})",
                command=self._select_scheduled,
            ).grid(row=0, column=col_idx, padx=(0, 4))
            col_idx += 1
        ttk.Button(search_row, text="全选当前", command=self._select_filtered).grid(row=0, column=col_idx, padx=(0, 4))
        col_idx += 1
        ttk.Button(search_row, text="清空当前", command=self._clear_filtered).grid(row=0, column=col_idx)

        body = ttk.Frame(self, padding=(12, 0, 12, 8))
        body.grid(row=1, column=0, sticky="nsew")
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(0, weight=1)

        cols = ("checked", "name", "kind", "last_time", "username")
        self.tree = ttk.Treeview(body, columns=cols, show="headings", selectmode="browse")
        self.tree.heading("checked", text="选中")
        self.tree.heading("name", text="会话名称")
        self.tree.heading("kind", text="类型")
        self.tree.heading("last_time", text="最近消息")
        self.tree.heading("username", text="微信 ID")
        self.tree.column("checked", width=52, anchor="center", stretch=False)
        self.tree.column("name", width=220, anchor="w")
        self.tree.column("kind", width=64, anchor="center", stretch=False)
        self.tree.column("last_time", width=150, anchor="center", stretch=False)
        self.tree.column("username", width=180, anchor="w")

        vsb = ttk.Scrollbar(body, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<ButtonRelease-1>", self._on_click_row)
        self.tree.bind("<space>", self._toggle_focused)
        self.tree.bind("<Double-1>", self._on_double_click)
        self.tree.bind("<Return>", lambda _e: self._confirm())

        btns = ttk.Frame(self, padding=(12, 4, 12, 12))
        btns.grid(row=2, column=0, sticky="ew")
        btns.grid_columnconfigure(0, weight=1)
        self.count_lbl = ttk.Label(btns, text="", foreground=ui_theme.color("muted"))
        self.count_lbl.grid(row=0, column=0, sticky="w")
        ttk.Button(btns, text="取消", command=self.destroy).grid(row=0, column=1, padx=(0, 8))
        ttk.Button(
            btns,
            text="确定选择",
            command=self._confirm,
            style=ui_theme.accent_button_style(btns),
        ).grid(row=0, column=2)

        self._refresh_filter()
        place_child_window(
            self,
            parent,
            width=720,
            height=500,
            min_size=(580, 400),
            modal=True,
        )
        search_entry.focus_set()

    def _update_count_label(self):
        self.count_lbl.configure(
            text=f"显示 {len(self.filtered_indices)}/{len(self.all_chats)} 个会话 ｜ 已勾选 {len(self._checked)} 项（点击行可多选，双击选单个）"
        )

    def _refresh_filter(self):
        q = self.query_var.get().strip().casefold()
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self.filtered_indices.clear()

        for idx, c in enumerate(self.all_chats):
            name = str(c.get("name") or "")
            uname = str(c.get("username") or "")
            kind = "群聊" if c.get("is_group") else "私聊"
            members_text = " ".join(str(m) for m in (c.get("members") or []))
            if q and (
                q not in name.casefold()
                and q not in uname.casefold()
                and q not in kind.casefold()
                and q not in members_text.casefold()
            ):
                continue
            self.filtered_indices.append(idx)
            mark = "√" if idx in self._checked else ""
            self.tree.insert(
                "",
                "end",
                iid=str(idx),
                values=(
                    mark,
                    name or uname,
                    kind,
                    c.get("last_time_text") or "—",
                    uname,
                ),
            )
        self._update_count_label()

    def _toggle_idx(self, idx: int):
        if idx in self._checked:
            self._checked.remove(idx)
        else:
            self._checked.add(idx)
        mark = "√" if idx in self._checked else ""
        vals = list(self.tree.item(str(idx), "values"))
        if vals:
            vals[0] = mark
            self.tree.item(str(idx), values=vals)
        self._update_count_label()

    def _on_click_row(self, event):
        row_id = self.tree.identify_row(event.y)
        if not row_id:
            return
        self._toggle_idx(int(row_id))

    def _toggle_focused(self, _event=None):
        sel = self.tree.selection()
        if sel:
            self._toggle_idx(int(sel[0]))

    def _on_double_click(self, event=None):
        row_id = self.tree.identify_row(event.y) if event is not None else None
        if not row_id:
            sel = self.tree.selection()
            row_id = sel[0] if sel else None
        if not row_id:
            return
        idx = int(row_id)
        if not self._checked:
            self._checked.add(idx)
        self._confirm()

    def _select_scheduled(self):
        self._checked.update(self._scheduled_indices)
        self._refresh_filter()

    def _select_filtered(self):
        self._checked.update(self.filtered_indices)
        self._refresh_filter()

    def _clear_filtered(self):
        for idx in self.filtered_indices:
            self._checked.discard(idx)
        self._refresh_filter()

    def _confirm(self):
        indices = sorted(self._checked)
        if not indices:
            sel = self.tree.selection()
            if sel:
                indices = [int(sel[0])]
        if not indices:
            return
        self.selected_list = [self.all_chats[i] for i in indices if 0 <= i < len(self.all_chats)]
        self.selected = self.selected_list[0] if len(self.selected_list) == 1 else None
        self.destroy()


class _ExportHistoryDialog(tk.Toplevel):
    """Modal browser for historical exports, incremental ranges, and quick AI actions."""

    def __init__(
        self,
        parent,
        records: list[dict],
        on_preview,
        on_open_path,
        existing_keys: set[tuple[str, str]] | None = None,
        *,
        out_root: Path | str | None = None,
        on_reload_records=None,
        on_changed=None,
    ):
        super().__init__(parent)
        self.withdraw()
        self.title("历史导出记录（支持多选续导）")
        self.minsize(780, 380)
        self.transient(parent)

        self.all_records = list(records)
        self.filtered_indices: list[int] = []
        self.filtered: list[dict] = list(records)
        self._checked: set[int] = set()
        self.selected_for_incremental: dict | None = None
        self.selected_records: list[dict] = []
        self._on_preview = on_preview
        self._on_open_path = on_open_path
        self._out_root = Path(out_root) if out_root else None
        self._on_reload_records = on_reload_records
        self._on_changed = on_changed

        existing = existing_keys or set()
        for idx, rec in enumerate(self.all_records):
            if _matches_identity_keys(rec.get("chat_name") or "", rec.get("username") or "", existing):
                self._checked.add(idx)

        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)

        top = ttk.Frame(self, padding=(12, 12, 12, 6))
        top.grid(row=0, column=0, sticky="ew")
        top.grid_columnconfigure(1, weight=1)
        ttk.Label(top, text="搜索记录：").grid(row=0, column=0, sticky="w")
        self.query_var = tk.StringVar()
        self.query_var.trace_add("write", lambda *_: self._refresh())
        q_entry = ttk.Entry(top, textvariable=self.query_var)
        q_entry.grid(row=0, column=1, sticky="ew", padx=(6, 8))
        ttk.Button(top, text="全选当前", command=self._select_filtered).grid(row=0, column=2, padx=(0, 4))
        ttk.Button(top, text="清空当前", command=self._clear_filtered).grid(row=0, column=3)

        body = ttk.Frame(self, padding=(12, 0, 12, 8))
        body.grid(row=1, column=0, sticky="nsew")
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(0, weight=1)

        cols = ("checked", "name", "kind", "count", "last_time", "missing_media", "est_range", "updated_at")
        self.tree = ttk.Treeview(body, columns=cols, show="headings", selectmode="browse")
        self.tree.heading("checked", text="选中")
        self.tree.heading("name", text="好友 / 群聊")
        self.tree.heading("kind", text="类型")
        self.tree.heading("count", text="已导出条数")
        self.tree.heading("last_time", text="已导至时间")
        self.tree.heading("missing_media", text="待补附件")
        self.tree.heading("est_range", text="「仅导出新增」预计范围")
        self.tree.heading("updated_at", text="上次操作")
        self.tree.column("checked", width=52, anchor="center", stretch=False)
        self.tree.column("name", width=145, anchor="w")
        self.tree.column("kind", width=50, anchor="center")
        self.tree.column("count", width=85, anchor="e")
        self.tree.column("last_time", width=135, anchor="center")
        self.tree.column("missing_media", width=95, anchor="center")
        self.tree.column("est_range", width=215, anchor="w")
        self.tree.column("updated_at", width=135, anchor="center")

        vsb = ttk.Scrollbar(body, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<ButtonRelease-1>", self._on_click_row)
        self.tree.bind("<space>", self._toggle_focused)
        self.tree.bind("<Double-1>", self._on_double_click)
        self.tree.bind("<Return>", lambda _e: self._choose_incremental())

        btns = ttk.Frame(self, padding=(12, 4, 12, 12))
        btns.grid(row=2, column=0, sticky="ew")
        btns.grid_columnconfigure(0, weight=1)
        self.count_lbl = ttk.Label(btns, text="", foreground=ui_theme.color("muted"))
        self.count_lbl.grid(row=0, column=0, sticky="w")
        ttk.Button(btns, text="打开 AI 精简版", command=self._open_ai_file).grid(row=0, column=1, padx=(0, 6))
        ttk.Button(btns, text="预览聊天", command=self._preview).grid(row=0, column=2, padx=(0, 6))
        self.triage_btn = ttk.Button(btns, text="待补附件管理…", command=self._open_triage)
        self.triage_btn.grid(row=0, column=3, padx=(0, 6))
        ttk.Button(btns, text="待下载清单", command=self._open_missing_report).grid(row=0, column=4, padx=(0, 6))
        ttk.Button(btns, text="打开文件夹", command=self._open_dir).grid(row=0, column=5, padx=(0, 6))
        self.choose_btn = ttk.Button(
            btns,
            text="选中并续导新增",
            command=self._choose_incremental,
            style=ui_theme.accent_button_style(btns),
        )
        self.choose_btn.grid(row=0, column=6, padx=(0, 6))
        ttk.Button(btns, text="关闭", command=self.destroy).grid(row=0, column=7)

        self._refresh()
        if self.filtered_indices:
            self.tree.selection_set(str(self.filtered_indices[0]))
        place_child_window(
            self,
            parent,
            width=980,
            height=500,
            min_size=(780, 380),
            modal=True,
        )
        q_entry.focus_set()

    def _update_selection_ui(self):
        self.count_lbl.configure(
            text=f"显示 {len(self.filtered_indices)}/{len(self.all_records)} 条 ｜ 已勾选 {len(self._checked)} 项（点击行可多选，双击快捷续导）"
        )
        if len(self._checked) > 1:
            self.choose_btn.configure(text=f"选中并续导新增 ({len(self._checked)})")
        else:
            self.choose_btn.configure(text="选中并续导新增")

    def _refresh(self):
        q = self.query_var.get().strip().casefold()
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self.filtered_indices.clear()
        self.filtered = []

        for all_idx, rec in enumerate(self.all_records):
            cname = str(rec.get("chat_name") or "")
            uname = str(rec.get("username") or "")
            if q and (q not in cname.casefold() and q not in uname.casefold()):
                continue
            self.filtered_indices.append(all_idx)
            self.filtered.append(rec)

            est = estimate_incremental_window(rec)
            cnt = rec.get("message_count")
            cnt_str = f"{cnt:,}" if isinstance(cnt, int) else "—"
            mm_cnt = rec.get("missing_media_count")
            mm_days = rec.get("missing_media_days") or 0
            if isinstance(mm_cnt, int) and mm_cnt > 0:
                mm_str = f"⚠ {mm_cnt}项({mm_days}天)" if mm_days else f"⚠ {mm_cnt}项"
            elif rec.get("missing_media_report_path"):
                mm_str = "⚠ 有待补项"
            else:
                mm_str = "完整"
            mark = "√" if all_idx in self._checked else ""
            self.tree.insert(
                "",
                "end",
                iid=str(all_idx),
                values=(
                    mark,
                    rec.get("chat_name") or rec.get("username") or "未知",
                    "群聊" if rec.get("is_group") else "私聊",
                    cnt_str,
                    rec.get("last_time_text") or "—",
                    mm_str,
                    est["range_short"],
                    rec.get("updated_at") or "—",
                ),
            )
        self._update_selection_ui()

    def _toggle_idx(self, idx: int):
        if idx < 0 or idx >= len(self.all_records):
            return
        if idx in self._checked:
            self._checked.remove(idx)
        else:
            self._checked.add(idx)
        mark = "√" if idx in self._checked else ""
        vals = list(self.tree.item(str(idx), "values"))
        if vals:
            vals[0] = mark
            self.tree.item(str(idx), values=vals)
        self._update_selection_ui()

    def _on_click_row(self, event):
        row_id = self.tree.identify_row(event.y)
        if not row_id:
            return
        self._toggle_idx(int(row_id))

    def _toggle_focused(self, _event=None):
        sel = self.tree.selection()
        if sel:
            self._toggle_idx(int(sel[0]))

    def _on_double_click(self, event=None):
        row_id = self.tree.identify_row(event.y) if event is not None else None
        if not row_id:
            sel = self.tree.selection()
            row_id = sel[0] if sel else None
        if not row_id:
            return
        idx = int(row_id)
        if not self._checked:
            self._checked.add(idx)
        self._choose_incremental()

    def _select_filtered(self):
        self._checked.update(self.filtered_indices)
        self._refresh()

    def _clear_filtered(self):
        for idx in self.filtered_indices:
            self._checked.discard(idx)
        self._refresh()

    def _current(self) -> dict | None:
        sel = self.tree.selection()
        if sel:
            idx = int(sel[0])
            if 0 <= idx < len(self.all_records):
                return self.all_records[idx]
        if len(self._checked) == 1:
            idx = next(iter(self._checked))
            if 0 <= idx < len(self.all_records):
                return self.all_records[idx]
        return None

    def _choose_incremental(self):
        indices = sorted(self._checked)
        if not indices:
            sel = self.tree.selection()
            if sel:
                idx = int(sel[0])
                if 0 <= idx < len(self.all_records):
                    indices = [idx]
        if not indices:
            return
        self.selected_records = [
            self.all_records[i] for i in indices if 0 <= i < len(self.all_records)
        ]
        self.selected_for_incremental = (
            self.selected_records[0] if len(self.selected_records) == 1 else None
        )
        self.destroy()

    def _open_ai_file(self):
        rec = self._current()
        if not rec:
            return
        target = rec.get("ai_index_path") or rec.get("compact_txt_path") or rec.get("txt_path")
        if target and Path(target).is_file():
            self._on_open_path(Path(target))
        else:
            messagebox.showinfo("历史导出记录", "该会话目录下暂未找到导出的 TXT/索引文件。", parent=self)

    def _preview(self):
        rec = self._current()
        if not rec:
            return
        jp = rec.get("json_path")
        if jp and Path(jp).is_file():
            self._on_preview(jp)
        else:
            messagebox.showinfo("历史导出记录", "该会话目录下暂未找到 chat_full_parsed.json。", parent=self)

    def _open_missing_report(self):
        rec = self._current()
        if not rec:
            return
        rp = rec.get("missing_media_report_path")
        if rp and Path(rp).is_file():
            self._on_open_path(Path(rp))
        else:
            messagebox.showinfo("历史导出记录", "该会话目前没有待补下载的附件（或尚未生成清单）。", parent=self)

    def _open_dir(self):
        rec = self._current()
        if not rec:
            return
        cdir = rec.get("chat_dir")
        if cdir and Path(cdir).is_dir():
            self._on_open_path(Path(cdir))
        else:
            messagebox.showinfo("历史导出记录", "该会话文件夹不存在或已被移动。", parent=self)

    def _handle_triage_changed(self):
        checked_keys = {
            _chat_identity_key(
                self.all_records[idx].get("chat_name") or "",
                self.all_records[idx].get("username") or "",
            )
            for idx in self._checked
            if 0 <= idx < len(self.all_records)
        }
        reloaded = None
        if self._on_reload_records is not None:
            reloaded = self._on_reload_records()
        elif self._out_root is not None:
            reloaded = list_export_history(self._out_root)
        if reloaded is not None:
            self.all_records = list(reloaded)
            self._checked = {
                idx
                for idx, rec in enumerate(self.all_records)
                if _chat_identity_key(rec.get("chat_name") or "", rec.get("username") or "") in checked_keys
            }
        self._refresh()
        if self._on_changed is not None:
            try:
                self._on_changed()
            except Exception:
                pass

    def _invoke_preview(self, jp, **kw):
        if not kw:
            return self._on_preview(jp)
        try:
            sig = inspect.signature(self._on_preview)
            params = sig.parameters.values()
            if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
                return self._on_preview(jp, **kw)
            accepted = {
                k: v for k, v in kw.items()
                if k in sig.parameters
                and sig.parameters[k].kind in (
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.KEYWORD_ONLY,
                )
            }
            if accepted:
                return self._on_preview(jp, **accepted)
        except (ValueError, TypeError):
            pass
        return self._on_preview(jp)

    def _open_triage(self, *, wait: bool = True):
        rec = self._current()
        out_root = self._out_root
        if out_root is None and rec and rec.get("chat_dir"):
            out_root = Path(rec["chat_dir"]).parent
        if out_root is None:
            messagebox.showinfo("历史导出记录", "未能确定导出输出目录，无法打开待补附件管理。", parent=self)
            return None
        dlg = open_triage_dialog(
            self,
            out_root,
            initial_chat_dir=rec.get("chat_dir") if rec else None,
            on_changed=self._handle_triage_changed,
            on_open_preview=self._invoke_preview,
            on_open_path=self._on_open_path,
            modal=wait,
        )
        if wait:
            self.wait_window(dlg)
        return dlg


def _format_missing_media_popup_note(
    missing_summary: dict | None,
    report_path: str | None,
    gap_dates: list[str] | None,
) -> str:
    notes: list[str] = []
    total_missing = int((missing_summary or {}).get("total_count") or 0)
    if total_missing > 0:
        day_n = int((missing_summary or {}).get("day_count") or 0)
        lines = (missing_summary or {}).get("compact_lines") or []
        bullet_lines = [f"• {ln}" for ln in lines[:4]]
        if len(lines) > 4:
            bullet_lines.append(f"• … 其余 {len(lines) - 4} 天详见清单文件")
        rep_name = Path(report_path).name if report_path else "待下载附件清单.txt"
        notes.append(
            f"\n\n📌 待补下载附件提醒（共 {total_missing} 项，涉及 {day_n} 天）：\n"
            + "\n".join(bullet_lines)
            + f"\n请在电脑微信中按以上日期点开原图/文件/视频加载后重导，或在「待补附件管理」中查看上下文、一键忽略无需补齐项或手动补齐。\n（完整明细已保存至：{rep_name}）"
        )
    if gap_dates:
        notes.append(
            f"\n\n💡 疑似空档日参考：{'、'.join(gap_dates)}"
            "（该会话平时高频活跃但当天 0 条记录；若当天有聊天请先从手机同步到电脑再点导出，默认会自动补录）。"
        )
    return "".join(notes)


def _summarize_batch_missing_media(chats: list[dict] | None) -> tuple[str, str | None]:
    missing_chat_lines = []
    first_missing_chat_dir = None
    for item in (chats or []):
        mm_cnt = int(item.get("missing_media_count") or 0)
        if mm_cnt <= 0:
            continue
        if first_missing_chat_dir is None:
            candidate = item.get("output_dir")
            if not candidate and item.get("missing_media_report"):
                candidate = str(Path(item["missing_media_report"]).parent)
            if candidate:
                first_missing_chat_dir = candidate
        cname = item.get("name") or item.get("username") or "未命名"
        dates = item.get("missing_media_dates") or []
        date_str = f"（{'、'.join(dates[:3])}{' 等' if len(dates) > 3 else ''}）" if dates else ""
        missing_chat_lines.append(f"• {cname}：{mm_cnt} 项未缓存{date_str}")
    if not missing_chat_lines:
        return "", None
    shown_m = missing_chat_lines[:6]
    if len(missing_chat_lines) > 6:
        shown_m.append(f"… 共 {len(missing_chat_lines)} 个会话有待补下载附件")
    missing_block = (
        "\n\n📌 待补下载附件提醒（各会话目录下已生成「待下载附件清单.txt」）：\n"
        + "\n".join(shown_m)
        + "\n在电脑微信中按日期点开加载后重导，或在「待补附件管理」中查看上下文、一键忽略无需补齐项或手动补齐。"
    )
    return missing_block, first_missing_chat_dir


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.withdraw()
        # Pure visual layer (Win11 Fluent theme following Windows light/dark);
        # fail-safe: falls back to the native look on any error.
        ui_theme.apply_theme(self)
        self.title(APP_TITLE)
        self.minsize(860, 760)

        try:
            icon_bytes = base64.b64decode(WINDOW_ICON_PNG_BASE64)
            self._window_icon = tk.PhotoImage(data=icon_bytes)
            self.iconphoto(True, self._window_icon)
        except Exception:
            self._window_icon = None

        self.q = queue.Queue()
        self.last_output = None
        self.last_result = None
        self.pending_all = False
        self.selected_contact = None
        self.selected_contacts: list[dict] = []
        self._suppress_name_reset = False
        self.cancel_event = None
        self._settings = load_settings()

        pad = ttk.Frame(self, padding=18)
        pad.grid(row=0, column=0, sticky="nsew")

        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)
        pad.grid_columnconfigure(0, weight=1)
        pad.grid_rowconfigure(14, weight=1)

        ttk.Label(
            pad,
            text="微信聊天信息 → 大模型可读 TXT / Markdown / JSON",
            font=("Microsoft YaHei UI", 16, "bold"),
        ).grid(row=0, column=0, sticky="w")

        self.wechat_status_lbl = tk.Label(
            pad,
            text="正在检测 Windows 微信运行状态…",
            fg=ui_theme.color("warn"),
            font=("Microsoft YaHei UI", 10, "bold"),
        )
        self.wechat_status_lbl.grid(row=1, column=0, sticky="w", pady=(8, 2))

        ttk.Label(
            pad,
            text="支持私聊与群聊。可下拉单选历史好友，或点“选择会话(多选)…”/“导出记录…”勾选多个对话一起导出。",
        ).grid(row=2, column=0, sticky="w", pady=(2, 10))

        row = ttk.Frame(pad)
        row.grid(row=3, column=0, sticky="ew")
        row.grid_columnconfigure(1, weight=1)

        ttk.Label(row, text="好友 / 群聊：").grid(row=0, column=0, sticky="w")
        self.name_var = tk.StringVar(value=self._settings.get("last_chat_name") or "")
        self.name_var.trace_add("write", self._on_name_edited)
        self.entry = ttk.Combobox(row, textvariable=self.name_var)
        self.entry.grid(row=0, column=1, sticky="ew", padx=(8, 6))
        self.entry.bind("<Return>", lambda e: self.start_export())
        self.entry.bind("<<ComboboxSelected>>", self._on_recent_combo_selected)
        _ToolTip(
            self.entry,
            "可直接输入好友备注/昵称/群名，或点右侧下拉箭头快速选择曾经选过或导出过的人。",
        )

        self.pick_chat_btn = ttk.Button(
            row,
            text="选择会话(多选)…",
            command=self.open_chat_picker,
        )
        self.pick_chat_btn.grid(row=0, column=2, padx=(0, 6))
        _ToolTip(
            self.pick_chat_btn,
            "打开微信会话列表，可单选或多选多个好友/群聊（支持一键勾选定时列表），一起导出或加入定时自动导出。",
        )

        self.history_btn = ttk.Button(
            row,
            text="导出记录…",
            command=self.open_export_history,
        )
        self.history_btn.grid(row=0, column=3, padx=(0, 6))
        _ToolTip(
            self.history_btn,
            "查看所有已导出过的聊天、条数和上次导到的日期，支持单选或多选批量续导新增消息。",
        )

        self.export_btn = ttk.Button(
            row,
            text="导出当前会话",
            command=self.start_export,
            style=ui_theme.accent_button_style(row),
        )
        self.export_btn.grid(row=0, column=4)
        _ToolTip(
            self.export_btn,
            "导出左侧输入或选中的好友/群聊（支持在「选择会话(多选)…」或「导出记录…」里多选多个会话一起导出），时间范围由下方「导出范围」决定。",
        )

        self.export_all_btn = ttk.Button(
            row,
            text="批量导出全部好友",
            command=self.start_export_all,
        )
        self.export_all_btn.grid(row=0, column=5, padx=(6, 0))
        _ToolTip(
            self.export_all_btn,
            "忽略左侧输入框，将微信里所有聊过天的好友和群聊一次性全部批量导出（耗时较长，请按需使用）。",
        )

        selection_area = ttk.Frame(pad)
        selection_area.grid(row=4, column=0, sticky="ew", pady=(4, 6))
        selection_area.grid_columnconfigure(0, weight=1)

        self.history_status_label = ttk.Label(
            selection_area,
            text="历史记录：正在检查…",
            foreground=ui_theme.color("secondary"),
        )
        self.history_status_label.grid(row=0, column=0, sticky="w")

        self.triage_btn = ttk.Button(
            selection_area,
            text="待补附件管理…",
            command=self.open_attachment_triage,
        )
        self.triage_btn.grid(row=0, column=1, sticky="e", padx=(8, 0))
        _ToolTip(
            self.triage_btn,
            "集中查看各会话未缓存的待补附件及前后 3 条聊天上下文，支持一键批量忽略或恢复为待补。",
        )

        self.multi_sel_frame = ttk.LabelFrame(
            selection_area,
            text="已选导出会话清单",
            padding=(8, 6),
        )
        self.multi_sel_frame.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.multi_sel_frame.grid_columnconfigure(0, weight=1)

        mbar = ttk.Frame(self.multi_sel_frame)
        mbar.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        self.multi_add_btn = ttk.Button(
            mbar, text="增减会话…", command=self.open_chat_picker
        )
        self.multi_add_btn.pack(side="left", padx=(0, 6))
        self.multi_load_sched_btn = ttk.Button(
            mbar, text="载入定时列表", command=self.load_scheduled_chats_into_selection
        )
        self.multi_load_sched_btn.pack(side="left", padx=(0, 6))
        self.multi_remove_btn = ttk.Button(
            mbar, text="移除选中", command=self._remove_selected_from_multi
        )
        self.multi_remove_btn.pack(side="left", padx=(0, 6))
        self.multi_clear_btn = ttk.Button(
            mbar, text="清空多选", command=self._clear_multi_selection
        )
        self.multi_clear_btn.pack(side="left")
        ttk.Label(
            mbar,
            text="支持 Delete 键移除，重启自动记住",
            foreground=ui_theme.color("muted"),
        ).pack(side="right")

        mtree_wrap = ttk.Frame(self.multi_sel_frame)
        mtree_wrap.grid(row=1, column=0, sticky="ew")
        mtree_wrap.grid_columnconfigure(0, weight=1)
        self.multi_sel_tree = ttk.Treeview(
            mtree_wrap,
            columns=("kind", "name", "username", "status"),
            show="headings",
            selectmode="extended",
            height=4,
        )
        self.multi_sel_tree.heading("kind", text="类型")
        self.multi_sel_tree.heading("name", text="备注 / 群名称")
        self.multi_sel_tree.heading("username", text="微信 ID")
        self.multi_sel_tree.heading("status", text="历史状态")
        self.multi_sel_tree.column("kind", width=56, anchor="center", stretch=False)
        self.multi_sel_tree.column("name", width=220, anchor="w")
        self.multi_sel_tree.column("username", width=185, anchor="w")
        self.multi_sel_tree.column("status", width=190, anchor="w")
        mys = ttk.Scrollbar(mtree_wrap, orient="vertical", command=self.multi_sel_tree.yview)
        self.multi_sel_tree.configure(yscrollcommand=mys.set)
        self.multi_sel_tree.grid(row=0, column=0, sticky="ew")
        mys.grid(row=0, column=1, sticky="ns")
        self.multi_sel_tree.bind(
            "<Delete>",
            lambda _e: self._remove_selected_from_multi(from_key=True),
        )
        self.multi_sel_tree.bind(
            "<BackSpace>",
            lambda _e: self._remove_selected_from_multi(from_key=True),
        )
        self.multi_sel_frame.grid_remove()

        outrow = ttk.Frame(pad)
        outrow.grid(row=5, column=0, sticky="ew", pady=(4, 8))
        outrow.grid_columnconfigure(1, weight=1)

        ttk.Label(outrow, text="输出目录：").grid(row=0, column=0, sticky="w")
        default_out = self._settings.get("out_dir") or str(app_dir() / "exports")
        self.out_var = tk.StringVar(value=default_out)
        self.out_var.trace_add("write", lambda *_: self._schedule_history_refresh())
        ttk.Entry(outrow, textvariable=self.out_var).grid(
            row=0, column=1, sticky="ew", padx=(8, 8)
        )
        ttk.Button(outrow, text="选择", command=self.choose_out).grid(row=0, column=2)

        dbrow = ttk.Frame(pad)
        dbrow.grid(row=6, column=0, sticky="ew", pady=(0, 8))
        dbrow.grid_columnconfigure(1, weight=1)

        ttk.Label(dbrow, text="微信数据目录：").grid(row=0, column=0, sticky="w")
        self.db_dir_var = tk.StringVar(value=self._settings.get("db_dir") or "")
        ttk.Entry(dbrow, textvariable=self.db_dir_var).grid(
            row=0, column=1, sticky="ew", padx=(8, 8)
        )
        ttk.Button(dbrow, text="选择", command=self.choose_db_dir).grid(
            row=0, column=2
        )
        ttk.Label(
            dbrow,
            text="留空自动探测；点“选择”可列出本机发现的微信数据目录，也可手动浏览。",
            foreground=ui_theme.color("muted"),
        ).grid(row=1, column=1, columnspan=2, sticky="w", padx=(8, 0), pady=(2, 0))

        self.scope_panel = ExportScopePanel(pad)
        self.scope_panel.grid(row=7, column=0, sticky="ew", pady=(0, 8))

        media_row = ttk.Frame(pad)
        media_row.grid(row=8, column=0, sticky="ew", pady=(2, 2))
        ttk.Label(media_row, text="附带导出：").pack(side="left")

        self.images_var = tk.BooleanVar(value=bool(self._settings.get("images", True)))
        self.files_var = tk.BooleanVar(value=bool(self._settings.get("files", True)))
        self.voices_var = tk.BooleanVar(value=bool(self._settings.get("voices", True)))
        self.videos_var = tk.BooleanVar(value=bool(self._settings.get("videos", True)))
        self.transcribe_var = tk.BooleanVar(value=bool(self._settings.get("transcribe", True)))

        ttk.Checkbutton(
            media_row, text="图片", variable=self.images_var
        ).pack(side="left", padx=(6, 8))
        ttk.Checkbutton(
            media_row, text="文件", variable=self.files_var
        ).pack(side="left", padx=(0, 8))
        ttk.Checkbutton(
            media_row, text="语音", variable=self.voices_var
        ).pack(side="left", padx=(0, 8))
        ttk.Checkbutton(
            media_row, text="视频", variable=self.videos_var
        ).pack(side="left", padx=(0, 8))
        transcribe_cb = ttk.Checkbutton(
            media_row,
            text="语音转文字（本地）",
            variable=self.transcribe_var,
            command=self.on_transcribe_toggle,
        )
        transcribe_cb.pack(side="left", padx=(0, 8))
        _ToolTip(
            transcribe_cb,
            "使用本机离线 AI 模型把微信语音自动转成文字（不上传网络），"
            "勾选后会自动同时导出语音文件。",
        )

        asr_row = ttk.Frame(pad)
        asr_row.grid(row=9, column=0, sticky="ew", pady=(6, 2))
        asr_row.grid_columnconfigure(3, weight=1)
        ttk.Label(asr_row, text="识别模型：").grid(row=0, column=0, sticky="w")
        self._asr_id_by_label = {
            spec["display_name"]: mid for mid, spec in ASR_MODELS.items()
        }
        raw_saved_mid = (self._settings.get("asr_model") or "").strip().lower()
        saved_mid = (
            raw_saved_mid
            if raw_saved_mid in ASR_MODELS
            else default_asr_model(self._settings.get("gpu_engine_dir") or None)
        )
        self.asr_model_label_var = tk.StringVar(value=ASR_MODELS[saved_mid]["display_name"])
        self.asr_combo = ttk.Combobox(
            asr_row,
            textvariable=self.asr_model_label_var,
            values=[spec["display_name"] for spec in ASR_MODELS.values()],
            state="readonly",
            width=42,
        )
        self.asr_combo.grid(row=0, column=1, padx=(6, 10), sticky="w")
        self.asr_combo.bind("<<ComboboxSelected>>", lambda _e: self._sync_asr_controls())
        _ToolTip(
            self.asr_combo,
            "已检测到显卡引擎时默认选中 Qwen3-ASR 1.7B GPU（最准最快、支持专有词纠错）；\n"
            "未装显卡引擎的电脑自动使用 Qwen3-ASR 0.6B CPU 版。",
        )

        hotwords_lbl = ttk.Label(asr_row, text="专有词纠错：")
        hotwords_lbl.grid(row=0, column=2, sticky="w")
        self.hotwords_var = tk.StringVar(value=self._settings.get("asr_hotwords") or "")
        self.hotwords_entry = ttk.Entry(asr_row, textvariable=self.hotwords_var)
        self.hotwords_entry.grid(row=0, column=3, padx=(4, 10), sticky="ew")
        hotwords_tip = (
            "填写聊天里常出现的专业词/人名/游戏术语，用逗号隔开（如：公会战,合服,开新服）。\n"
            "可显著减少语音转文字里的同音错别字；仅 Qwen3-ASR 模型支持，留空也可以。"
        )
        _ToolTip(hotwords_lbl, hotwords_tip)
        _ToolTip(self.hotwords_entry, hotwords_tip)

        self.retranscribe_var = tk.BooleanVar(value=bool(self._settings.get("retranscribe", False)))
        retranscribe_cb = ttk.Checkbutton(
            asr_row,
            text="重新识别语音",
            variable=self.retranscribe_var,
        )
        retranscribe_cb.grid(row=0, column=4, sticky="w")
        _ToolTip(
            retranscribe_cb,
            "平时请勿勾选（默认复用已识别好的缓存，秒出结果）。\n"
            "只有刚修改了“专有词纠错”或换了识别模型、想把以前语音重听一遍时才勾选；\n"
            "在默认的「自动增量」+「覆盖旧导出」下也会自动重新识别已有语音并更新原文件。",
        )

        llm_row = ttk.Frame(pad)
        llm_row.grid(row=10, column=0, sticky="ew", pady=(4, 2))
        ttk.Label(llm_row, text="AI 阅读优化：").pack(side="left")
        self.llm_compact_var = tk.BooleanVar(value=bool(self._settings.get("llm_compact", True)))
        compact_cb = ttk.Checkbutton(
            llm_row,
            text="生成 AI 精简版 TXT",
            variable=self.llm_compact_var,
        )
        compact_cb.pack(side="left", padx=(6, 14))
        _ToolTip(
            compact_cb,
            "额外生成一个 *_for_llm_compact.txt：去掉文件路径、把语音文字直接放进对话行、"
            "合并 2 分钟内同人连发的短消息，更省字数、发给 AI 总结分析效果更好。",
        )

        split_lbl = ttk.Label(llm_row, text="长记录自动分段：")
        split_lbl.pack(side="left")
        self._split_by_label = {label: val for label, val in SPLIT_CHAR_CHOICES}
        saved_split = int(self._settings.get("split_chars") if self._settings.get("split_chars") is not None else 50000)
        init_split_label = next(
            (label for label, val in SPLIT_CHAR_CHOICES if val == saved_split),
            SPLIT_CHAR_CHOICES[0][0],
        )
        self.split_label_var = tk.StringVar(value=init_split_label)
        self.split_combo = ttk.Combobox(
            llm_row,
            textvariable=self.split_label_var,
            values=[label for label, _ in SPLIT_CHAR_CHOICES],
            state="readonly",
            width=22,
        )
        self.split_combo.pack(side="left", padx=(4, 12))
        split_tip = (
            "聊几个月的长记录容易超出 AI 上下文上限：默认“每5万字一段”会在 ai_parts/ 下按整天日期拆成多个文件并附带目录索引，\n"
            "如果记录短于 5 万字则不会多拆文件；也可按自然月拆分或选不分段。"
        )
        _ToolTip(split_lbl, split_tip)
        _ToolTip(self.split_combo, split_tip)

        self.overwrite_var = tk.BooleanVar(value=bool(self._settings.get("overwrite_existing", True)))
        overwrite_cb = ttk.Checkbutton(
            llm_row,
            text="覆盖旧导出（不留多份）",
            variable=self.overwrite_var,
        )
        overwrite_cb.pack(side="left")
        _ToolTip(
            overwrite_cb,
            "默认勾选（推荐）：\n"
            "• 选「自动增量」时，首次会自动全量建档，之后会自动查漏并把新消息、手机同步补回的历史缺失天、补齐的附件直接按时间合并回原文件（不会丢已导出的老记录）；\n"
            "• 选「强制全部重导」时，会用最新全量覆盖旧文件并自动清理遗留的 delta_*/range_* 文件夹。\n"
            "取消勾选：后续增量或全量重导会新建独立时间戳文件夹保留多份快照。",
        )

        ttk.Label(
            pad,
            text="提示：把鼠标停在选项上可查看说明；默认已开启「自动增量」（首次全量、后续仅导新增并自动查漏补缺）。",
            foreground=ui_theme.color("muted"),
        ).grid(row=11, column=0, sticky="w", pady=(2, 2))

        ttk.Separator(pad).grid(row=12, column=0, sticky="ew", pady=8)

        self.progress_bar = ttk.Progressbar(pad, mode="determinate", maximum=100)
        self.progress_bar.grid(row=13, column=0, sticky="ew", pady=(0, 6))

        status_wrap = ttk.Frame(pad)
        status_wrap.grid(row=14, column=0, sticky="nsew")
        status_wrap.grid_columnconfigure(0, weight=1)
        status_wrap.grid_rowconfigure(1, weight=1)

        health_bar = ttk.Frame(status_wrap)
        health_bar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        health_bar.grid_columnconfigure(0, weight=1)

        self.daily_health_lbl = tk.Label(
            health_bar,
            text="● 今日：正在读取持久化运行日志…",
            anchor="w",
            justify="left",
            wraplength=760,
            fg=ui_theme.color("soft"),
            font=("Microsoft YaHei UI", 9, "bold"),
        )
        self.daily_health_lbl.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        health_bar.bind(
            "<Configure>",
            lambda e: self.daily_health_lbl.configure(wraplength=max(320, e.width - 140)),
            add="+",
        )

        self.event_log_btn = ttk.Button(
            health_bar,
            text="运行历史日志…",
            command=self.open_event_log_dialog,
        )
        self.event_log_btn.grid(row=0, column=1, sticky="e")
        _ToolTip(
            self.event_log_btn,
            "查看按月持久化保存的运行历史记录（每2小时/每日定时导出结果、新增条数、手动导出与失败告警，不会随重启清空）。",
        )

        self.status = tk.Text(
            status_wrap,
            height=9,
            wrap="word",
            state="disabled",
        )
        ui_theme.style_text_widget(self.status)
        status_scroll = ttk.Scrollbar(status_wrap, orient="vertical", command=self.status.yview)
        self.status.configure(yscrollcommand=status_scroll.set)
        self.status.grid(row=1, column=0, sticky="nsew")
        status_scroll.grid(row=1, column=1, sticky="ns")

        bottom = ttk.Frame(pad)
        bottom.grid(row=15, column=0, sticky="ew", pady=(10, 0))
        bottom.grid_columnconfigure(0, weight=1)

        left_btns = ttk.Frame(bottom)
        left_btns.grid(row=0, column=0, sticky="w")

        self.help_btn = ttk.Button(
            left_btns,
            text="功能说明",
            command=self.show_feature_help,
        )
        self.help_btn.pack(side="left", padx=(0, 6))

        self.open_ai_btn = ttk.Button(
            left_btns,
            text="打开 AI 精简版",
            command=self.open_ai_file,
            state="disabled",
        )
        self.open_ai_btn.pack(side="left", padx=(0, 6))

        self.copy_ai_btn = ttk.Button(
            left_btns,
            text="复制 AI 路径",
            command=self.copy_ai_path,
            state="disabled",
        )
        self.copy_ai_btn.pack(side="left", padx=(0, 6))

        self.schedule_btn = ttk.Button(
            left_btns,
            text="定时自动导出…",
            command=self.open_schedule_dialog,
        )
        self.schedule_btn.pack(side="left")
        _ToolTip(
            self.schedule_btn,
            "设置每日固定时间或按间隔频率（每 1/2/3/4/6/8/12 小时，可独立开关）后台静默增量导出指定好友和群聊。",
        )

        self.cancel_btn = ttk.Button(
            bottom,
            text="取消导出",
            command=self.cancel_export,
            state="disabled",
        )
        self.cancel_btn.grid(row=0, column=1, sticky="e", padx=(0, 6))

        self.clear_cache_btn = ttk.Button(
            bottom,
            text="清除敏感缓存",
            command=self.clear_sensitive_cache_ui,
        )
        self.clear_cache_btn.grid(
            row=0, column=2, sticky="e", padx=(0, 6)
        )

        self.merge_btn = ttk.Button(
            bottom,
            text="合并历史与增量",
            command=self.merge_existing_chat,
        )
        self.merge_btn.grid(row=0, column=3, sticky="e", padx=(0, 6))

        self.existing_preview_btn = ttk.Button(
            bottom,
            text="预览已有聊天",
            command=self.open_existing_preview,
        )
        self.existing_preview_btn.grid(
            row=0, column=4, sticky="e", padx=(0, 6)
        )
        self.preview_btn = ttk.Button(
            bottom,
            text="打开聊天预览",
            command=self.open_preview,
            state="disabled",
        )
        self.preview_btn.grid(row=0, column=5, sticky="e", padx=(0, 6))

        self.open_btn = ttk.Button(
            bottom,
            text="打开导出文件夹",
            command=self.open_output,
            state="disabled",
        )
        self.open_btn.grid(row=0, column=6, sticky="e")

        # 启动时只自动清理本项目自己的失效残留。
        # 不自动碰旧版共享的 %TEMP%\wechatauto_db。
        startup_cache_report = clear_current_sensitive_cache()
        removed = startup_cache_report.get("removed") or []
        failed = startup_cache_report.get("failed") or []
        if removed:
            self.log(
                f"已自动清理上次异常退出留下的敏感临时缓存：{len(removed)} 个目录。"
            )
        if failed:
            self.log(
                "检测到敏感临时缓存残留，但自动清理失败。"
                "可在确认没有导出任务运行后使用‘清除敏感缓存’重试。"
            )
        if removed or failed:
            self._record_event(
                category="cache_cleanup",
                action="startup_auto_cleanup",
                status="warning" if failed else "ok",
                summary=(
                    f"启动自动清理敏感缓存：清理 {len(removed)} 项，失败 {len(failed)} 项"
                    if failed
                    else f"启动自动清理上次遗留敏感临时缓存 {len(removed)} 项"
                ),
                metrics={"removed_count": len(removed), "failed_count": len(failed)},
                error="; ".join(
                    f"{x.get('path')}: {x.get('error')}" for x in failed[:5]
                ) if failed else "",
            )

        self._recent_chats = list(self._settings.get("recent_chats") or [])
        self._history_records: list[dict] = []
        self._history_by_name: dict[str, dict] = {}
        self._history_by_username: dict[str, dict] = {}
        self._recent_by_name: dict[str, dict] = {}
        self._history_refresh_job = None
        self._seen_schedule_keys: set[tuple[str, str, str]] = set()
        self._schedule_files_sig: tuple[int, int, int] | None = None
        self._schedule_test_running: bool = False
        self._export_started_at: float | None = None
        self._export_context: dict = {}

        self._install_exception_logging()
        self._sync_asr_controls()
        self._refresh_schedule_button()
        self._load_initial_schedule_logs()
        self._refresh_daily_health_banner()
        self._refresh_history_and_combo()
        saved_multi = list(self._settings.get("last_selected_chats") or [])
        if len(saved_multi) > 1:
            self._set_selected_contacts(saved_multi)
        self._refresh_wechat_status()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        saved_main_bounds = (self._settings.get("window_bounds") or {}).get("main")
        # First launch only (no saved bounds): grow the default size so the
        # themed controls aren't clipped. Saved window sizes are restored
        # exactly as before, and classic mode keeps the original default.
        default_w, default_h = 960, 880
        if ui_theme.current_mode() != "classic":
            default_w, default_h = ui_theme.fit_size_to_content(
                pad, default_w, default_h, max_size=(1120, 980)
            )
        place_main_window(
            self,
            default_width=default_w,
            default_height=default_h,
            saved_bounds=saved_main_bounds,
            min_size=(860, 760),
        )
        self.entry.focus_set()
        self.after(100, self.poll_queue)
        self.after(5000, self._poll_wechat_status)

    def _selected_asr_model_id(self) -> str:
        label = self.asr_model_label_var.get()
        return self._asr_id_by_label.get(label, DEFAULT_ASR_MODEL)

    def _selected_split_chars(self) -> int:
        val = self._split_by_label.get(self.split_label_var.get(), 50000)
        return int(val)

    def _sync_asr_controls(self):
        mid = self._selected_asr_model_id()
        supports_hw = ASR_MODELS[mid]["supports_hotwords"]
        self.hotwords_entry.configure(state="normal" if supports_hw else "disabled")

    def _refresh_wechat_status(self):
        try:
            running = is_wechat_running()
        except Exception:
            running = False
        if running:
            self.wechat_status_lbl.configure(
                text="● 已检测到 Windows 微信正在运行，随时可以导出。",
                fg=ui_theme.color("ok"),
            )
        else:
            self.wechat_status_lbl.configure(
                text="⚠ 未检测到正在运行的 Windows 微信：请先登录并保持微信在后台运行。",
                fg=ui_theme.color("warn"),
            )

    def _poll_wechat_status(self):
        self._refresh_wechat_status()
        self._poll_schedule_logs()
        self.after(5000, self._poll_wechat_status)

    def _schedule_history_refresh(self):
        if self._history_refresh_job is not None:
            try:
                self.after_cancel(self._history_refresh_job)
            except Exception:
                pass
        self._history_refresh_job = self.after(150, self._refresh_history_and_combo)

    def _current_history_record(self) -> dict | None:
        name = self.name_var.get().strip()
        if not name:
            return None
        return self._history_by_name.get(name.casefold())

    def _resolve_current_ai_target(self) -> Path | None:
        rec = self._current_history_record()
        if rec:
            for k in ("ai_index_path", "compact_txt_path", "txt_path"):
                p = rec.get(k)
                if p and Path(p).is_file():
                    return Path(p)
        if self.last_result:
            chunks = self.last_result.get("chunk_files") or []
            if chunks:
                idx_p = Path(chunks[0]).parent / "00_索引_发给AI先看这个.md"
                if idx_p.is_file():
                    return idx_p
            for k in ("compact_txt", "txt"):
                p = self.last_result.get(k)
                if p and Path(p).is_file():
                    return Path(p)
        return None

    def _refresh_history_and_combo(self):
        self._history_refresh_job = None
        out_root = Path(self.out_var.get().strip() or str(app_dir() / "exports"))
        records = list_export_history(out_root)
        self._history_records = records
        self._history_by_name = {}
        self._history_by_username = {}
        for rec in records:
            cname = str(rec.get("chat_name") or "").strip()
            if cname:
                self._history_by_name.setdefault(cname.casefold(), rec)
            uname = str(rec.get("username") or "").strip()
            if uname:
                self._history_by_username.setdefault(uname, rec)

        self._recent_by_name = {}
        combo_values: list[str] = []
        seen: set[str] = set()
        for item in self._recent_chats:
            n = str(item.get("name") or "").strip()
            if not n:
                continue
            self._recent_by_name.setdefault(n.casefold(), item)
            if n.casefold() not in seen:
                seen.add(n.casefold())
                combo_values.append(n)
        for rec in records:
            n = str(rec.get("chat_name") or "").strip()
            if n and n.casefold() not in seen:
                seen.add(n.casefold())
                combo_values.append(n)
        self.entry.configure(values=combo_values)
        self._update_current_history_banner()

    def _set_selected_contacts(self, contacts: list[dict]):
        deduped: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for raw in contacts or []:
            if not isinstance(raw, dict):
                continue
            uname = str(raw.get("username") or "").strip()
            name = str(raw.get("name") or uname).strip()
            if not name and not uname:
                continue
            key = ("u", uname) if uname else ("n", name.casefold())
            if key in seen:
                continue
            seen.add(key)
            deduped.append({
                "name": name or uname,
                "username": uname,
                "is_group": bool(raw.get("is_group")) or uname.endswith("@chatroom"),
            })

        self.selected_contacts = deduped
        if not deduped:
            self.selected_contact = None
            self.export_btn.configure(text="导出当前会话")
        elif len(deduped) == 1:
            self.selected_contact = deduped[0]
            self.export_btn.configure(text="导出当前会话")
            self._suppress_name_reset = True
            try:
                self.name_var.set(deduped[0]["name"])
            finally:
                self._suppress_name_reset = False
        else:
            self.selected_contact = None
            preview_names = "、".join(c["name"] for c in deduped[:3])
            suffix = "等" if len(deduped) > 3 else ""
            self.export_btn.configure(text=f"导出选中会话 ({len(deduped)})")
            self._suppress_name_reset = True
            try:
                self.name_var.set(f"{preview_names}{suffix}（共 {len(deduped)} 个会话）")
            finally:
                self._suppress_name_reset = False
        self._update_current_history_banner()

    def _selected_identity_keys(self) -> set[tuple[str, str]]:
        keys: set[tuple[str, str]] = set()
        for item in self.selected_contacts:
            uname = str(item.get("username") or "").strip()
            name = str(item.get("name") or "").strip()
            if uname:
                keys.add(("u", uname))
            if name:
                keys.add(("n", name))
                keys.add(("n", name.casefold()))
        if not keys and self.selected_contact:
            uname = str(self.selected_contact.get("username") or "").strip()
            name = str(self.selected_contact.get("name") or "").strip()
            if uname:
                keys.add(("u", uname))
            if name:
                keys.add(("n", name))
                keys.add(("n", name.casefold()))
        if not keys:
            typed = self.name_var.get().strip()
            if typed:
                keys.add(("n", typed))
                keys.add(("n", typed.casefold()))
        return keys

    def _history_record_for_contact(self, item: dict) -> dict | None:
        uname = str(item.get("username") or "").strip()
        if uname and uname in self._history_by_username:
            return self._history_by_username[uname]
        cname = str(item.get("name") or "").strip()
        if cname:
            return self._history_by_name.get(cname.casefold())
        return None

    def _refresh_multi_sel_panel(self):
        for iid in self.multi_sel_tree.get_children():
            self.multi_sel_tree.delete(iid)
        if len(self.selected_contacts) <= 1:
            self.multi_sel_frame.grid_remove()
            return
        self.multi_sel_frame.configure(
            text=f"已选导出会话清单（共 {len(self.selected_contacts)} 个，按顺序批量导出）"
        )
        for idx, item in enumerate(self.selected_contacts):
            kind = "群聊" if item.get("is_group") else "私聊"
            name = item.get("name") or item.get("username") or ""
            uname = item.get("username") or "—"
            rec = self._history_record_for_contact(item)
            if rec:
                last_t = str(rec.get("last_time_text") or "").strip()
                hist_str = f"已导至 {last_t}" if last_t else "已导出"
            else:
                hist_str = "首次全量建档"
            self.multi_sel_tree.insert(
                "",
                "end",
                iid=str(idx),
                values=(kind, name, uname, hist_str),
            )
        self.multi_sel_frame.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))

    def _remove_selected_from_multi(self, from_key: bool = False):
        sel = sorted((int(i) for i in self.multi_sel_tree.selection()), reverse=True)
        if not sel:
            if not from_key:
                messagebox.showinfo(APP_TITLE, "请先在清单中选中要移除的会话。", parent=self)
            return
        remove_set = set(sel)
        remaining = [
            item for idx, item in enumerate(self.selected_contacts) if idx not in remove_set
        ]
        self._set_selected_contacts(remaining)
        if not remaining:
            self._suppress_name_reset = True
            try:
                self.name_var.set("")
            finally:
                self._suppress_name_reset = False
        self._save_current_settings()

    def _clear_multi_selection(self):
        self._set_selected_contacts([])
        self._suppress_name_reset = True
        try:
            self.name_var.set("")
        finally:
            self._suppress_name_reset = False
        self._save_current_settings()
        self.log("已清空多选会话列表。")

    def load_scheduled_chats_into_selection(self):
        cfg = load_schedule()
        chats = list(cfg.get("chats") or [])
        if not chats:
            messagebox.showinfo(
                APP_TITLE,
                "定时导出列表目前为空。\n\n请先点左下角「定时自动导出…」添加好友或群聊。",
                parent=self,
            )
            return
        self._set_selected_contacts(chats)
        self._save_current_settings()
        self.log(f"已载入定时导出列表中的 {len(self.selected_contacts)} 个会话。")

    def _update_current_history_banner(self):
        self._refresh_multi_sel_panel()
        if len(self.selected_contacts) > 1:
            names = "、".join(c["name"] for c in self.selected_contacts[:4])
            more = " 等" if len(self.selected_contacts) > 4 else ""
            self.history_status_label.configure(
                text=f"已多选 {len(self.selected_contacts)} 个会话：{names}{more}（点「导出选中会话」一起导出，或在「定时自动导出…」一键加入定时）",
                foreground=ui_theme.color("accent"),
            )
            self.scope_panel.set_incremental_hint(None)
            ai_state = "disabled"
            self.open_ai_btn.configure(state=ai_state)
            self.copy_ai_btn.configure(state=ai_state)
            return

        name = self.name_var.get().strip()
        if not name:
            self.history_status_label.configure(
                text=f"历史记录：当前目录共 {len(self._history_records)} 条导出记录（下拉“好友/群聊”或点“导出记录…”可快速选择）。",
                foreground=ui_theme.color("secondary"),
            )
            self.scope_panel.set_incremental_hint(None)
        else:
            rec = self._current_history_record()
            est = estimate_incremental_window(rec)
            if est["has_history"]:
                self.history_status_label.configure(
                    text=f"历史记录：{est['summary_text']} ｜ 自动增量预计：{est['range_short']}",
                    foreground=ui_theme.color("accent"),
                )
            else:
                self.history_status_label.configure(
                    text=f"历史记录：尚未导出过“{name}”（首次将导出全部记录并建立增量断点）",
                    foreground=ui_theme.color("muted"),
                )
            self.scope_panel.set_incremental_hint(est["incremental_hint"])

        ai_target = self._resolve_current_ai_target()
        ai_state = "normal" if ai_target is not None else "disabled"
        self.open_ai_btn.configure(state=ai_state)
        self.copy_ai_btn.configure(state=ai_state)

    def _on_recent_combo_selected(self, _event=None):
        name = self.name_var.get().strip()
        key = name.casefold()
        rec = self._history_by_name.get(key)
        recent = self._recent_by_name.get(key)
        if recent and recent.get("username"):
            self.selected_contact = dict(recent)
            self.selected_contacts = [dict(recent)]
        elif rec and rec.get("username"):
            item = {
                "name": rec.get("chat_name") or name,
                "username": rec["username"],
                "is_group": bool(rec.get("is_group")),
            }
            self.selected_contact = item
            self.selected_contacts = [dict(item)]
        else:
            self.selected_contacts = []
        self.export_btn.configure(text="导出当前会话")
        self._update_current_history_banner()

    def _on_name_edited(self, *_args):
        if not self._suppress_name_reset:
            self.selected_contact = None
            self.selected_contacts = []
            self.export_btn.configure(text="导出当前会话")
        self._update_current_history_banner()

    def _remember_chat(self, name: str, username: str = "", is_group: bool = False):
        self._recent_chats = record_recent_chat(
            self._recent_chats,
            name=name,
            username=username,
            is_group=is_group,
        )
        self._save_current_settings()

    def _save_current_settings(self):
        try:
            bounds = dict(self._settings.get("window_bounds") or {})
            main_b = capture_window_bounds(self)
            if main_b is not None:
                bounds["main"] = main_b
            self._settings["window_bounds"] = bounds
            save_settings({
                "out_dir": self.out_var.get().strip(),
                "db_dir": self.db_dir_var.get().strip(),
                "last_chat_name": "" if len(self.selected_contacts) > 1 else self.name_var.get().strip(),
                "last_selected_chats": list(self.selected_contacts) if len(self.selected_contacts) > 1 else [],
                "images": self.images_var.get(),
                "files": self.files_var.get(),
                "voices": self.voices_var.get(),
                "videos": self.videos_var.get(),
                "transcribe": self.transcribe_var.get(),
                "asr_model": self._selected_asr_model_id(),
                "asr_hotwords": self.hotwords_var.get().strip(),
                "gpu_engine_dir": self._settings.get("gpu_engine_dir") or "",
                "retranscribe": self.retranscribe_var.get(),
                "llm_compact": self.llm_compact_var.get(),
                "split_chars": self._selected_split_chars(),
                "overwrite_existing": self.overwrite_var.get(),
                "recent_chats": self._recent_chats,
                "window_bounds": bounds,
            })
        except Exception:
            pass

    def _on_close(self):
        self._save_current_settings()
        if self.cancel_event is not None:
            self.cancel_event.set()
        try:
            close_all_active_gpu_recognizers(force=True)
        except Exception:
            pass
        self.destroy()

    def on_transcribe_toggle(self):
        if self.transcribe_var.get():
            self.voices_var.set(True)

    def _open_local_path(self, path: Path):
        dlg_parent, _ = resolve_active_modal_parent(self)
        if not path.exists():
            messagebox.showwarning(APP_TITLE, f"路径不存在：\n{path}", parent=dlg_parent)
            return
        try:
            os.startfile(str(path))
        except Exception as exc:
            messagebox.showerror(APP_TITLE, f"无法打开：\n{exc}", parent=dlg_parent)

    def open_ai_file(self):
        target = self._resolve_current_ai_target()
        if target is None:
            messagebox.showinfo(APP_TITLE, "当前还没有可打开的 AI 精简版/导出文件。", parent=self)
            return
        self._open_local_path(target)

    def copy_ai_path(self):
        target = self._resolve_current_ai_target()
        if target is None:
            messagebox.showinfo(APP_TITLE, "当前还没有可复制的 AI 精简版/导出路径。", parent=self)
            return
        # Prefer folder when ai_parts index exists so user can drag files easily, or copy exact file path.
        path_str = str(target)
        self.clipboard_clear()
        self.clipboard_append(path_str)
        self.update()
        self.log(f"已复制 AI 文件路径到剪贴板：{path_str}")
        messagebox.showinfo(
            APP_TITLE,
            f"已复制到剪贴板，可直接粘贴给 AI：\n\n{path_str}",
            parent=self,
        )

    def open_export_history(self):
        self._refresh_history_and_combo()
        if not self._history_records:
            messagebox.showinfo(
                APP_TITLE,
                "当前输出目录下还没有发现任何历史导出记录。\n\n可以先导出一位好友试试。",
                parent=self,
            )
            return
        out_root = Path(self.out_var.get().strip() or str(app_dir() / "exports"))
        dlg = _ExportHistoryDialog(
            self,
            self._history_records,
            on_preview=lambda jp, **kw: open_chat_preview(self, jp, **kw),
            on_open_path=self._open_local_path,
            existing_keys=self._selected_identity_keys(),
            out_root=out_root,
            on_reload_records=lambda: list_export_history(out_root),
            on_changed=self._refresh_history_and_combo,
        )
        self.wait_window(dlg)
        selected_recs = list(getattr(dlg, "selected_records", None) or [])
        if not selected_recs and dlg.selected_for_incremental is not None:
            selected_recs = [dlg.selected_for_incremental]
        if selected_recs:
            contacts: list[dict] = []
            for rec in selected_recs:
                cname = rec.get("chat_name") or rec.get("username") or ""
                contacts.append({
                    "name": cname,
                    "username": rec.get("username") or "",
                    "is_group": bool(rec.get("is_group")),
                })
            self._set_selected_contacts(contacts)
            if len(contacts) == 1 and not contacts[0]["username"]:
                self.selected_contact = None
                self.selected_contacts = []
            self.scope_panel.set_mode("incremental")
            for c in reversed(contacts):
                self._recent_chats = record_recent_chat(
                    self._recent_chats,
                    name=c["name"],
                    username=c["username"],
                    is_group=c["is_group"],
                )
            self._save_current_settings()
            self._refresh_history_and_combo()
            if len(contacts) == 1:
                self.log(
                    f"已从导出记录选中「{contacts[0]['name']}」并保持「自动增量」，点击「导出当前会话」即可续导新增。"
                )
            else:
                names = "、".join(c["name"] for c in contacts[:5])
                more = " 等" if len(contacts) > 5 else ""
                self.log(
                    f"已从导出记录多选 {len(contacts)} 个会话（{names}{more}）并保持「自动增量」，点击「导出选中会话 ({len(contacts)})」即可批量续导。"
                )

    def show_feature_help(self):
        messagebox.showinfo(
            "功能说明",
            "1. 好友快速选择、多选与导出记录：\n"
            "   点「选择会话(多选)…」或「导出记录…」均可勾选多个好友/群聊一起导出（支持一键勾选/载入定时列表）；多选后主界面会显示已选会话清单并自动记忆。\n\n"
            "2. 双模式定时自动导出：\n"
            "   支持「每日固定时间」与「按频率间隔（每 1/2/3/4/6/8/12 小时）」独立开关；消息库无变化时自动快速跳过并折叠空转日志。\n\n"
            "3. 自动增量（默认）：\n"
            "   未导出过的会话首次自动拉取全部历史并记住断点；再次导出只抓新消息、手机同步补回的缺失天数及未缓存附件，直接合并更新回原 chat_full_for_llm.* 文件；界面会预估本次日期范围。\n\n"
            "4. 专有词纠错（仅 Qwen3-ASR 支持）：\n"
            "   填聊天里常出现的行业词/人名/游戏词，用逗号隔开（例如：公会战,合服,开新服），能明显减少语音转文字的同音错别字；不需要可留空。\n\n"
            "5. 重新识别语音：\n"
            "   平时不勾选（会直接复用历史缓存，几秒完成）；只有改了专有词或换了识别模型，想把旧语音重听一遍时才勾选。\n\n"
            "6. 生成 AI 精简版 TXT & 长记录自动分段：\n"
            "   默认已为您开启 AI 最佳实践：输出更省字数的 *_for_llm_compact.txt，并在超出 5 万字时在 ai_parts/ 下按整天日期自动拆分并生成「00_索引_发给AI先看这个.md」。\n\n"
            "7. 覆盖旧导出（不留多份）：\n"
            "   默认勾选。重导全部时会在新结果写入成功后清理旧的 delta_*/range_* 残留；取消勾选则每次新建独立文件夹保存多份快照。",
            parent=self,
        )

    def open_chat_picker(self):
        if not is_wechat_running():
            self._warn_wechat_not_running()
            return
        self.pick_chat_btn.configure(state="disabled")
        self.log("正在加载本机可导出的微信会话列表…")
        db_dir = self.db_dir_var.get().strip() or None
        threading.Thread(
            target=self._load_chats_worker,
            args=(db_dir,),
            daemon=True,
        ).start()

    def _load_chats_worker(self, db_dir):
        try:
            chats = list_available_chats(
                db_dir=db_dir,
                progress=lambda m: self.q.put(("log", m)),
            )
            self.q.put(("chats_loaded", chats))
        except Exception as exc:
            self.q.put(("chats_error", f"{type(exc).__name__}: {exc}"))

    def _refresh_schedule_button(self):
        try:
            cfg = load_schedule()
            self.schedule_btn.configure(text=format_schedule_button_label(cfg))
        except Exception:
            pass

    @staticmethod
    def _schedule_entry_key(entry: dict) -> tuple[str, str, str]:
        return (
            str(entry.get("run_at") or "").strip(),
            str(entry.get("status") or "").strip(),
            str(entry.get("summary") or "").strip(),
        )

    @staticmethod
    def _current_schedule_files_sig() -> tuple[int, int, int]:
        def _mtime_ns(p: Path) -> int:
            try:
                return p.stat().st_mtime_ns if p.is_file() else 0
            except OSError:
                return 0
        latest_hist = 0
        try:
            hdir = event_log_dir()
            if hdir.is_dir():
                for hp in hdir.glob("events-*.jsonl"):
                    latest_hist = max(latest_hist, _mtime_ns(hp))
        except OSError:
            pass
        return (_mtime_ns(schedule_config_path()), _mtime_ns(schedule_log_path()), latest_hist)

    def _record_event(self, **kwargs):
        try:
            append_event(**kwargs)
            self._refresh_daily_health_banner()
        except Exception:
            pass

    def _refresh_daily_health_banner(self):
        try:
            recent = read_events(days=2)
            info = summarize_events(recent)
            self.daily_health_lbl.configure(
                text=info["headline"],
                fg=ui_theme.color("error") if info["has_alert"] else (ui_theme.color("ok") if (info["scheduled_total"] or info["manual_total"]) else ui_theme.color("soft")),
            )
        except Exception:
            pass

    def open_event_log_dialog(self):
        dlg = EventLogDialog(self)
        self.wait_window(dlg)
        self._refresh_daily_health_banner()

    def open_attachment_triage(
        self,
        initial_chat_dir: Path | str | None = None,
        *,
        wait: bool = True,
    ):
        out_root = Path(self.out_var.get().strip() or str(app_dir() / "exports"))
        target_dir = initial_chat_dir
        if target_dir is None:
            rec = self._current_history_record()
            if rec and rec.get("chat_dir"):
                target_dir = rec["chat_dir"]
        dlg = open_triage_dialog(
            self,
            out_root,
            initial_chat_dir=target_dir,
            on_changed=self._refresh_history_and_combo,
            on_open_preview=lambda jp, **kw: open_chat_preview(self, jp, **kw),
            on_open_path=self._open_local_path,
            modal=wait,
        )
        if wait:
            self.wait_window(dlg)
        return dlg

    def _show_export_complete_prompt(
        self,
        title: str,
        message: str,
        *,
        has_pending_attachments: bool = False,
        initial_chat_dir: Path | str | None = None,
        is_warning: bool = False,
    ) -> None:
        if has_pending_attachments:
            should_open = messagebox.askyesno(
                title,
                f"{message}\n\n是否立即打开「待补附件管理」查看上下文或一键忽略/补齐？",
                icon="warning" if is_warning else "info",
                parent=self,
            )
            if should_open:
                self.open_attachment_triage(initial_chat_dir=initial_chat_dir)
            return
        if is_warning:
            messagebox.showwarning(title, message, parent=self)
        else:
            messagebox.showinfo(title, message, parent=self)

    def _install_exception_logging(self):
        orig_tk_handler = self.report_callback_exception
        orig_sys_hook = sys.excepthook
        orig_thread_hook = getattr(threading, "excepthook", None)

        def _tk_exc(exc, val, tb):
            try:
                append_event(
                    category="app_error",
                    action="ui_callback",
                    source="gui",
                    status="error",
                    summary=f"界面操作未捕获异常：{type(val).__name__}: {val}",
                    error=f"{type(val).__name__}: {val}",
                )
            except Exception:
                pass
            orig_tk_handler(exc, val, tb)

        def _sys_exc(exc, val, tb):
            try:
                append_event(
                    category="app_error",
                    action="unhandled_exception",
                    source="gui",
                    status="error",
                    summary=f"程序未捕获异常：{type(val).__name__}: {val}",
                    error=f"{type(val).__name__}: {val}",
                )
            except Exception:
                pass
            orig_sys_hook(exc, val, tb)

        self.report_callback_exception = _tk_exc
        sys.excepthook = _sys_exc
        if orig_thread_hook is not None:
            def _thread_exc(args):
                try:
                    append_event(
                        category="app_error",
                        action="thread_exception",
                        source="gui",
                        status="error",
                        summary=f"后台线程未捕获异常：{type(args.exc_value).__name__}: {args.exc_value}",
                        error=f"{type(args.exc_value).__name__}: {args.exc_value}",
                    )
                except Exception:
                    pass
                orig_thread_hook(args)
            threading.excepthook = _thread_exc

    def _load_initial_schedule_logs(self):
        try:
            self._schedule_files_sig = self._current_schedule_files_sig()
            cfg = load_schedule()
            runs = read_recent_schedule_runs(max_runs=10)
            enabled = bool(cfg.get("enabled"))
            target_cnt = len(cfg.get("chats") or [])
            time_str = str(cfg.get("time") or "22:00")

            if enabled:
                desc = describe_schedule_triggers(cfg)
                if runs:
                    self.log(
                        f"[定时导出] 已开启（{desc}）：自动增量导出 {target_cnt} 个会话"
                        f"（最近 {len(runs)} 条运行记录）："
                    )
                else:
                    self.log(
                        f"[定时导出] 已开启（{desc}）：自动增量导出 {target_cnt} 个会话，尚无运行记录。"
                    )
            elif runs:
                self.log(f"[定时导出] 当前未开启，最近 {len(runs)} 条历史定时记录：")

            for entry in runs:
                self._seen_schedule_keys.add(self._schedule_entry_key(entry))
                for line in format_schedule_run_lines(entry):
                    self.log(line)
        except Exception:
            pass

    def _mark_schedule_logs_seen(self):
        try:
            self._schedule_files_sig = self._current_schedule_files_sig()
            for entry in read_recent_schedule_runs(max_runs=30):
                self._seen_schedule_keys.add(self._schedule_entry_key(entry))
        except Exception:
            pass

    def _on_schedule_test_state_change(self, running: bool):
        self._schedule_test_running = bool(running)
        if not running:
            self._mark_schedule_logs_seen()
            self._refresh_schedule_button()
            self._refresh_history_and_combo()
            self._refresh_daily_health_banner()

    def _poll_schedule_logs(self):
        if self._schedule_test_running:
            return
        try:
            sig = self._current_schedule_files_sig()
            if sig == self._schedule_files_sig:
                return
            self._schedule_files_sig = sig
            self._refresh_daily_health_banner()
            runs = read_recent_schedule_runs(max_runs=10)
            new_entries = []
            for entry in runs:
                key = self._schedule_entry_key(entry)
                if key not in self._seen_schedule_keys:
                    self._seen_schedule_keys.add(key)
                    new_entries.append(entry)
            if new_entries:
                for entry in new_entries:
                    for line in format_schedule_run_lines(entry):
                        self.log(line)
                self._refresh_schedule_button()
                self._refresh_history_and_combo()
        except Exception:
            pass

    def open_schedule_dialog(self):
        self._save_current_settings()
        dlg = ScheduleDialog(
            self,
            db_dir_getter=lambda: self.db_dir_var.get(),
            current_contact_getter=lambda: self.selected_contact,
            current_contacts_getter=lambda: list(self.selected_contacts),
            current_name_getter=lambda: self.name_var.get(),
            log_fn=self.log,
            on_saved=self._refresh_schedule_button,
            on_run_state_change=self._on_schedule_test_state_change,
        )
        self.wait_window(dlg)
        self._refresh_schedule_button()
        self._refresh_daily_health_banner()

    def cancel_export(self):
        if self.cancel_event is not None and not self.cancel_event.is_set():
            self.cancel_event.set()
            self.cancel_btn.configure(state="disabled")
            self.log("正在取消导出，等待当前步骤安全收尾…")

    def merge_existing_chat(self):
        initial_dir = Path(self.out_var.get().strip() or str(app_dir() / "exports"))
        if not initial_dir.is_dir():
            initial_dir = app_dir()
        folder = filedialog.askdirectory(
            parent=self,
            title="选择包含全量与 delta_* 增量的聊天目录",
            initialdir=str(initial_dir),
        )
        if not folder:
            return
        try:
            res = merge_chat_exports_dir(
                folder,
                llm_compact=True,
                split_chars=self._selected_split_chars(),
            )
        except Exception as exc:
            self._record_event(
                category="merge_export",
                action="merge_dir",
                source="gui",
                status="error",
                summary=f"合并历史与增量失败：{Path(folder).name}",
                output_dir=str(folder),
                error=f"{type(exc).__name__}: {exc}",
            )
            messagebox.showerror(APP_TITLE, f"合并失败：\n\n{exc}", parent=self)
            return
        self.last_output = res["output_dir"]
        self.open_btn.configure(state="normal")
        self.log(f"合并完成：{res['source_count']} 个批次 -> {res['message_count']} 条消息")
        self._record_event(
            category="merge_export",
            action="merge_dir",
            source="gui",
            status="ok",
            summary=f"合并完成：{res['chat_name']}（{res['source_count']} 批次 -> {res['message_count']} 条消息）",
            metrics={
                "source_batches": int(res.get("source_count") or 0),
                "total_messages": int(res.get("message_count") or 0),
            },
            output_dir=str(res.get("output_dir") or folder),
        )
        messagebox.showinfo(
            APP_TITLE,
            f"合并完成。\n\n"
            f"会话：{res['chat_name']}\n"
            f"来源批次：{res['source_count']}\n"
            f"去重后消息数：{res['message_count']}\n\n"
            f"已生成 chat_merged_for_llm.* 与精简版。",
            parent=self,
        )

    def clear_sensitive_cache_ui(self):
        confirmed = messagebox.askyesno(
            APP_TITLE,
            "将清除本工具可能留下的敏感临时缓存，包括：\n\n"
            "1. v1.3.4 当前版本的一次性临时工作目录；\n"
            "2. v1.3.3 及更早版本 / wechatauto-replica 默认保存在 "
            "%TEMP%\\wechatauto_db 下的数据库密钥、图片密钥和解密数据库缓存。\n\n"
            "这不会删除微信原始聊天数据库，也不会删除已经导出的聊天结果。\n\n"
            "如果还有其他程序正在使用 wechatauto-replica，请先关闭它们。\n\n"
            "确定继续吗？",
            parent=self,
        )
        if not confirmed:
            return

        self.export_btn.configure(state="disabled")
        self.export_all_btn.configure(state="disabled")
        self.clear_cache_btn.configure(state="disabled")
        self.log("")
        self.log("正在清除敏感临时缓存…")
        threading.Thread(
            target=self.clear_sensitive_cache_worker,
            daemon=True,
        ).start()

    def clear_sensitive_cache_worker(self):
        try:
            report = clear_sensitive_cache()
            self.q.put(("cache_cleared", report))
        except Exception as exc:
            self.q.put((
                "cache_clear_error",
                f"{type(exc).__name__}: {exc}",
            ))

    def choose_db_dir(self):
        self.log("正在查找本机微信数据目录……")
        try:
            path = choose_wechat_data_dir(
                self,
                current=self.db_dir_var.get().strip() or None,
            )
        except Exception as exc:
            self.log(f"查找微信数据目录失败：{type(exc).__name__}: {exc}")
            path = filedialog.askdirectory(
                parent=self,
                initialdir=self.db_dir_var.get() or str(Path.home()),
            )
        if path:
            self.db_dir_var.set(path)
            self.log(f"已选择微信数据目录：{path}")

    def choose_out(self):
        path = filedialog.askdirectory(
            parent=self,
            initialdir=self.out_var.get() or str(app_dir()),
        )
        if path:
            self.out_var.set(path)

    def log(self, msg):
        self.status.configure(state="normal")
        self.status.insert("end", str(msg) + "\n")
        self.status.see("end")
        self.status.configure(state="disabled")

    def _set_export_buttons(self, state):
        self.export_btn.configure(state=state)
        self.export_all_btn.configure(state=state)

    def _warn_wechat_not_running(self):
        self.log("未检测到正在运行的 Windows 微信。")
        messagebox.showwarning(
            APP_TITLE,
            "未检测到正在运行的 Windows 微信。\n\n"
            "请先启动并登录微信，保持微信在后台运行，然后重新开始导出。",
            parent=self,
        )

    def _check_media_ready(self, transcribe_voices):
        if self.voices_var.get():
            ok, reason = rust_silk_status()
            if not ok:
                install_now = messagebox.askyesno(
                    APP_TITLE,
                    "当前没有找到 rust-silk 语音解码器。\n\n"
                    "微信语音需要它才能从 SILK 转成 WAV；"
                    "本地语音转文字也需要先得到 WAV。\n\n"
                    "程序会从 rust-silk 官方 GitHub Release 下载固定的 v0.1.3，"
                    "并在安装前校验 SHA-256。\n\n"
                    "现在下载并安装吗？",
                    parent=self,
                )
                if install_now:
                    self._set_export_buttons("disabled")
                    self.log("")
                    self.log("开始安装 rust-silk 语音解码器…")
                    threading.Thread(
                        target=self.install_rust_silk_worker,
                        daemon=True,
                    ).start()
                    return False
                if transcribe_voices:
                    messagebox.showwarning(
                        APP_TITLE,
                        "未安装 rust-silk，无法把 SILK 转成 WAV，"
                        "因此不能继续本地语音转文字。",
                        parent=self,
                    )
                    return False

        if transcribe_voices:
            asr_model = self._selected_asr_model_id()
            spec = ASR_MODELS[asr_model]
            gpu_dir = self._settings.get("gpu_engine_dir") or None
            ok, reason = local_asr_status(asr_model, gpu_engine_dir=gpu_dir)
            if not ok:
                if spec.get("backend") == "gpu_worker":
                    fallback = messagebox.askyesno(
                        APP_TITLE,
                        f"外接 GPU 引擎暂未就绪：\n{reason}\n\n"
                        "是否改用内置 CPU 版「Qwen3-ASR 0.6B」继续本次导出？",
                        parent=self,
                    )
                    if fallback:
                        self._record_event(
                            category="asr_event",
                            action="gpu_fallback_cpu",
                            source="gui",
                            status="warning",
                            summary="外接 GPU 语音引擎未就绪，已切换为内置 CPU 版 Qwen3-ASR 0.6B",
                            error=str(reason),
                        )
                        self.asr_model_label_var.set(ASR_MODELS["qwen3_asr"]["display_name"])
                        self._sync_asr_controls()
                        asr_model = "qwen3_asr"
                        spec = ASR_MODELS[asr_model]
                        ok, reason = local_asr_status(asr_model)
                        if ok:
                            return True
                    else:
                        return False
                if reason.startswith("本地语音识别运行库不可用"):
                    messagebox.showerror(
                        APP_TITLE,
                        "当前程序缺少本地语音识别运行库。\n\n"
                        "如果你使用的是 GitHub 发布的 Windows 版，请重新下载最新构建；"
                        "如果从源码运行，请先安装 requirements.txt。\n\n"
                        f"详细信息：{reason}",
                        parent=self,
                    )
                    return False

                install_now = messagebox.askyesno(
                    APP_TITLE,
                    f"本地语音识别模型「{spec['short_name']}」还没有安装。\n\n"
                    f"需要从 sherpa-onnx 官方 GitHub Release 下载 {spec['size_hint']} 的模型。\n"
                    "模型只下载一次，之后识别在本机完成，不上传聊天语音。\n\n"
                    "现在下载并安装吗？",
                    parent=self,
                )
                if install_now:
                    self._set_export_buttons("disabled")
                    self.log("")
                    self.log(f"开始安装 {spec['short_name']} 本地语音识别模型…")
                    threading.Thread(
                        target=self.install_asr_worker,
                        args=(asr_model,),
                        daemon=True,
                    ).start()
                return False
        return True

    def _begin_export(self, *, kind: str = "single", target: str = "", mode: str = "full"):
        self._save_current_settings()
        self._export_started_at = time.monotonic()
        self._export_context = {"kind": kind, "target": target, "mode": mode}
        self.cancel_event = threading.Event()
        self._set_export_buttons("disabled")
        self.pick_chat_btn.configure(state="disabled")
        self.history_btn.configure(state="disabled")
        self.clear_cache_btn.configure(state="disabled")
        for btn in (
            self.multi_add_btn,
            self.multi_load_sched_btn,
            self.multi_remove_btn,
            self.multi_clear_btn,
        ):
            btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self.open_btn.configure(state="disabled")
        self.preview_btn.configure(state="disabled")
        self.progress_bar.configure(value=0)
        self.last_output = None
        self.last_result = None
        self.log("")

    def _end_export_ui(self):
        self.cancel_event = None
        self._set_export_buttons("normal")
        self.pick_chat_btn.configure(state="normal")
        self.history_btn.configure(state="normal")
        self.clear_cache_btn.configure(state="normal")
        for btn in (
            self.multi_add_btn,
            self.multi_load_sched_btn,
            self.multi_remove_btn,
            self.multi_clear_btn,
        ):
            btn.configure(state="normal")
        self.cancel_btn.configure(state="disabled")
        self._update_current_history_banner()

    def start_export(self):
        multi_targets = list(self.selected_contacts) if len(self.selected_contacts) > 1 else []
        name = self.name_var.get().strip()
        if not multi_targets and not name and self.selected_contact is None:
            messagebox.showwarning(APP_TITLE, "请输入好友备注名、昵称或群名，或点击“选择会话(多选)…”。", parent=self)
            return

        scope_error = self.scope_panel.validate()
        if scope_error:
            messagebox.showwarning(APP_TITLE, scope_error, parent=self)
            return

        if not is_wechat_running():
            self._warn_wechat_not_running()
            return

        transcribe_voices = self.transcribe_var.get()
        if transcribe_voices:
            self.voices_var.set(True)

        self.pending_all = False
        if not self._check_media_ready(transcribe_voices):
            return

        start_date, end_date, incremental = self.scope_panel.get_options()
        mode_name = "incremental" if incremental else ("range" if (start_date or end_date) else "full")
        if multi_targets:
            self._begin_export(kind="selected", target=f"{len(multi_targets)}个会话", mode=mode_name)
            self.log(f"开始批量导出选中的 {len(multi_targets)} 个会话…")
            thread = threading.Thread(
                target=self.worker_selected,
                args=(
                    multi_targets,
                    self.out_var.get().strip() or str(app_dir() / "exports"),
                    self.images_var.get(),
                    self.files_var.get(),
                    self.voices_var.get(),
                    self.videos_var.get(),
                    transcribe_voices,
                    self.db_dir_var.get().strip() or None,
                    start_date,
                    end_date,
                    incremental,
                    self._selected_asr_model_id(),
                    self.hotwords_var.get().strip(),
                    self.retranscribe_var.get(),
                    self.llm_compact_var.get(),
                    self._selected_split_chars(),
                    self.cancel_event,
                    self.overwrite_var.get(),
                ),
                daemon=True,
            )
            thread.start()
            return

        contact = self.selected_contact
        target_label = name or (contact or {}).get("name", "")
        self._begin_export(kind="single", target=target_label, mode=mode_name)
        self.log(f"开始导出：{target_label}")

        thread = threading.Thread(
            target=self.worker,
            args=(
                name,
                self.out_var.get().strip() or str(app_dir() / "exports"),
                self.images_var.get(),
                self.files_var.get(),
                self.voices_var.get(),
                self.videos_var.get(),
                transcribe_voices,
                self.db_dir_var.get().strip() or None,
                start_date,
                end_date,
                incremental,
                self._selected_asr_model_id(),
                self.hotwords_var.get().strip(),
                self.retranscribe_var.get(),
                self.llm_compact_var.get(),
                self._selected_split_chars(),
                self.cancel_event,
                contact,
                self.overwrite_var.get(),
            ),
            daemon=True,
        )
        thread.start()

    def start_export_all(self):
        scope_error = self.scope_panel.validate()
        if scope_error:
            messagebox.showwarning(APP_TITLE, scope_error, parent=self)
            return

        if not is_wechat_running():
            self._warn_wechat_not_running()
            return

        start_date, end_date, incremental = self.scope_panel.get_options()
        mode_name = "incremental" if incremental else ("range" if (start_date or end_date) else "full")
        if incremental:
            scope_desc = "当前范围：自动增量（未导过的会话首次全量建档，已导过的仅更新新增）"
        elif start_date or end_date:
            scope_desc = f"当前范围：按日期范围（{start_date or '不限'} 至 {end_date or '今天'}）"
        else:
            scope_desc = "当前范围：强制全部重导（将重新导出所有会话全部消息）"

        if not messagebox.askyesno(
            APP_TITLE,
            f"将按「{scope_desc}」处理本机所有能够从本地消息表可靠识别的私聊和群聊。\n\n"
            "· 只处理实际存在本地消息表的会话，不把‘只加过好友’当成聊天；\n"
            "· 无法可靠反查 username 的消息表会跳过，不会猜测身份；\n"
            "· 每个会话使用由稳定 username 派生的固定目录，避免同名联系人串目录；\n"
            "· 勾选图片、文件、语音或视频时可能占用大量磁盘空间；\n"
            "· 如需先小范围试跑，可用命令行 --all --limit 20。\n\n"
            "确定开始吗？",
            parent=self,
        ):
            return

        transcribe_voices = self.transcribe_var.get()
        if transcribe_voices:
            self.voices_var.set(True)

        self.pending_all = True
        if not self._check_media_ready(transcribe_voices):
            return

        self._begin_export(kind="all", target="全部会话", mode=mode_name)
        self.log("开始导出全部聊天…")
        thread = threading.Thread(
            target=self.worker_all,
            args=(
                self.out_var.get().strip() or str(app_dir() / "exports"),
                self.images_var.get(),
                self.files_var.get(),
                self.voices_var.get(),
                self.videos_var.get(),
                transcribe_voices,
                self.db_dir_var.get().strip() or None,
                start_date,
                end_date,
                incremental,
                self._selected_asr_model_id(),
                self.hotwords_var.get().strip(),
                self.retranscribe_var.get(),
                self.llm_compact_var.get(),
                self._selected_split_chars(),
                self.cancel_event,
                self.overwrite_var.get(),
            ),
            daemon=True,
        )
        thread.start()

    def install_asr_worker(self, model_id=None):
        try:
            install_local_asr_model(
                model_id,
                progress=lambda m: self.q.put(("log", m)),
            )
            self.q.put(("asr_installed", None))
        except Exception as exc:
            self.q.put(("asr_error", f"{type(exc).__name__}: {exc}"))

    def install_rust_silk_worker(self):
        try:
            install_rust_silk(
                progress=lambda m: self.q.put(("log", m))
            )
            self.q.put(("rust_silk_installed", None))
        except Exception as exc:
            self.q.put(("rust_silk_error", f"{type(exc).__name__}: {exc}"))

    def worker(
        self,
        name,
        outdir,
        export_images,
        export_files,
        export_voices,
        export_videos,
        transcribe_voices,
        db_dir,
        start_date=None,
        end_date=None,
        incremental=False,
        asr_model=None,
        asr_hotwords="",
        retranscribe=False,
        llm_compact=False,
        split_chars=0,
        cancel_event=None,
        contact=None,
        overwrite_existing=True,
    ):
        try:
            result = export_chat(
                name,
                outdir,
                progress=lambda m: self.q.put(("log", m)),
                export_images=export_images,
                export_files=export_files,
                export_voices=export_voices,
                export_videos=export_videos,
                transcribe_voices=transcribe_voices,
                db_dir=db_dir,
                start_date=start_date,
                end_date=end_date,
                incremental=incremental,
                asr_model=asr_model,
                asr_hotwords=asr_hotwords,
                retranscribe=retranscribe,
                llm_compact=llm_compact,
                split_chars=split_chars,
                cancel_event=cancel_event,
                progress_pct=lambda p: self.q.put(("pct", p)),
                contact=contact,
                overwrite_existing=overwrite_existing,
                gpu_engine_dir=self._settings.get("gpu_engine_dir") or None,
            )
            self.q.put(("done", result))
        except ExportCancelledError as exc:
            self.q.put(("cancelled", str(exc)))
        except Exception as e:
            self.q.put(("error", f"{type(e).__name__}: {e}"))

    def worker_selected(
        self,
        targets,
        outdir,
        export_images,
        export_files,
        export_voices,
        export_videos,
        transcribe_voices,
        db_dir,
        start_date=None,
        end_date=None,
        incremental=False,
        asr_model=None,
        asr_hotwords="",
        retranscribe=False,
        llm_compact=False,
        split_chars=0,
        cancel_event=None,
        overwrite_existing=True,
    ):
        try:
            result = export_selected_chats(
                targets,
                out_root=outdir,
                progress=lambda m: self.q.put(("log", m)),
                export_images=export_images,
                export_files=export_files,
                export_voices=export_voices,
                export_videos=export_videos,
                transcribe_voices=transcribe_voices,
                db_dir=db_dir,
                start_date=start_date,
                end_date=end_date,
                incremental=incremental,
                asr_model=asr_model,
                asr_hotwords=asr_hotwords,
                retranscribe=retranscribe,
                llm_compact=llm_compact,
                split_chars=split_chars,
                cancel_event=cancel_event,
                progress_pct=lambda p: self.q.put(("pct", p)),
                overwrite_existing=overwrite_existing,
                gpu_engine_dir=self._settings.get("gpu_engine_dir") or None,
            )
            self.q.put(("selected_done", result))
        except ExportCancelledError as exc:
            self.q.put(("cancelled", str(exc)))
        except Exception as exc:
            self.q.put(("error", f"{type(exc).__name__}: {exc}"))

    def worker_all(
        self,
        outdir,
        export_images,
        export_files,
        export_voices,
        export_videos,
        transcribe_voices,
        db_dir,
        start_date=None,
        end_date=None,
        incremental=False,
        asr_model=None,
        asr_hotwords="",
        retranscribe=False,
        llm_compact=False,
        split_chars=0,
        cancel_event=None,
        overwrite_existing=True,
    ):
        try:
            result = export_all_chats(
                outdir,
                progress=lambda m: self.q.put(("log", m)),
                export_images=export_images,
                export_files=export_files,
                export_voices=export_voices,
                export_videos=export_videos,
                transcribe_voices=transcribe_voices,
                db_dir=db_dir,
                start_date=start_date,
                end_date=end_date,
                incremental=incremental,
                asr_model=asr_model,
                asr_hotwords=asr_hotwords,
                retranscribe=retranscribe,
                llm_compact=llm_compact,
                split_chars=split_chars,
                cancel_event=cancel_event,
                progress_pct=lambda p: self.q.put(("pct", p)),
                overwrite_existing=overwrite_existing,
                gpu_engine_dir=self._settings.get("gpu_engine_dir") or None,
            )
            self.q.put(("all_done", result))
        except ExportCancelledError as exc:
            self.q.put(("cancelled", str(exc)))
        except Exception as exc:
            self.q.put(("error", f"{type(exc).__name__}: {exc}"))

    def poll_queue(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self.log(payload)
                elif kind == "pct":
                    try:
                        self.progress_bar.configure(value=float(payload))
                    except Exception:
                        pass
                elif kind == "chats_loaded":
                    self.pick_chat_btn.configure(state="normal")
                    if not payload:
                        messagebox.showinfo(APP_TITLE, "没有发现可导出的本地会话。", parent=self)
                        continue
                    existing = self._selected_identity_keys()
                    scheduled = {
                        _chat_identity_key(x.get("name") or "", x.get("username") or "")
                        for x in (load_schedule().get("chats") or [])
                    }
                    dlg = _ChatPickerDialog(
                        self,
                        payload,
                        existing_keys=existing,
                        scheduled_keys=scheduled,
                    )
                    self.wait_window(dlg)
                    if dlg.selected_list:
                        self._set_selected_contacts(dlg.selected_list)
                        for item in reversed(dlg.selected_list):
                            self._recent_chats = record_recent_chat(
                                self._recent_chats,
                                name=item.get("name") or item["username"],
                                username=item.get("username") or "",
                                is_group=bool(item.get("is_group")),
                            )
                        self._save_current_settings()
                        self._refresh_history_and_combo()
                        if len(dlg.selected_list) == 1:
                            one = dlg.selected_list[0]
                            self.log(f"已选择会话：{one.get('name')} ({one['username']})")
                        else:
                            names = "、".join(c.get("name") or c.get("username") for c in dlg.selected_list[:5])
                            more = " 等" if len(dlg.selected_list) > 5 else ""
                            self.log(f"已多选 {len(dlg.selected_list)} 个会话：{names}{more}")
                elif kind == "chats_error":
                    self.pick_chat_btn.configure(state="normal")
                    self.log("加载会话列表失败：" + payload)
                    self._record_event(
                        category="app_error",
                        action="list_chats",
                        source="gui",
                        status="error",
                        summary="加载微信会话列表失败",
                        error=str(payload),
                    )
                    messagebox.showerror(APP_TITLE, "加载会话列表失败：\n\n" + payload, parent=self)
                elif kind == "cancelled":
                    dur = (time.monotonic() - self._export_started_at) if self._export_started_at else None
                    ctx = dict(self._export_context)
                    self._end_export_ui()
                    self.progress_bar.configure(value=0)
                    self.log("已取消导出（已完成识别的语音缓存已保存）。")
                    self._record_event(
                        category="manual_export",
                        action=f"export_{ctx.get('kind') or 'single'}",
                        source="gui",
                        status="cancelled",
                        summary=f"已取消导出：{ctx.get('target') or '当前任务'}",
                        metrics={"mode": ctx.get("mode") or "", **({"duration_sec": dur} if dur is not None else {})},
                    )
                    messagebox.showinfo(APP_TITLE, "导出已取消，已完成识别的语音缓存已保存。", parent=self)
                elif kind == "done":
                    dur = (time.monotonic() - self._export_started_at) if self._export_started_at else None
                    self.last_output = payload["output_dir"]
                    self.last_result = payload
                    self.log(f"输出：{payload['output_dir']}")
                    self._end_export_ui()
                    self.progress_bar.configure(value=100)
                    out_exists = Path(payload["output_dir"]).exists()
                    self.open_btn.configure(state="normal" if out_exists else "disabled")
                    wm_after = payload.get("watermark_after") or {}
                    self._remember_chat(
                        payload.get("chat_name") or "",
                        (self.selected_contact or {}).get("username") or "",
                        bool(payload.get("is_group")),
                    )
                    self._refresh_history_and_combo()

                    cleanup_ok = payload.get("sensitive_cache_cleanup", True)
                    cleanup_error = payload.get("sensitive_cache_cleanup_error")
                    cleanup_note = (
                        ""
                        if cleanup_ok
                        else (
                            "\n\n⚠ 敏感临时缓存自动清理失败。"
                            "\n请点击“清除敏感缓存”重试。"
                            + (f"\n详细信息：{cleanup_error}" if cleanup_error else "")
                        )
                    )
                    show_result = (
                        messagebox.showinfo
                        if cleanup_ok
                        else messagebox.showwarning
                    )

                    if payload.get("no_new_messages") or payload.get("no_matching_messages"):
                        self.preview_btn.configure(state="disabled")
                        empty_msg = (
                            "没有发现上次断点之后的新增消息，本次未生成新的增量文件。"
                            if payload.get("no_new_messages")
                            else "所选日期范围内没有符合条件的消息。"
                        )
                        mm_summary = payload.get("missing_media_summary") or {}
                        mm_note = _format_missing_media_popup_note(
                            mm_summary,
                            payload.get("missing_media_report"),
                            payload.get("suspected_gap_dates"),
                        )
                        if payload.get("no_new_messages") and int(mm_summary.get("total_count") or 0) > 0:
                            empty_msg = "没有发现新增或补录消息，但检测到仍有历史附件尚未下载到电脑。"
                        self._record_event(
                            category="manual_export",
                            action="export_single",
                            source="gui",
                            status="no_new_messages" if payload.get("no_new_messages") else "ok",
                            level="warning" if not cleanup_ok else "info",
                            summary=f"手动导出「{payload.get('chat_name') or ''}」：{empty_msg}",
                            metrics={
                                "mode": payload.get("export_mode") or "full",
                                "scope": payload.get("scope_label") or "",
                                "exported_chats": 0,
                                "added_messages": 0,
                                "missing_media_count": int(mm_summary.get("total_count") or 0),
                                **({"duration_sec": dur} if dur is not None else {}),
                            },
                            output_dir=str(payload.get("output_dir") or ""),
                            error=str(cleanup_error or "") if not cleanup_ok else "",
                        )
                        self._show_export_complete_prompt(
                            APP_TITLE,
                            f"{empty_msg}\n\n"
                            f"会话：{payload['chat_name']}\n"
                            f"导出范围：{payload.get('scope_label') or '全部记录'}"
                            f"{mm_note}"
                            f"{cleanup_note}",
                            has_pending_attachments=int(mm_summary.get("total_count") or 0) > 0,
                            initial_chat_dir=payload.get("output_dir"),
                            is_warning=not cleanup_ok,
                        )
                        continue

                    self.preview_btn.configure(state="normal")
                    stats = payload.get("media_stats") or {}
                    asr_all_failed = (
                        stats.get("voice_transcripts_failed", 0) > 0
                        and stats.get("voice_transcripts", 0) == 0
                    )
                    asr_warn_note = (
                        f"\n\n⚠ 本次语音转文字全部失败（0/{stats.get('voices_requested', 0)}），"
                        "请查看日志框中的错误提示。"
                        if asr_all_failed
                        else ""
                    )
                    if asr_all_failed:
                        show_result = messagebox.showwarning
                    mode_lbl = payload.get("export_mode") or "full"
                    is_first_baseline = (
                        mode_lbl == "incremental"
                        and not payload.get("watermark_before")
                        and not payload.get("merged_from_existing")
                    )
                    added_n = (
                        int(payload.get("added_message_count", payload["message_count"]) or 0)
                        if mode_lbl == "incremental"
                        else int(payload.get("message_count") or 0)
                    )
                    if is_first_baseline:
                        event_summary = f"手动导出「{payload.get('chat_name') or ''}」（首次全量建档）：共 {payload['message_count']} 条消息"
                    elif mode_lbl == "incremental":
                        event_summary = f"手动导出「{payload.get('chat_name') or ''}」（{payload.get('scope_label') or '自动增量'}）：新增 {added_n} 条（共 {payload['message_count']} 条）"
                    else:
                        event_summary = f"手动导出「{payload.get('chat_name') or ''}」（{payload.get('scope_label') or '全部记录'}）：共 {payload['message_count']} 条消息"
                    self._record_event(
                        category="manual_export",
                        action="export_single",
                        source="gui",
                        status="partial" if (asr_all_failed or not cleanup_ok) else "ok",
                        summary=event_summary,
                        metrics={
                            "mode": mode_lbl,
                            "scope": payload.get("scope_label") or "",
                            "exported_chats": 1,
                            "added_messages": added_n if mode_lbl == "incremental" else 0,
                            "total_messages": int(payload.get("message_count") or 0),
                            "voice_transcripts": int(stats.get("voice_transcripts") or 0),
                            "voice_transcripts_failed": int(stats.get("voice_transcripts_failed") or 0),
                            **({"duration_sec": dur} if dur is not None else {}),
                        },
                        output_dir=str(payload.get("output_dir") or ""),
                        error=(str(cleanup_error or "") if not cleanup_ok else ("语音转文字全部失败" if asr_all_failed else "")),
                    )
                    if asr_all_failed:
                        self._record_event(
                            category="asr_event",
                            action="transcribe_failed",
                            source="gui",
                            status="warning",
                            summary=f"「{payload.get('chat_name') or ''}」本次语音转文字全部失败（0/{stats.get('voices_requested', 0)}）",
                            metrics={
                                "voice_transcripts": 0,
                                "voice_transcripts_failed": int(stats.get("voice_transcripts_failed") or 0),
                            },
                            output_dir=str(payload.get("output_dir") or ""),
                        )
                    media_line = (
                        f"\n图片：{stats.get('images_exported', 0)}/"
                        f"{stats.get('images_requested', 0)}"
                        f"\n文件：{stats.get('files_exported', 0)}/"
                        f"{stats.get('files_requested', 0)}"
                        f"\n语音：{stats.get('voices_exported', 0)}/"
                        f"{stats.get('voices_requested', 0)}"
                        f"（WAV {stats.get('voices_decoded', 0)}）"
                        f"\n语音转文字：{stats.get('voice_transcripts', 0)}/"
                        f"{stats.get('voices_requested', 0)}"
                        f"（本地 {stats.get('voice_transcripts_local', 0)}，"
                        f"缓存 {stats.get('voice_transcripts_cached', 0)}）"
                        f"\n视频：{stats.get('videos_exported', 0)}/"
                        f"{stats.get('videos_requested', 0)}"
                    )
                    scope_line = (
                        f"\n导出范围：{payload.get('scope_label')}"
                        if payload.get("export_mode") not in (None, "full")
                        else ""
                    )
                    extra_files = []
                    if payload.get("compact_txt"):
                        extra_files.append("AI 精简版 TXT")
                    if payload.get("chunk_files"):
                        extra_files.append(f"{len(payload['chunk_files'])} 个分段文件")
                    extra_note = f"（含 {'、'.join(extra_files)}）" if extra_files else ""
                    if is_first_baseline:
                        count_line = f"首次全量建档：{payload['message_count']} 条（已建立增量断点，下次自动仅导新增）"
                    elif mode_lbl == "incremental" and payload.get("merged_from_existing"):
                        added_n = int(payload.get("added_message_count", payload["message_count"]) or 0)
                        backfill_n = int(payload.get("backfill_message_count") or 0)
                        repaired_n = int(payload.get("repaired_media_count") or 0)
                        extras = []
                        if backfill_n > 0:
                            extras.append(f"含历史补漏 {backfill_n} 条")
                        if repaired_n > 0:
                            extras.append(f"补齐附件/转写 {repaired_n} 条")
                        extra_detail = f"{'，'.join(extras)}；" if extras else ""
                        count_line = f"本次新增/补录：{added_n} 条（{extra_detail}已合并至原文件，当前共 {payload['message_count']} 条）"
                    elif mode_lbl == "incremental":
                        count_line = f"本次增量导出：{payload['message_count']} 条（已保存到独立增量文件夹）"
                    else:
                        count_line = f"消息数：{payload['message_count']}"
                    mm_summary = payload.get("missing_media_summary") or {}
                    mm_note = _format_missing_media_popup_note(
                        mm_summary,
                        payload.get("missing_media_report"),
                        payload.get("suspected_gap_dates"),
                    )
                    self._show_export_complete_prompt(
                        APP_TITLE,
                        f"导出完成。\n\n"
                        f"类型：{'群聊' if payload['is_group'] else '私聊'}\n"
                        f"{count_line}\n"
                        f"会话：{payload['chat_name']}"
                        f"{scope_line}"
                        f"{media_line}\n\n"
                        f"已生成 TXT、Markdown 和 JSON{extra_note}。"
                        f"{mm_note}"
                        f"{asr_warn_note}"
                        f"{cleanup_note}",
                        has_pending_attachments=int(mm_summary.get("total_count") or 0) > 0,
                        initial_chat_dir=payload.get("output_dir"),
                        is_warning=(not cleanup_ok) or asr_all_failed,
                    )
                elif kind == "selected_done":
                    dur = (time.monotonic() - self._export_started_at) if self._export_started_at else None
                    ctx = dict(self._export_context)
                    self.last_output = payload["output_dir"]
                    self.last_result = None
                    self.log(f"输出：{payload['output_dir']}")
                    self._end_export_ui()
                    self.progress_bar.configure(value=100)
                    out_exists = Path(payload["output_dir"]).exists()
                    self.open_btn.configure(state="normal" if out_exists else "disabled")
                    exported_chats = [c for c in (payload.get("chats") or []) if c.get("status") == "exported"]
                    if len(exported_chats) == 1 and exported_chats[0].get("json"):
                        self.last_result = {"json": exported_chats[0]["json"]}
                        self.preview_btn.configure(state="normal")
                    else:
                        self.preview_btn.configure(state="disabled")
                    self._refresh_history_and_combo()

                    cleanup_ok = payload.get("sensitive_cache_cleanup", True)
                    cleanup_error = payload.get("sensitive_cache_cleanup_error")
                    cleanup_note = (
                        ""
                        if cleanup_ok
                        else (
                            "\n\n⚠ 敏感临时缓存自动清理失败。"
                            "\n请点击“清除敏感缓存”重试。"
                            + (f"\n详细信息：{cleanup_error}" if cleanup_error else "")
                        )
                    )
                    detail_lines = []
                    for item in (payload.get("chats") or [])[:10]:
                        cname = item.get("name") or item.get("username") or "未命名"
                        st = item.get("status")
                        if st == "exported":
                            detail_lines.append(f"• {cname}：+{item.get('added_message_count', 0)} 条（共 {item.get('message_count', 0)} 条）")
                        elif st == "skipped_up_to_date":
                            detail_lines.append(f"• {cname}：无新增")
                        elif st == "skipped_empty":
                            detail_lines.append(f"• {cname}：无符合消息")
                        else:
                            detail_lines.append(f"• {cname}：失败（{item.get('error') or '未知'}）")
                    if len(payload.get("chats") or []) > 10:
                        detail_lines.append(f"… 共 {len(payload.get('chats') or [])} 个会话")
                    detail_block = ("\n\n" + "\n".join(detail_lines)) if detail_lines else ""
                    failed_n = int(payload.get("failed") or 0)
                    exported_n = int(payload.get("exported") or 0)
                    up_to_date_n = int(payload.get("skipped_up_to_date") or 0)
                    st_code = "partial" if failed_n > 0 and (exported_n + up_to_date_n) > 0 else ("error" if failed_n > 0 else ("warning" if not cleanup_ok else "ok"))
                    self._record_event(
                        category="manual_export",
                        action="export_selected",
                        source="gui",
                        status=st_code,
                        summary=(
                            f"多会话导出完成：选中 {payload['selected_total']} 个，成功 {exported_n} 个（+{payload.get('total_added_messages', 0)} 条），"
                            f"无新增 {up_to_date_n} 个，失败 {failed_n} 个"
                        ),
                        detail="；".join(detail_lines[:8]),
                        metrics={
                            "mode": ctx.get("mode") or "",
                            "target_chats": int(payload.get("selected_total") or 0),
                            "exported_chats": exported_n,
                            "up_to_date_chats": up_to_date_n,
                            "skipped_empty_chats": int(payload.get("skipped_empty") or 0),
                            "failed_chats": failed_n,
                            "added_messages": int(payload.get("total_added_messages") or 0),
                            "total_messages": int(payload.get("total_messages") or 0),
                            **({"duration_sec": dur} if dur is not None else {}),
                        },
                        output_dir=str(payload.get("output_dir") or ""),
                        error=str(cleanup_error or "") if not cleanup_ok else "",
                    )
                    missing_block, first_missing_chat_dir = _summarize_batch_missing_media(payload.get("chats"))
                    self._show_export_complete_prompt(
                        APP_TITLE,
                        "多会话导出完成。\n\n"
                        f"已选会话：{payload['selected_total']}\n"
                        f"成功更新：{payload['exported']}\n"
                        f"无新增跳过：{payload.get('skipped_up_to_date', 0)}\n"
                        f"无消息跳过：{payload['skipped_empty']}\n"
                        f"失败：{payload['failed']}\n"
                        f"新增消息：{payload.get('total_added_messages', 0)} 条"
                        f"{detail_block}"
                        f"{missing_block}"
                        f"{cleanup_note}",
                        has_pending_attachments=bool(missing_block),
                        initial_chat_dir=first_missing_chat_dir,
                        is_warning=not (cleanup_ok and payload.get("failed", 0) == 0),
                    )
                elif kind == "all_done":
                    dur = (time.monotonic() - self._export_started_at) if self._export_started_at else None
                    ctx = dict(self._export_context)
                    self.last_output = payload["output_dir"]
                    self.last_result = None
                    self.log(f"输出：{payload['output_dir']}")
                    self._end_export_ui()
                    self.progress_bar.configure(value=100)
                    self.open_btn.configure(state="normal")
                    self.preview_btn.configure(state="disabled")
                    self._refresh_history_and_combo()

                    cleanup_ok = payload.get("sensitive_cache_cleanup", True)
                    cleanup_error = payload.get("sensitive_cache_cleanup_error")
                    cleanup_note = (
                        ""
                        if cleanup_ok
                        else (
                            "\n\n⚠ 敏感临时缓存自动清理失败。"
                            "\n请点击‘清除敏感缓存’重试。"
                            + (f"\n详细信息：{cleanup_error}" if cleanup_error else "")
                        )
                    )
                    unresolved = payload.get("unresolved_message_tables", 0)
                    unresolved_note = (
                        f"\n无法可靠反查身份、已跳过的消息表：{unresolved}"
                        if unresolved
                        else ""
                    )
                    failed_n = int(payload.get("failed") or 0)
                    exported_n = int(payload.get("exported") or 0)
                    st_code = "partial" if failed_n > 0 and exported_n > 0 else ("error" if failed_n > 0 else ("warning" if not cleanup_ok else "ok"))
                    self._record_event(
                        category="manual_export",
                        action="export_all",
                        source="gui",
                        status=st_code,
                        summary=(
                            f"批量导出全部会话：处理 {payload['selected_total']} 个，成功 {exported_n} 个，"
                            f"失败 {failed_n} 个，共 {payload.get('total_messages', 0)} 条消息"
                        ),
                        metrics={
                            "mode": ctx.get("mode") or "",
                            "target_chats": int(payload.get("selected_total") or 0),
                            "exported_chats": exported_n,
                            "skipped_empty_chats": int(payload.get("skipped_empty") or 0),
                            "failed_chats": failed_n,
                            "total_messages": int(payload.get("total_messages") or 0),
                            **({"duration_sec": dur} if dur is not None else {}),
                        },
                        output_dir=str(payload.get("output_dir") or ""),
                        error=str(cleanup_error or "") if not cleanup_ok else "",
                    )
                    missing_block, first_missing_chat_dir = _summarize_batch_missing_media(payload.get("chats"))
                    has_pending = bool(missing_block) or int(
                        payload.get("total_missing_media") or payload.get("missing_media_count") or 0
                    ) > 0
                    self._show_export_complete_prompt(
                        APP_TITLE,
                        "全部聊天导出完成。\n\n"
                        f"可可靠识别会话：{payload['discovered_total']}\n"
                        f"本次处理：{payload['selected_total']}\n"
                        f"成功：{payload['exported']}\n"
                        f"无消息：{payload['skipped_empty']}\n"
                        f"失败：{payload['failed']}\n"
                        f"消息总数：{payload['total_messages']}"
                        f"{unresolved_note}\n\n"
                        f"总索引：\n{payload['index_md']}"
                        f"{missing_block}"
                        f"{cleanup_note}",
                        has_pending_attachments=has_pending,
                        initial_chat_dir=first_missing_chat_dir,
                        is_warning=not (cleanup_ok and failed_n == 0),
                    )
                elif kind == "cache_cleared":
                    self._end_export_ui()
                    removed = payload.get("removed") or []
                    failed = payload.get("failed") or []
                    if removed:
                        for path in removed:
                            self.log(f"已清除：{path}")
                    else:
                        self.log("没有发现需要清理的敏感缓存。")
                    self._record_event(
                        category="cache_cleanup",
                        action="manual_cleanup",
                        source="gui",
                        status="warning" if failed else "ok",
                        summary=(
                            f"手动清理敏感缓存：清除 {len(removed)} 项，失败 {len(failed)} 项"
                            if (removed or failed)
                            else "手动清理敏感缓存：无残留可清理"
                        ),
                        metrics={"removed_count": len(removed), "failed_count": len(failed)},
                        error="; ".join(
                            f"{item.get('path')}：{item.get('error')}" for item in failed[:5]
                        ) if failed else "",
                    )
                    if failed:
                        details = "\n".join(
                            f"{item.get('path')}：{item.get('error')}"
                            for item in failed
                        )
                        self.log("部分敏感缓存清理失败。")
                        messagebox.showwarning(
                            APP_TITLE,
                            "部分敏感缓存清理失败。\n\n"
                            "请确认没有其他程序正在使用这些文件，然后重试。\n\n"
                            + details,
                            parent=self,
                        )
                    else:
                        messagebox.showinfo(
                            APP_TITLE,
                            "敏感缓存清理完成。"
                            if removed
                            else "没有发现需要清理的敏感缓存。",
                            parent=self,
                        )
                elif kind == "cache_clear_error":
                    self._end_export_ui()
                    self.log("敏感缓存清理失败：" + payload)
                    self._record_event(
                        category="cache_cleanup",
                        action="manual_cleanup",
                        source="gui",
                        status="error",
                        summary="手动清理敏感缓存失败",
                        error=str(payload),
                    )
                    messagebox.showerror(
                        APP_TITLE,
                        "敏感缓存清理失败：\n\n" + payload,
                        parent=self,
                    )
                elif kind == "asr_installed":
                    self._end_export_ui()
                    self.log("本地语音识别模型安装完成，继续导出。")
                    self._record_event(
                        category="asr_event",
                        action="install_asr_model",
                        source="gui",
                        status="ok",
                        summary="本地语音识别模型安装完成",
                    )
                    resume = (
                        self.start_export_all if self.pending_all
                        else self.start_export
                    )
                    self.after(0, resume)
                elif kind == "rust_silk_installed":
                    self._end_export_ui()
                    self.log("rust-silk 安装完成，继续导出。")
                    self._record_event(
                        category="asr_event",
                        action="install_rust_silk",
                        source="gui",
                        status="ok",
                        summary="rust-silk 语音解码器安装完成",
                    )
                    resume = (
                        self.start_export_all if self.pending_all
                        else self.start_export
                    )
                    self.after(0, resume)
                elif kind == "rust_silk_error":
                    self._end_export_ui()
                    self.log("rust-silk 安装失败：" + payload)
                    self._record_event(
                        category="asr_event",
                        action="install_rust_silk",
                        source="gui",
                        status="error",
                        summary="rust-silk 语音解码器安装失败",
                        error=str(payload),
                    )
                    messagebox.showerror(
                        APP_TITLE,
                        "rust-silk 安装失败：\n\n" + payload,
                        parent=self,
                    )
                elif kind == "asr_error":
                    self._end_export_ui()
                    self.log("本地语音识别模型安装失败：" + payload)
                    self._record_event(
                        category="asr_event",
                        action="install_asr_model",
                        source="gui",
                        status="error",
                        summary="本地语音识别模型安装失败",
                        error=str(payload),
                    )
                    messagebox.showerror(
                        APP_TITLE,
                        "本地语音识别模型安装失败：\n\n" + payload,
                        parent=self,
                    )
                elif kind == "error":
                    dur = (time.monotonic() - self._export_started_at) if self._export_started_at else None
                    ctx = dict(self._export_context)
                    self._end_export_ui()
                    self.log("导出失败：" + payload)
                    self._record_event(
                        category="manual_export",
                        action=f"export_{ctx.get('kind') or 'single'}",
                        source="gui",
                        status="error",
                        summary=f"手动导出失败：{ctx.get('target') or '当前会话'}",
                        metrics={"mode": ctx.get("mode") or "", **({"duration_sec": dur} if dur is not None else {})},
                        error=str(payload),
                    )
                    messagebox.showerror(
                        APP_TITLE,
                        "导出失败：\n\n" + payload,
                        parent=self,
                    )
        except queue.Empty:
            pass

        self.after(100, self.poll_queue)

    def open_preview(self):
        if not self.last_result:
            return
        json_path = self.last_result.get("json")
        if json_path and Path(json_path).is_file():
            open_chat_preview(self, json_path)

    def open_existing_preview(self):
        initial_dir = Path(
            self.out_var.get().strip() or str(app_dir() / "exports")
        )
        if not initial_dir.is_dir():
            initial_dir = app_dir()

        folder = filedialog.askdirectory(
            parent=self,
            title="选择已导出的聊天文件夹",
            initialdir=str(initial_dir),
        )
        if not folder:
            return

        json_path = None
        for candidate in (
            "chat_merged_parsed.json",
            "chat_full_parsed.json",
            "chat_delta_parsed.json",
            "chat_range_parsed.json",
        ):
            p = Path(folder) / candidate
            if p.is_file():
                json_path = p
                break
        if json_path is None:
            messagebox.showwarning(
                APP_TITLE,
                "这个文件夹里没有找到可预览的导出 JSON 文件（chat_merged_parsed.json / chat_full_parsed.json / chat_delta_parsed.json / chat_range_parsed.json）。\n\n"
                "请选择一个具体的聊天导出文件夹。",
                parent=self,
            )
            return

        open_chat_preview(self, json_path)

    def open_output(self):
        if not self.last_output:
            return
        path = Path(self.last_output)
        if path.exists():
            os.startfile(str(path))


if __name__ == "__main__":
    if "--run-scheduled" in sys.argv[1:]:
        res = run_scheduled_export()
        ok_statuses = {"ok", "skipped_wechat_not_running", "skipped_no_change", "empty", "locked"}
        raise SystemExit(0 if res.get("status") in ok_statuses else 1)
    App().mainloop()
