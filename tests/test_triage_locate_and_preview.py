# -*- coding: utf-8 -*-
import json
import sys
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app_triage_ui
import attachment_triage
import export_range
import preview
import window_utils


class WechatLocateCueTests(unittest.TestCase):
    def test_extracts_nearest_non_generic_plain_text_and_skips_filler_and_emoji(self):
        messages = [
            {
                "server_id": "1",
                "time": "2026-11-29 10:00:00",
                "sender": "张三",
                "type": "文本",
                "type_code": 1,
                "content": "这是下周三项目评审会的最终报价单请查收一下",
            },
            {
                "server_id": "2",
                "time": "2026-11-29 10:01:00",
                "sender": "我",
                "type": "文本",
                "type_code": 1,
                "content": "收到！",
            },
            {
                "server_id": "3",
                "time": "2026-11-29 10:02:00",
                "sender": "张三",
                "type": "图片",
                "type_code": 3,
                "content": "[图片]",
                "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
            },
            {
                "server_id": "4",
                "time": "2026-11-29 10:03:00",
                "sender": "张三",
                "type": "文本",
                "type_code": 1,
                "content": "[微笑][强] ... 👍",
            },
            {
                "server_id": "5",
                "time": "2026-11-29 10:04:00",
                "sender": "我",
                "type": "文本",
                "type_code": 1,
                "content": "OK",
            },
            {
                "server_id": "6",
                "time": "2026-11-29 10:05:00",
                "sender": "张三",
                "type": "文本",
                "type_code": 1,
                "content": "另外财务合同明天盖章寄出",
            },
        ]

        cue = attachment_triage.extract_wechat_locate_cue(messages, 2)
        self.assertEqual(cue["cue_source"], "nearby_text")
        self.assertEqual(cue["filename_cue"], "")
        self.assertIn(cue["search_cue"], "这是下周三项目评审会的最终报价单请查收一下")
        self.assertGreaterEqual(len(cue["search_cue"]), 8)
        self.assertLessEqual(len(cue["search_cue"]), 18)
        self.assertNotIn("\n", cue["search_cue"])
        self.assertIn(cue["search_cue"], cue["locate_hint"])

    def test_file_message_provides_filename_cue_and_falls_back_when_no_nearby_text(self):
        messages = [
            {
                "server_id": "10",
                "time": "2026-11-29 14:20:00",
                "sender": "李四",
                "type": "文本",
                "type_code": 1,
                "content": "好的",
            },
            {
                "server_id": "11",
                "time": "2026-11-29 14:21:00",
                "sender": "李四",
                "type": "文件",
                "type_code": 49,
                "content": "[文件] 2026年度技术合作协议.pdf",
                "media": {
                    "kind": "file",
                    "name": "2026年度技术合作协议.pdf",
                    "available": False,
                    "path": None,
                    "reason": "未下载",
                },
            },
            {
                "server_id": "12",
                "time": "2026-11-29 14:22:00",
                "sender": "我",
                "type": "文本",
                "type_code": 1,
                "content": "谢谢",
            },
        ]
        file_cue = attachment_triage.extract_wechat_locate_cue(messages, 1)
        self.assertEqual(file_cue["filename_cue"], "2026年度技术合作协议.pdf")
        self.assertEqual(file_cue["cue_source"], "filename")
        self.assertEqual(file_cue["search_cue"], "2026年度技术合作协议.pdf")
        self.assertIn("2026年度技术合作协议.pdf", file_cue["locate_hint"])

        img_only_msgs = [
            {
                "server_id": "20",
                "time": "2026-11-29 16:05:00",
                "sender": "王五",
                "type": "图片",
                "type_code": 3,
                "content": "[图片]",
                "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
            },
            {
                "server_id": "21",
                "time": "2026-11-29 16:06:00",
                "sender": "我",
                "type": "文本",
                "type_code": 1,
                "content": "嗯",
            },
        ]
        fallback_cue = attachment_triage.extract_wechat_locate_cue(img_only_msgs, 0)
        self.assertEqual(fallback_cue["cue_source"], "fallback_date_sender")
        self.assertEqual(fallback_cue["filename_cue"], "")
        self.assertIn("2026-11-29", fallback_cue["search_cue"])
        self.assertIn("王五", fallback_cue["search_cue"])
        self.assertIn("2026-11-29", fallback_cue["locate_hint"])
        self.assertIn("王五", fallback_cue["locate_hint"])

    def test_build_triage_entries_attaches_locate_cue_fields(self):
        with tempfile.TemporaryDirectory() as td:
            chat_dir = Path(td) / "张三"
            chat_dir.mkdir(parents=True)
            messages = [
                {
                    "server_id": "101",
                    "time": "2026-11-29 09:00:00",
                    "sender": "张三",
                    "type": "文本",
                    "type_code": 1,
                    "content": "第一季度供应商结算对账单已整理好",
                },
                {
                    "server_id": "102",
                    "time": "2026-11-29 09:01:00",
                    "sender": "张三",
                    "type": "文件",
                    "type_code": 49,
                    "content": "[文件] Q1结算对账单.xlsx",
                    "media": {
                        "kind": "file",
                        "name": "Q1结算对账单.xlsx",
                        "available": False,
                        "path": None,
                        "reason": "未在本地缓存找到",
                    },
                },
            ]
            (chat_dir / "chat_full_parsed.json").write_text(
                json.dumps({"chat_name": "张三", "messages": messages}, ensure_ascii=False),
                encoding="utf-8-sig",
            )
            view = attachment_triage.build_triage_entries(chat_dir)
            entry = view["entries"][0]
            self.assertEqual(entry["cue_source"], "nearby_text")
            self.assertEqual(entry["filename_cue"], "Q1结算对账单.xlsx")
            self.assertIn(entry["search_cue"], "第一季度供应商结算对账单已整理好")
            self.assertTrue(entry["locate_hint"])

    def test_multiline_and_english_word_boundary_slicing(self):
        messages = [
            {
                "server_id": "301",
                "time": "2026-11-29 11:00:00",
                "sender": "Alice",
                "type": "文本",
                "type_code": 1,
                "content": "好的\nPlease review architecture specification before Friday",
            },
            {
                "server_id": "302",
                "time": "2026-11-29 11:01:00",
                "sender": "Alice",
                "type": "图片",
                "type_code": 3,
                "content": "[图片]",
                "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
            },
        ]
        cue = attachment_triage.extract_wechat_locate_cue(messages, 1)
        self.assertEqual(cue["cue_source"], "nearby_text")
        self.assertEqual(cue["search_cue"], "Please review")
        self.assertNotIn("\n", cue["search_cue"])


