# -*- coding: utf-8 -*-
"""Per-chat Attachment Triage Ledger, replay projection, and offline artifact sync."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import unicodedata
import uuid

import export_range
from export_range import _low_type, msg_dedup_key
import llm_formatter

LEDGER_FILENAME = ".attachment_triage.json"
LEDGER_VERSION = 1
DEFAULT_IGNORE_REASON = "无需补齐"
VALID_STATUSES = frozenset({"ignored", "manual", "reused"})
MEDIA_KIND_SUBDIRS = {
    "image": "images",
    "file": "files",
    "voice": "voices",
    "video": "videos",
}
PREVIEWABLE_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"})


def serialize_msg_key(msg_or_key: dict | tuple | list) -> str:
    """Return a deterministic JSON string key wrapping export_range.msg_dedup_key."""
    if isinstance(msg_or_key, dict):
        key = msg_dedup_key(msg_or_key)
    elif isinstance(msg_or_key, (tuple, list)):
        if not msg_or_key or any(isinstance(x, (dict, list, tuple)) for x in msg_or_key):
            raise TypeError(f"Invalid message dedup key sequence: {msg_or_key!r}")
        key = tuple(msg_or_key)
    else:
        raise TypeError(f"Unsupported message key type: {type(msg_or_key).__name__}")
    return json.dumps(list(key), ensure_ascii=False, separators=(",", ":"))


def _ensure_writable(path: Path) -> None:
    if path.exists():
        try:
            mode = path.stat().st_mode
            if not (mode & stat.S_IWRITE):
                os.chmod(path, mode | stat.S_IWRITE)
        except OSError:
            pass


def _normalize_rel_path(rel_path: str | None) -> str | None:
    text = str(rel_path or "").strip().replace("\\", "/")
    return text or None


def _sanitize_record(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    status = str(raw.get("status") or "").strip()
    if status not in VALID_STATUSES:
        return None
    rel_path = _normalize_rel_path(raw.get("path"))
    if status in {"manual", "reused"} and not rel_path:
        return None
    if status == "ignored":
        rel_path = None
        reason = str(raw.get("reason") or "").strip() or DEFAULT_IGNORE_REASON
    else:
        reason = str(raw.get("reason") or "").strip()
    return {
        "status": status,
        "reason": reason,
        "path": rel_path,
        "kind": str(raw.get("kind") or "").strip(),
        "filename": str(raw.get("filename") or "").strip(),
        "source": str(raw.get("source") or "").strip(),
        "updated_at": str(raw.get("updated_at") or "").strip(),
    }


def load_triage_ledger(chat_dir: Path | str) -> dict:
    """Load chat_dir/.attachment_triage.json, degrading gracefully if missing or corrupt."""
    ledger_path = Path(chat_dir) / LEDGER_FILENAME
    empty = {"version": LEDGER_VERSION, "records": {}}
    if not ledger_path.is_file():
        return empty
    try:
        data = json.loads(ledger_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, json.JSONDecodeError):
        return empty
    if not isinstance(data, dict):
        return empty
    raw_records = data.get("records")
    if not isinstance(raw_records, dict):
        return empty
    records: dict[str, dict] = {}
    for key, raw_rec in raw_records.items():
        clean_key = str(key or "").strip()
        if not clean_key:
            continue
        sanitized = _sanitize_record(raw_rec)
        if sanitized is not None:
            records[clean_key] = sanitized
    return {"version": LEDGER_VERSION, "records": records}


def save_triage_ledger(chat_dir: Path | str, ledger: dict) -> Path:
    """Atomically persist chat_dir/.attachment_triage.json."""
    target_dir = Path(chat_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = target_dir / LEDGER_FILENAME
    raw_records = ledger.get("records") if isinstance(ledger, dict) else {}
    records: dict[str, dict] = {}
    if isinstance(raw_records, dict):
        for key, raw_rec in raw_records.items():
            clean_key = str(key or "").strip()
            if not clean_key:
                continue
            sanitized = _sanitize_record(raw_rec)
            if sanitized is not None:
                records[clean_key] = sanitized
    payload = {"version": LEDGER_VERSION, "records": records}

    fd, tmp_name = tempfile.mkstemp(prefix=".attachment_triage.", suffix=".tmp", dir=str(target_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        _ensure_writable(ledger_path)
        os.replace(tmp_path, ledger_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return ledger_path


@dataclass
class TriageReplayResult:
    """Result of replaying an Attachment Triage Ledger onto parsed messages."""

    messages: list[dict]
    ledger: dict
    ledger_changed: bool
    promoted_keys: set[str]
    cleared_keys: set[str]
    protected_paths: set[Path]
    protected_rel_paths: set[str]


def resolve_chat_media_path(chat_dir: Path | str, rel_path: str | None) -> Path | None:
    """Resolve rel_path inside chat_dir safely; return None on empty or escaping paths."""
    norm = _normalize_rel_path(rel_path)
    if not norm:
        return None
    base = Path(chat_dir).resolve()
    try:
        candidate = (base / Path(norm)).resolve()
    except OSError:
        return None
    if not candidate.is_relative_to(base) or candidate == base:
        return None
    return candidate


def _infer_media_kind(msg: dict, rec: dict | None = None) -> str:
    if rec and rec.get("kind"):
        return str(rec["kind"])
    media = msg.get("media") if isinstance(msg.get("media"), dict) else None
    if media and media.get("kind"):
        return str(media["kind"])
    lt = _low_type(msg.get("type_code"))
    if lt == 3:
        return "image"
    if lt == 34:
        return "voice"
    if lt in {43, 62}:
        return "video"
    if lt == 49 and str(msg.get("content") or "").startswith("[文件]"):
        return "file"
    mtype = str(msg.get("type") or "")
    if mtype == "图片":
        return "image"
    if mtype == "语音":
        return "voice"
    if mtype in {"视频", "视频号"}:
        return "video"
    if str(msg.get("content") or "").startswith("[文件]"):
        return "file"
    return "file"


def _strip_triage_fields(media: dict) -> None:
    for key in ("triage_status", "triage_reason", "triage_source"):
        media.pop(key, None)


def _build_available_triage_media(
    msg: dict,
    old_media: dict | None,
    rec: dict,
    rel_path: str,
) -> dict:
    kind = _infer_media_kind(msg, rec)
    ext = Path(rel_path).suffix.lower()
    out = dict(old_media) if isinstance(old_media, dict) else {}
    out["kind"] = kind
    out["available"] = True
    out["path"] = rel_path
    out.pop("reason", None)
    out.pop("triage_reason", None)
    out.pop("variant", None)

    filename = str(rec.get("filename") or out.get("name") or Path(rel_path).name).strip()
    if kind == "file" and filename:
        out["name"] = filename
    if kind == "image":
        out["previewable"] = ext in PREVIEWABLE_IMAGE_EXTS
    else:
        out["previewable"] = False

    if kind == "voice":
        if ext == ".wav":
            out["format"] = "wav"
            out["decoded"] = True
            out["silk_path"] = None
        elif ext == ".silk":
            out["format"] = "silk"
            out["decoded"] = False
            out["silk_path"] = rel_path
        else:
            out["format"] = ext.lstrip(".") or "audio"
            out["decoded"] = False
            out["silk_path"] = None
        transcript = str(msg.get("transcript") or out.get("transcript") or "").strip()
        if transcript:
            out["transcript"] = transcript
            tr_src = msg.get("transcript_source") or out.get("transcript_source")
            if tr_src:
                out["transcript_source"] = tr_src

    out["triage_status"] = rec["status"]
    default_src = "reused_chat_file" if rec["status"] == "reused" else "manual_file"
    out["triage_source"] = rec.get("source") or default_src
    return out


def _reset_to_pending_media(
    msg: dict,
    old_media: dict | None,
    rec: dict | None = None,
    *,
    reason: str = "未在本地缓存找到",
) -> dict:
    out = dict(old_media) if isinstance(old_media, dict) else {}
    out["kind"] = _infer_media_kind(msg, rec)
    out["available"] = False
    out["path"] = None
    out.pop("silk_path", None)
    out.pop("variant", None)
    out.pop("decoded", None)
    out["previewable"] = False
    _strip_triage_fields(out)
    if not str(out.get("reason") or "").strip():
        out["reason"] = reason
    return out


def replay_triage_ledger(
    messages: list[dict],
    ledger: dict | None,
    *,
    chat_dir: Path | str,
) -> TriageReplayResult:
    """Replay triage decisions onto messages, resolving WeChat cache conflicts & missing files."""
    base_dir = Path(chat_dir)
    raw_records = (ledger or {}).get("records") if isinstance(ledger, dict) else {}
    records: dict[str, dict] = {}
    if isinstance(raw_records, dict):
        for k, v in raw_records.items():
            sanitized = _sanitize_record(v)
            if sanitized is not None:
                records[str(k)] = sanitized

    promoted_keys: set[str] = set()
    cleared_keys: set[str] = set()
    protected_paths: set[Path] = set()
    protected_rel_paths: set[str] = set()
    ledger_changed = False
    out_messages: list[dict] = []

    for msg in messages or []:
        if not isinstance(msg, dict):
            out_messages.append(msg)
            continue
        msg_copy = dict(msg)
        old_media = msg_copy.get("media") if isinstance(msg_copy.get("media"), dict) else None
        skey = serialize_msg_key(msg_copy)
        rec = records.get(skey)

        if rec is None:
            if old_media is not None and old_media.get("triage_status"):
                triage_status = old_media.get("triage_status")
                if triage_status in {"manual", "reused"}:
                    msg_copy["media"] = _reset_to_pending_media(msg_copy, old_media)
                else:
                    cleaned = dict(old_media)
                    _strip_triage_fields(cleaned)
                    msg_copy["media"] = cleaned
            out_messages.append(msg_copy)
            continue

        wechat_available = bool(
            old_media
            and old_media.get("available") is True
            and old_media.get("path")
            and not old_media.get("triage_status")
        )
        status = rec["status"]

        if status == "ignored":
            if wechat_available:
                records.pop(skey, None)
                promoted_keys.add(skey)
                ledger_changed = True
                cleaned = dict(old_media)
                _strip_triage_fields(cleaned)
                msg_copy["media"] = cleaned
            else:
                projected = dict(old_media) if old_media is not None else {
                    "kind": _infer_media_kind(msg_copy, rec),
                    "available": False,
                    "path": None,
                    "reason": "未在本地缓存找到",
                }
                projected["available"] = False
                projected["path"] = None
                projected["triage_status"] = "ignored"
                projected["triage_reason"] = rec.get("reason") or DEFAULT_IGNORE_REASON
                projected.pop("triage_source", None)
                msg_copy["media"] = projected

        elif status == "reused":
            if wechat_available:
                records.pop(skey, None)
                promoted_keys.add(skey)
                ledger_changed = True
                cleaned = dict(old_media)
                _strip_triage_fields(cleaned)
                msg_copy["media"] = cleaned
            else:
                target = resolve_chat_media_path(base_dir, rec.get("path"))
                rel_path = _normalize_rel_path(rec.get("path"))
                if target is not None and target.is_file() and rel_path:
                    msg_copy["media"] = _build_available_triage_media(msg_copy, old_media, rec, rel_path)
                    protected_paths.add(target)
                    protected_rel_paths.add(rel_path)
                else:
                    records.pop(skey, None)
                    cleared_keys.add(skey)
                    ledger_changed = True
                    msg_copy["media"] = _reset_to_pending_media(
                        msg_copy, old_media, rec, reason="复用的本地文件已不存在"
                    )

        elif status == "manual":
            target = resolve_chat_media_path(base_dir, rec.get("path"))
            rel_path = _normalize_rel_path(rec.get("path"))
            if target is not None and target.is_file() and rel_path:
                msg_copy["media"] = _build_available_triage_media(msg_copy, old_media, rec, rel_path)
                protected_paths.add(target)
                protected_rel_paths.add(rel_path)
            else:
                records.pop(skey, None)
                cleared_keys.add(skey)
                ledger_changed = True
                if wechat_available:
                    cleaned = dict(old_media)
                    _strip_triage_fields(cleaned)
                    msg_copy["media"] = cleaned
                else:
                    msg_copy["media"] = _reset_to_pending_media(
                        msg_copy, old_media, rec, reason="手动补齐文件已不存在"
                    )

        out_messages.append(msg_copy)

    # Also protect any surviving manual/reused records whose messages were outside a partial slice.
    for rec in records.values():
        if rec["status"] in {"manual", "reused"}:
            rel_path = _normalize_rel_path(rec.get("path"))
            target = resolve_chat_media_path(base_dir, rel_path)
            if target is not None and target.is_file() and rel_path:
                protected_paths.add(target)
                protected_rel_paths.add(rel_path)

    return TriageReplayResult(
        messages=out_messages,
        ledger={"version": LEDGER_VERSION, "records": records},
        ledger_changed=ledger_changed,
        promoted_keys=promoted_keys,
        cleared_keys=cleared_keys,
        protected_paths=protected_paths,
        protected_rel_paths=protected_rel_paths,
    )


def _safe_filename(name: str, fallback: str = "file") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", str(name or "")).strip(" .")
    return cleaned or fallback


def managed_manual_media_path(
    chat_dir: Path | str,
    kind: str,
    original_filename: str = "",
    *,
    default_ext: str = "",
) -> Path:
    """Allocate a non-colliding managed path under chat_dir/media/<kind_subdir>/."""
    base_dir = Path(chat_dir)
    subdir = MEDIA_KIND_SUBDIRS.get(kind, "files")
    safe_name = _safe_filename(original_filename, fallback=kind or "file")
    if default_ext and "." not in Path(safe_name).name:
        safe_name = f"{safe_name}{default_ext}"
    elif default_ext and not Path(safe_name).suffix:
        safe_name = f"{safe_name}{default_ext}"
    unique_id = uuid.uuid4().hex[:12]
    target_dir = base_dir / "media" / subdir
    target_dir.mkdir(parents=True, exist_ok=True)
    return target_dir / f"triage_manual_{unique_id}_{safe_name}"


def _atomic_write_via_tmp(target_path: Path, writer_fn) -> None:
    target_path = Path(target_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        writer_fn(tmp_path)
        _ensure_writable(target_path)
        os.replace(tmp_path, target_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _infer_existing_split_chars(parts_dir: Path, chunk_target: Path) -> int:
    part_txts = sorted(p for p in parts_dir.glob("*.txt") if p.is_file())
    if not part_txts:
        return 50000
    if any(re.match(r"^\d+_\d{4}-\d{2}\.txt$", p.name) for p in part_txts):
        return -1
    if len(part_txts) >= 2:
        try:
            max_len = max(len(p.read_text(encoding="utf-8-sig")) for p in part_txts)
            full_len = len(chunk_target.read_text(encoding="utf-8-sig"))
            if 0 < max_len < full_len:
                return min(50000, max_len)
        except OSError:
            pass
    return 50000


def _detect_chunk_target(chat_dir: Path, txt_path: Path, compact_path: Path) -> Path:
    index_path = chat_dir / "ai_parts" / "00_索引_发给AI先看这个.md"
    if index_path.is_file():
        try:
            idx_text = index_path.read_text(encoding="utf-8")
            if "chat_full_for_llm.txt" in idx_text and txt_path.is_file():
                return txt_path
            if "chat_full_for_llm_compact.txt" in idx_text and compact_path.is_file():
                return compact_path
        except OSError:
            pass
    return compact_path if compact_path.is_file() else txt_path


def _update_watermark_missing_counts(
    out_root: Path,
    chat_dir: Path,
    chat_name: str,
    missing_summary: dict,
    *,
    username: str | None = None,
) -> None:
    state_path = out_root / export_range.WATERMARK_FILENAME
    if not state_path.is_file():
        return
    state = export_range._read_state_file(state_path)
    chats_map = state.get("chats") or {}
    matched_user = None
    if username and isinstance(chats_map.get(username), dict):
        matched_user = username
    else:
        dir_name = chat_dir.name
        for uname, wm in chats_map.items():
            if not isinstance(wm, dict):
                continue
            if str(wm.get("output_dir_name") or "").strip() == dir_name:
                matched_user = uname
                break
        if matched_user is None:
            for uname, wm in chats_map.items():
                if not isinstance(wm, dict):
                    continue
                if str(wm.get("chat_name") or "").strip().casefold() == chat_name.casefold():
                    matched_user = uname
                    break
    if matched_user is None:
        return
    updated_wm = dict(chats_map[matched_user])
    updated_wm["missing_media_count"] = int(missing_summary.get("total_count") or 0)
    updated_wm["missing_media_days"] = int(missing_summary.get("day_count") or 0)
    export_range.save_watermark(out_root, matched_user, updated_wm)


def sync_chat_export_artifacts(
    chat_dir: Path | str,
    *,
    out_root: Path | str | None = None,
    username: str | None = None,
    split_chars: int | None = None,
) -> dict:
    """Replay ledger onto chat_full_parsed.json and refresh all chat export artifacts in place."""
    base_dir = Path(chat_dir)
    json_path = base_dir / "chat_full_parsed.json"
    if not json_path.is_file():
        raise FileNotFoundError(f"未找到会话解析文件：{json_path}")
    try:
        data = json.loads(json_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"读取 {json_path} 失败：{exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        raise ValueError(f"无效的会话解析结构：{json_path}")

    ledger = load_triage_ledger(base_dir)
    replay = replay_triage_ledger(data["messages"], ledger, chat_dir=base_dir)
    if replay.ledger_changed:
        save_triage_ledger(base_dir, replay.ledger)

    updated_messages = replay.messages
    missing_summary = export_range.summarize_missing_media(updated_messages)
    missing_count = int(missing_summary.get("total_count") or 0)
    missing_days = int(missing_summary.get("day_count") or 0)

    chat_name = str(data.get("chat_name") or base_dir.name)
    is_group = data.get("chat_type") == "group"
    app_version = str(data.get("exporter_version") or "")
    scope_note = None

    data["messages"] = updated_messages
    data["message_count"] = len(updated_messages)
    data["missing_media_count"] = missing_count
    data["missing_media_days"] = missing_days
    if isinstance(data.get("watermark_after"), dict):
        data["watermark_after"] = dict(data["watermark_after"])
        data["watermark_after"]["missing_media_count"] = missing_count
        data["watermark_after"]["missing_media_days"] = missing_days

    _atomic_write_via_tmp(
        json_path,
        lambda p: p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8-sig"),
    )

    txt_path = base_dir / "chat_full_for_llm.txt"
    md_path = base_dir / "chat_full_for_llm.md"
    _atomic_write_via_tmp(
        txt_path,
        lambda p: llm_formatter.write_txt(
            updated_messages, p, is_group, chat_name, app_version=app_version, scope_note=scope_note
        ),
    )
    _atomic_write_via_tmp(
        md_path,
        lambda p: llm_formatter.write_markdown(
            updated_messages, p, is_group, chat_name, app_version=app_version, scope_note=scope_note
        ),
    )

    compact_path = base_dir / "chat_full_for_llm_compact.txt"
    compact_written: Path | None = None
    if compact_path.is_file():
        _atomic_write_via_tmp(
            compact_path,
            lambda p: llm_formatter.write_llm_compact_txt(
                updated_messages, p, is_group, chat_name, app_version=app_version, scope_note=scope_note
            ),
        )
        compact_written = compact_path

    chunk_files: list[Path] = []
    parts_dir = base_dir / "ai_parts"
    if parts_dir.is_dir():
        chunk_target = _detect_chunk_target(base_dir, txt_path, compact_path)
        effective_split = (
            int(split_chars)
            if split_chars is not None
            else (
                int(data["split_chars"])
                if data.get("split_chars") is not None
                else _infer_existing_split_chars(parts_dir, chunk_target)
            )
        )
        if effective_split != 0:
            chunk_files = llm_formatter.split_text_by_date_chunks(chunk_target, effective_split)
        if not chunk_files and parts_dir.is_dir():
            llm_formatter._clear_ai_parts_dir(parts_dir)
            try:
                parts_dir.rmdir()
            except OSError:
                pass

    report_path = export_range.write_or_cleanup_missing_media_report(base_dir, chat_name, missing_summary)

    effective_out_root = Path(out_root) if out_root is not None else base_dir.parent
    _update_watermark_missing_counts(
        effective_out_root,
        base_dir,
        chat_name,
        missing_summary,
        username=username,
    )

    return {
        "chat_dir": str(base_dir.resolve()),
        "message_count": len(updated_messages),
        "missing_media_count": missing_count,
        "missing_media_days": missing_days,
        "missing_media_summary": missing_summary,
        "missing_media_report": str(report_path.resolve()) if report_path else None,
        "txt": str(txt_path.resolve()),
        "md": str(md_path.resolve()),
        "compact_txt": str(compact_written.resolve()) if compact_written else None,
        "chunk_files": [str(p.resolve()) for p in chunk_files],
        "json": str(json_path.resolve()),
        "ledger_changed": replay.ledger_changed,
    }


def _now_str(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")


def _cleanup_unreferenced_managed_files(
    base_dir: Path,
    candidate_rel_paths: list[str],
    ledger: dict,
) -> None:
    if not candidate_rel_paths:
        return
    still_referenced = {
        _normalize_rel_path(r.get("path"))
        for r in (ledger.get("records") or {}).values()
        if isinstance(r, dict) and r.get("path")
    }
    for rel_path in candidate_rel_paths:
        norm_rel = _normalize_rel_path(rel_path)
        if not norm_rel or norm_rel in still_referenced:
            continue
        target = resolve_chat_media_path(base_dir, norm_rel)
        if target is not None and target.is_file() and target.name.startswith("triage_manual_"):
            _ensure_writable(target)
            target.unlink(missing_ok=True)


def set_triage_record(
    chat_dir: Path | str,
    msg_or_key: dict | tuple | list,
    *,
    status: str,
    reason: str = "",
    path: str | None = None,
    kind: str = "",
    filename: str = "",
    source: str = "",
    now: datetime | None = None,
) -> dict:
    """Create or update a single Triage Record in the chat's ledger atomically."""
    base_dir = Path(chat_dir)
    ledger = load_triage_ledger(base_dir)
    skey = serialize_msg_key(msg_or_key)
    inferred_kind = kind or (_infer_media_kind(msg_or_key) if isinstance(msg_or_key, dict) else "")
    record = _sanitize_record({
        "status": status,
        "reason": reason,
        "path": path,
        "kind": inferred_kind,
        "filename": filename,
        "source": source,
        "updated_at": _now_str(now),
    })
    if record is None:
        raise ValueError(f"Invalid triage record: status={status!r}, path={path!r}")
    prev = ledger["records"].get(skey)
    replaced_paths: list[str] = []
    if (
        isinstance(prev, dict)
        and prev.get("status") == "manual"
        and prev.get("path")
        and _normalize_rel_path(prev.get("path")) != _normalize_rel_path(record.get("path"))
    ):
        replaced_paths.append(prev["path"])
    ledger["records"][skey] = record
    save_triage_ledger(base_dir, ledger)
    _cleanup_unreferenced_managed_files(base_dir, replaced_paths, ledger)
    return record


