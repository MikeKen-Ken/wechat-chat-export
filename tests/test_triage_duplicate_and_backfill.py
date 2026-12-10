# -*- coding: utf-8 -*-
import hashlib
import importlib.util
import json
import sqlite3
import sys
import tempfile
import tkinter as tk
import unittest
from datetime import datetime
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import attachment_triage
import export_range


def _seed_chat_dir(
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


class DuplicateDetectionAndReuseTests(unittest.TestCase):
    def test_detects_same_chat_duplicate_candidates_without_auto_replace_and_reuses_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            chat_dir = out_root / "客户A"
            files_dir = chat_dir / "media" / "files"
            files_dir.mkdir(parents=True, exist_ok=True)

            older_file = files_dir / "100_1_Report.PDF"
            older_file.write_bytes(b"%PDF older")
            newer_file = files_dir / "200_2_report.pdf"
            newer_file.write_bytes(b"%PDF newer")

            # Other chat has same filename -> must NOT leak across chats
            other_dir = out_root / "客户B"
            (other_dir / "media" / "files").mkdir(parents=True, exist_ok=True)
            (other_dir / "media" / "files" / "300_1_独家.xlsx").write_bytes(b"other chat")
            _seed_chat_dir(
                out_root,
                "客户B",
                "客户B",
                [
                    {
                        "server_id": "901",
                        "time": "2026-12-03 10:00:00",
                        "sender": "客户B",
                        "type": "文件",
                        "type_code": 49,
                        "content": "[文件] 独家.xlsx",
                        "media": {
                            "kind": "file",
                            "name": "独家.xlsx",
                            "available": True,
                            "path": "media/files/300_1_独家.xlsx",
                        },
                    }
                ],
                username="wxid_b",
            )

            messages = [
                {
                    "server_id": "101",
                    "time": "2026-12-01 09:00:00",
                    "sender": "客户A",
                    "type": "文件",
                    "type_code": 49,
                    "content": "[文件] Report.PDF",
                    "media": {
                        "kind": "file",
                        "name": "Report.PDF",
                        "available": True,
                        "path": "media/files/100_1_Report.PDF",
                    },
                },
                {
                    "server_id": "102",
                    "time": "2026-12-02 14:00:00",
                    "sender": "我",
                    "type": "文件",
                    "type_code": 49,
                    "content": "[文件] report.pdf",
                    "media": {
                        "kind": "file",
                        "name": "report.pdf",
                        "available": True,
                        "path": "media/files/200_2_report.pdf",
                    },
                },
                {
                    "server_id": "103",
                    "time": "2026-12-03 11:00:00",
                    "sender": "客户A",
                    "type": "文件",
                    "type_code": 49,
                    "content": "[文件] report.pdf",
                    "media": {
                        "kind": "file",
                        "name": "report.pdf",
                        "available": False,
                        "path": None,
                        "reason": "缓存未找到",
                    },
                },
                {
                    "server_id": "104",
                    "time": "2026-12-03 12:00:00",
                    "sender": "客户A",
                    "type": "文件",
                    "type_code": 49,
                    "content": "[文件] 独家.xlsx",
                    "media": {
                        "kind": "file",
                        "name": "独家.xlsx",
                        "available": False,
                        "path": None,
                        "reason": "缓存未找到",
                    },
                },
            ]
            _seed_chat_dir(out_root, "客户A", "客户A", messages, username="wxid_a")

            view = attachment_triage.build_triage_entries(chat_dir)
            # Never auto-replaces silently: both 103 and 104 remain pending
            self.assertEqual(view["pending_count"], 2)
            by_srv = {e["msg"]["server_id"]: e for e in view["entries"]}

            e103 = by_srv["103"]
            self.assertTrue(e103["is_suspected_duplicate"])
            self.assertEqual(
                [c["rel_path"] for c in e103["duplicate_candidates"]],
                ["media/files/200_2_report.pdf", "media/files/100_1_Report.PDF"],
            )
            self.assertEqual(e103["duplicate_candidates"][0]["sender"], "我")
            self.assertEqual(e103["duplicate_candidates"][0]["time"], "2026-12-02 14:00:00")

            # Cross-chat file with same name must NOT be flagged
            e104 = by_srv["104"]
            self.assertFalse(e104["is_suspected_duplicate"])
            self.assertEqual(e104["duplicate_candidates"], [])

            # Reuse most recent candidate for 103 -> no duplicate file created
            before_files = sorted(p.name for p in files_dir.iterdir())
            res_reuse = attachment_triage.reuse_chat_file(
                chat_dir,
                e103["msg"],
                e103["duplicate_candidates"][0]["rel_path"],
                filename=e103["duplicate_candidates"][0]["filename"],
                out_root=out_root,
                username="wxid_a",
            )
            after_files = sorted(p.name for p in files_dir.iterdir())
            self.assertEqual(before_files, after_files)
            self.assertEqual(res_reuse["missing_media_count"], 1)

            parsed = json.loads((chat_dir / "chat_full_parsed.json").read_text(encoding="utf-8-sig"))
            msg103 = next(m for m in parsed["messages"] if m["server_id"] == "103")
            self.assertTrue(msg103["media"]["available"])
            self.assertEqual(msg103["media"]["triage_status"], "reused")
            self.assertEqual(msg103["media"]["triage_source"], "reused_chat_file")
            self.assertEqual(msg103["media"]["path"], "media/files/200_2_report.pdf")

            # Undo reuse -> 103 returns to pending, and original exported file is NEVER deleted
            res_undo = attachment_triage.restore_messages_pending(
                chat_dir,
                [e103["msg"]],
                out_root=out_root,
                username="wxid_a",
            )
            self.assertEqual(res_undo["missing_media_count"], 2)
            self.assertTrue(newer_file.is_file())
            parsed_undo = json.loads((chat_dir / "chat_full_parsed.json").read_text(encoding="utf-8-sig"))
            msg103_undo = next(m for m in parsed_undo["messages"] if m["server_id"] == "103")
            self.assertFalse(msg103_undo["media"]["available"])
            self.assertNotIn("triage_status", msg103_undo["media"])


class ManualBackfillAndUndoTests(unittest.TestCase):
    def test_manual_file_pil_clipboard_instant_voice_and_undo_cleanup(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            messages = [
                {
                    "server_id": "201",
                    "time": "2026-12-01 09:00:00",
                    "sender": "客户A",
                    "type": "图片",
                    "type_code": 3,
                    "content": "[图片]",
                    "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
                },
                {
                    "server_id": "202",
                    "time": "2026-12-01 09:01:00",
                    "sender": "客户A",
                    "type": "文件",
                    "type_code": 49,
                    "content": "[文件] 合同.docx",
                    "media": {"kind": "file", "name": "合同.docx", "available": False, "path": None, "reason": "缓存未找到"},
                },
                {
                    "server_id": "203",
                    "time": "2026-12-01 09:02:00",
                    "sender": "客户A",
                    "type": "语音",
                    "type_code": 34,
                    "content": "[语音]",
                    "media": {"kind": "voice", "available": False, "path": None, "reason": "语音未缓存"},
                },
            ]
            chat_dir = _seed_chat_dir(out_root, "客户A", "客户A", messages, username="wxid_a")

            # 1. apply_manual_image_bytes accepts a PIL.Image.Image directly
            pil_img = Image.new("RGB", (24, 24), color=(12, 120, 240))
            res_img = attachment_triage.apply_manual_image_bytes(
                chat_dir,
                messages[0],
                pil_img,
                out_root=out_root,
                username="wxid_a",
            )
            self.assertEqual(res_img["missing_media_count"], 2)

            # 2. apply_manual_file for file
            src_doc = out_root / "合同原件.docx"
            src_doc.write_bytes(b"DOCX_CONTENT")
            res_doc = attachment_triage.apply_manual_file(
                chat_dir,
                messages[1],
                src_doc,
                out_root=out_root,
                username="wxid_a",
            )
            self.assertEqual(res_doc["missing_media_count"], 1)

            # 3. apply_manual_file for voice -> instant file copy, NEVER invokes sherpa_onnx/asr_engine
            src_wav = out_root / "录音.wav"
            src_wav.write_bytes(b"RIFF" + b"\x00" * 48)
            orig_asr = sys.modules.get("asr_engine")
            orig_sherpa = sys.modules.get("sherpa_onnx")
            try:
                sys.modules["asr_engine"] = None
                sys.modules["sherpa_onnx"] = None
                res_voice = attachment_triage.apply_manual_file(
                    chat_dir,
                    messages[2],
                    src_wav,
                    kind="voice",
                    out_root=out_root,
                    username="wxid_a",
                )
            finally:
                if orig_asr is None:
                    sys.modules.pop("asr_engine", None)
                else:
                    sys.modules["asr_engine"] = orig_asr
                if orig_sherpa is None:
                    sys.modules.pop("sherpa_onnx", None)
                else:
                    sys.modules["sherpa_onnx"] = orig_sherpa

            self.assertEqual(res_voice["missing_media_count"], 0)
            self.assertFalse((chat_dir / export_range.MISSING_MEDIA_REPORT_FILENAME).exists())

            parsed = json.loads((chat_dir / "chat_full_parsed.json").read_text(encoding="utf-8-sig"))
            by_srv = {m["server_id"]: m for m in parsed["messages"]}
            img_rel = by_srv["201"]["media"]["path"]
            doc_rel = by_srv["202"]["media"]["path"]
            wav_rel = by_srv["203"]["media"]["path"]
            self.assertTrue(img_rel.startswith("media/images/triage_manual_") and img_rel.endswith(".png"))
            self.assertTrue((chat_dir / img_rel).read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual(by_srv["201"]["media"]["triage_source"], "manual_clipboard")
            self.assertTrue(doc_rel.startswith("media/files/triage_manual_"))
            self.assertTrue(wav_rel.startswith("media/voices/triage_manual_"))
            self.assertEqual(by_srv["203"]["media"]["triage_status"], "manual")

            # 4. Undo manual backfill -> removes record AND deletes managed triage_manual_* file
            res_undo = attachment_triage.restore_messages_pending(
                chat_dir,
                [messages[0], messages[1]],
                out_root=out_root,
                username="wxid_a",
            )
            self.assertEqual(res_undo["missing_media_count"], 2)
            self.assertFalse((chat_dir / img_rel).exists())
            self.assertFalse((chat_dir / doc_rel).exists())
            self.assertTrue((chat_dir / wav_rel).is_file())
            self.assertTrue((chat_dir / export_range.MISSING_MEDIA_REPORT_FILENAME).is_file())


def _load_core(media_downloader_mock=None):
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
            "_triage_dup_exporter_core",
            ROOT / "exporter_core.py",
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


def _create_message_db(path: Path, username: str, messages: list[dict]):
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


class _FakeDB:
    def __init__(self, msg_db_path: Path, self_username="wxid_self", nicks=None):
        self.msg_db_path = msg_db_path
        self.self_username = self_username
        self.nicks = nicks or {"wxid_self": "我", "wxid_client": "客户A"}

    def _message_dbs(self):
        return ["message/message_0.db"]

    def _open(self, rel):
        return sqlite3.connect(self.msg_db_path.as_uri() + "?mode=ro", uri=True)

    def _nickname_index(self):
        return dict(self.nicks)

    def get_self_info(self):
        return {"username": self.self_username}


class ExporterCoreBackfillReplayTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "exports"
        self.msg_db = self.root / "message_0.db"
        self.contact = {"username": "wxid_client", "name": "客户A", "is_group": False}

    def _ts(self, y, m, d, hh=10, mm=0, ss=0):
        return int(datetime(y, m, d, hh, mm, ss).timestamp())

    def test_manual_voice_asr_and_full_overwrite_manual_protection_vs_reused_promotion(self):
        core = _load_core(media_downloader_mock=Mock(return_value=Mock()))
        msgs = [
            {"local_id": 1, "local_type": 34, "sort_seq": 100, "server_id": 8101, "create_time": self._ts(2026, 12, 1, 9), "message_content": ""},
            {"local_id": 2, "local_type": 49, "sort_seq": 200, "server_id": 8102, "create_time": self._ts(2026, 12, 1, 10), "message_content": "<appmsg><title>合同.pdf</title><type>6</type></appmsg>"},
            {"local_id": 3, "local_type": 49, "sort_seq": 300, "server_id": 8103, "create_time": self._ts(2026, 12, 1, 11), "message_content": "<appmsg><title>合同.pdf</title><type>6</type></appmsg>"},
            {"local_id": 4, "local_type": 3, "sort_seq": 400, "server_id": 8104, "create_time": self._ts(2026, 12, 1, 12), "message_content": "<img/>"},
        ]
        _create_message_db(self.msg_db, "wxid_client", msgs)
        db = _FakeDB(self.msg_db)

        def copy_initial(_md, row, _content, _idx, file_dir):
            if row["server_id"] == 8102:
                file_dir.mkdir(parents=True, exist_ok=True)
                p = file_dir / "200_2_合同.pdf"
                p.write_bytes(b"%PDF contract")
                return {"kind": "file", "path": str(p), "name": "合同.pdf", "previewable": False}, None
            return None, "缓存未找到"

        with (
            patch.object(core, "_index_image_files", return_value={}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, None)),
            patch.object(core, "_write_image_from_row", return_value=(None, "未下载原图")),
            patch.object(core, "_index_local_files", return_value={"count": 1}),
            patch.object(core, "_copy_file_from_row", side_effect=copy_initial),
            patch.object(core, "_write_voice_from_row", return_value=(None, "未找到语音数据", "")),
        ):
            res1 = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_images=True,
                export_files=True,
                export_voices=True,
                transcribe_voices=False,
            )

        chat_dir = Path(res1["output_dir"])
        # Backfill voice (8101) with .mp3, image (8104) with local png, and reuse 8102 for 8103
        voice_mp3 = self.root / "manual_voice.mp3"
        voice_mp3.write_bytes(b"ID3" + b"\x00" * 32)
        pic_png = self.root / "manual_pic.png"
        pic_png.write_bytes(b"\x89PNG\r\n\x1a\nMANUAL")

        attachment_triage.apply_manual_file(chat_dir, {"server_id": "8101"}, voice_mp3, kind="voice", out_root=self.out)
        attachment_triage.apply_manual_file(chat_dir, {"server_id": "8104"}, pic_png, kind="image", out_root=self.out)
        attachment_triage.reuse_chat_file(chat_dir, {"server_id": "8103"}, "media/files/200_2_合同.pdf", filename="合同.pdf", out_root=self.out)

        # Incremental export with transcribe_voices=True transcribes 8101 without WeChat voice blob
        with (
            patch.object(core, "_write_voice_from_row", return_value=(None, "未找到语音数据", "")),
            patch.object(core, "_convert_audio_to_wav", side_effect=lambda _s, dst: (dst.write_bytes(b"RIFF" + b"\x01" * 48) or True, None)),
            patch.object(core, "local_asr_status", return_value=(True, "")),
            patch.object(core, "_create_local_asr_recognizer", return_value=object()),
            patch.object(core, "_load_asr_cache", return_value=(self.root / "asr_cache.json", {})),
            patch.object(core, "_transcribe_wav_local", return_value=("手动音频转写结果", None)),
        ):
            res_inc = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_voices=True,
                transcribe_voices=True,
                asr_model="qwen3_asr",
                incremental=True,
            )
        self.assertEqual(res_inc["repaired_media_count"], 1)
        parsed_inc = json.loads(Path(res1["json"]).read_text(encoding="utf-8-sig"))
        msg8101 = next(m for m in parsed_inc["messages"] if str(m["server_id"]) == "8101")
        self.assertEqual(msg8101["transcript"], "手动音频转写结果")
        self.assertEqual(msg8101["media"]["triage_status"], "manual")

        # Full overwrite when WeChat originals now exist for 8103 (reused) and 8104 (manual):
        # 8103 auto-promotes to WeChat original, 8104 stays protected manual!
        def copy_with_8103(_md, row, _content, _idx, file_dir):
            file_dir.mkdir(parents=True, exist_ok=True)
            if row["server_id"] == 8102:
                p = file_dir / "200_2_合同.pdf"
                p.write_bytes(b"%PDF contract")
                return {"kind": "file", "path": str(p), "name": "合同.pdf", "previewable": False}, None
            if row["server_id"] == 8103:
                p = file_dir / "300_3_合同.pdf"
                p.write_bytes(b"%PDF wechat 8103")
                return {"kind": "file", "path": str(p), "name": "合同.pdf", "previewable": False}, None
            return None, "缓存未找到"

        def wechat_img(_db, _md, _row, _u, _idx, img_dir, _keys):
            img_dir.mkdir(parents=True, exist_ok=True)
            p = img_dir / "400_4_wechat.jpg"
            p.write_bytes(b"\xff\xd8\xffWECHAT")
            return {"kind": "image", "path": str(p), "variant": "high", "previewable": True}, None

        with (
            patch.object(core, "_index_image_files", return_value={}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, None)),
            patch.object(core, "_write_image_from_row", side_effect=wechat_img),
            patch.object(core, "_index_local_files", return_value={"count": 2}),
            patch.object(core, "_copy_file_from_row", side_effect=copy_with_8103),
            patch.object(core, "_write_voice_from_row", return_value=(None, "未找到语音数据", "")),
            patch.object(core, "_convert_audio_to_wav", side_effect=lambda _s, dst: (dst.write_bytes(b"RIFF" + b"\x01" * 48) or True, None)),
            patch.object(core, "local_asr_status", return_value=(True, "")),
            patch.object(core, "_create_local_asr_recognizer", return_value=object()),
            patch.object(core, "_load_asr_cache", return_value=(self.root / "asr_cache.json", {})),
            patch.object(core, "_transcribe_wav_local", return_value=("手动音频转写结果", None)),
        ):
            res_full = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_images=True,
                export_files=True,
                export_voices=True,
                transcribe_voices=True,
                asr_model="qwen3_asr",
                incremental=False,
            )

        parsed_full = json.loads(Path(res_full["json"]).read_text(encoding="utf-8-sig"))
        by_srv = {str(m["server_id"]): m for m in parsed_full["messages"]}
        self.assertEqual(by_srv["8103"]["media"]["path"], "media/files/300_3_合同.pdf")
        self.assertNotIn("triage_status", by_srv["8103"]["media"])
        self.assertEqual(by_srv["8104"]["media"]["triage_status"], "manual")
        self.assertTrue(by_srv["8104"]["media"]["path"].startswith("media/images/triage_manual_"))
        ledger_after = attachment_triage.load_triage_ledger(chat_dir)
        self.assertNotIn('["srv","8103"]', ledger_after["records"])
        self.assertIn('["srv","8104"]', ledger_after["records"])

    def test_manual_voice_media_sets_available_true_for_incremental_merge_without_asr(self):
        core = _load_core(media_downloader_mock=Mock(return_value=Mock()))
        msgs = [
            {
                "local_id": 1,
                "local_type": 34,
                "sort_seq": 100,
                "server_id": 8201,
                "create_time": self._ts(2026, 12, 1, 9),
                "message_content": "",
            },
        ]
        _create_message_db(self.msg_db, "wxid_client", msgs)
        db = _FakeDB(self.msg_db)

        with patch.object(core, "_write_voice_from_row", return_value=(None, "未找到语音数据", "")):
            res1 = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_voices=True,
                transcribe_voices=False,
            )

        chat_dir = Path(res1["output_dir"])
        voice_mp3 = self.root / "manual_no_asr.mp3"
        voice_mp3.write_bytes(b"ID3" + b"\x00" * 32)
        attachment_triage.apply_manual_file(
            chat_dir,
            {"server_id": "8201"},
            voice_mp3,
            kind="voice",
            sync_artifacts=False,
            out_root=self.out,
        )

        # Incremental run with ASR disabled must still detect new_ok=True and repair the pending voice
        with patch.object(core, "_write_voice_from_row", return_value=(None, "未找到语音数据", "")):
            res_inc = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_voices=True,
                transcribe_voices=False,
                incremental=True,
            )

        self.assertFalse(res_inc.get("no_new_messages"))
        self.assertEqual(res_inc["repaired_media_count"], 1)
        parsed = json.loads(Path(res1["json"]).read_text(encoding="utf-8-sig"))
        msg8201 = parsed["messages"][0]
        self.assertIs(msg8201["media"]["available"], True)
        self.assertEqual(msg8201["media"]["triage_status"], "manual")
        self.assertTrue(msg8201["media"]["path"].startswith("media/voices/triage_manual_"))

    def test_incremental_auto_promotes_reused_when_wechat_cache_arrives_without_false_overwrite(self):
        core = _load_core(media_downloader_mock=Mock(return_value=Mock()))
        msgs = [
            {
                "local_id": 1,
                "local_type": 49,
                "sort_seq": 100,
                "server_id": 8301,
                "create_time": self._ts(2026, 12, 1, 9),
                "message_content": "<appmsg><title>合同.pdf</title><type>6</type></appmsg>",
            },
            {
                "local_id": 2,
                "local_type": 49,
                "sort_seq": 200,
                "server_id": 8302,
                "create_time": self._ts(2026, 12, 1, 10),
                "message_content": "<appmsg><title>合同.pdf</title><type>6</type></appmsg>",
            },
            {
                "local_id": 3,
                "local_type": 3,
                "sort_seq": 300,
                "server_id": 8303,
                "create_time": self._ts(2026, 12, 1, 11),
                "message_content": "<img/>",
            },
            {
                "local_id": 4,
                "local_type": 3,
                "sort_seq": 400,
                "server_id": 8304,
                "create_time": self._ts(2026, 12, 1, 12),
                "message_content": "<img/>",
            },
        ]
        _create_message_db(self.msg_db, "wxid_client", msgs)
        db = _FakeDB(self.msg_db)

        def copy_initial(_md, row, _content, _idx, file_dir):
            if row["server_id"] == 8301:
                file_dir.mkdir(parents=True, exist_ok=True)
                p = file_dir / "100_1_合同.pdf"
                p.write_bytes(b"%PDF 8301")
                return {"kind": "file", "path": str(p), "name": "合同.pdf", "previewable": False}, None
            return None, "缓存未找到"

        def img_initial(_db, _md, row, _u, _idx, img_dir, _keys):
            if row["server_id"] == 8303:
                img_dir.mkdir(parents=True, exist_ok=True)
                p = img_dir / "300_3_existing.jpg"
                p.write_bytes(b"\xff\xd8\xff8303")
                return {"kind": "image", "path": str(p), "variant": "high", "previewable": True}, None
            return None, "未下载原图"

        with (
            patch.object(core, "_index_image_files", return_value={}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, None)),
            patch.object(core, "_write_image_from_row", side_effect=img_initial),
            patch.object(core, "_index_local_files", return_value={"count": 1}),
            patch.object(core, "_copy_file_from_row", side_effect=copy_initial),
        ):
            res1 = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_images=True,
                export_files=True,
                export_voices=False,
                transcribe_voices=False,
            )

        chat_dir = Path(res1["output_dir"])
        attachment_triage.reuse_chat_file(
            chat_dir, {"server_id": "8302"}, "media/files/100_1_合同.pdf", filename="合同.pdf", out_root=self.out
        )
        attachment_triage.reuse_chat_file(
            chat_dir, {"server_id": "8304"}, "media/images/300_3_existing.jpg", filename="existing.jpg", out_root=self.out
        )

        # 1. Incremental export while WeChat still lacks 8302/8304 must NOT falsely overwrite
        with (
            patch.object(core, "_index_image_files", return_value={}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, None)),
            patch.object(core, "_write_image_from_row", side_effect=img_initial),
            patch.object(core, "_index_local_files", return_value={"count": 1}),
            patch.object(core, "_copy_file_from_row", side_effect=copy_initial),
        ):
            res_still = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_images=True,
                export_files=True,
                export_voices=False,
                transcribe_voices=False,
                incremental=True,
            )

        self.assertTrue(res_still["no_new_messages"])
        self.assertEqual(res_still["repaired_media_count"], 0)
        ledger_still = attachment_triage.load_triage_ledger(chat_dir)
        self.assertIn('["srv","8302"]', ledger_still["records"])
        self.assertIn('["srv","8304"]', ledger_still["records"])

        # 2. Incremental export when WeChat cache arrives for 8302 & 8304 -> auto-promotes & refreshes artifacts
        def copy_arrived(_md, row, _content, _idx, file_dir):
            file_dir.mkdir(parents=True, exist_ok=True)
            if row["server_id"] == 8301:
                p = file_dir / "100_1_合同.pdf"
                p.write_bytes(b"%PDF 8301")
                return {"kind": "file", "path": str(p), "name": "合同.pdf", "previewable": False}, None
            if row["server_id"] == 8302:
                p = file_dir / "200_2_合同.pdf"
                p.write_bytes(b"%PDF wechat 8302")
                return {"kind": "file", "path": str(p), "name": "合同.pdf", "previewable": False}, None
            return None, "缓存未找到"

        def img_arrived(_db, _md, row, _u, _idx, img_dir, _keys):
            img_dir.mkdir(parents=True, exist_ok=True)
            if row["server_id"] == 8303:
                p = img_dir / "300_3_existing.jpg"
                p.write_bytes(b"\xff\xd8\xff8303")
                return {"kind": "image", "path": str(p), "variant": "high", "previewable": True}, None
            if row["server_id"] == 8304:
                p = img_dir / "400_4_wechat.jpg"
                p.write_bytes(b"\xff\xd8\xff8304")
                return {"kind": "image", "path": str(p), "variant": "high", "previewable": True}, None
            return None, "未下载原图"

        with (
            patch.object(core, "_index_image_files", return_value={}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, None)),
            patch.object(core, "_write_image_from_row", side_effect=img_arrived),
            patch.object(core, "_index_local_files", return_value={"count": 2}),
            patch.object(core, "_copy_file_from_row", side_effect=copy_arrived),
        ):
            res_arrived = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_images=True,
                export_files=True,
                export_voices=False,
                transcribe_voices=False,
                incremental=True,
            )

        self.assertFalse(res_arrived.get("no_new_messages"))
        self.assertEqual(res_arrived["repaired_media_count"], 2)
        parsed_after = json.loads(Path(res1["json"]).read_text(encoding="utf-8-sig"))
        by_srv = {str(m["server_id"]): m for m in parsed_after["messages"]}
        self.assertEqual(by_srv["8302"]["media"]["path"], "media/files/200_2_合同.pdf")
        self.assertNotIn("triage_status", by_srv["8302"]["media"])
        self.assertEqual(by_srv["8304"]["media"]["path"], "media/images/400_4_wechat.jpg")
        self.assertNotIn("triage_status", by_srv["8304"]["media"])
        ledger_after = attachment_triage.load_triage_ledger(chat_dir)
        self.assertEqual(ledger_after["records"], {})
        md_after = Path(res1["md"]).read_text(encoding="utf-8")
        self.assertIn("media/images/400_4_wechat.jpg", md_after)
        self.assertIn("200_2_", md_after)

    def test_classify_incremental_candidates_probes_reused_by_enabled_media_kind(self):
        rows = [
            {"local_id": 1, "local_type": 3, "server_id": 9001, "create_time": 1700000001, "sort_seq": 1},
            {"local_id": 2, "local_type": 49, "server_id": 9002, "create_time": 1700000002, "sort_seq": 2},
            {"local_id": 3, "local_type": 43, "server_id": 9003, "create_time": 1700000003, "sort_seq": 3},
            {"local_id": 4, "local_type": 34, "server_id": 9004, "create_time": 1700000004, "sort_seq": 4},
        ]
        existing_map = {
            ("srv", "9001"): {
                "server_id": "9001",
                "type_code": 3,
                "content": "[图片]",
                "media": {"kind": "image", "available": True, "path": "media/images/x.jpg", "triage_status": "reused"},
            },
            ("srv", "9002"): {
                "server_id": "9002",
                "type_code": 49,
                "content": "[文件] a.pdf",
                "media": {"kind": "file", "available": True, "path": "media/files/a.pdf", "triage_status": "reused"},
            },
            ("srv", "9003"): {
                "server_id": "9003",
                "type_code": 43,
                "content": "[视频]",
                "media": {"kind": "video", "available": True, "path": "media/videos/v.mp4", "triage_status": "reused"},
            },
            ("srv", "9004"): {
                "server_id": "9004",
                "type_code": 34,
                "content": "[语音]",
                "media": {"kind": "voice", "available": True, "path": "media/voices/v.wav", "triage_status": "reused"},
            },
        }
        res_all_off = export_range.classify_incremental_candidates(
            rows,
            existing_map,
            None,
            retry_media_opts={"images": False, "files": False, "videos": False, "voices": False, "transcribe": False},
        )
        self.assertEqual(res_all_off["repair_keys"], set())

        res_all_on = export_range.classify_incremental_candidates(
            rows,
            existing_map,
            None,
            retry_media_opts={"images": True, "files": True, "videos": True, "voices": True, "transcribe": False},
        )
        self.assertEqual(
            res_all_on["repair_keys"],
            {("srv", "9001"), ("srv", "9002"), ("srv", "9003"), ("srv", "9004")},
        )


