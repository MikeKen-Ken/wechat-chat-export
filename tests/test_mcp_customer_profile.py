# -*- coding: utf-8 -*-
"""Tests for wechat-client-mcp customer profile integration and isolation."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mcp_server import chat_bridge, customer_profile, decision_ledger


def _seed_store(store_dir: Path) -> Path:
    store_dir.mkdir(parents=True, exist_ok=True)
    db_path = store_dir / "audit.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE chats (
            chat_id TEXT PRIMARY KEY,
            chat_name TEXT NOT NULL,
            chat_type TEXT NOT NULL,
            folder_name TEXT NOT NULL,
            export_dir TEXT NOT NULL,
            last_scanned_at TEXT NOT NULL,
            total_messages INTEGER NOT NULL DEFAULT 0,
            suspected_gap_dates_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE TABLE messages_index (
            chat_id TEXT NOT NULL,
            server_id TEXT NOT NULL,
            local_id INTEGER,
            sort_seq INTEGER NOT NULL,
            time TEXT NOT NULL,
            sender TEXT NOT NULL,
            is_self INTEGER,
            msg_type TEXT NOT NULL,
            content TEXT NOT NULL,
            transcript TEXT NOT NULL,
            media_json TEXT NOT NULL,
            attachment_text_path TEXT NOT NULL DEFAULT '',
            content_hash TEXT NOT NULL,
            is_system INTEGER NOT NULL DEFAULT 0,
            is_high_signal INTEGER NOT NULL DEFAULT 0,
            signal_reasons_json TEXT NOT NULL DEFAULT '[]',
            chunk_id TEXT NOT NULL DEFAULT '',
            disposition TEXT NOT NULL DEFAULT 'PENDING',
            disposition_note TEXT NOT NULL DEFAULT '',
            first_seen_run TEXT NOT NULL,
            last_mutated_run TEXT NOT NULL,
            PRIMARY KEY (chat_id, server_id)
        );
        CREATE TABLE customers (
            customer_id TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            organization TEXT NOT NULL DEFAULT '',
            aliases_json TEXT NOT NULL DEFAULT '[]',
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE customer_chat_links (
            customer_id TEXT NOT NULL,
            chat_id TEXT NOT NULL,
            role_hint TEXT NOT NULL DEFAULT '',
            target_senders_json TEXT NOT NULL DEFAULT '[]',
            PRIMARY KEY (customer_id, chat_id)
        );
        CREATE TABLE customer_profiles (
            customer_id TEXT PRIMARY KEY,
            version INTEGER NOT NULL DEFAULT 1,
            profile_json TEXT NOT NULL,
            telemetry_json TEXT NOT NULL,
            last_profiled_seq_json TEXT NOT NULL DEFAULT '{}',
            blind_spots_json TEXT NOT NULL DEFAULT '[]',
            updated_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO chats VALUES('123@chatroom', '甲项目群', 'group', '甲项目群', '', '2026-12-16T00:00:00Z', 2, '[]')"
    )
    conn.execute(
        """
        INSERT INTO messages_index VALUES(
            '123@chatroom', 's100', 1, 100, '2026-12-15 10:00:00', '张总', 0, '文本',
            '先发我几个关键截图看看', '', '{}', '', 'h1', 0, 0, '[]', '', 'PENDING', '', 'r1', 'r1'
        )
        """
    )
    conn.execute(
        """
        INSERT INTO messages_index VALUES(
            '123@chatroom', 's101', 2, 200, '2026-12-16 11:00:00', '张总', 0, '文本',
            '什么时候能交付第一版？', '', '{}', '', 'h2', 0, 1, '[]', '', 'PENDING', '', 'r2', 'r2'
        )
        """
    )
    conn.execute(
        """
        INSERT INTO customers VALUES(
            'zhangzong', '张总', '甲公司', '["老张"]', '', '2026-12-16T00:00:00Z', '2026-12-16T00:00:00Z'
        )
        """
    )
    conn.execute("INSERT INTO customer_chat_links VALUES('zhangzong', '123@chatroom', '核心拍板人', '[\"张总\"]')")

    profile_payload = {
        "summary_card": {
            "decision_role": "最终拍板人",
            "tech_level": 2,
            "tech_summary": "偏业务结果导向",
            "ai_level": 2,
            "ai_summary": "会拿 AI 估算开发速度",
            "schedule_buffer": "1.5x",
            "price_sensitivity": "中",
            "scope_creep_risk": "中",
            "relationship_trend": "平稳",
        },
        "dimensions": {},
        "safe_reply_guidance": {
            "tone": "先说结果与验收步骤，再附带 2 个可选项",
            "do": ["提供可点击预览链接或截图"],
            "dont": ["不要堆砌底层技术名词"],
        },
        "internal_strategy": {
            "buffer_multiplier": "1.5x 工期缓冲，保留联调时间",
            "pricing_and_profit_levers": "内部利润底线 40%，通过省心交付拿溢价",
            "anti_anger_playbook": "最忌讳只回收到不给时间节点，务必给出明确下一节点。",
        },
        "blind_spots": [],
    }
    conn.execute(
        """
        INSERT INTO customer_profiles VALUES(
            'zhangzong', 1, ?, '{"total_messages": 2}', '{"123@chatroom": 100}', '[]', '2026-12-16T01:00:00Z'
        )
        """,
        (json.dumps(profile_payload, ensure_ascii=False),),
    )
    conn.commit()
    conn.close()

    card_path = store_dir / "profiles" / "zhangzong.md"
    card_path.parent.mkdir(parents=True, exist_ok=True)
    card_path.write_text("# 张总画像\n", encoding="utf-8")
    return db_path


class McpCustomerProfileTests(unittest.TestCase):
    def test_profile_queries_and_draft_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exports_dir = root / "exports"
            exports_dir.mkdir(parents=True, exist_ok=True)
            store_dir = root / ".wechat-audit-store"
            _seed_store(store_dir)

            repo_dir = root / "biz_repo"
            (repo_dir / ".scratch" / "wechat-audit").mkdir(parents=True, exist_ok=True)
            (repo_dir / ".scratch" / "wechat-audit" / "audit-profile.json").write_text(
                json.dumps(
                    {
                        "default_chat": {
                            "name": "甲项目群",
                            "username": "123@chatroom",
                            "folder": "甲项目群",
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # 1. List mode
            listed = customer_profile.get_customer_profile(out_dir=exports_dir)
            self.assertTrue(listed["found"])
            self.assertEqual(len(listed["customers"]), 1)
            self.assertEqual(listed["customers"][0]["unprofiled_messages_count"], 1)

            # 2. Query by alias, chat, and repo_path
            by_alias = customer_profile.get_customer_profile(customer="老张", out_dir=exports_dir)
            self.assertTrue(by_alias["found"])
            self.assertIn("internal_strategy", by_alias["profile"])
            self.assertTrue(by_alias["freshness"]["needs_incremental_update"])

            by_chat = customer_profile.get_customer_profile(chat="甲项目群", out_dir=exports_dir)
            self.assertTrue(by_chat["found"])
            self.assertEqual(by_chat["customer_id"], "zhangzong")

            by_repo = customer_profile.get_customer_profile(
                repo_path=repo_dir, include_internal=False, out_dir=exports_dir
            )
            self.assertTrue(by_repo["found"])
            self.assertNotIn("internal_strategy", by_repo["profile"])

            # 3. generate_reply_draft includes profile_guidance while draft_text stays 100% clean
            decision_ledger.upsert_decision(
                repo_dir,
                title="登录页改版",
                status="DONE",
                client_facing_explanation="已更新登录页排版，可点击预览核对。",
                internal_reason="内部秘密技术债重构",
            )
            draft = decision_ledger.generate_reply_draft(repo_dir, out_dir=exports_dir)
            self.assertIn("已更新登录页排版", draft["draft_text"])
            self.assertNotIn("内部秘密技术债", draft["draft_text"])
            self.assertNotIn("利润", draft["draft_text"])
            self.assertNotIn("缓冲", draft["draft_text"])
            self.assertIn("profile_guidance", draft)
            self.assertTrue(draft["profile_guidance"]["internal_only_not_in_draft"])
            self.assertEqual(draft["profile_guidance"]["customer_id"], "zhangzong")

    def test_stdio_jsonrpc_get_customer_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exports_dir = root / "exports"
            exports_dir.mkdir(parents=True, exist_ok=True)
            _seed_store(root / ".wechat-audit-store")

            requests = [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "unittest", "version": "1.0"},
                    },
                },
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "wechat_get_customer_profile",
                        "arguments": {"customer": "张总", "out_dir": str(exports_dir)},
                    },
                },
            ]
            stdin_payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n"
            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"
            proc = subprocess.run(
                [sys.executable, "-m", "mcp_server"],
                cwd=str(REPO_ROOT),
                input=stdin_payload,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            resps = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
            self.assertEqual(len(resps), 3)
            tool_names = {t["name"] for t in resps[1]["result"]["tools"]}
            self.assertIn("wechat_get_customer_profile", tool_names)
            payload = json.loads(resps[2]["result"]["content"][0]["text"])
            self.assertTrue(payload["found"])
            self.assertEqual(payload["customer_id"], "zhangzong")

    def test_bind_project_chat_customer_anchor_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exports_dir = root / "exports"
            sess_dir = exports_dir / "新项目群"
            sess_dir.mkdir(parents=True, exist_ok=True)
            (sess_dir / "chat_full_parsed.json").write_text(
                json.dumps(
                    {
                        "chat_name": "新项目群",
                        "username": "newgrp@chatroom",
                        "is_group": True,
                        "messages": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (exports_dir / ".export_state.json").write_text(
                json.dumps(
                    {
                        "chats": {
                            "newgrp@chatroom": {
                                "chat_name": "新项目群",
                                "output_dir_name": "新项目群",
                                "is_group": True,
                            }
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            store_dir = root / ".wechat-audit-store"
            db_path = _seed_store(store_dir)
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "INSERT INTO chats VALUES('newgrp@chatroom', '新项目群', 'group', '新项目群', '', '2026-12-16T00:00:00Z', 0, '[]')"
            )
            conn.execute(
                "INSERT INTO chats VALUES('priv_zhang', '张总私聊', 'private', '张总私聊', '', '2026-12-16T00:00:00Z', 0, '[]')"
            )
            conn.commit()
            conn.close()

            # 1. Bind chat + customer_id + customer_name + extra_chats stores in global project_bindings with ZERO repo footprint
            repo_a = root / "repo_a"
            repo_a.mkdir(parents=True, exist_ok=True)
            res_a = chat_bridge.bind_project_chat(
                repo_a,
                chat="新项目群",
                customer_id="zhangzong",
                customer_name="张总",
                extra_chats=["priv_zhang"],
                out_dir=exports_dir,
            )
            self.assertEqual(res_a["storage_mode"], "global_zero_footprint")
            self.assertFalse((repo_a / ".scratch").exists())
            self.assertEqual(res_a["customer_id"], "zhangzong")
            self.assertEqual(res_a["customer_name"], "张总")
            self.assertEqual(res_a["extra_chats"], ["priv_zhang"])
            self.assertTrue(res_a["profile_sync"]["synced"])
            self.assertIn("newgrp@chatroom", res_a["profile_sync"]["linked_chat_ids"])
            self.assertIn("priv_zhang", res_a["profile_sync"]["linked_chat_ids"])

            binding_a = customer_profile.get_project_binding(repo_a, out_dir=exports_dir)
            self.assertEqual(binding_a["source"], "global_db")
            self.assertEqual(binding_a["customer_id"], "zhangzong")
            self.assertEqual(binding_a["extra_chats"], ["priv_zhang"])

            resolved_a = chat_bridge.resolve_chat_target("", repo_path=repo_a, out_dir=exports_dir)
            self.assertEqual(resolved_a["username"], "newgrp@chatroom")
            self.assertEqual(resolved_a["resolved_via"], "project_profile")

            got_a = customer_profile.get_customer_profile(repo_path=repo_a, out_dir=exports_dir)
            self.assertTrue(got_a["found"])
            self.assertEqual(got_a["customer_id"], "zhangzong")

            # 2. Bind customer_name only (no chat yet for new project) auto-resolves customer_id with zero repo footprint
            repo_b = root / "repo_b"
            repo_b.mkdir(parents=True, exist_ok=True)
            res_b = chat_bridge.bind_project_chat(
                repo_b,
                customer_name="张总",
                out_dir=exports_dir,
            )
            self.assertFalse((repo_b / ".scratch").exists())
            self.assertEqual(res_b["customer_id"], "zhangzong")
            got_b = customer_profile.get_customer_profile(repo_path=repo_b, out_dir=exports_dir)
            self.assertTrue(got_b["found"])
            self.assertEqual(got_b["customer_id"], "zhangzong")

            # 3. Legacy repo file fallback still works (renamed default_chat falls back to extra_chats)
            repo_c = root / "repo_c"
            (repo_c / ".scratch" / "wechat-audit").mkdir(parents=True, exist_ok=True)
            (repo_c / ".scratch" / "wechat-audit" / "audit-profile.json").write_text(
                json.dumps(
                    {
                        "default_chat": {"name": "已改名不存在的群", "username": "renamed@chatroom"},
                        "extra_chats": ["priv_zhang"],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            got_c = customer_profile.get_customer_profile(repo_path=repo_c, out_dir=exports_dir)
            self.assertTrue(got_c["found"])
            self.assertEqual(got_c["customer_id"], "zhangzong")

            # 4. upsert_customer_note persists region/timezone/facts and updates telemetry_json
            note_res = customer_profile.upsert_customer_note(
                repo_path=repo_a,
                region="非洲（东非时区）",
                timezone_note="约 UTC+3，比北京慢 5h",
                tz_offset_from_bj=-5,
                add_facts=["在非洲做矿业关联业务", "北京时间晚上其实是当地傍晚"],
                out_dir=exports_dir,
            )
            self.assertTrue(note_res["ok"])
            self.assertTrue(note_res["telemetry_updated"])
            self.assertEqual(note_res["tz_offset_from_bj"], -5)

            got_after = customer_profile.get_customer_profile(repo_path=repo_a, out_dir=exports_dir)
            self.assertEqual(got_after["region"], "非洲（东非时区）")
            self.assertEqual(got_after["tz_offset_from_bj"], -5)
            self.assertIn("在非洲做矿业关联业务", got_after["manual_facts"])
            self.assertIn("client_local_late_night_count", got_after["telemetry"])


if __name__ == "__main__":
    unittest.main()
