# -*- coding: utf-8 -*-
import hashlib
import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import export_range


class ExportRangeTriageRuleTests(unittest.TestCase):
    def test_summarize_missing_media_excludes_ignored_and_transcribed_voices(self):
        msgs = [
            {
                "time": "2026-11-20 09:00:00",
                "sender": "客户A",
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
                "time": "2026-11-20 09:05:00",
                "sender": "客户A",
                "type": "语音",
                "type_code": 34,
                "content": "[语音]",
                "transcript": "明天下午三点开会",
                "transcript_source": "wechat",
                "media": {
                    "kind": "voice",
                    "available": False,
                    "path": None,
                    "reason": "未找到语音数据",
                },
            },
            {
                "time": "2026-11-20 09:06:00",
                "sender": "客户A",
                "type": "语音",
                "type_code": 34,
                "content": "[语音]",
                "media": {
                    "kind": "voice",
                    "available": False,
                    "path": None,
                    "reason": "未找到语音数据",
                    "transcript": "媒体级转写文本",
                },
            },
            {
                "time": "2026-11-20 09:10:00",
                "sender": "客户A",
                "type": "语音",
                "type_code": 34,
                "content": "[语音]",
                "transcript": None,
                "media": {
                    "kind": "voice",
                    "available": False,
                    "path": None,
                    "reason": "未找到语音数据",
                },
            },
            {
                "time": "2026-11-21 10:00:00",
                "sender": "客户A",
                "content": "[文件] 报价单.xlsx",
                "media": {
                    "kind": "file",
                    "available": False,
                    "path": None,
                    "reason": "缓存未找到",
                },
            },
        ]

        summary = export_range.summarize_missing_media(msgs)
        self.assertEqual(summary["total_count"], 2)
        self.assertEqual(summary["day_count"], 2)
        self.assertEqual(summary["by_kind"], {"voice": 1, "file": 1})
        self.assertEqual(summary["date_keys"], ["2026-11-20", "2026-11-21"])

    def test_classify_incremental_skips_ignored_and_transcribed_voices(self):
        index_rows = [
            {"local_id": 1, "local_type": 3, "sort_seq": 100, "server_id": 101, "create_time": 1700000001, "_db_rel": "m0"},
            {"local_id": 2, "local_type": 34, "sort_seq": 200, "server_id": 102, "create_time": 1700000002, "_db_rel": "m0"},
            {"local_id": 3, "local_type": 34, "sort_seq": 300, "server_id": 103, "create_time": 1700000003, "_db_rel": "m0"},
            {"local_id": 4, "local_type": 34, "sort_seq": 400, "server_id": 104, "create_time": 1700000004, "_db_rel": "m0"},
            {"local_id": 5, "local_type": 3, "sort_seq": 500, "server_id": 105, "create_time": 1700000005, "_db_rel": "m0"},
        ]
        existing_map = {
            ("srv", "101"): {
                "server_id": "101",
                "media": {"kind": "image", "available": False, "path": None, "triage_status": "ignored"},
            },
            ("srv", "102"): {
                "server_id": "102",
                "transcript": "已有微信转写",
                "media": {"kind": "voice", "available": False, "path": None},
            },
            ("srv", "103"): {
                "server_id": "103",
                "transcript": None,
                "media": {"kind": "voice", "available": True, "path": "media/voices/triage_manual_1.wav", "triage_status": "manual"},
            },
            ("srv", "104"): {
                "server_id": "104",
                "transcript": None,
                "media": {"kind": "voice", "available": False, "path": None},
            },
            ("srv", "105"): {
                "server_id": "105",
                "media": {"kind": "image", "available": False, "path": None},
            },
        }
        opts = {
            "images": True,
            "files": True,
            "voices": True,
            "videos": True,
            "transcribe": True,
            "retranscribe": False,
        }
        diff = export_range.classify_incremental_candidates(
            index_rows, existing_map, {"last_sort_seq": 500, "last_local_id": 5, "last_create_time": 1700000005},
            retry_media_opts=opts,
        )
        repair_ids = [r["local_id"] for r in diff["repair_rows"]]
        # 101 ignored -> skip; 102 voice with transcript -> skip; 103 manual voice w/o transcript -> repair; 104 missing voice -> repair; 105 missing image -> repair.
        self.assertEqual(repair_ids, [3, 4, 5])

        # With retranscribe=True, 102 (non-ignored voice with transcript) enters repair, while 101 (ignored) stays skipped.
        opts_retrans = dict(opts, retranscribe=True)
        diff_retrans = export_range.classify_incremental_candidates(
            index_rows, existing_map, {"last_sort_seq": 500, "last_local_id": 5, "last_create_time": 1700000005},
            retry_media_opts=opts_retrans,
        )
        self.assertEqual([r["local_id"] for r in diff_retrans["repair_rows"]], [2, 3, 4, 5])

    def test_classify_skips_empty_cached_voices_and_defers_asr_repair_when_no_new_messages(self):
        import export_range

        index_rows = [
            {"local_id": 1, "local_type": 34, "sort_seq": 100, "server_id": 201, "create_time": 1700000001, "_db_rel": "m0"},
            {"local_id": 2, "local_type": 34, "sort_seq": 200, "server_id": 202, "create_time": 1700000002, "_db_rel": "m0"},
            {"local_id": 3, "local_type": 3, "sort_seq": 300, "server_id": 203, "create_time": 1700000003, "_db_rel": "m0"},
        ]
        existing_map = {
            ("srv", "201"): {
                "server_id": "201",
                "transcript": None,
                "media": {"kind": "voice", "available": True, "path": "media/voices/100_1.wav", "voice_sha256": "sha_empty"},
            },
            ("srv", "202"): {
                "server_id": "202",
                "transcript": None,
                "media": {"kind": "voice", "available": True, "path": "media/voices/200_2.wav", "voice_sha256": "sha_uncached"},
            },
            ("srv", "203"): {
                "server_id": "203",
                "media": {"kind": "image", "available": False, "path": None},
            },
        }
        wm = {"last_sort_seq": 300, "last_local_id": 3, "last_create_time": 1700000003}
        opts_bg = {
            "images": True,
            "files": True,
            "voices": True,
            "videos": True,
            "transcribe": True,
            "retranscribe": False,
            "is_voice_empty_cached": lambda sha: sha == "sha_empty",
            "is_voice_positive_cached": lambda _sha: False,
            "skip_asr_only_repair_when_no_new": True,
        }
        # No missing_rows -> empty-cached 201 skipped, uncached ASR-only 202 deferred, missing image 203 kept
        diff_no_new = export_range.classify_incremental_candidates(
            index_rows, existing_map, wm, retry_media_opts=opts_bg,
        )
        self.assertEqual([r["local_id"] for r in diff_no_new["repair_rows"]], [3])
        self.assertEqual(diff_no_new["deferred_asr_repair_count"], 1)

        # With a new message -> 201 still skipped by negative cache, 202 enters repair along with 203
        index_with_new = index_rows + [
            {"local_id": 4, "local_type": 1, "sort_seq": 400, "server_id": 204, "create_time": 1700000004, "_db_rel": "m0"},
        ]
        diff_with_new = export_range.classify_incremental_candidates(
            index_with_new, existing_map, wm, retry_media_opts=opts_bg,
        )
        self.assertEqual([r["local_id"] for r in diff_with_new["repair_rows"]], [2, 3])
        self.assertEqual(diff_with_new["deferred_asr_repair_count"], 0)


