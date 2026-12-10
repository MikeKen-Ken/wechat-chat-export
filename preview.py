# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import os
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

from PIL import Image, ImageTk

import export_range
import ui_theme
from window_utils import place_child_window, resolve_active_modal_parent


def _normalize_target_key(target_msg_key) -> tuple | None:
    if target_msg_key is None:
        return None
    if isinstance(target_msg_key, (list, tuple)):
        return tuple(target_msg_key)
    if isinstance(target_msg_key, str):
        raw = target_msg_key.strip()
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except (ValueError, json.JSONDecodeError):
            return None
        if isinstance(parsed, list):
            return tuple(parsed)
    return None


def _resolve_target_index(messages: list, target_msg_key, target_msg_index) -> int | None:
    if not messages:
        return None
    key_tuple = _normalize_target_key(target_msg_key)
    idx_int: int | None = None
    if target_msg_index is not None:
        try:
            candidate = int(target_msg_index)
            if 0 <= candidate < len(messages):
                idx_int = candidate
        except (TypeError, ValueError):
            idx_int = None

    if idx_int is not None and isinstance(messages[idx_int], dict):
        if key_tuple is None or export_range.msg_dedup_key(messages[idx_int]) == key_tuple:
            return idx_int

    if key_tuple is not None:
        for i, msg in enumerate(messages):
            if isinstance(msg, dict) and export_range.msg_dedup_key(msg) == key_tuple:
                return i

    return idx_int


