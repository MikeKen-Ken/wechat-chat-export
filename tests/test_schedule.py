# -*- coding: utf-8 -*-
import importlib.util
import json
import os
import sqlite3
import stat
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app_config
import scheduler


def _load_core_for_schedule():
    wechatauto = ModuleType("wechatauto")
    wechatauto.WeChatDB = Mock(side_effect=AssertionError("Real WeChatDB must be mocked"))
    wechatauto.MediaDownloader = Mock(side_effect=AssertionError("MediaDownloader must be mocked"))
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
            "_sched_test_exporter_core",
            ROOT / "exporter_core.py",
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


class SchedulerUnitTests(unittest.TestCase):
    def test_validate_time_hhmm_normalizes_and_rejects_invalid(self):
        self.assertEqual(scheduler.validate_time_hhmm("9:5"), "09:05")
        self.assertEqual(scheduler.validate_time_hhmm("22：30"), "22:30")
        self.assertEqual(scheduler.validate_time_hhmm("00:00"), "00:00")
        self.assertEqual(scheduler.validate_time_hhmm("23:59"), "23:59")
        for bad in ("", "24:00", "12:60", "ab:cd", "1230"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    scheduler.validate_time_hhmm(bad)

    def test_load_and_save_schedule_roundtrip_dedup_readonly_and_extra_keys(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "schedule.json"
            cfg.write_text(json.dumps({"future_flag": "keep_v2"}), encoding="utf-8")
            os.chmod(cfg, stat.S_IREAD)
            try:
                scheduler.save_schedule({
                    "enabled": True,
                    "time": "8:5",
                    "catch_up": False,
                    "chats": [
                        {"name": "布老师", "username": "wxid_bu", "is_group": False},
                        {"name": "布老师(改备注)", "username": "wxid_bu", "is_group": False},
                        {"name": "需求群", "username": "12345@chatroom", "is_group": False},
                        {"name": "", "username": ""},
                    ],
                    "last_run_at": "2026-12-04 22:00:00",
                    "last_status": "ok",
                    "last_summary": "完成",
                }, path=cfg)

                loaded = scheduler.load_schedule(path=cfg)
                self.assertTrue(loaded["enabled"])
                self.assertEqual(loaded["time"], "08:05")
                self.assertFalse(loaded["catch_up"])
                self.assertEqual(loaded["future_flag"], "keep_v2")
                self.assertEqual(len(loaded["chats"]), 2)
                self.assertEqual(loaded["chats"][0]["name"], "布老师")
                self.assertTrue(loaded["chats"][1]["is_group"])
            finally:
                if cfg.exists():
                    os.chmod(cfg, stat.S_IWRITE | stat.S_IREAD)

    def test_build_task_xml_is_valid_and_escapes_special_chars(self):
        xml_str = scheduler.build_task_xml(
            "21:45",
            r"C:\Apps & Tools\WeChat<Export>.exe",
            "--run-scheduled",
            catch_up=True,
            working_dir=r"C:\Apps & Tools",
        )
        root = ET.fromstring(xml_str.encode("utf-16"))
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        start_b = root.find(".//t:CalendarTrigger/t:StartBoundary", ns)
        self.assertIsNotNone(start_b)
        self.assertTrue(start_b.text.endswith("T21:45:00"))
        self.assertEqual(root.find(".//t:RunLevel", ns).text, "LeastPrivilege")
        self.assertEqual(root.find(".//t:MultipleInstancesPolicy", ns).text, "IgnoreNew")
        self.assertEqual(root.find(".//t:StartWhenAvailable", ns).text, "true")
        self.assertEqual(root.find(".//t:Exec/t:Command", ns).text, r"C:\Apps & Tools\WeChat<Export>.exe")
        self.assertEqual(root.find(".//t:Exec/t:Arguments", ns).text, "--run-scheduled")

    def test_register_and_unregister_windows_task_calls_schtasks(self):
        ok_proc = Mock(returncode=0, stdout="SUCCESS", stderr="")
        with patch.object(scheduler.subprocess, "run", return_value=ok_proc) as run_mock:
            ok, msg = scheduler.register_windows_task("22:15", catch_up=False, task_name="TestTask")
        self.assertTrue(ok)
        self.assertIn("SUCCESS", msg)
        cmd = run_mock.call_args[0][0]
        self.assertEqual(cmd[:4], ["schtasks", "/Create", "/TN", "TestTask"])

        missing_proc = Mock(returncode=1, stdout="", stderr="ERROR: The system cannot find the file specified.")
        with patch.object(scheduler.subprocess, "run", return_value=missing_proc):
            ok2, msg2 = scheduler.unregister_windows_task(task_name="TestTask")
        self.assertTrue(ok2)
        self.assertIn("已处于关闭状态", msg2)

    def test_export_selected_chats_shares_gpu_isolates_errors_and_closes(self):
        core = _load_core_for_schedule()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            msg_db = root / "message_0.db"
            conn = sqlite3.connect(msg_db)
            conn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
            conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'wxid_self')")
            conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (2, 'wxid_bu')")
            conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (3, 'grp_1@chatroom')")
            import hashlib
            for idx, uname in enumerate(("wxid_bu", "grp_1@chatroom"), 1):
                md5hex = hashlib.md5(uname.encode("utf-8")).hexdigest()
                conn.execute(
                    f'CREATE TABLE "Msg_{md5hex}" ('
                    "local_id INTEGER, local_type INTEGER, server_id INTEGER, "
                    "real_sender_id INTEGER, create_time INTEGER, message_content TEXT, "
                    "source TEXT, compress_content BLOB, packed_info_data BLOB, sort_seq INTEGER)"
                )
                conn.execute(
                    f'INSERT INTO "Msg_{md5hex}" VALUES (1, 34, ?, ?, ?, "", NULL, NULL, NULL, 100)',
                    (100 + idx, idx + 1, 1700000000 + idx),
                )
            conn.commit()
            conn.close()

            class FakeDB:
                def _message_dbs(self):
                    return ["message/message_0.db"]
                def _open(self, rel):
                    return sqlite3.connect(msg_db.as_uri() + "?mode=ro", uri=True)
                def _nickname_index(self):
                    return {"wxid_self": "我", "wxid_bu": "布老师", "grp_1@chatroom": "项目群"}
                def get_self_info(self):
                    return {"username": "wxid_self"}

            created_gpus = []

            class FakeGPU:
                gpu_name = "RTX 5060 Ti"
                vram_free_mb = 5000
                closed = False
                supports_cancel = True

                def __init__(self):
                    created_gpus.append(self)

                def transcribe_batch(self, wavs, cancel_event=None):
                    return [(f"语音-{w.stem}", None) for w in wavs]

                def close(self):
                    self.closed = True

            def fake_write_voice(_db, row, _uname, voice_dir, **_kw):
                voice_dir.mkdir(parents=True, exist_ok=True)
                wav = voice_dir / f"{row['sort_seq']}_{row['local_id']}.wav"
                wav.write_bytes(b"RIFF" + b"\x00" * 100)
                return {
                    "kind": "voice",
                    "path": str(wav),
                    "silk_path": None,
                    "format": "wav",
                    "decoded": True,
                    "transcript": "",
                    "voice_sha256": f"sha_{_uname}_{row['local_id']}",
                    "previewable": False,
                }, None, ""

            with (
                patch.object(core, "_create_sensitive_workdir", return_value=root / "work"),
                patch.object(core, "_cleanup_sensitive_workdir", return_value=(True, None)),
                patch.object(core, "_upstream_sensitive_sandbox") as sb_ctx,
                patch.object(core, "WeChatDB", return_value=FakeDB()),
                patch.object(core, "MediaDownloader", return_value=Mock()),
                patch.object(core, "_find_rust_silk", return_value=Path("rust-silk.exe")),
                patch.object(core, "_write_voice_from_row", side_effect=fake_write_voice),
                patch.object(core, "local_asr_status", return_value=(True, "")),
                patch.object(core, "_create_local_asr_recognizer", side_effect=lambda *a, **kw: FakeGPU()),
                patch.object(core, "_load_asr_cache", return_value=(root / "cache.json", {})),
            ):
                sb_ctx.return_value.__enter__ = lambda s: None
                sb_ctx.return_value.__exit__ = lambda s, *a: False
                res = core.export_selected_chats(
                    targets=[
                        {"name": "布老师", "username": "wxid_bu", "is_group": False},
                        {"name": "不存在好友", "username": "wxid_missing", "is_group": False},
                        {"name": "项目群", "username": "grp_1@chatroom", "is_group": True},
                    ],
                    out_root=root / "exports",
                    export_voices=True,
                    transcribe_voices=True,
                    asr_model="qwen3_asr_1_7b_gpu",
                )

            self.assertEqual(res["selected_total"], 3)
            self.assertEqual(res["exported"], 2)
            self.assertEqual(res["skipped_empty"], 1)
            self.assertEqual(res["failed"], 0)
            self.assertEqual(res["total_added_messages"], 2)
            # Only ONE GPU recognizer was initialized across both chats and closed in finally
            self.assertEqual(len(created_gpus), 1)
            self.assertTrue(created_gpus[0].closed)
            # Outputs land in normal chat folders (matching manual export paths)
            self.assertTrue((root / "exports" / "布老师" / "chat_full_parsed.json").is_file())
            self.assertTrue((root / "exports" / "项目群" / "chat_full_parsed.json").is_file())

    def test_run_scheduled_export_skips_when_wechat_closed_and_when_locked_and_runs_ok(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_p = root / "schedule.json"
            set_p = root / "settings.json"
            log_p = root / "logs" / "schedule.log"
            lock_p = root / "schedule.lock"

            scheduler.save_schedule({
                "enabled": True,
                "time": "22:00",
                "chats": [{"name": "布老师", "username": "wxid_bu", "is_group": False}],
            }, path=cfg_p)
            app_config.save_settings({"out_dir": str(root / "exports"), "asr_model": "qwen3_asr_1_7b_gpu"}, path=set_p)

            # 1. WeChat not running -> skip gracefully
            with patch.object(scheduler, "is_wechat_running", return_value=False):
                res1 = scheduler.run_scheduled_export(
                    schedule_path=cfg_p, settings_path=set_p, log_path=log_p, lock_path=lock_p
                )
            self.assertEqual(res1["status"], "skipped_wechat_not_running")
            self.assertEqual(scheduler.load_schedule(cfg_p)["last_status"], "skipped_wechat_not_running")
            self.assertIn("微信未运行", log_p.read_text(encoding="utf-8"))

            # 2. Active lockfile held by live PID -> returns locked
            other_live_pid = os.getpid() + 1  # fake live check via _is_pid_alive
            lock_p.write_text(str(other_live_pid), encoding="utf-8")
            with patch.object(scheduler, "_is_pid_alive", return_value=True):
                res2 = scheduler.run_scheduled_export(
                    schedule_path=cfg_p, settings_path=set_p, log_path=log_p, lock_path=lock_p
                )
            self.assertEqual(res2["status"], "locked")
            lock_p.unlink(missing_ok=True)

            # 3. Happy path -> invokes export_selected_chats incrementally and records summary
            mock_ret = {
                "selected_total": 1,
                "exported": 1,
                "skipped_up_to_date": 0,
                "skipped_empty": 0,
                "failed": 0,
                "total_added_messages": 7,
                "chats": [],
            }
            with (
                patch.object(scheduler, "is_wechat_running", return_value=True),
                patch.object(scheduler.exporter_core, "export_selected_chats", return_value=mock_ret) as exp_mock,
            ):
                res3 = scheduler.run_scheduled_export(
                    schedule_path=cfg_p, settings_path=set_p, log_path=log_p, lock_path=lock_p
                )
            self.assertEqual(res3["status"], "ok")
            self.assertIn("+7", res3["summary"])
            self.assertTrue(exp_mock.call_args.kwargs["incremental"])
            self.assertTrue(exp_mock.call_args.kwargs["overwrite_existing"])
            self.assertFalse(exp_mock.call_args.kwargs["allow_repair_only_asr"])
            self.assertTrue(exp_mock.call_args.kwargs["fallback_on_asr_startup_error"])
            self.assertEqual(scheduler.load_schedule(cfg_p)["last_status"], "ok")

    def test_run_history_persistence_truncation_and_detail_recording(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_p = root / "schedule.json"
            set_p = root / "settings.json"
            log_p = root / "logs" / "schedule.log"
            lock_p = root / "schedule.lock"

            # Save initial config with 35 history items -> truncated to MAX_RUN_HISTORY (30)
            old_history = [
                {
                    "run_at": f"2026-11-{i + 1:02d} 22:00:00",
                    "status": "ok",
                    "summary": f"day-{i + 1}",
                    "detail": "",
                    "source": "scheduled",
                }
                for i in range(35)
            ]
            scheduler.save_schedule({
                "enabled": True,
                "time": "22:00",
                "chats": [{"name": "布老师", "username": "wxid_bu", "is_group": False}],
                "run_history": old_history,
            }, path=cfg_p)
            loaded = scheduler.load_schedule(cfg_p)
            self.assertEqual(len(loaded["run_history"]), scheduler.MAX_RUN_HISTORY)
            self.assertEqual(loaded["run_history"][0]["summary"], "day-6")

            # Partial save without run_history preserves existing run_history
            scheduler.save_schedule({
                "enabled": True,
                "time": "22:30",
                "chats": [{"name": "布老师", "username": "wxid_bu", "is_group": False}],
            }, path=cfg_p)
            loaded_after = scheduler.load_schedule(cfg_p)
            self.assertEqual(len(loaded_after["run_history"]), scheduler.MAX_RUN_HISTORY)
            self.assertEqual(loaded_after["time"], "22:30")

            # Run scheduled export with source="test" and mixed exported + failed chats
            app_config.save_settings({"out_dir": str(root / "exports")}, path=set_p)
            mock_ret = {
                "selected_total": 3,
                "exported": 1,
                "skipped_up_to_date": 1,
                "skipped_empty": 0,
                "failed": 1,
                "total_added_messages": 12,
                "chats": [
                    {"name": "布老师", "status": "exported", "added_message_count": 12},
                    {"name": "项目群", "status": "skipped_up_to_date", "added_message_count": 0},
                    {"name": "测试群", "status": "failed", "error": "RuntimeError: db locked\ntraceback..."},
                ],
            }
            with (
                patch.object(scheduler, "is_wechat_running", return_value=True),
                patch.object(scheduler.exporter_core, "export_selected_chats", return_value=mock_ret),
            ):
                res = scheduler.run_scheduled_export(
                    schedule_path=cfg_p,
                    settings_path=set_p,
                    log_path=log_p,
                    lock_path=lock_p,
                    source="test",
                )
            self.assertEqual(res["status"], "partial")
            self.assertIn("更新：布老师(+12)", res["detail"])
            self.assertIn("失败：测试群(RuntimeError: db locked)", res["detail"])
            self.assertTrue(res["run_at"])

            final_cfg = scheduler.load_schedule(cfg_p)
            last_entry = final_cfg["run_history"][-1]
            self.assertEqual(last_entry["source"], "test")
            self.assertEqual(last_entry["status"], "partial")
            self.assertIn("布老师(+12)", last_entry["detail"])
            log_text = log_p.read_text(encoding="utf-8")
            self.assertIn("更新：布老师(+12)", log_text)
            self.assertIn("失败：测试群(RuntimeError: db locked)", log_text)

    def test_read_recent_schedule_runs_legacy_log_mix_and_format(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_p = root / "schedule.json"
            log_p = root / "logs" / "schedule.log"
            log_p.parent.mkdir(parents=True, exist_ok=True)

            log_p.write_text(
                "\n".join([
                    "[2026-12-01 22:00:01] 微信未运行，已跳过本次定时增量导出。",
                    "[2026-12-02 22:00:05] 开始每日定时增量导出：共 2 个目标会话。",
                    "[2026-12-02 22:00:05] [1/2] 私聊：布老师",
                    "[2026-12-02 22:00:05] 更新：布老师(+5)",
                    "[2026-12-02 22:00:05] 完成：新增更新 1 个会话（共 +5 条消息），无新增 1 个，跳过空/未找到 0 个，失败 0 个。",
                    "[2026-12-03 22:00:02] 完成：新增更新 0 个会话（共 +0 条消息），无新增 1 个，跳过空/未找到 0 个，失败 1 个。",
                ]) + "\n",
                encoding="utf-8",
            )

            # 1. Pure legacy log fallback when schedule.json has no run_history
            scheduler.save_schedule({"enabled": True, "time": "22:00", "chats": []}, path=cfg_p)
            runs = scheduler.read_recent_schedule_runs(schedule_path=cfg_p, log_path=log_p, max_runs=10)
            self.assertEqual(len(runs), 3)
            self.assertEqual(runs[0]["status"], "skipped_wechat_not_running")
            self.assertEqual(runs[1]["status"], "ok")
            self.assertEqual(runs[1]["detail"], "更新：布老师(+5)")
            self.assertEqual(runs[2]["status"], "partial")

            # 2. Mixed: newer run_history entry + older legacy entries without duplication
            scheduler.save_schedule({
                "enabled": True,
                "time": "22:00",
                "chats": [],
                "run_history": [
                    {
                        "run_at": "2026-12-03 22:00:02",
                        "status": "partial",
                        "summary": "完成：新增更新 0 个会话（共 +0 条消息），无新增 1 个，跳过空/未找到 0 个，失败 1 个。",
                        "detail": "失败：测试群(timeout)",
                        "source": "scheduled",
                    },
                    {
                        "run_at": "2026-12-04 22:00:03",
                        "status": "ok",
                        "summary": "完成：新增更新 1 个会话（共 +3 条消息），无新增 1 个，跳过空/未找到 0 个，失败 0 个。",
                        "detail": "更新：布老师(+3)",
                        "source": "test",
                    },
                ],
            }, path=cfg_p)
            mixed = scheduler.read_recent_schedule_runs(schedule_path=cfg_p, log_path=log_p, max_runs=10)
            self.assertEqual(len(mixed), 4)
            self.assertEqual([r["run_at"] for r in mixed], [
                "2026-12-01 22:00:01",
                "2026-12-02 22:00:05",
                "2026-12-03 22:00:02",
                "2026-12-04 22:00:03",
            ])
            self.assertEqual(mixed[2]["detail"], "失败：测试群(timeout)")

            # 3. Last-run fallback when both run_history and log file are empty
            empty_cfg = root / "empty_sched.json"
            scheduler.save_schedule({
                "enabled": True,
                "time": "22:00",
                "chats": [],
                "last_run_at": "2026-12-04 10:00:00",
                "last_status": "empty",
                "last_summary": "未配置任何定时导出好友或群聊，已跳过。",
                "run_history": [],
            }, path=empty_cfg)
            fallback = scheduler.read_recent_schedule_runs(
                schedule_path=empty_cfg,
                log_path=root / "missing.log",
                max_runs=10,
            )
            self.assertEqual(len(fallback), 1)
            self.assertEqual(fallback[0]["status"], "empty")

            # 4. Formatting output checks
            lines_ok = scheduler.format_schedule_run_lines(mixed[3])
            self.assertEqual(len(lines_ok), 2)
            self.assertTrue(lines_ok[0].startswith("[定时试跑] 2026-12-04 22:00:03 | ✓ "))
            self.assertEqual(lines_ok[1], "    └ 更新：布老师(+3)")
            lines_skip = scheduler.format_schedule_run_lines(mixed[0])
            self.assertEqual(len(lines_skip), 1)
            self.assertTrue(lines_skip[0].startswith("[定时导出] 2026-12-01 22:00:01 | · "))
            lines_warn = scheduler.format_schedule_run_lines(mixed[2])
            self.assertTrue(lines_warn[0].startswith("[定时导出] 2026-12-03 22:00:02 | ⚠ "))

    def test_validate_interval_hours_and_dual_mode_migration(self):
        self.assertEqual(scheduler.validate_interval_hours(2), 2)
        self.assertEqual(scheduler.validate_interval_hours(" 12 "), 12)
        for bad in (0, -1, 25, "abc", True, None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    scheduler.validate_interval_hours(bad)

        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "schedule.json"
            # Legacy enabled=True migrates to daily_enabled=True, interval_enabled=False
            cfg.write_text(json.dumps({
                "enabled": True,
                "time": "21:30",
                "chats": [{"name": "测试群", "username": "g1@chatroom", "is_group": True}],
            }), encoding="utf-8")
            migrated = scheduler.load_schedule(cfg)
            self.assertTrue(migrated["enabled"])
            self.assertTrue(migrated["daily_enabled"])
            self.assertFalse(migrated["interval_enabled"])
            self.assertEqual(migrated["interval_hours"], 2)

            # Interval-only and dual-mode save/load + fingerprint preservation
            scheduler.save_schedule({
                "daily_enabled": False,
                "interval_enabled": True,
                "interval_hours": 3,
                "time": "22:00",
                "chats": [{"name": "测试群", "username": "g1@chatroom", "is_group": True}],
                "last_db_fingerprint": "fp_abc",
                "last_context_hash": "ctx_xyz",
            }, path=cfg)
            loaded = scheduler.load_schedule(cfg)
            self.assertTrue(loaded["enabled"])
            self.assertFalse(loaded["daily_enabled"])
            self.assertTrue(loaded["interval_enabled"])
            self.assertEqual(loaded["interval_hours"], 3)
            self.assertEqual(loaded["last_db_fingerprint"], "fp_abc")
            self.assertEqual(loaded["last_context_hash"], "ctx_xyz")
            self.assertEqual(scheduler.describe_schedule_triggers(loaded), "每隔 3 小时")

            # Partial save without fingerprint preserves existing fingerprint
            scheduler.save_schedule({
                "daily_enabled": True,
                "interval_enabled": True,
                "interval_hours": 4,
                "time": "23:15",
                "chats": [{"name": "测试群", "username": "g1@chatroom", "is_group": True}],
            }, path=cfg)
            both = scheduler.load_schedule(cfg)
            self.assertTrue(both["enabled"])
            self.assertTrue(both["daily_enabled"])
            self.assertTrue(both["interval_enabled"])
            self.assertEqual(both["last_db_fingerprint"], "fp_abc")
            self.assertEqual(scheduler.describe_schedule_triggers(both), "每天 23:15 + 每隔 4 小时")
            self.assertEqual(scheduler.format_schedule_button_label(both), "定时（23:15+每4h）")

    def test_build_task_xml_dual_and_interval_modes(self):
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

        # Interval-only
        xml_int = scheduler.build_task_xml(
            "22:00",
            r"C:\App\tool.exe",
            "--run-scheduled",
            daily_enabled=False,
            interval_enabled=True,
            interval_hours=3,
        )
        root_int = ET.fromstring(xml_int.encode("utf-16"))
        trigs_int = root_int.findall(".//t:Triggers/t:CalendarTrigger", ns)
        self.assertEqual(len(trigs_int), 1)
        self.assertEqual(trigs_int[0].find(".//t:Repetition/t:Interval", ns).text, "PT3H")
        self.assertEqual(trigs_int[0].find(".//t:Repetition/t:Duration", ns).text, "P1D")

        # Dual-mode (daily + interval)
        xml_dual = scheduler.build_task_xml(
            "21:15",
            r"C:\App\tool.exe",
            "--run-scheduled",
            daily_enabled=True,
            interval_enabled=True,
            interval_hours=2,
        )
        root_dual = ET.fromstring(xml_dual.encode("utf-16"))
        trigs_dual = root_dual.findall(".//t:Triggers/t:CalendarTrigger", ns)
        self.assertEqual(len(trigs_dual), 2)
        self.assertTrue(trigs_dual[0].find("t:StartBoundary", ns).text.endswith("T21:15:00"))
        self.assertEqual(trigs_dual[1].find(".//t:Repetition/t:Interval", ns).text, "PT2H")

        # Both disabled raises ValueError
        with self.assertRaises(ValueError):
            scheduler.build_task_xml(
                "22:00",
                r"C:\App\tool.exe",
                "--run-scheduled",
                daily_enabled=False,
                interval_enabled=False,
            )

    def test_db_fingerprint_fast_skip_and_idle_history_folding(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_p = root / "schedule.json"
            set_p = root / "settings.json"
            log_p = root / "logs" / "schedule.log"
            lock_p = root / "schedule.lock"
            out_dir = root / "exports"
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / ".export_state.json").write_text(
                json.dumps({"version": 1, "chats": {"wxid_bu": {"last_sort_seq": 10}}}),
                encoding="utf-8",
            )
            db_root = root / "xwechat_files"
            msg_dir = db_root / "wxid_self" / "db_storage" / "message"
            msg_dir.mkdir(parents=True, exist_ok=True)
            (msg_dir / "message_0.db").write_bytes(b"db0-v1")
            (msg_dir / "message_0.db-wal").write_bytes(b"wal-v1")

            scheduler.save_schedule({
                "daily_enabled": False,
                "interval_enabled": True,
                "interval_hours": 1,
                "chats": [{"name": "布老师", "username": "wxid_bu", "is_group": False}],
            }, path=cfg_p)
            app_config.save_settings({"out_dir": str(out_dir), "db_dir": str(db_root)}, path=set_p)

            idle_ret = {
                "selected_total": 1,
                "exported": 0,
                "skipped_up_to_date": 1,
                "skipped_empty": 0,
                "failed": 0,
                "total_added_messages": 0,
                "chats": [{"name": "布老师", "status": "skipped_up_to_date", "added_message_count": 0}],
            }
            with (
                patch.object(scheduler, "is_wechat_running", return_value=True),
                patch.object(scheduler.exporter_core, "export_selected_chats", return_value=idle_ret) as exp_mock,
            ):
                # Run 1: no prior fingerprint -> calls export_selected_chats, saves idle + fp
                r1 = scheduler.run_scheduled_export(
                    schedule_path=cfg_p, settings_path=set_p, log_path=log_p, lock_path=lock_p
                )
                self.assertEqual(r1["status"], "ok")
                self.assertEqual(exp_mock.call_count, 1)

                # Run 2: same DB files + same context -> fast-skip WITHOUT calling export_selected_chats
                r2 = scheduler.run_scheduled_export(
                    schedule_path=cfg_p, settings_path=set_p, log_path=log_p, lock_path=lock_p
                )
                self.assertEqual(r2["status"], "skipped_no_change")
                self.assertEqual(exp_mock.call_count, 1)

                # Run 3: another fast-skip -> still folded into 1 history item (check_count=3)
                r3 = scheduler.run_scheduled_export(
                    schedule_path=cfg_p, settings_path=set_p, log_path=log_p, lock_path=lock_p
                )
                self.assertEqual(r3["status"], "skipped_no_change")
                self.assertEqual(exp_mock.call_count, 1)
                hist = scheduler.load_schedule(cfg_p)["run_history"]
                self.assertEqual(len(hist), 1)
                self.assertEqual(hist[0]["check_count"], 3)
                self.assertIn("连续检查 3 次", hist[0]["summary"])

                # Run 4: source="test" never fast-skips and starts a separate entry
                r4 = scheduler.run_scheduled_export(
                    schedule_path=cfg_p, settings_path=set_p, log_path=log_p, lock_path=lock_p, source="test"
                )
                self.assertEqual(r4["status"], "ok")
                self.assertEqual(exp_mock.call_count, 2)
                self.assertEqual(len(scheduler.load_schedule(cfg_p)["run_history"]), 2)

                # Run 5: WAL grows -> fingerprint changes -> executes export_selected_chats
                (msg_dir / "message_0.db-wal").write_bytes(b"wal-v2-longer")
                r5 = scheduler.run_scheduled_export(
                    schedule_path=cfg_p, settings_path=set_p, log_path=log_p, lock_path=lock_p
                )
                self.assertEqual(r5["status"], "ok")
                self.assertEqual(exp_mock.call_count, 3)

    def test_checkpoint_retry_recovers_and_export_selected_chats_range(self):
        core = _load_core_for_schedule()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            msg_db = root / "message_0.db"
            conn = sqlite3.connect(msg_db)
            conn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
            conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'wxid_self')")
            conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (2, 'wxid_bu')")
            import hashlib
            md5hex = hashlib.md5(b"wxid_bu").hexdigest()
            conn.execute(
                f'CREATE TABLE "Msg_{md5hex}" ('
                "local_id INTEGER, local_type INTEGER, server_id INTEGER, "
                "real_sender_id INTEGER, create_time INTEGER, message_content TEXT, "
                "source TEXT, compress_content BLOB, packed_info_data BLOB, sort_seq INTEGER)"
            )
            # 2026-11-10 and 2026-11-20
            conn.execute(
                f'INSERT INTO "Msg_{md5hex}" VALUES (1, 1, 101, 2, 1794276000, "nov10", NULL, NULL, NULL, 10)'
            )
            conn.execute(
                f'INSERT INTO "Msg_{md5hex}" VALUES (2, 1, 102, 2, 1795140000, "nov20", NULL, NULL, NULL, 20)'
            )
            conn.commit()
            conn.close()

            class FlakyDB:
                def __init__(self):
                    self.calls = 0
                    self.invalidated = 0
                def _message_dbs(self):
                    return ["message/message_0.db"]
                def _open(self, rel):
                    self.calls += 1
                    if self.calls == 1:
                        raise RuntimeError("数据库解密结果校验失败(微信正在 checkpoint): message/message_0.db")
                    return sqlite3.connect(msg_db.as_uri() + "?mode=ro", uri=True)
                def _invalidate_cache(self):
                    self.invalidated += 1
                def _nickname_index(self):
                    return {"wxid_self": "我", "wxid_bu": "布老师"}
                def get_self_info(self):
                    return {"username": "wxid_self"}

            flaky = FlakyDB()
            with (
                patch.object(core, "_create_sensitive_workdir", return_value=root / "work"),
                patch.object(core, "_cleanup_sensitive_workdir", return_value=(True, None)),
                patch.object(core, "_upstream_sensitive_sandbox") as sb_ctx,
                patch.object(core, "WeChatDB", return_value=flaky),
                patch.object(core.time, "sleep", return_value=None),
            ):
                sb_ctx.return_value.__enter__ = lambda s: None
                sb_ctx.return_value.__exit__ = lambda s, *a: False
                res = core.export_selected_chats(
                    targets=[{"name": "布老师", "username": "wxid_bu", "is_group": False}],
                    out_root=root / "exports",
                    export_images=False,
                    export_files=False,
                    export_voices=False,
                    export_videos=False,
                    transcribe_voices=False,
                    start_date="2026-11-15",
                    end_date="2026-11-25",
                    incremental=False,
                )

            self.assertEqual(res["exported"], 1)
            self.assertEqual(res["total_messages"], 1)
            self.assertEqual(flaky.invalidated, 1)
            self.assertGreaterEqual(flaky.calls, 2)


if __name__ == "__main__":
    unittest.main()