class LedgerIOTests(unittest.TestCase):
    def test_serialize_msg_key_matches_raw_row_and_parsed_msg(self):
        import attachment_triage

        raw_srv = {"server_id": 9876543210, "sort_seq": 100, "local_id": 1, "_db_rel": "message/message_0.db"}
        parsed_srv = {"server_id": "9876543210", "sort_seq": 999, "local_id": 88, "source_db": "other"}
        self.assertEqual(
            attachment_triage.serialize_msg_key(raw_srv),
            '["srv","9876543210"]',
        )
        self.assertEqual(
            attachment_triage.serialize_msg_key(parsed_srv),
            attachment_triage.serialize_msg_key(raw_srv),
        )
        self.assertEqual(
            attachment_triage.serialize_msg_key(("srv", "9876543210")),
            '["srv","9876543210"]',
        )

        raw_local = {"server_id": 0, "sort_seq": 200, "local_id": 5, "_db_rel": "message/message_1.db"}
        parsed_local = {"server_id": None, "sort_seq": 200, "local_id": 5, "source_db": "message/message_1.db"}
        self.assertEqual(
            attachment_triage.serialize_msg_key(raw_local),
            '["local",200,5,"message/message_1.db"]',
        )
        self.assertEqual(
            attachment_triage.serialize_msg_key(parsed_local),
            attachment_triage.serialize_msg_key(raw_local),
        )

    def test_load_and_save_ledger_handles_missing_and_corrupt_files(self):
        import os
        import stat
        import attachment_triage

        with tempfile.TemporaryDirectory() as td:
            chat_dir = Path(td)
            # Missing ledger -> clean empty structure
            self.assertEqual(
                attachment_triage.load_triage_ledger(chat_dir),
                {"version": 1, "records": {}},
            )

            # Corrupt JSON -> graceful degradation
            ledger_path = chat_dir / attachment_triage.LEDGER_FILENAME
            ledger_path.write_text("{broken json!!!", encoding="utf-8")
            self.assertEqual(
                attachment_triage.load_triage_ledger(chat_dir),
                {"version": 1, "records": {}},
            )

            # Wrong schema + mixed valid/invalid records
            ledger_path.write_text(
                json.dumps({
                    "version": 1,
                    "records": {
                        '["srv","1"]': {"status": "ignored", "reason": "无用"},
                        '["srv","2"]': {"status": "unknown_status"},
                        '["srv","3"]': {"status": "manual", "path": ""},
                        '["srv","4"]': "not_a_dict",
                    },
                }),
                encoding="utf-8",
            )
            loaded = attachment_triage.load_triage_ledger(chat_dir)
            self.assertEqual(list(loaded["records"].keys()), ['["srv","1"]'])
            self.assertEqual(loaded["records"]['["srv","1"]']["reason"], "无用")

            # Save atomically even if existing file is read-only
            os.chmod(ledger_path, stat.S_IREAD)
            try:
                saved_path = attachment_triage.save_triage_ledger(
                    chat_dir,
                    {
                        "version": 1,
                        "records": {
                            '["srv","10"]': {
                                "status": "manual",
                                "reason": "",
                                "path": "media/images/triage_manual_abc_photo.png",
                                "kind": "image",
                                "filename": "photo.png",
                                "source": "manual_file",
                                "updated_at": "2026-12-10 10:00:00",
                            }
                        },
                    },
                )
            finally:
                if ledger_path.exists():
                    os.chmod(ledger_path, stat.S_IWRITE | stat.S_IREAD)
            self.assertEqual(saved_path, ledger_path)
            reloaded = attachment_triage.load_triage_ledger(chat_dir)
            self.assertIn('["srv","10"]', reloaded["records"])
            self.assertEqual(reloaded["records"]['["srv","10"]']["status"], "manual")


