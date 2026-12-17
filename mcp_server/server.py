# -*- coding: utf-8 -*-
"""Zero-dependency stdio JSON-RPC 2.0 MCP server for WeChat client workflow."""
from __future__ import annotations

import contextlib
import json
import sys
import traceback
from typing import Any, Callable

from mcp_server import __version__, chat_bridge, customer_profile, decision_ledger

SERVER_INFO = {
    "name": "wechat-client-mcp",
    "version": __version__,
}

DEFAULT_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26"}


def _tool_def(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required or [],
        },
    }


TOOLS_SPEC: list[dict[str, Any]] = [
    _tool_def(
        "wechat_list_chats",
        "列出已导出与定时监控的微信会话、最后消息时间、是否与当前项目绑定，以及被动检测微信 DB 指纹是否有未同步变更（不扫描微信内存）。",
        {
            "repo_path": {"type": "string", "description": "可选：业务项目根目录绝对路径，用于标出当前项目绑定的 default_chat。"},
            "out_dir": {"type": "string", "description": "可选：覆盖默认导出根目录。"},
        },
    ),
    _tool_def(
        "wechat_sync_chat",
        "安全地对单个微信会话执行按需增量导出。内置微信运行检查、DB/WAL 指纹零内存跳过、60 秒防抖冷却、互斥锁与一次性敏感缓存清理；严禁触发任何自动发消息或 UI 自动化。",
        {
            "chat": {"type": "string", "description": "目标好友备注/群名/wxid；为空时尝试从 repo_path 的 audit-profile.json 或唯一监控会话解析。"},
            "repo_path": {"type": "string", "description": "可选：当前项目根目录，用于在未传 chat 时自动读取 default_chat。"},
            "include_media": {"type": "boolean", "description": "是否同时导出图片/文件/语音/视频缓存，默认 true。", "default": True},
            "transcribe_voices": {"type": "boolean", "description": "是否执行本地离线语音转文字，默认 true。", "default": True},
            "force": {"type": "boolean", "description": "是否跳过指纹与冷却缓存强制同步，默认 false。", "default": False},
            "cooldown_seconds": {"type": "integer", "description": "两次真实内存读库之间的最小冷却秒数，默认 60。", "default": 60},
            "out_dir": {"type": "string", "description": "可选：覆盖默认导出根目录。"},
        },
    ),
    _tool_def(
        "wechat_get_recent_messages",
        "读取指定微信会话（或当前项目绑定会话）的最新消息，支持 auto_sync=true 自动增量拉取最新记录后直接返回精简结构（含语音转写与媒体路径）。",
        {
            "chat": {"type": "string", "description": "好友备注/群名/wxid；传空时自动读 repo_path 绑定的 default_chat。"},
            "repo_path": {"type": "string", "description": "可选：当前项目根目录。"},
            "since": {"type": "string", "description": "起始时间过滤，支持 YYYY-MM-DD、YYYY-MM-DD HH:MM:SS 或相对时间如 24h、7d。"},
            "limit": {"type": "integer", "description": "最多返回最近多少条消息（1~200），默认 50。", "default": 50},
            "auto_sync": {"type": "boolean", "description": "读取前是否自动按指纹/冷却规则静默增量同步，默认 true。", "default": True},
            "transcribe_voices": {"type": "boolean", "description": "auto_sync 时是否转写语音，默认 true。", "default": True},
            "include_system": {"type": "boolean", "description": "是否包含系统消息，默认 false。", "default": False},
            "cooldown_seconds": {"type": "integer", "description": "同步冷却防抖秒数，默认 60。", "default": 60},
            "out_dir": {"type": "string", "description": "可选：覆盖默认导出根目录。"},
        },
    ),
    _tool_def(
        "wechat_search_messages",
        "在本地已导出记录中检索关键词（支持空格 AND 与 | OR），返回命中消息及前后各 1 条上下文，快速核对历史原话与时间戳。",
        {
            "query": {"type": "string", "description": "检索关键词（空格表示 AND，| 表示 OR）。"},
            "chat": {"type": "string", "description": "好友备注/群名/wxid；为空时自动读 repo_path 绑定的 default_chat。"},
            "repo_path": {"type": "string", "description": "可选：当前项目根目录。"},
            "since": {"type": "string", "description": "可选：起始时间过滤。"},
            "limit": {"type": "integer", "description": "最多返回命中数（1~100），默认 30。", "default": 30},
            "auto_sync": {"type": "boolean", "description": "检索前是否先同步一次增量，默认 false。", "default": False},
            "out_dir": {"type": "string", "description": "可选：覆盖默认导出根目录。"},
        },
        required=["query"],
    ),
    _tool_def(
        "wechat_bind_project_chat",
        "将项目与微信群/客户实体绑定，默认仅存入全局 .wechat-audit-store/audit.db 的 project_bindings（业务项目目录零落盘防打包泄密）；chat 与 customer_id/customer_name 至少填一项。",
        {
            "repo_path": {"type": "string", "description": "目标业务项目根目录。"},
            "chat": {"type": "string", "description": "可选：要绑定的微信群名、备注或稳定 username（刚立项未建群时可留空）。"},
            "customer_id": {"type": "string", "description": "可选：全局客户画像 ID（如 bulaoshi）。"},
            "customer_name": {"type": "string", "description": "可选：客户显示名/称呼（如 布老师），可自动反查已有 customer_id。"},
            "extra_chats": {"type": "array", "items": {"type": "string"}, "description": "可选：关联的额外会话列表（如私聊或备选群聊）。"},
            "notes": {"type": "string", "description": "可选备注（如客户简称、项目阶段）。"},
            "write_repo_file": {"type": "boolean", "description": "是否额外在项目 .scratch/wechat-audit/audit-profile.json 写兼容副本，默认 false（零落盘防泄密）。", "default": False},
            "out_dir": {"type": "string", "description": "可选：覆盖默认导出根目录。"},
        },
        required=["repo_path"],
    ),
    _tool_def(
        "wechat_get_decisions",
        "读取项目级 Decision Ledger（<repo>/.scratch/wechat-audit/decisions.json），支持按状态、模块、未汇报或关键词查询。",
        {
            "repo_path": {"type": "string", "description": "目标业务项目根目录。"},
            "status_filter": {"type": "string", "description": "可选：DONE / INTENTIONAL_DEVIATION / SUPERSEDED / DEFERRED / NEEDS_CONFIRM / REOPENED_BY_CLIENT。"},
            "module": {"type": "string", "description": "可选：按模块精确筛选。"},
            "only_unreported": {"type": "boolean", "description": "仅看尚未向客户汇报（或汇报后又有变更）的条目，默认 false。", "default": False},
            "query": {"type": "string", "description": "可选：模糊搜索标题/理由/REQ ID。"},
        },
        required=["repo_path"],
    ),
    _tool_def(
        "wechat_upsert_decision",
        "新增或更新项目级客户诉求决策记录（记录 DONE / INTENTIONAL_DEVIATION 有意偏离及理由 / SUPERSEDED / DEFERRED / NEEDS_CONFIRM），自动同步渲染 decisions-ledger.md。",
        {
            "repo_path": {"type": "string", "description": "目标业务项目根目录。"},
            "decision_id": {"type": "string", "description": "可选：已有 DEC-XXXX；新建时自动分配。"},
            "req_id": {"type": "string", "description": "可选：关联 qa-ken-wechat-audit 的 REQ-XXXX。"},
            "title": {"type": "string", "description": "诉求/决策简短标题（新建必填）。"},
            "status": {
                "type": "string",
                "enum": list(decision_ledger.VALID_DECISION_STATUSES),
                "description": "裁决状态。",
            },
            "module": {"type": "string", "description": "所属模块，默认 通用。"},
            "chat_name": {"type": "string", "description": "来源微信会话名称。"},
            "chat_username": {"type": "string", "description": "来源微信会话稳定 username。"},
            "source_server_ids": {"type": "array", "items": {"type": "string"}, "description": "来源聊天消息 server_id 列表。"},
            "chat_timestamp": {"type": "string", "description": "对应聊天消息时间戳（Latest-Wins 依据）。"},
            "internal_reason": {"type": "string", "description": "内部技术/产品理由（INTENTIONAL_DEVIATION 时必填）。"},
            "client_facing_explanation": {"type": "string", "description": "给客户看的高情商对外解释口径（用于生成群回复草稿）。"},
            "evidence_paths": {"type": "array", "items": {"type": "string"}, "description": "关联仓库源码或配置路径。"},
            "superseded_by_server_id": {"type": "string", "description": "若为 SUPERSEDED，填写推翻该需求的新消息 server_id。"},
            "superseded_at": {"type": "string", "description": "被新口径覆盖的时间戳。"},
            "target_milestone": {"type": "string", "description": "若为 DEFERRED，填写计划排期版本/时间。"},
            "question_for_client": {"type": "string", "description": "若为 NEEDS_CONFIRM，填写待客户拍板的问题。"},
            "reset_reported_on_status_change": {"type": "boolean", "description": "状态变更时是否清空 reported_at 以便纳入下次汇报，默认 true。", "default": True},
        },
        required=["repo_path"],
    ),
    _tool_def(
        "wechat_check_reopened_decisions",
        "巡检客户在裁决时间（decided_at）之后是否再次发消息重提已关闭或有意保留的需求，只读返回候选提醒清单。",
        {
            "repo_path": {"type": "string", "description": "目标业务项目根目录。"},
            "chat": {"type": "string", "description": "可选：指定微信会话，默认读取项目绑定的 default_chat。"},
            "auto_sync": {"type": "boolean", "description": "检查前是否自动增量拉取最新聊天，默认 true。", "default": True},
            "limit_scan": {"type": "integer", "description": "扫描最近多少条消息，默认 300（实际按消息上限 200 封顶）。", "default": 300},
            "out_dir": {"type": "string", "description": "可选：覆盖默认导出根目录。"},
        },
        required=["repo_path"],
    ),
    _tool_def(
        "wechat_generate_reply_draft",
        "根据 Decision Ledger 一键生成可直接粘贴进微信群的纯文本回复草稿（分为【本次已完成】【按设计保留 / 调整说明】【已排入后续处理】【需要您确认】），自动隔离 internal_reason 防误发；如已建立客户画像则同级附带防踩雷沟通校准提示。",
        {
            "repo_path": {"type": "string", "description": "目标业务项目根目录。"},
            "since_last_report": {"type": "boolean", "description": "是否只包含上次汇报后新增或变更的条目，默认 true。", "default": True},
            "include_statuses": {"type": "array", "items": {"type": "string"}, "description": "可选：限定包含的状态列表。"},
            "greeting": {"type": "string", "description": "可选：开头寒暄语。"},
            "closing": {"type": "string", "description": "可选：结尾语。"},
            "include_profile_guidance": {"type": "boolean", "description": "是否在返回 JSON 同级附带客户画像沟通提示（绝不混入 draft_text），默认 true。", "default": True},
            "out_dir": {"type": "string", "description": "可选：覆盖默认导出根目录。"},
        },
        required=["repo_path"],
    ),
    _tool_def(
        "wechat_get_customer_profile",
        "查询全局客户实战画像（决策角色、技术/AI 认知 0–5 级、建议工期缓冲、利润/报价杠杆、防生气雷区与安全沟通指南）。全部条件留空时返回已建档客户清单。",
        {
            "customer": {"type": "string", "description": "可选：客户 ID、显示名或别名。"},
            "chat": {"type": "string", "description": "可选：关联的微信群名、备注或 chat_id。"},
            "repo_path": {"type": "string", "description": "可选：业务项目根目录，自动读取全局 project_bindings 绑定的会话反查客户。"},
            "include_internal": {"type": "boolean", "description": "是否返回 internal_strategy（工期缓冲/利润/防生气策略），默认 true；传 false 仅返回对外安全沟通指导。", "default": True},
            "out_dir": {"type": "string", "description": "可选：覆盖默认导出根目录。"},
        },
    ),
    _tool_def(
        "wechat_upsert_customer_note",
        "随时补充并永久锁定客户的场外背景事实（如常驻地区、相对北京时差 tz_offset_from_bj、主业实力等），不被后续增量 Reduce 覆盖，并自动重算当地熬夜比例。",
        {
            "customer": {"type": "string", "description": "可选：客户 ID、显示名或别名（与 repo_path 至少填一项）。"},
            "repo_path": {"type": "string", "description": "可选：业务项目根目录，自动反查已绑定客户。"},
            "region": {"type": "string", "description": "可选：常驻地区（如 非洲（东非时区））。"},
            "timezone_note": {"type": "string", "description": "可选：时差备注说明。"},
            "tz_offset_from_bj": {"type": "integer", "description": "可选：相对北京时间的整数小时偏移（如东非 UTC+3 传 -5）。"},
            "organization": {"type": "string", "description": "可选：所属公司或主业。"},
            "add_facts": {"type": "array", "items": {"type": "string"}, "description": "可选：追加的永久场外事实列表。"},
            "notes": {"type": "string", "description": "可选：通用备注。"},
            "out_dir": {"type": "string", "description": "可选：覆盖默认导出根目录。"},
        },
    ),
    _tool_def(
        "wechat_mark_decisions_reported",
        "将你已经手动发到微信群的决策条目推进 reported_at 水位，避免下次版本汇报重复提及。",
        {
            "repo_path": {"type": "string", "description": "目标业务项目根目录。"},
            "decision_ids": {"type": "array", "items": {"type": "string"}, "description": "本次已汇报的 DEC-XXXX 列表。"},
            "reported_at": {"type": "string", "description": "可选：指定汇报时间，默认当前时间。"},
        },
        required=["repo_path", "decision_ids"],
    ),
]


