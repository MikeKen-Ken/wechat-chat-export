# -*- coding: utf-8 -*-
import csv
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app_config
import event_log
import scheduler
import window_utils


class WindowUtilsTests(unittest.TestCase):
    def test_compute_centered_bounds_on_ultrawide_with_left_taskbar(self):
        # 3440x1440 with 48px left taskbar => rcWork = (48, 0, 3440, 1440)
        wa = (48, 0, 3440, 1440)
        parent_rect = (1240, 280, 960, 880)
        w, h, x, y = window_utils.compute_centered_bounds(
            700, 580, parent_rect=parent_rect, work_area=wa, min_size=(620, 500)
        )
        self.assertEqual((w, h), (700, 580))
        self.assertEqual(x, 1240 + (960 - 700) // 2)
        self.assertEqual(y, 280 + (880 - 580) // 2)

        # Parent near left taskbar edge -> child clamped to x >= 48
        w2, h2, x2, y2 = window_utils.compute_centered_bounds(
            700, 580, parent_rect=(10, 10, 400, 400), work_area=wa
        )
        self.assertGreaterEqual(x2, 48)
        self.assertGreaterEqual(y2, 0)

        # Parent near bottom-right corner -> child stays inside work_area
        w3, h3, x3, y3 = window_utils.compute_centered_bounds(
            700, 580, parent_rect=(3100, 1100, 400, 400), work_area=wa
        )
        self.assertLessEqual(x3 + w3, 3440)
        self.assertLessEqual(y3 + h3, 1440)

    def test_negative_multi_monitor_coords_and_geometry_format(self):
        wa = (-1920, 0, 0, 1040)
        w, h, x, y = window_utils.compute_centered_bounds(
            700, 580, parent_rect=(-1440, 100, 960, 880), work_area=wa
        )
        self.assertLess(x, 0)
        self.assertGreaterEqual(x, -1920)
        geom = window_utils.format_tk_geometry(w, h, x, y)
        # Must use '+-' so Tk interprets negative coordinate instead of right-edge offset
        self.assertRegex(geom, r"^700x580\+-\d+\+\d+$")

    def test_oversized_dialog_clamped_on_small_screen(self):
        wa = (0, 0, 1024, 720)
        w, h, x, y = window_utils.compute_centered_bounds(
            1200, 900, work_area=wa, min_size=(800, 500)
        )
        self.assertLessEqual(w, 1024 - 16)
        self.assertLessEqual(h, 720 - 44)
        self.assertGreaterEqual(x, 0)
        self.assertGreaterEqual(y, 0)

    def test_compute_restored_bounds_and_app_config_roundtrip(self):
        wa = (48, 0, 3440, 1440)
        # Offscreen saved coordinates get clamped back inside work area
        w, h, x, y = window_utils.compute_restored_bounds(
            {"w": 960, "h": 880, "x": 5000, "y": -200},
            960,
            880,
            work_area=wa,
        )
        self.assertEqual((w, h), (960, 880))
        self.assertLessEqual(x + w, 3440)
        self.assertGreaterEqual(y, 0)

        # Missing/corrupt bounds fall back to centered
        cw, ch, cx, cy = window_utils.compute_restored_bounds(None, 960, 880, work_area=wa)
        self.assertEqual((cw, ch), (960, 880))
        self.assertEqual(cx, 48 + (3392 - 960) // 2)

        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            app_config.save_settings({
                "window_bounds": {
                    "main": {"w": 1000, "h": 820, "x": 300, "y": 120},
                    "bad_tiny": {"w": 10, "h": 10, "x": 0, "y": 0},
                    "bad_type": "invalid",
                }
            }, path=cfg)
            loaded = app_config.load_settings(cfg)
            self.assertEqual(loaded["window_bounds"], {"main": {"w": 1000, "h": 820, "x": 300, "y": 120}})


class EventLogTests(unittest.TestCase):
    def test_monthly_append_corrupt_line_resilience_and_filters(self):
        with tempfile.TemporaryDirectory() as td:
            hdir = Path(td) / "history"
            now = datetime(2026, 12, 5, 17, 0, 0)
            nov = datetime(2026, 11, 20, 10, 0, 0)
            yesterday = now - timedelta(days=1)

            event_log.append_event(
                category="scheduled_export",
                status="ok",
                summary="完成：新增更新 2 个会话（共 +18 条消息）",
                detail="更新：布老师(+10)、项目群(+8)",
                metrics={"exported_chats": 2, "added_messages": 18, "duration_sec": 3.456},
                source="scheduled",
                ts=now,
                history_dir=hdir,
            )
            event_log.append_event(
                category="scheduled_export",
                status="error",
                summary="定时导出异常：RuntimeError: 解密失败",
                error="RuntimeError: 解密失败",
                source="scheduled",
                ts=yesterday,
                history_dir=hdir,
            )
            event_log.append_event(
                category="manual_export",
                status="ok",
                summary="手动导出「老友」：共 120 条消息",
                metrics={"total_messages": 120},
                ts=nov,
                history_dir=hdir,
            )

            dec_file = hdir / "events-2026-12.jsonl"
            nov_file = hdir / "events-2026-11.jsonl"
            self.assertTrue(dec_file.is_file())
            self.assertTrue(nov_file.is_file())

            # Append corrupt/partial line to simulate sudden crash
            with dec_file.open("a", encoding="utf-8") as f:
                f.write("{corrupt-json-line\n")

            all_ev = event_log.read_events(history_dir=hdir, include_legacy_schedule=False, now=now)
            self.assertEqual(len(all_ev), 3)
            self.assertEqual(all_ev[0]["ts"], "2026-12-05 17:00:00")
            self.assertEqual(all_ev[0]["metrics"]["duration_sec"], 3.46)

            today_only = event_log.read_events(history_dir=hdir, days=0, include_legacy_schedule=False, now=now)
            self.assertEqual(len(today_only), 1)

            err_only = event_log.read_events(history_dir=hdir, status_group="errors", include_legacy_schedule=False, now=now)
            self.assertEqual(len(err_only), 1)
            self.assertEqual(err_only[0]["status"], "error")

            q_hits = event_log.read_events(history_dir=hdir, query="布老师", include_legacy_schedule=False, now=now)
            self.assertEqual(len(q_hits), 1)

            summary = event_log.summarize_events(all_ev, now=now)
            self.assertEqual(summary["scheduled_total"], 1)
            self.assertEqual(summary["scheduled_updated"], 1)
            self.assertEqual(summary["scheduled_added"], 18)
            self.assertEqual(summary["recent_24h_error_count"], 1)
            self.assertTrue(summary["has_alert"])
            self.assertIn("近24小时有 1 条失败/异常", summary["headline"])

            csv_out = Path(td) / "report.csv"
            event_log.export_events_report(all_ev, csv_out)
            with csv_out.open("r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.reader(f))
            self.assertEqual(len(rows), 4)

    def test_legacy_schedule_merge_deduplicates(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hdir = root / "history"
            sched_cfg = root / "schedule.json"
            sched_log = root / "logs" / "schedule.log"

            ts_dup = "2026-12-05 12:00:00"
            ts_old = "2026-12-04 22:00:00"
            event_log.append_event(
                category="scheduled_export",
                status="ok",
                summary="完成：新增更新 1 个会话（共 +5 条消息）",
                ts=datetime.strptime(ts_dup, "%Y-%m-%d %H:%M:%S"),
                history_dir=hdir,
            )
            scheduler.save_schedule({
                "enabled": True,
                "chats": [{"name": "测试", "username": "wxid_1", "is_group": False}],
                "run_history": [
                    {"run_at": ts_old, "status": "ok", "summary": "旧历史记录", "source": "scheduled"},
                    {"run_at": ts_dup, "status": "ok", "summary": "完成：新增更新 1 个会话（共 +5 条消息）", "source": "scheduled"},
                ],
            }, path=sched_cfg)

            merged = event_log.read_events(
                history_dir=hdir,
                include_legacy_schedule=True,
                schedule_path=sched_cfg,
                schedule_log=sched_log,
            )
            self.assertEqual(len(merged), 2)
            self.assertEqual([e["summary"] for e in merged], [
                "完成：新增更新 1 个会话（共 +5 条消息）",
                "旧历史记录",
            ])

    def test_scheduler_writes_isolated_persistent_events(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_p = root / "schedule.json"
            set_p = root / "settings.json"
            log_p = root / "logs" / "schedule.log"
            lock_p = root / "schedule.lock"
            hist_dir = root / "history"

            scheduler.save_schedule({
                "enabled": True,
                "interval_enabled": True,
                "interval_hours": 2,
                "chats": [{"name": "布老师", "username": "wxid_bu", "is_group": False}],
            }, path=cfg_p)
            app_config.save_settings({"out_dir": str(root / "exports")}, path=set_p)

            with patch.object(scheduler, "is_wechat_running", return_value=False):
                scheduler.run_scheduled_export(
                    schedule_path=cfg_p, settings_path=set_p, log_path=log_p, lock_path=lock_p
                )

            mock_ret = {
                "selected_total": 1,
                "exported": 1,
                "skipped_up_to_date": 0,
                "skipped_empty": 0,
                "failed": 0,
                "total_added_messages": 9,
                "output_dir": str(root / "exports"),
                "chats": [{
                    "name": "布老师",
                    "username": "wxid_bu",
                    "status": "exported",
                    "added_message_count": 9,
                    "media_stats": {"voice_transcripts": 2, "voice_transcripts_failed": 0},
                }],
            }
            with (
                patch.object(scheduler, "is_wechat_running", return_value=True),
                patch.object(scheduler.exporter_core, "export_selected_chats", return_value=mock_ret),
            ):
                scheduler.run_scheduled_export(
                    schedule_path=cfg_p, settings_path=set_p, log_path=log_p, lock_path=lock_p
                )

            with (
                patch.object(scheduler, "is_wechat_running", return_value=True),
                patch.object(scheduler.exporter_core, "export_selected_chats", side_effect=RuntimeError("boom")),
            ):
                res_err = scheduler.run_scheduled_export(
                    schedule_path=cfg_p, settings_path=set_p, log_path=log_p, lock_path=lock_p
                )
            self.assertEqual(res_err["status"], "error")

            evts = event_log.read_events(history_dir=hist_dir, include_legacy_schedule=False)
            self.assertEqual(len(evts), 3)
            statuses = {e["status"] for e in evts}
            self.assertEqual(statuses, {"skipped_wechat_not_running", "ok", "error"})
            ok_ev = next(e for e in evts if e["status"] == "ok")
            self.assertEqual(ok_ev["metrics"]["added_messages"], 9)
            self.assertEqual(ok_ev["metrics"]["voice_transcripts"], 2)


if __name__ == "__main__":
    unittest.main()