class UpgradedMissingMediaReportTests(unittest.TestCase):
    def test_report_includes_locate_cues_excludes_ignored_and_deletes_at_zero(self):
        messages = [
            {
                "server_id": "1",
                "time": "2026-11-28 10:00:00",
                "sender": "张三",
                "type": "文本",
                "type_code": 1,
                "content": "麻烦核对下这份采购验收单截图",
            },
            {
                "server_id": "2",
                "time": "2026-11-28 10:01:00",
                "sender": "张三",
                "type": "图片",
                "type_code": 3,
                "content": "[图片]",
                "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
            },
            {
                "server_id": "3",
                "time": "2026-11-28 10:02:00",
                "sender": "张三",
                "type": "图片",
                "type_code": 3,
                "content": "[图片]",
                "media": {
                    "kind": "image",
                    "available": False,
                    "path": None,
                    "reason": "未下载原图",
                    "triage_status": "ignored",
                    "triage_reason": "无用",
                },
            },
            {
                "server_id": "4",
                "time": "2026-11-28 10:03:00",
                "sender": "张三",
                "type": "语音",
                "type_code": 34,
                "content": "[语音]",
                "transcript": "这段语音已经转成文字了",
                "media": {
                    "kind": "voice",
                    "available": False,
                    "path": None,
                    "reason": "语音未缓存",
                    "transcript": "这段语音已经转成文字了",
                },
            },
        ]
        summary = export_range.summarize_missing_media(messages)
        self.assertEqual(summary["total_count"], 1)
        item = summary["dates"][0]["items"][0]
        self.assertIn("locate_cue", item)
        self.assertIn("麻烦核对下这份采购验收单截图", item["locate_cue"])

        with tempfile.TemporaryDirectory() as td:
            chat_dir = Path(td)
            report = export_range.write_or_cleanup_missing_media_report(chat_dir, "张三", summary)
            self.assertIsNotNone(report)
            text = report.read_text(encoding="utf-8-sig")
            self.assertIn("待补齐总数：1 项", text)
            self.assertIn("麻烦核对下这份采购验收单截图", text)
            self.assertNotIn("10:02:00", text)
            self.assertNotIn("10:03:00", text)

            # Clear when total_count reaches 0
            zero_summary = export_range.summarize_missing_media([messages[0], messages[2], messages[3]])
            self.assertEqual(zero_summary["total_count"], 0)
            cleared = export_range.write_or_cleanup_missing_media_report(chat_dir, "张三", zero_summary)
            self.assertIsNone(cleared)
            self.assertFalse(report.exists())


