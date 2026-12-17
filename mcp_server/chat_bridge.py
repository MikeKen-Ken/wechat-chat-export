# -*- coding: utf-8 -*-
"""Safe read-only/incremental WeChat chat bridge built atop exporter_core and scheduler."""
from __future__ import annotations

import json
import os
import re
import stat
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import app_config
import asr_engine
import export_range
import exporter_core
import scheduler

_REL_SINCE_RE = re.compile(r"^\s*(\d+)\s*([mhdwMHDW])\s*$")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATE_HM_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}$")
_DATE_HMS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}$")


def resolve_exports_dir(out_dir: str | Path | None = None) -> Path:
    """Resolve the active WeChat exports directory without hardcoding machine paths."""
    if out_dir:
        return Path(out_dir).expanduser().resolve()
    settings = app_config.load_settings()
    configured = str(settings.get("out_dir") or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    repo_root = Path(__file__).resolve().parent.parent
    sibling_exports = repo_root.parent / "wechat-chat-export" / "exports"
    if sibling_exports.is_dir():
        return sibling_exports.resolve()
    return (repo_root / "exports").resolve()


def mcp_sync_state_path(state_path: str | Path | None = None) -> Path:
    """Return path to the MCP sync state JSON storing fingerprint and cooldown timestamps."""
    if state_path:
        return Path(state_path).expanduser().resolve()
    return app_config.persistent_app_data_dir() / "mcp_sync_state.json"


def project_profile_path(repo_path: str | Path) -> Path:
    """Return project-local audit-profile.json path under <repo>/.scratch/wechat-audit/."""
    return Path(repo_path).expanduser().resolve() / ".scratch" / "wechat-audit" / "audit-profile.json"


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if path.exists():
        try:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
    os.replace(tmp, path)


def _load_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _load_sync_state(state_path: Path | None = None) -> dict[str, Any]:
    p = mcp_sync_state_path(state_path)
    data = _load_json_dict(p)
    if not isinstance(data.get("per_chat"), dict):
        data["per_chat"] = {}
    return data


def _save_sync_state(data: dict[str, Any], state_path: Path | None = None) -> None:
    p = mcp_sync_state_path(state_path)
    _atomic_write_json(p, data)


def _load_export_state_entries(exports_dir: Path) -> dict[str, dict[str, Any]]:
    raw = _load_json_dict(exports_dir / ".export_state.json")
    chats = raw.get("chats")
    if not isinstance(chats, dict):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for key, val in chats.items():
        if isinstance(val, dict):
            result[str(key)] = val
    return result


def _read_chat_meta_light(parsed_json_path: Path) -> dict[str, Any]:
    """Read metadata (and fallback message timestamps) from chat_full_parsed.json."""
    raw = _load_json_dict(parsed_json_path)
    if not raw:
        return {}
    msgs = raw.get("messages") if isinstance(raw.get("messages"), list) else []
    last_time = ""
    if msgs:
        last_time = str(msgs[-1].get("time") or "")
    pending_att = 0
    for m in msgs:
        if not isinstance(m, dict):
            continue
        med = m.get("media")
        if isinstance(med, dict) and med.get("available") is False:
            act = str(med.get("triage_action") or "").strip().lower()
            if act not in ("ignore", "ignored", "reuse", "manual"):
                pending_att += 1
    return {
        "chat_name": str(raw.get("chat_name") or parsed_json_path.parent.name),
        "username": str(raw.get("username") or "").strip(),
        "is_group": bool(raw.get("is_group")) or str(raw.get("username") or "").endswith("@chatroom"),
        "message_count": int(raw.get("message_count") or len(msgs)),
        "last_message_time": str(raw.get("last_message_time") or last_time),
        "parser_schema_version": int(raw.get("parser_schema_version") or 1),
    }


def _discover_chats(exports_dir: Path, schedule_cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Aggregate known chats from .export_state.json, schedule.json, and exports/*/."""
    sched = schedule_cfg if schedule_cfg is not None else scheduler.load_schedule()
    monitored_list = sched.get("chats") or []
    monitored_by_user: dict[str, dict[str, Any]] = {}
    monitored_by_name: dict[str, dict[str, Any]] = {}
    for mc in monitored_list:
        if not isinstance(mc, dict):
            continue
        u = str(mc.get("username") or "").strip()
        n = str(mc.get("name") or "").strip()
        if u:
            monitored_by_user[u] = mc
        if n:
            monitored_by_name[n.casefold()] = mc

    state_chats = _load_export_state_entries(exports_dir)
    records_by_key: dict[str, dict[str, Any]] = {}

    def _upsert_record(
        *,
        username: str,
        name: str,
        folder: str,
        chat_dir: Path | None,
        is_group: bool,
        last_message_time: str = "",
        message_count: int = 0,
        last_exported_at: str = "",
    ) -> None:
        key = username or f"folder:{folder}" if folder else f"name:{name.casefold()}"
        rec = records_by_key.get(key)
        is_mon = bool(
            (username and username in monitored_by_user)
            or (name and name.casefold() in monitored_by_name)
        )
        if rec is None:
            records_by_key[key] = {
                "name": name or username or folder,
                "username": username,
                "is_group": bool(is_group or username.endswith("@chatroom")),
                "folder": folder,
                "chat_dir": str(chat_dir) if chat_dir else "",
                "has_export": bool(chat_dir and (chat_dir / "chat_full_parsed.json").is_file()),
                "monitored": is_mon,
                "message_count": int(message_count or 0),
                "last_message_time": last_message_time,
                "last_exported_at": last_exported_at,
            }
            return
        if name and (not rec["name"] or rec["name"] == rec["username"] or rec["name"] == rec["folder"]):
            rec["name"] = name
        if username and not rec["username"]:
            rec["username"] = username
        if folder and not rec["folder"]:
            rec["folder"] = folder
        if chat_dir and (not rec["chat_dir"] or (chat_dir / "chat_full_parsed.json").is_file()):
            rec["chat_dir"] = str(chat_dir)
            rec["has_export"] = (chat_dir / "chat_full_parsed.json").is_file()
        rec["is_group"] = rec["is_group"] or bool(is_group)
        rec["monitored"] = rec["monitored"] or is_mon
        if message_count > rec["message_count"]:
            rec["message_count"] = int(message_count)
        if last_message_time and last_message_time > rec["last_message_time"]:
            rec["last_message_time"] = last_message_time
        if last_exported_at and last_exported_at > rec["last_exported_at"]:
            rec["last_exported_at"] = last_exported_at

    # 1. From .export_state.json
    for state_key, entry in state_chats.items():
        uname = str(entry.get("username") or (state_key if "@" in state_key or state_key.startswith("wxid_") else "")).strip()
        cname = str(entry.get("chat_name") or "").strip()
        folder = str(entry.get("output_dir_name") or cname or state_key).strip()
        cdir = (exports_dir / folder) if folder and (exports_dir / folder).is_dir() else None
        _upsert_record(
            username=uname,
            name=cname or folder,
            folder=folder,
            chat_dir=cdir,
            is_group=bool(entry.get("is_group")) or uname.endswith("@chatroom"),
            last_message_time=str(entry.get("last_message_time") or ""),
            message_count=int(entry.get("message_count") or 0),
            last_exported_at=str(entry.get("updated_at") or entry.get("last_exported_at") or ""),
        )

    # 2. From exports/*/chat_full_parsed.json
    if exports_dir.is_dir():
        for sub in sorted(exports_dir.iterdir(), key=lambda p: p.name):
            if not sub.is_dir() or sub.name.startswith("."):
                continue
            parsed_path = sub / "chat_full_parsed.json"
            if not parsed_path.is_file():
                continue
            meta = _read_chat_meta_light(parsed_path)
            _upsert_record(
                username=meta.get("username", ""),
                name=meta.get("chat_name") or sub.name,
                folder=sub.name,
                chat_dir=sub,
                is_group=bool(meta.get("is_group")),
                last_message_time=meta.get("last_message_time", ""),
                message_count=int(meta.get("message_count") or 0),
            )

    # 3. From schedule.json monitored chats (even if never exported yet)
    for mc in monitored_list:
        if not isinstance(mc, dict):
            continue
        uname = str(mc.get("username") or "").strip()
        cname = str(mc.get("name") or uname).strip()
        if not uname and not cname:
            continue
        # Only add if not already represented by username or name
        exists = any(
            (uname and r["username"] == uname)
            or (cname and r["name"].casefold() == cname.casefold())
            for r in records_by_key.values()
        )
        if not exists:
            _upsert_record(
                username=uname,
                name=cname,
                folder="",
                chat_dir=None,
                is_group=bool(mc.get("is_group")) or uname.endswith("@chatroom"),
            )

    items = list(records_by_key.values())
    items.sort(key=lambda x: (not x["monitored"], x["last_message_time"] == "", x["last_message_time"]), reverse=False)
    # Sort monitored & newest first cleanly
    items.sort(key=lambda x: (1 if x["monitored"] else 0, x["last_message_time"]), reverse=True)
    return items


def _read_project_default_chat(
    repo_path: str | Path | None,
    *,
    out_dir: str | Path | None = None,
) -> tuple[str, dict[str, Any]]:
    if not repo_path:
        return "", {}
    from mcp_server import customer_profile

    prof = customer_profile.get_project_binding(repo_path, out_dir=out_dir)
    dc = prof.get("default_chat")
    if isinstance(dc, dict):
        q = str(dc.get("username") or dc.get("name") or dc.get("folder") or "").strip()
        return q, prof
    if isinstance(dc, str):
        return dc.strip(), prof
    return "", prof


def resolve_chat_target(
    chat: str = "",
    *,
    repo_path: str | Path | None = None,
    out_dir: str | Path | None = None,
    schedule_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve chat name/username using explicit arg -> project profile -> single monitored chat."""
    exports_dir = resolve_exports_dir(out_dir)
    sched = schedule_cfg if schedule_cfg is not None else scheduler.load_schedule()
    chats = _discover_chats(exports_dir, schedule_cfg=sched)

    query = str(chat or "").strip()
    source = "argument"
    if not query and repo_path:
        prof_q, _ = _read_project_default_chat(repo_path, out_dir=exports_dir)
        if prof_q:
            query = prof_q
            source = "project_profile"

    if not query:
        monitored = [c for c in chats if c["monitored"]]
        if len(monitored) == 1:
            chosen = dict(monitored[0])
            chosen["resolved_via"] = "single_monitored_chat"
            return chosen
        if len(chats) == 1:
            chosen = dict(chats[0])
            chosen["resolved_via"] = "single_exported_chat"
            return chosen
        names = [f"{c['name']} ({c['username'] or c['folder']})" for c in chats[:10]]
        raise ValueError(
            "未指定 chat，且当前项目未绑定 default_chat（或多个会话可选）。"
            f"请指定 chat 参数或先调用 wechat_bind_project_chat。可选会话：{names}"
        )

    q_low = query.casefold()
    # 1. Exact username match
    exact_u = [c for c in chats if c["username"] and c["username"].casefold() == q_low]
    if len(exact_u) == 1:
        return {**exact_u[0], "resolved_via": source}

    # 2. Exact name or folder match
    exact_nf = [
        c for c in chats
        if c["name"].casefold() == q_low or (c["folder"] and c["folder"].casefold() == q_low)
    ]
    if len(exact_nf) == 1:
        return {**exact_nf[0], "resolved_via": source}
    if len(exact_nf) > 1:
        cands = [f"{c['name']} ({c['username'] or c['folder']})" for c in exact_nf]
        raise ValueError(f"会话名「{query}」命中多个同名对象，请改传稳定 username：{cands}")

    # 3. Substring match
    partial = [
        c for c in chats
        if q_low in c["name"].casefold()
        or (c["username"] and q_low in c["username"].casefold())
        or (c["folder"] and q_low in c["folder"].casefold())
    ]
    if len(partial) == 1:
        return {**partial[0], "resolved_via": source}
    if len(partial) > 1:
        cands = [f"{c['name']} ({c['username'] or c['folder']})" for c in partial[:10]]
        raise ValueError(f"关键词「{query}」匹配到多个会话，请进一步明确：{cands}")

    # 4. If chat wasn't exported yet and user passed a literal name/username, allow sync_chat to query WeChat DB
    return {
        "name": query,
        "username": query if ("@" in query or query.startswith("wxid_")) else "",
        "is_group": query.endswith("@chatroom"),
        "folder": "",
        "chat_dir": "",
        "has_export": False,
        "monitored": False,
        "message_count": 0,
        "last_message_time": "",
        "last_exported_at": "",
        "resolved_via": f"{source}_unexported_literal",
    }


def list_chats(
    *,
    repo_path: str | Path | None = None,
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    """List known/monitored chats and passively check if WeChat DB fingerprint changed."""
    exports_dir = resolve_exports_dir(out_dir)
    settings = app_config.load_settings()
    sched = scheduler.load_schedule()
    db_dir = str(settings.get("db_dir") or "").strip() or None

    chats = _discover_chats(exports_dir, schedule_cfg=sched)
    bound_q, _ = _read_project_default_chat(repo_path, out_dir=exports_dir)
    for c in chats:
        is_bound = bool(
            bound_q and (
                bound_q.casefold() == c["username"].casefold()
                or bound_q.casefold() == c["name"].casefold()
                or (c["folder"] and bound_q.casefold() == c["folder"].casefold())
            )
        )
        c["bound_to_project"] = is_bound

    wechat_running = scheduler.is_wechat_running()
    cur_fp = scheduler.compute_wechat_message_db_fingerprint(db_dir) if wechat_running else ""
    sync_state = _load_sync_state()
    last_known_fp = str(sync_state.get("last_db_fingerprint") or sched.get("last_db_fingerprint") or "")
    has_unsynced = bool(cur_fp and last_known_fp and cur_fp != last_known_fp) or bool(cur_fp and not last_known_fp)

    return {
        "exports_dir": str(exports_dir),
        "wechat_running": wechat_running,
        "has_unsynced_db_changes": has_unsynced,
        "last_scheduled_run_at": str(sched.get("last_run_at") or ""),
        "last_mcp_sync_at": str(sync_state.get("last_sync_at") or ""),
        "project_default_chat": bound_q,
        "chats": chats,
    }


def _chat_state_key(target: dict[str, Any]) -> str:
    return str(target.get("username") or target.get("name") or target.get("folder") or "default").strip()


def sync_chat(
    chat: str = "",
    *,
    repo_path: str | Path | None = None,
    include_media: bool = True,
    transcribe_voices: bool = True,
    force: bool = False,
    cooldown_seconds: int = 60,
    out_dir: str | Path | None = None,
    state_path: str | Path | None = None,
) -> dict[str, Any]:
    """Safely run incremental export for a single target chat with fingerprint + cooldown guards."""
    exports_dir = resolve_exports_dir(out_dir)
    settings = app_config.load_settings()
    sched = scheduler.load_schedule()
    target = resolve_chat_target(chat, repo_path=repo_path, out_dir=exports_dir, schedule_cfg=sched)
    key = _chat_state_key(target)

    if not scheduler.is_wechat_running():
        return {
            "ok": True,
            "stale": True,
            "sync_status": "wechat_not_running",
            "message": "微信未运行，跳过增量同步，将返回本地已有导出快照。",
            "chat_name": target["name"],
            "username": target["username"],
            "chat_dir": target["chat_dir"],
            "added_messages": 0,
        }

    db_dir = str(settings.get("db_dir") or "").strip() or None
    cur_fp = scheduler.compute_wechat_message_db_fingerprint(db_dir)
    sync_state = _load_sync_state(state_path)
    chat_entry = sync_state.get("per_chat", {}).get(key) or {}
    chat_last_fp = str(chat_entry.get("last_db_fingerprint") or "")
    sched_last_fp = str(sched.get("last_db_fingerprint") or "")
    has_local_export = bool(target.get("has_export"))
    local_schema_ver = 1
    if has_local_export and target.get("chat_dir"):
        hdr = export_range._peek_parsed_json_header(Path(target["chat_dir"]) / "chat_full_parsed.json")
        local_schema_ver = int(hdr.get("parser_schema_version") or 1)
    synced_schema_ver = int(chat_entry.get("parser_schema_version") or 1)
    schema_current = (
        local_schema_ver >= export_range.PARSER_SCHEMA_VERSION
        or synced_schema_ver >= export_range.PARSER_SCHEMA_VERSION
    )

    if not force and cur_fp and has_local_export and schema_current:
        if cur_fp == chat_last_fp or (target.get("monitored") and cur_fp == sched_last_fp):
            return {
                "ok": True,
                "stale": False,
                "sync_status": "fingerprint_unchanged",
                "message": "微信消息库指纹未变化，已毫秒跳过（未扫描进程内存）。",
                "chat_name": target["name"],
                "username": target["username"],
                "chat_dir": target["chat_dir"],
                "added_messages": 0,
            }

    now_epoch = time.time()
    last_epoch = float(chat_entry.get("last_sync_epoch") or 0.0)
    if not force and cooldown_seconds > 0 and has_local_export and schema_current and last_epoch > 0:
        elapsed = now_epoch - last_epoch
        if elapsed < cooldown_seconds:
            rem = max(1, int(round(cooldown_seconds - elapsed)))
            return {
                "ok": True,
                "stale": True,
                "sync_status": "cooldown_cached",
                "cooldown_remaining_sec": rem,
                "message": f"距上次内存读库不足 {cooldown_seconds} 秒（剩余 {rem} 秒），已防抖返回本地快照。",
                "chat_name": target["name"],
                "username": target["username"],
                "chat_dir": target["chat_dir"],
                "added_messages": 0,
            }

    gpu_engine_dir = str(settings.get("gpu_engine_dir") or "").strip() or None
    raw_asr = str(settings.get("asr_model") or "").strip()
    asr_model = raw_asr or asr_engine.default_asr_model(gpu_engine_dir)
    export_target = {
        "name": target["name"],
        "username": target["username"],
        "is_group": bool(target["is_group"]),
    }

    try:
        with scheduler._acquire_schedule_lock(scheduler.schedule_lock_path()):
            try:
                res = exporter_core.export_selected_chats(
                    [export_target],
                    out_root=str(exports_dir),
                    progress=None,
                    export_images=bool(include_media),
                    export_files=bool(include_media),
                    export_voices=bool(include_media or transcribe_voices),
                    export_videos=bool(include_media),
                    transcribe_voices=bool(transcribe_voices),
                    db_dir=db_dir,
                    incremental=True,
                    asr_model=asr_model,
                    asr_hotwords=str(settings.get("asr_hotwords") or "").strip(),
                    retranscribe=False,
                    llm_compact=bool(settings.get("llm_compact", True)),
                    split_chars=int(settings.get("split_chars", 50000)),
                    overwrite_existing=True,
                    gpu_engine_dir=gpu_engine_dir,
                    allow_repair_only_asr=False,
                    fallback_on_asr_startup_error=True,
                )
            finally:
                try:
                    asr_engine.close_all_active_gpu_recognizers()
                except Exception:
                    pass
    except scheduler.ScheduleBusyError as exc:
        return {
            "ok": True,
            "stale": True,
            "sync_status": "busy_locked",
            "message": f"{exc} 已返回本地已有导出快照。",
            "chat_name": target["name"],
            "username": target["username"],
            "chat_dir": target["chat_dir"],
            "added_messages": 0,
        }

    chats_res = res.get("chats") or []
    item = chats_res[0] if chats_res else {}
    item_status = str(item.get("status") or "")
    if item_status == "failed" or int(res.get("failed") or 0) > 0:
        err_msg = str(item.get("error") or "增量导出失败")
        return {
            "ok": False,
            "stale": True,
            "sync_status": "error",
            "message": err_msg,
            "chat_name": item.get("name") or target["name"],
            "username": item.get("username") or target["username"],
            "chat_dir": target["chat_dir"],
            "added_messages": 0,
        }

    now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    final_dir = str(item.get("output_dir") or target["chat_dir"] or "")
    final_user = str(item.get("username") or target["username"] or "").strip()
    final_name = str(item.get("name") or target["name"] or "").strip()
    final_key = final_user or final_name or key

    sync_state["last_sync_at"] = now_iso
    sync_state["last_db_fingerprint"] = cur_fp
    sync_state.setdefault("per_chat", {})[final_key] = {
        "chat_name": final_name,
        "username": final_user,
        "chat_dir": final_dir,
        "last_sync_at": now_iso,
        "last_sync_epoch": time.time(),
        "last_db_fingerprint": cur_fp,
        "parser_schema_version": export_range.PARSER_SCHEMA_VERSION,
    }
    if key != final_key:
        sync_state["per_chat"][key] = dict(sync_state["per_chat"][final_key])
    _save_sync_state(sync_state, state_path)

    added = int(item.get("added_message_count") or res.get("total_added_messages") or 0)
    upgraded = int(item.get("upgraded_parse_count") or 0)
    if added > 0:
        sync_status = "synced"
        sync_msg = f"已完成增量同步，新增 {added} 条消息。"
    elif upgraded > 0:
        sync_status = "synced"
        sync_msg = f"已校验微信库并升级解析 {upgraded} 条历史特殊消息。"
    else:
        sync_status = "up_to_date"
        sync_msg = "已校验微信库，无新增消息。"
    return {
        "ok": True,
        "stale": False,
        "sync_status": sync_status,
        "message": sync_msg,
        "chat_name": final_name,
        "username": final_user,
        "chat_dir": final_dir,
        "added_messages": added,
        "upgraded_messages": upgraded,
        "total_messages": int(item.get("message_count") or target.get("message_count") or 0),
        "missing_media_count": int(item.get("missing_media_count") or 0),
        "sensitive_cache_cleanup": res.get("sensitive_cache_cleanup", True),
    }


def parse_since_cutoff(since: str) -> str:
    """Parse ISO/date/relative time strings ('24h', '7d', '2026-12-10') into 'YYYY-MM-DD HH:MM:SS'."""
    raw = str(since or "").strip()
    if not raw:
        return ""
    rel = _REL_SINCE_RE.match(raw)
    if rel:
        val = int(rel.group(1))
        unit = rel.group(2).lower()
        delta = {
            "m": timedelta(minutes=val),
            "h": timedelta(hours=val),
            "d": timedelta(days=val),
            "w": timedelta(weeks=val),
        }[unit]
        return (datetime.now() - delta).strftime("%Y-%m-%d %H:%M:%S")
    if _DATE_ONLY_RE.match(raw):
        return f"{raw} 00:00:00"
    if _DATE_HM_RE.match(raw):
        return raw.replace("T", " ") + ":00"
    if _DATE_HMS_RE.match(raw):
        return raw.replace("T", " ")
    raise ValueError(f"无法解析 since 时间格式「{raw}」，请使用 YYYY-MM-DD / YYYY-MM-DD HH:MM:SS / 24h / 7d。")


def _stable_msg_id(msg: dict[str, Any]) -> str:
    sid = msg.get("server_id")
    if sid is not None and str(sid).strip() not in ("", "0", "None", "null"):
        return str(sid).strip()
    return f"local:{msg.get('local_id')}:{msg.get('sort_seq')}"


def load_chat_messages(chat_dir: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    parsed_path = Path(chat_dir) / "chat_full_parsed.json"
    if not parsed_path.is_file():
        raise FileNotFoundError(f"未找到导出文件：{parsed_path}")
    data = json.loads(parsed_path.read_text(encoding="utf-8-sig"))
    msgs = data.get("messages")
    if not isinstance(msgs, list):
        msgs = []
    return data, msgs


def format_compact_message(msg: dict[str, Any], chat_dir: Path | None = None) -> dict[str, Any]:
    """Format a parsed message into a compact LLM-friendly dictionary."""
    content = str(msg.get("content") or "").strip()
    transcript = str(msg.get("transcript") or "").strip()
    if not transcript and isinstance(msg.get("media"), dict):
        transcript = str(msg["media"].get("transcript") or "").strip()

    if transcript and content and transcript not in content:
        text = f"{content} [语音转写: {transcript}]"
    elif transcript:
        text = f"[语音转写] {transcript}"
    else:
        text = content

    media_out: dict[str, Any] | None = None
    med = msg.get("media")
    if isinstance(med, dict):
        rel_path = med.get("path")
        abs_path = ""
        if rel_path and chat_dir is not None:
            p = Path(str(rel_path))
            abs_path = str(p if p.is_absolute() else (chat_dir / p))
        media_out = {
            "kind": med.get("kind"),
            "available": med.get("available"),
            "path": str(rel_path) if rel_path else None,
            "abs_path": abs_path or None,
            "reason": med.get("reason"),
            "triage_action": med.get("triage_action"),
        }
        if med.get("file_name"):
            media_out["file_name"] = med.get("file_name")

    out = {
        "server_id": _stable_msg_id(msg),
        "time": str(msg.get("time") or ""),
        "sender": str(msg.get("sender") or ""),
        "is_self": msg.get("is_self"),
        "type": str(msg.get("type") or ""),
        "text": text,
        "transcript": transcript or None,
        "media": media_out,
    }
    for opt_key in ("pay_info", "forwarded_messages", "call_info", "location_info", "card_info"):
        if msg.get(opt_key) is not None:
            out[opt_key] = msg[opt_key]
    return out


def _is_system_message(msg: dict[str, Any]) -> bool:
    is_sys = str(msg.get("sender_status") or "") == "system" or str(msg.get("type") or "") == "系统消息"
    if not is_sys:
        return False
    content = str(msg.get("content") or "").strip()
    if content.startswith("[撤回]") or "撤回了一条消息" in content or "recalled a message" in content.lower():
        return False
    if any(kw in content for kw in ("转账", "收款", "已收钱", "退还", "红包")):
        return False
    return True


def get_recent_messages(
    chat: str = "",
    *,
    repo_path: str | Path | None = None,
    since: str = "",
    limit: int = 50,
    auto_sync: bool = True,
    transcribe_voices: bool = True,
    include_system: bool = False,
    cooldown_seconds: int = 60,
    out_dir: str | Path | None = None,
    state_path: str | Path | None = None,
) -> dict[str, Any]:
    """Read recent messages for a chat, optionally running safe on-demand incremental sync first."""
    exports_dir = resolve_exports_dir(out_dir)
    cutoff = parse_since_cutoff(since)
    bounded_limit = max(1, min(int(limit or 50), 200))

    sync_info: dict[str, Any] = {
        "sync_status": "skipped_auto_sync",
        "stale": False,
        "added_messages": 0,
    }
    if auto_sync:
        sync_info = sync_chat(
            chat,
            repo_path=repo_path,
            include_media=True,
            transcribe_voices=transcribe_voices,
            cooldown_seconds=cooldown_seconds,
            out_dir=exports_dir,
            state_path=state_path,
        )

    target = resolve_chat_target(chat, repo_path=repo_path, out_dir=exports_dir)
    cdir_str = str(sync_info.get("chat_dir") or target.get("chat_dir") or "")
    if not cdir_str:
        raise FileNotFoundError(
            f"会话「{target['name']}」尚无本地导出目录；"
            f"同步状态：{sync_info.get('sync_status')} ({sync_info.get('message', '')})"
        )
    chat_dir = Path(cdir_str)
    data, raw_msgs = load_chat_messages(chat_dir)

    filtered: list[dict[str, Any]] = []
    pending_att = 0
    for m in raw_msgs:
        if not isinstance(m, dict):
            continue
        med = m.get("media")
        if isinstance(med, dict) and med.get("available") is False:
            act = str(med.get("triage_action") or "").strip().lower()
            if act not in ("ignore", "ignored", "reuse", "manual"):
                pending_att += 1
        if not include_system and _is_system_message(m):
            continue
        mtime = str(m.get("time") or "")
        if cutoff and mtime and mtime < cutoff:
            continue
        filtered.append(m)

    sliced = filtered[-bounded_limit:]
    compact_msgs = [format_compact_message(m, chat_dir) for m in sliced]
    last_msg_time = str(raw_msgs[-1].get("time") or "") if raw_msgs else ""

    return {
        "chat_name": str(data.get("chat_name") or target["name"]),
        "username": str(data.get("username") or target["username"]),
        "is_group": bool(data.get("is_group")) or target["is_group"],
        "chat_dir": str(chat_dir),
        "sync_status": sync_info.get("sync_status"),
        "sync_message": sync_info.get("message", ""),
        "stale": bool(sync_info.get("stale")),
        "added_messages": int(sync_info.get("added_messages") or 0),
        "total_messages": len(raw_msgs),
        "matched_after_since": len(filtered),
        "returned_count": len(compact_msgs),
        "since_cutoff": cutoff,
        "last_message_time": last_msg_time,
        "pending_attachments_count": pending_att,
        "messages": compact_msgs,
    }


def _match_query(haystack: str, query: str) -> bool:
    q = str(query or "").strip().casefold()
    if not q:
        return True
    or_branches = [b.strip() for b in q.split("|") if b.strip()]
    for branch in or_branches:
        terms = [t for t in branch.split() if t]
        if terms and all(term in haystack for term in terms):
            return True
    return False


def search_messages(
    chat: str = "",
    *,
    repo_path: str | Path | None = None,
    query: str = "",
    since: str = "",
    limit: int = 30,
    auto_sync: bool = False,
    out_dir: str | Path | None = None,
    state_path: str | Path | None = None,
) -> dict[str, Any]:
    """Search chat history with AND (space) and OR (|) terms, returning +/-1 context."""
    q = str(query or "").strip()
    if not q:
        raise ValueError("query 不能为空。")

    exports_dir = resolve_exports_dir(out_dir)
    cutoff = parse_since_cutoff(since)
    bounded_limit = max(1, min(int(limit or 30), 100))

    sync_info: dict[str, Any] = {"sync_status": "skipped_auto_sync", "stale": False}
    if auto_sync:
        sync_info = sync_chat(chat, repo_path=repo_path, out_dir=exports_dir, state_path=state_path)

    target = resolve_chat_target(chat, repo_path=repo_path, out_dir=exports_dir)
    cdir_str = str(sync_info.get("chat_dir") or target.get("chat_dir") or "")
    if not cdir_str:
        raise FileNotFoundError(f"会话「{target['name']}」尚无本地导出目录。")
    chat_dir = Path(cdir_str)
    data, raw_msgs = load_chat_messages(chat_dir)

    hits: list[dict[str, Any]] = []
    for idx, m in enumerate(raw_msgs):
        if not isinstance(m, dict):
            continue
        mtime = str(m.get("time") or "")
        if cutoff and mtime and mtime < cutoff:
            continue
        compact = format_compact_message(m, chat_dir)
        med = compact.get("media") or {}
        pay = compact.get("pay_info") or {}
        haystack = " ".join([
            compact["sender"],
            compact["text"],
            str(med.get("file_name") or ""),
            str(med.get("path") or ""),
            str(pay.get("transfer_id") or ""),
            str(pay.get("transaction_id") or ""),
        ]).casefold()
        if not _match_query(haystack, q):
            continue

        ctx_before = format_compact_message(raw_msgs[idx - 1], chat_dir) if idx > 0 else None
        ctx_after = format_compact_message(raw_msgs[idx + 1], chat_dir) if idx + 1 < len(raw_msgs) else None
        hits.append({
            "message": compact,
            "context_before": {
                "time": ctx_before["time"],
                "sender": ctx_before["sender"],
                "text": ctx_before["text"][:160],
            } if ctx_before else None,
            "context_after": {
                "time": ctx_after["time"],
                "sender": ctx_after["sender"],
                "text": ctx_after["text"][:160],
            } if ctx_after else None,
        })

    total_hits = len(hits)
    trimmed = hits[-bounded_limit:]
    return {
        "chat_name": str(data.get("chat_name") or target["name"]),
        "username": str(data.get("username") or target["username"]),
        "query": q,
        "since_cutoff": cutoff,
        "total_hits": total_hits,
        "returned_count": len(trimmed),
        "hits": trimmed,
    }


def _check_gitignore_covers_scratch(repo: Path) -> bool:
    gi = repo / ".gitignore"
    if not gi.is_file():
        return False
    try:
        lines = [
            ln.strip().replace("\\", "/")
            for ln in gi.read_text(encoding="utf-8-sig", errors="replace").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
    except OSError:
        return False
    for ln in lines:
        norm = ln.lstrip("/")
        if norm in (".scratch", ".scratch/", ".scratch/*", ".scratch/wechat-audit", ".scratch/wechat-audit/"):
            return True
    return False


def bind_project_chat(
    repo_path: str | Path,
    chat: str = "",
    *,
    customer_id: str = "",
    customer_name: str = "",
    extra_chats: list[str] | None = None,
    notes: str = "",
    out_dir: str | Path | None = None,
    write_repo_file: bool = False,
) -> dict[str, Any]:
    """Bind project -> WeChat chat/customer in global audit.db (zero repo footprint by default)."""
    repo = Path(repo_path).expanduser().resolve()
    if not repo.is_dir():
        raise FileNotFoundError(f"目标项目目录不存在：{repo}")

    chat_q = str(chat or "").strip()
    cid_q = str(customer_id or "").strip()
    cname_q = str(customer_name or "").strip()
    if not chat_q and not cid_q and not cname_q:
        raise ValueError("chat、customer_id、customer_name 至少填写一项。")

    exports_dir = resolve_exports_dir(out_dir)
    default_chat_obj: dict[str, Any] | None = None
    if chat_q:
        target = resolve_chat_target(chat_q, repo_path=None, out_dir=exports_dir)
        default_chat_obj = {
            "name": target["name"],
            "username": target["username"],
            "folder": target["folder"],
            "is_group": bool(target["is_group"]),
            "notes": str(notes or "").strip(),
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    from mcp_server import customer_profile

    up_res = customer_profile.upsert_project_binding(
        repo,
        customer_id=cid_q,
        customer_name=cname_q,
        default_chat=default_chat_obj,
        extra_chats=extra_chats,
        notes=notes,
        out_dir=exports_dir,
    )
    binding = up_res["binding"]
    eff_dc = binding.get("default_chat") or None
    eff_cid = str(binding.get("customer_id") or "")
    eff_cname = str(binding.get("customer_name") or "")
    eff_extra = list(binding.get("extra_chats") or [])

    prof_path = project_profile_path(repo)
    if write_repo_file:
        prof = _load_json_dict(prof_path)
        if eff_dc:
            prof["default_chat"] = eff_dc
        if eff_cid:
            prof["customer_id"] = eff_cid
        if eff_cname:
            prof["customer_name"] = eff_cname
        if eff_extra or extra_chats is not None:
            prof["extra_chats"] = eff_extra
        _atomic_write_json(prof_path, prof)

    covered = _check_gitignore_covers_scratch(repo)
    warn = ""
    if write_repo_file and not covered:
        warn = "提醒：目标仓库 .gitignore 尚未忽略 .scratch/wechat-audit/，请勿把决策账本或聊天信息提交到 Git。"
    return {
        "ok": True,
        "storage_mode": "repo_and_global" if write_repo_file else "global_zero_footprint",
        "profile_path": str(prof_path) if write_repo_file else f"{up_res['db_path']}#project_bindings",
        "default_chat": eff_dc,
        "customer_id": eff_cid,
        "customer_name": eff_cname,
        "extra_chats": eff_extra,
        "profile_sync": up_res["profile_sync"],
        "gitignore_covered": covered,
        "gitignore_warning": warn,
    }