class TriageDialogDuplicateAndBackfillUITests(unittest.TestCase):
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

    def test_duplicate_filter_reuse_manual_file_clipboard_ctrl_v_empty_warning_and_undo(self):
        from PIL import Image
        import app_triage_ui

        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            chat_dir = out_root / "客户A"
            files_dir = chat_dir / "media" / "files"
            files_dir.mkdir(parents=True, exist_ok=True)
            exported_pdf = files_dir / "100_1_需求.pdf"
            exported_pdf.write_bytes(b"%PDF existing")

            messages = [
                {
                    "server_id": "301",
                    "time": "2026-12-01 09:00:00",
                    "sender": "客户A",
                    "type": "文件",
                    "type_code": 49,
                    "content": "[文件] 需求.pdf",
                    "media": {"kind": "file", "name": "需求.pdf", "available": True, "path": "media/files/100_1_需求.pdf"},
                },
                {
                    "server_id": "302",
                    "time": "2026-12-01 10:00:00",
                    "sender": "客户A",
                    "type": "文件",
                    "type_code": 49,
                    "content": "[文件] 需求.pdf",
                    "media": {"kind": "file", "name": "需求.pdf", "available": False, "path": None, "reason": "缓存缺失"},
                },
                {
                    "server_id": "303",
                    "time": "2026-12-01 11:00:00",
                    "sender": "客户A",
                    "type": "文件",
                    "type_code": 49,
                    "content": "[文件] 唯一文档.docx",
                    "media": {"kind": "file", "name": "唯一文档.docx", "available": False, "path": None, "reason": "缓存缺失"},
                },
                {
                    "server_id": "304",
                    "time": "2026-12-01 12:00:00",
                    "sender": "客户A",
                    "type": "图片",
                    "type_code": 3,
                    "content": "[图片]",
                    "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
                },
            ]
            _seed_chat_dir(out_root, "客户A", "客户A", messages, username="wxid_a")

            local_doc = out_root / "唯一文档原件.docx"
            local_doc.write_bytes(b"DOCX_MANUAL")

            clipboard_queue = [None, Image.new("RGB", (16, 16), color=(0, 200, 100))]
            changed_events = []

            dlg = app_triage_ui.open_triage_dialog(
                self.root,
                out_root,
                initial_chat_dir=chat_dir,
                on_changed=lambda: changed_events.append("changed"),
                file_picker=lambda: str(local_doc),
                clipboard_image_getter=lambda: clipboard_queue.pop(0),
                modal=False,
            )
            try:
                dlg.update_idletasks()
                # Verify "疑似重复" filter option exists and filters down to 302 only
                self.assertIn("疑似重复", [lbl for _, lbl in app_triage_ui.STATUS_FILTER_OPTIONS])
                dlg.status_filter_var.set("疑似重复")
                dlg.update_idletasks()
                self.assertEqual([e["msg"]["server_id"] for e in dlg.filtered_entries], ["302"])

                # Treeview status column and context panel show 疑似重复 & candidate info
                row_vals = dlg.tree.item(dlg.filtered_entries[0]["key"], "values")
                self.assertIn("疑似重复", row_vals[5])
                self.assertIn("疑似重复", dlg.get_context_text())
                self.assertIn("100_1_需求.pdf", dlg.get_context_text())

                # One-click reuse exported file
                dlg.reuse_file_btn.invoke()
                dlg.update_idletasks()
                self.assertEqual(len(changed_events), 1)
                self.assertEqual(dlg.filtered_entries, [])

                # Switch to 待处理 -> 303 (file) and 304 (image) remain
                dlg.status_filter_var.set("待处理")
                dlg.update_idletasks()
                self.assertEqual([e["msg"]["server_id"] for e in dlg.filtered_entries], ["303", "304"])

                # Select 303 -> manual file backfill via injected file_picker
                k303 = dlg.filtered_entries[0]["key"]
                dlg.tree.selection_set(k303)
                dlg.tree.focus(k303)
                dlg.tree.event_generate("<<TreeviewSelect>>")
                dlg.update_idletasks()
                dlg.manual_file_btn.invoke()
                dlg.update_idletasks()
                self.assertEqual(len(changed_events), 2)
                self.assertEqual([e["msg"]["server_id"] for e in dlg.filtered_entries], ["304"])

                # Select 304 (image): first clipboard paste gets None -> gentle warning, no crash
                k304 = dlg.filtered_entries[0]["key"]
                dlg.tree.selection_set(k304)
                dlg.tree.focus(k304)
                dlg.tree.event_generate("<<TreeviewSelect>>")
                dlg.update_idletasks()
                dlg.paste_clipboard_btn.invoke()
                dlg.update_idletasks()
                self.assertIn("剪贴板", dlg.status_var.get())
                self.assertEqual(len(dlg.filtered_entries), 1)

                # Second clipboard paste via Ctrl+V -> PIL Image saved as PNG & bound
                dlg.tree.focus_set()
                dlg._on_ctrl_v()
                dlg.update_idletasks()
                self.assertEqual(len(changed_events), 3)
                self.assertEqual(dlg.filtered_entries, [])
                self.assertFalse((chat_dir / export_range.MISSING_MEDIA_REPORT_FILENAME).exists())

                # Switch to 已处理 view -> verify 302 (已复用), 303 (已手动补齐), 304 (已手动补齐)
                dlg.status_filter_var.set("已处理")
                dlg.update_idletasks()
                self.assertEqual(len(dlg.filtered_entries), 3)

                # Undo 302 (reused) and 304 (manual clipboard) via 撤销补齐/复用
                dlg._toggle_key('["srv","302"]', force=True)
                dlg._toggle_key('["srv","304"]', force=True)
                dlg.undo_backfill_btn.invoke()
                dlg.update_idletasks()

                self.assertEqual(len(changed_events), 4)
                self.assertEqual([e["msg"]["server_id"] for e in dlg.filtered_entries], ["303"])
                # Reused source file is NEVER deleted, while manual clipboard PNG was cleaned up
                self.assertTrue(exported_pdf.is_file())
                history = export_range.list_export_history(out_root)
                rec_a = next(r for r in history if r["chat_name"] == "客户A")
                self.assertEqual(rec_a["missing_media_count"], 2)

                # Non-image entry selected -> paste_clipboard_btn is disabled & Ctrl+V warns gently
                self.assertEqual(str(dlg.paste_clipboard_btn.cget("state")), "disabled")
                dlg.tree.focus_set()
                dlg._on_ctrl_v()
                self.assertIn("仅图片类附件支持", dlg.status_var.get())

                # Ctrl+V while focused in keyword_entry must NOT intercept Entry paste
                from types import SimpleNamespace
                self.assertIsNone(dlg._on_ctrl_v(SimpleNamespace(widget=dlg.keyword_entry)))
            finally:
                if dlg.winfo_exists():
                    dlg.destroy()

    def test_clipboard_file_drop_and_non_image_graceful_handling(self):
        import app_triage_ui

        with tempfile.TemporaryDirectory() as td:
            root_dir = Path(td)
            pic = root_dir / "dropped.png"
            pic.write_bytes(b"\x89PNG\r\n\x1a\nDROPPED")
            txt = root_dir / "note.txt"
            txt.write_text("hello", encoding="utf-8")

            self.assertEqual(app_triage_ui._normalize_clipboard_image_payload([str(pic)]), b"\x89PNG\r\n\x1a\nDROPPED")
            self.assertIsNone(app_triage_ui._normalize_clipboard_image_payload([str(txt)]))
            self.assertIsNone(app_triage_ui._normalize_clipboard_image_payload(b"plain text not image"))


if __name__ == "__main__":
    unittest.main()
