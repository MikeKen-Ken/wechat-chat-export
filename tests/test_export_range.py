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

    def test_smart_diff_backfills_historical_gap_and_preserves_old_messages(self):
        core = load_core()
        msgs = [
            {"local_id": 1, "sort_seq": 100, "server_id": 1001, "create_time": self._ts(2026, 11, 20, 9), "message_content": "day20-old"},
            {"local_id": 2, "sort_seq": 300, "server_id": 1003, "create_time": self._ts(2026, 11, 22, 10), "message_content": "day22-tail"},
        ]
        create_message_db(self.msg_db, "wxid_client", msgs)
        db = FakeDB(self.msg_db)

        res_full = core._export_chat_impl(out_root=self.out, db=db, contact=self.contact)
        self.assertEqual(res_full["message_count"], 2)
        wm_before = export_range.load_watermark(self.out, "wxid_client")
        self.assertEqual(wm_before["last_sort_seq"], 300)

        # Phone sync backfills Nov 21 (higher local_id=99, older sort_seq=200),
        # AND even if Nov 20 was later cleaned from PC DB, and Nov 22 gets a new local_id=50 with same server_id=1003:
        synced_msgs = [
            {"local_id": 99, "sort_seq": 200, "server_id": 1002, "create_time": self._ts(2026, 11, 21, 14), "message_content": "day21-synced"},
            {"local_id": 50, "sort_seq": 300, "server_id": 1003, "create_time": self._ts(2026, 11, 22, 10), "message_content": "day22-tail"},
        ]
        create_message_db(self.msg_db, "wxid_client", synced_msgs)

        with patch.object(core, "load_rows", side_effect=AssertionError("smart diff should use index + selective fetch")):
            res_backfill = core._export_chat_impl(out_root=self.out, db=db, contact=self.contact, incremental=True)

        self.assertFalse(res_backfill["no_new_messages"])
        self.assertEqual(res_backfill["added_message_count"], 1)
        self.assertEqual(res_backfill["backfill_message_count"], 1)
        self.assertEqual(res_backfill["backfill_dates"], {"2026-11-21": 1})
        self.assertEqual(res_backfill["message_count"], 3)

        txt = Path(res_full["txt"]).read_text(encoding="utf-8-sig")
        pos_20 = txt.index("day20-old")
        pos_21 = txt.index("day21-synced")
        pos_22 = txt.index("day22-tail")
        self.assertLess(pos_20, pos_21)
        self.assertLess(pos_21, pos_22)

        # Watermark must stay monotonic (>= 300), never rolling back to 200.
        wm_after = export_range.load_watermark(self.out, "wxid_client")
        self.assertGreaterEqual(wm_after["last_sort_seq"], 300)

        # Re-running incremental immediately must be a no-op.
        res_noop = core._export_chat_impl(out_root=self.out, db=db, contact=self.contact, incremental=True)
        self.assertTrue(res_noop["no_new_messages"])

    def test_smart_diff_retries_missing_media_and_skips_rewrite_when_still_missing(self):
        md_instance = Mock()
        core = load_core(media_downloader_mock=Mock(return_value=md_instance))
        msgs = [
            {"local_id": 1, "local_type": 3, "sort_seq": 100, "server_id": 2001, "create_time": self._ts(2026, 11, 20, 9), "message_content": "<img/>"},
        ]
        create_message_db(self.msg_db, "wxid_client", msgs)
        db = FakeDB(self.msg_db)

        with (
            patch.object(core, "_index_image_files", return_value={}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, None)),
            patch.object(core, "_write_image_from_row", return_value=(None, "未下载原图")),
        ):
            res1 = core._export_chat_impl(out_root=self.out, db=db, contact=self.contact, export_images=True)
        self.assertEqual(res1["media_stats"]["images_exported"], 0)
        json_path = Path(res1["json"])
        mtime_before = json_path.stat().st_mtime_ns

        # Still unavailable -> must NOT rewrite files and should report no_new_messages.
        with (
            patch.object(core, "_index_image_files", return_value={}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, None)),
            patch.object(core, "_write_image_from_row", return_value=(None, "未下载原图")),
        ):
            res_still_fail = core._export_chat_impl(
                out_root=self.out, db=db, contact=self.contact, export_images=True, incremental=True
            )
        self.assertTrue(res_still_fail["no_new_messages"])
        self.assertEqual(json_path.stat().st_mtime_ns, mtime_before)

        # Now image is downloaded -> incremental repairs media cleanly.
        repaired_img = Path(res1["output_dir"]) / "media" / "images" / "100_1_high.jpg"
        repaired_img.parent.mkdir(parents=True, exist_ok=True)
        repaired_img.write_bytes(b"\xff\xd8\xffrepaired")
        with (
            patch.object(core, "_index_image_files", return_value={}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, None)),
            patch.object(
                core,
                "_write_image_from_row",
                return_value=({"kind": "image", "path": str(repaired_img), "variant": "high", "previewable": True}, None),
            ),
        ):
            res_repaired = core._export_chat_impl(
                out_root=self.out, db=db, contact=self.contact, export_images=True, incremental=True
            )
        self.assertFalse(res_repaired["no_new_messages"])
        self.assertEqual(res_repaired["added_message_count"], 0)
        self.assertEqual(res_repaired["repaired_media_count"], 1)
        data = json.loads(json_path.read_text(encoding="utf-8-sig"))
        self.assertTrue(data["messages"][0]["media"]["available"])

        # Subsequent incremental run sees repaired media and does nothing.
        res_done = core._export_chat_impl(
            out_root=self.out, db=db, contact=self.contact, export_images=True, incremental=True
        )
        self.assertTrue(res_done["no_new_messages"])

    def test_smart_diff_no_overwrite_tracks_delta_inventory(self):
        core = load_core()
        msgs = [
            {"local_id": 1, "sort_seq": 100, "server_id": 3001, "create_time": self._ts(2026, 11, 20), "message_content": "m1"},
            {"local_id": 2, "sort_seq": 300, "server_id": 3003, "create_time": self._ts(2026, 11, 22), "message_content": "m3"},
        ]
        create_message_db(self.msg_db, "wxid_client", msgs)
        db = FakeDB(self.msg_db)

        core._export_chat_impl(out_root=self.out, db=db, contact=self.contact, overwrite_existing=False)

        msgs.append({"local_id": 9, "sort_seq": 200, "server_id": 3002, "create_time": self._ts(2026, 11, 21), "message_content": "m2-backfill"})
        create_message_db(self.msg_db, "wxid_client", msgs)
        res_delta = core._export_chat_impl(
            out_root=self.out, db=db, contact=self.contact, incremental=True, overwrite_existing=False
        )
        self.assertEqual(res_delta["message_count"], 1)
        self.assertEqual(res_delta["backfill_message_count"], 1)
        self.assertTrue(Path(res_delta["output_dir"]).name.startswith("delta_"))

        # Second incremental run with overwrite_existing=False must see delta_* inventory and return empty.
        res_empty = core._export_chat_impl(
            out_root=self.out, db=db, contact=self.contact, incremental=True, overwrite_existing=False
        )
        self.assertTrue(res_empty["no_new_messages"])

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

    def test_missing_media_summary_report_lifecycle_and_gap_detection(self):
        msgs = [
            {
                "time": "2026-11-20 09:15:10",
                "sender": "客户A",
                "content": "[图片]",
                "media": {"kind": "image", "available": False, "path": None, "reason": "本机未找到 .dat"},
            },
            {
                "time": "2026-11-20 16:08:00",
                "sender": "客户A",
                "content": "[文件] 需求v2.docx",
                "media": {"kind": "file", "available": False, "path": None, "reason": "缓存未找到"},
            },
            {
                "time": "2026-11-21 10:00:00",
                "sender": "客户A",
                "content": "[视频号] 主播",
                "media": {"kind": "video", "available": False, "path": None, "source": "finder_feed", "reason": "视频号不可解密"},
            },
        ]
        summary = export_range.summarize_missing_media(msgs)
        self.assertEqual(summary["total_count"], 2)
        self.assertEqual(summary["day_count"], 1)
        self.assertEqual(summary["date_keys"], ["2026-11-20"])
        self.assertIn("需求v2.docx", summary["compact_lines"][0])
        self.assertIn("09:15", summary["compact_lines"][0])

        with tempfile.TemporaryDirectory() as td:
            chat_dir = Path(td)
            rp = export_range.write_or_cleanup_missing_media_report(chat_dir, "客户A", summary)
            self.assertIsNotNone(rp)
            self.assertTrue(rp.is_file())
            txt = rp.read_text(encoding="utf-8-sig")
            self.assertIn("需求v2.docx", txt)
            self.assertIn("2026-11-20", txt)

            cleared = export_range.write_or_cleanup_missing_media_report(
                chat_dir, "客户A", {"total_count": 0}
            )
            self.assertIsNone(cleared)
            self.assertFalse(rp.exists())

        # Daily-active chat with 1 missing day should be detected; sparse chat should not.
        daily_msgs = [
            {"time": f"2026-11-{day:02d} 10:00:00"}
            for day in range(1, 16)
            if day != 10
        ]
        self.assertEqual(export_range.detect_recent_zero_message_gaps(daily_msgs), ["2026-11-10"])

        sparse_msgs = [{"time": f"2026-11-{day:02d} 10:00:00"} for day in (1, 5, 10, 15, 20)]
        self.assertEqual(export_range.detect_recent_zero_message_gaps(sparse_msgs), [])

    def test_missing_media_report_auto_created_on_export_and_removed_after_repair(self):
        md_instance = Mock()
        core = load_core(media_downloader_mock=Mock(return_value=md_instance))
        msgs = [
            {"local_id": 1, "local_type": 3, "sort_seq": 100, "server_id": 4001, "create_time": self._ts(2026, 11, 20, 14, 30), "message_content": "<img/>"},
        ]
        create_message_db(self.msg_db, "wxid_client", msgs)
        db = FakeDB(self.msg_db)

        with (
            patch.object(core, "_index_image_files", return_value={}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, None)),
            patch.object(core, "_write_image_from_row", return_value=(None, "未下载原图")),
        ):
            res1 = core._export_chat_impl(out_root=self.out, db=db, contact=self.contact, export_images=True)

        report_path = Path(res1["output_dir"]) / export_range.MISSING_MEDIA_REPORT_FILENAME
        self.assertTrue(report_path.is_file())
        self.assertEqual(res1["missing_media_count"], 1)
        self.assertEqual(res1["missing_media_summary"]["date_keys"], ["2026-11-20"])

        # No-op incremental still surfaces pending missing-media reminder.
        with (
            patch.object(core, "_index_image_files", return_value={}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, None)),
            patch.object(core, "_write_image_from_row", return_value=(None, "未下载原图")),
        ):
            res_noop = core._export_chat_impl(
                out_root=self.out, db=db, contact=self.contact, export_images=True, incremental=True
            )
        self.assertTrue(res_noop["no_new_messages"])
        self.assertEqual(res_noop["missing_media_count"], 1)
        self.assertTrue(report_path.is_file())

        # Once repaired, checklist file is automatically removed.
        repaired_img = Path(res1["output_dir"]) / "media" / "images" / "100_1_high.jpg"
        repaired_img.parent.mkdir(parents=True, exist_ok=True)
        repaired_img.write_bytes(b"\xff\xd8\xffrepaired")
        with (
            patch.object(core, "_index_image_files", return_value={}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, None)),
            patch.object(
                core,
                "_write_image_from_row",
                return_value=({"kind": "image", "path": str(repaired_img), "variant": "high", "previewable": True}, None),
            ),
        ):
            res_fixed = core._export_chat_impl(
                out_root=self.out, db=db, contact=self.contact, export_images=True, incremental=True
            )
        self.assertEqual(res_fixed["missing_media_count"], 0)
        self.assertFalse(report_path.exists())

    def test_scheduler_format_run_detail_includes_missing_media_when_present(self):
        import scheduler

        plain = scheduler._format_run_detail([
            {"name": "客户A", "status": "exported", "added_message_count": 3, "missing_media_count": 0},
        ])
        self.assertEqual(plain, "更新：客户A(+3)")

        with_mm = scheduler._format_run_detail([
            {
                "name": "客户A",
                "status": "skipped_up_to_date",
                "missing_media_count": 4,
                "missing_media_dates": ["2026-11-20", "2026-11-21"],
            },
        ])
        self.assertIn("待补附件：客户A(4项:2026-11-20等)", with_mm)

    def test_first_incremental_no_overwrite_writes_full_baseline_and_checks_gaps(self):
        core = load_core()
        # 14 daily messages with 2026-11-10 missing -> should detect gap on first incremental baseline.
        msgs = [
            {
                "local_id": day,
                "sort_seq": day * 100,
                "server_id": 5000 + day,
                "create_time": self._ts(2026, 11, day, 10),
                "message_content": f"day-{day}",
            }
            for day in range(1, 16)
            if day != 10
        ]
        create_message_db(self.msg_db, "wxid_client", msgs)
        db = FakeDB(self.msg_db)

        res1 = core._export_chat_impl(
            out_root=self.out,
            db=db,
            contact=self.contact,
            incremental=True,
            overwrite_existing=False,
        )
        self.assertEqual(Path(res1["output_dir"]), (self.out / "客户A").resolve())
        self.assertEqual(Path(res1["json"]).name, "chat_full_parsed.json")
        self.assertFalse(res1["merged_from_existing"])
        self.assertEqual(res1["suspected_gap_dates"], ["2026-11-10"])
        self.assertEqual(list((self.out / "客户A").glob("delta_*")), [])

        # Subsequent incremental run with overwrite_existing=False writes delta_*.
        msgs.append({
            "local_id": 20,
            "sort_seq": 2000,
            "server_id": 5020,
            "create_time": self._ts(2026, 11, 16, 10),
            "message_content": "day-16-new",
        })
        create_message_db(self.msg_db, "wxid_client", msgs)
        res2 = core._export_chat_impl(
            out_root=self.out,
            db=db,
            contact=self.contact,
            incremental=True,
            overwrite_existing=False,
        )
        self.assertEqual(res2["message_count"], 1)
        self.assertTrue(Path(res2["output_dir"]).name.startswith("delta_"))

    def test_incremental_retranscribe_updates_existing_voice_transcript(self):
        core = load_core()
        msgs = [
            {
                "local_id": 1,
                "local_type": 34,
                "sort_seq": 100,
                "server_id": 6001,
                "create_time": self._ts(2026, 11, 20, 9),
                "message_content": "",
            },
        ]
        create_message_db(self.msg_db, "wxid_client", msgs)
        db = FakeDB(self.msg_db)

        def fake_write_voice(_db, row, _uname, voice_dir, **_kw):
            voice_dir.mkdir(parents=True, exist_ok=True)
            wav = voice_dir / f"{row['sort_seq']}_{row['local_id']}.wav"
            wav.write_bytes(b"RIFF" + b"\x00" * 64)
            return {
                "kind": "voice",
                "path": str(wav),
                "silk_path": None,
                "format": "wav",
                "decoded": True,
                "transcript": "",
                "voice_sha256": "voice_sha_retranscribe",
                "previewable": False,
            }, None, ""

        with (
            patch.object(core, "MediaDownloader", return_value=Mock()),
            patch.object(core, "_find_rust_silk", return_value=Path("rust-silk.exe")),
            patch.object(core, "_write_voice_from_row", side_effect=fake_write_voice),
            patch.object(core, "local_asr_status", return_value=(True, "")),
            patch.object(core, "_create_local_asr_recognizer", return_value=object()),
            patch.object(core, "_load_asr_cache", return_value=(self.root / "asr_cache.json", {})),
            patch.object(core, "_transcribe_wav_local", return_value=("旧词识别", None)),
        ):
            res1 = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_voices=True,
                transcribe_voices=True,
                asr_model="qwen3_asr",
                incremental=True,
            )
        self.assertEqual(res1["message_count"], 1)
        self.assertIn("旧词识别", Path(res1["txt"]).read_text(encoding="utf-8-sig"))

        with (
            patch.object(core, "MediaDownloader", return_value=Mock()),
            patch.object(core, "_find_rust_silk", return_value=Path("rust-silk.exe")),
            patch.object(core, "_write_voice_from_row", side_effect=fake_write_voice),
            patch.object(core, "local_asr_status", return_value=(True, "")),
            patch.object(core, "_create_local_asr_recognizer", return_value=object()),
            patch.object(core, "_load_asr_cache", return_value=(self.root / "asr_cache.json", {})),
            patch.object(core, "_transcribe_wav_local", return_value=("新热词识别", None)),
        ):
            res2 = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_voices=True,
                transcribe_voices=True,
                asr_model="qwen3_asr",
                retranscribe=True,
                incremental=True,
            )
        self.assertFalse(res2["no_new_messages"])
        self.assertEqual(res2["repaired_media_count"], 1)
        data = json.loads(Path(res1["json"]).read_text(encoding="utf-8-sig"))
        self.assertEqual(data["messages"][0]["transcript"], "新热词识别")
        self.assertIn("新热词识别", Path(res1["txt"]).read_text(encoding="utf-8-sig"))

    def test_export_scope_panel_defaults_to_incremental(self):
        import tkinter as tk
        from app_range_ui import ExportScopePanel

        try:
            root = tk.Tk()
            root.withdraw()
        except tk.TclError as exc:
            self.skipTest(f"Tkinter display unavailable: {exc}")
        try:
            panel = ExportScopePanel(root)
            self.assertEqual(panel.mode_var.get(), "incremental")
            self.assertEqual(panel.get_options(), (None, None, True))
            self.assertIsNone(panel.validate())

            panel.set_mode("full")
            self.assertEqual(panel.mode_var.get(), "full")
            self.assertEqual(panel.get_options(), (None, None, False))

            panel.set_mode("incremental")
            self.assertEqual(panel.get_options(), (None, None, True))
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
