# -*- coding: utf-8 -*-
"""Dedicated Attachment Triage dialog for cross-chat review, filtering, and batch actions."""
from __future__ import annotations

import inspect
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, ttk

import attachment_triage
import ui_theme
from window_utils import place_child_window

KIND_FILTER_OPTIONS: tuple[tuple[str, str], ...] = (
    ("all", "全部类型"),
    ("image", "图片"),
    ("file", "文件"),
    ("voice", "语音"),
    ("video", "视频"),
)

STATUS_FILTER_OPTIONS: tuple[tuple[str, str], ...] = (
    ("pending", "待处理"),
    ("duplicate", "疑似重复"),
    ("ignored", "已忽略"),
    ("resolved", "已处理"),
    ("all", "全部"),
)

STATUS_DISPLAY_LABELS: dict[str, str] = {
    "pending": "待处理",
    "ignored": "已忽略",
    "manual": "已手动补齐",
    "reused": "已复用",
}

IGNORE_REASON_PRESETS: tuple[str, ...] = (
    attachment_triage.DEFAULT_IGNORE_REASON,
    "无用",
    "重复",
    "已过期",
)


def _format_chat_option_label(chat: dict) -> str:
    name = str(chat.get("chat_name") or "未命名会话")
    pending = int(chat.get("pending_count") or 0)
    total_rec = int(chat.get("triage_record_count") or 0)
    if pending > 0:
        return f"{name}（待补 {pending} 项）"
    return f"{name}（待补 0 / 已审 {total_rec} 项）"


def _matches_status_filter(entry: dict, status_key: str) -> bool:
    st = str(entry.get("triage_status") or "pending")
    if status_key == "all":
        return True
    if status_key == "pending":
        return st == "pending"
    if status_key == "duplicate":
        return st == "pending" and bool(entry.get("is_suspected_duplicate"))
    if status_key == "ignored":
        return st == "ignored"
    if status_key == "resolved":
        return st in {"manual", "reused"}
    return st == status_key


def _filetypes_for_kind(kind: str) -> list[tuple[str, str]]:
    if kind == "image":
        return [("图片文件", "*.png *.jpg *.jpeg *.gif *.webp *.bmp"), ("所有文件", "*.*")]
    if kind == "voice":
        return [("音频文件", "*.wav *.mp3 *.m4a *.ogg *.silk *.aac *.flac"), ("所有文件", "*.*")]
    if kind == "video":
        return [("视频文件", "*.mp4 *.mov *.mkv *.avi *.webm"), ("所有文件", "*.*")]
    return [("所有文件", "*.*")]


def _default_clipboard_image_getter():
    from PIL import ImageGrab

    return ImageGrab.grabclipboard()


def _normalize_clipboard_image_payload(raw):
    """Normalize PIL Image, raw bytes, or Explorer image file-drop list; return None if unavailable."""
    if raw is None:
        return None
    if hasattr(raw, "save") and hasattr(raw, "size"):
        return raw
    if isinstance(raw, (bytes, bytearray, memoryview)):
        data = bytes(raw)
        if not data:
            return None
        is_std = (
            data.startswith(b"\x89PNG\r\n\x1a\n")
            or data.startswith(b"\xff\xd8\xff")
            or data.startswith((b"GIF87a", b"GIF89a"))
            or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
        )
        if is_std:
            return data
        try:
            import io
            from PIL import Image

            with Image.open(io.BytesIO(data)) as im:
                im.verify()
            return data
        except Exception:
            return None
    if isinstance(raw, (list, tuple)):
        for item in raw:
            p = Path(str(item))
            if p.is_file() and p.suffix.lower() in (attachment_triage.PREVIEWABLE_IMAGE_EXTS | {".tif", ".tiff", ".ico"}):
                try:
                    return p.read_bytes()
                except OSError:
                    return None
        return None
    if isinstance(raw, (str, Path)):
        p = Path(str(raw))
        if p.is_file() and p.suffix.lower() in (attachment_triage.PREVIEWABLE_IMAGE_EXTS | {".tif", ".tiff", ".ico"}):
            try:
                return p.read_bytes()
            except OSError:
                return None
    return None


