# -*- coding: utf-8 -*-
"""Unit tests for mcp_server.decision_ledger and qa-ken-wechat-audit integration."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

AUDIT_SCRIPTS_DIR = Path.home() / ".gemini" / "config" / "skills" / "qa-ken-wechat-audit" / "scripts"
if AUDIT_SCRIPTS_DIR.is_dir() and str(AUDIT_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(AUDIT_SCRIPTS_DIR))

from mcp_server import decision_ledger


class McpDecisionLedgerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo_dir = self.root / "project_repo"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        self.exports_dir = self.root / "exports"
        self.exports_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_upsert_validation_markdown_and_reply_draft_flow(self) -> None:
        # INTENTIONAL_DEVIATION requires internal_reason
        with self.assertRaises(ValueError):
            decision_ledger.upsert_decision(
                self.repo_dir,
                title="保留确认弹窗",
                status="INTENTIONAL_DEVIATION",
            )

        d1 = decision_ledger.upsert_decision(
            self.repo_dir,
            req_id="REQ-0001",
            title="修复背包排序自动重置",
            status="DONE",
            module="背包",
            source_server_ids=["1003"],
            chat_timestamp="2026-12-10 14:30:00",
            internal_reason="已改为持久化客户端排序偏好",
            client_facing_explanation="已修复切换界面后背包排序被重置的问题",
            evidence_paths=["ui/bag.py"],
        )
        self.assertEqual(d1["action"], "created")
        self.assertEqual(d1["decision"]["decision_id"], "DEC-0001")

        # INTENTIONAL_DEVIATION without client_facing_explanation -> warning in draft, never leak internal_reason
        d2 = decision_ledger.upsert_decision(
            self.repo_dir,
            req_id="REQ-0002",
            title="分解稀有装备保留二次确认",
            status="INTENTIONAL_DEVIATION",
            module="装备",
            internal_reason="SECRET_INTERNAL_RISK_NOTE: 防误分解高价值资产引发客服投诉",
        )
        self.assertEqual(d2["decision"]["decision_id"], "DEC-0002")

        d3 = decision_ledger.upsert_decision(
            self.repo_dir,
            title="是否允许导出 CSV 格式",
            status="NEEDS_CONFIRM",
            module="导出",
            question_for_client="后台报表需要支持 CSV 还是只保留 Excel？",
        )
        self.assertEqual(d3["decision"]["decision_id"], "DEC-0003")

        draft1 = decision_ledger.generate_reply_draft(self.repo_dir)
        self.assertIn("【本次已完成】", draft1["draft_text"])
        self.assertIn("【需要您确认】", draft1["draft_text"])
        self.assertNotIn("SECRET_INTERNAL_RISK_NOTE", draft1["draft_text"])
        self.assertEqual(len(draft1["warnings"]), 1)
        self.assertEqual(draft1["included_decision_ids"], ["DEC-0001", "DEC-0003"])

        # Add client-facing explanation to DEC-0002 and re-generate
        decision_ledger.upsert_decision(
            self.repo_dir,
            decision_id="DEC-0002",
            client_facing_explanation="为防止误操作丢失高阶装备，暂保留二次确认框。",
        )
        draft2 = decision_ledger.generate_reply_draft(self.repo_dir)
        self.assertIn("【按设计保留 / 调整说明】", draft2["draft_text"])
        self.assertNotIn("SECRET_INTERNAL_RISK_NOTE", draft2["draft_text"])
        self.assertEqual(draft2["warnings"], [])

        # Mark reported -> next draft should be empty
        rep = decision_ledger.mark_decisions_reported(self.repo_dir, draft2["included_decision_ids"])
        self.assertEqual(len(rep["updated_ids"]), 3)
        draft3 = decision_ledger.generate_reply_draft(self.repo_dir)
        self.assertEqual(draft3["draft_text"], "")
        self.assertEqual(draft3["included_decision_ids"], [])

        # Markdown file is rendered
        md_text = decision_ledger.ledger_md_path(self.repo_dir).read_text(encoding="utf-8")
        self.assertIn("DEC-0001", md_text)
        self.assertIn("INTENTIONAL_DEVIATION", md_text)

    def test_check_reopened_decisions(self) -> None:
        cdir = self.exports_dir / "client_group"
        cdir.mkdir(parents=True, exist_ok=True)

        dec = decision_ledger.upsert_decision(
            self.repo_dir,
            title="装备分解二次确认弹窗",
            status="INTENTIONAL_DEVIATION",
            module="装备",
            source_server_ids=["2001"],
            internal_reason="防止玩家误分解",
        )
        # Ensure message timestamps are strictly after decided_at
        decided_at = dec["decision"]["decided_at"]
        later_time = "2099-01-01 12:00:00"
        self.assertGreater(later_time, decided_at)

        (cdir / "chat_full_parsed.json").write_text(
            json.dumps({
                "chat_name": "客户群",
                "username": "client@chatroom",
                "is_group": True,
                "messages": [
                    {
                        "local_id": 1,
                        "server_id": "2001",
                        "type": "文本",
                        "sender_status": "resolved",
                        "sender": "客户",
                        "is_self": False,
                        "time": "2026-12-01 10:00:00",
                        "content": "装备分解那个确认弹窗太麻烦",
                        "sort_seq": 100,
                    },
                    {
                        "local_id": 2,
                        "server_id": "2099",
                        "type": "文本",
                        "sender_status": "resolved",
                        "sender": "我",
                        "is_self": True,
                        "time": later_time,
                        "content": "好的，装备分解弹窗我记下来",
                        "sort_seq": 200,
                    },
                    {
                        "local_id": 3,
                        "server_id": "2100",
                        "type": "文本",
                        "sender_status": "resolved",
                        "sender": "客户",
                        "is_self": False,
                        "time": later_time,
                        "content": "还是麻烦把装备分解那个二次确认弹窗去掉吧",
                        "sort_seq": 300,
                    },
                ],
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        res = decision_ledger.check_reopened_decisions(
            self.repo_dir,
            chat="client@chatroom",
            auto_sync=False,
            out_dir=self.exports_dir,
        )
        self.assertEqual(len(res["reopen_candidates"]), 1)
        cand = res["reopen_candidates"][0]
        self.assertEqual(cand["decision_id"], "DEC-0001")
        self.assertEqual(len(cand["matched_messages"]), 1)
        self.assertEqual(cand["matched_messages"][0]["server_id"], "2100")

    @unittest.skipUnless(AUDIT_SCRIPTS_DIR.is_dir(), "qa-ken-wechat-audit scripts not found")
    def test_qa_wechat_audit_integration(self) -> None:
        import audit_core
        import audit_render

        store_dir = self.root / "audit_store"
        verify_db = self.repo_dir / ".scratch" / "wechat-audit" / "verify.db"
        queues_dir = self.repo_dir / ".scratch" / "wechat-audit" / "queues"

        conn = audit_core.open_store_db(store_dir / "audit.db")
        conn.execute(
            "INSERT INTO chats(chat_id, chat_name, chat_type, folder_name, export_dir, last_scanned_at, total_messages) VALUES(?,?,?,?,?,?,?)",
            ("c1", "客户群", "group", "c1", str(self.exports_dir / "c1"), "2026-12-10", 2),
        )
        conn.execute(
            """
            INSERT INTO requirements(
                req_id, chat_id, module, title, detail, priority, chat_status,
                first_seen_time, last_seen_time, repeat_count, evidence_server_ids_json, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            ("REQ-0010", "c1", "装备", "分解保留确认弹窗", "客户要求去掉弹窗", "P1", "OPEN", "2026-12-10", "2026-12-10", 1, '["101"]', "2026-12-10"),
        )
        conn.commit()
        conn.close()

        decision_ledger.upsert_decision(
            self.repo_dir,
            req_id="REQ-0010",
            title="分解保留确认弹窗",
            status="INTENTIONAL_DEVIATION",
            module="装备",
            internal_reason="防止高价值装备误分解",
            client_facing_explanation="为防误操作保留二次确认",
        )

        q_res = audit_core.cmd_export_verify_queue(store_dir, verify_db, self.repo_dir, queues_dir)
        self.assertEqual(q_res["queued"], 0)
        self.assertEqual(q_res["skipped_by_decision"], 1)

        ok, gate_rep = audit_core.cmd_gate_verify(store_dir, verify_db, self.repo_dir)
        self.assertTrue(ok, gate_rep)

        r_res = audit_render.render_reports(store_dir, verify_db, self.repo_dir / ".scratch" / "wechat-audit", self.repo_dir)
        gap_md = Path(r_res["gap_report_md"]).read_text(encoding="utf-8")
        self.assertIn("INTENTIONAL_DEVIATION", gap_md)
        self.assertIn("防止高价值装备误分解", gap_md)


if __name__ == "__main__":
    unittest.main()