class ChatPreviewTargetJumpTests(unittest.TestCase):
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

    def test_open_chat_preview_loads_older_pages_highlights_and_scrolls_to_target(self):
        messages = []
        for i in range(360):
            messages.append({
                "server_id": str(1000 + i),
                "time": f"2026-11-{(i // 20) + 1:02d} {(i % 20):02d}:00:00",
                "sender": "张三" if i % 2 == 0 else "我",
                "type": "文本" if i != 5 else "图片",
                "type_code": 1 if i != 5 else 3,
                "content": f"第{i}条历史聊天消息" if i != 5 else "[图片]",
                "media": (
                    {"kind": "image", "available": False, "path": None, "reason": "未下载原图"}
                    if i == 5
                    else None
                ),
            })

        with tempfile.TemporaryDirectory() as td:
            chat_dir = Path(td)
            json_path = chat_dir / "chat_full_parsed.json"
            json_path.write_text(
                json.dumps({"chat_name": "张三", "messages": messages}, ensure_ascii=False),
                encoding="utf-8-sig",
            )

            # Backward-compatible 2-arg call still loads only latest PAGE_SIZE
            win_default = preview.open_chat_preview(self.root, json_path)
            self.assertIsNotNone(win_default)
            win_default.update_idletasks()
            self.assertEqual(win_default.start_index, 360 - win_default.PAGE_SIZE)
            self.assertEqual(win_default.text.tag_ranges("target_highlight"), ())
            win_default.destroy()

            # Target by dedup key for an old message (index 5 out of 360)
            target_key = list(export_range.msg_dedup_key(messages[5]))
            win_jump = preview.open_chat_preview(
                self.root,
                json_path,
                target_msg_key=target_key,
            )
            self.assertIsNotNone(win_jump)
            win_jump.update_idletasks()
            self.assertLessEqual(win_jump.start_index, 5)
            hl_ranges = win_jump.text.tag_ranges("target_highlight")
            self.assertTrue(hl_ranges)
            highlighted_text = win_jump.text.get(hl_ranges[0], hl_ranges[1])
            self.assertIn("05:00:00 | 我", highlighted_text)
            # Scroll position should be near top (where index 5 is), not at bottom (1.0)
            top_frac, _bot_frac = win_jump.text.yview()
            self.assertLess(top_frac, 0.25)
            win_jump.destroy()

            # Target by serialized JSON string key + verify _load_older preserves highlight
            skey = attachment_triage.serialize_msg_key(messages[150])
            win_mid = preview.open_chat_preview(
                self.root,
                json_path,
                target_msg_key=skey,
            )
            self.assertIsNotNone(win_mid)
            win_mid.update_idletasks()
            self.assertTrue(win_mid.text.tag_ranges("target_highlight"))
            win_mid._load_older()
            hl_after_older = win_mid.text.tag_ranges("target_highlight")
            self.assertTrue(hl_after_older)
            self.assertIn("第150条历史聊天消息", win_mid.text.get(hl_after_older[0], hl_after_older[1]))
            win_mid.destroy()

            # Target by index alone when key is omitted
            win_idx = preview.open_chat_preview(
                self.root,
                json_path,
                target_msg_index=10,
            )
            self.assertIsNotNone(win_idx)
            win_idx.update_idletasks()
            hl_idx = win_idx.text.tag_ranges("target_highlight")
            self.assertTrue(hl_idx)
            self.assertIn("第10条历史聊天消息", win_idx.text.get(hl_idx[0], hl_idx[1]))
            win_idx.destroy()


