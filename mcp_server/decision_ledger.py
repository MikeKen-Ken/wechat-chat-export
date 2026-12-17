# -*- coding: utf-8 -*-
"""Project-level Decision Ledger and WeChat group reply draft generator."""
from __future__ import annotations

import json
import os
import re
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

from mcp_server import chat_bridge, customer_profile

VALID_DECISION_STATUSES = (
    "DONE",
    "INTENTIONAL_DEVIATION",
    "SUPERSEDED",
    "DEFERRED",
    "NEEDS_CONFIRM",
    "REOPENED_BY_CLIENT",
)

_DEFAULT_DRAFT_STATUSES = ("DONE", "INTENTIONAL_DEVIATION", "DEFERRED", "NEEDS_CONFIRM")
_DEC_ID_RE = re.compile(r"^DEC-(\d+)$", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{2,}|[\u4e00-\u9fff]{2,}")
_STOP_WORDS = {
    "功能", "问题", "需求", "优化", "调整", "修改", "新增", "处理", "支持", "默认",
    "系统", "模块", "通用", "提示", "页面", "界面", "逻辑", "客户", "微信", "保留",
}


def ledger_json_path(repo_path: str | Path) -> Path:
    return Path(repo_path).expanduser().resolve() / ".scratch" / "wechat-audit" / "decisions.json"


def ledger_md_path(repo_path: str | Path) -> Path:
    return Path(repo_path).expanduser().resolve() / ".scratch" / "wechat-audit" / "decisions-ledger.md"


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    if path.exists():
        try:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
    os.replace(tmp, path)


def _load_ledger_data(repo_path: str | Path) -> dict[str, Any]:
    jpath = ledger_json_path(repo_path)
    if not jpath.is_file():
        return {"version": 1, "updated_at": "", "decisions": []}
    try:
        raw = json.loads(jpath.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"决策账本 JSON 解析失败 ({jpath}): {exc}") from exc
    if not isinstance(raw, dict):
        return {"version": 1, "updated_at": "", "decisions": []}
    items = raw.get("decisions")
    if not isinstance(items, list):
        items = []
    return {
        "version": int(raw.get("version") or 1),
        "updated_at": str(raw.get("updated_at") or ""),
        "decisions": [x for x in items if isinstance(x, dict)],
    }


def _esc_md(val: Any) -> str:
    return str(val or "").replace("|", "\\|").replace("\r\n", "<br/>").replace("\n", "<br/>").strip()


def _render_ledger_markdown(data: dict[str, Any], repo_path: str | Path) -> str:
    items = data.get("decisions") or []
    counts: dict[str, int] = {}
    for it in items:
        st = str(it.get("status") or "UNKNOWN")
        counts[st] = counts.get(st, 0) + 1

    lines = [
        "# 客户诉求决策账本（Decision Ledger）",
        "",
        f"- 关联项目: `{Path(repo_path).expanduser().resolve()}`",
        f"- 最近更新: `{data.get('updated_at') or '—'}` | 总条目: `{len(items)}`",
        "- 状态分布: " + (" | ".join(f"`{k}`: {v}" for k, v in sorted(counts.items())) or "暂无"),
        "",
        "| ID | 关联 REQ | 模块 | 状态 | 标题 | 聊天时间戳 | 裁决时间 | 汇报水位 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for it in items:
        lines.append(
            f"| {it.get('decision_id', '')} | {it.get('req_id') or '—'} | {_esc_md(it.get('module') or '通用')} | "
            f"`{it.get('status', '')}` | {_esc_md(it.get('title', ''))} | "
            f"{_esc_md(it.get('chat_timestamp') or '—')} | {_esc_md(it.get('decided_at') or '—')} | "
            f"{_esc_md(it.get('reported_at') or '未汇报')} |"
        )
    lines.append("")
    lines.append("## 条目明细")
    lines.append("")
    if not items:
        lines.append("（暂无记录）")
    for it in items:
        lines.append(f"### {it.get('decision_id', '')} · [{it.get('status', '')}] {it.get('title', '')}")
        if it.get("req_id"):
            lines.append(f"- **关联需求**: `{it['req_id']}`")
        if it.get("chat_name") or it.get("chat_username"):
            lines.append(f"- **来源会话**: {it.get('chat_name') or ''} (`{it.get('chat_username') or ''}`)")
        if it.get("source_server_ids"):
            lines.append("- **聊天证据 ID**: " + ", ".join(f"`{s}`" for s in it["source_server_ids"]))
        if it.get("internal_reason"):
            lines.append(f"- **内部理由**: {it['internal_reason']}")
        if it.get("client_facing_explanation"):
            lines.append(f"- **对外口径**: {it['client_facing_explanation']}")
        if it.get("evidence_paths"):
            lines.append("- **代码/配置证据**: " + ", ".join(f"`{p}`" for p in it["evidence_paths"]))
        if it.get("target_milestone"):
            lines.append(f"- **计划排期**: {it['target_milestone']}")
        if it.get("question_for_client"):
            lines.append(f"- **待确认问题**: {it['question_for_client']}")
        if it.get("superseded_by_server_id"):
            lines.append(f"- **被新口径覆盖**: `{it['superseded_by_server_id']}` ({it.get('superseded_at') or ''})")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _save_ledger(repo_path: str | Path, data: dict[str, Any]) -> tuple[Path, Path]:
    data["updated_at"] = _now_str()
    jpath = ledger_json_path(repo_path)
    mpath = ledger_md_path(repo_path)
    _atomic_write_text(jpath, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    _atomic_write_text(mpath, _render_ledger_markdown(data, repo_path))
    return jpath, mpath


def _next_decision_id(items: list[dict[str, Any]]) -> str:
    max_num = 0
    for it in items:
        m = _DEC_ID_RE.match(str(it.get("decision_id") or "").strip())
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"DEC-{max_num + 1:04d}"


def get_decisions(
    repo_path: str | Path,
    *,
    status_filter: str = "",
    module: str = "",
    only_unreported: bool = False,
    query: str = "",
) -> dict[str, Any]:
    """Query the project Decision Ledger with optional status/module/unreported/text filters."""
    data = _load_ledger_data(repo_path)
    items = data["decisions"]
    status_counts: dict[str, int] = {}
    for it in items:
        st = str(it.get("status") or "")
        status_counts[st] = status_counts.get(st, 0) + 1

    st_filter = str(status_filter or "").strip().upper()
    mod_filter = str(module or "").strip().casefold()
    q_filter = str(query or "").strip().casefold()

    matched: list[dict[str, Any]] = []
    for it in items:
        if st_filter and str(it.get("status") or "").upper() != st_filter:
            continue
        if mod_filter and str(it.get("module") or "").casefold() != mod_filter:
            continue
        if only_unreported:
            rep = str(it.get("reported_at") or "")
            upd = str(it.get("updated_at") or "")
            if rep and upd <= rep:
                continue
        if q_filter:
            hay = " ".join([
                str(it.get("decision_id") or ""),
                str(it.get("req_id") or ""),
                str(it.get("title") or ""),
                str(it.get("module") or ""),
                str(it.get("internal_reason") or ""),
                str(it.get("client_facing_explanation") or ""),
            ]).casefold()
            if q_filter not in hay:
                continue
        matched.append(it)

    return {
        "ledger_json_path": str(ledger_json_path(repo_path)),
        "ledger_md_path": str(ledger_md_path(repo_path)),
        "total_count": len(items),
        "matched_count": len(matched),
        "status_counts": status_counts,
        "decisions": matched,
    }


def upsert_decision(
    repo_path: str | Path,
    *,
    title: str = "",
    status: str = "",
    decision_id: str = "",
    req_id: str = "",
    module: str = "",
    chat_name: str = "",
    chat_username: str = "",
    source_server_ids: list[str] | None = None,
    chat_timestamp: str = "",
    internal_reason: str = "",
    client_facing_explanation: str = "",
    evidence_paths: list[str] | None = None,
    superseded_by_server_id: str = "",
    superseded_at: str = "",
    target_milestone: str = "",
    question_for_client: str = "",
    reset_reported_on_status_change: bool = True,
) -> dict[str, Any]:
    """Create or update a decision record in <repo>/.scratch/wechat-audit/decisions.json."""
    repo = Path(repo_path).expanduser().resolve()
    if not repo.is_dir():
        raise FileNotFoundError(f"目标项目目录不存在：{repo}")

    data = _load_ledger_data(repo)
    items = data["decisions"]

    clean_did = str(decision_id or "").strip()
    clean_rid = str(req_id or "").strip()
    existing_idx = -1
    if clean_did:
        for idx, it in enumerate(items):
            if str(it.get("decision_id") or "").strip().casefold() == clean_did.casefold():
                existing_idx = idx
                break
    if existing_idx < 0 and clean_rid:
        for idx, it in enumerate(items):
            if str(it.get("req_id") or "").strip().casefold() == clean_rid.casefold():
                existing_idx = idx
                break

    now_s = _now_str()
    existing = dict(items[existing_idx]) if existing_idx >= 0 else {}
    final_status = str(status or existing.get("status") or "").strip().upper()
    if final_status not in VALID_DECISION_STATUSES:
        raise ValueError(f"无效决策状态「{final_status}」，允许值为：{VALID_DECISION_STATUSES}")

    final_title = str(title or existing.get("title") or "").strip()
    if not final_title:
        raise ValueError("新建或更新决策记录时 title 不能为空。")

    final_internal_reason = (
        str(internal_reason).strip() if internal_reason != "" else str(existing.get("internal_reason") or "").strip()
    )
    if final_status == "INTENTIONAL_DEVIATION" and not final_internal_reason:
        raise ValueError("状态为 INTENTIONAL_DEVIATION（有意偏离/保留）时，必须填写 internal_reason 说明原因。")

    merged_sids: list[str] = list(existing.get("source_server_ids") or [])
    if source_server_ids is not None:
        for sid in source_server_ids:
            s = str(sid or "").strip()
            if s and s not in merged_sids:
                merged_sids.append(s)

    merged_paths: list[str] = list(existing.get("evidence_paths") or [])
    if evidence_paths is not None:
        for ep in evidence_paths:
            p = str(ep or "").strip()
            if p and p not in merged_paths:
                merged_paths.append(p)

    prev_status = str(existing.get("status") or "")
    reported_at = str(existing.get("reported_at") or "")
    if existing_idx >= 0 and reset_reported_on_status_change and prev_status != final_status:
        reported_at = ""

    decided_at = str(existing.get("decided_at") or "")
    if existing_idx < 0 or prev_status != final_status:
        decided_at = now_s

    record = {
        "decision_id": existing.get("decision_id") or clean_did or _next_decision_id(items),
        "req_id": clean_rid or str(existing.get("req_id") or ""),
        "module": str(module or existing.get("module") or "通用").strip(),
        "title": final_title,
        "status": final_status,
        "chat_name": str(chat_name or existing.get("chat_name") or "").strip(),
        "chat_username": str(chat_username or existing.get("chat_username") or "").strip(),
        "source_server_ids": merged_sids,
        "chat_timestamp": str(chat_timestamp or existing.get("chat_timestamp") or "").strip(),
        "internal_reason": final_internal_reason,
        "client_facing_explanation": (
            str(client_facing_explanation).strip()
            if client_facing_explanation != ""
            else str(existing.get("client_facing_explanation") or "").strip()
        ),
        "evidence_paths": merged_paths,
        "superseded_by_server_id": str(superseded_by_server_id or existing.get("superseded_by_server_id") or "").strip(),
        "superseded_at": str(superseded_at or existing.get("superseded_at") or "").strip(),
        "target_milestone": str(target_milestone or existing.get("target_milestone") or "").strip(),
        "question_for_client": str(question_for_client or existing.get("question_for_client") or "").strip(),
        "decided_at": decided_at,
        "reported_at": reported_at,
        "created_at": str(existing.get("created_at") or now_s),
        "updated_at": now_s,
    }

    if existing_idx >= 0:
        items[existing_idx] = record
        action = "updated"
    else:
        items.append(record)
        action = "created"

    jpath, mpath = _save_ledger(repo, data)
    return {
        "ok": True,
        "action": action,
        "decision": record,
        "ledger_json_path": str(jpath),
        "ledger_md_path": str(mpath),
    }


def _extract_keywords(item: dict[str, Any]) -> list[str]:
    raw_text = f"{item.get('module') or ''} {item.get('title') or ''}"
    tokens: list[str] = []
    for tok in _TOKEN_RE.findall(raw_text):
        low = tok.casefold()
        if low in _STOP_WORDS:
            continue
        # For pure CJK runs > 4 chars, emit overlapping 2-char & 3-char terms plus full token
        if re.fullmatch(r"[\u4e00-\u9fff]+", tok) and len(tok) > 4:
            if tok not in tokens:
                tokens.append(tok)
            for n in (2, 3):
                for i in range(len(tok) - n + 1):
                    sub = tok[i : i + n]
                    if sub not in _STOP_WORDS and sub not in tokens:
                        tokens.append(sub)
        elif tok not in tokens:
            tokens.append(tok)
    return tokens


def check_reopened_decisions(
    repo_path: str | Path,
    *,
    chat: str = "",
    auto_sync: bool = True,
    limit_scan: int = 300,
    out_dir: str | Path | None = None,
    state_path: str | Path | None = None,
) -> dict[str, Any]:
    """Detect client messages sent AFTER decided_at that appear to revisit settled decisions."""
    data = _load_ledger_data(repo_path)
    watch_statuses = {"INTENTIONAL_DEVIATION", "DEFERRED", "DONE"}
    targets = [it for it in data["decisions"] if str(it.get("status") or "") in watch_statuses]
    if not targets:
        return {"checked_decisions": 0, "reopen_candidates": [], "message": "账本中暂无需要巡检的已裁决条目。"}

    recent = chat_bridge.get_recent_messages(
        chat=chat,
        repo_path=repo_path,
        limit=min(max(1, int(limit_scan or 300)), 200),
        auto_sync=auto_sync,
        include_system=False,
        out_dir=out_dir,
        state_path=state_path,
    )
    msgs = recent.get("messages") or []

    candidates: list[dict[str, Any]] = []
    for it in targets:
        decided_at = str(it.get("decided_at") or "").strip()
        if not decided_at:
            continue
        keywords = _extract_keywords(it)
        src_sids = {str(s).strip() for s in (it.get("source_server_ids") or []) if str(s).strip()}
        mod = str(it.get("module") or "").strip()

        matched_msgs: list[dict[str, Any]] = []
        reasons: list[str] = []
        for m in msgs:
            if m.get("is_self") is True:
                continue
            mtime = str(m.get("time") or "")
            if not mtime or mtime <= decided_at:
                continue
            text = str(m.get("text") or "")
            text_low = text.casefold()

            hit_sids = [sid for sid in src_sids if sid in text]
            hit_kw = [kw for kw in keywords if kw.casefold() in text_low]

            is_hit = False
            if hit_sids:
                is_hit = True
                reasons.append(f"引用原消息 #{hit_sids[0]}")
            elif len(hit_kw) >= 2:
                is_hit = True
                reasons.append("命中关键词: " + ", ".join(hit_kw[:4]))
            elif mod and mod not in _STOP_WORDS and mod.casefold() in text_low and hit_kw:
                is_hit = True
                reasons.append(f"命中模块「{mod}」及关联词: {', '.join(hit_kw[:3])}")

            if is_hit:
                matched_msgs.append({
                    "server_id": m.get("server_id"),
                    "time": mtime,
                    "sender": m.get("sender"),
                    "text": text[:240],
                })

        if matched_msgs:
            candidates.append({
                "decision_id": it.get("decision_id"),
                "req_id": it.get("req_id"),
                "status": it.get("status"),
                "title": it.get("title"),
                "decided_at": decided_at,
                "match_reasons": sorted(set(reasons)),
                "matched_messages": matched_msgs,
            })

    return {
        "chat_name": recent.get("chat_name"),
        "sync_status": recent.get("sync_status"),
        "stale": recent.get("stale"),
        "checked_decisions": len(targets),
        "scanned_messages": len(msgs),
        "reopen_candidates": candidates,
    }


def _strip_markdown_for_wechat(text: str) -> str:
    s = str(text or "").strip()
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"__([^_]+)__", r"\1", s)
    s = re.sub(r"^#{1,6}\s+", "", s, flags=re.MULTILINE)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def generate_reply_draft(
    repo_path: str | Path,
    *,
    since_last_report: bool = True,
    include_statuses: list[str] | None = None,
    greeting: str = "",
    closing: str = "",
    include_profile_guidance: bool = True,
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Generate a plain-text WeChat group reply draft without leaking internal_reason."""
    data = _load_ledger_data(repo_path)
    allowed = (
        {str(s).strip().upper() for s in include_statuses if str(s).strip()}
        if include_statuses
        else set(_DEFAULT_DRAFT_STATUSES)
    )

    selected: list[dict[str, Any]] = []
    for it in data["decisions"]:
        st = str(it.get("status") or "").upper()
        if st not in allowed:
            continue
        if since_last_report:
            rep = str(it.get("reported_at") or "")
            upd = str(it.get("updated_at") or "")
            if rep and upd <= rep:
                continue
        selected.append(it)

    done_items = [it for it in selected if it["status"] == "DONE"]
    dev_items = [it for it in selected if it["status"] == "INTENTIONAL_DEVIATION"]
    def_items = [it for it in selected if it["status"] == "DEFERRED"]
    conf_items = [it for it in selected if it["status"] == "NEEDS_CONFIRM"]

    warnings: list[str] = []
    sections: list[str] = []
    if greeting.strip():
        sections.append(_strip_markdown_for_wechat(greeting))

    included_ids: list[str] = []

    if done_items:
        blk = ["【本次已完成】"]
        for i, it in enumerate(done_items, 1):
            expl = _strip_markdown_for_wechat(it.get("client_facing_explanation") or "")
            title = _strip_markdown_for_wechat(it.get("title") or "")
            line = f"{i}. {title}" + (f"：{expl}" if expl else "")
            blk.append(line)
            included_ids.append(it["decision_id"])
        sections.append("\n".join(blk))

    if dev_items:
        blk = ["【按设计保留 / 调整说明】"]
        idx_num = 1
        for it in dev_items:
            title = _strip_markdown_for_wechat(it.get("title") or "")
            expl = _strip_markdown_for_wechat(it.get("client_facing_explanation") or "")
            if not expl:
                warnings.append(
                    f"{it['decision_id']}（{title}）为 INTENTIONAL_DEVIATION 但缺少 client_facing_explanation，"
                    "为避免泄露内部技术理由已跳过正文输出，请先补齐对外口径。"
                )
                continue
            blk.append(f"{idx_num}. {title}：{expl}")
            idx_num += 1
            included_ids.append(it["decision_id"])
        if len(blk) > 1:
            sections.append("\n".join(blk))

    if def_items:
        blk = ["【已排入后续处理】"]
        for i, it in enumerate(def_items, 1):
            title = _strip_markdown_for_wechat(it.get("title") or "")
            ms = _strip_markdown_for_wechat(it.get("target_milestone") or "")
            expl = _strip_markdown_for_wechat(it.get("client_facing_explanation") or "")
            tail = f"（计划：{ms}）" if ms else ""
            if expl:
                tail = f"：{expl}{tail}"
            blk.append(f"{i}. {title}{tail}")
            included_ids.append(it["decision_id"])
        sections.append("\n".join(blk))

    if conf_items:
        blk = ["【需要您确认】"]
        for i, it in enumerate(conf_items, 1):
            q = _strip_markdown_for_wechat(it.get("question_for_client") or "")
            title = _strip_markdown_for_wechat(it.get("title") or "")
            blk.append(f"{i}. {q or title}")
            included_ids.append(it["decision_id"])
        sections.append("\n".join(blk))

    if closing.strip() and included_ids:
        sections.append(_strip_markdown_for_wechat(closing))

    draft_text = "\n\n".join(sections).strip()
    result: dict[str, Any] = {
        "draft_text": draft_text,
        "included_decision_ids": included_ids,
        "counts": {
            "DONE": len(done_items),
            "INTENTIONAL_DEVIATION": len(dev_items),
            "DEFERRED": len(def_items),
            "NEEDS_CONFIRM": len(conf_items),
            "total_included": len(included_ids),
        },
        "warnings": warnings,
    }
    if include_profile_guidance:
        guidance = customer_profile.get_reply_profile_guidance(repo_path, out_dir=out_dir)
        if guidance is not None:
            result["profile_guidance"] = guidance
    return result


def mark_decisions_reported(
    repo_path: str | Path,
    decision_ids: list[str],
    *,
    reported_at: str = "",
) -> dict[str, Any]:
    """Advance reported_at watermark for specified decision IDs after sending group message."""
    repo = Path(repo_path).expanduser().resolve()
    data = _load_ledger_data(repo)
    wanted = {str(d or "").strip().casefold() for d in (decision_ids or []) if str(d or "").strip()}
    if not wanted:
        raise ValueError("decision_ids 不能为空。")

    stamp = str(reported_at or "").strip() or _now_str()
    updated_ids: list[str] = []
    for it in data["decisions"]:
        did = str(it.get("decision_id") or "").strip()
        if did.casefold() in wanted:
            it["reported_at"] = stamp
            it["updated_at"] = stamp
            updated_ids.append(did)

    missing = sorted(wanted - {d.casefold() for d in updated_ids})
    jpath, mpath = _save_ledger(repo, data)
    return {
        "ok": True,
        "reported_at": stamp,
        "updated_ids": updated_ids,
        "not_found_ids": missing,
        "ledger_json_path": str(jpath),
        "ledger_md_path": str(mpath),
    }
