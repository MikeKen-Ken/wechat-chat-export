# -*- coding: utf-8 -*-
import hashlib
import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import export_range


def load_core(media_downloader_mock=None):
    wechatauto = ModuleType("wechatauto")
    wechatauto.WeChatDB = Mock(side_effect=AssertionError("Real WeChatDB is forbidden"))
    wechatauto.MediaDownloader = media_downloader_mock or Mock(
        side_effect=AssertionError("MediaDownloader should not be constructed")
    )

    zstandard = ModuleType("zstandard")
    zstandard.ZstdDecompressor = Mock(side_effect=AssertionError("No zstd fixtures"))

    pillow = ModuleType("PIL")
    pillow.Image = Mock()
    pillow.ImageStat = Mock()

    with patch.dict(sys.modules, {
        "wechatauto": wechatauto,
        "zstandard": zstandard,
        "PIL": pillow,
    }):
        spec = importlib.util.spec_from_file_location(
            "_range_exporter_core",
            ROOT / "exporter_core.py",
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


def create_message_db(path: Path, username: str, messages: list[dict]):
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
        conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'wxid_self')")
        conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (2, ?)", (username,))

        md5hex = hashlib.md5(username.encode("utf-8")).hexdigest()
        conn.execute(
            f'CREATE TABLE "Msg_{md5hex}" ('
            "local_id INTEGER, local_type INTEGER, server_id INTEGER, "
            "real_sender_id INTEGER, create_time INTEGER, message_content TEXT, "
            "source TEXT, compress_content BLOB, packed_info_data BLOB, sort_seq INTEGER)"
        )
        for m in messages:
            conn.execute(
                f'INSERT INTO "Msg_{md5hex}" VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (
                    m["local_id"],
                    m.get("local_type", 1),
                    m.get("server_id", 1000 + m["local_id"]),
                    m.get("real_sender_id", 2),
                    m["create_time"],
                    m.get("message_content", f"msg-{m['local_id']}"),
                    m.get("source"),
                    m.get("compress_content"),
                    m.get("packed_info_data"),
                    m["sort_seq"],
                ),
            )
        conn.commit()
    finally:
        conn.close()


class FakeDB:
    def __init__(self, msg_db_path: Path, self_username="wxid_self", nicks=None):
        self.msg_db_path = msg_db_path
        self.self_username = self_username
        self.nicks = nicks or {"wxid_self": "我", "wxid_client": "客户A"}

    def _message_dbs(self):
        return ["message/message_0.db"]

    def _open(self, rel):
        return sqlite3.connect(
            self.msg_db_path.as_uri() + "?mode=ro",
            uri=True,
        )

    def _nickname_index(self):
        return dict(self.nicks)

    def get_self_info(self):
        return {"username": self.self_username}