class ReplayTriageLedgerTests(unittest.TestCase):
    def test_replay_projects_ignored_manual_reused_and_handles_conflicts(self):
        import attachment_triage

        with tempfile.TemporaryDirectory() as td:
            chat_dir = Path(td)
            manual_img = chat_dir / "media" / "images" / "triage_manual_1_fix.png"
            manual_img.parent.mkdir(parents=True, exist_ok=True)
            manual_img.write_bytes(b"PNGDATA")

            reused_file = chat_dir / "media" / "files" / "10_1_contract.pdf"
            reused_file.parent.mkdir(parents=True, exist_ok=True)
            reused_file.write_bytes(b"PDFDATA")

            wechat_img = chat_dir / "media" / "images" / "200_2_high.jpg"
            wechat_img.write_bytes(b"WECHATJPG")

            wechat_file = chat_dir / "media" / "files" / "300_3_spec.docx"
            wechat_file.write_bytes(b"WECHATDOCX")

            ledger = {
                "version": 1,
                "records": {
                    # M1: ignored & WeChat still failed -> keep ignored
                    '["srv","1"]': {
                        "status": "ignored",
                        "reason": "重复废图",
                        "path": None,
                        "kind": "image",
                        "filename": "",
                        "source": "",
                        "updated_at": "2026-12-10 10:00:00",
                    },
                    # M2: ignored, but WeChat now succeeded -> auto-promote & remove from ledger
                    '["srv","2"]': {
                        "status": "ignored",
                        "reason": "无需补齐",
                        "path": None,
                        "kind": "image",
                        "filename": "",
                        "source": "",
                        "updated_at": "2026-12-10 10:00:00",
                    },
                    # M3: manual, and WeChat also succeeded -> manual takes precedence & is protected
                    '["srv","3"]': {
                        "status": "manual",
                        "reason": "",
                        "path": "media/images/triage_manual_1_fix.png",
                        "kind": "image",
                        "filename": "fix.png",
                        "source": "manual_clipboard",
                        "updated_at": "2026-12-10 10:00:00",
                    },
                    # M4: reused, WeChat still failed -> project reused & protect path
                    '["srv","4"]': {
                        "status": "reused",
                        "reason": "",
                        "path": "media/files/10_1_contract.pdf",
                        "kind": "file",
                        "filename": "contract.pdf",
                        "source": "reused_chat_file",
                        "updated_at": "2026-12-10 10:00:00",
                    },
                    # M5: reused, but WeChat now succeeded -> auto-promote & remove from ledger
                    '["srv","5"]': {
                        "status": "reused",
                        "reason": "",
                        "path": "media/files/10_1_contract.pdf",
                        "kind": "file",
                        "filename": "spec.docx",
                        "source": "reused_chat_file",
                        "updated_at": "2026-12-10 10:00:00",
                    },
                    # M6: manual file was deleted on disk, WeChat failed -> graceful fallback to pending & remove dead record
                    '["srv","6"]': {
                        "status": "manual",
                        "reason": "",
                        "path": "media/images/triage_manual_deleted.png",
                        "kind": "image",
                        "filename": "deleted.png",
                        "source": "manual_file",
                        "updated_at": "2026-12-10 10:00:00",
                    },
                },
            }

            messages = [
                {
                    "server_id": "1",
                    "type": "图片",
                    "content": "[图片]",
                    "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
                },
                {
                    "server_id": "2",
                    "type": "图片",
                    "content": "[图片]",
                    "media": {"kind": "image", "available": True, "path": "media/images/200_2_high.jpg", "variant": "high", "previewable": True},
                },
                {
                    "server_id": "3",
                    "type": "图片",
                    "content": "[图片]",
                    "media": {"kind": "image", "available": True, "path": "media/images/200_2_high.jpg", "variant": "thumbnail", "previewable": True},
                },
                {
                    "server_id": "4",
                    "type": "文件/链接/卡片",
                    "content": "[文件] contract.pdf",
                    "media": {"kind": "file", "available": False, "path": None, "reason": "缓存未找到"},
                },
                {
                    "server_id": "5",
                    "type": "文件/链接/卡片",
                    "content": "[文件] spec.docx",
                    "media": {"kind": "file", "available": True, "path": "media/files/300_3_spec.docx", "name": "spec.docx", "previewable": False},
                },
                {
                    "server_id": "6",
                    "type": "图片",
                    "content": "[图片]",
                    "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
                },
                # M7: stale triage projection in JSON when ledger no longer has it -> cleared to pending
                {
                    "server_id": "7",
                    "type": "图片",
                    "content": "[图片]",
                    "media": {
                        "kind": "image",
                        "available": True,
                        "path": "media/images/triage_manual_old.png",
                        "triage_status": "manual",
                        "triage_source": "manual_file",
                    },
                },
            ]

            res = attachment_triage.replay_triage_ledger(messages, ledger, chat_dir=chat_dir)
            self.assertTrue(res.ledger_changed)
            self.assertEqual(set(res.promoted_keys), {'["srv","2"]', '["srv","5"]'})
            self.assertEqual(set(res.cleared_keys), {'["srv","6"]'})
            self.assertEqual(
                res.protected_paths,
                {manual_img.resolve(), reused_file.resolve()},
            )

            by_id = {m["server_id"]: m for m in res.messages}
            # M1: ignored
            self.assertFalse(by_id["1"]["media"]["available"])
            self.assertEqual(by_id["1"]["media"]["triage_status"], "ignored")
            self.assertEqual(by_id["1"]["media"]["triage_reason"], "重复废图")
            # M2: promoted to WeChat
            self.assertTrue(by_id["2"]["media"]["available"])
            self.assertNotIn("triage_status", by_id["2"]["media"])
            self.assertEqual(by_id["2"]["media"]["path"], "media/images/200_2_high.jpg")
            # M3: manual preserved over WeChat
            self.assertTrue(by_id["3"]["media"]["available"])
            self.assertEqual(by_id["3"]["media"]["path"], "media/images/triage_manual_1_fix.png")
            self.assertEqual(by_id["3"]["media"]["triage_status"], "manual")
            self.assertEqual(by_id["3"]["media"]["triage_source"], "manual_clipboard")
            self.assertNotIn("variant", by_id["3"]["media"])
            # M4: reused projected
            self.assertTrue(by_id["4"]["media"]["available"])
            self.assertEqual(by_id["4"]["media"]["path"], "media/files/10_1_contract.pdf")
            self.assertEqual(by_id["4"]["media"]["triage_status"], "reused")
            self.assertEqual(by_id["4"]["media"]["triage_source"], "reused_chat_file")
            self.assertEqual(by_id["4"]["media"]["name"], "contract.pdf")
            # M5: reused promoted to WeChat
            self.assertTrue(by_id["5"]["media"]["available"])
            self.assertNotIn("triage_status", by_id["5"]["media"])
            self.assertEqual(by_id["5"]["media"]["path"], "media/files/300_3_spec.docx")
            # M6: externally deleted manual file -> graceful fallback to pending
            self.assertFalse(by_id["6"]["media"]["available"])
            self.assertIsNone(by_id["6"]["media"]["path"])
            self.assertNotIn("triage_status", by_id["6"]["media"])
            # M7: stale triage without ledger record -> cleared to pending
            self.assertFalse(by_id["7"]["media"]["available"])
            self.assertIsNone(by_id["7"]["media"]["path"])
            self.assertNotIn("triage_status", by_id["7"]["media"])

            # Ledger keeps only M1, M3, M4
            self.assertEqual(set(res.ledger["records"].keys()), {'["srv","1"]', '["srv","3"]', '["srv","4"]'})