def ignore_messages(
    chat_dir: Path | str,
    messages_or_keys: list,
    *,
    reason: str = DEFAULT_IGNORE_REASON,
    sync_artifacts: bool = True,
    out_root: Path | str | None = None,
    username: str | None = None,
    split_chars: int | None = None,
    now: datetime | None = None,
) -> dict:
    """Batch-mark messages as ignored in the ledger and optionally sync export artifacts."""
    base_dir = Path(chat_dir)
    ledger = load_triage_ledger(base_dir)
    clean_reason = str(reason or "").strip() or DEFAULT_IGNORE_REASON
    stamp = _now_str(now)
    replaced_paths: list[str] = []
    for item in messages_or_keys or []:
        skey = serialize_msg_key(item)
        prev = ledger["records"].get(skey)
        if isinstance(prev, dict) and prev.get("status") == "manual" and prev.get("path"):
            replaced_paths.append(prev["path"])
        kind = _infer_media_kind(item) if isinstance(item, dict) else ""
        filename = ""
        if isinstance(item, dict):
            med = item.get("media") if isinstance(item.get("media"), dict) else {}
            filename = str(med.get("name") or "")
        ledger["records"][skey] = {
            "status": "ignored",
            "reason": clean_reason,
            "path": None,
            "kind": kind,
            "filename": filename,
            "source": "",
            "updated_at": stamp,
        }
    save_triage_ledger(base_dir, ledger)
    _cleanup_unreferenced_managed_files(base_dir, replaced_paths, ledger)
    if sync_artifacts:
        return sync_chat_export_artifacts(
            base_dir, out_root=out_root, username=username, split_chars=split_chars
        )
    return {"ledger": ledger, "count": len(messages_or_keys or [])}


