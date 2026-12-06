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

import app as gui_app
import app_config


class MultiSelectConfigTests(unittest.TestCase):
    def test_last_selected_chats_round_trip_dedup_and_cap(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            items = [
                {"name": "张三", "username": "wxid_a", "is_group": False},
                {"name": "张三重复", "username": "wxid_a", "is_group": False},
                {"name": "产品群", "username": "1001@chatroom", "is_group": True},
            ]
            for i in range(app_config.MAX_SELECTED_CHATS + 10):
                items.append({"name": f"群{i}", "username": f"room_{i}@chatroom", "is_group": True})

            app_config.save_settings({"last_selected_chats": items}, path=cfg)
            loaded = app_config.load_settings(path=cfg)
            saved_list = loaded["last_selected_chats"]
            self.assertEqual(len(saved_list), app_config.MAX_SELECTED_CHATS)
            self.assertEqual(saved_list[0], {"name": "张三", "username": "wxid_a", "is_group": False})
            self.assertEqual(saved_list[1], {"name": "产品群", "username": "1001@chatroom", "is_group": True})

            app_config.save_settings({"last_selected_chats": []}, path=cfg)
            self.assertEqual(app_config.load_settings(path=cfg)["last_selected_chats"], [])

    def test_missing_last_selected_chats_defaults_to_empty(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            cfg.write_text(json.dumps({"last_chat_name": "老友"}), encoding="utf-8")
            loaded = app_config.load_settings(path=cfg)
            self.assertEqual(loaded["last_selected_chats"], [])
            self.assertEqual(loaded["last_chat_name"], "老友")


class MultiSelectDialogTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()

    def tearDown(self):
        try:
            self.root.destroy()
        except Exception:
            pass

    def test_export_history_dialog_multi_select_and_filter_preserves_checks(self):
        records = [
            {
                "chat_name": "张三",
                "username": "wxid_z3",
                "is_group": False,
                "message_count": 120,
                "last_time_text": "2026-12-01 10:00:00",
                "updated_at": "2026-12-01 12:00:00",
                "missing_media_count": 0,
            },
            {
                "chat_name": "产品研发群",
                "username": "2001@chatroom",
                "is_group": True,
                "message_count": 560,
                "last_time_text": "2026-12-02 18:00:00",
                "updated_at": "2026-12-02 19:00:00",
                "missing_media_count": 2,
                "missing_media_days": 1,
            },
            {
                "chat_name": "李四",
                "username": "wxid_l4",
                "is_group": False,
                "message_count": 42,
                "last_time_text": "2026-11-30 09:00:00",
                "updated_at": "2026-11-30 10:00:00",
                "missing_media_count": 0,
            },
        ]
        dlg = gui_app._ExportHistoryDialog(
            self.root,
            records,
            on_preview=lambda _p: None,
            on_open_path=lambda _p: None,
            existing_keys={("u", "wxid_z3")},
        )
        try:
            self.assertEqual(dlg._checked, {0})
            self.assertEqual(dlg.choose_btn.cget("text"), "选中并续导新增")

            dlg.query_var.set("群")
            dlg.update_idletasks()
            self.assertEqual(dlg.filtered_indices, [1])
            self.assertEqual(dlg._checked, {0})

            dlg._select_filtered()
            self.assertEqual(dlg._checked, {0, 1})
            self.assertEqual(dlg.choose_btn.cget("text"), "选中并续导新增 (2)")

            dlg.query_var.set("")
            dlg.update_idletasks()
            self.assertEqual(len(dlg.tree.get_children()), 3)
            self.assertEqual(dlg.tree.item("0", "values")[0], "√")
            self.assertEqual(dlg.tree.item("1", "values")[0], "√")
            self.assertEqual(dlg.tree.item("2", "values")[0], "")

            dlg._choose_incremental()
            self.assertEqual([r["username"] for r in dlg.selected_records], ["wxid_z3", "2001@chatroom"])
            self.assertIsNone(dlg.selected_for_incremental)
        finally:
            if dlg.winfo_exists():
                dlg.destroy()

    def test_chat_picker_dialog_select_scheduled_shortcut(self):
        chats = [
            {"name": "张三", "username": "wxid_z3", "is_group": False, "last_time_text": "12-05"},
            {"name": "产品群", "username": "2001@chatroom", "is_group": True, "last_time_text": "12-05"},
            {"name": "李四", "username": "wxid_l4", "is_group": False, "last_time_text": "12-04"},
        ]
        dlg = gui_app._ChatPickerDialog(
            self.root,
            chats,
            existing_keys=set(),
            scheduled_keys={("u", "2001@chatroom"), ("u", "wxid_l4")},
        )
        try:
            self.assertEqual(dlg._scheduled_indices, [1, 2])
            dlg._select_scheduled()
            self.assertEqual(dlg._checked, {1, 2})
            dlg._confirm()
            self.assertEqual([c["username"] for c in dlg.selected_list], ["2001@chatroom", "wxid_l4"])
        finally:
            if dlg.winfo_exists():
                dlg.destroy()


class MainWindowMultiSelectTests(unittest.TestCase):
    def _create_app(self, *, settings_override=None, history=None, schedule=None):
        base_settings = dict(app_config.DEFAULT_SETTINGS)
        base_settings["recent_chats"] = []
        base_settings["last_selected_chats"] = []
        base_settings["window_bounds"] = {}
        if settings_override:
            base_settings.update(settings_override)

        saved_capture = []
        patches = [
            patch.object(gui_app, "load_settings", return_value=base_settings),
            patch.object(gui_app, "save_settings", side_effect=lambda cfg: saved_capture.append(dict(cfg))),
            patch.object(gui_app, "clear_current_sensitive_cache", return_value={"removed": [], "failed": []}),
            patch.object(gui_app, "is_wechat_running", return_value=True),
            patch.object(gui_app, "list_export_history", return_value=list(history or [])),
            patch.object(gui_app, "load_schedule", return_value=dict(schedule or {"enabled": False, "chats": []})),
            patch.object(gui_app, "read_recent_schedule_runs", return_value=[]),
            patch.object(gui_app, "read_events", return_value=[]),
            # Deterministic theme regardless of this machine's Windows light/dark mode.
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
        return app, saved_capture

    def test_startup_restores_multi_select_panel_and_remove_clear_flow(self):
        saved_multi = [
            {"name": "张三", "username": "wxid_z3", "is_group": False},
            {"name": "产品群", "username": "2001@chatroom", "is_group": True},
            {"name": "李四", "username": "wxid_l4", "is_group": False},
        ]
        history = [
            {
                "chat_name": "张三",
                "username": "wxid_z3",
                "is_group": False,
                "message_count": 88,
                "last_time_text": "2026-12-05 12:00:00",
                "updated_at": "2026-12-05 12:10:00",
            }
        ]
        app, saved_capture = self._create_app(
            settings_override={"last_selected_chats": saved_multi},
            history=history,
        )

        self.assertEqual(len(app.selected_contacts), 3)
        self.assertEqual(app.export_btn.cget("text"), "导出选中会话 (3)")
        self.assertEqual(len(app.multi_sel_tree.get_children()), 3)
        self.assertTrue(bool(app.multi_sel_frame.winfo_manager()))
        self.assertIn("已导至 2026-12-05 12:00:00", app.multi_sel_tree.item("0", "values")[3])
        self.assertEqual(app.multi_sel_tree.item("1", "values")[3], "首次全量建档")

        # Remove two rows -> 1 chat left -> panel hides and button returns to single-chat label
        app.multi_sel_tree.selection_set(("0", "2"))
        app._remove_selected_from_multi()
        app.update_idletasks()
        self.assertEqual(len(app.selected_contacts), 1)
        self.assertEqual(app.selected_contacts[0]["username"], "2001@chatroom")
        self.assertEqual(app.export_btn.cget("text"), "导出当前会话")
        self.assertEqual(app.multi_sel_frame.winfo_manager(), "")
        self.assertEqual(saved_capture[-1]["last_selected_chats"], [])

        # Clear completely
        app._set_selected_contacts(saved_multi)
        app._clear_multi_selection()
        self.assertEqual(app.selected_contacts, [])
        self.assertEqual(app.name_var.get(), "")
        self.assertEqual(saved_capture[-1]["last_selected_chats"], [])

    def test_load_scheduled_chats_into_selection(self):
        sched = {
            "enabled": True,
            "chats": [
                {"name": "客户A", "username": "wxid_ca", "is_group": False},
                {"name": "项目群", "username": "999@chatroom", "is_group": True},
            ],
        }
        app, saved_capture = self._create_app(schedule=sched)
        self.assertEqual(app.multi_sel_frame.winfo_manager(), "")

        app.load_scheduled_chats_into_selection()
        app.update_idletasks()
        self.assertEqual(len(app.selected_contacts), 2)
        self.assertTrue(bool(app.multi_sel_frame.winfo_manager()))
        self.assertEqual(app.export_btn.cget("text"), "导出选中会话 (2)")
        self.assertEqual(len(saved_capture[-1]["last_selected_chats"]), 2)


class UnnamedGroupSynthesisTests(unittest.TestCase):
    def test_batch_chat_candidates_synthesizes_unnamed_groups_and_preserves_named(self):
        import hashlib
        import sqlite3
        import exporter_core as core

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            contact_db = root / "contact.db"
            msg_db = root / "message_0.db"

            conn = sqlite3.connect(contact_db)
            try:
                conn.execute(
                    "CREATE TABLE contact (id INTEGER PRIMARY KEY, username TEXT, nick_name TEXT, remark TEXT)"
                )
                conn.execute("CREATE TABLE name2id (username TEXT)")
                conn.execute("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, owner TEXT)")
                conn.execute("CREATE TABLE chatroom_member (room_id INTEGER, member_id INTEGER)")

                contacts = [
                    (1, "wxid_self", "陈肯", ""),
                    (2, "wxid_bu", "布老师", ""),
                    (3, "wxid_af", "非洲矿业", ""),
                    (4, "wxid_m3", "成员3", ""),
                    (5, "wxid_m4", "成员4", ""),
                    (6, "wxid_m5", "成员5", ""),
                    (7, "111@chatroom", "", ""),
                    (8, "222@chatroom", "", ""),
                    (9, "333@chatroom", "项目群", ""),
                ]
                conn.executemany(
                    "INSERT INTO contact(id, username, nick_name, remark) VALUES (?, ?, ?, ?)",
                    contacts,
                )
                for cid, uname, _n, _r in contacts:
                    conn.execute("INSERT INTO name2id(rowid, username) VALUES (?, ?)", (cid, uname))

                conn.execute("INSERT INTO chat_room(id, username, owner) VALUES (1, '111@chatroom', 'wxid_bu')")
                conn.execute("INSERT INTO chat_room(id, username, owner) VALUES (2, '222@chatroom', 'wxid_self')")
                conn.execute("INSERT INTO chat_room(id, username, owner) VALUES (3, '333@chatroom', 'wxid_self')")

                # Room 1: 3 members (self + 2 others)
                conn.executemany(
                    "INSERT INTO chatroom_member(room_id, member_id) VALUES (?, ?)",
                    [(1, 1), (1, 2), (1, 3)],
                )
                # Room 2: 5 members (self + 4 others)
                conn.executemany(
                    "INSERT INTO chatroom_member(room_id, member_id) VALUES (?, ?)",
                    [(2, 1), (2, 2), (2, 3), (2, 4), (2, 5)],
                )
                # Room 3: named group with members
                conn.executemany(
                    "INSERT INTO chatroom_member(room_id, member_id) VALUES (?, ?)",
                    [(3, 1), (3, 2)],
                )
                conn.commit()
            finally:
                conn.close()

            mconn = sqlite3.connect(msg_db)
            try:
                for u in ("111@chatroom", "222@chatroom", "333@chatroom"):
                    h = hashlib.md5(u.encode("utf-8")).hexdigest()
                    mconn.execute(f'CREATE TABLE "Msg_{h}" (local_id INTEGER)')
                mconn.commit()
            finally:
                mconn.close()

            class _FakeDB:
                _db_files = [
                    ("contact/contact.db", str(contact_db), None),
                    ("message/message_0.db", str(msg_db), None),
                ]

                def _open(self, rel):
                    p = contact_db if "contact" in rel else msg_db
                    return sqlite3.connect(p.as_uri() + "?mode=ro", uri=True)

                def _message_dbs(self):
                    return ["message/message_0.db"]

                def _nickname_index(self):
                    return {
                        "wxid_self": "陈肯",
                        "wxid_bu": "布老师",
                        "wxid_af": "非洲矿业",
                        "wxid_m3": "成员3",
                        "wxid_m4": "成员4",
                        "111@chatroom": "111@chatroom",
                        "222@chatroom": "222@chatroom",
                        "333@chatroom": "项目群",
                    }

                def get_self_info(self):
                    return {"username": "wxid_self"}

            chats, unresolved = core._batch_chat_candidates(_FakeDB())
            self.assertEqual(unresolved, 0)
            by_user = {c["username"]: c for c in chats}
            self.assertEqual(by_user["111@chatroom"]["name"], "布老师、非洲矿业 (3)")
            self.assertEqual(by_user["111@chatroom"]["members"], ["陈肯", "布老师", "非洲矿业"])
            self.assertEqual(by_user["222@chatroom"]["name"], "布老师、非洲矿业、成员3等 (5)")
            self.assertIn("成员4", by_user["222@chatroom"]["members"])
            self.assertEqual(by_user["333@chatroom"]["name"], "项目群")
            self.assertEqual(by_user["333@chatroom"]["members"], [])

            # Picker search matches hidden member ("成员4") in both manual & schedule dialogs
            root_tk = tk.Tk()
            root_tk.withdraw()
            try:
                import app_schedule_ui

                pdlg = gui_app._ChatPickerDialog(root_tk, chats)
                try:
                    pdlg.query_var.set("成员4")
                    pdlg.update_idletasks()
                    self.assertEqual(len(pdlg.filtered_indices), 1)
                    self.assertEqual(pdlg.all_chats[pdlg.filtered_indices[0]]["username"], "222@chatroom")
                finally:
                    pdlg.destroy()

                sdlg = app_schedule_ui.MultiChatPickerDialog(root_tk, chats)
                try:
                    sdlg.search_var.set("成员4")
                    sdlg.update_idletasks()
                    self.assertEqual(len(sdlg._filtered_indices), 1)
                    self.assertEqual(sdlg.all_chats[sdlg._filtered_indices[0]]["username"], "222@chatroom")
                finally:
                    sdlg.destroy()
            finally:
                root_tk.destroy()

    def test_export_selected_chats_resolves_raw_unnamed_group_target_name(self):
        import sqlite3
        import exporter_core as core

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            contact_db = root / "contact.db"
            conn = sqlite3.connect(contact_db)
            try:
                conn.execute(
                    "CREATE TABLE contact (id INTEGER PRIMARY KEY, username TEXT, nick_name TEXT, remark TEXT)"
                )
                conn.execute("CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, owner TEXT)")
                conn.execute("CREATE TABLE chatroom_member (room_id INTEGER, member_id INTEGER)")
                conn.executemany(
                    "INSERT INTO contact(id, username, nick_name, remark) VALUES (?, ?, ?, ?)",
                    [
                        (1, "wxid_self", "陈肯", ""),
                        (2, "wxid_bu", "布老师", ""),
                        (3, "wxid_af", "非洲矿业", ""),
                        (4, "555@chatroom", "", ""),
                    ],
                )
                conn.execute("INSERT INTO chat_room(id, username, owner) VALUES (1, '555@chatroom', 'wxid_bu')")
                conn.executemany(
                    "INSERT INTO chatroom_member(room_id, member_id) VALUES (?, ?)",
                    [(1, 1), (1, 2), (1, 3)],
                )
                conn.commit()
            finally:
                conn.close()

            class _FakeDB:
                _db_files = [("contact/contact.db", str(contact_db), None)]

                def _open(self, _rel):
                    return sqlite3.connect(contact_db.as_uri() + "?mode=ro", uri=True)

                def _nickname_index(self):
                    return {"wxid_self": "陈肯", "wxid_bu": "布老师", "wxid_af": "非洲矿业", "555@chatroom": "555@chatroom"}

                def get_self_info(self):
                    return {"username": "wxid_self"}

            captured = []

            def _fake_export_chat(**kwargs):
                captured.append(kwargs.get("contact"))
                return {
                    "added_message_count": 1,
                    "message_count": 1,
                    "output_dir": str(root / "out"),
                    "json": None,
                    "media_stats": {},
                    "no_new_messages": False,
                    "no_matching_messages": False,
                }

            with (
                patch.object(core, "WeChatDB", return_value=_FakeDB()),
                patch.object(core, "_export_chat_impl", side_effect=_fake_export_chat),
            ):
                res = core._export_selected_chats_impl(
                    [{"name": "555@chatroom", "username": "555@chatroom", "is_group": True}],
                    out_root=root / "out",
                    export_voices=False,
                    workdir=str(root / "wd"),
                )
            self.assertEqual(res["exported"], 1)
            self.assertEqual(captured[0]["name"], "布老师、非洲矿业 (3)")


if __name__ == "__main__":
    unittest.main()