def _dispatch_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
        "wechat_list_chats": lambda a: chat_bridge.list_chats(
            repo_path=a.get("repo_path"),
            out_dir=a.get("out_dir"),
        ),
        "wechat_sync_chat": lambda a: chat_bridge.sync_chat(
            chat=a.get("chat", ""),
            repo_path=a.get("repo_path"),
            include_media=bool(a.get("include_media", True)),
            transcribe_voices=bool(a.get("transcribe_voices", True)),
            force=bool(a.get("force", False)),
            cooldown_seconds=int(a.get("cooldown_seconds", 60)),
            out_dir=a.get("out_dir"),
        ),
        "wechat_get_recent_messages": lambda a: chat_bridge.get_recent_messages(
            chat=a.get("chat", ""),
            repo_path=a.get("repo_path"),
            since=a.get("since", ""),
            limit=int(a.get("limit", 50)),
            auto_sync=bool(a.get("auto_sync", True)),
            transcribe_voices=bool(a.get("transcribe_voices", True)),
            include_system=bool(a.get("include_system", False)),
            cooldown_seconds=int(a.get("cooldown_seconds", 60)),
            out_dir=a.get("out_dir"),
        ),
        "wechat_search_messages": lambda a: chat_bridge.search_messages(
            chat=a.get("chat", ""),
            repo_path=a.get("repo_path"),
            query=a.get("query", ""),
            since=a.get("since", ""),
            limit=int(a.get("limit", 30)),
            auto_sync=bool(a.get("auto_sync", False)),
            out_dir=a.get("out_dir"),
        ),
        "wechat_bind_project_chat": lambda a: chat_bridge.bind_project_chat(
            repo_path=a["repo_path"],
            chat=a.get("chat", ""),
            customer_id=a.get("customer_id", ""),
            customer_name=a.get("customer_name", ""),
            extra_chats=a.get("extra_chats"),
            notes=a.get("notes", ""),
            out_dir=a.get("out_dir"),
            write_repo_file=bool(a.get("write_repo_file", False)),
        ),
        "wechat_get_decisions": lambda a: decision_ledger.get_decisions(
            repo_path=a["repo_path"],
            status_filter=a.get("status_filter", ""),
            module=a.get("module", ""),
            only_unreported=bool(a.get("only_unreported", False)),
            query=a.get("query", ""),
        ),
        "wechat_upsert_decision": lambda a: decision_ledger.upsert_decision(
            repo_path=a["repo_path"],
            decision_id=a.get("decision_id", ""),
            req_id=a.get("req_id", ""),
            title=a.get("title", ""),
            status=a.get("status", ""),
            module=a.get("module", ""),
            chat_name=a.get("chat_name", ""),
            chat_username=a.get("chat_username", ""),
            source_server_ids=a.get("source_server_ids"),
            chat_timestamp=a.get("chat_timestamp", ""),
            internal_reason=a.get("internal_reason", ""),
            client_facing_explanation=a.get("client_facing_explanation", ""),
            evidence_paths=a.get("evidence_paths"),
            superseded_by_server_id=a.get("superseded_by_server_id", ""),
            superseded_at=a.get("superseded_at", ""),
            target_milestone=a.get("target_milestone", ""),
            question_for_client=a.get("question_for_client", ""),
            reset_reported_on_status_change=bool(a.get("reset_reported_on_status_change", True)),
        ),
        "wechat_check_reopened_decisions": lambda a: decision_ledger.check_reopened_decisions(
            repo_path=a["repo_path"],
            chat=a.get("chat", ""),
            auto_sync=bool(a.get("auto_sync", True)),
            limit_scan=int(a.get("limit_scan", 300)),
            out_dir=a.get("out_dir"),
        ),
        "wechat_generate_reply_draft": lambda a: decision_ledger.generate_reply_draft(
            repo_path=a["repo_path"],
            since_last_report=bool(a.get("since_last_report", True)),
            include_statuses=a.get("include_statuses"),
            greeting=a.get("greeting", ""),
            closing=a.get("closing", ""),
            include_profile_guidance=bool(a.get("include_profile_guidance", True)),
            out_dir=a.get("out_dir"),
        ),
        "wechat_get_customer_profile": lambda a: customer_profile.get_customer_profile(
            customer=a.get("customer", ""),
            chat=a.get("chat", ""),
            repo_path=a.get("repo_path"),
            include_internal=bool(a.get("include_internal", True)),
            out_dir=a.get("out_dir"),
        ),
        "wechat_upsert_customer_note": lambda a: customer_profile.upsert_customer_note(
            customer=a.get("customer", ""),
            repo_path=a.get("repo_path"),
            region=a.get("region", ""),
            timezone_note=a.get("timezone_note", ""),
            tz_offset_from_bj=a.get("tz_offset_from_bj"),
            organization=a.get("organization", ""),
            add_facts=a.get("add_facts"),
            notes=a.get("notes", ""),
            out_dir=a.get("out_dir"),
        ),
        "wechat_mark_decisions_reported": lambda a: decision_ledger.mark_decisions_reported(
            repo_path=a["repo_path"],
            decision_ids=a.get("decision_ids") or [],
            reported_at=a.get("reported_at", ""),
        ),
    }
    fn = handlers.get(name)
    if fn is None:
        raise KeyError(f"Unknown tool: {name}")
    return fn(args)