def restore_messages_pending(
    chat_dir: Path | str,
    messages_or_keys: list,
    *,
    delete_managed_manual_files: bool = True,
    sync_artifacts: bool = True,
    out_root: Path | str | None = None,
    username: str | None = None,
    split_chars: int | None = None,
) -> dict:
    """Remove triage records so messages revert to Pending Attachment state."""
    base_dir = Path(chat_dir)
    ledger = load_triage_ledger(base_dir)
    removed_paths: list[str] = []
    for item in messages_or_keys or []:
        skey = serialize_msg_key(item)
        rec = ledger["records"].pop(skey, None)
        if rec and rec.get("status") == "manual" and rec.get("path"):
            removed_paths.append(rec["path"])

    save_triage_ledger(base_dir, ledger)

    if delete_managed_manual_files and removed_paths:
        _cleanup_unreferenced_managed_files(base_dir, removed_paths, ledger)

    if sync_artifacts:
        return sync_chat_export_artifacts(
            base_dir, out_root=out_root, username=username, split_chars=split_chars
        )
    return {"ledger": ledger}


def reuse_chat_file(
    chat_dir: Path | str,
    msg_or_key: dict | tuple | list,
    target_rel_path: str,
    *,
    filename: str = "",
    sync_artifacts: bool = True,
    out_root: Path | str | None = None,
    username: str | None = None,
    split_chars: int | None = None,
    now: datetime | None = None,
) -> dict:
    """Bind a missing attachment to an already-exported file inside chat_dir."""
    base_dir = Path(chat_dir)
    target = resolve_chat_media_path(base_dir, target_rel_path)
    if target is None or not target.is_file():
        raise FileNotFoundError(f"复用目标文件不存在或不在会话目录内：{target_rel_path}")
    norm_rel = target.resolve().relative_to(base_dir.resolve()).as_posix()
    kind = _infer_media_kind(msg_or_key) if isinstance(msg_or_key, dict) else "file"
    set_triage_record(
        base_dir,
        msg_or_key,
        status="reused",
        path=norm_rel,
        kind=kind,
        filename=filename or target.name,
        source="reused_chat_file",
        now=now,
    )
    if sync_artifacts:
        return sync_chat_export_artifacts(
            base_dir, out_root=out_root, username=username, split_chars=split_chars
        )
    return {"path": norm_rel}