class ExportRangeUnitTests(unittest.TestCase):
    def test_parse_date_range_valid_and_open_ended(self):
        self.assertIsNone(export_range.parse_date_range(None, ""))
        spec = export_range.parse_date_range("2026-11-20", "2026-11-29")
        self.assertIsNotNone(spec)
        self.assertEqual(spec.start_date, "2026-11-20")
        self.assertEqual(spec.end_date, "2026-11-29")
        self.assertEqual(
            spec.start_ts,
            int(datetime(2026, 11, 20, 0, 0, 0).timestamp()),
        )
        self.assertEqual(
            spec.end_ts,
            int(datetime(2026, 11, 29, 23, 59, 59).timestamp()),
        )

        open_start = export_range.parse_date_range("2026-11-25", None)
        self.assertIsNotNone(open_start.start_ts)
        self.assertIsNone(open_start.end_ts)

    def test_parse_date_range_invalid_and_reversed(self):
        with self.assertRaises(ValueError):
            export_range.parse_date_range("2026/11/20", "2026-11-29")
        with self.assertRaises(ValueError):
            export_range.parse_date_range("2026-11-29", "2026-11-20")

    def test_compute_preset_dates(self):
        ref = date(2026, 11, 29)
        self.assertEqual(export_range.compute_preset_dates("today", ref), ("2026-11-29", "2026-11-29"))
        self.assertEqual(export_range.compute_preset_dates("last_7_days", ref), ("2026-11-23", "2026-11-29"))
        self.assertEqual(export_range.compute_preset_dates("last_30_days", ref), ("2026-10-31", "2026-11-29"))
        self.assertEqual(export_range.compute_preset_dates("this_month", ref), ("2026-11-01", "2026-11-29"))

    def test_filter_rows_by_date_handles_seconds_and_ms(self):
        t1 = int(datetime(2026, 11, 19, 23, 59, 59).timestamp())
        t2 = int(datetime(2026, 11, 20, 0, 0, 0).timestamp())
        t3_ms = int(datetime(2026, 11, 29, 23, 59, 59).timestamp()) * 1000
        t4 = int(datetime(2026, 11, 30, 0, 0, 0).timestamp())
        rows = [
            {"local_id": 1, "create_time": t1},
            {"local_id": 2, "create_time": t2},
            {"local_id": 3, "create_time": t3_ms},
            {"local_id": 4, "create_time": t4},
        ]
        spec = export_range.parse_date_range("2026-11-20", "2026-11-29")
        got = export_range.filter_rows_by_date(rows, spec)
        self.assertEqual([r["local_id"] for r in got], [2, 3])

    def test_legacy_full_json_bootstraps_watermark(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_root = Path(tmp)
            chat_dir = out_root / "客户A"
            chat_dir.mkdir(parents=True)
            (chat_dir / "chat_full_parsed.json").write_text(
                json.dumps({
                    "chat_name": "客户A",
                    "messages": [
                        {"local_id": 1, "sort_seq": 100, "time": "2026-11-28 10:00:00", "server_id": "11"},
                        {"local_id": 2, "sort_seq": 200, "time": "2026-11-28 11:00:00", "server_id": "12"},
                    ],
                }),
                encoding="utf-8-sig",
            )
            wm = export_range.load_watermark(out_root, "wxid_client", base_chat_dir=chat_dir)
            self.assertIsNotNone(wm)
            self.assertEqual(wm["last_sort_seq"], 200)
            self.assertEqual(wm["last_local_id"], 2)
            self.assertEqual(wm["source"], "legacy_full_json")

            rows = [
                {"local_id": 2, "sort_seq": 200, "create_time": 1700000000},
                {"local_id": 3, "sort_seq": 300, "create_time": 1700000100},
            ]
            delta = export_range.filter_rows_incremental(rows, wm)
            self.assertEqual([r["local_id"] for r in delta], [3])


class ExportRangeIntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "exports"
        self.msg_db = self.root / "message_0.db"
        self.contact = {"username": "wxid_client", "name": "客户A", "is_group": False}

    def _ts(self, y, m, d, hh=10, mm=0, ss=0):
        return int(datetime(y, m, d, hh, mm, ss).timestamp())

    def test_full_then_incremental_and_date_range_flow(self):
        core = load_core()
        msgs = [
            {"local_id": 1, "sort_seq": 100, "create_time": self._ts(2026, 11, 20), "message_content": "day1"},
            {"local_id": 2, "sort_seq": 200, "create_time": self._ts(2026, 11, 25), "message_content": "day2"},
        ]
        create_message_db(self.msg_db, "wxid_client", msgs)
        db = FakeDB(self.msg_db)

        # 1. Full export creates chat_full_* and establishes watermark.
        res_full = core._export_chat_impl(out_root=self.out, db=db, contact=self.contact)
        self.assertEqual(res_full["message_count"], 2)
        self.assertTrue(Path(res_full["txt"]).name == "chat_full_for_llm.txt")
        self.assertTrue((self.out / export_range.WATERMARK_FILENAME).is_file())

        # 2. Incremental export with no new messages returns no_new_messages without creating delta_*.
        res_empty = core._export_chat_impl(out_root=self.out, db=db, contact=self.contact, incremental=True)
        self.assertTrue(res_empty["no_new_messages"])
        self.assertEqual(res_empty["message_count"], 0)
        delta_dirs = list((self.out / "客户A").glob("delta_*"))
        self.assertEqual(delta_dirs, [])

        # 3. Date-range export creates range_* folder and does NOT disturb watermark.
        res_range = core._export_chat_impl(
            out_root=self.out,
            db=db,
            contact=self.contact,
            start_date="2026-11-24",
            end_date="2026-11-26",
        )
        self.assertEqual(res_range["message_count"], 1)
        self.assertIn("range_2026-11-24_to_2026-11-26", res_range["output_dir"])
        self.assertIn("day2", Path(res_range["txt"]).read_text(encoding="utf-8-sig"))
        wm_mid = export_range.load_watermark(self.out, "wxid_client")
        self.assertEqual(wm_mid["last_sort_seq"], 200)

        # 4. Add a new message and run incremental twice (2nd should be empty, 1st appends in-place to chat_full_*).
        msgs.append({"local_id": 3, "sort_seq": 300, "create_time": self._ts(2026, 11, 29), "message_content": "day3-new"})
        create_message_db(self.msg_db, "wxid_client", msgs)
        res_delta = core._export_chat_impl(out_root=self.out, db=db, contact=self.contact, incremental=True)
        self.assertFalse(res_delta["no_new_messages"])
        self.assertEqual(res_delta["added_message_count"], 1)
        self.assertEqual(res_delta["message_count"], 3)
        self.assertEqual(res_delta["output_dir"], res_full["output_dir"])
        self.assertEqual(list((self.out / "客户A").glob("delta_*")), [])
        full_txt_after = Path(res_full["txt"]).read_text(encoding="utf-8-sig")
        self.assertIn("day1", full_txt_after)
        self.assertIn("day2", full_txt_after)
        self.assertIn("day3-new", full_txt_after)
        merged_json = json.loads(Path(res_full["json"]).read_text(encoding="utf-8-sig"))
        self.assertEqual(merged_json["message_count"], 3)
        self.assertEqual(merged_json["added_message_count"], 1)

        res_empty2 = core._export_chat_impl(out_root=self.out, db=db, contact=self.contact, incremental=True)
        self.assertTrue(res_empty2["no_new_messages"])

    def test_filtered_out_media_does_not_invoke_media_downloader(self):
        md_instance = Mock()
        md_mock = Mock(return_value=md_instance)
        core = load_core(media_downloader_mock=md_mock)
        msgs = [
            {"local_id": 1, "local_type": 3, "sort_seq": 100, "create_time": self._ts(2026, 11, 10), "message_content": "<img/>"},
            {"local_id": 2, "local_type": 1, "sort_seq": 200, "create_time": self._ts(2026, 11, 29), "message_content": "text only"},
        ]
        create_message_db(self.msg_db, "wxid_client", msgs)
        db = FakeDB(self.msg_db)

        with (
            patch.object(core, "_index_image_files", side_effect=AssertionError("should not index images")),
            patch.object(core, "_ensure_cfg_dword", side_effect=AssertionError("should not probe image cfg")),
        ):
            res = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_images=True,
                start_date="2026-11-28",
                end_date="2026-11-29",
            )
        self.assertEqual(res["message_count"], 1)
        self.assertEqual(res["media_stats"]["images_requested"], 0)
        md_instance.decrypt_image.assert_not_called()

    def test_export_all_incremental_tracks_skipped_up_to_date(self):
        core = load_core()
        contacts = [
            {"username": "wxid_a", "name": "A", "is_group": False, "last_time": 100},
            {"username": "wxid_b", "name": "B", "is_group": False, "last_time": 90},
        ]

        def fake_impl(**kwargs):
            uname = kwargs["contact"]["username"]
            if uname == "wxid_b":
                return {
                    "chat_name": "B",
                    "is_group": False,
                    "message_count": 0,
                    "no_new_messages": True,
                    "no_matching_messages": False,
                    "sender_resolution_counts": {},
                    "media_stats": core._empty_media_stats(),
                    "output_dir": str(self.out / kwargs["folder_name"]),
                    "txt": None,
                    "md": None,
                    "json": None,
                }
            delta_dir = self.out / kwargs["folder_name"] / "delta_20261129_180000"
            delta_dir.mkdir(parents=True, exist_ok=True)
            return {
                "chat_name": "A",
                "is_group": False,
                "message_count": 4,
                "no_new_messages": False,
                "no_matching_messages": False,
                "sender_resolution_counts": {"resolved": 4},
                "media_stats": core._empty_media_stats(),
                "output_dir": str(delta_dir),
                "txt": str(delta_dir / "chat_delta_for_llm.txt"),
                "md": str(delta_dir / "chat_delta_for_llm.md"),
                "json": str(delta_dir / "chat_delta_parsed.json"),
            }

        with (
            patch.object(core, "WeChatDB", return_value=object()),
            patch.object(core, "_batch_chat_candidates", return_value=(contacts, 0)),
            patch.object(core, "_export_chat_impl", side_effect=fake_impl),
        ):
            res = core._export_all_chats_impl(out_root=self.out, incremental=True)

        self.assertEqual(res["exported"], 1)
        self.assertEqual(res["skipped_empty"], 1)
        self.assertEqual(res["failed"], 0)
        self.assertEqual(res["total_messages"], 4)
        index_md = Path(res["index_md"]).read_text(encoding="utf-8")
        self.assertIn("无新增消息", index_md)
        self.assertIn("delta_20261129_180000", index_md)


if __name__ == "__main__":
    unittest.main()