class OfflineTriageSyncTests(unittest.TestCase):
    def _seed_chat_dir(
        self,
        out_root: Path,
        *,
        with_compact: bool = True,
        with_ai_parts: bool = True,
    ) -> Path:
        import export_range
        import llm_formatter

        chat_dir = out_root / "客户A"
        chat_dir.mkdir(parents=True, exist_ok=True)
        existing_pdf = chat_dir / "media" / "files" / "100_1_需求文档.pdf"
        existing_pdf.parent.mkdir(parents=True, exist_ok=True)
        existing_pdf.write_bytes(b"%PDF-1.4 sample")

        # Build enough messages so ai_parts/ splits cleanly when split_chars is small (e.g. 1200)
        messages = [
            {
                "local_id": 1,
                "server_id": "5001",
                "source_db": "message/message_0.db",
                "type": "文件/链接/卡片",
                "type_code": 49,
                "sender": "客户A",
                "time": "2026-11-20 09:00:00",
                "content": "[文件] 需求文档.pdf",
                "sort_seq": 100,
                "media": {"kind": "file", "available": True, "path": "media/files/100_1_需求文档.pdf", "name": "需求文档.pdf", "previewable": False},
            },
            {
                "local_id": 2,
                "server_id": "5002",
                "source_db": "message/message_0.db",
                "type": "图片",
                "type_code": 3,
                "sender": "客户A",
                "time": "2026-11-20 09:10:00",
                "content": "[图片]",
                "sort_seq": 200,
                "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
            },
            {
                "local_id": 3,
                "server_id": "5003",
                "source_db": "message/message_0.db",
                "type": "文件/链接/卡片",
                "type_code": 49,
                "sender": "客户A",
                "time": "2026-11-21 10:00:00",
                "content": "[文件] 需求文档.pdf",
                "sort_seq": 300,
                "media": {"kind": "file", "available": False, "path": None, "reason": "缓存未找到"},
            },
        ]
        for day_i in range(4, 15):
            messages.append({
                "local_id": day_i,
                "server_id": str(5000 + day_i),
                "source_db": "message/message_0.db",
                "type": "文本",
                "type_code": 1,
                "sender": "客户A",
                "time": f"2026-11-{day_i + 18:02d} 11:00:00" if day_i + 18 <= 30 else f"2026-12-{day_i - 12:02d} 11:00:00",
                "content": f"需求沟通详情第{day_i}条：" + ("详细功能说明内容" * 12),
                "sort_seq": day_i * 100,
                "media": None,
            })

        summary = export_range.summarize_missing_media(messages)
        export_range.write_or_cleanup_missing_media_report(chat_dir, "客户A", summary)
        export_range.save_watermark(
            out_root,
            "wxid_client",
            {
                "chat_name": "客户A",
                "last_sort_seq": 1400,
                "last_local_id": 14,
                "last_create_time": 1700001400,
                "last_time_text": "2026-12-02 11:00:00",
                "output_dir_name": "客户A",
                "message_count": len(messages),
                "missing_media_count": summary["total_count"],
                "missing_media_days": summary["day_count"],
            },
        )
        payload = {
            "exporter_version": "1.8.2",
            "chat_type": "private",
            "chat_name": "客户A",
            "export_mode": "full",
            "message_count": len(messages),
            "missing_media_count": summary["total_count"],
            "missing_media_days": summary["day_count"],
            "split_chars": 1200 if with_ai_parts else 0,
            "messages": messages,
        }
        (chat_dir / "chat_full_parsed.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8-sig",
        )
        (chat_dir / "chat_full_for_llm.txt").write_text("placeholder", encoding="utf-8-sig")
        (chat_dir / "chat_full_for_llm.md").write_text("placeholder", encoding="utf-8")
        if with_compact:
            llm_formatter.write_llm_compact_txt(messages, chat_dir / "chat_full_for_llm_compact.txt", False, "客户A", app_version="1.8.2")
        if with_ai_parts:
            target = (chat_dir / "chat_full_for_llm_compact.txt") if with_compact else (chat_dir / "chat_full_for_llm.txt")
            llm_formatter.split_text_by_date_chunks(target, 1200)
        return chat_dir

    def test_offline_ignore_and_restore_sync_all_artifacts_cleanly(self):
        import attachment_triage
        import export_range

        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            chat_dir = self._seed_chat_dir(out_root, with_compact=True, with_ai_parts=True)
            report_path = chat_dir / export_range.MISSING_MEDIA_REPORT_FILENAME
            self.assertTrue(report_path.is_file())
            self.assertTrue((chat_dir / "ai_parts" / "00_索引_发给AI先看这个.md").is_file())

            # 1. Partial ignore (only server_id 5002) -> missing drops from 2 to 1, report remains with only 5003
            res1 = attachment_triage.ignore_messages(
                chat_dir,
                [{"server_id": "5002"}],
                reason="无用",
                out_root=out_root,
            )
            self.assertEqual(res1["missing_media_count"], 1)
            self.assertEqual(res1["missing_media_days"], 1)
            self.assertTrue(report_path.is_file())
            report_text = report_path.read_text(encoding="utf-8-sig")
            self.assertIn("需求文档.pdf", report_text)
            self.assertNotIn("2026-11-20", report_text)

            wm1 = export_range.load_watermark(out_root, "wxid_client")
            self.assertEqual(wm1["missing_media_count"], 1)
            self.assertEqual(wm1["missing_media_days"], 1)

            # TXT / MD / Compact TXT keep clean placeholders without extra triage warning noise
            txt_content = (chat_dir / "chat_full_for_llm.txt").read_text(encoding="utf-8-sig")
            md_content = (chat_dir / "chat_full_for_llm.md").read_text(encoding="utf-8")
            compact_content = (chat_dir / "chat_full_for_llm_compact.txt").read_text(encoding="utf-8-sig")
            for text in (txt_content, md_content, compact_content):
                self.assertIn("[图片]", text)
                self.assertNotIn("已忽略", text)
                self.assertNotIn("无用", text)
                self.assertNotIn("triage_status", text)

            part_files = sorted((chat_dir / "ai_parts").glob("*.txt"))
            self.assertGreaterEqual(len(part_files), 2)
            combined_parts = "\n".join(p.read_text(encoding="utf-8-sig") for p in part_files)
            self.assertIn("[图片]", combined_parts)
            self.assertNotIn("已忽略", combined_parts)
            self.assertNotIn("无用", combined_parts)

            # 2. Ignore remaining item (5003) -> missing reaches 0, report auto-deleted
            res2 = attachment_triage.ignore_messages(
                chat_dir,
                [{"server_id": "5003"}],
                out_root=out_root,
            )
            self.assertEqual(res2["missing_media_count"], 0)
            self.assertEqual(res2["missing_media_days"], 0)
            self.assertFalse(report_path.exists())
            wm2 = export_range.load_watermark(out_root, "wxid_client")
            self.assertEqual(wm2["missing_media_count"], 0)

            parsed = json.loads((chat_dir / "chat_full_parsed.json").read_text(encoding="utf-8-sig"))
            by_id = {m["server_id"]: m for m in parsed["messages"]}
            self.assertEqual(by_id["5002"]["media"]["triage_status"], "ignored")
            self.assertEqual(by_id["5002"]["media"]["triage_reason"], "无用")
            self.assertEqual(by_id["5003"]["media"]["triage_status"], "ignored")
            self.assertEqual(by_id["5003"]["media"]["triage_reason"], attachment_triage.DEFAULT_IGNORE_REASON)

            # 3. Restore 5002 -> missing returns to 1, report recreated, watermark updated
            res3 = attachment_triage.restore_messages_pending(
                chat_dir,
                [{"server_id": "5002"}],
                out_root=out_root,
            )
            self.assertEqual(res3["missing_media_count"], 1)
            self.assertTrue(report_path.is_file())
            parsed3 = json.loads((chat_dir / "chat_full_parsed.json").read_text(encoding="utf-8-sig"))
            by_id3 = {m["server_id"]: m for m in parsed3["messages"]}
            self.assertFalse(by_id3["5002"]["media"]["available"])
            self.assertNotIn("triage_status", by_id3["5002"]["media"])

    def test_offline_manual_file_clipboard_and_reuse_sync_and_missing_file_fallback(self):
        import attachment_triage
        import export_range

        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            chat_dir = self._seed_chat_dir(out_root, with_compact=False, with_ai_parts=False)
            # Ensure compact and ai_parts are NOT spuriously created if they didn't exist
            self.assertFalse((chat_dir / "chat_full_for_llm_compact.txt").exists())
            self.assertFalse((chat_dir / "ai_parts").exists())

            # Reuse existing chat file for 5003
            res_reuse = attachment_triage.reuse_chat_file(
                chat_dir,
                {"server_id": "5003"},
                "media/files/100_1_需求文档.pdf",
                filename="需求文档.pdf",
                out_root=out_root,
            )
            self.assertEqual(res_reuse["missing_media_count"], 1)

            # Manual clipboard image bytes for 5002
            res_clip = attachment_triage.apply_manual_image_bytes(
                chat_dir,
                {"server_id": "5002"},
                b"\x89PNG\r\n\x1a\nfake_png_payload",
                filename="截图.png",
                out_root=out_root,
            )
            self.assertEqual(res_clip["missing_media_count"], 0)
            self.assertFalse((chat_dir / export_range.MISSING_MEDIA_REPORT_FILENAME).exists())
            self.assertFalse((chat_dir / "chat_full_for_llm_compact.txt").exists())
            self.assertFalse((chat_dir / "ai_parts").exists())

            parsed = json.loads((chat_dir / "chat_full_parsed.json").read_text(encoding="utf-8-sig"))
            by_id = {m["server_id"]: m for m in parsed["messages"]}
            img_rel = by_id["5002"]["media"]["path"]
            self.assertTrue(img_rel.startswith("media/images/triage_manual_"))
            self.assertEqual(by_id["5002"]["media"]["triage_status"], "manual")
            self.assertEqual(by_id["5002"]["media"]["triage_source"], "manual_clipboard")
            self.assertTrue((chat_dir / img_rel).is_file())

            md_text = (chat_dir / "chat_full_for_llm.md").read_text(encoding="utf-8")
            txt_text = (chat_dir / "chat_full_for_llm.txt").read_text(encoding="utf-8-sig")
            import llm_formatter
            self.assertIn(llm_formatter.markdown_href(img_rel), md_text)
            self.assertIn(img_rel, txt_text)
            self.assertIn("media/files/100_1_%E9%9C%80%E6%B1%82%E6%96%87%E6%A1%A3.pdf", md_text)

            # Also verify apply_manual_file copies a local file to managed path and syncs
            local_doc = out_root / "外部附件.txt"
            local_doc.write_text("hello manual file", encoding="utf-8")
            attachment_triage.apply_manual_file(
                chat_dir,
                {"server_id": "5003"},
                local_doc,
                out_root=out_root,
            )
            parsed_manual = json.loads((chat_dir / "chat_full_parsed.json").read_text(encoding="utf-8-sig"))
            manual_doc_rel = {m["server_id"]: m for m in parsed_manual["messages"]}["5003"]["media"]["path"]
            self.assertTrue(manual_doc_rel.startswith("media/files/triage_manual_"))
            self.assertEqual((chat_dir / manual_doc_rel).read_text(encoding="utf-8"), "hello manual file")

            # Delete manual image externally -> offline sync degrades gracefully back to pending
            (chat_dir / img_rel).unlink()
            res_sync = attachment_triage.sync_chat_export_artifacts(chat_dir, out_root=out_root)
            self.assertEqual(res_sync["missing_media_count"], 1)
            self.assertTrue((chat_dir / export_range.MISSING_MEDIA_REPORT_FILENAME).is_file())
            ledger = attachment_triage.load_triage_ledger(chat_dir)
            self.assertNotIn('["srv","5002"]', ledger["records"])
            self.assertIn('["srv","5003"]', ledger["records"])

    def test_replacing_manual_entry_cleans_up_unreferenced_old_managed_file(self):
        import attachment_triage

        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            chat_dir = self._seed_chat_dir(out_root, with_compact=False, with_ai_parts=False)

            doc_a = out_root / "doc_a.txt"
            doc_b = out_root / "doc_b.txt"
            doc_a.write_text("v1", encoding="utf-8")
            doc_b.write_text("v2", encoding="utf-8")

            # 1. Replace manual file -> old triage_manual_* file deleted
            attachment_triage.apply_manual_file(chat_dir, {"server_id": "5003"}, doc_a, out_root=out_root)
            rec_a = attachment_triage.load_triage_ledger(chat_dir)["records"]['["srv","5003"]']
            path_a = chat_dir / rec_a["path"]
            self.assertTrue(path_a.is_file())

            attachment_triage.apply_manual_file(chat_dir, {"server_id": "5003"}, doc_b, out_root=out_root)
            rec_b = attachment_triage.load_triage_ledger(chat_dir)["records"]['["srv","5003"]']
            path_b = chat_dir / rec_b["path"]
            self.assertTrue(path_b.is_file())
            self.assertNotEqual(path_a, path_b)
            self.assertFalse(path_a.exists())

            # 2. Replace manual clipboard image -> old triage_manual_* image deleted
            attachment_triage.apply_manual_image_bytes(
                chat_dir, {"server_id": "5002"}, b"\x89PNG\r\n\x1a\nfirst", out_root=out_root
            )
            rec_img1 = attachment_triage.load_triage_ledger(chat_dir)["records"]['["srv","5002"]']
            img_path1 = chat_dir / rec_img1["path"]
            self.assertTrue(img_path1.is_file())

            attachment_triage.apply_manual_image_bytes(
                chat_dir, {"server_id": "5002"}, b"\x89PNG\r\n\x1a\nsecond", out_root=out_root
            )
            rec_img2 = attachment_triage.load_triage_ledger(chat_dir)["records"]['["srv","5002"]']
            img_path2 = chat_dir / rec_img2["path"]
            self.assertTrue(img_path2.is_file())
            self.assertFalse(img_path1.exists())

            # 3. Shared reference guard: if another record still references img_path2, replacing 5002 keeps img_path2
            attachment_triage.set_triage_record(
                chat_dir,
                {"server_id": "5009"},
                status="manual",
                path=rec_img2["path"],
                kind="image",
                filename="shared.png",
            )
            attachment_triage.apply_manual_image_bytes(
                chat_dir, {"server_id": "5002"}, b"\x89PNG\r\n\x1a\nthird", out_root=out_root
            )
            self.assertTrue(img_path2.is_file())

    def test_shared_image_validation_and_coercion_helpers(self):
        import io
        from PIL import Image
        import attachment_triage

        self.assertFalse(attachment_triage.is_valid_image_bytes(b""))
        self.assertFalse(attachment_triage.is_valid_image_bytes(b"plain text not an image"))
        self.assertTrue(attachment_triage.is_valid_image_bytes(b"\x89PNG\r\n\x1a\nfake"))
        self.assertTrue(attachment_triage.is_valid_image_bytes(b"\xff\xd8\xff\xe0fake"))

        buf = io.BytesIO()
        Image.new("RGB", (4, 4), (10, 20, 30)).save(buf, format="BMP")
        bmp_bytes = buf.getvalue()
        self.assertTrue(attachment_triage.is_valid_image_bytes(bmp_bytes))
        coerced, converted = attachment_triage.coerce_image_to_png_bytes(bmp_bytes)
        self.assertTrue(converted)
        self.assertTrue(coerced.startswith(b"\x89PNG\r\n\x1a\n"))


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
            "_triage_exporter_core",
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
        return sqlite3.connect(
            self.msg_db_path.as_uri() + "?mode=ro",
            uri=True,
        )

    def _nickname_index(self):
        return dict(self.nicks)

    def get_self_info(self):
        return {"username": self.self_username}


class ExporterCoreTriageIntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "exports"
        self.msg_db = self.root / "message_0.db"
        self.contact = {"username": "wxid_client", "name": "客户A", "is_group": False}

    def _ts(self, y, m, d, hh=10, mm=0, ss=0):
        return int(datetime(y, m, d, hh, mm, ss).timestamp())

    def test_incremental_skips_ignored_and_transcribed_voice_and_full_auto_promotes(self):
        import attachment_triage

        core = _load_core(media_downloader_mock=Mock(return_value=Mock()))
        msgs = [
            {"local_id": 1, "local_type": 3, "sort_seq": 100, "server_id": 8001, "create_time": self._ts(2026, 11, 20, 9), "message_content": "<img/>"},
            {"local_id": 2, "local_type": 49, "sort_seq": 200, "server_id": 8002, "create_time": self._ts(2026, 11, 20, 10), "message_content": "<appmsg><title>已有.pdf</title><type>6</type></appmsg>"},
            {"local_id": 3, "local_type": 49, "sort_seq": 300, "server_id": 8003, "create_time": self._ts(2026, 11, 21, 10), "message_content": "<appmsg><title>缺失.pdf</title><type>6</type></appmsg>"},
            {"local_id": 4, "local_type": 34, "sort_seq": 400, "server_id": 8004, "create_time": self._ts(2026, 11, 21, 11), "message_content": "<msg><voicemsg voicetrans=\"微信转写内容\"/></msg>"},
        ]
        _create_message_db(self.msg_db, "wxid_client", msgs)
        db = _FakeDB(self.msg_db)

        def initial_copy_file(_md, row, _content, _idx, file_dir):
            if row["server_id"] == 8002:
                file_dir.mkdir(parents=True, exist_ok=True)
                p = file_dir / "200_2_已有.pdf"
                p.write_bytes(b"%PDF-1.4 existing")
                return {"kind": "file", "path": str(p), "name": "已有.pdf", "previewable": False}, None
            return None, "缓存未找到"

        with (
            patch.object(core, "_index_image_files", return_value={}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, None)),
            patch.object(core, "_write_image_from_row", return_value=(None, "未下载原图")),
            patch.object(core, "_index_local_files", return_value={"count": 1}),
            patch.object(core, "_copy_file_from_row", side_effect=initial_copy_file),
            patch.object(core, "_write_voice_from_row", return_value=(None, "未找到语音", "微信转写内容")),
        ):
            res1 = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_images=True,
                export_files=True,
                export_voices=True,
            )

        # Voice 8004 has transcript so only 8001 (image) and 8003 (file) count as missing.
        self.assertEqual(res1["missing_media_count"], 2)
        chat_dir = Path(res1["output_dir"])

        # Offline ignore 8001 + reuse 8003 -> missing drops to 0.
        attachment_triage.ignore_messages(chat_dir, [{"server_id": "8001"}], reason="无用", out_root=self.out)
        attachment_triage.reuse_chat_file(chat_dir, {"server_id": "8003"}, "media/files/200_2_已有.pdf", filename="已有.pdf", out_root=self.out)

        # Incremental run must NOT retry ignored 8001 or voice-with-transcript 8004,
        # while probing reused 8003 must not trigger a false overwrite when WeChat still lacks it.
        with (
            patch.object(core, "_index_image_files", return_value={}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, None)),
            patch.object(core, "_write_image_from_row", side_effect=AssertionError("ignored image must not be retried")),
            patch.object(core, "_index_local_files", return_value={"count": 0}),
            patch.object(core, "_copy_file_from_row", return_value=(None, "缓存未找到")),
            patch.object(core, "_write_voice_from_row", side_effect=AssertionError("transcribed voice must not be retried")),
        ):
            res_inc = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_images=True,
                export_files=True,
                export_voices=True,
                transcribe_voices=False,
                incremental=True,
            )
        self.assertTrue(res_inc["no_new_messages"])
        self.assertEqual(res_inc["missing_media_count"], 0)

        # Now WeChat cache downloads 8001 and 8003 -> full overwrite export auto-promotes & removes them from ledger.
        def repaired_img(_db, _md, _row, _u, _idx, img_dir, _keys):
            img_dir.mkdir(parents=True, exist_ok=True)
            p = img_dir / "100_1_high.jpg"
            p.write_bytes(b"\xff\xd8\xffwechat")
            return {"kind": "image", "path": str(p), "variant": "high", "previewable": True}, None

        def repaired_file(_md, row, _content, _idx, file_dir):
            file_dir.mkdir(parents=True, exist_ok=True)
            if row["server_id"] == 8002:
                p = file_dir / "200_2_已有.pdf"
                p.write_bytes(b"%PDF-1.4 existing")
                return {"kind": "file", "path": str(p), "name": "已有.pdf", "previewable": False}, None
            p = file_dir / "300_3_缺失.pdf"
            p.write_bytes(b"%PDF-1.4 wechat_new")
            return {"kind": "file", "path": str(p), "name": "缺失.pdf", "previewable": False}, None

        with (
            patch.object(core, "_index_image_files", return_value={}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, None)),
            patch.object(core, "_write_image_from_row", side_effect=repaired_img),
            patch.object(core, "_index_local_files", return_value={"count": 2}),
            patch.object(core, "_copy_file_from_row", side_effect=repaired_file),
            patch.object(core, "_write_voice_from_row", return_value=(None, "未找到语音", "微信转写内容")),
        ):
            res_full = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_images=True,
                export_files=True,
                export_voices=True,
                incremental=False,
            )

        self.assertEqual(res_full["missing_media_count"], 0)
        ledger_after = attachment_triage.load_triage_ledger(chat_dir)
        self.assertEqual(ledger_after["records"], {})
        data_after = json.loads(Path(res_full["json"]).read_text(encoding="utf-8-sig"))
        by_id = {str(m["server_id"]): m for m in data_after["messages"]}
        self.assertTrue(by_id["8001"]["media"]["available"])
        self.assertNotIn("triage_status", by_id["8001"]["media"])
        self.assertEqual(by_id["8003"]["media"]["path"], "media/files/300_3_缺失.pdf")
        self.assertNotIn("triage_status", by_id["8003"]["media"])

    def test_full_overwrite_protects_manual_and_ledger_and_handles_deleted_manual(self):
        import attachment_triage

        core = _load_core(media_downloader_mock=Mock(return_value=Mock()))
        msgs = [
            {"local_id": 1, "local_type": 3, "sort_seq": 100, "server_id": 9001, "create_time": self._ts(2026, 11, 20, 9), "message_content": "<img/>"},
            {"local_id": 2, "local_type": 49, "sort_seq": 200, "server_id": 9002, "create_time": self._ts(2026, 11, 20, 10), "message_content": "<appmsg><title>基础.pdf</title><type>6</type></appmsg>"},
            {"local_id": 3, "local_type": 49, "sort_seq": 300, "server_id": 9003, "create_time": self._ts(2026, 11, 21, 10), "message_content": "<appmsg><title>复用.pdf</title><type>6</type></appmsg>"},
        ]
        _create_message_db(self.msg_db, "wxid_client", msgs)
        db = _FakeDB(self.msg_db)

        def copy_file(_md, row, _content, _idx, file_dir):
            if row["server_id"] == 9002:
                file_dir.mkdir(parents=True, exist_ok=True)
                p = file_dir / "200_2_基础.pdf"
                p.write_bytes(b"%PDF base")
                return {"kind": "file", "path": str(p), "name": "基础.pdf", "previewable": False}, None
            return None, "缓存未找到"

        with (
            patch.object(core, "_index_image_files", return_value={}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, None)),
            patch.object(core, "_write_image_from_row", return_value=(None, "未下载原图")),
            patch.object(core, "_index_local_files", return_value={"count": 1}),
            patch.object(core, "_copy_file_from_row", side_effect=copy_file),
        ):
            res1 = core._export_chat_impl(
                out_root=self.out, db=db, contact=self.contact, export_images=True, export_files=True
            )

        chat_dir = Path(res1["output_dir"])
        local_img = self.root / "manual_pic.png"
        local_img.write_bytes(b"\x89PNG\r\n\x1a\nmanual_bytes")
        attachment_triage.apply_manual_file(chat_dir, {"server_id": "9001"}, local_img, kind="image", out_root=self.out)
        attachment_triage.reuse_chat_file(chat_dir, {"server_id": "9003"}, "media/files/200_2_基础.pdf", filename="基础.pdf", out_root=self.out)

        ledger_before = attachment_triage.load_triage_ledger(chat_dir)
        manual_rel = ledger_before["records"]['["srv","9001"]']["path"]
        manual_abs = chat_dir / manual_rel
        self.assertTrue(manual_abs.is_file())

        # Create an orphan file that SHOULD be cleaned up by full overwrite
        orphan = chat_dir / "media" / "images" / "999_9_orphan.jpg"
        orphan.write_bytes(b"orphan")

        # Even if WeChat now returns an image for 9001, manual must stay protected and orphan must be deleted
        def wechat_img(_db, _md, _row, _u, _idx, img_dir, _keys):
            img_dir.mkdir(parents=True, exist_ok=True)
            p = img_dir / "100_1_high.jpg"
            p.write_bytes(b"\xff\xd8\xffwechat_new")
            return {"kind": "image", "path": str(p), "variant": "high", "previewable": True}, None

        with (
            patch.object(core, "_index_image_files", return_value={}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, None)),
            patch.object(core, "_write_image_from_row", side_effect=wechat_img),
            patch.object(core, "_index_local_files", return_value={"count": 1}),
            patch.object(core, "_copy_file_from_row", side_effect=copy_file),
        ):
            res2 = core._export_chat_impl(
                out_root=self.out, db=db, contact=self.contact, export_images=True, export_files=True, incremental=False
            )

        self.assertTrue((chat_dir / attachment_triage.LEDGER_FILENAME).is_file())
        self.assertTrue(manual_abs.is_file())
        self.assertFalse(orphan.exists())
        self.assertFalse((chat_dir / "media" / "images" / "100_1_high.jpg").exists())
        parsed2 = json.loads(Path(res2["json"]).read_text(encoding="utf-8-sig"))
        by_id2 = {str(m["server_id"]): m for m in parsed2["messages"]}
        self.assertEqual(by_id2["9001"]["media"]["path"], manual_rel)
        self.assertEqual(by_id2["9001"]["media"]["triage_status"], "manual")
        self.assertEqual(by_id2["9003"]["media"]["triage_status"], "reused")

        # Externally delete manual file -> full export degrades 9001 cleanly to pending without crashing
        manual_abs.unlink()
        with (
            patch.object(core, "_index_image_files", return_value={}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, None)),
            patch.object(core, "_write_image_from_row", return_value=(None, "未下载原图")),
            patch.object(core, "_index_local_files", return_value={"count": 1}),
            patch.object(core, "_copy_file_from_row", side_effect=copy_file),
        ):
            res3 = core._export_chat_impl(
                out_root=self.out, db=db, contact=self.contact, export_images=True, export_files=True, incremental=False
            )
        self.assertEqual(res3["missing_media_count"], 1)
        ledger3 = attachment_triage.load_triage_ledger(chat_dir)
        self.assertNotIn('["srv","9001"]', ledger3["records"])
        self.assertIn('["srv","9003"]', ledger3["records"])

    def test_manual_voice_backfill_transcribes_on_incremental_export(self):
        import attachment_triage

        core = _load_core(media_downloader_mock=Mock(return_value=Mock()))
        msgs = [
            {"local_id": 1, "local_type": 34, "sort_seq": 100, "server_id": 7001, "create_time": self._ts(2026, 11, 20, 9), "message_content": ""},
            {"local_id": 2, "local_type": 34, "sort_seq": 200, "server_id": 7002, "create_time": self._ts(2026, 11, 20, 10), "message_content": ""},
        ]
        _create_message_db(self.msg_db, "wxid_client", msgs)
        db = _FakeDB(self.msg_db)

        with (
            patch.object(core, "_write_voice_from_row", return_value=(None, "未找到语音数据", "")),
        ):
            res1 = core._export_chat_impl(
                out_root=self.out, db=db, contact=self.contact, export_voices=True, transcribe_voices=False
            )
        self.assertEqual(res1["missing_media_count"], 2)
        chat_dir = Path(res1["output_dir"])

        src_wav = self.root / "voice1.wav"
        src_wav.write_bytes(b"RIFF" + b"\x00" * 64)
        src_mp3 = self.root / "voice2.mp3"
        src_mp3.write_bytes(b"ID3" + b"\x00" * 64)

        attachment_triage.apply_manual_file(chat_dir, {"server_id": "7001"}, src_wav, kind="voice", out_root=self.out)
        attachment_triage.apply_manual_file(chat_dir, {"server_id": "7002"}, src_mp3, kind="voice", out_root=self.out)

        def fake_convert(src_p: Path, dst_wav: Path):
            dst_wav.write_bytes(b"RIFF" + b"\x01" * 64)
            return True, None

        def fake_transcribe(_rec, wav_path: Path):
            if "voice1" in wav_path.name:
                return "手工语音WAV转写", None
            return "手工语音MP3转写", None

        with (
            patch.object(core, "_write_voice_from_row", return_value=(None, "未找到语音数据", "")),
            patch.object(core, "_convert_audio_to_wav", side_effect=fake_convert),
            patch.object(core, "local_asr_status", return_value=(True, "")),
            patch.object(core, "_create_local_asr_recognizer", return_value=object()),
            patch.object(core, "_load_asr_cache", return_value=(self.root / "asr_cache.json", {})),
            patch.object(core, "_transcribe_wav_local", side_effect=fake_transcribe),
        ):
            res2 = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_voices=True,
                transcribe_voices=True,
                asr_model="qwen3_asr",
                incremental=True,
            )

        self.assertFalse(res2["no_new_messages"])
        self.assertEqual(res2["repaired_media_count"], 2)
        self.assertEqual(res2["missing_media_count"], 0)
        parsed2 = json.loads(Path(res1["json"]).read_text(encoding="utf-8-sig"))
        by_id = {str(m["server_id"]): m for m in parsed2["messages"]}
        self.assertEqual(by_id["7001"]["transcript"], "手工语音WAV转写")
        self.assertEqual(by_id["7001"]["media"]["triage_status"], "manual")
        self.assertTrue(by_id["7001"]["media"]["path"].startswith("media/voices/triage_manual_"))
        self.assertEqual(by_id["7002"]["transcript"], "手工语音MP3转写")
        self.assertEqual(by_id["7002"]["media"]["triage_status"], "manual")
        self.assertTrue(by_id["7002"]["media"]["path"].endswith(".mp3"))
        txt2 = Path(res1["txt"]).read_text(encoding="utf-8-sig")
        self.assertIn("手工语音WAV转写", txt2)
        self.assertIn("手工语音MP3转写", txt2)

        # Next incremental run must be a clean no-op
        with (
            patch.object(core, "_write_voice_from_row", side_effect=AssertionError("already transcribed manual voice must not retry")),
        ):
            res3 = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_voices=True,
                transcribe_voices=True,
                asr_model="qwen3_asr",
                incremental=True,
            )
        self.assertTrue(res3["no_new_messages"])