def apply_manual_file(
    chat_dir: Path | str,
    msg_or_key: dict | tuple | list,
    src_file: Path | str,
    *,
    kind: str = "",
    source: str = "manual_file",
    sync_artifacts: bool = True,
    out_root: Path | str | None = None,
    username: str | None = None,
    split_chars: int | None = None,
    now: datetime | None = None,
) -> dict:
    """Copy a local file into managed triage storage and bind it to the message."""
    base_dir = Path(chat_dir)
    src = Path(src_file)
    if not src.is_file():
        raise FileNotFoundError(f"选择的本地文件不存在：{src}")
    resolved_kind = kind or (_infer_media_kind(msg_or_key) if isinstance(msg_or_key, dict) else "file")
    dst = managed_manual_media_path(base_dir, resolved_kind, src.name)
    shutil.copy2(src, dst)
    rel_path = dst.resolve().relative_to(base_dir.resolve()).as_posix()
    set_triage_record(
        base_dir,
        msg_or_key,
        status="manual",
        path=rel_path,
        kind=resolved_kind,
        filename=src.name,
        source=source,
        now=now,
    )
    if sync_artifacts:
        return sync_chat_export_artifacts(
            base_dir, out_root=out_root, username=username, split_chars=split_chars
        )
    return {"path": rel_path}


