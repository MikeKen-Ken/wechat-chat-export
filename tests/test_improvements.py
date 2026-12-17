# -*- coding: utf-8 -*-
import hashlib
import importlib.util
import json
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app_config
import asr_engine
import export_range
import llm_formatter


def load_core(media_downloader_mock=None):
    wechatauto = ModuleType("wechatauto")
    wechatauto.WeChatDB = Mock(side_effect=AssertionError("Real WeChatDB is forbidden"))
    wechatauto.MediaDownloader = media_downloader_mock or Mock(
        side_effect=AssertionError("MediaDownloader is forbidden")
    )

    zstandard = ModuleType("zstandard")
    zstandard.ZstdDecompressor = Mock(side_effect=AssertionError("No compressed fixtures"))

    pillow = ModuleType("PIL")
    pillow.Image = Mock()
    pillow.ImageStat = Mock()

    with patch.dict(sys.modules, {
        "wechatauto": wechatauto,
        "zstandard": zstandard,
        "PIL": pillow,
    }):
        spec = importlib.util.spec_from_file_location(
            "_improvements_exporter_core",
            ROOT / "exporter_core.py",
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class ReadOnlyMediaAndFileReuseTests(unittest.TestCase):
    def setUp(self):
        self.core = load_core()

    def test_video_reexport_over_readonly_file_succeeds(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vid_hex = "0123456789abcdef0123456789abcdef"
            src = root / "src" / f"{vid_hex}.mp4"
            src.parent.mkdir(parents=True)
            src.write_bytes(b"mp4-v1-payload")
            os.chmod(src, stat.S_IREAD)

            out_dir = root / "out" / "videos"
            row = {"local_id": 10, "sort_seq": 100, "create_time": 1700000000, "message_content": vid_hex}
            index = {"by_stem": {vid_hex: [src]}, "count": 1}

            # 1st export copies without leaving destination ReadOnly.
            media1, reason1 = self.core._write_video_from_row(row, index, out_dir)
            self.assertIsNone(reason1)
            out_path = Path(media1["path"])
            self.assertTrue(out_path.is_file())
            self.assertTrue(out_path.stat().st_mode & stat.S_IWRITE)

            # Even if destination was manually marked ReadOnly, 2nd export must succeed.
            os.chmod(out_path, stat.S_IREAD)
            media2, reason2 = self.core._write_video_from_row(row, index, out_dir)
            self.assertIsNone(reason2)
            self.assertEqual(Path(media2["path"]), out_path)
            self.assertEqual(out_path.read_bytes(), b"mp4-v1-payload")

            # Updated source with different size also overwrites cleanly.
            os.chmod(src, stat.S_IWRITE)
            src.write_bytes(b"mp4-v2-different-size-payload")
            os.chmod(src, stat.S_IREAD)
            os.chmod(out_path, stat.S_IREAD)
            media3, reason3 = self.core._write_video_from_row(row, index, out_dir)
            self.assertIsNone(reason3)
            self.assertEqual(out_path.read_bytes(), b"mp4-v2-different-size-payload")
            os.chmod(src, stat.S_IWRITE)

    def test_file_reexport_reuses_identical_file_without_duplicate(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "report.pdf"
            src.write_bytes(b"pdf-content-123")
            out_dir = root / "files"
            row = {"local_id": 5, "sort_seq": 50, "create_time": 1700000000}
            file_index = {"exact": {"report.pdf": [src]}, "loose": {}, "roots": [root]}
            fake_md = Mock()
            fake_md._file_name.return_value = None

            m1, r1 = self.core._copy_file_from_row(fake_md, row, "[文件] report.pdf", file_index, out_dir)
            self.assertIsNone(r1)
            m2, r2 = self.core._copy_file_from_row(fake_md, row, "[文件] report.pdf", file_index, out_dir)
            self.assertIsNone(r2)
            self.assertEqual(m1["path"], m2["path"])
            self.assertEqual(len(list(out_dir.iterdir())), 1)

            # True collision: same path but different size creates size-disambiguated file.
            src.write_bytes(b"pdf-content-updated-longer")
            m3, r3 = self.core._copy_file_from_row(fake_md, row, "[文件] report.pdf", file_index, out_dir)
            self.assertIsNone(r3)
            self.assertNotEqual(m1["path"], m3["path"])
            self.assertEqual(len(list(out_dir.iterdir())), 2)


class VoiceDBSessionTests(unittest.TestCase):
    def setUp(self):
        self.core = load_core()

    def test_voice_db_session_opens_each_media_db_once(self):
        with tempfile.TemporaryDirectory() as td:
            media_db = Path(td) / "media_0.db"
            conn = sqlite3.connect(media_db)
            conn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
            conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (7, 'wxid_friend')")
            conn.execute(
                "CREATE TABLE VoiceInfo (chat_name_id INTEGER, svr_id INTEGER, local_id INTEGER, create_time INTEGER, voice_data BLOB)"
            )
            for i in range(1, 6):
                conn.execute(
                    "INSERT INTO VoiceInfo VALUES (7, ?, ?, ?, ?)",
                    (1000 + i, i, 1700000000 + i, f"silk-{i}".encode("utf-8")),
                )
            conn.commit()
            conn.close()

            open_calls = []

            class FakeVoiceDB:
                _db_files = [("media/media_0.db", str(media_db), None)]

                def _open(self, rel):
                    open_calls.append(rel)
                    return sqlite3.connect(media_db.as_uri() + "?mode=ro", uri=True)

            db = FakeVoiceDB()
            with self.core._VoiceDBSession(db) as vs:
                for i in range(1, 6):
                    data, err = self.core._voice_data_from_row(
                        db, "wxid_friend", {"server_id": 1000 + i, "local_id": i}, voice_session=vs
                    )
                    self.assertIsNone(err)
                    self.assertEqual(data, f"silk-{i}".encode("utf-8"))
            self.assertEqual(len(open_calls), 1)


class AsrEngineAndCacheTests(unittest.TestCase):
    def test_long_audio_splitting_and_stitching(self):
        import numpy as np

        sr = 16000
        # 40s audio: loud speech [0-15s], quiet pause [15-16s], loud speech [16-40s].
        samples = np.ones(40 * sr, dtype=np.float32) * 0.5
        samples[15 * sr:16 * sr] = 0.001
        chunks = asr_engine.LocalASRRecognizer._split_long_audio(samples, sr, max_sec=18.0, min_sec=7.0)
        self.assertGreaterEqual(len(chunks), 3)
        self.assertTrue(all(len(c) <= int(18.0 * sr) for c in chunks))
        # First split should land right inside the 15s-16s quiet pause.
        self.assertGreaterEqual(len(chunks[0]), 15 * sr)
        self.assertLessEqual(len(chunks[0]), 16 * sr)

    def test_cache_key_isolates_models_and_hotwords(self):
        sha = "a" * 64
        k_qwen_plain = asr_engine.make_asr_cache_key(sha, "qwen3_asr", "")
        k_qwen_hw = asr_engine.make_asr_cache_key(sha, "qwen3_asr", "公会战, 合服")
        k_qwen_hw_same = asr_engine.make_asr_cache_key(sha, "qwen3_asr", "公会战，合服")
        k_fr = asr_engine.make_asr_cache_key(sha, "firered_asr2", "公会战")

        self.assertEqual(k_qwen_hw, k_qwen_hw_same)
        self.assertNotEqual(k_qwen_plain, k_qwen_hw)
        self.assertNotEqual(k_qwen_plain, k_fr)

        cache = {sha: "旧版错字缓存", k_qwen_hw: "公会战合服"}
        # Model upgrade must NOT reuse bare legacy sensevoice key.
        self.assertIsNone(asr_engine.lookup_asr_cache(cache, sha, "qwen3_asr", ""))
        self.assertIsNone(asr_engine.lookup_asr_cache(cache, sha, "firered_asr2", ""))
        # SenseVoice without hotwords keeps backward compatibility.
        self.assertEqual(asr_engine.lookup_asr_cache(cache, sha, "sensevoice", ""), "旧版错字缓存")
        # Exact hotword match hits.
        self.assertEqual(asr_engine.lookup_asr_cache(cache, sha, "qwen3_asr", "公会战,合服"), "公会战合服")

    def test_cancel_during_export_raises_and_saves_partial_asr_cache(self):
        core = load_core()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            msg_db = root / "message_0.db"
            conn = sqlite3.connect(msg_db)
            conn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
            conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'wxid_self')")
            conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (2, 'wxid_client')")
            import hashlib
            md5hex = hashlib.md5(b"wxid_client").hexdigest()
            conn.execute(
                f'CREATE TABLE "Msg_{md5hex}" ('
                "local_id INTEGER, local_type INTEGER, server_id INTEGER, "
                "real_sender_id INTEGER, create_time INTEGER, message_content TEXT, "
                "source TEXT, compress_content BLOB, packed_info_data BLOB, sort_seq INTEGER)"
            )
            for i in range(1, 4):
                conn.execute(
                    f'INSERT INTO "Msg_{md5hex}" VALUES (?, 34, ?, 2, ?, "", NULL, NULL, NULL, ?)',
                    (i, 100 + i, 1700000000 + i, i * 10),
                )
            conn.commit()
            conn.close()

            class FakeDB:
                _db_files = []
                def _message_dbs(self):
                    return ["message/message_0.db"]
                def _open(self, rel):
                    return sqlite3.connect(msg_db.as_uri() + "?mode=ro", uri=True)
                def _nickname_index(self):
                    return {"wxid_self": "我", "wxid_client": "客户A"}
                def get_self_info(self):
                    return {"username": "wxid_self"}

            cache_path = root / "asr_cache.json"
            cancel_ev = threading.Event()
            calls = []

            def fake_transcribe(_rec, wav_p):
                calls.append(wav_p.name)
                if len(calls) == 1:
                    cancel_ev.set()
                return f"识别-{len(calls)}", None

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
                    "voice_sha256": f"hash_{row['local_id']}",
                    "previewable": False,
                }, None, ""

            with (
                patch.object(core, "MediaDownloader", return_value=Mock()),
                patch.object(core, "_find_rust_silk", return_value=Path("rust-silk.exe")),
                patch.object(core, "_write_voice_from_row", side_effect=fake_write_voice),
                patch.object(core, "local_asr_status", return_value=(True, "")),
                patch.object(core, "_create_local_asr_recognizer", return_value=object()),
                patch.object(core, "_load_asr_cache", return_value=(cache_path, {})),
                patch.object(core, "_transcribe_wav_local", side_effect=fake_transcribe),
            ):
                with self.assertRaises(core.ExportCancelledError):
                    core._export_chat_impl(
                        out_root=root / "exports",
                        db=FakeDB(),
                        contact={"username": "wxid_client", "name": "客户A"},
                        export_voices=True,
                        transcribe_voices=True,
                        asr_model="qwen3_asr",
                        cancel_event=cancel_ev,
                    )
            self.assertEqual(len(calls), 1)
            self.assertTrue(cache_path.is_file())
            saved = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertEqual(saved.get("qwen3_asr:hash_1"), "识别-1")


class LlmFormatterAndConfigTests(unittest.TestCase):
    def test_compact_txt_inlines_voice_and_merges_short_bursts(self):
        msgs = [
            {"time": "2026-12-01 10:00:00", "sender": "我", "type": "文本", "type_code": 1, "content": "第一句"},
            {"time": "2026-12-01 10:00:30", "sender": "我", "type": "文本", "type_code": 1, "content": "第二句"},
            {"time": "2026-12-01 10:05:00", "sender": "我", "type": "文本", "type_code": 1, "content": "隔了五分钟"},
            {
                "time": "2026-12-01 10:06:00",
                "sender": "布老师",
                "type": "语音",
                "type_code": 34,
                "content": "[语音]",
                "transcript": "公会战需要五个五级帮派",
                "media": {"kind": "voice", "available": True, "path": "media/voices/1.wav"},
            },
        ]
        txt = llm_formatter.render_llm_compact_text(msgs, is_group=False, target_name="布老师")
        self.assertIn("10:00:00 | 我：第一句\n第二句", txt)
        self.assertIn("10:05:00 | 我：隔了五分钟", txt)
        self.assertIn("10:06:00 | 布老师：[语音] 公会战需要五个五级帮派", txt)
        self.assertNotIn("media/voices/1.wav", txt)

    def test_split_chunks_and_merge_full_plus_delta(self):
        with tempfile.TemporaryDirectory() as td:
            chat_dir = Path(td) / "布老师"
            delta_dir = chat_dir / "delta_20261202_100000"
            (chat_dir / "media" / "voices").mkdir(parents=True)
            (delta_dir / "media" / "voices").mkdir(parents=True)

            (chat_dir / "chat_full_parsed.json").write_text(
                json.dumps({
                    "chat_type": "private",
                    "chat_name": "布老师",
                    "messages": [
                        {"local_id": 1, "sort_seq": 100, "server_id": 1, "source_db": "m0", "time": "2026-12-01 09:00:00", "sender": "我", "type": "文本", "type_code": 1, "content": "早上好" * 300},
                        {"local_id": 2, "sort_seq": 200, "server_id": 2, "source_db": "m0", "time": "2026-12-01 10:00:00", "sender": "布老师", "type": "文本", "type_code": 1, "content": "好的" * 300},
                    ],
                }),
                encoding="utf-8-sig",
            )
            (delta_dir / "chat_delta_parsed.json").write_text(
                json.dumps({
                    "chat_type": "private",
                    "chat_name": "布老师",
                    "messages": [
                        # Duplicate sort_seq=200 should deduplicate cleanly
                        {"local_id": 2, "sort_seq": 200, "server_id": 2, "source_db": "m0", "time": "2026-12-01 10:00:00", "sender": "布老师", "type": "文本", "type_code": 1, "content": "好的" * 300},
                        {"local_id": 3, "sort_seq": 300, "server_id": 3, "source_db": "m0", "time": "2026-12-02 11:00:00", "sender": "我", "type": "语音", "type_code": 34, "content": "[语音]", "transcript": "收到" * 300, "media": {"kind": "voice", "available": True, "path": "media/voices/3.wav"}},
                    ],
                }),
                encoding="utf-8-sig",
            )

            res = llm_formatter.merge_chat_exports(chat_dir, llm_compact=True, split_chars=1200)
            self.assertEqual(res["message_count"], 3)
            self.assertTrue(Path(res["compact_txt"]).is_file())
            self.assertGreaterEqual(len(res["chunk_files"]), 2)
            parts_dir = chat_dir / "ai_parts"
            self.assertTrue((parts_dir / "00_索引_发给AI先看这个.md").is_file())
            self.assertTrue(any("2026-12-01" in Path(p).name for p in res["chunk_files"]))

            # Also verify calendar-month splitting (-1) across two months.
            compact_txt = Path(res["compact_txt"])
            compact_txt.write_text(
                "Header\n" + "=" * 70 + "\n\n"
                "========== 2026-10-20 ==========\n\n10:00:00 | 我：十月内容\n\n"
                "========== 2026-11-05 ==========\n\n10:00:00 | 我：十一月内容\n",
                encoding="utf-8-sig",
            )
            month_parts = llm_formatter.split_text_by_date_chunks(compact_txt, -1)
            self.assertEqual(len(month_parts), 2)
            self.assertEqual(month_parts[0].name, "01_2026-10.txt")
            self.assertEqual(month_parts[1].name, "02_2026-11.txt")

            merged_json = json.loads(Path(res["json"]).read_text(encoding="utf-8-sig"))
            self.assertEqual(
                merged_json["messages"][-1]["media"]["path"],
                "delta_20261202_100000/media/voices/3.wav",
            )

    def test_app_config_roundtrip_and_recent_chats(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "settings.json"
            defaults = app_config.load_settings(cfg_path)
            self.assertEqual(defaults["asr_model"], "")
            self.assertEqual(defaults["split_chars"], 50000)
            self.assertEqual(defaults["recent_chats"], [])
            for flag in ("images", "files", "voices", "videos", "transcribe", "llm_compact", "overwrite_existing"):
                self.assertTrue(defaults[flag], f"{flag} should default to True")

            recents = app_config.record_recent_chat([], "张三", "wxid_1", False, limit=3)
            recents = app_config.record_recent_chat(recents, "项目群", "123@chatroom", True, limit=3)
            recents = app_config.record_recent_chat(recents, "张三改名", "wxid_1", False, limit=3)
            self.assertEqual(len(recents), 2)
            self.assertEqual(recents[0]["name"], "张三改名")

            app_config.save_settings({
                "asr_model": "qwen3_asr",
                "split_chars": -1,
                "llm_compact": True,
                "recent_chats": recents,
            }, cfg_path)
            loaded = app_config.load_settings(cfg_path)
            self.assertEqual(loaded["asr_model"], "qwen3_asr")
            self.assertEqual(loaded["split_chars"], -1)
            self.assertEqual(len(loaded["recent_chats"]), 2)
            cfg_path.write_text("{corrupt json", encoding="utf-8")
            self.assertEqual(app_config.load_settings(cfg_path)["split_chars"], 50000)

    def test_list_export_history_and_incremental_window_estimate(self):
        from datetime import date
        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            chat_dir = out_root / "布老师"
            (chat_dir / "ai_parts").mkdir(parents=True)
            (chat_dir / "chat_full_for_llm.txt").write_text("txt", encoding="utf-8-sig")
            (chat_dir / "chat_full_for_llm_compact.txt").write_text("compact", encoding="utf-8-sig")
            (chat_dir / "ai_parts" / "00_索引_发给AI先看这个.md").write_text("idx", encoding="utf-8")
            (chat_dir / "chat_full_parsed.json").write_text(
                json.dumps({
                    "chat_type": "private",
                    "chat_name": "布老师",
                    "message_count": 5457,
                    "messages": [],
                }, ensure_ascii=False),
                encoding="utf-8-sig",
            )
            (out_root / ".export_state.json").write_text(
                json.dumps({
                    "version": 1,
                    "chats": {
                        "kaixuanduoduo": {
                            "chat_name": "布老师",
                            "last_sort_seq": 100,
                            "last_time_text": "2026-12-02 23:37:46",
                            "updated_at": "2026-12-03 18:09:52",
                        }
                    },
                }, ensure_ascii=False),
                encoding="utf-8",
            )

            records = export_range.list_export_history(out_root)
            self.assertEqual(len(records), 1)
            rec = records[0]
            self.assertEqual(rec["chat_name"], "布老师")
            self.assertEqual(rec["message_count"], 5457)
            self.assertIsNotNone(rec["compact_txt_path"])
            self.assertIsNotNone(rec["ai_index_path"])

            est = export_range.estimate_incremental_window(rec, today=date(2026, 12, 4))
            self.assertTrue(est["has_history"])
            self.assertIn("5,457 条", est["summary_text"])
            self.assertIn("2026-12-02", est["range_short"])
            self.assertIn("2026-12-04", est["range_short"])

            empty_est = export_range.estimate_incremental_window(None, today=date(2026, 12, 4))
            self.assertFalse(empty_est["has_history"])


class OverwriteExportTests(unittest.TestCase):
    def _create_msg_db(self, db_path: Path, messages: list[dict]):
        import hashlib
        if db_path.exists():
            db_path.unlink()
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
        conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'wxid_self')")
        conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (2, 'wxid_client')")
        md5hex = hashlib.md5(b"wxid_client").hexdigest()
        conn.execute(
            f'CREATE TABLE "Msg_{md5hex}" ('
            "local_id INTEGER, local_type INTEGER, server_id INTEGER, "
            "real_sender_id INTEGER, create_time INTEGER, message_content TEXT, "
            "source TEXT, compress_content BLOB, packed_info_data BLOB, sort_seq INTEGER)"
        )
        for m in messages:
            conn.execute(
                f'INSERT INTO "Msg_{md5hex}" VALUES (?, ?, ?, 2, ?, ?, NULL, NULL, NULL, ?)',
                (m["local_id"], m.get("local_type", 1), 1000 + m["local_id"], m["create_time"], m["content"], m["sort_seq"]),
            )
        conn.commit()
        conn.close()

    def _fake_db(self, db_path: Path):
        class FakeDB:
            _db_files = []
            def _message_dbs(self):
                return ["message/message_0.db"]
            def _open(self, rel):
                return sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
            def _nickname_index(self):
                return {"wxid_self": "我", "wxid_client": "客户A"}
            def get_self_info(self):
                return {"username": "wxid_self"}
        return FakeDB()

    def test_full_export_overwrite_cleans_stale_artifacts_after_success(self):
        core = load_core()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_root = root / "exports"
            chat_dir = out_root / "客户A"
            (chat_dir / "delta_20261201_120000").mkdir(parents=True)
            stale_ro = chat_dir / "delta_20261201_120000" / "chat_delta_for_llm.txt"
            stale_ro.write_text("old delta", encoding="utf-8")
            os.chmod(stale_ro, stat.S_IREAD)
            (chat_dir / "range_2026-11-01_to_2026-11-02").mkdir(parents=True)
            (chat_dir / "ai_parts").mkdir(parents=True)
            (chat_dir / "ai_parts" / "01_old.txt").write_text("stale part", encoding="utf-8")
            (chat_dir / "chat_merged_for_llm.txt").write_text("stale merged", encoding="utf-8")
            (chat_dir / "chat_full_for_llm_compact.txt").write_text("stale compact", encoding="utf-8")
            (chat_dir / "media" / "videos").mkdir(parents=True)
            orphan_vid = chat_dir / "media" / "videos" / "999_999.mp4"
            orphan_vid.write_bytes(b"orphan")
            os.chmod(orphan_vid, stat.S_IREAD)

            msg_db = root / "message_0.db"
            self._create_msg_db(msg_db, [{"local_id": 1, "sort_seq": 100, "create_time": 1700000000, "content": "fresh"}])
            db = self._fake_db(msg_db)

            # 1) If export fails midway, stale files must remain intact.
            with patch.object(core, "_write_txt", side_effect=RuntimeError("disk full")):
                with self.assertRaises(RuntimeError):
                    core._export_chat_impl(
                        out_root=out_root,
                        db=db,
                        contact={"username": "wxid_client", "name": "客户A"},
                        overwrite_existing=True,
                    )
            self.assertTrue(stale_ro.exists())
            self.assertTrue(orphan_vid.exists())

            # 2) Successful full export with overwrite_existing=True cleans stale artifacts.
            with patch.object(core, "MediaDownloader", return_value=Mock()):
                res = core._export_chat_impl(
                    out_root=out_root,
                    db=db,
                    contact={"username": "wxid_client", "name": "客户A"},
                    export_videos=True,
                    llm_compact=False,
                    split_chars=0,
                    overwrite_existing=True,
                )
            self.assertEqual(res["message_count"], 1)
            self.assertFalse((chat_dir / "delta_20261201_120000").exists())
            self.assertFalse((chat_dir / "range_2026-11-01_to_2026-11-02").exists())
            self.assertFalse((chat_dir / "ai_parts").exists())
            self.assertFalse((chat_dir / "chat_merged_for_llm.txt").exists())
            self.assertFalse((chat_dir / "chat_full_for_llm_compact.txt").exists())
            self.assertFalse(orphan_vid.exists())
            self.assertIn("fresh", Path(res["txt"]).read_text(encoding="utf-8-sig"))

    def test_no_overwrite_preserves_previous_full_and_creates_separate_delta(self):
        core = load_core()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_root = root / "exports"
            msg_db = root / "message_0.db"
            self._create_msg_db(msg_db, [{"local_id": 1, "sort_seq": 100, "create_time": 1700000000, "content": "first-msg"}])
            db = self._fake_db(msg_db)

            res1 = core._export_chat_impl(
                out_root=out_root,
                db=db,
                contact={"username": "wxid_client", "name": "客户A"},
                overwrite_existing=False,
            )
            self.assertEqual(Path(res1["output_dir"]), (out_root / "客户A").resolve())

            # Add 2nd message and run incremental with overwrite_existing=False -> delta_* folder.
            self._create_msg_db(
                msg_db,
                [
                    {"local_id": 1, "sort_seq": 100, "create_time": 1700000000, "content": "first-msg"},
                    {"local_id": 2, "sort_seq": 200, "create_time": 1700000100, "content": "second-delta"},
                ],
            )
            res_delta = core._export_chat_impl(
                out_root=out_root,
                db=db,
                contact={"username": "wxid_client", "name": "客户A"},
                incremental=True,
                overwrite_existing=False,
            )
            self.assertTrue(Path(res_delta["output_dir"]).name.startswith("delta_"))
            self.assertNotIn("second-delta", Path(res1["txt"]).read_text(encoding="utf-8-sig"))

            # Run full again with overwrite_existing=False -> creates full_* subfolder without overwriting res1.
            res2 = core._export_chat_impl(
                out_root=out_root,
                db=db,
                contact={"username": "wxid_client", "name": "客户A"},
                overwrite_existing=False,
            )
            self.assertTrue(Path(res2["output_dir"]).name.startswith("full_"))
            self.assertTrue(Path(res1["txt"]).is_file())


class ExternalGPUASRTests(unittest.TestCase):
    def test_gpu_model_cache_key_is_isolated_from_06b_cpu(self):
        sha = "b" * 64
        k_gpu = asr_engine.make_asr_cache_key(sha, "qwen3_asr_1_7b_gpu", "公会战")
        k_cpu = asr_engine.make_asr_cache_key(sha, "qwen3_asr", "公会战")
        self.assertNotEqual(k_gpu, k_cpu)
        self.assertTrue(k_gpu.startswith("qwen3_asr_1_7b_gpu:hw="))

    def test_external_gpu_recognizer_ndjson_batch_and_close(self):
        import io
        ready_line = json.dumps({
            "event": "ready",
            "device": "cuda:0",
            "gpu_name": "RTX 5060 Ti",
            "vram_total_mb": 8151,
            "vram_free_mb": 5800,
        }) + "\n"
        resp_line = json.dumps({
            "id": 1,
            "results": [
                {"text": "第一条", "error": None},
                {"text": "", "error": "empty"},
            ],
        }) + "\n"

        written_chunks = []
        fake_stdin = io.StringIO()
        orig_write = fake_stdin.write
        fake_stdin.write = lambda s: (written_chunks.append(s), orig_write(s))[1]
        fake_stdout = io.StringIO(ready_line + resp_line)
        fake_proc = Mock()
        fake_proc.stdin = fake_stdin
        fake_proc.stdout = fake_stdout
        fake_proc.stderr = io.StringIO("")
        fake_proc.poll.return_value = None

        with patch.object(asr_engine.subprocess, "Popen", return_value=fake_proc):
            rec = asr_engine.ExternalGPUASRRecognizer(
                "qwen3_asr_1_7b_gpu",
                Path("gpu_python.exe"),
                Path("gpu_asr_worker.py"),
                Path("Qwen3-ASR-1.7B"),
                hotwords="公会战",
            )
            self.assertEqual(rec.gpu_name, "RTX 5060 Ti")
            out = rec.transcribe_batch([Path("a.wav"), Path("b.wav")])
            self.assertEqual(out, [("第一条", None), ("", "empty")])
            rec.close()
            self.assertIn('"cmd":"quit"', "".join(written_chunks))

    def test_exporter_core_uses_batch_gpu_and_closes_recognizer(self):
        core = load_core()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            msg_db = root / "message_0.db"
            conn = sqlite3.connect(msg_db)
            conn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
            conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'wxid_self')")
            conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (2, 'wxid_client')")
            import hashlib
            md5hex = hashlib.md5(b"wxid_client").hexdigest()
            conn.execute(
                f'CREATE TABLE "Msg_{md5hex}" ('
                "local_id INTEGER, local_type INTEGER, server_id INTEGER, "
                "real_sender_id INTEGER, create_time INTEGER, message_content TEXT, "
                "source TEXT, compress_content BLOB, packed_info_data BLOB, sort_seq INTEGER)"
            )
            for i in range(1, 4):
                conn.execute(
                    f'INSERT INTO "Msg_{md5hex}" VALUES (?, 34, ?, 2, ?, "", NULL, NULL, NULL, ?)',
                    (i, 100 + i, 1700000000 + i, i * 10),
                )
            conn.commit()
            conn.close()

            class FakeDB:
                _db_files = []
                def _message_dbs(self):
                    return ["message/message_0.db"]
                def _open(self, rel):
                    return sqlite3.connect(msg_db.as_uri() + "?mode=ro", uri=True)
                def _nickname_index(self):
                    return {"wxid_self": "我", "wxid_client": "客户A"}
                def get_self_info(self):
                    return {"username": "wxid_self"}

            batch_calls = []

            class FakeGPU:
                gpu_name = "RTX 5060 Ti"
                vram_free_mb = 5000
                closed = False

                def transcribe_batch(self, wavs):
                    batch_calls.append([w.name for w in wavs])
                    return [(f"识别-{w.stem}", None) for w in wavs]

                def transcribe_wav(self, wav):
                    return self.transcribe_batch([wav])[0]

                def close(self):
                    self.closed = True

            fake_gpu = FakeGPU()

            def fake_write_voice(_db, row, _uname, voice_dir, **_kw):
                voice_dir.mkdir(parents=True, exist_ok=True)
                wav = voice_dir / f"{row['sort_seq']}_{row['local_id']}.wav"
                # Varying sizes to exercise length sorting
                wav.write_bytes(b"RIFF" + b"\x00" * (100 * (4 - row["local_id"])))
                return {
                    "kind": "voice",
                    "path": str(wav),
                    "silk_path": None,
                    "format": "wav",
                    "decoded": True,
                    "transcript": "",
                    "voice_sha256": f"gpub_{row['local_id']}",
                    "previewable": False,
                }, None, ""

            with (
                patch.object(core, "MediaDownloader", return_value=Mock()),
                patch.object(core, "_find_rust_silk", return_value=Path("rust-silk.exe")),
                patch.object(core, "_write_voice_from_row", side_effect=fake_write_voice),
                patch.object(core, "local_asr_status", return_value=(True, "")),
                patch.object(core, "_create_local_asr_recognizer", return_value=fake_gpu),
                patch.object(core, "_load_asr_cache", return_value=(root / "cache.json", {})),
            ):
                res = core._export_chat_impl(
                    out_root=root / "exports",
                    db=FakeDB(),
                    contact={"username": "wxid_client", "name": "客户A"},
                    export_voices=True,
                    transcribe_voices=True,
                    asr_model="qwen3_asr_1_7b_gpu",
                )

            self.assertEqual(res["media_stats"]["voice_transcripts"], 3)
            # 3 short wavs sorted by duration/size pack into one dynamic batch (cap=8).
            self.assertEqual(batch_calls, [["30_3.wav", "20_2.wav", "10_1.wav"]])
            self.assertTrue(fake_gpu.closed)

    def test_external_gpu_asr_drains_large_stderr_without_deadlock(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            worker_py = root / "noisy_worker.py"
            model_dir = root / "fake_model"
            model_dir.mkdir(parents=True, exist_ok=True)
            worker_py.write_text(
                "import json, sys\n"
                "sys.stderr.write('BOOT_' + 'A' * 70000 + '\\n')\n"
                "sys.stderr.flush()\n"
                "sys.stdout.write(json.dumps({'event': 'ready', 'device': 'cuda:0', 'gpu_name': 'FakeGPU', 'vram_total_mb': 8192, 'vram_free_mb': 6000}) + '\\n')\n"
                "sys.stdout.flush()\n"
                "for line in sys.stdin:\n"
                "    req = json.loads(line)\n"
                "    if req.get('cmd') == 'quit':\n"
                "        break\n"
                "    sys.stderr.write('BATCH_' + 'B' * 70000 + '\\nEND_TAIL_MARKER\\n')\n"
                "    sys.stderr.flush()\n"
                "    res = [{'text': f'ok:{i}', 'error': None} for i, _ in enumerate(req.get('wavs', []))]\n"
                "    sys.stdout.write(json.dumps({'id': req.get('id'), 'results': res}) + '\\n')\n"
                "    sys.stdout.flush()\n",
                encoding="utf-8",
            )

            rec_holder = []
            err_holder = []

            def _run():
                try:
                    rec = asr_engine.ExternalGPUASRRecognizer(
                        "qwen3_asr_1_7b_gpu",
                        Path(sys.executable),
                        worker_py,
                        model_dir,
                    )
                    rec_holder.append(rec)
                    res = rec.transcribe_batch([root / "a.wav", root / "b.wav"])
                    rec_holder.append(res)
                    rec.close()
                except Exception as exc:
                    err_holder.append(exc)

            t = threading.Thread(target=_run, daemon=True)
            t.start()
            t.join(timeout=10.0)
            self.assertFalse(t.is_alive(), "ExternalGPUASRRecognizer deadlocked on >64KB stderr")
            self.assertEqual(err_holder, [])
            self.assertEqual(rec_holder[1], [("ok:0", None), ("ok:1", None)])
            self.assertIn("END_TAIL_MARKER", rec_holder[0].stderr_tail(400))

    def test_clean_gpu_worker_env_strips_meipass_and_python_vars(self):
        fake_env = {
            "Path": r"C:\Users\demo\AppData\Local\Temp\_MEI00001c802;C:\Windows\System32;D:\cuda\bin",
            "PYTHONPATH": r"C:\Temp\_MEI00001c802",
            "PYTHONHOME": r"C:\Temp\_MEI00001c802",
            "_MEIPASS2": r"C:\Temp\_MEI00001c802",
            "TCL_LIBRARY": r"C:\Temp\_MEI00001c802\tcl",
            "TK_LIBRARY": r"C:\Temp\_MEI00001c802\tk",
            "LD_LIBRARY_PATH": r"/tmp/_MEI123",
            "WECHATAUTO_KEYS_DIR": r"C:\Temp\keys",
            "SYSTEMROOT": r"C:\Windows",
        }
        with patch.object(sys, "_MEIPASS", r"C:\Users\demo\AppData\Local\Temp\_MEI00001c802", create=True):
            cleaned = asr_engine._clean_gpu_worker_env(fake_env)
        for bad_key in ("PYTHONPATH", "PYTHONHOME", "_MEIPASS2", "TCL_LIBRARY", "TK_LIBRARY", "LD_LIBRARY_PATH", "WECHATAUTO_KEYS_DIR"):
            self.assertNotIn(bad_key, cleaned)
        self.assertNotIn("_MEI00001c802", cleaned["Path"])
        self.assertIn(r"C:\Windows\System32", cleaned["Path"])
        self.assertEqual(cleaned["PYTHONSAFEPATH"], "1")
        self.assertEqual(cleaned["PYTHONUTF8"], "1")

    def test_external_gpu_recognizer_uses_safe_path_flag_and_reports_hex_exit_code(self):
        import io
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mei_dir = root / "_MEI00009999"
            mei_dir.mkdir(parents=True)
            worker_in_mei = mei_dir / "gpu_asr_worker.py"
            worker_in_mei.write_text("# dummy worker\n", encoding="utf-8")
            staged_target = root / "appdata" / "runtime" / "gpu_asr_worker.py"

            fake_proc = Mock()
            fake_proc.stdin = io.StringIO()
            fake_proc.stdout = io.StringIO("")
            fake_proc.stderr = io.StringIO("")
            fake_proc.poll.return_value = -1073741819  # 0xC0000005

            with (
                patch.object(asr_engine, "persistent_app_data_dir", return_value=root / "appdata"),
                patch.object(asr_engine.subprocess, "Popen", return_value=fake_proc) as popen_mock,
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    asr_engine.ExternalGPUASRRecognizer(
                        "qwen3_asr_1_7b_gpu",
                        Path("gpu_python.exe"),
                        worker_in_mei,
                        root / "models" / "Qwen3-ASR-1.7B",
                    )

            cmd = popen_mock.call_args.args[0]
            self.assertIn("-P", cmd)
            self.assertEqual(Path(cmd[cmd.index("-u") + 1]), staged_target)
            self.assertTrue(staged_target.is_file())
            msg = str(ctx.exception)
            if os.name == "nt":
                self.assertIn("0xC0000005", msg)

    def test_lazy_asr_skips_recognizer_creation_when_all_voices_hit_cache(self):
        core = load_core()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            msg_db = root / "message_0.db"
            conn = sqlite3.connect(msg_db)
            conn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
            conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'wxid_self')")
            conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (2, 'wxid_client')")
            import hashlib
            md5hex = hashlib.md5(b"wxid_client").hexdigest()
            conn.execute(
                f'CREATE TABLE "Msg_{md5hex}" ('
                "local_id INTEGER, local_type INTEGER, server_id INTEGER, "
                "real_sender_id INTEGER, create_time INTEGER, message_content TEXT, "
                "source TEXT, compress_content BLOB, packed_info_data BLOB, sort_seq INTEGER)"
            )
            conn.execute(
                f'INSERT INTO "Msg_{md5hex}" VALUES (1, 34, 101, 2, 1700000001, "", NULL, NULL, NULL, 10)'
            )
            conn.commit()
            conn.close()

            class FakeDB:
                _db_files = []
                def _message_dbs(self):
                    return ["message/message_0.db"]
                def _open(self, rel):
                    return sqlite3.connect(msg_db.as_uri() + "?mode=ro", uri=True)
                def _nickname_index(self):
                    return {"wxid_self": "我", "wxid_client": "客户A"}
                def get_self_info(self):
                    return {"username": "wxid_self"}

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
                    "voice_sha256": "cached_sha_1",
                    "previewable": False,
                }, None, ""

            cache_key = asr_engine.make_asr_cache_key("cached_sha_1", "qwen3_asr_1_7b_gpu", "")
            with (
                patch.object(core, "MediaDownloader", return_value=Mock()),
                patch.object(core, "_find_rust_silk", return_value=Path("rust-silk.exe")),
                patch.object(core, "_write_voice_from_row", side_effect=fake_write_voice),
                patch.object(core, "local_asr_status", return_value=(True, "")),
                patch.object(core, "_load_asr_cache", return_value=(root / "asr_cache.json", {cache_key: "缓存识别结果"})),
                patch.object(core, "_create_local_asr_recognizer", side_effect=AssertionError("ASR engine should stay lazy when all voices hit cache")),
            ):
                res = core._export_chat_impl(
                    out_root=root / "exports",
                    db=FakeDB(),
                    contact={"username": "wxid_client", "name": "客户A"},
                    export_voices=True,
                    transcribe_voices=True,
                    asr_model="qwen3_asr_1_7b_gpu",
                )

            self.assertEqual(res["media_stats"]["voice_transcripts"], 1)
            self.assertEqual(res["media_stats"]["voice_transcripts_cached"], 1)

    def test_build_gpu_asr_batches_duration_caps_and_padding_splits(self):
        core = load_core()

        def _fake_items(durations):
            items = []
            for idx, d in enumerate(durations):
                items.append((idx + 1, {}, {"path": f"v_{idx}_{d:.1f}.wav", "_dur": d}, f"sha_{idx}"))
            return items

        dur_map = {}

        def _fake_dur(p: Path) -> float:
            return dur_map[p.name]

        with patch.object(core, "_estimate_wav_duration_sec", side_effect=_fake_dur):
            # 10 short clips (3.0s each) -> [8, 2]
            short_items = _fake_items([3.0] * 10)
            dur_map = {Path(it[2]["path"]).name: it[2]["_dur"] for it in short_items}
            self.assertEqual([len(b) for b in core._build_gpu_asr_batches(short_items)], [8, 2])

            # 6 medium clips (15.0s each) -> [4, 2]
            med_items = _fake_items([15.0] * 6)
            dur_map = {Path(it[2]["path"]).name: it[2]["_dur"] for it in med_items}
            self.assertEqual([len(b) for b in core._build_gpu_asr_batches(med_items)], [4, 2])

            # 3 long clips (35.0s each) -> [2, 1]
            long_items = _fake_items([35.0] * 3)
            dur_map = {Path(it[2]["path"]).name: it[2]["_dur"] for it in long_items}
            self.assertEqual([len(b) for b in core._build_gpu_asr_batches(long_items)], [2, 1])

            # Padding waste split: 2.0s, 2.5s pack together, then 8.0s > max(3.6, 6.0) starts new batch
            jump_items = _fake_items([8.0, 2.5, 2.0])
            dur_map = {Path(it[2]["path"]).name: it[2]["_dur"] for it in jump_items}
            batches = core._build_gpu_asr_batches(jump_items)
            self.assertEqual([len(b) for b in batches], [2, 1])
            self.assertEqual([Path(it[2]["path"]).name for it in batches[1]], ["v_0_8.0.wav"])

    def test_gpu_worker_recursive_oom_halving(self):
        orig_stdout = sys.stdout
        try:
            spec = importlib.util.spec_from_file_location("_test_gpu_worker", ROOT / "gpu_asr_worker.py")
            worker = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(worker)
        finally:
            sys.stdout = orig_stdout

        call_sizes = []

        class FakeModel:
            def transcribe(self, audio, language=None, context=""):
                n = len(audio)
                call_sizes.append(n)
                if n > 2:
                    raise RuntimeError("CUDA out of memory")
                return [SimpleNamespace(text=f"txt:{w}") for w in audio]

        fake_torch = SimpleNamespace(
            cuda=SimpleNamespace(is_available=lambda: True, empty_cache=lambda: None),
        )
        wavs = [f"clip_{i}.wav" for i in range(8)]
        with patch.object(worker, "_load_wav_16k", side_effect=lambda w: w):
            results = worker._transcribe_batch(FakeModel(), fake_torch, wavs, "")

        # 8 fails -> splits 4 + 4; each 4 fails -> splits 2 + 2; so sizes [8, 4, 2, 2, 4, 2, 2]
        self.assertEqual(call_sizes, [8, 4, 2, 2, 4, 2, 2])
        self.assertEqual(results, [{"text": f"txt:clip_{i}.wav", "error": None} for i in range(8)])

    def test_external_gpu_asr_timeout_on_stalled_stdout(self):
        import time

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            worker_py = root / "stall_worker.py"
            model_dir = root / "fake_model"
            model_dir.mkdir(parents=True, exist_ok=True)
            worker_py.write_text(
                "import json, sys, time\n"
                "sys.stdout.write(json.dumps({'event': 'ready', 'device': 'cuda:0', 'gpu_name': 'FakeGPU', 'vram_total_mb': 8192, 'vram_free_mb': 6000}) + '\\n')\n"
                "sys.stdout.flush()\n"
                "for line in sys.stdin:\n"
                "    time.sleep(10)\n",
                encoding="utf-8",
            )
            rec = asr_engine.ExternalGPUASRRecognizer(
                "qwen3_asr_1_7b_gpu",
                Path(sys.executable),
                worker_py,
                model_dir,
            )
            t0 = time.monotonic()
            res = rec.transcribe_batch([root / "a.wav", root / "b.wav"], timeout=0.6)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 4.0)
            self.assertEqual(len(res), 2)
            for txt, err in res:
                self.assertEqual(txt, "")
                self.assertIn("超时", err or "")
            self.assertTrue(rec._closed)
            self.assertEqual(asr_engine.close_all_active_gpu_recognizers(), 0)

    def test_external_gpu_asr_instant_cancel_mid_batch(self):
        import time

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            worker_py = root / "slow_worker.py"
            model_dir = root / "fake_model"
            model_dir.mkdir(parents=True, exist_ok=True)
            worker_py.write_text(
                "import json, sys, time\n"
                "sys.stdout.write(json.dumps({'event': 'ready', 'device': 'cuda:0', 'gpu_name': 'FakeGPU', 'vram_total_mb': 8192, 'vram_free_mb': 6000}) + '\\n')\n"
                "sys.stdout.flush()\n"
                "for line in sys.stdin:\n"
                "    req = json.loads(line)\n"
                "    if req.get('cmd') == 'quit':\n"
                "        break\n"
                "    time.sleep(10)\n",
                encoding="utf-8",
            )
            rec = asr_engine.ExternalGPUASRRecognizer(
                "qwen3_asr_1_7b_gpu",
                Path(sys.executable),
                worker_py,
                model_dir,
            )
            cancel_ev = threading.Event()
            timer = threading.Timer(0.2, cancel_ev.set)
            timer.start()
            t0 = time.monotonic()
            try:
                res = rec.transcribe_batch([root / "a.wav"], cancel_event=cancel_ev, timeout=15.0)
            finally:
                timer.cancel()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.5)
            self.assertEqual(res[0][0], "")
            self.assertIn("取消", res[0][1] or "")
            self.assertTrue(rec._closed)
            self.assertEqual(asr_engine.close_all_active_gpu_recognizers(), 0)

    def test_close_all_active_gpu_recognizers_cleans_registry(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            worker_py = root / "idle_worker.py"
            model_dir = root / "fake_model"
            model_dir.mkdir(parents=True, exist_ok=True)
            worker_py.write_text(
                "import json, sys\n"
                "sys.stdout.write(json.dumps({'event': 'ready', 'device': 'cuda:0', 'gpu_name': 'FakeGPU', 'vram_total_mb': 8192, 'vram_free_mb': 6000}) + '\\n')\n"
                "sys.stdout.flush()\n"
                "for line in sys.stdin:\n"
                "    if json.loads(line).get('cmd') == 'quit':\n"
                "        break\n",
                encoding="utf-8",
            )
            rec = asr_engine.ExternalGPUASRRecognizer(
                "qwen3_asr_1_7b_gpu",
                Path(sys.executable),
                worker_py,
                model_dir,
            )
            closed_n = asr_engine.close_all_active_gpu_recognizers()
            self.assertGreaterEqual(closed_n, 1)
            self.assertTrue(rec._closed)
            self.assertEqual(asr_engine.close_all_active_gpu_recognizers(), 0)

    def test_save_settings_preserves_unknown_keys_and_handles_readonly(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            cfg.write_text(
                json.dumps({"future_feature_flag": "keep_me", "nested": {"k": 42}}, ensure_ascii=False),
                encoding="utf-8",
            )
            os.chmod(cfg, stat.S_IREAD)
            try:
                app_config.save_settings({"last_chat_name": "测试好友"}, path=cfg)
                saved = json.loads(cfg.read_text(encoding="utf-8"))
                self.assertEqual(saved["last_chat_name"], "测试好友")
                self.assertEqual(saved["future_feature_flag"], "keep_me")
                self.assertEqual(saved["nested"], {"k": 42})
            finally:
                if cfg.exists():
                    os.chmod(cfg, stat.S_IWRITE | stat.S_IREAD)

    def test_find_weixin_pids_compat_handles_timeout_expired(self):
        import subprocess

        core = load_core()
        with patch.object(
            core.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd="tasklist", timeout=15),
        ):
            self.assertEqual(core._find_weixin_pids_compat(object()), [])

    def test_clear_ai_parts_dir_removes_readonly_files(self):
        with tempfile.TemporaryDirectory() as td:
            parts_dir = Path(td) / "ai_parts"
            parts_dir.mkdir(parents=True, exist_ok=True)
            f1 = parts_dir / "01_2026-01.txt"
            f2 = parts_dir / "00_索引_发给AI先看这个.md"
            f1.write_text("part", encoding="utf-8")
            f2.write_text("idx", encoding="utf-8")
            os.chmod(f1, stat.S_IREAD)
            os.chmod(f2, stat.S_IREAD)
            llm_formatter._clear_ai_parts_dir(parts_dir)
            self.assertFalse(f1.exists())
            self.assertFalse(f2.exists())

    def test_external_gpu_asr_handles_chinese_paths_without_pythonutf8_env(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            chat_dir = root / "布老师" / "media" / "voices"
            chat_dir.mkdir(parents=True, exist_ok=True)
            wav_p = chat_dir / "1792665270000_468.wav"
            wav_p.write_bytes(b"RIFF")

            worker_py = root / "zh_worker.py"
            model_dir = root / "fake_model"
            model_dir.mkdir(parents=True, exist_ok=True)
            # Do NOT call reconfigure inside the mock worker: rely strictly on -X utf8 / PYTHONUTF8
            # and pure-ASCII NDJSON so Explorer clean-env behavior is truly tested.
            worker_py.write_text(
                "import json, pathlib, sys\n"
                "sys.stdout.write(json.dumps({'event': 'ready', 'device': 'cuda:0', 'gpu_name': 'FakeGPU', 'vram_total_mb': 8192, 'vram_free_mb': 6000}) + '\\n')\n"
                "sys.stdout.flush()\n"
                "for line in sys.stdin:\n"
                "    req = json.loads(line)\n"
                "    if req.get('cmd') == 'quit':\n"
                "        break\n"
                "    out = []\n"
                "    for w in req.get('wavs', []):\n"
                "        p = pathlib.Path(w)\n"
                "        txt = f'布老师：今天下午三点开会 ({p.parent.parent.parent.name})'\n"
                "        out.append({'text': txt, 'error': None})\n"
                "    sys.stdout.write(json.dumps({'id': req.get('id'), 'results': out}, ensure_ascii=True) + '\\n')\n"
                "    sys.stdout.flush()\n",
                encoding="utf-8",
            )

            clean_env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}
            with patch.dict(os.environ, clean_env, clear=True):
                rec = asr_engine.ExternalGPUASRRecognizer(
                    "qwen3_asr_1_7b_gpu",
                    Path(sys.executable),
                    worker_py,
                    model_dir,
                )
                try:
                    res = rec.transcribe_batch([wav_p])
                finally:
                    rec.close()

            self.assertEqual(res, [("布老师：今天下午三点开会 (布老师)", None)])

    def test_asr_negative_cache_roundtrip_and_empty_reason_classification(self):
        self.assertTrue(asr_engine.is_empty_transcript_reason("GPU 语音识别未返回文字"))
        self.assertTrue(asr_engine.is_empty_transcript_reason("本地语音识别未返回文字"))
        self.assertTrue(asr_engine.is_empty_transcript_reason("WAV 没有音频采样"))
        self.assertFalse(asr_engine.is_empty_transcript_reason("GPU 推理超时（>300s）"))
        self.assertFalse(asr_engine.is_empty_transcript_reason("GPU 引擎启动失败：退出码 0xC0000005"))
        self.assertFalse(asr_engine.is_empty_transcript_reason(None))

        with tempfile.TemporaryDirectory() as td:
            cache_path = Path(td) / "voice_asr_cache.json"
            k_empty = asr_engine.make_asr_cache_key("sha_empty", "qwen3_asr_1_7b_gpu", "")
            k_text = asr_engine.make_asr_cache_key("sha_text", "qwen3_asr_1_7b_gpu", "")
            asr_engine.save_asr_cache(cache_path, {k_empty: "", k_text: "有文字内容"})

            loaded = asr_engine.read_asr_cache_file(cache_path)
            self.assertEqual(asr_engine.lookup_asr_cache(loaded, "sha_empty", "qwen3_asr_1_7b_gpu", ""), "")
            self.assertEqual(asr_engine.lookup_asr_cache(loaded, "sha_text", "qwen3_asr_1_7b_gpu", ""), "有文字内容")
            self.assertIsNone(asr_engine.lookup_asr_cache(loaded, "sha_missing", "qwen3_asr_1_7b_gpu", ""))
            # Model/hotword isolation still holds for negative cache
            self.assertIsNone(asr_engine.lookup_asr_cache(loaded, "sha_empty", "qwen3_asr", ""))

    def test_empty_asr_negative_cache_prevents_repeated_gpu_startup_and_respects_retranscribe(self):
        core = load_core()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            msg_db = root / "message_0.db"
            table_hash = hashlib.md5(b"wxid_client").hexdigest()
            conn = sqlite3.connect(msg_db)
            conn.execute(
                f'CREATE TABLE "Msg_{table_hash}" ('
                "local_id INTEGER, local_type INTEGER, server_id INTEGER, "
                "real_sender_id INTEGER, create_time INTEGER, message_content TEXT, "
                "source TEXT, compress_content BLOB, packed_info_data BLOB, sort_seq INTEGER)"
            )
            conn.execute(
                f'INSERT INTO "Msg_{table_hash}" VALUES (1, 34, 101, 2, 1700000001, "", NULL, NULL, NULL, 10)'
            )
            conn.commit()
            conn.close()

            class FakeDB:
                _db_files = []
                def _message_dbs(self):
                    return ["message/message_0.db"]
                def _open(self, rel):
                    return sqlite3.connect(msg_db.as_uri() + "?mode=ro", uri=True)
                def _nickname_index(self):
                    return {"wxid_self": "我", "wxid_client": "布老师"}
                def get_self_info(self):
                    return {"username": "wxid_self"}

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
                    "voice_sha256": "empty_voice_sha",
                    "previewable": False,
                }, None, ""

            class FakeEmptyGPURecognizer:
                gpu_name = "RTX 5060 Ti"
                vram_free_mb = 4096
                supports_cancel = True
                def __init__(self):
                    self.calls = 0
                def transcribe_batch(self, wavs, cancel_event=None):
                    self.calls += 1
                    return [("", "GPU 语音识别未返回文字") for _ in wavs]
                def close(self):
                    pass

            cache_path = root / "voice_asr_cache.json"
            fake_gpu = FakeEmptyGPURecognizer()

            def _load_real_cache(_out_root):
                return cache_path, asr_engine.read_asr_cache_file(cache_path)

            # 1. First export: runs GPU, returns empty speech, records negative cache
            with (
                patch.object(core, "MediaDownloader", return_value=Mock()),
                patch.object(core, "_find_rust_silk", return_value=Path("rust-silk.exe")),
                patch.object(core, "_write_voice_from_row", side_effect=fake_write_voice),
                patch.object(core, "local_asr_status", return_value=(True, "")),
                patch.object(core, "_load_asr_cache", side_effect=_load_real_cache),
                patch.object(core, "_create_local_asr_recognizer", return_value=fake_gpu) as create_mock,
            ):
                res1 = core._export_chat_impl(
                    out_root=root / "exports",
                    db=FakeDB(),
                    contact={"username": "wxid_client", "name": "布老师"},
                    export_voices=True,
                    transcribe_voices=True,
                    incremental=True,
                    asr_model="qwen3_asr_1_7b_gpu",
                )
            self.assertEqual(create_mock.call_count, 1)
            self.assertEqual(res1["media_stats"]["voice_transcripts_failed"], 1)
            saved_cache = asr_engine.read_asr_cache_file(cache_path)
            cache_key = asr_engine.make_asr_cache_key("empty_voice_sha", "qwen3_asr_1_7b_gpu", "")
            self.assertEqual(saved_cache.get(cache_key), "")

            # 2. Second incremental export with 0 new messages -> negative cache skips repair, NO GPU startup
            with (
                patch.object(core, "MediaDownloader", return_value=Mock()),
                patch.object(core, "_find_rust_silk", return_value=Path("rust-silk.exe")),
                patch.object(core, "_write_voice_from_row", side_effect=fake_write_voice),
                patch.object(core, "local_asr_status", return_value=(True, "")),
                patch.object(core, "_load_asr_cache", side_effect=_load_real_cache),
                patch.object(core, "_create_local_asr_recognizer", side_effect=AssertionError("GPU must not start on negatively-cached empty voice")),
            ):
                res2 = core._export_chat_impl(
                    out_root=root / "exports",
                    db=FakeDB(),
                    contact={"username": "wxid_client", "name": "布老师"},
                    export_voices=True,
                    transcribe_voices=True,
                    incremental=True,
                    asr_model="qwen3_asr_1_7b_gpu",
                )
            self.assertTrue(res2["no_new_messages"])

            # 3. Third incremental export with a new text message -> STILL does NOT start GPU for old empty voice
            conn = sqlite3.connect(msg_db)
            conn.execute(
                f'INSERT INTO "Msg_{table_hash}" VALUES (2, 1, 102, 2, 1700000002, "文字新消息", NULL, NULL, NULL, 20)'
            )
            conn.commit()
            conn.close()
            with (
                patch.object(core, "MediaDownloader", return_value=Mock()),
                patch.object(core, "_find_rust_silk", return_value=Path("rust-silk.exe")),
                patch.object(core, "_write_voice_from_row", side_effect=fake_write_voice),
                patch.object(core, "local_asr_status", return_value=(True, "")),
                patch.object(core, "_load_asr_cache", side_effect=_load_real_cache),
                patch.object(core, "_create_local_asr_recognizer", side_effect=AssertionError("GPU must not start when only text is added")),
            ):
                res3 = core._export_chat_impl(
                    out_root=root / "exports",
                    db=FakeDB(),
                    contact={"username": "wxid_client", "name": "布老师"},
                    export_voices=True,
                    transcribe_voices=True,
                    incremental=True,
                    asr_model="qwen3_asr_1_7b_gpu",
                )
            self.assertEqual(res3["added_message_count"], 1)

            # 4. retranscribe=True bypasses negative cache and invokes recognizer
            with (
                patch.object(core, "MediaDownloader", return_value=Mock()),
                patch.object(core, "_find_rust_silk", return_value=Path("rust-silk.exe")),
                patch.object(core, "_write_voice_from_row", side_effect=fake_write_voice),
                patch.object(core, "local_asr_status", return_value=(True, "")),
                patch.object(core, "_load_asr_cache", side_effect=_load_real_cache),
                patch.object(core, "_create_local_asr_recognizer", return_value=fake_gpu) as retrans_mock,
            ):
                core._export_chat_impl(
                    out_root=root / "exports",
                    db=FakeDB(),
                    contact={"username": "wxid_client", "name": "布老师"},
                    export_voices=True,
                    transcribe_voices=True,
                    incremental=True,
                    retranscribe=True,
                    asr_model="qwen3_asr_1_7b_gpu",
                )
            self.assertEqual(retrans_mock.call_count, 1)

    def test_transient_asr_error_is_not_negatively_cached_and_background_skips_repair_only_gpu(self):
        core = load_core()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            msg_db = root / "message_0.db"
            table_hash = hashlib.md5(b"wxid_client").hexdigest()
            conn = sqlite3.connect(msg_db)
            conn.execute(
                f'CREATE TABLE "Msg_{table_hash}" ('
                "local_id INTEGER, local_type INTEGER, server_id INTEGER, "
                "real_sender_id INTEGER, create_time INTEGER, message_content TEXT, "
                "source TEXT, compress_content BLOB, packed_info_data BLOB, sort_seq INTEGER)"
            )
            conn.execute(
                f'INSERT INTO "Msg_{table_hash}" VALUES (1, 34, 201, 2, 1700000001, "", NULL, NULL, NULL, 10)'
            )
            conn.commit()
            conn.close()

            class FakeDB:
                _db_files = []
                def _message_dbs(self):
                    return ["message/message_0.db"]
                def _open(self, rel):
                    return sqlite3.connect(msg_db.as_uri() + "?mode=ro", uri=True)
                def _nickname_index(self):
                    return {"wxid_self": "我", "wxid_client": "布老师"}
                def get_self_info(self):
                    return {"username": "wxid_self"}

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
                    "voice_sha256": "timeout_voice_sha",
                    "previewable": False,
                }, None, ""

            class FakeTimeoutGPU:
                gpu_name = "RTX 5060 Ti"
                vram_free_mb = 4096
                supports_cancel = True
                def transcribe_batch(self, wavs, cancel_event=None):
                    return [("", "GPU 推理超时（>300s）") for _ in wavs]
                def close(self):
                    pass

            cache_path = root / "voice_asr_cache.json"

            def _load_real_cache(_out_root):
                return cache_path, asr_engine.read_asr_cache_file(cache_path)

            # 1. Transient timeout must NOT write negative cache
            with (
                patch.object(core, "MediaDownloader", return_value=Mock()),
                patch.object(core, "_find_rust_silk", return_value=Path("rust-silk.exe")),
                patch.object(core, "_write_voice_from_row", side_effect=fake_write_voice),
                patch.object(core, "local_asr_status", return_value=(True, "")),
                patch.object(core, "_load_asr_cache", side_effect=_load_real_cache),
                patch.object(core, "_create_local_asr_recognizer", return_value=FakeTimeoutGPU()),
            ):
                core._export_chat_impl(
                    out_root=root / "exports",
                    db=FakeDB(),
                    contact={"username": "wxid_client", "name": "布老师"},
                    export_voices=True,
                    transcribe_voices=True,
                    incremental=True,
                    asr_model="qwen3_asr_1_7b_gpu",
                )
            self.assertEqual(asr_engine.read_asr_cache_file(cache_path), {})

            # 2. Scheduled/MCP mode (allow_repair_only_asr=False) with 0 new messages skips GPU even without negative cache
            logs = []
            with (
                patch.object(core, "MediaDownloader", return_value=Mock()),
                patch.object(core, "_find_rust_silk", return_value=Path("rust-silk.exe")),
                patch.object(core, "_write_voice_from_row", side_effect=fake_write_voice),
                patch.object(core, "local_asr_status", return_value=(True, "")),
                patch.object(core, "_load_asr_cache", side_effect=_load_real_cache),
                patch.object(core, "_create_local_asr_recognizer", side_effect=AssertionError("Background mode must not start GPU when no new messages")),
            ):
                res_bg = core._export_chat_impl(
                    out_root=root / "exports",
                    progress=logs.append,
                    db=FakeDB(),
                    contact={"username": "wxid_client", "name": "布老师"},
                    export_voices=True,
                    transcribe_voices=True,
                    incremental=True,
                    asr_model="qwen3_asr_1_7b_gpu",
                    allow_repair_only_asr=False,
                )
            self.assertTrue(res_bg["no_new_messages"])
            self.assertTrue(any("未启动 GPU" in line for line in logs))

    def test_background_gpu_startup_error_falls_back_to_cpu_or_saves_messages(self):
        core = load_core()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            msg_db = root / "message_0.db"
            table_hash = hashlib.md5(b"wxid_client").hexdigest()
            conn = sqlite3.connect(msg_db)
            conn.execute(
                f'CREATE TABLE "Msg_{table_hash}" ('
                "local_id INTEGER, local_type INTEGER, server_id INTEGER, "
                "real_sender_id INTEGER, create_time INTEGER, message_content TEXT, "
                "source TEXT, compress_content BLOB, packed_info_data BLOB, sort_seq INTEGER)"
            )
            conn.execute(
                f'INSERT INTO "Msg_{table_hash}" VALUES (1, 1, 301, 2, 1700000001, "重要文字消息", NULL, NULL, NULL, 10)'
            )
            conn.execute(
                f'INSERT INTO "Msg_{table_hash}" VALUES (2, 34, 302, 2, 1700000002, "", NULL, NULL, NULL, 20)'
            )
            conn.commit()
            conn.close()

            class FakeDB:
                _db_files = []
                def _message_dbs(self):
                    return ["message/message_0.db"]
                def _open(self, rel):
                    return sqlite3.connect(msg_db.as_uri() + "?mode=ro", uri=True)
                def _nickname_index(self):
                    return {"wxid_self": "我", "wxid_client": "布老师"}
                def get_self_info(self):
                    return {"username": "wxid_self"}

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
                    "voice_sha256": "fb_sha_1",
                    "previewable": False,
                }, None, ""

            class FakeCPURecognizer:
                def transcribe_wav(self, _wav_path):
                    return "CPU 降级转写成功", None

            def _create_side_effect(model_id, **_kw):
                if model_id == "qwen3_asr_1_7b_gpu":
                    raise RuntimeError("GPU 引擎启动失败：退出码 0xC0000005")
                return FakeCPURecognizer()

            cache_path = root / "voice_asr_cache.json"

            def _load_real_cache(_out_root):
                return cache_path, asr_engine.read_asr_cache_file(cache_path)

            # Case 1: GPU crashes on startup, CPU fallback succeeds & caches under CPU key (not GPU key)
            with (
                patch.object(core, "MediaDownloader", return_value=Mock()),
                patch.object(core, "_find_rust_silk", return_value=Path("rust-silk.exe")),
                patch.object(core, "_write_voice_from_row", side_effect=fake_write_voice),
                patch.object(core, "local_asr_status", return_value=(True, "")),
                patch.object(core, "_load_asr_cache", side_effect=_load_real_cache),
                patch.object(core, "_create_local_asr_recognizer", side_effect=_create_side_effect),
            ):
                res_cpu = core._export_chat_impl(
                    out_root=root / "exports_cpu",
                    db=FakeDB(),
                    contact={"username": "wxid_client", "name": "布老师"},
                    export_voices=True,
                    transcribe_voices=True,
                    incremental=True,
                    asr_model="qwen3_asr_1_7b_gpu",
                    fallback_on_asr_startup_error=True,
                )
            self.assertEqual(res_cpu["message_count"], 2)
            self.assertEqual(res_cpu["media_stats"]["voice_transcripts"], 1)
            saved = asr_engine.read_asr_cache_file(cache_path)
            self.assertEqual(
                saved.get(asr_engine.make_asr_cache_key("fb_sha_1", asr_engine.DEFAULT_ASR_MODEL, "")),
                "CPU 降级转写成功",
            )
            self.assertNotIn(
                asr_engine.make_asr_cache_key("fb_sha_1", "qwen3_asr_1_7b_gpu", ""),
                saved,
            )

            # Case 2: GPU crashes and CPU model is unavailable -> still saves text messages without raising or negative caching
            cache_path.unlink(missing_ok=True)
            with (
                patch.object(core, "MediaDownloader", return_value=Mock()),
                patch.object(core, "_find_rust_silk", return_value=Path("rust-silk.exe")),
                patch.object(core, "_write_voice_from_row", side_effect=fake_write_voice),
                patch.object(
                    core,
                    "local_asr_status",
                    side_effect=lambda mid, **_kw: (mid == "qwen3_asr_1_7b_gpu", "CPU 模型未安装"),
                ),
                patch.object(core, "_load_asr_cache", side_effect=_load_real_cache),
                patch.object(core, "_create_local_asr_recognizer", side_effect=RuntimeError("GPU 引擎启动失败：退出码 0xC0000005")),
            ):
                res_skip = core._export_chat_impl(
                    out_root=root / "exports_skip",
                    db=FakeDB(),
                    contact={"username": "wxid_client", "name": "布老师"},
                    export_voices=True,
                    transcribe_voices=True,
                    incremental=True,
                    asr_model="qwen3_asr_1_7b_gpu",
                    fallback_on_asr_startup_error=True,
                )
            self.assertEqual(res_skip["message_count"], 2)
            self.assertIn("重要文字消息", Path(res_skip["txt"]).read_text(encoding="utf-8-sig"))
            self.assertEqual(res_skip["media_stats"]["voice_transcripts_failed"], 1)
            self.assertEqual(asr_engine.read_asr_cache_file(cache_path), {})


if __name__ == "__main__":
    unittest.main()