class TriageViewModelTests(unittest.TestCase):
    def _write_chat(self, out_root: Path, dir_name: str, chat_name: str, messages: list[dict], *, is_group: bool = False) -> Path:
        cdir = out_root / dir_name
        cdir.mkdir(parents=True, exist_ok=True)
        payload = {
            "chat_name": chat_name,
            "chat_type": "group" if is_group else "private",
            "message_count": len(messages),
            "messages": messages,
        }
        (cdir / "chat_full_parsed.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8-sig",
        )
        return cdir

    def test_list_triage_chats_filters_and_counts_accurately(self):
        import attachment_triage

        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            self.assertEqual(attachment_triage.list_triage_chats(out_root / "missing"), [])

            # Chat A: 1 pending image + 1 voice with transcript (exempt) -> pending=1
            self._write_chat(
                out_root,
                "客户A",
                "客户A",
                [
                    {
                        "server_id": "101",
                        "time": "2026-12-01 10:00:00",
                        "sender": "客户A",
                        "type": "图片",
                        "type_code": 3,
                        "content": "[图片]",
                        "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
                    },
                    {
                        "server_id": "102",
                        "time": "2026-12-01 10:01:00",
                        "sender": "客户A",
                        "type": "语音",
                        "type_code": 34,
                        "content": "[语音]",
                        "transcript": "转写已存在",
                        "media": {"kind": "voice", "available": False, "path": None, "reason": "未找到语音数据"},
                    },
                ],
            )

            # Chat B: 0 pending, but has 1 ignored record -> included with pending=0, triage_record_count=1
            chat_b = self._write_chat(
                out_root,
                "产品群",
                "产品群",
                [
                    {
                        "server_id": "201",
                        "time": "2026-12-02 11:00:00",
                        "sender": "张三",
                        "type": "文件",
                        "type_code": 49,
                        "content": "[文件] 报价.pdf",
                        "media": {"kind": "file", "name": "报价.pdf", "available": False, "path": None, "reason": "缓存缺失"},
                    }
                ],
                is_group=True,
            )
            attachment_triage.save_triage_ledger(
                chat_b,
                {
                    "version": 1,
                    "records": {
                        '["srv","201"]': {
                            "status": "ignored",
                            "reason": "重复",
                            "path": None,
                            "kind": "file",
                            "filename": "报价.pdf",
                            "source": "",
                            "updated_at": "2026-12-02 12:00:00",
                        }
                    },
                },
            )

            # Chat C: completely clean -> excluded
            self._write_chat(
                out_root,
                "干净好友",
                "干净好友",
                [
                    {
                        "server_id": "301",
                        "time": "2026-12-03 09:00:00",
                        "sender": "干净好友",
                        "type": "文本",
                        "type_code": 1,
                        "content": "你好",
                    }
                ],
            )

            # Corrupt dir & non-chat dir -> ignored gracefully
            (out_root / "broken").mkdir()
            (out_root / "broken" / "chat_full_parsed.json").write_text("{bad", encoding="utf-8")

            export_range.save_watermark(
                out_root,
                "wxid_client_a",
                {"chat_name": "客户A", "output_dir_name": "客户A"},
            )

            chats = attachment_triage.list_triage_chats(out_root)
            self.assertEqual([c["chat_name"] for c in chats], ["客户A", "产品群"])
            self.assertEqual(chats[0]["username"], "wxid_client_a")
            self.assertEqual(chats[0]["pending_count"], 1)
            self.assertEqual(chats[0]["triage_record_count"], 0)
            self.assertFalse(chats[0]["is_group"])
            self.assertEqual(chats[1]["pending_count"], 0)
            self.assertEqual(chats[1]["triage_record_count"], 1)
            self.assertEqual(chats[1]["ignored_count"], 1)
            self.assertTrue(chats[1]["is_group"])

    def test_build_triage_entries_includes_context_boundaries_and_statuses(self):
        import attachment_triage

        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            chat_dir = self._write_chat(
                out_root,
                "项目群",
                "项目群",
                [
                    {
                        "server_id": "1",
                        "time": "2026-12-01 09:00:00",
                        "sender": "张三",
                        "type": "图片",
                        "type_code": 3,
                        "content": "[图片]",
                        "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
                    },
                    {
                        "server_id": "2",
                        "time": "2026-12-01 09:01:00",
                        "sender": "李四",
                        "type": "文本",
                        "type_code": 1,
                        "content": "这张图是什么",
                    },
                    {
                        "server_id": "3",
                        "time": "2026-12-01 09:02:00",
                        "sender": "张三",
                        "type": "语音",
                        "type_code": 34,
                        "content": "[语音]",
                        "transcript": "是昨天的截图",
                        "media": {"kind": "voice", "available": False, "path": None, "reason": "未找到语音数据"},
                    },
                    {
                        "server_id": "4",
                        "time": "2026-12-01 09:03:00",
                        "sender": "王五",
                        "type": "视频号",
                        "type_code": 49,
                        "content": "[视频号] 分享",
                        "media": {"kind": "video", "available": False, "path": None, "source": "finder_feed"},
                    },
                    {
                        "server_id": "5",
                        "time": "2026-12-02 10:00:00",
                        "sender": "李四",
                        "type": "文件",
                        "type_code": 49,
                        "content": "[文件] 方案.docx",
                        "media": {"kind": "file", "name": "方案.docx", "available": False, "path": None, "reason": "缓存未找到"},
                    },
                    {
                        "server_id": "6",
                        "time": "2026-12-02 10:05:00",
                        "sender": "张三",
                        "type": "图片",
                        "type_code": 3,
                        "content": "[图片]",
                        "media": {"kind": "image", "available": False, "path": None, "reason": "未下载原图"},
                    },
                    {
                        "server_id": "7",
                        "time": "2026-12-02 10:10:00",
                        "sender": "王五",
                        "type": "视频",
                        "type_code": 43,
                        "content": "[视频]",
                        "media": {"kind": "video", "available": False, "path": None, "reason": "视频未下载"},
                    },
                ],
                is_group=True,
            )
            manual_img = chat_dir / "media" / "images" / "triage_manual_x_clip.png"
            manual_img.parent.mkdir(parents=True, exist_ok=True)
            manual_img.write_bytes(b"\x89PNG\r\n\x1a\n")

            attachment_triage.save_triage_ledger(
                chat_dir,
                {
                    "version": 1,
                    "records": {
                        '["srv","5"]': {
                            "status": "ignored",
                            "reason": "重复",
                            "path": None,
                            "kind": "file",
                            "filename": "方案.docx",
                            "source": "",
                            "updated_at": "2026-12-02 11:00:00",
                        },
                        '["srv","6"]': {
                            "status": "manual",
                            "reason": "",
                            "path": "media/images/triage_manual_x_clip.png",
                            "kind": "image",
                            "filename": "clip.png",
                            "source": "manual_clipboard",
                            "updated_at": "2026-12-02 11:05:00",
                        },
                    },
                },
            )

            view = attachment_triage.build_triage_entries(chat_dir, context_window=3)
            self.assertEqual(view["chat_name"], "项目群")
            self.assertEqual(view["pending_count"], 2)
            self.assertEqual(view["counts"], {"pending": 2, "ignored": 1, "manual": 1, "reused": 0, "total": 4})

            entries = view["entries"]
            self.assertEqual([e["msg_index"] for e in entries], [0, 4, 5, 6])

            # Boundary start entry (msg_index=0)
            e0 = entries[0]
            self.assertEqual(e0["key"], '["srv","1"]')
            self.assertEqual(e0["date"], "2026-12-01")
            self.assertEqual(e0["kind"], "image")
            self.assertEqual(e0["kind_label"], "图片")
            self.assertEqual(e0["triage_status"], "pending")
            self.assertEqual(e0["before_context"], [])
            self.assertEqual([c["msg_index"] for c in e0["after_context"]], [1, 2, 3])
            self.assertIn("是昨天的截图", e0["after_context"][1]["display"])

            # Ignored file entry (msg_index=4)
            e4 = entries[1]
            self.assertEqual(e4["kind"], "file")
            self.assertEqual(e4["filename"], "方案.docx")
            self.assertEqual(e4["triage_status"], "ignored")
            self.assertEqual(e4["triage_reason"], "重复")
            self.assertEqual([c["msg_index"] for c in e4["before_context"]], [1, 2, 3])
            self.assertEqual([c["msg_index"] for c in e4["after_context"]], [5, 6])

            # Manual image entry (msg_index=5)
            e5 = entries[2]
            self.assertEqual(e5["triage_status"], "manual")
            self.assertEqual(e5["triage_source"], "manual_clipboard")
            self.assertEqual(e5["media_path"], "media/images/triage_manual_x_clip.png")

            # Boundary end entry (msg_index=6)
            e6 = entries[3]
            self.assertEqual(e6["kind"], "video")
            self.assertEqual(e6["triage_status"], "pending")
            self.assertEqual([c["msg_index"] for c in e6["before_context"]], [3, 4, 5])
            self.assertEqual(e6["after_context"], [])


if __name__ == "__main__":
    unittest.main()
