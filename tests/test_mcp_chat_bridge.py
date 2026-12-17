# -*- coding: utf-8 -*-
"""Unit tests for mcp_server.chat_bridge."""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import scheduler
from mcp_server import chat_bridge


def _write_fake_chat(
    exports_dir: Path,
    *,
    folder: str,
    chat_name: str,
    username: str,
    messages: list[dict],
    is_group: bool = True,
) -> Path:
    cdir = exports_dir / folder
    cdir.mkdir(parents=True, exist_ok=True)
    payload = {
        "chat_name": chat_name,
        "username": username,
        "is_group": is_group,
        "message_count": len(messages),
        "last_message_time": messages[-1]["time"] if messages else "",
        "messages": messages,
    }
    (cdir / "chat_full_parsed.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return cdir


class McpChatBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.exports_dir = self.root / "exports"
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / "mcp_sync_state.json"
        self.repo_dir = self.root / "biz_repo"
        self.repo_dir.mkdir(parents=True, exist_ok=True)

        self.sample_msgs = [
            {
                "local_id": 1,
                "server_id": "1001",
                "type": "系统消息",
                "sender_status": "system",
                "sender": "系统",
                "is_self": None,
                "time": "2026-12-09 10:00:00",
                "content": "客户加入了群聊",
                "sort_seq": 100,
            },
            {
                "local_id": 2,
                "server_id": "1002",
                "type": "文本",
                "sender_status": "resolved",
                "sender": "客户A",
                "is_self": False,
                "time": "2026-12-10 09:00:00",
                "content": "登录弹窗希望能记住上次账号",
                "sort_seq": 200,
            },
            {
                "local_id": 3,
                "server_id": "1003",
                "type": "语音",
                "sender_status": "resolved",
                "sender": "客户A",
                "is_self": False,
                "time": "2026-12-10 14:30:00",
                "content": "[语音]",
                "transcript": "还有背包排序不要自动重置",
                "media": {"kind": "voice", "available": True, "path": "media/voices/v3.wav"},
                "sort_seq": 300,
            },
            {
                "local_id": 4,
                "server_id": "1004",
                "type": "文本",
                "sender_status": "resolved",
                "sender": "我",
                "is_self": True,
                "time": "2026-12-10 15:00:00",
                "content": "收到，我核对下",
                "sort_seq": 400,
            },
        ]
        self.cdir = _write_fake_chat(
            self.exports_dir,
            folder="12345@chatroom [abcd]",
            chat_name="A客户需求群",
            username="12345@chatroom",
            messages=self.sample_msgs,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_bind_and_resolve_project_chat(self) -> None:
        res = chat_bridge.bind_project_chat(
            self.repo_dir,
            "A客户需求群",
            notes="主交付群",
            out_dir=self.exports_dir,
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res["gitignore_covered"])
        self.assertEqual(res["default_chat"]["username"], "12345@chatroom")

        (self.repo_dir / ".gitignore").write_text(".scratch/wechat-audit/\n", encoding="utf-8")
        res2 = chat_bridge.bind_project_chat(
            self.repo_dir,
            "12345@chatroom",
            out_dir=self.exports_dir,
        )
        self.assertTrue(res2["gitignore_covered"])

        resolved = chat_bridge.resolve_chat_target("", repo_path=self.repo_dir, out_dir=self.exports_dir)
        self.assertEqual(resolved["username"], "12345@chatroom")
        self.assertEqual(resolved["resolved_via"], "project_profile")

    def test_resolve_ambiguous_chat_raises(self) -> None:
        _write_fake_chat(
            self.exports_dir,
            folder="99999@chatroom [efgh]",
            chat_name="A客户测试群",
            username="99999@chatroom",
            messages=self.sample_msgs,
        )
        with self.assertRaises(ValueError):
            chat_bridge.resolve_chat_target("A客户", out_dir=self.exports_dir)

    def test_sync_chat_fingerprint_skip_cooldown_and_lock_fallback(self) -> None:
        fake_settings = {"db_dir": "", "asr_model": "sensevoice", "images": True}
        fake_sched = {"chats": [{"name": "A客户需求群", "username": "12345@chatroom", "is_group": True}], "last_db_fingerprint": ""}

        @contextmanager
        def _fake_lock(_path):
            yield

        with mock.patch("app_config.load_settings", return_value=fake_settings), \
             mock.patch("scheduler.load_schedule", return_value=fake_sched), \
             mock.patch("scheduler.is_wechat_running", return_value=False):
            r_off = chat_bridge.sync_chat("12345@chatroom", out_dir=self.exports_dir, state_path=self.state_path)
            self.assertEqual(r_off["sync_status"], "wechat_not_running")
            self.assertTrue(r_off["stale"])

        # Real sync once with fingerprint fp1
        export_mock = mock.Mock(return_value={
            "chats": [{"name": "A客户需求群", "username": "12345@chatroom", "status": "exported", "added_message_count": 2, "message_count": 4, "output_dir": str(self.cdir)}],
            "failed": 0,
            "total_added_messages": 2,
            "sensitive_cache_cleanup": True,
        })
        close_gpu_mock = mock.Mock()

        with mock.patch("app_config.load_settings", return_value=fake_settings), \
             mock.patch("scheduler.load_schedule", return_value=fake_sched), \
             mock.patch("scheduler.is_wechat_running", return_value=True), \
             mock.patch("scheduler.compute_wechat_message_db_fingerprint", return_value="fp1"), \
             mock.patch("scheduler._acquire_schedule_lock", side_effect=_fake_lock), \
             mock.patch("exporter_core.export_selected_chats", export_mock), \
             mock.patch("asr_engine.close_all_active_gpu_recognizers", close_gpu_mock):
            r1 = chat_bridge.sync_chat("12345@chatroom", out_dir=self.exports_dir, state_path=self.state_path)
            self.assertEqual(r1["sync_status"], "synced")
            self.assertFalse(r1["stale"])
            self.assertEqual(r1["added_messages"], 2)
            self.assertEqual(export_mock.call_count, 1)
            self.assertFalse(export_mock.call_args.kwargs["allow_repair_only_asr"])
            self.assertTrue(export_mock.call_args.kwargs["fallback_on_asr_startup_error"])
            self.assertEqual(close_gpu_mock.call_count, 1)

            # Same fingerprint -> 0 memory scan!
            r2 = chat_bridge.sync_chat("12345@chatroom", out_dir=self.exports_dir, state_path=self.state_path)
            self.assertEqual(r2["sync_status"], "fingerprint_unchanged")
            self.assertEqual(export_mock.call_count, 1)

        # Fingerprint changed to fp2 within cooldown -> cooldown_cached
        with mock.patch("app_config.load_settings", return_value=fake_settings), \
             mock.patch("scheduler.load_schedule", return_value=fake_sched), \
             mock.patch("scheduler.is_wechat_running", return_value=True), \
             mock.patch("scheduler.compute_wechat_message_db_fingerprint", return_value="fp2"), \
             mock.patch("exporter_core.export_selected_chats", export_mock):
            r3 = chat_bridge.sync_chat("12345@chatroom", cooldown_seconds=60, out_dir=self.exports_dir, state_path=self.state_path)
            self.assertEqual(r3["sync_status"], "cooldown_cached")
            self.assertTrue(r3["stale"])
            self.assertEqual(export_mock.call_count, 1)

        # Busy lock -> graceful stale=True
        @contextmanager
        def _busy_lock(_path):
            raise scheduler.ScheduleBusyError("已有定时导出任务正在运行")
            yield

        with mock.patch("app_config.load_settings", return_value=fake_settings), \
             mock.patch("scheduler.load_schedule", return_value=fake_sched), \
             mock.patch("scheduler.is_wechat_running", return_value=True), \
             mock.patch("scheduler.compute_wechat_message_db_fingerprint", return_value="fp3"), \
             mock.patch("scheduler._acquire_schedule_lock", side_effect=_busy_lock):
            r4 = chat_bridge.sync_chat("12345@chatroom", force=True, out_dir=self.exports_dir, state_path=self.state_path)
            self.assertEqual(r4["sync_status"], "busy_locked")
            self.assertTrue(r4["stale"])

    def test_get_recent_messages_and_search(self) -> None:
        chat_bridge.bind_project_chat(self.repo_dir, "12345@chatroom", out_dir=self.exports_dir)
        res = chat_bridge.get_recent_messages(
            repo_path=self.repo_dir,
            since="2026-12-10",
            limit=10,
            auto_sync=False,
            include_system=False,
            out_dir=self.exports_dir,
        )
        self.assertEqual(res["returned_count"], 3)
        self.assertIn("语音转写:", res["messages"][1]["text"])
        self.assertIn("还有背包排序不要自动重置", res["messages"][1]["text"])

        # Relative since parsing
        cutoff = chat_bridge.parse_since_cutoff("24h")
        self.assertRegex(cutoff, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

        # Search AND / OR with context
        sres = chat_bridge.search_messages(
            repo_path=self.repo_dir,
            query="背包 自动 | 登录 弹窗",
            auto_sync=False,
            out_dir=self.exports_dir,
        )
        self.assertEqual(sres["total_hits"], 2)
        self.assertEqual(sres["hits"][0]["message"]["server_id"], "1002")
        self.assertIsNotNone(sres["hits"][0]["context_after"])


if __name__ == "__main__":
    unittest.main()