class TriageDialogLocateActionsTests(unittest.TestCase):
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

    def test_locate_buttons_copy_cues_without_popup_and_open_preview_at_target(self):
        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            chat_dir = out_root / "张三"
            chat_dir.mkdir(parents=True)
            messages = [
                {
                    "server_id": "201",
                    "time": "2026-12-01 09:00:00",
                    "sender": "张三",
                    "type": "文本",
                    "type_code": 1,
                    "content": "项目二期接口联调文档附图",
                },
                {
                    "server_id": "202",
                    "time": "2026-12-01 09:01:00",
                    "sender": "张三",
                    "type": "图片",
                    "type_code": 3,
                    "content": "[图片]",
                    "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
                },
                {
                    "server_id": "203",
                    "time": "2026-12-01 09:02:00",
                    "sender": "张三",
                    "type": "文件",
                    "type_code": 49,
                    "content": "[文件] 接口联调方案v3.pdf",
                    "media": {
                        "kind": "file",
                        "name": "接口联调方案v3.pdf",
                        "available": False,
                        "path": None,
                        "reason": "未下载",
                    },
                },
            ]
            json_path = chat_dir / "chat_full_parsed.json"
            json_path.write_text(
                json.dumps({"chat_name": "张三", "messages": messages}, ensure_ascii=False),
                encoding="utf-8-sig",
            )

            preview_calls = []
            dlg = app_triage_ui.open_triage_dialog(
                self.root,
                out_root,
                on_open_preview=lambda jp, **kw: preview_calls.append((Path(jp), kw)),
                modal=False,
            )
            try:
                dlg.update_idletasks()
                # Image entry (index 1) is selected by default
                self.assertEqual(dlg.selected_entry()["msg_index"], 1)
                self.assertEqual(str(dlg.copy_filename_btn.cget("state")), "disabled")

                with (
                    patch("tkinter.messagebox.showinfo", side_effect=AssertionError("No popup")),
                    patch("tkinter.messagebox.showwarning", side_effect=AssertionError("No popup")),
                ):
                    dlg.copy_search_cue_btn.invoke()
                    self.assertEqual(dlg.clipboard_get(), "项目二期接口联调文档附图")
                    self.assertIn("项目二期接口联调文档附图", dlg.status_var.get())

                    # Select file entry (index 2)
                    file_key = dlg.filtered_entries[1]["key"]
                    dlg.tree.selection_set(file_key)
                    dlg.tree.focus(file_key)
                    dlg.tree.event_generate("<<TreeviewSelect>>")
                    dlg.update_idletasks()

                    self.assertEqual(str(dlg.copy_filename_btn.cget("state")), "normal")
                    dlg.copy_filename_btn.invoke()
                    self.assertEqual(dlg.clipboard_get(), "接口联调方案v3.pdf")
                    self.assertIn("接口联调方案v3.pdf", dlg.status_var.get())

                    dlg.open_preview_btn.invoke()
                    self.assertEqual(len(preview_calls), 1)
                    called_jp, called_kw = preview_calls[0]
                    self.assertEqual(called_jp.resolve(), json_path.resolve())
                    self.assertEqual(called_kw["target_msg_index"], 2)
                    self.assertEqual(called_kw["target_msg_key"], list(export_range.msg_dedup_key(messages[2])))
            finally:
                dlg.destroy()

            # Also verify default preview opener (on_open_preview=None) opens ChatPreview highlighted
            dlg_default = app_triage_ui.open_triage_dialog(self.root, out_root, modal=False)
            try:
                dlg_default.update_idletasks()
                win = dlg_default.open_selected_preview()
                self.assertIsInstance(win, preview.ChatPreview)
                win.update_idletasks()
                hl = win.text.tag_ranges("target_highlight")
                self.assertTrue(hl)
                self.assertIn("09:01:00 | 张三", win.text.get(hl[0], hl[1]))
                win.destroy()
            finally:
                dlg_default.destroy()


