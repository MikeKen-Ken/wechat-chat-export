# -*- coding: utf-8 -*-
"""End-to-end stdio JSON-RPC 2.0 protocol tests for mcp_server."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class McpServerProtocolTests(unittest.TestCase):
    def test_stdio_jsonrpc_roundtrip_and_stdout_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "proj"
            repo_dir.mkdir(parents=True, exist_ok=True)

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
                {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "wechat_upsert_decision",
                        "arguments": {
                            "repo_path": str(repo_dir),
                            "title": "协议测试决策",
                            "status": "DONE",
                            "client_facing_explanation": "已完成",
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "wechat_get_decisions",
                        "arguments": {"repo_path": str(repo_dir)},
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
            lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 5, f"Unexpected stdout lines: {proc.stdout}")

            resps = [json.loads(ln) for ln in lines]
            self.assertEqual(resps[0]["id"], 1)
            self.assertEqual(resps[0]["result"]["serverInfo"]["name"], "wechat-client-mcp")
            self.assertEqual(resps[1]["id"], 2)
            self.assertEqual(resps[2]["id"], 3)
            tool_names = [t["name"] for t in resps[2]["result"]["tools"]]
            self.assertEqual(len(tool_names), 12)
            self.assertIn("wechat_get_recent_messages", tool_names)
            self.assertIn("wechat_generate_reply_draft", tool_names)
            self.assertIn("wechat_get_customer_profile", tool_names)
            self.assertIn("wechat_upsert_customer_note", tool_names)

            upsert_data = json.loads(resps[3]["result"]["content"][0]["text"])
            self.assertEqual(upsert_data["decision"]["decision_id"], "DEC-0001")
            get_data = json.loads(resps[4]["result"]["content"][0]["text"])
            self.assertEqual(get_data["total_count"], 1)

    def test_stdout_print_during_tool_call_does_not_corrupt_stdout(self) -> None:
        from mcp_server import server

        with tempfile.TemporaryDirectory() as tmp:
            def _noisy_handler(_args):
                print("NOISY_EXPORT_CORE_LOG_LINE")
                return {"ok": True}

            with unittest.mock.patch.dict(
                "mcp_server.server._dispatch_tool.__globals__",
                {},
            ):
                pass

            # Patch _dispatch_tool directly to verify handle_jsonrpc_request redirects stdout
            import io
            fake_stderr = io.StringIO()
            fake_stdout = io.StringIO()
            with unittest.mock.patch("mcp_server.server._dispatch_tool", side_effect=lambda _n, _a: (print("NOISY_STDOUT") or {"ok": True})), \
                 unittest.mock.patch("sys.stderr", fake_stderr), \
                 unittest.mock.patch("sys.stdout", fake_stdout):
                resp = server.handle_jsonrpc_request({
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {"name": "wechat_list_chats", "arguments": {}},
                })
            self.assertEqual(fake_stdout.getvalue(), "")
            self.assertIn("NOISY_STDOUT", fake_stderr.getvalue())
            self.assertFalse(resp["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