def is_standard_image_bytes(payload: bytes) -> bool:
    """Return True if payload starts with PNG/JPEG/GIF/WEBP magic bytes."""
    return (
        payload.startswith(b"\x89PNG\r\n\x1a\n")
        or payload.startswith(b"\xff\xd8\xff")
        or payload.startswith((b"GIF87a", b"GIF89a"))
        or (payload[:4] == b"RIFF" and payload[8:12] == b"WEBP")
    )


def is_valid_image_bytes(data: bytes | bytearray | memoryview | None) -> bool:
    """Validate raw image bytes via magic headers or PIL verification."""
    if not data:
        return False
    payload = bytes(data)
    if is_standard_image_bytes(payload):
        return True
    try:
        from PIL import Image

        with Image.open(io.BytesIO(payload)) as im:
            im.verify()
        return True
    except Exception:
        return False


def coerce_image_to_png_bytes(image_or_bytes) -> tuple[bytes, bool]:
    """Accept raw image bytes or a PIL Image object; return (bytes, converted_to_png)."""
    if image_or_bytes is None:
        raise ValueError("图像数据为空，无法补齐。")
    if hasattr(image_or_bytes, "save") and hasattr(image_or_bytes, "size"):
        buf = io.BytesIO()
        img = image_or_bytes
        if getattr(img, "mode", "") not in {"RGB", "RGBA", "L", "LA", "P"}:
            img = img.convert("RGBA")
        img.save(buf, format="PNG")
        return buf.getvalue(), True

    payload = bytes(image_or_bytes)
    if not payload:
        raise ValueError("图像数据为空，无法补齐。")
    if is_standard_image_bytes(payload):
        return payload, False
    try:
        from PIL import Image

        with Image.open(io.BytesIO(payload)) as im:
            buf = io.BytesIO()
            if getattr(im, "mode", "") not in {"RGB", "RGBA", "L", "LA", "P"}:
                im = im.convert("RGBA")
            im.save(buf, format="PNG")
            return buf.getvalue(), True
    except Exception:
        return payload, False