class ChatPreviewWindowedPaginationAndModalGrabTests(unittest.TestCase):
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

    def test_large_chat_target_jump_uses_bounded_window_and_no_frame_separators(self):
        total = 5000
        messages = [
            {
                "server_id": str(10000 + i),
                "time": f"2026-12-{(i // 300) + 1:02d} {(i % 24):02d}:{(i % 60):02d}:00",
                "sender": "张三" if i % 2 == 0 else "我",
                "type": "文本",
                "type_code": 1,
                "content": f"第{i}条测试历史消息",
            }
            for i in range(total)
        ]

        with tempfile.TemporaryDirectory() as td:
            json_path = Path(td) / "chat_full_parsed.json"
            json_path.write_text(
                json.dumps({"chat_name": "大群", "messages": messages}, ensure_ascii=False),
                encoding="utf-8-sig",
            )

            t0 = time.perf_counter()
            win = preview.open_chat_preview(self.root, json_path, target_msg_index=5)
            elapsed = time.perf_counter() - t0
            self.assertIsNotNone(win)
            try:
                win.update_idletasks()
                self.assertEqual(win.start_index, 0)
                self.assertEqual(win.end_index, win.PAGE_SIZE)
                self.assertEqual(len(win.separator_widgets), 0)
                self.assertLess(elapsed, 2.0)

                hl = win.text.tag_ranges("target_highlight")
                self.assertTrue(hl)
                self.assertIn("第5条测试历史消息", win.text.get(hl[0], hl[1]))

                # Verify _load_newer paginates forward and caps rendered window <= MAX_WINDOW_SIZE
                for _ in range(7):
                    win._load_newer()
                self.assertLessEqual(win.end_index - win.start_index, win.MAX_WINDOW_SIZE)
                self.assertGreater(win.end_index, win.PAGE_SIZE)
            finally:
                win.destroy()

    def test_modal_triage_and_history_dialogs_hand_over_and_restore_grab(self):
        import app as gui_app

        messages = [
            {
                "server_id": "501",
                "time": "2026-12-01 10:00:00",
                "sender": "客户A",
                "type": "图片",
                "type_code": 3,
                "content": "[图片]",
                "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
            }
        ]
        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            chat_dir = out_root / "客户A"
            chat_dir.mkdir(parents=True)
            json_path = chat_dir / "chat_full_parsed.json"
            json_path.write_text(
                json.dumps({"chat_name": "客户A", "messages": messages}, ensure_ascii=False),
                encoding="utf-8-sig",
            )

            # 1. AttachmentTriageDialog (modal=True) -> open_chat_preview(self.root, ...)
            dlg = app_triage_ui.open_triage_dialog(
                self.root,
                out_root,
                on_open_preview=lambda jp, **kw: preview.open_chat_preview(self.root, jp, **kw),
                modal=True,
            )
            dlg.update_idletasks()
            self.assertIs(self.root.grab_current(), dlg)

            pwin = dlg.open_selected_preview()
            self.assertIsInstance(pwin, preview.ChatPreview)
            pwin.update_idletasks()
            self.assertTrue(pwin._is_modal)
            self.assertIs(self.root.grab_current(), pwin)
            self.assertEqual(pwin.winfo_parent(), str(dlg))

            pwin.destroy()
            self.root.update_idletasks()
            self.assertIs(self.root.grab_current(), dlg)

            dlg.destroy()
            self.root.update_idletasks()
            self.assertIsNone(self.root.grab_current())

            # 2. _ExportHistoryDialog (modal=True) -> _preview()
            records = [
                {
                    "chat_name": "客户A",
                    "username": "wxid_a",
                    "is_group": False,
                    "count": 1,
                    "last_time": "2026-12-01 10:00:00",
                    "missing_media_count": 1,
                    "est_range": "",
                    "updated_at": "2026-12-01 10:01:00",
                    "chat_dir": str(chat_dir),
                    "json_path": str(json_path),
                }
            ]
            opened_previews = []
            hdlg = gui_app._ExportHistoryDialog(
                self.root,
                records,
                on_preview=lambda jp, **kw: opened_previews.append(preview.open_chat_preview(self.root, jp, **kw)),
                on_open_path=lambda _p: None,
                out_root=out_root,
            )
            hdlg.update_idletasks()
            self.assertIs(self.root.grab_current(), hdlg)

            hdlg._preview()
            self.assertEqual(len(opened_previews), 1)
            hpwin = opened_previews[0]
            hpwin.update_idletasks()
            self.assertIs(self.root.grab_current(), hpwin)
            self.assertEqual(hpwin.winfo_parent(), str(hdlg))

            hpwin.destroy()
            self.root.update_idletasks()
            self.assertIs(self.root.grab_current(), hdlg)

            hdlg.destroy()
            self.root.update_idletasks()
            self.assertIsNone(self.root.grab_current())

            # 3. Non-modal open from main root keeps modal=False and no grab
            plain = preview.open_chat_preview(self.root, json_path)
            plain.update_idletasks()
            self.assertFalse(plain._is_modal)
            self.assertIsNone(self.root.grab_current())
            plain.destroy()

    def test_three_level_nested_modal_grab_restores_in_lifo_order(self):
        w1 = tk.Toplevel(self.root)
        w1.withdraw()
        window_utils.place_child_window(w1, self.root, width=300, height=200, modal=True)
        self.assertIs(self.root.grab_current(), w1)

        w2 = tk.Toplevel(w1)
        w2.withdraw()
        window_utils.place_child_window(w2, w1, width=260, height=180, modal=True)
        self.assertIs(self.root.grab_current(), w2)

        w3 = tk.Toplevel(w2)
        w3.withdraw()
        window_utils.place_child_window(w3, w2, width=220, height=160, modal=True)
        self.assertIs(self.root.grab_current(), w3)

        w3.destroy()
        self.root.update_idletasks()
        self.assertIs(self.root.grab_current(), w2)

        w2.destroy()
        self.root.update_idletasks()
        self.assertIs(self.root.grab_current(), w1)

        w1.destroy()
        self.root.update_idletasks()
        self.assertIsNone(self.root.grab_current())


if __name__ == "__main__":
    unittest.main()
