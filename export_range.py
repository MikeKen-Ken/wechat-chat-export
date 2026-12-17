# -*- coding: utf-8 -*-
"""Date-range filtering and incremental watermark planning for chat exports."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import re
import stat
import tempfile

WATERMARK_FILENAME = ".export_state.json"
MISSING_MEDIA_REPORT_FILENAME = "待下载附件清单.txt"
PARSER_SCHEMA_VERSION = 3
UPGRADEABLE_SPECIAL_TYPES = frozenset({42, 48, 49, 50, 66, 10000, 10002, 11000})
UPGRADEABLE_IMAGE_THUMB_VARIANTS = frozenset({"thumbnail-cache", "thumbnail-dat"})
_DATE_FORMATS = (
    ("%Y-%m-%d %H:%M:%S", False),
    ("%Y-%m-%d %H:%M", False),
    ("%Y-%m-%d", True),
)


@dataclass(frozen=True)
class DateRangeSpec:
    """Normalized inclusive local-time date range filter."""
    start_date: str | None
    end_date: str | None
    start_ts: int | None
    end_ts: int | None


@dataclass
class ExportPlan:
    """Resolved filtering scope, target directory, and watermark policy."""
    mode: str
    rows: list[dict]
    total_rows: int
    target_dir: Path
    file_prefix: str
    date_range: DateRangeSpec | None
    watermark_before: dict | None
    should_update_watermark: bool
    scope_label: str
    empty_reason: str | None = None
    overwrite_existing: bool = True


def normalize_row_timestamp(ts) -> int | None:
    """Convert second/millisecond DB timestamps to integer Unix seconds."""
    if ts is None or isinstance(ts, bool):
        return None
    try:
        value = int(float(ts))
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    if value > 10_000_000_000:
        value //= 1000
    return value


def _format_ts(ts: int | None) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return ""


def _parse_bound(raw: str | None, *, is_end: bool, label: str) -> tuple[str | None, int | None]:
    text = (raw or "").strip()
    if not text:
        return None, None
    for fmt, date_only in _DATE_FORMATS:
        try:
            dt = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if date_only and is_end:
            dt = dt.replace(hour=23, minute=59, second=59)
        elif fmt == "%Y-%m-%d %H:%M" and is_end:
            dt = dt.replace(second=59)
        return text, int(dt.timestamp())
    raise ValueError(
        f"{label}格式无效“{text}”，请使用 YYYY-MM-DD（例如 2026-11-29）。"
    )


def parse_date_range(
    start_date: str | None = None,
    end_date: str | None = None,
) -> DateRangeSpec | None:
    """Parse and validate optional start/end date bounds."""
    norm_start, start_ts = _parse_bound(start_date, is_end=False, label="开始日期")
    norm_end, end_ts = _parse_bound(end_date, is_end=True, label="结束日期")
    if norm_start is None and norm_end is None:
        return None
    if start_ts is not None and end_ts is not None and start_ts > end_ts:
        raise ValueError(
            f"开始日期（{norm_start}）不能晚于结束日期（{norm_end}）。"
        )
    return DateRangeSpec(
        start_date=norm_start,
        end_date=norm_end,
        start_ts=start_ts,
        end_ts=end_ts,
    )


def compute_preset_dates(preset: str, today: date | None = None) -> tuple[str, str]:
    """Return inclusive YYYY-MM-DD (start, end) strings for common presets."""
    ref = today or date.today()
    if preset == "today":
        start = ref
    elif preset == "last_7_days":
        start = ref - timedelta(days=6)
    elif preset == "last_30_days":
        start = ref - timedelta(days=29)
    elif preset == "this_month":
        start = ref.replace(day=1)
    else:
        raise ValueError(f"未知快捷日期范围：{preset}")
    return start.isoformat(), ref.isoformat()


def filter_rows_by_date(rows: list[dict], date_range: DateRangeSpec) -> list[dict]:
    """Filter raw DB rows inclusively against a DateRangeSpec."""
    filtered = []
    for row in rows:
        ts = normalize_row_timestamp(row.get("create_time"))
        if ts is None:
            continue
        if date_range.start_ts is not None and ts < date_range.start_ts:
            continue
        if date_range.end_ts is not None and ts > date_range.end_ts:
            continue
        filtered.append(row)
    return filtered


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _normalize_server_id(server_id) -> str:
    if isinstance(server_id, bytes):
        return json.dumps({"encoding": "hex", "value": server_id.hex()}, sort_keys=True)
    if isinstance(server_id, dict):
        return json.dumps(server_id, sort_keys=True)
    if server_id not in (None, "", 0, "0"):
        text = str(server_id).strip()
        if text and text != "0":
            return text
    return ""


def msg_dedup_key(msg: dict) -> tuple:
    """Return a stable dedup key for both raw DB rows and parsed JSON messages."""
    srv = _normalize_server_id(msg.get("server_id"))
    if srv:
        return ("srv", srv)
    return (
        "local",
        _safe_int(msg.get("sort_seq")),
        _safe_int(msg.get("local_id")),
        str(msg.get("source_db") or msg.get("_db_rel") or ""),
    )


def row_cursor(row: dict) -> tuple[int, int, int]:
    """Return monotonic ordering tuple (sort_seq, local_id, create_ts) for a row."""
    return (
        _safe_int(row.get("sort_seq")),
        _safe_int(row.get("local_id")),
        normalize_row_timestamp(row.get("create_time")) or 0,
    )


def watermark_cursor(watermark: dict | None) -> tuple[int, int, int]:
    """Return monotonic ordering tuple (last_sort_seq, last_local_id, last_create_time)."""
    if not isinstance(watermark, dict):
        return (0, 0, 0)
    return (
        _safe_int(watermark.get("last_sort_seq")),
        _safe_int(watermark.get("last_local_id")),
        _safe_int(watermark.get("last_create_time")),
    )


def merge_monotonic_watermark(
    old_wm: dict | None,
    new_wm: dict | None,
    *,
    message_count: int | None = None,
    export_mode: str | None = None,
    output_dir_name: str | None = None,
    now: datetime | None = None,
) -> dict | None:
    """Keep the newer cursor while updating metadata so backfills never roll back watermarks."""
    if new_wm is None:
        return old_wm
    if old_wm and watermark_cursor(old_wm) >= watermark_cursor(new_wm):
        merged = dict(old_wm)
        merged["updated_at"] = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
        if export_mode is not None:
            merged["last_export_mode"] = export_mode
        if message_count is not None:
            merged["message_count"] = int(message_count)
        if output_dir_name:
            merged["output_dir_name"] = str(output_dir_name)
        return merged
    return new_wm


def extract_watermark_from_row(
    row: dict,
    chat_name: str,
    export_mode: str,
    export_dir_name: str | None = None,
    *,
    message_count: int | None = None,
    is_group: bool | None = None,
    output_dir_name: str | None = None,
    now: datetime | None = None,
) -> dict:
    """Build a serializable incremental watermark record from the newest exported row."""
    sort_seq, local_id, create_ts = row_cursor(row)
    server_id = row.get("server_id")
    time_text = str(row.get("time") or _format_ts(create_ts))
    stamp = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    record = {
        "chat_name": chat_name,
        "last_sort_seq": sort_seq,
        "last_local_id": local_id,
        "last_create_time": create_ts,
        "last_server_id": str(server_id) if server_id is not None else None,
        "last_time_text": time_text,
        "last_export_mode": export_mode,
        "last_export_dir": export_dir_name,
        "updated_at": stamp,
    }
    if message_count is not None:
        record["message_count"] = int(message_count)
    if is_group is not None:
        record["is_group"] = bool(is_group)
    if output_dir_name:
        record["output_dir_name"] = str(output_dir_name)
    return record


def _bootstrap_watermark_from_legacy_json(
    base_chat_dir: Path | None,
    chat_name_fallback: str,
) -> dict | None:
    if base_chat_dir is None:
        return None
    legacy_json = Path(base_chat_dir) / "chat_full_parsed.json"
    if not legacy_json.is_file():
        return None
    try:
        data = json.loads(legacy_json.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None

    messages = data.get("messages") or []
    if not messages:
        return None

    newest = max(
        messages,
        key=lambda m: (_safe_int(m.get("sort_seq")), _safe_int(m.get("local_id"))),
    )
    time_text = str(newest.get("time") or "").strip()
    create_ts = 0
    if time_text:
        try:
            create_ts = int(datetime.strptime(time_text[:19], "%Y-%m-%d %H:%M:%S").timestamp())
        except ValueError:
            create_ts = 0

    return {
        "chat_name": str(data.get("chat_name") or chat_name_fallback),
        "last_sort_seq": _safe_int(newest.get("sort_seq")),
        "last_local_id": _safe_int(newest.get("local_id")),
        "last_create_time": create_ts,
        "last_server_id": str(newest["server_id"]) if newest.get("server_id") is not None else None,
        "last_time_text": time_text,
        "last_export_mode": "full",
        "last_export_dir": Path(base_chat_dir).name,
        "updated_at": "",
        "source": "legacy_full_json",
    }


def _read_state_file(state_path: Path) -> dict:
    if not state_path.is_file():
        return {"version": 1, "chats": {}}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": 1, "chats": {}}
    if not isinstance(data, dict):
        return {"version": 1, "chats": {}}
    chats = data.get("chats")
    if not isinstance(chats, dict):
        chats = {}
    return {"version": 1, "chats": chats}


def load_watermark(
    out_root: Path,
    username: str,
    base_chat_dir: Path | None = None,
) -> dict | None:
    """Load the per-chat watermark, falling back to an existing full export JSON."""
    state_path = Path(out_root) / WATERMARK_FILENAME
    state = _read_state_file(state_path)
    entry = state["chats"].get(username)
    if isinstance(entry, dict):
        return entry
    return _bootstrap_watermark_from_legacy_json(base_chat_dir, username)


def save_watermark(out_root: Path, username: str, watermark: dict) -> Path:
    """Atomically persist a per-chat watermark into out_root/.export_state.json."""
    out_root = Path(out_root)
    out_root.mkdir(parents=True, exist_ok=True)
    state_path = out_root / WATERMARK_FILENAME
    state = _read_state_file(state_path)
    state["chats"][username] = watermark

    fd, tmp_name = tempfile.mkstemp(prefix=".export_state.", suffix=".tmp", dir=str(out_root))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, state_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return state_path


def filter_rows_incremental(rows: list[dict], watermark: dict | None) -> list[dict]:
    """Return rows strictly newer than the recorded watermark."""
    if not watermark:
        return list(rows)

    last_seq = _safe_int(watermark.get("last_sort_seq"))
    last_local = _safe_int(watermark.get("last_local_id"))
    last_ts = _safe_int(watermark.get("last_create_time"))

    filtered = []
    for row in rows:
        seq, local_id, ts = row_cursor(row)
        if last_seq > 0:
            if (seq, local_id) > (last_seq, last_local):
                filtered.append(row)
        elif (ts, local_id) > (last_ts, last_local):
            filtered.append(row)
    return filtered


def _is_after_watermark(row: dict, watermark: dict | None) -> bool:
    if not watermark:
        return True
    last_seq = _safe_int(watermark.get("last_sort_seq"))
    last_local = _safe_int(watermark.get("last_local_id"))
    last_ts = _safe_int(watermark.get("last_create_time"))
    seq, local_id, ts = row_cursor(row)
    if last_seq > 0:
        return (seq, local_id) > (last_seq, last_local)
    return (ts, local_id) > (last_ts, last_local)


def _low_type(t) -> int | None:
    if isinstance(t, int) and t > 0xFFFF:
        base = t & 0xFFFFFFFF
        return base if base <= 0xFFFF else (base & 0xFF)
    return t


def _is_upgradeable_thumbnail_image(row: dict, old_msg: dict, opts: dict | None) -> bool:
    """判断历史缩略图消息是否具备升级为高清/原图的条件。"""
    if not opts or not opts.get("images") or not isinstance(old_msg, dict):
        return False
    if _low_type(row.get("local_type")) != 3:
        return False
    old_media = old_msg.get("media") if isinstance(old_msg.get("media"), dict) else None
    if not isinstance(old_media, dict):
        return False
    if old_media.get("triage_status") == "ignored":
        return False
    if old_media.get("available") is not True:
        return False
    if old_media.get("variant") not in UPGRADEABLE_IMAGE_THUMB_VARIANTS:
        return False
    if old_media.get("wxgf_fallback"):
        return False
    can_upgrade = opts.get("can_upgrade_thumbnail_image")
    if callable(can_upgrade):
        return bool(can_upgrade(row))
    return bool(opts.get("upgrade_thumbnail_images"))


def _needs_media_repair(row: dict, old_msg: dict, opts: dict | None) -> bool:
    if not opts or not isinstance(old_msg, dict):
        return False
    lt = _low_type(row.get("local_type"))
    old_media = old_msg.get("media") if isinstance(old_msg.get("media"), dict) else None
    triage_status = (old_media or {}).get("triage_status")
    if triage_status == "ignored":
        return False
    is_reused = triage_status == "reused"
    media_failed = isinstance(old_media, dict) and (old_media.get("available") is False or is_reused)

    if lt == 3:
        return bool(opts.get("images") and (media_failed or _is_upgradeable_thumbnail_image(row, old_msg, opts)))
    if lt == 49:
        return bool(
            opts.get("files")
            and str(old_msg.get("content") or "").startswith("[文件]")
            and media_failed
        )
    if lt in {43, 62}:
        return bool(
            opts.get("videos")
            and media_failed
            and (old_media or {}).get("source") != "finder_feed"
        )
    if lt == 34:
        if opts.get("transcribe") and opts.get("retranscribe"):
            return True
        if opts.get("voices") and is_reused:
            return True
        old_tr = str(
            old_msg.get("transcript") or (old_media or {}).get("transcript") or ""
        ).strip()
        if old_tr:
            return False
        if opts.get("voices") and media_failed:
            return True
        if opts.get("transcribe") and isinstance(old_media, dict):
            empty_check = opts.get("is_voice_empty_cached")
            voice_sha = str(old_media.get("voice_sha256") or "").strip()
            if callable(empty_check) and voice_sha and empty_check(voice_sha):
                return False
            return True
    return False


def load_exported_message_inventory(
    base_chat_dir: Path,
    *,
    include_deltas: bool = False,
) -> tuple[dict | None, dict[tuple, dict]]:
    """Load existing chat_full_parsed.json (and optionally delta_*.json) into a dedup map."""
    base_dir = Path(base_chat_dir)
    full_data: dict | None = None
    existing_map: dict[tuple, dict] = {}

    full_json = base_dir / "chat_full_parsed.json"
    if full_json.is_file():
        try:
            parsed = json.loads(full_json.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("messages"), list):
            full_data = parsed
            for msg in parsed["messages"]:
                if isinstance(msg, dict):
                    existing_map[msg_dedup_key(msg)] = msg

    if include_deltas and base_dir.is_dir():
        for delta_dir in sorted(base_dir.glob("delta_*")):
            if not delta_dir.is_dir():
                continue
            cand = delta_dir / "chat_delta_parsed.json"
            if not cand.is_file():
                continue
            try:
                delta_data = json.loads(cand.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            if isinstance(delta_data, dict) and isinstance(delta_data.get("messages"), list):
                for msg in delta_data["messages"]:
                    if isinstance(msg, dict):
                        existing_map[msg_dedup_key(msg)] = msg

    return full_data, existing_map


def classify_incremental_candidates(
    index_rows: list[dict],
    existing_map: dict[tuple, dict],
    watermark: dict | None,
    *,
    retry_media_opts: dict | None = None,
    date_range: DateRangeSpec | None = None,
    existing_schema_version: int | None = None,
) -> dict:
    """Partition DB index rows into missing (tail + historical backfill), repair, and schema-upgrade candidates."""
    scoped_rows = (
        filter_rows_by_date(index_rows, date_range)
        if date_range is not None
        else index_rows
    )
    missing_rows: list[dict] = []
    repair_rows: list[dict] = []
    repair_keys: set[tuple] = set()
    thumb_upgrade_keys: set[tuple] = set()
    parse_upgrade_rows: list[dict] = []
    parse_upgrade_keys: set[tuple] = set()
    need_schema_upgrade = (
        existing_schema_version is not None
        and int(existing_schema_version) < PARSER_SCHEMA_VERSION
    )
    backfill_count = 0
    tail_new_count = 0
    backfill_dates: Counter[str] = Counter()

    for row in scoped_rows:
        k = msg_dedup_key(row)
        old_msg = existing_map.get(k)
        if old_msg is None:
            missing_rows.append(row)
            if watermark and not _is_after_watermark(row, watermark):
                backfill_count += 1
                ts = normalize_row_timestamp(row.get("create_time"))
                if ts:
                    try:
                        d_str = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
                    except (OSError, OverflowError, ValueError):
                        d_str = "未知日期"
                else:
                    d_str = "未知日期"
                backfill_dates[d_str] += 1
            else:
                tail_new_count += 1
        elif _needs_media_repair(row, old_msg, retry_media_opts):
            repair_rows.append(row)
            repair_keys.add(k)
            old_media = old_msg.get("media") if isinstance(old_msg.get("media"), dict) else None
            old_failed = isinstance(old_media, dict) and (
                old_media.get("available") is False or old_media.get("triage_status") == "reused"
            )
            if not old_failed and _is_upgradeable_thumbnail_image(row, old_msg, retry_media_opts):
                thumb_upgrade_keys.add(k)
        elif need_schema_upgrade:
            raw_lt = row.get("local_type")
            lt = _low_type(raw_lt)
            if lt in UPGRADEABLE_SPECIAL_TYPES or (isinstance(raw_lt, int) and raw_lt > 0xFFFF):
                parse_upgrade_rows.append(row)
                parse_upgrade_keys.add(k)

    deferred_asr_repair_count = 0
    if (
        not missing_rows
        and repair_rows
        and retry_media_opts
        and retry_media_opts.get("skip_asr_only_repair_when_no_new")
        and not retry_media_opts.get("retranscribe")
    ):
        pos_check = retry_media_opts.get("is_voice_positive_cached")
        kept_repairs: list[dict] = []
        kept_keys: set[tuple] = set()
        for row in repair_rows:
            k = msg_dedup_key(row)
            old_msg = existing_map.get(k) or {}
            old_media = old_msg.get("media") if isinstance(old_msg.get("media"), dict) else None
            is_asr_only_voice = (
                _low_type(row.get("local_type")) == 34
                and isinstance(old_media, dict)
                and old_media.get("available") is True
                and old_media.get("triage_status") != "reused"
            )
            voice_sha = str((old_media or {}).get("voice_sha256") or "").strip()
            has_positive_cache = bool(callable(pos_check) and voice_sha and pos_check(voice_sha))
            if is_asr_only_voice and not has_positive_cache:
                deferred_asr_repair_count += 1
                continue
            kept_repairs.append(row)
            kept_keys.add(k)
        repair_rows = kept_repairs
        repair_keys = kept_keys

    return {
        "missing_rows": missing_rows,
        "repair_rows": repair_rows,
        "repair_keys": repair_keys,
        "thumb_upgrade_keys": thumb_upgrade_keys,
        "thumb_upgrade_count": len(thumb_upgrade_keys),
        "parse_upgrade_rows": parse_upgrade_rows,
        "parse_upgrade_keys": parse_upgrade_keys,
        "backfill_count": backfill_count,
        "backfill_dates": dict(sorted(backfill_dates.items())),
        "tail_new_count": tail_new_count,
        "deferred_asr_repair_count": deferred_asr_repair_count,
    }


def build_smart_diff_plan(
    rows: list[dict],
    *,
    total_rows: int,
    base_chat_dir: Path,
    watermark_before: dict | None,
    diff_info: dict,
    date_range: DateRangeSpec | None = None,
    end_date: str | None = None,
    overwrite_existing: bool = True,
    now: datetime | None = None,
) -> ExportPlan:
    """Build an ExportPlan from smart diff incremental results (tail + historical backfill)."""
    ref_now = now or datetime.now()
    backfill_n = int(diff_info.get("backfill_count") or 0)
    tail_n = int(diff_info.get("tail_new_count") or 0)
    repair_n = len(diff_info.get("repair_rows") or [])
    thumb_upgrade_n = int(diff_info.get("thumb_upgrade_count") or 0)
    missing_repair_n = max(0, repair_n - thumb_upgrade_n)
    upgrade_n = len(diff_info.get("parse_upgrade_rows") or [])
    day_cnt = len(diff_info.get("backfill_dates") or {})

    parts = []
    if backfill_n > 0:
        parts.append(f"补漏 {day_cnt} 天共 {backfill_n} 条")
    if tail_n > 0:
        parts.append(f"新增 {tail_n} 条")
    if missing_repair_n > 0:
        parts.append(f"重检缺失附件 {missing_repair_n} 条")
    if thumb_upgrade_n > 0:
        parts.append(f"升级历史缩略图 {thumb_upgrade_n} 条")
    if upgrade_n > 0:
        parts.append(f"升级解析历史特殊消息 {upgrade_n} 条")
    detail = " + ".join(parts) if parts else "无新增或缺失"
    if date_range is not None:
        scope_label = f"智能增量（{detail}；日期 {_describe_date_range(date_range)}）"
    else:
        scope_label = f"智能增量（{detail}）"

    if overwrite_existing:
        target_dir = base_chat_dir
        file_prefix = "chat_full"
    else:
        target_dir = _unique_delta_dir(base_chat_dir, ref_now)
        file_prefix = "chat_delta"

    return ExportPlan(
        mode="incremental",
        rows=list(rows),
        total_rows=int(total_rows),
        target_dir=target_dir,
        file_prefix=file_prefix,
        date_range=date_range,
        watermark_before=watermark_before,
        should_update_watermark=(end_date is None or not str(end_date).strip()),
        scope_label=scope_label,
        empty_reason=None if rows else "no_new_messages",
        overwrite_existing=bool(overwrite_existing),
    )


def _slug_part(text: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_-]+", "-", text.strip().replace(":", "").replace(" ", "_"))
    return cleaned.strip("-_") or "bound"


def _range_folder_name(date_range: DateRangeSpec) -> str:
    if date_range.start_date and date_range.end_date:
        return f"range_{_slug_part(date_range.start_date)}_to_{_slug_part(date_range.end_date)}"
    if date_range.start_date:
        return f"range_from_{_slug_part(date_range.start_date)}"
    return f"range_until_{_slug_part(date_range.end_date or '')}"


def _unique_prefixed_dir(base_chat_dir: Path, prefix: str, now: datetime) -> Path:
    stem = f"{prefix}_{now.strftime('%Y%m%d_%H%M%S')}"
    candidate = base_chat_dir / stem
    if not candidate.exists():
        return candidate
    suffix = 2
    while True:
        candidate = base_chat_dir / f"{stem}_{suffix}"
        if not candidate.exists():
            return candidate
        suffix += 1


def _unique_delta_dir(base_chat_dir: Path, now: datetime) -> Path:
    return _unique_prefixed_dir(base_chat_dir, "delta", now)


def _unique_range_dir(base_chat_dir: Path, date_range: DateRangeSpec) -> Path:
    stem = _range_folder_name(date_range)
    candidate = base_chat_dir / stem
    if not candidate.exists():
        return candidate
    suffix = 2
    while True:
        candidate = base_chat_dir / f"{stem}_{suffix}"
        if not candidate.exists():
            return candidate
        suffix += 1


def _describe_date_range(date_range: DateRangeSpec) -> str:
    if date_range.start_date and date_range.end_date:
        return f"{date_range.start_date} 至 {date_range.end_date}"
    if date_range.start_date:
        return f"{date_range.start_date} 起"
    return f"截至 {date_range.end_date}"


def plan_export_scope(
    rows: list[dict],
    *,
    out_root: Path,
    base_chat_dir: Path,
    username: str,
    start_date: str | None = None,
    end_date: str | None = None,
    incremental: bool = False,
    overwrite_existing: bool = True,
    now: datetime | None = None,
) -> ExportPlan:
    """Compute filtered rows, output folder, and watermark policy for an export run."""
    ref_now = now or datetime.now()
    date_range = parse_date_range(start_date, end_date)
    total_rows = len(rows)

    if incremental:
        watermark_before = load_watermark(out_root, username, base_chat_dir=base_chat_dir)
        filtered = filter_rows_incremental(rows, watermark_before)
        if date_range is not None:
            filtered = filter_rows_by_date(filtered, date_range)
        baseline_desc = (
            f"自断点 {watermark_before.get('last_time_text') or watermark_before.get('last_sort_seq')} 之后"
            if watermark_before
            else "首次增量基线（全部记录）"
        )
        scope_label = (
            f"增量导出（{baseline_desc}；日期 {_describe_date_range(date_range)}）"
            if date_range is not None
            else f"增量导出（{baseline_desc}）"
        )
        has_existing_full = (
            (base_chat_dir / "chat_full_parsed.json").exists()
            or (base_chat_dir / "chat_full_for_llm.txt").exists()
        )
        if overwrite_existing or (watermark_before is None and not has_existing_full):
            target_dir = base_chat_dir
            file_prefix = "chat_full"
        else:
            target_dir = _unique_delta_dir(base_chat_dir, ref_now)
            file_prefix = "chat_delta"
        return ExportPlan(
            mode="incremental",
            rows=filtered,
            total_rows=total_rows,
            target_dir=target_dir,
            file_prefix=file_prefix,
            date_range=date_range,
            watermark_before=watermark_before,
            should_update_watermark=(end_date is None or not str(end_date).strip()),
            scope_label=scope_label,
            empty_reason=None if filtered else "no_new_messages",
            overwrite_existing=bool(overwrite_existing),
        )

    if date_range is not None:
        filtered = filter_rows_by_date(rows, date_range)
        scope_label = f"按日期导出（{_describe_date_range(date_range)}）"
        target_dir = (
            base_chat_dir / _range_folder_name(date_range)
            if overwrite_existing
            else _unique_range_dir(base_chat_dir, date_range)
        )
        return ExportPlan(
            mode="range",
            rows=filtered,
            total_rows=total_rows,
            target_dir=target_dir,
            file_prefix="chat_range",
            date_range=date_range,
            watermark_before=None,
            should_update_watermark=False,
            scope_label=scope_label,
            empty_reason=None if filtered else "no_matching_messages",
            overwrite_existing=bool(overwrite_existing),
        )

    has_existing_full = (
        (base_chat_dir / "chat_full_parsed.json").exists()
        or (base_chat_dir / "chat_full_for_llm.txt").exists()
    )
    target_dir = (
        base_chat_dir
        if overwrite_existing or not has_existing_full
        else _unique_prefixed_dir(base_chat_dir, "full", ref_now)
    )
    return ExportPlan(
        mode="full",
        rows=list(rows),
        total_rows=total_rows,
        target_dir=target_dir,
        file_prefix="chat_full",
        date_range=None,
        watermark_before=None,
        should_update_watermark=True,
        scope_label="全部记录",
        empty_reason=None,
        overwrite_existing=bool(overwrite_existing),
    )


def _peek_parsed_json_header(json_path: Path) -> dict:
    """Read only the first 4KB of chat_full_parsed.json to extract metadata without loading all messages."""
    info = {}
    try:
        with json_path.open("r", encoding="utf-8-sig", errors="ignore") as f:
            head = f.read(4096)
    except OSError:
        return info

    # Slice before "messages": [ so regex never scans message payloads.
    msg_idx = head.find('"messages"')
    if msg_idx > 0:
        head = head[:msg_idx]

    for key, pat in (
        ("chat_name", r'"chat_name"\s*:\s*"((?:\\.|[^"])*)"'),
        ("chat_type", r'"chat_type"\s*:\s*"((?:\\.|[^"])*)"'),
        ("last_time_text", r'"last_time_text"\s*:\s*"((?:\\.|[^"])*)"'),
        ("updated_at", r'"updated_at"\s*:\s*"((?:\\.|[^"])*)"'),
    ):
        m = re.search(pat, head)
        if m:
            try:
                info[key] = json.loads(f'"{m.group(1)}"')
            except Exception:
                info[key] = m.group(1)

    m_cnt = re.search(r'"message_count"\s*:\s*(\d+)', head)
    if m_cnt:
        info["message_count"] = int(m_cnt.group(1))
    m_schema = re.search(r'"parser_schema_version"\s*:\s*(\d+)', head)
    if m_schema:
        info["parser_schema_version"] = int(m_schema.group(1))
    return info


def _resolve_chat_artifacts(chat_dir: Path | None) -> dict:
    if chat_dir is None or not chat_dir.is_dir():
        return {
            "chat_dir": None,
            "txt_path": None,
            "compact_txt_path": None,
            "json_path": None,
            "ai_index_path": None,
            "missing_media_report_path": None,
        }
    txt = chat_dir / "chat_full_for_llm.txt"
    compact = chat_dir / "chat_full_for_llm_compact.txt"
    js = chat_dir / "chat_full_parsed.json"
    ai_idx = chat_dir / "ai_parts" / "00_索引_发给AI先看这个.md"
    missing_rep = chat_dir / MISSING_MEDIA_REPORT_FILENAME
    return {
        "chat_dir": str(chat_dir),
        "txt_path": str(txt) if txt.is_file() else None,
        "compact_txt_path": str(compact) if compact.is_file() else None,
        "json_path": str(js) if js.is_file() else None,
        "ai_index_path": str(ai_idx) if ai_idx.is_file() else None,
        "missing_media_report_path": str(missing_rep) if missing_rep.is_file() else None,
    }


_MEDIA_KIND_LABEL = {
    "image": ("图片", "张"),
    "file": ("文件", "个"),
    "voice": ("语音", "条"),
    "video": ("视频", "个"),
}


def summarize_missing_media(
    messages: list[dict],
    *,
    enabled_kinds: set[str] | None = None,
) -> dict:
    """Group failed/undownloaded local attachments chronologically by date for user reminders."""
    grouped: dict[str, list[dict]] = {}
    by_kind_total: Counter[str] = Counter()

    from attachment_triage import extract_wechat_locate_cue

    for idx, msg in enumerate(messages or []):
        if not isinstance(msg, dict):
            continue
        media = msg.get("media")
        if not isinstance(media, dict) or media.get("available") is not False:
            continue
        if media.get("source") == "finder_feed":
            continue
        if media.get("triage_status") == "ignored":
            continue
        kind = str(media.get("kind") or "").strip()
        if kind == "voice":
            transcript = str(msg.get("transcript") or media.get("transcript") or "").strip()
            if transcript:
                continue
        if enabled_kinds is not None and kind not in enabled_kinds:
            continue

        time_full = str(msg.get("time") or "").strip()
        date_str = time_full[:10] if len(time_full) >= 10 and time_full[4] == "-" and time_full[7] == "-" else "未知日期"
        hhmm = time_full[11:16] if len(time_full) >= 16 else (time_full or "--:--")
        kind_label, _unit = _MEDIA_KIND_LABEL.get(kind, ("附件", "个"))

        detail = ""
        if kind == "file":
            raw_content = str(msg.get("content") or "").strip()
            if raw_content.startswith("[文件]"):
                detail = raw_content[len("[文件]") :].strip()
            elif raw_content:
                detail = raw_content

        cue = extract_wechat_locate_cue(messages, idx, msg)
        grouped.setdefault(date_str, []).append({
            "date": date_str,
            "time_hhmm": hhmm,
            "time_full": time_full or date_str,
            "sender": str(msg.get("sender") or "未知"),
            "kind": kind,
            "kind_label": kind_label,
            "detail": detail,
            "reason": str(media.get("reason") or "未在本地缓存找到"),
            "locate_cue": cue["locate_hint"],
            "search_cue": cue["search_cue"],
            "filename_cue": cue["filename_cue"],
            "cue_source": cue["cue_source"],
        })
        by_kind_total[kind] += 1

    sorted_dates = sorted(k for k in grouped if k != "未知日期")
    if "未知日期" in grouped:
        sorted_dates.append("未知日期")

    date_entries: list[dict] = []
    compact_lines: list[str] = []
    total_count = 0

    for d_key in sorted_dates:
        items = sorted(grouped[d_key], key=lambda x: x["time_full"])
        total_count += len(items)
        day_kinds: Counter[str] = Counter()
        by_kind_items: dict[str, list[dict]] = {}
        for it in items:
            day_kinds[it["kind"]] += 1
            by_kind_items.setdefault(it["kind"], []).append(it)

        parts: list[str] = []
        for kind in ("image", "file", "voice", "video"):
            k_items = by_kind_items.get(kind)
            if not k_items:
                continue
            label, unit = _MEDIA_KIND_LABEL[kind]
            if kind == "file":
                samples = [
                    f"{x['detail']} {x['time_hhmm']}".strip() if x["detail"] else x["time_hhmm"]
                    for x in k_items[:3]
                ]
            else:
                samples = [x["time_hhmm"] for x in k_items[:3]]
            suffix = " 等" if len(k_items) > 3 else ""
            parts.append(f"{label} {len(k_items)} {unit}（{'、'.join(samples)}{suffix}）")
        for kind, k_items in by_kind_items.items():
            if kind in _MEDIA_KIND_LABEL:
                continue
            samples = [x["time_hhmm"] for x in k_items[:3]]
            suffix = " 等" if len(k_items) > 3 else ""
            parts.append(f"附件 {len(k_items)} 个（{'、'.join(samples)}{suffix}）")

        compact_lines.append(f"{d_key}：{'、'.join(parts)}")
        date_entries.append({
            "date": d_key,
            "count": len(items),
            "by_kind": dict(day_kinds),
            "items": items,
        })

    return {
        "total_count": total_count,
        "day_count": len(date_entries),
        "by_kind": dict(by_kind_total),
        "dates": date_entries,
        "date_keys": sorted_dates,
        "compact_lines": compact_lines,
    }


def write_or_cleanup_missing_media_report(
    chat_dir: Path,
    chat_name: str,
    summary: dict,
) -> Path | None:
    """Write 待下载附件清单.txt when pending items exist, or delete it when resolved."""
    report_path = Path(chat_dir) / MISSING_MEDIA_REPORT_FILENAME
    total_count = int((summary or {}).get("total_count") or 0)
    if total_count <= 0:
        if report_path.exists():
            try:
                mode = report_path.stat().st_mode
                if not (mode & stat.S_IWRITE):
                    os.chmod(report_path, mode | stat.S_IWRITE)
            except OSError:
                pass
            try:
                report_path.unlink(missing_ok=True)
            except OSError:
                pass
        return None

    lines = [
        f"待下载附件清单 — {chat_name}",
        "=" * 60,
        f"更新时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"待补齐总数：{total_count} 项（涉及 {summary.get('day_count', 0)} 天）",
        "",
        "【补齐步骤】",
        "1. 在电脑版微信中打开当前会话，按下面列出的日期和时间点找到对应消息；",
        "2. 点开查看原图 / 下载文件 / 播放视频或语音（让微信把文件缓存到电脑本机）；",
        "3. 回到本工具，保持默认的「自动增量」与「覆盖旧导出」，点导出即可自动补齐并合并到原文件。",
        "   （全部补齐后，本清单文件会自动删除）",
        "",
    ]
    for d_entry in summary.get("dates") or []:
        lines.append(f"---------- {d_entry['date']}（共 {d_entry['count']} 项）----------")
        for it in d_entry.get("items") or []:
            t_disp = it["time_full"][11:19] if len(it["time_full"]) >= 19 else it["time_hhmm"]
            detail_part = f" | {it['detail']}" if it.get("detail") else ""
            lines.append(
                f"  [{t_disp}] {it['sender']} | {it['kind_label']}{detail_part} | {it['reason']}"
            )
            locate_cue = str(it.get("locate_cue") or "").strip()
            if locate_cue:
                lines.append(f"      定位线索：{locate_cue}")
        lines.append("")

    report_path.parent.mkdir(parents=True, exist_ok=True)
    if report_path.exists():
        try:
            mode = report_path.stat().st_mode
            if not (mode & stat.S_IWRITE):
                os.chmod(report_path, mode | stat.S_IWRITE)
        except OSError:
            pass
    report_path.write_text("\n".join(lines), encoding="utf-8-sig", newline="\n")
    return report_path


def detect_recent_zero_message_gaps(
    messages: list[dict],
    *,
    window_days: int = 30,
    min_active_days: int = 10,
    min_active_ratio: float = 0.70,
    max_gap_days: int = 3,
) -> list[str]:
    """Detect suspicious 1..max_gap_days zero-message gaps in high-frequency daily chats."""
    active_dates: set[date] = set()
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        t_str = str(msg.get("time") or "").strip()[:10]
        if len(t_str) == 10 and t_str[4] == "-" and t_str[7] == "-":
            try:
                active_dates.add(date.fromisoformat(t_str))
            except ValueError:
                continue

    if len(active_dates) < min_active_days:
        return []

    last_d = max(active_dates)
    min_d = min(active_dates)
    start_d = max(min_d, last_d - timedelta(days=max(1, window_days - 1)))
    window_active = sorted(d for d in active_dates if start_d <= d <= last_d)
    if len(window_active) < min_active_days:
        return []

    first_win = window_active[0]
    span_days = (last_d - first_win).days + 1
    if span_days <= 0 or (len(window_active) / span_days) < min_active_ratio:
        return []

    window_set = set(window_active)
    gap_dates: list[str] = []
    cur_run: list[date] = []
    cur = first_win + timedelta(days=1)
    while cur < last_d:
        if cur not in window_set:
            cur_run.append(cur)
        else:
            if 1 <= len(cur_run) <= max_gap_days:
                gap_dates.extend(d.isoformat() for d in cur_run)
            cur_run = []
        cur += timedelta(days=1)
    if 1 <= len(cur_run) <= max_gap_days:
        gap_dates.extend(d.isoformat() for d in cur_run)

    return gap_dates[-5:]


def list_export_history(out_root: Path | str) -> list[dict]:
    """Summarize all exported chats under out_root using .export_state.json + fast JSON header peek."""
    root = Path(out_root)
    if not root.is_dir():
        return []

    dir_headers: dict[str, tuple[Path, dict]] = {}
    by_chat_name_dir: dict[str, tuple[Path, dict]] = {}
    try:
        children = sorted(root.iterdir())
    except OSError:
        children = []

    for child in children:
        if not child.is_dir():
            continue
        full_json = child / "chat_full_parsed.json"
        if not full_json.is_file():
            continue
        hdr = _peek_parsed_json_header(full_json)
        dir_headers[child.name] = (child, hdr)
        cname = str(hdr.get("chat_name") or child.name).strip()
        if cname:
            by_chat_name_dir.setdefault(cname.casefold(), (child, hdr))

    state = _read_state_file(root / WATERMARK_FILENAME)
    chats_map = state.get("chats") or {}

    records: list[dict] = []
    claimed_dirs: set[str] = set()

    for username, wm in chats_map.items():
        if not isinstance(wm, dict):
            continue
        chat_name = str(wm.get("chat_name") or username).strip()
        dir_name = str(wm.get("output_dir_name") or "").strip()
        matched: tuple[Path, dict] | None = None
        if dir_name and dir_name in dir_headers:
            matched = dir_headers[dir_name]
        elif chat_name.casefold() in by_chat_name_dir:
            matched = by_chat_name_dir[chat_name.casefold()]
        elif (root / chat_name / "chat_full_parsed.json").is_file():
            cdir = root / chat_name
            matched = (cdir, _peek_parsed_json_header(cdir / "chat_full_parsed.json"))

        cdir = matched[0] if matched else ((root / dir_name) if dir_name else (root / chat_name if (root / chat_name).is_dir() else None))
        hdr = matched[1] if matched else {}
        if cdir is not None:
            claimed_dirs.add(cdir.name)

        is_group = wm.get("is_group")
        if is_group is None:
            if hdr.get("chat_type"):
                is_group = hdr["chat_type"] == "group"
            else:
                is_group = str(username).endswith("@chatroom")

        msg_count = wm.get("message_count")
        if msg_count is None:
            msg_count = hdr.get("message_count")

        last_time_text = str(wm.get("last_time_text") or hdr.get("last_time_text") or "").strip()
        updated_at = str(wm.get("updated_at") or hdr.get("updated_at") or "").strip()
        artifacts = _resolve_chat_artifacts(cdir)
        raw_missing_cnt = wm.get("missing_media_count")
        raw_missing_days = wm.get("missing_media_days")
        if raw_missing_cnt is not None:
            missing_cnt: int | None = int(raw_missing_cnt)
        elif artifacts.get("missing_media_report_path"):
            missing_cnt = None
        else:
            missing_cnt = 0
        missing_days = int(raw_missing_days) if raw_missing_days is not None else 0

        records.append({
            "chat_name": chat_name,
            "username": str(username),
            "is_group": bool(is_group),
            "message_count": int(msg_count) if msg_count is not None else None,
            "last_time_text": last_time_text,
            "updated_at": updated_at,
            "missing_media_count": missing_cnt,
            "missing_media_days": missing_days,
            **artifacts,
        })

    for dir_name, (cdir, hdr) in dir_headers.items():
        if dir_name in claimed_dirs:
            continue
        chat_name = str(hdr.get("chat_name") or dir_name).strip()
        last_time_text = str(hdr.get("last_time_text") or "").strip()
        updated_at = str(hdr.get("updated_at") or "").strip()
        if not updated_at:
            try:
                mtime = (cdir / "chat_full_parsed.json").stat().st_mtime
                updated_at = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
            except OSError:
                updated_at = ""
        artifacts = _resolve_chat_artifacts(cdir)
        records.append({
            "chat_name": chat_name,
            "username": "",
            "is_group": hdr.get("chat_type") == "group",
            "message_count": hdr.get("message_count"),
            "last_time_text": last_time_text,
            "updated_at": updated_at,
            "missing_media_count": None if artifacts.get("missing_media_report_path") else 0,
            "missing_media_days": 0,
            **artifacts,
        })

    records.sort(
        key=lambda r: (r.get("updated_at") or "", r.get("last_time_text") or ""),
        reverse=True,
    )
    return records


def estimate_incremental_window(record: dict | None, today: date | None = None) -> dict:
    """Return human-readable history summary and estimated incremental date range."""
    ref_today = today or date.today()
    today_str = ref_today.isoformat()
    if not record:
        return {
            "has_history": False,
            "summary_text": "尚未导出过该会话（首次将导出全部记录并建立断点）",
            "range_short": "全部历史 ～ 今天",
            "incremental_hint": f"该会话尚无导出记录：首次导出将拉取全部历史（截至今天 {today_str}）并自动记住断点。",
        }

    count = record.get("message_count")
    count_str = f"{count:,} 条" if isinstance(count, int) else "若干条"
    last_time = str(record.get("last_time_text") or "").strip()
    last_date_str = last_time[:10] if len(last_time) >= 10 else ""

    if not last_date_str:
        return {
            "has_history": True,
            "summary_text": f"已导出 {count_str}",
            "range_short": f"上次断点 ～ 今天 ({today_str}) + 自动查漏",
            "incremental_hint": (
                f"将提取上次断点之后至今天（{today_str}）的新增消息，并自动查漏补齐手机同步回来的历史缺失天数与失败附件，合并回原文件。"
            ),
        }

    try:
        last_d = date.fromisoformat(last_date_str)
        delta_days = max(0, (ref_today - last_d).days)
    except ValueError:
        delta_days = None

    if delta_days == 0:
        span_desc = "今天以内的新增"
        range_short = f"今天 ({today_str}) 断点之后 + 自动查漏"
    elif delta_days is not None:
        span_desc = f"约 {delta_days} 天内新增"
        range_short = f"{last_date_str} ～ {today_str}（约 {delta_days} 天）+ 自动查漏"
    else:
        span_desc = "新增消息"
        range_short = f"{last_date_str} ～ {today_str} + 自动查漏"

    return {
        "has_history": True,
        "summary_text": f"已导出 {count_str}（截至 {last_time}）",
        "range_short": range_short,
        "incremental_hint": (
            f"预计抓取：{last_time} 起 ～ 今天（{today_str}，{span_desc}），并自动识别手机同步补回的历史缺失天与失败附件，按时间合并回原文件。"
        ),
    }