_coerce_image_to_png_bytes = coerce_image_to_png_bytes


def apply_manual_image_bytes(
    chat_dir: Path | str,
    msg_or_key: dict | tuple | list,
    image_bytes: bytes | object,
    *,
    filename: str = "clipboard.png",
    source: str = "manual_clipboard",
    sync_artifacts: bool = True,
    out_root: Path | str | None = None,
    username: str | None = None,
    split_chars: int | None = None,
    now: datetime | None = None,
) -> dict:
    """Save clipboard/raw image bytes or PIL Image into managed triage image storage and bind it."""
    base_dir = Path(chat_dir)
    target_name = filename or "clipboard.png"
    payload, converted = coerce_image_to_png_bytes(image_bytes)
    if converted:
        target_name = f"{Path(target_name).stem or 'clipboard'}.png"

    dst = managed_manual_media_path(base_dir, "image", target_name, default_ext=".png")
    dst.write_bytes(payload)
    rel_path = dst.resolve().relative_to(base_dir.resolve()).as_posix()
    set_triage_record(
        base_dir,
        msg_or_key,
        status="manual",
        path=rel_path,
        kind="image",
        filename=target_name,
        source=source,
        now=now,
    )
    if sync_artifacts:
        return sync_chat_export_artifacts(
            base_dir, out_root=out_root, username=username, split_chars=split_chars
        )
    return {"path": rel_path}


_KIND_LABELS = {
    "image": "图片",
    "file": "文件",
    "voice": "语音",
    "video": "视频",
}

_GENERIC_FILLER_WORDS = frozenset({
    "好的", "好滴", "好哒", "好呀", "好啊", "好嘞", "好",
    "收到", "收到了", "ok", "okay", "yes", "no", "yeah", "yep", "nope", "sure",
    "thx", "thanks", "thankyou", "thank you",
    "嗯", "嗯嗯", "嗯哼", "哦", "哦哦", "噢", "呵", "呵呵",
    "行", "行吧", "行的", "可以", "没问题",
    "谢谢", "多谢", "感谢", "谢了",
    "哈哈", "哈哈哈", "哈哈哈哈", "嘿嘿",
    "1", "6", "666", "在吗", "在不在", "你好", "您好",
    "早", "早安", "晚安", "拜拜", "再见", "辛苦", "辛苦了",
    "加油", "明白", "了解", "知道了", "知道",
})

_NON_TEXT_MSG_TYPES = frozenset({
    "系统消息", "撤回消息", "图片", "语音", "视频", "视频号", "视频号直播",
    "文件", "表情", "动画表情", "位置", "名片", "企业微信名片",
    "转账", "红包", "群收款", "通话", "音视频通话",
    "合并转发", "小程序", "群接龙", "收藏笔记", "音乐", "文件/链接/卡片",
})

_NON_TEXT_TYPE_CODES = frozenset({3, 34, 42, 43, 47, 48, 49, 50, 62, 66, 10000, 10002, 11000})


def _is_plain_text_message(msg: dict) -> bool:
    if not isinstance(msg, dict):
        return False
    mtype = str(msg.get("type") or "").strip()
    if mtype == "文本":
        return True
    if mtype in _NON_TEXT_MSG_TYPES:
        return False
    type_code = msg.get("type_code")
    if type_code is not None:
        lt = _low_type(type_code)
        if lt == 1:
            return True
        if lt in _NON_TEXT_TYPE_CODES:
            return False
    if isinstance(msg.get("media"), dict):
        return False
    return True


def _strip_outer_punct_and_symbols(text: str) -> str:
    start = 0
    end = len(text)
    while start < end and unicodedata.category(text[start])[0] in {"P", "S", "Z", "C"}:
        start += 1
    while end > start and unicodedata.category(text[end - 1])[0] in {"P", "S", "Z", "C"}:
        end -= 1
    return text[start:end].strip()


def _extract_clean_text_cue(content: str, *, min_len: int = 8, max_len: int = 18) -> str:
    for raw_line in str(content or "").splitlines():
        without_tags = re.sub(r"\[[^\[\]\n]{1,12}\]", " ", raw_line)
        collapsed = re.sub(r"\s+", " ", without_tags).strip()
        cleaned = _strip_outer_punct_and_symbols(collapsed)
        if not cleaned:
            continue
        core = "".join(ch for ch in cleaned if unicodedata.category(ch)[0] in {"L", "N"})
        if len(core) < 2:
            continue
        if len(set(core.casefold())) == 1:
            continue
        if cleaned.casefold() in _GENERIC_FILLER_WORDS or core.casefold() in _GENERIC_FILLER_WORDS:
            continue
        if len(cleaned) <= max_len:
            return cleaned
        target = 16 if max_len >= 16 else max_len
        snippet = cleaned[:target]
        if target < len(cleaned) and snippet[-1].isascii() and snippet[-1].isalnum() and cleaned[target].isascii() and cleaned[target].isalnum():
            space_pos = snippet.rfind(" ")
            if space_pos >= min_len:
                snippet = snippet[:space_pos]
        trimmed = _strip_outer_punct_and_symbols(snippet)
        if len(trimmed) >= min_len:
            return trimmed
        return snippet.strip()
    return ""


