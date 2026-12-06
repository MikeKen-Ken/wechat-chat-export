# -*- coding: utf-8 -*-
"""GUI dialog for configuring daily scheduled incremental exports."""
from __future__ import annotations

import os
import threading
import tkinter as tk
from tkinter import messagebox, ttk

import ui_theme

from app_log_ui import EventLogDialog
from event_log import append_event
from exporter_core import list_available_chats
from scheduler import (
    INTERVAL_HOURS_CHOICES,
    describe_schedule_triggers,
    load_schedule,
    query_windows_task,
    register_windows_task,
    run_scheduled_export,
    save_schedule,
    schedule_log_path,
    unregister_windows_task,
    validate_interval_hours,
    validate_time_hhmm,
)
from window_utils import place_child_window


_INTERVAL_LABELS = {
    h: (f"每 {h} 小时（推荐）" if h == 2 else f"每 {h} 小时")
    for h in INTERVAL_HOURS_CHOICES
}


class MultiChatPickerDialog(tk.Toplevel):
    """Searchable multi-select chat picker dialog for contacts & groups."""

    def __init__(self, parent, chats: list[dict], existing_keys: set[tuple[str, str]] | None = None):
        super().__init__(parent)
        self.withdraw()
        self.title("添加定时导出好友/群聊（可多选）")
        self.minsize(540, 380)
        self.transient(parent)

        self.all_chats = list(chats)
        self.selected: list[dict] = []
        self._checked: set[int] = set()
        existing = existing_keys or set()
        for idx, c in enumerate(self.all_chats):
            uname = str(c.get("username") or "").strip()
            name = str(c.get("name") or "").strip()
            if (uname and ("u", uname) in existing) or (name and ("n", name) in existing):
                self._checked.add(idx)

        root = ttk.Frame(self, padding=12)
        root.pack(fill="both", expand=True)
        root.grid_columnconfigure(0, weight=1)
        root.grid_rowconfigure(1, weight=1)

        top = ttk.Frame(root)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        top.grid_columnconfigure(1, weight=1)
        ttk.Label(top, text="搜索：").grid(row=0, column=0, sticky="w")
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._refresh_tree())
        self.search_entry = ttk.Entry(top, textvariable=self.search_var)
        self.search_entry.grid(row=0, column=1, sticky="ew", padx=(6, 8))
        ttk.Button(top, text="全选当前", command=self._select_filtered).grid(row=0, column=2, padx=(0, 4))
        ttk.Button(top, text="清空当前", command=self._clear_filtered).grid(row=0, column=3)

        table_box = ttk.Frame(root)
        table_box.grid(row=1, column=0, sticky="nsew")
        table_box.grid_columnconfigure(0, weight=1)
        table_box.grid_rowconfigure(0, weight=1)

        cols = ("checked", "kind", "name", "username", "last_time")
        self.tree = ttk.Treeview(table_box, columns=cols, show="headings", selectmode="browse")
        self.tree.heading("checked", text="选中")
        self.tree.heading("kind", text="类型")
        self.tree.heading("name", text="备注 / 群名称")
        self.tree.heading("username", text="微信 ID")
        self.tree.heading("last_time", text="最近消息")
        self.tree.column("checked", width=52, anchor="center", stretch=False)
        self.tree.column("kind", width=58, anchor="center", stretch=False)
        self.tree.column("name", width=220, anchor="w")
        self.tree.column("username", width=170, anchor="w")
        self.tree.column("last_time", width=110, anchor="center", stretch=False)

        ys = ttk.Scrollbar(table_box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ys.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<ButtonRelease-1>", self._on_click_row)
        self.tree.bind("<space>", self._toggle_focused)
        self.tree.bind("<Return>", lambda _e: self._confirm())

        btns = ttk.Frame(root)
        btns.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        self.count_label = ttk.Label(btns, text="", foreground=ui_theme.color("secondary"))
        self.count_label.pack(side="left")
        ttk.Button(btns, text="取消", command=self.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(
            btns,
            text="确定添加",
            command=self._confirm,
            style=ui_theme.accent_button_style(btns),
        ).pack(side="right")

        self._filtered_indices: list[int] = []
        self._refresh_tree()
        place_child_window(
            self,
            parent,
            width=640,
            height=480,
            min_size=(540, 380),
            modal=True,
        )
        self.search_entry.focus_set()

    def _refresh_tree(self):
        kw = self.search_var.get().strip().lower()
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self._filtered_indices.clear()

        for idx, c in enumerate(self.all_chats):
            name = str(c.get("name") or "")
            uname = str(c.get("username") or "")
            kind = "群聊" if c.get("is_group") else "私聊"
            members_text = " ".join(str(m) for m in (c.get("members") or []))
            if kw and (
                kw not in name.lower()
                and kw not in uname.lower()
                and kw not in kind
                and kw not in members_text.lower()
            ):
                continue
            self._filtered_indices.append(idx)
            mark = "√" if idx in self._checked else ""
            self.tree.insert(
                "",
                "end",
                iid=str(idx),
                values=(mark, kind, name, uname, c.get("last_time_text") or ""),
            )
        self.count_label.configure(text=f"已勾选 {len(self._checked)} 项（支持点击行快速勾选）")

    def _on_click_row(self, event):
        row_id = self.tree.identify_row(event.y)
        if not row_id:
            return
        idx = int(row_id)
        self._toggle_idx(idx)

    def _toggle_focused(self, _event=None):
        sel = self.tree.selection()
        if sel:
            self._toggle_idx(int(sel[0]))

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
        self.count_label.configure(text=f"已勾选 {len(self._checked)} 项（支持点击行快速勾选）")

    def _select_filtered(self):
        self._checked.update(self._filtered_indices)
        self._refresh_tree()

    def _clear_filtered(self):
        for idx in self._filtered_indices:
            self._checked.discard(idx)
        self._refresh_tree()

    def _confirm(self):
        self.selected = [
            {
                "name": str(self.all_chats[i].get("name") or self.all_chats[i].get("username") or ""),
                "username": str(self.all_chats[i].get("username") or ""),
                "is_group": bool(self.all_chats[i].get("is_group")),
            }
            for i in sorted(self._checked)
        ]
        self.destroy()


class ScheduleDialog(tk.Toplevel):
    """Configuration dialog for daily & interval automated incremental exports."""

    def __init__(
        self,
        parent,
        *,
        db_dir_getter=None,
        current_contact_getter=None,
        current_contacts_getter=None,
        current_name_getter=None,
        log_fn=None,
        on_saved=None,
        on_run_state_change=None,
    ):
        super().__init__(parent)
        self.withdraw()
        self.title("定时自动增量导出设置")
        self.minsize(620, 500)
        self.transient(parent)

        self._db_dir_getter = db_dir_getter
        self._current_contact_getter = current_contact_getter
        self._current_contacts_getter = current_contacts_getter
        self._current_name_getter = current_name_getter
        self._log_fn = log_fn
        self._on_saved = on_saved
        self._on_run_state_change = on_run_state_change
        self._cfg = load_schedule()
        self._targets: list[dict] = list(self._cfg.get("chats") or [])
        self._busy = False

        root = ttk.Frame(self, padding=14)
        root.pack(fill="both", expand=True)
        root.grid_columnconfigure(0, weight=1)
        root.grid_rowconfigure(2, weight=1)

        status_box = ttk.LabelFrame(root, text="当前定时任务状态", padding=10)
        status_box.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        self.status_label = ttk.Label(status_box, text="正在查询 Windows 任务计划…", justify="left")
        self.status_label.pack(anchor="w")

        opt_box = ttk.LabelFrame(root, text="触发设置（每日定时与按频率可独立开启/关闭，后台静默增量导出）", padding=10)
        opt_box.grid(row=1, column=0, sticky="ew", pady=(0, 10))

        row1 = ttk.Frame(opt_box)
        row1.pack(fill="x", pady=(0, 6))
        self.daily_enabled_var = tk.BooleanVar(value=bool(self._cfg.get("daily_enabled")))
        ttk.Checkbutton(
            row1,
            text="开启每日固定时间导出",
            variable=self.daily_enabled_var,
            command=self._sync_trigger_controls,
        ).pack(side="left")

        ttk.Label(row1, text="   每日时间：").pack(side="left")
        hh, mm = (str(self._cfg.get("time") or "22:00").split(":", 1) + ["00"])[:2]
        self.hour_var = tk.StringVar(value=hh)
        self.min_var = tk.StringVar(value=mm)
        self.hour_spin = ttk.Spinbox(row1, from_=0, to=23, format="%02.0f", textvariable=self.hour_var, width=4)
        self.hour_spin.pack(side="left")
        ttk.Label(row1, text=" : ").pack(side="left")
        self.min_spin = ttk.Spinbox(row1, from_=0, to=59, format="%02.0f", textvariable=self.min_var, width=4)
        self.min_spin.pack(side="left")

        row2 = ttk.Frame(opt_box)
        row2.pack(fill="x", pady=(0, 6))
        self.interval_enabled_var = tk.BooleanVar(value=bool(self._cfg.get("interval_enabled")))
        ttk.Checkbutton(
            row2,
            text="开启按频率间隔自动检查",
            variable=self.interval_enabled_var,
            command=self._sync_trigger_controls,
        ).pack(side="left")

        ttk.Label(row2, text="   间隔频率：").pack(side="left")
        try:
            saved_hours = validate_interval_hours(self._cfg.get("interval_hours", 2))
        except ValueError:
            saved_hours = 2
        self._hours_by_label = {label: h for h, label in _INTERVAL_LABELS.items()}
        init_interval_label = _INTERVAL_LABELS.get(saved_hours, f"每 {saved_hours} 小时")
        if init_interval_label not in self._hours_by_label:
            self._hours_by_label[init_interval_label] = saved_hours
        self.interval_label_var = tk.StringVar(value=init_interval_label)
        self.interval_combo = ttk.Combobox(
            row2,
            textvariable=self.interval_label_var,
            values=list(self._hours_by_label.keys()),
            state="readonly",
            width=18,
        )
        self.interval_combo.pack(side="left")

        self.catch_up_var = tk.BooleanVar(value=bool(self._cfg.get("catch_up", True)))
        ttk.Checkbutton(
            opt_box,
            text="如果到点时电脑关机/休眠，下次开机登录后自动补跑一次",
            variable=self.catch_up_var,
        ).pack(anchor="w")
        ttk.Label(
            opt_box,
            text="说明：两个开关可单独或同时开启；无新消息时会自动快速跳过并折叠日志，需保持 PC 微信登录运行。",
            foreground=ui_theme.color("muted"),
        ).pack(anchor="w", pady=(4, 0))

        list_box = ttk.LabelFrame(root, text="指定定时自动导出的好友与群聊", padding=10)
        list_box.grid(row=2, column=0, sticky="nsew", pady=(0, 10))
        list_box.grid_columnconfigure(0, weight=1)
        list_box.grid_rowconfigure(1, weight=1)

        tbar = ttk.Frame(list_box)
        tbar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        self.pick_multi_btn = ttk.Button(tbar, text="从微信会话添加…", command=self._add_from_wechat)
        self.pick_multi_btn.pack(side="left", padx=(0, 6))
        cur_sel = self._current_contacts_getter() if self._current_contacts_getter else []
        add_btn_text = f"添加主界面选中({len(cur_sel)})" if len(cur_sel) > 1 else "添加当前会话"
        self.add_cur_btn = ttk.Button(tbar, text=add_btn_text, command=self._add_current_chat)
        self.add_cur_btn.pack(side="left", padx=(0, 6))
        ttk.Button(tbar, text="移除选中", command=self._remove_selected).pack(side="left")

        tree_wrap = ttk.Frame(list_box)
        tree_wrap.grid(row=1, column=0, sticky="nsew")
        tree_wrap.grid_columnconfigure(0, weight=1)
        tree_wrap.grid_rowconfigure(0, weight=1)

        self.tree = ttk.Treeview(tree_wrap, columns=("kind", "name", "username"), show="headings", selectmode="extended")
        self.tree.heading("kind", text="类型")
        self.tree.heading("name", text="备注 / 群名称")
        self.tree.heading("username", text="微信 ID")
        self.tree.column("kind", width=64, anchor="center", stretch=False)
        self.tree.column("name", width=250, anchor="w")
        self.tree.column("username", width=260, anchor="w")
        ys = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ys.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")

        bottom = ttk.Frame(root)
        bottom.grid(row=3, column=0, sticky="ew")
        self.run_now_btn = ttk.Button(bottom, text="立即试跑一次", command=self._run_now)
        self.run_now_btn.pack(side="left", padx=(0, 6))
        ttk.Button(bottom, text="查看运行日志", command=self._open_log).pack(side="left")
        ttk.Button(bottom, text="关闭", command=self.destroy).pack(side="right", padx=(6, 0))
        self.save_btn = ttk.Button(
            bottom,
            text="保存并生效",
            command=self._save_and_apply,
            style=ui_theme.accent_button_style(bottom),
        )
        self.save_btn.pack(side="right")

        self._sync_trigger_controls()
        self._refresh_target_tree()
        self._refresh_status_banner()
        place_child_window(
            self,
            parent,
            width=700,
            height=580,
            min_size=(620, 500),
            modal=True,
        )

    def _sync_trigger_controls(self):
        daily_state = "normal" if self.daily_enabled_var.get() else "disabled"
        self.hour_spin.configure(state=daily_state)
        self.min_spin.configure(state=daily_state)
        interval_state = "readonly" if self.interval_enabled_var.get() else "disabled"
        self.interval_combo.configure(state=interval_state)

    def _refresh_status_banner(self):
        task_info = query_windows_task()
        if task_info.get("registered"):
            trig_desc = describe_schedule_triggers(self._cfg)
            reg_text = f"Windows 计划任务：已注册（{trig_desc}）"
        else:
            reg_text = "Windows 计划任务：未注册"
        last_at = self._cfg.get("last_run_at") or "尚未运行"
        last_sum = self._cfg.get("last_summary") or "—"
        self.status_label.configure(text=f"{reg_text}\n上次运行：{last_at}  |  结果：{last_sum}")

    def _refresh_target_tree(self):
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        for idx, item in enumerate(self._targets):
            kind = "群聊" if item.get("is_group") else "私聊"
            self.tree.insert("", "end", iid=str(idx), values=(kind, item.get("name") or "", item.get("username") or ""))

    def _merge_targets(self, additions: list[dict]):
        seen = {
            ("u", x["username"]) if x.get("username") else ("n", x.get("name") or "")
            for x in self._targets
        }
        added = 0
        for item in additions:
            uname = str(item.get("username") or "").strip()
            name = str(item.get("name") or "").strip()
            if not name and not uname:
                continue
            key = ("u", uname) if uname else ("n", name)
            if key in seen:
                continue
            seen.add(key)
            self._targets.append({
                "name": name or uname,
                "username": uname,
                "is_group": bool(item.get("is_group")) or uname.endswith("@chatroom"),
            })
            added += 1
        self._refresh_target_tree()
        return added

    def _add_current_chat(self):
        selected_list = self._current_contacts_getter() if self._current_contacts_getter else []
        if selected_list:
            added = self._merge_targets(selected_list)
            if added == 0:
                messagebox.showinfo("提示", "主界面选中的会话都已在定时列表里了。", parent=self)
            elif len(selected_list) > 1:
                messagebox.showinfo("已添加", f"已从主界面选中列表添加 {added} 个新会话到定时导出列表。", parent=self)
            return

        contact = self._current_contact_getter() if self._current_contact_getter else None
        name = self._current_name_getter().strip() if self._current_name_getter else ""
        if contact is not None:
            cand = {
                "name": contact.get("name") or contact.get("username") or name,
                "username": contact.get("username") or "",
                "is_group": bool(contact.get("is_group")),
            }
        elif name:
            cand = {"name": name, "username": "", "is_group": False}
        else:
            messagebox.showinfo("提示", "主界面当前还没有输入或选中任何会话。", parent=self)
            return
        added = self._merge_targets([cand])
        if added == 0:
            messagebox.showinfo("提示", f"「{cand['name']}」已在定时列表里了。", parent=self)

    def _add_from_wechat(self):
        if self._busy:
            return
        self._busy = True
        self.pick_multi_btn.configure(state="disabled")
        db_dir = self._db_dir_getter().strip() if self._db_dir_getter else ""

        def _worker():
            try:
                chats = list_available_chats(db_dir=db_dir or None)
                self.after(0, lambda: self._on_chats_loaded(chats, None))
            except Exception as exc:
                self.after(0, lambda e=exc: self._on_chats_loaded([], f"{type(e).__name__}: {e}"))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_chats_loaded(self, chats: list[dict], err: str | None):
        self._busy = False
        if not self.winfo_exists():
            return
        self.pick_multi_btn.configure(state="normal")
        if err:
            messagebox.showerror("加载会话失败", err, parent=self)
            return
        if not chats:
            messagebox.showinfo("提示", "没有扫描到可导出的本地会话（请确认 PC 微信已登录）。", parent=self)
            return
        existing = {
            ("u", x["username"]) if x.get("username") else ("n", x.get("name") or "")
            for x in self._targets
        }
        dlg = MultiChatPickerDialog(self, chats, existing_keys=existing)
        self.wait_window(dlg)
        if dlg.selected:
            # Preserve exact manual order for existing entries, update/append newly chosen
            chosen_keys = {
                ("u", x["username"]) if x.get("username") else ("n", x.get("name") or "")
                for x in dlg.selected
            }
            kept = [
                x for x in self._targets
                if (("u", x["username"]) if x.get("username") else ("n", x.get("name") or "")) in chosen_keys
            ]
            self._targets = kept
            self._merge_targets(dlg.selected)

    def _remove_selected(self):
        sel = sorted((int(i) for i in self.tree.selection()), reverse=True)
        for idx in sel:
            if 0 <= idx < len(self._targets):
                self._targets.pop(idx)
        self._refresh_target_tree()

    def _collect_and_save(self, *, require_targets_if_enabled: bool = True) -> dict | None:
        raw_t = f"{self.hour_var.get().strip()}:{self.min_var.get().strip()}"
        try:
            norm_time = validate_time_hhmm(raw_t)
        except ValueError as exc:
            messagebox.showwarning("时间格式错误", str(exc), parent=self)
            return None

        interval_hours = self._hours_by_label.get(self.interval_label_var.get(), 2)
        daily_enabled = bool(self.daily_enabled_var.get())
        interval_enabled = bool(self.interval_enabled_var.get())
        enabled = daily_enabled or interval_enabled
        if require_targets_if_enabled and enabled and not self._targets:
            messagebox.showwarning("缺少导出目标", "请先添加至少 1 位好友或群聊再开启定时自动导出。", parent=self)
            return None

        latest = load_schedule()
        latest.update({
            "enabled": enabled,
            "daily_enabled": daily_enabled,
            "time": norm_time,
            "interval_enabled": interval_enabled,
            "interval_hours": interval_hours,
            "catch_up": bool(self.catch_up_var.get()),
            "chats": list(self._targets),
        })
        save_schedule(latest)
        self._cfg = latest
        return latest

    def _save_and_apply(self):
        cfg = self._collect_and_save(require_targets_if_enabled=True)
        if cfg is None:
            return
        if cfg["enabled"]:
            ok, msg = register_windows_task(
                cfg["time"],
                catch_up=cfg["catch_up"],
                daily_enabled=cfg["daily_enabled"],
                interval_enabled=cfg["interval_enabled"],
                interval_hours=cfg["interval_hours"],
            )
            if not ok:
                try:
                    append_event(
                        category="schedule_config",
                        action="enable_failed",
                        source="gui",
                        status="error",
                        summary=f"注册 Windows 定时任务失败（{describe_schedule_triggers(cfg)}）",
                        metrics={"target_chats": len(cfg["chats"])},
                        error=msg,
                    )
                except Exception:
                    pass
                messagebox.showerror("注册 Windows 定时任务失败", msg, parent=self)
                self._refresh_status_banner()
                return
            desc = describe_schedule_triggers(cfg)
            try:
                append_event(
                    category="schedule_config",
                    action="enable",
                    source="gui",
                    status="ok",
                    summary=f"保存并开启定时自动导出（{desc}，共 {len(cfg['chats'])} 个会话）",
                    detail="目标会话：" + "、".join((c.get("name") or c.get("username") or "") for c in cfg["chats"][:10]),
                    metrics={"target_chats": len(cfg["chats"])},
                )
            except Exception:
                pass
            if self._log_fn:
                self._log_fn(f"[定时导出] 已开启（{desc}）：自动增量导出 {len(cfg['chats'])} 个会话。")
            messagebox.showinfo(
                "定时已开启",
                f"已设置按「{desc}」自动增量导出 {len(cfg['chats'])} 个会话。\n\n{msg}",
                parent=self,
            )
        else:
            ok, msg = unregister_windows_task()
            if not ok:
                try:
                    append_event(
                        category="schedule_config",
                        action="disable_failed",
                        source="gui",
                        status="warning",
                        summary="关闭 Windows 定时任务提示异常",
                        metrics={"target_chats": len(cfg["chats"])},
                        error=msg,
                    )
                except Exception:
                    pass
                messagebox.showwarning("关闭 Windows 定时任务提示", msg, parent=self)
            else:
                try:
                    append_event(
                        category="schedule_config",
                        action="disable",
                        source="gui",
                        status="ok",
                        summary="已保存配置并关闭定时自动导出",
                        metrics={"target_chats": len(cfg["chats"])},
                    )
                except Exception:
                    pass
                if self._log_fn:
                    self._log_fn("[定时导出] 已关闭自动增量导出。")
                messagebox.showinfo("定时已关闭", f"已保存配置并关闭定时任务。\n\n{msg}", parent=self)
        self._refresh_status_banner()
        if self._on_saved:
            self._on_saved()

    def _run_now(self):
        if self._busy:
            return
        if not self._targets:
            messagebox.showwarning("提示", "请先添加至少 1 个好友或群聊再试跑。", parent=self)
            return
        cfg = self._collect_and_save(require_targets_if_enabled=False)
        if cfg is None:
            return
        self._busy = True
        self.run_now_btn.configure(state="disabled")
        self.save_btn.configure(state="disabled")
        if self._on_run_state_change:
            try:
                self._on_run_state_change(True)
            except Exception:
                pass

        def _prog(msg: str):
            if self._log_fn:
                try:
                    self.after(0, lambda m=msg: self._log_fn(f"[定时试跑] {m}"))
                except Exception:
                    pass

        def _worker():
            res = run_scheduled_export(progress=_prog, source="test")
            self.after(0, lambda r=res: self._on_run_finished(r))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_run_finished(self, res: dict):
        self._busy = False
        if self._on_run_state_change:
            try:
                self._on_run_state_change(False)
            except Exception:
                pass
        if not self.winfo_exists():
            return
        self.run_now_btn.configure(state="normal")
        self.save_btn.configure(state="normal")
        self._cfg = load_schedule()
        self._refresh_status_banner()
        if self._on_saved:
            self._on_saved()
        summary = res.get("summary") or "执行完成"
        if res.get("status") in ("ok", "skipped_wechat_not_running"):
            messagebox.showinfo("定时试跑结果", summary, parent=self)
        else:
            messagebox.showwarning("定时试跑结果", summary, parent=self)

    def _open_log(self):
        dlg = EventLogDialog(self, initial_category="scheduled_export")
        self.wait_window(dlg)
