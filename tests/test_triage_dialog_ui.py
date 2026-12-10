# -*- coding: utf-8 -*-
import json
import sys
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import attachment_triage
import export_range


def _write_sample_chat(
    out_root: Path,
    dir_name: str,
    chat_name: str,
    messages: list[dict],
    *,
    username: str = "",
    is_group: bool = False,
) -> Path:
    chat_dir = out_root / dir_name
    chat_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "chat_name": chat_name,
        "chat_type": "group" if is_group else "private",
        "exporter_version": "test",
        "message_count": len(messages),
        "messages": messages,
    }
    (chat_dir / "chat_full_parsed.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8-sig",
    )
    if username:
        summary = export_range.summarize_missing_media(messages)
        export_range.save_watermark(
            out_root,
            username,
            {
                "chat_name": chat_name,
                "output_dir_name": dir_name,
                "is_group": is_group,
                "message_count": len(messages),
                "last_time_text": messages[-1]["time"] if messages else "",
                "updated_at": "2026-12-10 10:00:00",
                "missing_media_count": summary["total_count"],
                "missing_media_days": summary["day_count"],
            },
        )
        export_range.write_or_cleanup_missing_media_report(chat_dir, chat_name, summary)
    return chat_dir


class AttachmentTriageDialogTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self._env_patch = patch.dict("os.environ", {"WCE_UI_THEME": "light"})
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def tearDown(self):
        try:
            self.root.update_idletasks()
            self.root.destroy()
        except Exception:
            pass

    def _make_two_chats(self, out_root: Path) -> tuple[Path, Path]:
        msgs_a = [
            {
                "server_id": "101",
                "time": "2026-12-01 09:00:00",
                "sender": "客户A",
                "type": "图片",
                "type_code": 3,
                "content": "[图片]",
                "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
            },
            {
                "server_id": "102",
                "time": "2026-12-01 09:01:00",
                "sender": "我",
                "type": "文本",
                "type_code": 1,
                "content": "这是第一句回复",
            },
            {
                "server_id": "103",
                "time": "2026-12-01 09:02:00",
                "sender": "客户A",
                "type": "文本",
                "type_code": 1,
                "content": "麻烦看下合同报价",
            },
            {
                "server_id": "104",
                "time": "2026-12-01 09:03:00",
                "sender": "客户A",
                "type": "文本",
                "type_code": 1,
                "content": "第三条前文",
            },
            {
                "server_id": "105",
                "time": "2026-12-02 10:00:00",
                "sender": "客户A",
                "type": "文件",
                "type_code": 49,
                "content": "[文件] 报价单.xlsx",
                "media": {"kind": "file", "name": "报价单.xlsx", "available": False, "path": None, "reason": "缓存缺失"},
            },
            {
                "server_id": "106",
                "time": "2026-12-02 10:01:00",
                "sender": "我",
                "type": "文本",
                "type_code": 1,
                "content": "收到报价单",
            },
            {
                "server_id": "107",
                "time": "2026-12-02 10:02:00",
                "sender": "客户A",
                "type": "语音",
                "type_code": 34,
                "content": "[语音]",
                "media": {"kind": "voice", "available": False, "path": None, "reason": "语音未缓存"},
            },
            {
                "server_id": "108",
                "time": "2026-12-02 10:03:00",
                "sender": "客户A",
                "type": "视频",
                "type_code": 43,
                "content": "[视频]",
                "media": {"kind": "video", "available": False, "path": None, "reason": "视频未下载"},
            },
        ]
        chat_a = _write_sample_chat(out_root, "客户A", "客户A", msgs_a, username="wxid_a")
        # Mark 107 as ignored beforehand so we also test status filter
        attachment_triage.ignore_messages(
            chat_a,
            [msgs_a[6]],
            reason="已过期",
            out_root=out_root,
            username="wxid_a",
        )

        msgs_b = [
            {
                "server_id": "201",
                "time": "2026-12-03 14:00:00",
                "sender": "李四",
                "type": "图片",
                "type_code": 3,
                "content": "[图片]",
                "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
            }
        ]
        chat_b = _write_sample_chat(out_root, "项目群", "项目群", msgs_b, username="2001@chatroom", is_group=True)
        return chat_a, chat_b

    def test_chat_switcher_filters_and_context_boundaries(self):
        import app_triage_ui

        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            chat_a, chat_b = self._make_two_chats(out_root)

            dlg = app_triage_ui.open_triage_dialog(
                self.root,
                out_root,
                initial_chat_dir=chat_b,
                modal=False,
            )
            try:
                dlg.update_idletasks()
                # Switcher lists both chats and defaults to initial_chat_dir (chat_b)
                combo_vals = list(dlg.chat_combo.cget("values"))
                self.assertEqual(len(combo_vals), 2)
                self.assertIn("项目群", dlg.chat_var.get())
                self.assertEqual(Path(dlg.current_chat["chat_dir"]).resolve(), chat_b.resolve())
                self.assertEqual(len(dlg.filtered_entries), 1)

                # Switch to chat_a without closing window
                dlg.select_chat(chat_a)
                dlg.update_idletasks()
                self.assertEqual(Path(dlg.current_chat["chat_dir"]).resolve(), chat_a.resolve())
                # Default status filter is 待处理 -> 101, 105, 108 (3 pending)
                self.assertEqual([e["msg_index"] for e in dlg.filtered_entries], [0, 4, 7])

                # Boundary start: select first item (msg_index=0) -> no before_context, 3 after_context
                dlg.tree.selection_set(dlg.filtered_entries[0]["key"])
                dlg.tree.event_generate("<<TreeviewSelect>>")
                dlg.update_idletasks()
                ctx0 = dlg.get_context_text()
                self.assertIn("这是第一句回复", ctx0)
                self.assertIn("麻烦看下合同报价", ctx0)
                self.assertIn("第三条前文", ctx0)

                # Middle item (msg_index=4): 3 before + 3 after
                dlg.tree.selection_set(dlg.filtered_entries[1]["key"])
                dlg.tree.event_generate("<<TreeviewSelect>>")
                dlg.update_idletasks()
                ctx4 = dlg.get_context_text()
                self.assertIn("这是第一句回复", ctx4)
                self.assertIn("第三条前文", ctx4)
                self.assertIn("收到报价单", ctx4)
                self.assertIn("报价单.xlsx", ctx4)

                # Boundary end (msg_index=7): 3 before, no after
                dlg.tree.selection_set(dlg.filtered_entries[2]["key"])
                dlg.tree.event_generate("<<TreeviewSelect>>")
                dlg.update_idletasks()
                ctx7 = dlg.get_context_text()
                self.assertIn("收到报价单", ctx7)

                # Type filter: 文件 -> only 报价单.xlsx
                dlg.kind_filter_var.set("文件")
                dlg.update_idletasks()
                self.assertEqual([e["filename"] for e in dlg.filtered_entries], ["报价单.xlsx"])

                # Status filter: 已忽略 -> 107 (voice)
                dlg.kind_filter_var.set("全部类型")
                dlg.status_filter_var.set("已忽略")
                dlg.update_idletasks()
                self.assertEqual([e["msg_index"] for e in dlg.filtered_entries], [6])

                # Status filter: 全部 + keyword + date
                dlg.status_filter_var.set("全部")
                dlg.keyword_var.set("报价单")
                dlg.update_idletasks()
                self.assertEqual([e["msg_index"] for e in dlg.filtered_entries], [4])

                dlg.keyword_var.set("")
                dlg.date_var.set("2026-12-01")
                dlg.update_idletasks()
                self.assertEqual([e["msg_index"] for e in dlg.filtered_entries], [0])
            finally:
                if dlg.winfo_exists():
                    dlg.destroy()

    def test_batch_ignore_without_modal_reason_tags_restore_and_sync(self):
        import app_triage_ui

        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            chat_a, _chat_b = self._make_two_chats(out_root)
            changed_calls = []

            dlg = app_triage_ui.open_triage_dialog(
                self.root,
                out_root,
                initial_chat_dir=chat_a,
                on_changed=lambda: changed_calls.append("changed"),
                modal=False,
            )
            try:
                dlg.update_idletasks()
                # Ensure zero confirmation modal is ever called during ignore/restore
                with patch("tkinter.messagebox.askyesno", side_effect=AssertionError("No confirmation modal allowed!")), \
                     patch("tkinter.messagebox.askokcancel", side_effect=AssertionError("No confirmation modal allowed!")), \
                     patch("tkinter.messagebox.askquestion", side_effect=AssertionError("No confirmation modal allowed!")):
                    # Default ignore reason is 无需补齐
                    self.assertEqual(dlg.ignore_reason_var.get(), "无需补齐")

                    # Check first item (101 image) and pick reason tag "无用"
                    dlg.ignore_reason_var.set("无用")
                    k0 = dlg.filtered_entries[0]["key"]
                    dlg._toggle_key(k0, force=True)
                    dlg.ignore_selected_btn.invoke()
                    dlg.update_idletasks()

                    self.assertEqual(len(changed_calls), 1)
                    self.assertEqual(len(dlg.filtered_entries), 2)
                    self.assertIn("待补 2 项", dlg.chat_var.get())

                    # Select-all filtered and click "忽略当前筛选结果" with reason "重复"
                    dlg.ignore_reason_var.set("重复")
                    dlg.select_all_filtered()
                    dlg.ignore_filtered_btn.invoke()
                    dlg.update_idletasks()

                    self.assertEqual(len(changed_calls), 2)
                    self.assertEqual(dlg.filtered_entries, [])
                    self.assertIn("待补 0", dlg.chat_var.get())
                    self.assertFalse((chat_a / "待下载附件清单.txt").exists())

                    # Switch to 已忽略 view and restore one item back to pending
                    dlg.status_filter_var.set("已忽略")
                    dlg.update_idletasks()
                    self.assertEqual(len(dlg.filtered_entries), 4)

                    k_restore = '["srv","101"]'
                    dlg._toggle_key(k_restore, force=True)
                    dlg.restore_pending_btn.invoke()
                    dlg.update_idletasks()

                    self.assertEqual(len(changed_calls), 3)
                    self.assertEqual(len(dlg.filtered_entries), 3)
                    self.assertIn("待补 1 项", dlg.chat_var.get())
                    self.assertTrue((chat_a / "待下载附件清单.txt").is_file())

                    # Verify ledger, parsed JSON, and watermark were updated in place
                    ledger = attachment_triage.load_triage_ledger(chat_a)
                    self.assertNotIn('["srv","101"]', ledger["records"])
                    self.assertEqual(ledger["records"]['["srv","105"]']["reason"], "重复")
                    parsed = json.loads((chat_a / "chat_full_parsed.json").read_text(encoding="utf-8-sig"))
                    self.assertEqual(parsed["missing_media_count"], 1)
                    history = export_range.list_export_history(out_root)
                    rec_a = next(r for r in history if r["chat_name"] == "客户A")
                    self.assertEqual(rec_a["missing_media_count"], 1)
            finally:
                if dlg.winfo_exists():
                    dlg.destroy()


class TriageAppIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()

    def tearDown(self):
        try:
            self.root.update_idletasks()
            self.root.destroy()
        except Exception:
            pass

    def _create_app(self, out_root: Path):
        import app as gui_app
        import app_config

        base_settings = dict(app_config.DEFAULT_SETTINGS)
        base_settings["out_dir"] = str(out_root)
        base_settings["recent_chats"] = []
        base_settings["last_selected_chats"] = []
        base_settings["window_bounds"] = {}

        patches = [
            patch.object(gui_app, "load_settings", return_value=base_settings),
            patch.object(gui_app, "save_settings"),
            patch.object(gui_app, "clear_current_sensitive_cache", return_value={"removed": [], "failed": []}),
            patch.object(gui_app, "is_wechat_running", return_value=True),
            patch.object(gui_app, "load_schedule", return_value={"enabled": False, "chats": []}),
            patch.object(gui_app, "read_recent_schedule_runs", return_value=[]),
            patch.object(gui_app, "read_events", return_value=[]),
            patch.dict(gui_app.os.environ, {gui_app.ui_theme.THEME_ENV_VAR: "light"}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(setattr, gui_app.ui_theme, "_mode", "classic")

        app = gui_app.App()
        app.withdraw()
        self.addCleanup(lambda: app.destroy() if app.winfo_exists() else None)
        app.update_idletasks()
        return app

    def test_export_history_dialog_opens_triage_and_refreshes_pending_count(self):
        import app as gui_app

        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            msgs = [
                {
                    "server_id": "301",
                    "time": "2026-12-01 09:00:00",
                    "sender": "客户B",
                    "type": "图片",
                    "type_code": 3,
                    "content": "[图片]",
                    "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
                },
                {
                    "server_id": "302",
                    "time": "2026-12-02 10:00:00",
                    "sender": "客户B",
                    "type": "文件",
                    "type_code": 49,
                    "content": "[文件] 合同.pdf",
                    "media": {"kind": "file", "name": "合同.pdf", "available": False, "path": None, "reason": "缓存缺失"},
                },
            ]
            chat_dir = _write_sample_chat(out_root, "客户B", "客户B", msgs, username="wxid_b")
            records = export_range.list_export_history(out_root)
            self.assertEqual(records[0]["missing_media_count"], 2)

            dlg = gui_app._ExportHistoryDialog(
                self.root,
                records,
                on_preview=lambda _p: None,
                on_open_path=lambda _p: None,
                out_root=out_root,
            )
            try:
                dlg.update_idletasks()
                self.assertIn("⚠ 2项(2天)", dlg.tree.item("0", "values")[5])
                self.assertTrue(hasattr(dlg, "triage_btn"))

                triage_dlg = dlg._open_triage(wait=False)
                try:
                    self.assertEqual(Path(triage_dlg.current_chat["chat_dir"]).resolve(), chat_dir.resolve())
                    triage_dlg.ignore_filtered_btn.invoke()
                    dlg.update_idletasks()
                finally:
                    if triage_dlg.winfo_exists():
                        triage_dlg.destroy()

                self.assertEqual(dlg.tree.item("0", "values")[5], "完整")
            finally:
                if dlg.winfo_exists():
                    dlg.destroy()

    def test_export_history_dialog_triage_forwards_preview_target_and_keeps_1arg_compat(self):
        import app as gui_app

        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            msgs = [
                {
                    "server_id": "311",
                    "time": "2026-12-01 09:00:00",
                    "sender": "客户B",
                    "type": "文本",
                    "type_code": 1,
                    "content": "前置消息",
                },
                {
                    "server_id": "312",
                    "time": "2026-12-01 09:01:00",
                    "sender": "客户B",
                    "type": "图片",
                    "type_code": 3,
                    "content": "[图片]",
                    "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
                },
            ]
            chat_dir = _write_sample_chat(out_root, "客户B", "客户B", msgs, username="wxid_b")
            json_path = chat_dir / "chat_full_parsed.json"
            records = export_range.list_export_history(out_root)

            # 1. Backward compatibility: 1-arg on_preview must not raise TypeError
            one_arg_calls = []
            dlg_compat = gui_app._ExportHistoryDialog(
                self.root,
                records,
                on_preview=lambda jp: one_arg_calls.append(Path(jp)),
                on_open_path=lambda _p: None,
                out_root=out_root,
            )
            try:
                triage_compat = dlg_compat._open_triage(wait=False)
                try:
                    triage_compat.open_selected_preview()
                finally:
                    if triage_compat.winfo_exists():
                        triage_compat.destroy()
                self.assertEqual(len(one_arg_calls), 1)
                self.assertEqual(one_arg_calls[0].resolve(), json_path.resolve())
            finally:
                if dlg_compat.winfo_exists():
                    dlg_compat.destroy()

            # 2. Full App.open_export_history -> _ExportHistoryDialog -> Triage -> open_chat_preview forwarding
            app = self._create_app(out_root)
            preview_calls = []

            def _fake_wait_window(win):
                if isinstance(win, gui_app._ExportHistoryDialog):
                    triage_dlg = win._open_triage(wait=False)
                    try:
                        triage_dlg.open_selected_preview()
                    finally:
                        if triage_dlg.winfo_exists():
                            triage_dlg.destroy()
                    if win.winfo_exists():
                        win.destroy()

            with patch.object(gui_app, "open_chat_preview", side_effect=lambda parent, jp, **kw: preview_calls.append((parent, Path(jp), kw))), \
                 patch.object(app, "wait_window", side_effect=_fake_wait_window):
                app.open_export_history()

            self.assertEqual(len(preview_calls), 1)
            parent_arg, jp_arg, kw_arg = preview_calls[0]
            self.assertIs(parent_arg, app)
            self.assertEqual(jp_arg.resolve(), json_path.resolve())
            self.assertEqual(kw_arg["target_msg_index"], 1)
            self.assertEqual(kw_arg["target_msg_key"], list(export_range.msg_dedup_key(msgs[1])))

    def test_main_window_triage_shortcut_and_export_complete_prompt(self):
        import app as gui_app

        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            msgs = [
                {
                    "server_id": "401",
                    "time": "2026-12-01 09:00:00",
                    "sender": "客户C",
                    "type": "图片",
                    "type_code": 3,
                    "content": "[图片]",
                    "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
                }
            ]
            chat_dir = _write_sample_chat(out_root, "客户C", "客户C", msgs, username="wxid_c")
            app = self._create_app(out_root)
            app.name_var.set("客户C")
            app.update_idletasks()

            self.assertTrue(hasattr(app, "triage_btn"))
            triage_dlg = app.open_attachment_triage(wait=False)
            try:
                self.assertEqual(Path(triage_dlg.current_chat["chat_dir"]).resolve(), chat_dir.resolve())
            finally:
                if triage_dlg.winfo_exists():
                    triage_dlg.destroy()

            # Export completion with remaining pending attachments -> askyesno -> opens triage
            app.q.put((
                "done",
                {
                    "chat_name": "客户C",
                    "is_group": False,
                    "message_count": 1,
                    "output_dir": str(chat_dir),
                    "json": str(chat_dir / "chat_full_parsed.json"),
                    "media_stats": {},
                    "missing_media_summary": {"total_count": 1, "day_count": 1, "compact_lines": ["2026-12-01：图片 1 张"]},
                    "missing_media_report": str(chat_dir / "待下载附件清单.txt"),
                },
            ))
            with patch("app.messagebox.askyesno", return_value=True) as ask_mock, \
                 patch("app.messagebox.showinfo", side_effect=AssertionError("Expected askyesno, got showinfo")), \
                 patch("app.messagebox.showwarning", side_effect=AssertionError("Expected askyesno, got showwarning")), \
                 patch.object(app, "open_attachment_triage") as open_mock:
                app.poll_queue()
                ask_mock.assert_called_once()
                open_mock.assert_called_once_with(initial_chat_dir=str(chat_dir))

            # Export completion with zero pending attachments -> showinfo only
            app.q.put((
                "done",
                {
                    "chat_name": "客户C",
                    "is_group": False,
                    "message_count": 1,
                    "output_dir": str(chat_dir),
                    "json": str(chat_dir / "chat_full_parsed.json"),
                    "media_stats": {},
                    "missing_media_summary": {"total_count": 0, "day_count": 0, "compact_lines": []},
                    "missing_media_report": None,
                },
            ))
            with patch("app.messagebox.showinfo") as info_mock, \
                 patch("app.messagebox.askyesno", side_effect=AssertionError("Should not prompt when 0 pending")), \
                 patch.object(app, "open_attachment_triage") as open_mock:
                app.poll_queue()
                info_mock.assert_called_once()
                open_mock.assert_not_called()

            # Multi-chat selected_done with remaining pending attachments -> askyesno -> opens triage on first missing dir
            app.q.put((
                "selected_done",
                {
                    "output_dir": str(out_root),
                    "selected_total": 1,
                    "exported": 1,
                    "skipped_up_to_date": 0,
                    "skipped_empty": 0,
                    "failed": 0,
                    "total_added_messages": 1,
                    "total_messages": 1,
                    "chats": [
                        {
                            "name": "客户C",
                            "status": "exported",
                            "added_message_count": 1,
                            "message_count": 1,
                            "output_dir": str(chat_dir),
                            "missing_media_count": 1,
                            "missing_media_dates": ["2026-12-01"],
                        }
                    ],
                },
            ))
            with patch("app.messagebox.askyesno", return_value=True) as ask_mock, \
                 patch("app.messagebox.showinfo", side_effect=AssertionError("Expected askyesno, got showinfo")), \
                 patch("app.messagebox.showwarning", side_effect=AssertionError("Expected askyesno, got showwarning")), \
                 patch.object(app, "open_attachment_triage") as open_mock:
                app.poll_queue()
                ask_mock.assert_called_once()
                open_mock.assert_called_once_with(initial_chat_dir=str(chat_dir))

    def test_all_done_export_complete_prompt_offers_triage_shortcut_when_pending_exists(self):
        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            msgs = [
                {
                    "server_id": "411",
                    "time": "2026-12-01 09:00:00",
                    "sender": "客户C",
                    "type": "图片",
                    "type_code": 3,
                    "content": "[图片]",
                    "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
                }
            ]
            chat_dir = _write_sample_chat(out_root, "客户C", "客户C", msgs, username="wxid_c")
            app = self._create_app(out_root)

            # 1. Exported chat in all_done has pending attachments -> askyesno -> opens triage
            app.q.put((
                "all_done",
                {
                    "output_dir": str(out_root),
                    "discovered_total": 1,
                    "selected_total": 1,
                    "exported": 1,
                    "skipped_empty": 0,
                    "failed": 0,
                    "total_messages": 1,
                    "index_md": str(out_root / "INDEX.md"),
                    "chats": [
                        {
                            "name": "客户C",
                            "username": "wxid_c",
                            "status": "exported",
                            "message_count": 1,
                            "output_dir": str(chat_dir),
                            "missing_media_count": 1,
                        }
                    ],
                },
            ))
            with patch("app.messagebox.askyesno", return_value=True) as ask_mock, \
                 patch("app.messagebox.showinfo", side_effect=AssertionError("Expected askyesno, got showinfo")), \
                 patch("app.messagebox.showwarning", side_effect=AssertionError("Expected askyesno, got showwarning")), \
                 patch.object(app, "open_attachment_triage") as open_mock:
                app.poll_queue()
                ask_mock.assert_called_once()
                self.assertIn("待补", ask_mock.call_args[0][1])
                open_mock.assert_called_once_with(initial_chat_dir=str(chat_dir))

            # 2. Skipped up-to-date chat with missing_media_report (output_dir=None) also resolves chat_dir
            app.q.put((
                "all_done",
                {
                    "output_dir": str(out_root),
                    "discovered_total": 1,
                    "selected_total": 1,
                    "exported": 0,
                    "skipped_empty": 1,
                    "failed": 0,
                    "total_messages": 0,
                    "index_md": str(out_root / "INDEX.md"),
                    "chats": [
                        {
                            "name": "客户C",
                            "username": "wxid_c",
                            "status": "skipped_up_to_date",
                            "output_dir": None,
                            "missing_media_count": 1,
                            "missing_media_report": str(chat_dir / "待下载附件清单.txt"),
                        }
                    ],
                },
            ))
            with patch("app.messagebox.askyesno", return_value=True) as ask_mock, \
                 patch("app.messagebox.showinfo", side_effect=AssertionError("Expected askyesno, got showinfo")), \
                 patch("app.messagebox.showwarning", side_effect=AssertionError("Expected askyesno, got showwarning")), \
                 patch.object(app, "open_attachment_triage") as open_mock:
                app.poll_queue()
                ask_mock.assert_called_once()
                open_mock.assert_called_once_with(initial_chat_dir=str(chat_dir))

            # 3. Zero pending attachments -> showinfo only
            app.q.put((
                "all_done",
                {
                    "output_dir": str(out_root),
                    "discovered_total": 1,
                    "selected_total": 1,
                    "exported": 1,
                    "skipped_empty": 0,
                    "failed": 0,
                    "total_messages": 1,
                    "index_md": str(out_root / "INDEX.md"),
                    "chats": [
                        {
                            "name": "客户C",
                            "username": "wxid_c",
                            "status": "exported",
                            "message_count": 1,
                            "output_dir": str(chat_dir),
                            "missing_media_count": 0,
                        }
                    ],
                },
            ))
            with patch("app.messagebox.showinfo") as info_mock, \
                 patch("app.messagebox.askyesno", side_effect=AssertionError("Should not prompt when 0 pending")), \
                 patch.object(app, "open_attachment_triage") as open_mock:
                app.poll_queue()
                info_mock.assert_called_once()
                open_mock.assert_not_called()

    def test_dark_theme_and_reserved_action_frames(self):
        import app_triage_ui
        import ui_theme

        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            msgs = [
                {
                    "server_id": "501",
                    "time": "2026-12-01 09:00:00",
                    "sender": "客户D",
                    "type": "图片",
                    "type_code": 3,
                    "content": "[图片]",
                    "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
                }
            ]
            chat_dir = _write_sample_chat(out_root, "客户D", "客户D", msgs, username="wxid_d")
            with patch.dict("os.environ", {ui_theme.THEME_ENV_VAR: "dark"}):
                ui_theme.apply_theme(self.root)
                self.addCleanup(setattr, ui_theme, "_mode", "classic")
                dlg = app_triage_ui.open_triage_dialog(self.root, out_root, initial_chat_dir=chat_dir, modal=False)
                try:
                    dlg.update_idletasks()
                    self.assertTrue(ui_theme.is_dark())
                    self.assertTrue(len(dlg.ignore_actions_frame.winfo_children()) > 0)
                    self.assertEqual(len(dlg.locate_actions_frame.winfo_children()), 3)
                    self.assertTrue(len(dlg.backfill_actions_frame.winfo_children()) > 0)
                finally:
                    if dlg.winfo_exists():
                        dlg.destroy()


if __name__ == "__main__":
    unittest.main()