def extract_wechat_locate_cue(
    messages: list[dict],
    idx: int,
    msg: dict | None = None,
    *,
    max_distance: int = 20,
) -> dict:
    """Generate a WeChat Ctrl+F locate cue from nearby text, filename, or date+sender fallback."""
    target_msg = msg
    if target_msg is None and isinstance(messages, list) and 0 <= idx < len(messages):
        target_msg = messages[idx]
    target_msg = target_msg if isinstance(target_msg, dict) else {}

    media = target_msg.get("media") if isinstance(target_msg.get("media"), dict) else {}
    kind = _infer_media_kind(target_msg)
    filename_cue = _extract_entry_filename(target_msg, media, kind, None) if kind == "file" else ""

    nearby_cue = ""
    total = len(messages) if isinstance(messages, list) else 0
    if total > 0 and 0 <= idx < total:
        limit = min(max_distance, total)
        for dist in range(1, limit + 1):
            for cand_idx in (idx - dist, idx + dist):
                if 0 <= cand_idx < total:
                    cand = messages[cand_idx]
                    if _is_plain_text_message(cand):
                        cue = _extract_clean_text_cue(cand.get("content") or "")
                        if cue:
                            nearby_cue = cue
                            break
            if nearby_cue:
                break

    if nearby_cue:
        if filename_cue:
            locate_hint = f"微信搜「{nearby_cue}」（或文件名：{filename_cue}）"
        else:
            locate_hint = f"微信搜「{nearby_cue}」"
        return {
            "search_cue": nearby_cue,
            "filename_cue": filename_cue,
            "cue_source": "nearby_text",
            "locate_hint": locate_hint,
        }

    if filename_cue:
        return {
            "search_cue": filename_cue,
            "filename_cue": filename_cue,
            "cue_source": "filename",
            "locate_hint": f"微信搜文件名「{filename_cue}」",
        }

    time_full = str(target_msg.get("time") or "").strip()
    date_part = _extract_date_str(time_full)
    time_part = time_full[11:16] if len(time_full) >= 16 else ""
    sender = str(target_msg.get("sender") or "未知").strip() or "未知"
    when_str = f"{date_part} {time_part}".strip() if time_part else date_part
    fallback_cue = f"{date_part} {sender}".strip()
    return {
        "search_cue": fallback_cue,
        "filename_cue": "",
        "cue_source": "fallback_date_sender",
        "locate_hint": f"按日期与发送者定位：{when_str} {sender}".strip(),
    }


def _match_chat_username(out_root: Path, chat_dir: Path, chat_name: str) -> str:
    state_path = out_root / export_range.WATERMARK_FILENAME
    if not state_path.is_file():
        return ""
    state = export_range._read_state_file(state_path)
    chats_map = state.get("chats") or {}
    dir_name = chat_dir.name
    for uname, wm in chats_map.items():
        if isinstance(wm, dict) and str(wm.get("output_dir_name") or "").strip() == dir_name:
            return str(uname)
    for uname, wm in chats_map.items():
        if isinstance(wm, dict) and str(wm.get("chat_name") or "").strip().casefold() == chat_name.casefold():
            return str(uname)
    return ""