class AttachmentTriageDialog(tk.Toplevel):
    """Cross-chat Attachment Triage management dialog."""

    def __init__(
        self,
        parent,
        out_root: Path | str,
        *,
        initial_chat_dir: Path | str | None = None,
        on_changed=None,
        on_open_preview=None,
        on_open_path=None,
        file_picker=None,
        clipboard_image_getter=None,
        modal: bool = True,
    ):
        super().__init__(parent)
        self.withdraw()
        self.title("待补附件管理")
        self.minsize(920, 620)
        self.transient(parent)

        self.out_root = Path(out_root)
        self._initial_chat_dir = Path(initial_chat_dir) if initial_chat_dir else None
        self._on_changed = on_changed
        self._on_open_preview = on_open_preview
        self._on_open_path = on_open_path
        self._file_picker = file_picker
        self._clipboard_image_getter = clipboard_image_getter

        self.chats: list[dict] = []
        self.current_chat: dict | None = None
        self.current_view: dict | None = None
        self.all_entries: list[dict] = []
        self.filtered_entries: list[dict] = []
        self.entry_by_key: dict[str, dict] = {}
        self._checked: set[str] = set()
        self._last_anchor_key: str | None = None
        self._chat_by_label: dict[str, dict] = {}
        self._suppress_chat_combo = False

        self._kind_key_by_label = {lbl: key for key, lbl in KIND_FILTER_OPTIONS}
        self._status_key_by_label = {lbl: key for key, lbl in STATUS_FILTER_OPTIONS}

        self.grid_rowconfigure(2, weight=3)
        self.grid_rowconfigure(3, weight=2)
        self.grid_columnconfigure(0, weight=1)

        self._build_top_bar()
        self._build_filter_bar()
        self._build_list_panel()
        self._build_context_panel()
        self._build_actions_bar()

        self.bind("<Control-v>", self._on_ctrl_v)
        self.bind("<Control-V>", self._on_ctrl_v)

        self._reload_chats(target_chat_dir=self._initial_chat_dir)
        place_child_window(
            self,
            parent,
            width=1060,
            height=720,
            min_size=(920, 620),
            modal=modal,
        )

    def _build_top_bar(self) -> None:
        top = ttk.Frame(self, padding=(12, 10, 12, 6))
        top.grid(row=0, column=0, sticky="ew")
        top.grid_columnconfigure(1, weight=1)

        ttk.Label(top, text="切换会话：").grid(row=0, column=0, sticky="w")
        self.chat_var = tk.StringVar()
        self.chat_combo = ttk.Combobox(top, textvariable=self.chat_var, state="readonly")
        self.chat_combo.grid(row=0, column=1, sticky="ew", padx=(6, 10))
        self.chat_combo.bind("<<ComboboxSelected>>", self._on_chat_combo_selected)

        self.chat_summary_var = tk.StringVar(value="")
        ttk.Label(
            top,
            textvariable=self.chat_summary_var,
            foreground=ui_theme.color("secondary"),
        ).grid(row=0, column=2, sticky="e", padx=(0, 8))

        self.open_folder_btn = ttk.Button(
            top,
            text="打开会话目录",
            command=self._open_current_folder,
        )
        self.open_folder_btn.grid(row=0, column=3, sticky="e")

    def _build_filter_bar(self) -> None:
        bar = ttk.Frame(self, padding=(12, 0, 12, 6))
        bar.grid(row=1, column=0, sticky="ew")
        bar.grid_columnconfigure(5, weight=1)

        ttk.Label(bar, text="类型：").grid(row=0, column=0, sticky="w")
        self.kind_filter_var = tk.StringVar(value=KIND_FILTER_OPTIONS[0][1])
        self.kind_combo = ttk.Combobox(
            bar,
            textvariable=self.kind_filter_var,
            values=[lbl for _, lbl in KIND_FILTER_OPTIONS],
            state="readonly",
            width=10,
        )
        self.kind_combo.grid(row=0, column=1, padx=(4, 10), sticky="w")
        self.kind_filter_var.trace_add("write", lambda *_: self._apply_filters())

        ttk.Label(bar, text="状态：").grid(row=0, column=2, sticky="w")
        self.status_filter_var = tk.StringVar(value=STATUS_FILTER_OPTIONS[0][1])
        self.status_combo = ttk.Combobox(
            bar,
            textvariable=self.status_filter_var,
            values=[lbl for _, lbl in STATUS_FILTER_OPTIONS],
            state="readonly",
            width=12,
        )
        self.status_combo.grid(row=0, column=3, padx=(4, 10), sticky="w")
        self.status_filter_var.trace_add("write", lambda *_: self._apply_filters())

        ttk.Label(bar, text="关键词：").grid(row=0, column=4, sticky="w")
        self.keyword_var = tk.StringVar()
        self.keyword_entry = ttk.Entry(bar, textvariable=self.keyword_var)
        self.keyword_entry.grid(row=0, column=5, padx=(4, 10), sticky="ew")
        self.keyword_var.trace_add("write", lambda *_: self._apply_filters())

        ttk.Label(bar, text="日期：").grid(row=0, column=6, sticky="w")
        self.date_var = tk.StringVar()
        self.date_entry = ttk.Entry(bar, textvariable=self.date_var, width=13)
        self.date_entry.grid(row=0, column=7, padx=(4, 8), sticky="w")
        self.date_var.trace_add("write", lambda *_: self._apply_filters())

        ttk.Button(bar, text="重置筛选", command=self._reset_filters).grid(row=0, column=8, padx=(0, 6))
        ttk.Button(bar, text="全选当前筛选", command=self.select_all_filtered).grid(row=0, column=9, padx=(0, 4))
        ttk.Button(bar, text="清空勾选", command=self.clear_checked).grid(row=0, column=10)

    def _build_list_panel(self) -> None:
        wrap = ttk.Frame(self, padding=(12, 0, 12, 6))
        wrap.grid(row=2, column=0, sticky="nsew")
        wrap.grid_rowconfigure(0, weight=1)
        wrap.grid_columnconfigure(0, weight=1)

        cols = ("checked", "time", "sender", "kind", "filename", "status", "reason")
        self.tree = ttk.Treeview(wrap, columns=cols, show="headings", selectmode="extended")
        self.tree.heading("checked", text="选中")
        self.tree.heading("time", text="日期时间")
        self.tree.heading("sender", text="发送者")
        self.tree.heading("kind", text="类型")
        self.tree.heading("filename", text="文件名 / 摘要")
        self.tree.heading("status", text="状态")
        self.tree.heading("reason", text="原因 / 备注")

        self.tree.column("checked", width=52, anchor="center", stretch=False)
        self.tree.column("time", width=148, anchor="center", stretch=False)
        self.tree.column("sender", width=110, anchor="w")
        self.tree.column("kind", width=60, anchor="center", stretch=False)
        self.tree.column("filename", width=210, anchor="w")
        self.tree.column("status", width=96, anchor="center", stretch=False)
        self.tree.column("reason", width=220, anchor="w")

        vsb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")

        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree.bind("<ButtonRelease-1>", self._on_tree_click)
        self.tree.bind("<space>", self._on_space_toggle)

    def _build_context_panel(self) -> None:
        frame = ttk.LabelFrame(self, text="前后 3 条聊天上下文", padding=(10, 6))
        frame.grid(row=3, column=0, sticky="nsew", padx=12, pady=(0, 6))
        frame.grid_rowconfigure(0, weight=1)
        frame.grid_columnconfigure(0, weight=1)

        self.context_text = tk.Text(frame, height=9, wrap="word", state="disabled")
        ui_theme.style_text_widget(self.context_text, font_size=9)
        self.context_text.tag_configure("ctx_meta", foreground=ui_theme.color("muted"))
        self.context_text.tag_configure("ctx_current", foreground=ui_theme.color("accent"), background=ui_theme.color("warn_bg"))
        self.context_text.tag_configure("ctx_boundary", foreground=ui_theme.color("muted"))

        vsb = ttk.Scrollbar(frame, orient="vertical", command=self.context_text.yview)
        self.context_text.configure(yscrollcommand=vsb.set)
        self.context_text.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")

    def _build_actions_bar(self) -> None:
        footer = ttk.Frame(self, padding=(12, 4, 12, 12))
        footer.grid(row=4, column=0, sticky="ew")
        footer.grid_columnconfigure(0, weight=1)

        # Cleanly separated action containers so Tickets 03 & 04 can extend without conflict.
        actions_row = ttk.Frame(footer)
        actions_row.grid(row=0, column=0, sticky="ew")

        self.ignore_actions_frame = ttk.Frame(actions_row)
        self.ignore_actions_frame.pack(side="left", fill="x")

        self.locate_actions_frame = ttk.Frame(actions_row)
        self.locate_actions_frame.pack(side="left", padx=(8, 0))

        self.backfill_actions_frame = ttk.Frame(actions_row)
        self.backfill_actions_frame.pack(side="left", padx=(8, 0))

        ttk.Button(actions_row, text="关闭", command=self.destroy).pack(side="right")

        self.ignore_reason_var = tk.StringVar(value=attachment_triage.DEFAULT_IGNORE_REASON)
        ttk.Label(self.ignore_actions_frame, text="原因：").pack(side="left", padx=(0, 2))
        self.reason_tag_buttons: list[ttk.Radiobutton] = []
        for tag in IGNORE_REASON_PRESETS:
            rb = ttk.Radiobutton(
                self.ignore_actions_frame,
                text=tag,
                variable=self.ignore_reason_var,
                value=tag,
            )
            rb.pack(side="left", padx=(0, 4))
            self.reason_tag_buttons.append(rb)

        self.ignore_selected_btn = ttk.Button(
            self.ignore_actions_frame,
            text="忽略所选",
            command=self.ignore_selected,
            style=ui_theme.accent_button_style(self.ignore_actions_frame),
        )
        self.ignore_selected_btn.pack(side="left", padx=(4, 6))

        self.ignore_filtered_btn = ttk.Button(
            self.ignore_actions_frame,
            text="忽略当前筛选结果",
            command=self.ignore_filtered,
        )
        self.ignore_filtered_btn.pack(side="left", padx=(0, 6))

        self.restore_pending_btn = ttk.Button(
            self.ignore_actions_frame,
            text="恢复为待补",
            command=self.restore_selected,
        )
        self.restore_pending_btn.pack(side="left")

        self.copy_search_cue_btn = ttk.Button(
            self.locate_actions_frame,
            text="复制微信搜索词",
            command=self.copy_search_cue,
        )
        self.copy_search_cue_btn.pack(side="left", padx=(0, 4))

        self.copy_filename_btn = ttk.Button(
            self.locate_actions_frame,
            text="复制文件名",
            command=self.copy_filename,
        )
        self.copy_filename_btn.pack(side="left", padx=(0, 4))

        self.open_preview_btn = ttk.Button(
            self.locate_actions_frame,
            text="打开聊天预览定位",
            command=self.open_selected_preview,
        )
        self.open_preview_btn.pack(side="left")

        self.reuse_file_btn = ttk.Button(
            self.backfill_actions_frame,
            text="复用已导出文件",
            command=self.reuse_selected_duplicate,
        )
        self.reuse_file_btn.grid(row=0, column=0, padx=(0, 6), pady=(0, 4), sticky="ew")

        self.manual_file_btn = ttk.Button(
            self.backfill_actions_frame,
            text="选择本地文件补齐",
            command=self.backfill_selected_file,
        )
        self.manual_file_btn.grid(row=0, column=1, padx=(0, 0), pady=(0, 4), sticky="ew")

        self.paste_clipboard_btn = ttk.Button(
            self.backfill_actions_frame,
            text="粘贴剪贴板图片补齐 (Ctrl+V)",
            command=self.paste_clipboard_image,
        )
        self.paste_clipboard_btn.grid(row=1, column=0, padx=(0, 6), sticky="ew")

        self.undo_backfill_btn = ttk.Button(
            self.backfill_actions_frame,
            text="撤销补齐/复用",
            command=self.undo_selected_backfill,
        )
        self.undo_backfill_btn.grid(row=1, column=1, padx=(0, 0), sticky="ew")

        status_row = ttk.Frame(footer)
        status_row.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        status_row.grid_columnconfigure(0, weight=1)
        self.status_var = tk.StringVar(value="")
        self.status_label = ttk.Label(
            status_row,
            textvariable=self.status_var,
            foreground=ui_theme.color("secondary"),
        )
        self.status_label.grid(row=0, column=0, sticky="w")

    def _reload_chats(self, *, target_chat_dir: Path | str | None = None) -> None:
        self.chats = attachment_triage.list_triage_chats(self.out_root)
        self._chat_by_label = {}
        labels: list[str] = []
        for chat in self.chats:
            lbl = _format_chat_option_label(chat)
            while lbl in self._chat_by_label:
                lbl = f"{lbl} ({Path(chat['chat_dir']).name})"
            self._chat_by_label[lbl] = chat
            labels.append(lbl)

        self._suppress_chat_combo = True
        try:
            self.chat_combo.configure(values=labels)
            chosen: dict | None = None
            if target_chat_dir is not None:
                try:
                    target_res = Path(target_chat_dir).resolve()
                    for chat in self.chats:
                        if Path(chat["chat_dir"]).resolve() == target_res:
                            chosen = chat
                            break
                except OSError:
                    chosen = None
            if chosen is None and self.chats:
                chosen = self.chats[0]
            if chosen is not None:
                chosen_lbl = next(
                    (lbl for lbl, c in self._chat_by_label.items() if c is chosen),
                    labels[0],
                )
                self.chat_var.set(chosen_lbl)
                self._load_chat_entries(chosen)
            else:
                self.chat_var.set("")
                self.current_chat = None
                self.current_view = None
                self.all_entries = []
                self.filtered_entries = []
                self.entry_by_key = {}
                self._checked.clear()
                self._refresh_tree()
                self.chat_summary_var.set("暂无待补或已审记录")
                self.status_var.set("当前导出目录下暂无待补附件或审理记录。")
        finally:
            self._suppress_chat_combo = False

    def select_chat(self, chat_dir: Path | str) -> bool:
        """Switch active chat in the dialog to chat_dir without closing the window."""
        target_res = Path(chat_dir).resolve()
        for lbl, chat in self._chat_by_label.items():
            if Path(chat["chat_dir"]).resolve() == target_res:
                self._suppress_chat_combo = True
                try:
                    self.chat_var.set(lbl)
                finally:
                    self._suppress_chat_combo = False
                self._load_chat_entries(chat)
                return True
        return False

    def _on_chat_combo_selected(self, _event=None) -> None:
        if self._suppress_chat_combo:
            return
        chat = self._chat_by_label.get(self.chat_var.get())
        if chat is not None:
            self._load_chat_entries(chat)

    def _load_chat_entries(self, chat: dict) -> None:
        self.current_chat = chat
        self._checked.clear()
        self._last_anchor_key = None
        try:
            view = attachment_triage.build_triage_entries(chat["chat_dir"], context_window=3)
        except Exception as exc:
            self.current_view = None
            self.all_entries = []
            self.entry_by_key = {}
            self._apply_filters()
            self.status_var.set(f"加载会话失败：{exc}")
            return
        self.current_view = view
        self.all_entries = list(view.get("entries") or [])
        self.entry_by_key = {e["key"]: e for e in self.all_entries}
        counts = view.get("counts") or {}
        resolved_n = int(counts.get("manual", 0)) + int(counts.get("reused", 0))
        self.chat_summary_var.set(
            f"待处理 {counts.get('pending', 0)} ｜ 已忽略 {counts.get('ignored', 0)} ｜ 已处理 {resolved_n}"
        )
        self._apply_filters()

    def _reset_filters(self) -> None:
        self.kind_filter_var.set(KIND_FILTER_OPTIONS[0][1])
        self.status_filter_var.set(STATUS_FILTER_OPTIONS[0][1])
        self.keyword_var.set("")
        self.date_var.set("")

    def _apply_filters(self) -> None:
        kind_key = self._kind_key_by_label.get(self.kind_filter_var.get(), "all")
        status_key = self._status_key_by_label.get(self.status_filter_var.get(), "pending")
        kw = self.keyword_var.get().strip().casefold()
        date_q = self.date_var.get().strip().casefold()

        filtered: list[dict] = []
        for entry in self.all_entries:
            if kind_key != "all" and entry.get("kind") != kind_key:
                continue
            if not _matches_status_filter(entry, status_key):
                continue
            if date_q:
                d_str = str(entry.get("date") or "").casefold()
                t_str = str(entry.get("time") or "").casefold()
                if date_q not in d_str and date_q not in t_str:
                    continue
            if kw:
                msg_content = str((entry.get("msg") or {}).get("content") or "")
                haystack = " ".join(
                    [
                        str(entry.get("sender") or ""),
                        str(entry.get("filename") or ""),
                        str(entry.get("reason") or ""),
                        str(entry.get("triage_reason") or ""),
                        str(entry.get("kind_label") or ""),
                        msg_content,
                    ]
                ).casefold()
                if kw not in haystack:
                    continue
            filtered.append(entry)

        self.filtered_entries = filtered
        visible_keys = {e["key"] for e in filtered}
        self._checked.intersection_update(visible_keys)
        self._refresh_tree()

    def _refresh_tree(self) -> None:
        prev_sel = list(self.tree.selection())
        for iid in self.tree.get_children():
            self.tree.delete(iid)

        for entry in self.filtered_entries:
            key = entry["key"]
            mark = "√" if key in self._checked else ""
            st = entry.get("triage_status") or "pending"
            is_dup = st == "pending" and bool(entry.get("is_suspected_duplicate"))
            st_lbl = "疑似重复" if is_dup else STATUS_DISPLAY_LABELS.get(st, st)
            filename = entry.get("filename") or f"[{entry.get('kind_label') or '附件'}]"
            if st == "ignored":
                reason = entry.get("triage_reason") or ""
            elif st in {"manual", "reused"}:
                reason = entry.get("triage_source") or ""
            elif is_dup and entry.get("duplicate_candidates"):
                top_cand = entry["duplicate_candidates"][0]
                reason = f"疑似重复：{top_cand['filename']}（{top_cand['time']}）"
            else:
                reason = entry.get("reason") or ""
            self.tree.insert(
                "",
                "end",
                iid=key,
                values=(
                    mark,
                    entry.get("time") or "",
                    entry.get("sender") or "",
                    entry.get("kind_label") or "",
                    filename,
                    st_lbl,
                    reason,
                ),
            )

        if self.filtered_entries:
            target = next((iid for iid in prev_sel if iid in self.entry_by_key and self.tree.exists(iid)), None)
            if target is None:
                target = self.filtered_entries[0]["key"]
            self.tree.selection_set(target)
            self.tree.focus(target)
            self._render_context_for_entry(self.entry_by_key.get(target))
        else:
            self._render_context_for_entry(None)
        self._update_status_summary()

    def _update_status_summary(self) -> None:
        if self.current_chat is None:
            return
        self.status_var.set(
            f"当前显示 {len(self.filtered_entries)}/{len(self.all_entries)} 项 ｜ 已勾选 {len(self._checked)} 项"
        )

    def _toggle_key(self, key: str, *, force: bool | None = None) -> None:
        if not self.tree.exists(key):
            return
        if force is True:
            self._checked.add(key)
        elif force is False:
            self._checked.discard(key)
        elif key in self._checked:
            self._checked.remove(key)
        else:
            self._checked.add(key)

        vals = list(self.tree.item(key, "values"))
        if vals:
            vals[0] = "√" if key in self._checked else ""
            self.tree.item(key, values=vals)
        self._update_status_summary()
        self._update_action_states()

    def _on_tree_click(self, event) -> None:
        row_id = self.tree.identify_row(event.y)
        if not row_id:
            return
        col = self.tree.identify_column(event.x)
        shift_held = bool(getattr(event, "state", 0) & 0x0001)
        if shift_held and self._last_anchor_key and self.tree.exists(self._last_anchor_key):
            order = [e["key"] for e in self.filtered_entries]
            if row_id in order and self._last_anchor_key in order:
                a, b = order.index(self._last_anchor_key), order.index(row_id)
                lo, hi = min(a, b), max(a, b)
                for k in order[lo : hi + 1]:
                    self._toggle_key(k, force=True)
                self._last_anchor_key = row_id
                return
        self._last_anchor_key = row_id
        if col == "#1":
            self._toggle_key(row_id)

    def _on_space_toggle(self, _event=None) -> str:
        sel = list(self.tree.selection()) or ([self.tree.focus()] if self.tree.focus() else [])
        for iid in sel:
            if iid:
                self._toggle_key(iid)
        return "break"

    def select_all_filtered(self) -> None:
        for entry in self.filtered_entries:
            self._checked.add(entry["key"])
        self._refresh_tree()

    def clear_checked(self) -> None:
        self._checked.clear()
        self._refresh_tree()

    def selected_entry(self) -> dict | None:
        sel = self.tree.selection()
        if sel:
            return self.entry_by_key.get(sel[0])
        foc = self.tree.focus()
        if foc:
            return self.entry_by_key.get(foc)
        return None

    def _on_tree_select(self, _event=None) -> None:
        self._render_context_for_entry(self.selected_entry())

    def _update_action_states(self) -> None:
        entry = self.selected_entry()
        targets = self._target_entries_for_action()
        can_reuse = bool(
            entry
            and (entry.get("triage_status") or "pending") == "pending"
            and entry.get("duplicate_candidates")
        )
        can_manual = entry is not None
        can_paste = bool(entry and entry.get("kind") == "image")
        can_undo = any(e.get("triage_status") in {"manual", "reused"} for e in targets)

        self.reuse_file_btn.configure(state="normal" if can_reuse else "disabled")
        self.manual_file_btn.configure(state="normal" if can_manual else "disabled")
        self.paste_clipboard_btn.configure(state="normal" if can_paste else "disabled")
        self.undo_backfill_btn.configure(state="normal" if can_undo else "disabled")

    def _render_context_for_entry(self, entry: dict | None) -> None:
        self.context_text.configure(state="normal")
        self.context_text.delete("1.0", "end")
        if entry is None:
            self.context_text.insert("end", "（未选中任何附件条目）", "ctx_boundary")
            self.context_text.configure(state="disabled")
            self._update_locate_buttons_state(None)
            self._update_action_states()
            return

        before = entry.get("before_context") or []
        after = entry.get("after_context") or []

        if not before:
            self.context_text.insert("end", "── 已到会话第一条消息 ──\n", "ctx_boundary")
        for item in before:
            self.context_text.insert("end", f"[{item['time']}] {item['sender']}：", "ctx_meta")
            self.context_text.insert("end", f"{item['display']}\n")

        fname = f" {entry['filename']}" if entry.get("filename") else ""
        st = entry.get("triage_status") or "pending"
        st_lbl = "疑似重复" if (st == "pending" and entry.get("is_suspected_duplicate")) else STATUS_DISPLAY_LABELS.get(st, "")
        cur_line = f"▶ [{entry['time']}] {entry['sender']}：[{entry['kind_label']}{fname}]（{st_lbl}｜{entry.get('reason') or ''}）\n"
        self.context_text.insert("end", cur_line, "ctx_current")

        for item in after:
            self.context_text.insert("end", f"[{item['time']}] {item['sender']}：", "ctx_meta")
            self.context_text.insert("end", f"{item['display']}\n")
        if not after:
            self.context_text.insert("end", "── 已到会话最后一条消息 ──\n", "ctx_boundary")
        locate_hint = str(entry.get("locate_hint") or "").strip()
        if locate_hint:
            self.context_text.insert("end", f"── 定位线索：{locate_hint} ──\n", "ctx_boundary")

        dup_cands = entry.get("duplicate_candidates") or []
        if dup_cands:
            self.context_text.insert("end", "── 同会话疑似重复候选（点击「复用已导出文件」可一键绑定） ──\n", "ctx_boundary")
            for idx_c, cand in enumerate(dup_cands, 1):
                tag_note = "（最近）" if idx_c == 1 else ""
                self.context_text.insert(
                    "end",
                    f"  {idx_c}. [{cand.get('time') or ''}] {cand.get('sender') or '未知'}：{cand.get('filename') or ''}（{cand.get('rel_path') or ''}）{tag_note}\n",
                    "ctx_meta",
                )

        self.context_text.configure(state="disabled")
        self._update_locate_buttons_state(entry)
        self._update_action_states()

    def _update_locate_buttons_state(self, entry: dict | None) -> None:
        has_entry = entry is not None
        has_filename = bool(entry and str(entry.get("filename_cue") or "").strip())
        if hasattr(self, "copy_search_cue_btn"):
            self.copy_search_cue_btn.configure(state="normal" if has_entry else "disabled")
        if hasattr(self, "copy_filename_btn"):
            self.copy_filename_btn.configure(state="normal" if has_filename else "disabled")
        if hasattr(self, "open_preview_btn"):
            self.open_preview_btn.configure(state="normal" if has_entry else "disabled")

    def _copy_to_clipboard(self, text: str) -> None:
        self.clipboard_clear()
        self.clipboard_append(text)
        self.update_idletasks()

    def copy_search_cue(self) -> bool:
        """Copy the generated WeChat search cue for the selected entry to clipboard."""
        entry = self.selected_entry()
        cue = str(entry.get("search_cue") or "").strip() if entry else ""
        if not entry or not cue:
            self.status_var.set("当前未选中条目，无可复制的微信搜索词。")
            return False
        self._copy_to_clipboard(cue)
        if entry.get("cue_source") == "fallback_date_sender":
            self.status_var.set(f"已复制日期与发送者定位提示「{cue}」，可在微信中按日期翻找。")
        else:
            self.status_var.set(f"已复制微信搜索词「{cue}」，切到电脑微信 Ctrl+F 粘贴即可定位。")
        return True

    def copy_filename(self) -> bool:
        """Copy the attachment filename cue for the selected file entry to clipboard."""
        entry = self.selected_entry()
        fname = str(entry.get("filename_cue") or "").strip() if entry else ""
        if not entry or not fname:
            self.status_var.set("当前选中条目不是文件或没有可复制的文件名。")
            return False
        self._copy_to_clipboard(fname)
        self.status_var.set(f"已复制文件名「{fname}」，切到电脑微信 Ctrl+F 粘贴即可定位。")
        return True

    def open_selected_preview(self):
        """Open ChatPreview and jump/highlight the currently selected entry's message."""
        entry = self.selected_entry()
        if not entry or not self.current_chat:
            self.status_var.set("请先选中一条附件记录以打开聊天预览。")
            return None
        json_path = Path(self.current_chat["chat_dir"]) / "chat_full_parsed.json"
        kwargs = {
            "target_msg_key": entry.get("dedup_key"),
            "target_msg_index": entry.get("msg_index"),
        }
        if self._on_open_preview is not None:
            result = self._on_open_preview(json_path, **kwargs)
        else:
            import preview

            result = preview.open_chat_preview(self, json_path, **kwargs)
        self.status_var.set(f"已打开聊天预览并定位到 {entry.get('time') or ''}。")
        return result

    def get_context_text(self) -> str:
        return self.context_text.get("1.0", "end-1c")

    def _open_current_folder(self) -> None:
        if self.current_chat and self._on_open_path:
            self._on_open_path(Path(self.current_chat["chat_dir"]))

    def _target_entries_for_action(self) -> list[dict]:
        checked_targets = [e for e in self.filtered_entries if e["key"] in self._checked]
        if checked_targets:
            return checked_targets
        selected_keys = set(self.tree.selection())
        if selected_keys:
            return [e for e in self.filtered_entries if e["key"] in selected_keys]
        foc = self.tree.focus()
        if foc and foc in self.entry_by_key:
            return [self.entry_by_key[foc]]
        return []

    def _commit_chat_mutation(self, mutator_fn, *, success_msg: str) -> bool:
        if not self.current_chat:
            self.status_var.set("当前没有可操作的会话。")
            return False
        chat_dir = Path(self.current_chat["chat_dir"])
        username = self.current_chat.get("username") or None
        try:
            mutator_fn(chat_dir, username)
        except Exception as exc:
            self.status_var.set(f"操作失败：{exc}")
            return False
        self._reload_chats(target_chat_dir=chat_dir)
        self.status_var.set(success_msg)
        if self._on_changed:
            try:
                self._on_changed()
            except Exception:
                pass
        return True

    def _ignore_entries(self, targets: list[dict], *, empty_msg: str) -> None:
        if not targets:
            self.status_var.set(empty_msg)
            return
        reason = (self.ignore_reason_var.get() or "").strip() or attachment_triage.DEFAULT_IGNORE_REASON
        msgs = [e.get("msg") or e["dedup_key"] for e in targets]
        self._commit_chat_mutation(
            lambda chat_dir, username: attachment_triage.ignore_messages(
                chat_dir,
                msgs,
                reason=reason,
                sync_artifacts=True,
                out_root=self.out_root,
                username=username,
            ),
            success_msg=f"已忽略 {len(targets)} 项（原因：{reason}），已同步导出产物。",
        )

    def ignore_selected(self) -> None:
        """Immediately ignore checked/selected attachments with zero confirmation modal."""
        self._ignore_entries(
            self._target_entries_for_action(),
            empty_msg="请先勾选或选中要忽略的条目。",
        )

    def ignore_filtered(self) -> None:
        """Immediately ignore all currently filtered attachments with zero confirmation modal."""
        self._ignore_entries(
            list(self.filtered_entries),
            empty_msg="当前筛选结果为空，没有可忽略的条目。",
        )

    def restore_selected(self) -> None:
        """Restore checked/selected triaged attachments back to Pending Attachment state."""
        targets = [
            e
            for e in self._target_entries_for_action()
            if e.get("triage_status") in attachment_triage.VALID_STATUSES
        ]
        if not targets:
            self.status_var.set("请先勾选或选中已忽略/已处理的条目以恢复为待补。")
            return
        msgs = [e.get("msg") or e["dedup_key"] for e in targets]
        self._commit_chat_mutation(
            lambda chat_dir, username: attachment_triage.restore_messages_pending(
                chat_dir,
                msgs,
                delete_managed_manual_files=True,
                sync_artifacts=True,
                out_root=self.out_root,
                username=username,
            ),
            success_msg=f"已将 {len(targets)} 项恢复为待补附件，已同步导出产物。",
        )

    def _invoke_file_picker(self, entry: dict) -> str:
        if self._file_picker is not None:
            try:
                sig = inspect.signature(self._file_picker)
                params = sig.parameters.values()
                accepts_arg = any(
                    p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)
                    for p in params
                )
            except (TypeError, ValueError):
                accepts_arg = False
            picked = self._file_picker(entry) if accepts_arg else self._file_picker()
            return str(picked or "").strip()
        picked = filedialog.askopenfilename(
            parent=self,
            title=f"选择用于补齐的本地{entry.get('kind_label') or '文件'}",
            filetypes=_filetypes_for_kind(entry.get("kind") or "file"),
        )
        return str(picked or "").strip()

    def _invoke_clipboard_image_getter(self):
        getter = self._clipboard_image_getter or _default_clipboard_image_getter
        try:
            raw = getter()
        except Exception:
            return None
        return _normalize_clipboard_image_payload(raw)

    def reuse_selected_duplicate(self) -> None:
        """Bind the selected suspected-duplicate item to the most recent exported file in the same chat."""
        entry = self.selected_entry()
        if entry is None:
            self.status_var.set("请先选中一条疑似重复的待补附件。")
            return
        cands = entry.get("duplicate_candidates") or []
        if not cands:
            self.status_var.set("当前条目没有可复用的同会话同名已导出文件。")
            return
        chosen = cands[0]
        msg_or_key = entry.get("msg") or entry["dedup_key"]
        self._commit_chat_mutation(
            lambda chat_dir, username: attachment_triage.reuse_chat_file(
                chat_dir,
                msg_or_key,
                chosen["rel_path"],
                filename=chosen.get("filename") or entry.get("filename") or "",
                sync_artifacts=True,
                out_root=self.out_root,
                username=username,
            ),
            success_msg=f"已复用同会话已导出文件：{chosen.get('filename') or chosen['rel_path']}，已同步导出产物。",
        )

    def backfill_selected_file(self) -> None:
        """Pick a local file and copy it into managed triage storage for the selected entry."""
        entry = self.selected_entry()
        if entry is None:
            self.status_var.set("请先选中一条要补齐的附件条目。")
            return
        chosen_path = self._invoke_file_picker(entry)
        if not chosen_path:
            return
        msg_or_key = entry.get("msg") or entry["dedup_key"]
        kind = entry.get("kind") or "file"
        self._commit_chat_mutation(
            lambda chat_dir, username: attachment_triage.apply_manual_file(
                chat_dir,
                msg_or_key,
                chosen_path,
                kind=kind,
                sync_artifacts=True,
                out_root=self.out_root,
                username=username,
            ),
            success_msg=f"已用本地文件「{Path(chosen_path).name}」补齐，已同步导出产物。",
        )

    def paste_clipboard_image(self) -> None:
        """Paste an image from clipboard as PNG and bind it to the selected image entry."""
        entry = self.selected_entry()
        if entry is None:
            self.status_var.set("请先选中一条图片待补条目。")
            return
        if entry.get("kind") != "image":
            self.status_var.set("仅图片类附件支持粘贴剪贴板图片补齐，请改用「选择本地文件补齐」。")
            return
        payload = self._invoke_clipboard_image_getter()
        if payload is None:
            self.status_var.set("剪贴板中没有可用图片（请先截图或复制图片后再试）。")
            return
        msg_or_key = entry.get("msg") or entry["dedup_key"]
        self._commit_chat_mutation(
            lambda chat_dir, username: attachment_triage.apply_manual_image_bytes(
                chat_dir,
                msg_or_key,
                payload,
                sync_artifacts=True,
                out_root=self.out_root,
                username=username,
            ),
            success_msg="已从剪贴板粘贴图片补齐，已同步导出产物。",
        )

    def _on_ctrl_v(self, event=None):
        target_w = getattr(event, "widget", None)
        if target_w is None:
            try:
                target_w = self.focus_get()
            except Exception:
                target_w = None
        if isinstance(target_w, (tk.Entry, ttk.Entry)):
            return None
        self.paste_clipboard_image()
        return "break"

    def undo_selected_backfill(self) -> None:
        """Undo manual backfill or duplicate reuse for checked/selected items."""
        targets = [
            e
            for e in self._target_entries_for_action()
            if e.get("triage_status") in {"manual", "reused"}
        ]
        if not targets:
            self.status_var.set("请先勾选或选中已手动补齐或已复用的条目以撤销。")
            return
        msgs = [e.get("msg") or e["dedup_key"] for e in targets]
        self._commit_chat_mutation(
            lambda chat_dir, username: attachment_triage.restore_messages_pending(
                chat_dir,
                msgs,
                delete_managed_manual_files=True,
                sync_artifacts=True,
                out_root=self.out_root,
                username=username,
            ),
            success_msg=f"已撤销 {len(targets)} 项的补齐/复用并恢复为待补，已同步导出产物。",
        )


def open_triage_dialog(
    parent,
    out_root: Path | str,
    initial_chat_dir: Path | str | None = None,
    on_changed=None,
    *,
    on_open_preview=None,
    on_open_path=None,
    file_picker=None,
    clipboard_image_getter=None,
    modal: bool = True,
) -> AttachmentTriageDialog:
    """Create and display the AttachmentTriageDialog."""
    return AttachmentTriageDialog(
        parent,
        out_root,
        initial_chat_dir=initial_chat_dir,
        on_changed=on_changed,
        on_open_preview=on_open_preview,
        on_open_path=on_open_path,
        file_picker=file_picker,
        clipboard_image_getter=clipboard_image_getter,
        modal=modal,
    )