def handle_jsonrpc_request(req: dict[str, Any]) -> dict[str, Any] | None:
    """Process a single JSON-RPC 2.0 request/notification dict and return response or None."""
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") if isinstance(req.get("params"), dict) else {}

    if not method:
        if req_id is None:
            return None
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Invalid Request"}}

    # Notifications (no id) do not get a JSON-RPC response
    if req_id is None:
        return None

    if method == "initialize":
        client_ver = str(params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION)
        proto_ver = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto_ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SPEC}}

    if method == "tools/call":
        tool_name = str(params.get("name") or "").strip()
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": "Invalid arguments: expected JSON object."}],
                    "isError": True,
                },
            }
        try:
            # Isolate stdout so any print() in exporter_core/wechatauto goes to stderr, never JSON-RPC stdout.
            with contextlib.redirect_stdout(sys.stderr):
                payload = _dispatch_tool(tool_name, arguments)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                    "isError": False,
                },
            }
        except KeyError as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": str(exc)},
            }
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                    "isError": True,
                },
            }

    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def _read_message(stream_buf: Any) -> dict[str, Any] | None:
    """Read one JSON-RPC message supporting both newline-delimited JSON and Content-Length framing."""
    while True:
        raw_line = stream_buf.readline()
        if not raw_line:
            return None
        line_str = raw_line.decode("utf-8", errors="replace").strip()
        if not line_str:
            continue
        if line_str.lower().startswith("content-length:"):
            length = int(line_str.split(":", 1)[1].strip())
            while True:
                hdr = stream_buf.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream_buf.read(length)
            if not body:
                return None
            return json.loads(body.decode("utf-8"))
        return json.loads(line_str)


def run_stdio_server() -> int:
    """Main stdio loop."""
    for stream_name in ("stdin", "stdout", "stderr"):
        st = getattr(sys, stream_name, None)
        if st is not None and hasattr(st, "reconfigure"):
            try:
                st.reconfigure(encoding="utf-8")
            except Exception:
                pass

    out_stream = sys.__stdout__ or sys.stdout
    in_buf = sys.stdin.buffer

    while True:
        try:
            msg = _read_message(in_buf)
        except json.JSONDecodeError as exc:
            err_resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            out_stream.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
            out_stream.flush()
            continue
        except Exception as exc:
            print(f"[wechat-client-mcp] stdin read error: {exc}", file=sys.stderr)
            break

        if msg is None:
            break

        if isinstance(msg, list):
            responses = []
            for item in msg:
                if isinstance(item, dict):
                    resp = handle_jsonrpc_request(item)
                    if resp is not None:
                        responses.append(resp)
            if responses:
                out_stream.write(json.dumps(responses, ensure_ascii=False) + "\n")
                out_stream.flush()
            continue

        if isinstance(msg, dict):
            resp = handle_jsonrpc_request(msg)
            if resp is not None:
                out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
                out_stream.flush()

    return 0