class ChatPreview(tk.Toplevel):
    PAGE_SIZE = 100
    MAX_WINDOW_SIZE = 500
    MAX_IMAGE_CACHE = 200

    def __init__(
        self,
        parent,
        json_path,
        *,
        target_msg_key=None,
        target_msg_index=None,
        modal: bool | None = None,
    ):
        effective_parent, has_active_grab = resolve_active_modal_parent(parent)
        effective_modal = has_active_grab if modal is None else bool(modal)
        super().__init__(effective_parent)
        self.withdraw()
        self.title("聊天预览")
        self.minsize(720, 520)
        self.transient(effective_parent)
        self._is_modal = effective_modal

        self.json_path = Path(json_path)
        self.chat_dir = self.json_path.parent
        with self.json_path.open("r", encoding="utf-8-sig") as f:
            data = json.load(f)

        self.chat_name = data.get("chat_name") or self.chat_dir.name
        self.messages = data.get("messages") or []
        self.target_msg_index = _resolve_target_index(
            self.messages, target_msg_key, target_msg_index
        )
        self.target_msg_range: tuple[str, str] | None = None
        total = len(self.messages)
        if self.target_msg_index is not None:
            half = self.PAGE_SIZE // 2
            self.start_index = max(0, self.target_msg_index - half)
            self.end_index = min(total, self.start_index + self.PAGE_SIZE)
            if self.end_index == total:
                self.start_index = max(0, self.end_index - self.PAGE_SIZE)
        else:
            self.end_index = total
            self.start_index = max(0, total - self.PAGE_SIZE)

        # Thumbnail cache avoids decoding the same image again when loading older/newer pages.
        self.image_cache = {}
        self.embedded_widgets = []
        self.separator_widgets = []

        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)

        top = ttk.Frame(self, padding=(14, 12, 14, 8))
        top.grid(row=0, column=0, sticky="ew")
        top.grid_columnconfigure(1, weight=1)

        ttk.Label(
            top,
            text=self.chat_name,
            font=("Microsoft YaHei UI", 14, "bold"),
        ).grid(row=0, column=0, sticky="w")

        controls = ttk.Frame(top)
        controls.grid(row=0, column=1, sticky="e")

        self.load_btn = ttk.Button(
            controls,
            text="加载更早消息",
            command=self._load_older,
        )
        self.load_btn.pack(side="left", padx=(0, 6))

        self.load_newer_btn = ttk.Button(
            controls,
            text="加载更新消息",
            command=self._load_newer,
        )
        self.load_newer_btn.pack(side="left", padx=(0, 12))

        self.count_label = ttk.Label(controls, text="")
        self.count_label.pack(side="left")

        body = ttk.Frame(self)
        body.grid(row=1, column=0, sticky="nsew")
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(0, weight=1)

        # Use a native Text widget instead of hundreds of nested Frames on a Canvas.
        # It scrolls much more smoothly for long chats and avoids transparent ttk
        # areas exposing a black Canvas background on some Windows themes.
        bg = self.cget("background")
        self.text = tk.Text(
            body,
            wrap="word",
            undo=False,
            borderwidth=0,
            highlightthickness=0,
            relief="flat",
            background=bg,
            foreground=ui_theme.color("text"),
            insertbackground=ui_theme.color("text"),
            padx=22,
            pady=12,
            spacing1=0,
            spacing2=0,
            spacing3=0,
            cursor="arrow",
        )
        self.scrollbar = ttk.Scrollbar(body, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=self.scrollbar.set)
        self.text.grid(row=0, column=0, sticky="nsew")
        self.scrollbar.grid(row=0, column=1, sticky="ns")

        self._configure_tags()

        self.protocol("WM_DELETE_WINDOW", self._close)
        self._render()
        place_child_window(
            self,
            effective_parent,
            width=920,
            height=720,
            min_size=(720, 520),
            modal=effective_modal,
        )
        if self.target_msg_range is not None:
            self.update_idletasks()
            self._scroll_to_target()
            self.after(80, self._scroll_to_target)
        else:
            self.after(80, self._scroll_to_bottom)

    def _configure_tags(self):
        self.text.tag_configure(
            "date",
            font=("Microsoft YaHei UI", 10, "bold"),
            justify="center",
            spacing1=14,
            spacing3=8,
        )
        self.text.tag_configure(
            "sender",
            font=("Microsoft YaHei UI", 10, "bold"),
            spacing1=10,
            spacing3=3,
        )
        self.text.tag_configure(
            "content",
            font=("Microsoft YaHei UI", 10),
            lmargin1=0,
            lmargin2=0,
            spacing3=4,
        )
        self.text.tag_configure(
            "transcript",
            font=("Microsoft YaHei UI", 9),
            foreground=ui_theme.color("transcript"),
            lmargin1=16,
            lmargin2=16,
            spacing3=4,
        )
        self.text.tag_configure(
            "separator_pad",
            font=("Microsoft YaHei UI", -6),
            spacing1=0,
            spacing3=0,
        )
        self.text.tag_configure(
            "separator",
            background=ui_theme.color("divider"),
            font=("Microsoft YaHei UI", -1),
            spacing1=0,
            spacing3=0,
        )
        self.text.tag_configure(
            "target_highlight",
            background=ui_theme.color("warn_bg"),
            foreground=ui_theme.color("strong"),
        )
        self.text.tag_raise("target_highlight")

    def _scroll_to_bottom(self):
        try:
            self.text.yview_moveto(1.0)
        except tk.TclError:
            pass

    def _scroll_to_target(self):
        if self.target_msg_range is None:
            return
        start_idx, _end_idx = self.target_msg_range
        try:
            self.text.see(start_idx)
        except tk.TclError:
            pass

    def _close(self):
        self.image_cache.clear()
        self.embedded_widgets.clear()
        self.destroy()

    def _set_editable(self, editable: bool):
        self.text.configure(state="normal" if editable else "disabled")

    def _render(self):
        # Rebuilding a Text document is cheap even for hundreds/thousands of
        # normal text messages, unlike rebuilding thousands of nested widgets.
        if len(self.image_cache) > self.MAX_IMAGE_CACHE:
            self.image_cache.clear()
        self._set_editable(True)
        self.text.delete("1.0", "end")
        self.embedded_widgets.clear()
        self.separator_widgets.clear()

        total = len(self.messages)
        if total == 0:
            self.count_label.configure(text="显示 0/0 条")
        elif self.end_index < total:
            self.count_label.configure(
                text=f"第 {self.start_index + 1}-{self.end_index} / 共 {total} 条"
            )
        else:
            shown = self.end_index - self.start_index
            self.count_label.configure(text=f"显示 {shown}/{total} 条")

        remaining = self.start_index
        if remaining > 0:
            n = min(self.PAGE_SIZE, remaining)
            self.load_btn.configure(
                state="normal",
                text=f"加载更早 {n} 条消息",
            )
        else:
            self.load_btn.configure(
                state="disabled",
                text="已加载全部消息" if self.end_index >= total else "已到最早消息",
            )

        newer_remaining = max(0, total - self.end_index)
        if newer_remaining > 0:
            n_newer = min(self.PAGE_SIZE, newer_remaining)
            self.load_newer_btn.configure(
                state="normal",
                text=f"加载更新 {n_newer} 条消息",
            )
        else:
            self.load_newer_btn.configure(
                state="disabled",
                text="已到最新消息",
            )

        self.target_msg_range = None
        last_date = None
        for offset, msg in enumerate(self.messages[self.start_index:self.end_index]):
            abs_idx = self.start_index + offset
            time_text = str(msg.get("time") or "")
            date = time_text[:10] if len(time_text) >= 10 else ""
            if date and date != last_date:
                if self.text.index("end-1c") != "1.0":
                    self.text.insert("end", "\n")
                self.text.insert("end", f"{date}\n", "date")
                last_date = date
            msg_start = self.text.index("end-1c")
            body_end = self._render_message(msg)
            if self.target_msg_index is not None and abs_idx == self.target_msg_index:
                self.target_msg_range = (msg_start, body_end)
                self.text.tag_add("target_highlight", msg_start, body_end)

        self._set_editable(False)

    def _load_older(self):
        if self.start_index <= 0:
            return
        self.start_index = max(0, self.start_index - self.PAGE_SIZE)
        if self.end_index - self.start_index > self.MAX_WINDOW_SIZE:
            self.end_index = self.start_index + self.MAX_WINDOW_SIZE
        self._render()
        # New page starts at the top so the newly loaded older messages are visible.
        self.after_idle(lambda: self.text.yview_moveto(0.0))

    def _load_newer(self):
        total = len(self.messages)
        if self.end_index >= total:
            return
        self.end_index = min(total, self.end_index + self.PAGE_SIZE)
        if self.end_index - self.start_index > self.MAX_WINDOW_SIZE:
            self.start_index = self.end_index - self.MAX_WINDOW_SIZE
        self._render()
        self.after_idle(lambda: self.text.yview_moveto(1.0))

    def _render_message(self, msg):
        time_text = str(msg.get("time") or "")
        time_only = time_text[11:19] if len(time_text) >= 19 else time_text
        sender = msg.get("sender") or "未知"

        self.text.insert("end", f"{time_only} | {sender}\n", "sender")

        content = str(msg.get("content") or "")
        if content and content not in {"[图片]", "[语音]", "[视频]"}:
            self.text.insert("end", content.rstrip() + "\n", "content")

        media = msg.get("media") or {}
        if media.get("available") and media.get("path"):
            full = self.chat_dir / Path(media["path"])
            kind = media.get("kind")
            if kind == "image":
                self._render_image(full)
            elif kind == "file":
                label = media.get("name") or full.name
                self._insert_button(
                    f"打开文件：{label}",
                    lambda p=full: self._open_path(p),
                )
            elif kind == "voice":
                label = "播放语音" if full.suffix.lower() == ".wav" else "打开语音文件"
                self._insert_button(
                    label,
                    lambda p=full: self._open_path(p),
                )
            elif kind == "video":
                self._insert_button(
                    "播放视频",
                    lambda p=full: self._open_path(p),
                )

        transcript = msg.get("transcript") or media.get("transcript")
        if transcript:
            source = msg.get("transcript_source") or media.get("transcript_source")
            label = "语音转文字（本地识别）" if source == "local_asr" else "语音转文字"
            self.text.insert(
                "end",
                f"{label}：{transcript}\n",
                "transcript",
            )

        body_end = self.text.index("end-1c")
        self._insert_separator()
        return body_end

    def _insert_separator(self):
        # Lightweight pure-text 1 px divider tag avoids creating thousands of
        # tk.Frame child windows and O(N^2) <Configure>/after_idle resize loops.
        self.text.insert("end", "\n", "separator_pad")
        self.text.insert("end", "\n", "separator")

    def _resize_separators(self, _event=None):
        return

    def _insert_button(self, text, command):
        button = ttk.Button(self.text, text=text, command=command)
        self.embedded_widgets.append(button)
        self.text.window_create("end", window=button, padx=0, pady=4)
        self.text.insert("end", "\n")

    def _render_image(self, path: Path):
        if not path.exists():
            self.text.insert("end", "[图片文件不存在]\n", "content")
            return

        key = str(path.resolve()).lower()
        photo = self.image_cache.get(key)
        if photo is None:
            try:
                with Image.open(path) as im:
                    image = im.convert("RGB")
                    image.thumbnail((600, 420), Image.Resampling.LANCZOS)
                    photo = ImageTk.PhotoImage(image)
                self.image_cache[key] = photo
            except Exception:
                self._insert_button(
                    "打开图片",
                    lambda p=path: self._open_path(p),
                )
                return

        # Only image messages create a small widget; normal text messages no longer do.
        label = tk.Label(
            self.text,
            image=photo,
            borderwidth=0,
            highlightthickness=0,
            cursor="hand2",
            background=self.text.cget("background"),
        )
        label.bind("<Button-1>", lambda _e, p=path: self._open_path(p))
        self.embedded_widgets.append(label)
        self.text.window_create("end", window=label, padx=0, pady=5)
        self.text.insert("end", "\n")

    def _open_path(self, path: Path):
        if not path.exists():
            messagebox.showwarning("聊天预览", f"文件不存在：\n{path}", parent=self)
            return
        try:
            os.startfile(str(path))
        except Exception as exc:
            messagebox.showerror("聊天预览", f"无法打开：\n{exc}", parent=self)


def open_chat_preview(
    parent,
    json_path,
    *,
    target_msg_key=None,
    target_msg_index=None,
    modal: bool | None = None,
):
    effective_parent, has_active_grab = resolve_active_modal_parent(parent)
    effective_modal = has_active_grab if modal is None else bool(modal)
    path = Path(json_path)
    if not path.exists():
        messagebox.showwarning("聊天预览", "没有找到导出的 JSON。", parent=effective_parent)
        return None
    return ChatPreview(
        effective_parent,
        path,
        target_msg_key=target_msg_key,
        target_msg_index=target_msg_index,
        modal=effective_modal,
    )