def list_triage_chats(out_root: Path | str) -> list[dict]:
    """List exported chat directories under out_root with pending attachments or triage records."""
    root = Path(out_root)
    if not root.is_dir():
        return []

    results: list[dict] = []
    try:
        children = sorted(root.iterdir(), key=lambda p: p.name.casefold())
    except OSError:
        return []

    for child in children:
        if not child.is_dir():
            continue
        json_path = child / "chat_full_parsed.json"
        if not json_path.is_file():
            continue
        try:
            data = json.loads(json_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
            continue

        ledger = load_triage_ledger(child)
        records = ledger.get("records") or {}
        replay = replay_triage_ledger(data["messages"], ledger, chat_dir=child)
        missing_summary = export_range.summarize_missing_media(replay.messages)
        pending_count = int(missing_summary.get("total_count") or 0)
        triage_record_count = len(replay.ledger.get("records") or records)

        if pending_count <= 0 and triage_record_count <= 0:
            continue

        chat_name = str(data.get("chat_name") or child.name).strip() or child.name
        active_records = list((replay.ledger.get("records") or {}).values())
        ignored_count = sum(1 for r in active_records if r.get("status") == "ignored")
        resolved_count = sum(1 for r in active_records if r.get("status") in {"manual", "reused"})
        results.append({
            "chat_dir": str(child),
            "chat_name": chat_name,
            "username": _match_chat_username(root, child, chat_name),
            "is_group": data.get("chat_type") == "group",
            "pending_count": pending_count,
            "triage_record_count": triage_record_count,
            "ignored_count": ignored_count,
            "resolved_count": resolved_count,
            "message_count": len(replay.messages),
            "json_path": str(json_path),
        })

    results.sort(key=lambda c: (-c["pending_count"], -c["triage_record_count"], c["chat_name"].casefold()))
    return results


def _extract_date_str(time_str: str) -> str:
    text = str(time_str or "").strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    return "未知日期"


def _extract_entry_filename(msg: dict, media: dict, kind: str, rec: dict | None) -> str:
    name = str(media.get("name") or "").strip()
    if name:
        return name
    if kind == "file":
        content = str(msg.get("content") or "").strip()
        if content.startswith("[文件]"):
            parsed = content[len("[文件]") :].strip()
            if parsed:
                return parsed
    if rec and rec.get("filename"):
        return str(rec["filename"]).strip()
    rel_path = str(media.get("path") or "").strip()
    if rel_path:
        return Path(rel_path).name
    return ""


def _format_context_item(msg: dict, idx: int) -> dict:
    time_full = str(msg.get("time") or "").strip()
    sender = str(msg.get("sender") or "未知").strip() or "未知"
    mtype = str(msg.get("type") or "").strip()
    content = str(msg.get("content") or "").strip()
    media = msg.get("media") if isinstance(msg.get("media"), dict) else {}
    transcript = str(msg.get("transcript") or media.get("transcript") or "").strip()
    if transcript:
        display = f"[语音] {transcript}" if (not content or content == "[语音]") else f"{content}（转写：{transcript}）"
    else:
        display = content or (f"[{mtype}]" if mtype else "")
    return {
        "msg_index": idx,
        "time": time_full,
        "sender": sender,
        "type": mtype,
        "content": content,
        "transcript": transcript,
        "display": display,
    }


def _is_triage_candidate_message(msg: dict) -> bool:
    media = msg.get("media")
    if not isinstance(media, dict):
        return False
    if media.get("source") == "finder_feed":
        return False
    triage_status = str(media.get("triage_status") or "").strip()
    if triage_status in VALID_STATUSES:
        return True
    if media.get("available") is not False:
        return False
    kind = str(media.get("kind") or "").strip()
    if kind == "voice":
        transcript = str(msg.get("transcript") or media.get("transcript") or "").strip()
        if transcript:
            return False
    return True


def _collect_exported_file_candidates(
    messages: list[dict],
    chat_dir: Path,
) -> dict[str, list[dict]]:
    """Index existing available exported files in the same chat by casefolded filename."""
    indexed: dict[str, list[tuple[tuple[str, int], dict]]] = {}
    for m_idx, msg in enumerate(messages or []):
        if not isinstance(msg, dict):
            continue
        media = msg.get("media") if isinstance(msg.get("media"), dict) else None
        if not media or media.get("available") is not True:
            continue
        if media.get("triage_status") == "reused":
            continue
        rel_path = _normalize_rel_path(media.get("path"))
        resolved = resolve_chat_media_path(chat_dir, rel_path)
        if resolved is None or not resolved.is_file() or not rel_path:
            continue

        kind = _infer_media_kind(msg)
        if kind != "file":
            continue

        media_name = str(media.get("name") or "").strip()
        content = str(msg.get("content") or "").strip()
        content_name = content[len("[文件]") :].strip() if content.startswith("[文件]") else ""
        basename = Path(rel_path).name
        display_name = media_name or content_name or basename
        time_str = str(msg.get("time") or "").strip()
        cand = {
            "rel_path": rel_path,
            "filename": display_name,
            "time": time_str,
            "sender": str(msg.get("sender") or "未知"),
        }
        names = {n.casefold() for n in (media_name, content_name, basename) if n}
        for key_name in names:
            indexed.setdefault(key_name, []).append(((time_str, m_idx), cand))

    out: dict[str, list[dict]] = {}
    for key_name, items in indexed.items():
        items.sort(key=lambda pair: pair[0], reverse=True)
        seen_paths: set[str] = set()
        deduped: list[dict] = []
        for _sort_k, cand in items:
            rp = cand["rel_path"]
            if rp in seen_paths:
                continue
            seen_paths.add(rp)
            deduped.append(cand)
        out[key_name] = deduped
    return out


def _build_triage_entry(
    messages: list[dict],
    idx: int,
    msg: dict,
    *,
    skey: str,
    rec: dict | None,
    context_window: int,
    duplicate_candidates: list[dict] | None = None,
) -> dict:
    media = msg.get("media") if isinstance(msg.get("media"), dict) else {}
    kind = _infer_media_kind(msg, rec)
    kind_label = _KIND_LABELS.get(kind, "附件")
    time_full = str(msg.get("time") or "").strip()
    triage_status = str(media.get("triage_status") or "").strip() or "pending"
    triage_reason = str(media.get("triage_reason") or (rec.get("reason") if rec else "") or "").strip()
    triage_source = str(media.get("triage_source") or (rec.get("source") if rec else "") or "").strip()
    reason = str(media.get("reason") or ("未在本地缓存找到" if triage_status == "pending" else "")).strip()
    win = max(0, int(context_window))
    before = [_format_context_item(messages[i], i) for i in range(max(0, idx - win), idx)]
    after = [_format_context_item(messages[i], i) for i in range(idx + 1, min(len(messages), idx + 1 + win))]
    cue_info = extract_wechat_locate_cue(messages, idx, msg)
    cands = list(duplicate_candidates) if (triage_status == "pending" and duplicate_candidates) else []
    return {
        "key": skey,
        "dedup_key": list(msg_dedup_key(msg)),
        "msg_index": idx,
        "time": time_full,
        "date": _extract_date_str(time_full),
        "sender": str(msg.get("sender") or "未知"),
        "kind": kind,
        "kind_label": kind_label,
        "filename": _extract_entry_filename(msg, media, kind, rec),
        "reason": reason,
        "triage_status": triage_status,
        "triage_reason": triage_reason,
        "triage_source": triage_source,
        "media_path": _normalize_rel_path(media.get("path")),
        "search_cue": cue_info["search_cue"],
        "filename_cue": cue_info["filename_cue"],
        "cue_source": cue_info["cue_source"],
        "locate_hint": cue_info["locate_hint"],
        "duplicate_candidates": cands,
        "is_suspected_duplicate": bool(cands),
        "before_context": before,
        "after_context": after,
        "msg": msg,
    }


def build_triage_entries(chat_dir: Path | str, context_window: int = 3) -> dict:
    """Build structured triage entries with surrounding chat context for a chat directory."""
    base_dir = Path(chat_dir)
    json_path = base_dir / "chat_full_parsed.json"
    if not json_path.is_file():
        raise FileNotFoundError(f"未找到会话解析文件：{json_path}")
    try:
        data = json.loads(json_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"读取 {json_path} 失败：{exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        raise ValueError(f"无效的会话解析结构：{json_path}")

    ledger = load_triage_ledger(base_dir)
    replay = replay_triage_ledger(data["messages"], ledger, chat_dir=base_dir)
    messages = replay.messages
    records = replay.ledger.get("records") or {}
    missing_summary = export_range.summarize_missing_media(messages)
    file_candidates_by_name = _collect_exported_file_candidates(messages, base_dir)

    entries: list[dict] = []
    counts = {"pending": 0, "ignored": 0, "manual": 0, "reused": 0, "total": 0}
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict) or not _is_triage_candidate_message(msg):
            continue
        skey = serialize_msg_key(msg)
        rec = records.get(skey)
        media = msg.get("media") if isinstance(msg.get("media"), dict) else {}
        kind = _infer_media_kind(msg, rec)
        fname = _extract_entry_filename(msg, media, kind, rec)
        dup_cands: list[dict] = []
        if fname and (kind == "file" or bool(media.get("name"))):
            dup_cands = file_candidates_by_name.get(fname.casefold(), [])
        entry = _build_triage_entry(
            messages,
            idx,
            msg,
            skey=skey,
            rec=rec,
            context_window=context_window,
            duplicate_candidates=dup_cands,
        )
        entries.append(entry)
        st = entry["triage_status"]
        if st in counts:
            counts[st] += 1
        counts["total"] += 1

    chat_name = str(data.get("chat_name") or base_dir.name).strip() or base_dir.name
    return {
        "chat_dir": str(base_dir),
        "chat_name": chat_name,
        "is_group": data.get("chat_type") == "group",
        "json_path": str(json_path),
        "message_count": len(messages),
        "pending_count": int(missing_summary.get("total_count") or 0),
        "counts": counts,
        "entries": entries,
    }
