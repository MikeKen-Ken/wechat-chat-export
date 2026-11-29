# -*- coding: utf-8 -*-
"""Date-range filtering and incremental watermark planning for chat exports."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import re
import tempfile

WATERMARK_FILENAME = ".export_state.json"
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


def row_cursor(row: dict) -> tuple[int, int, int]:
    """Return monotonic ordering tuple (sort_seq, local_id, create_ts) for a row."""
    return (
        _safe_int(row.get("sort_seq")),
        _safe_int(row.get("local_id")),
        normalize_row_timestamp(row.get("create_time")) or 0,
    )


def extract_watermark_from_row(
    row: dict,
    chat_name: str,
    export_mode: str,
    export_dir_name: str | None = None,
    *,
    now: datetime | None = None,
) -> dict:
    """Build a serializable incremental watermark record from the newest exported row."""
    sort_seq, local_id, create_ts = row_cursor(row)
    server_id = row.get("server_id")
    time_text = str(row.get("time") or _format_ts(create_ts))
    stamp = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    return {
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


def _slug_part(text: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_-]+", "-", text.strip().replace(":", "").replace(" ", "_"))
    return cleaned.strip("-_") or "bound"


def _range_folder_name(date_range: DateRangeSpec) -> str:
    if date_range.start_date and date_range.end_date:
        return f"range_{_slug_part(date_range.start_date)}_to_{_slug_part(date_range.end_date)}"
    if date_range.start_date:
        return f"range_from_{_slug_part(date_range.start_date)}"
    return f"range_until_{_slug_part(date_range.end_date or '')}"


def _unique_delta_dir(base_chat_dir: Path, now: datetime) -> Path:
    stem = f"delta_{now.strftime('%Y%m%d_%H%M%S')}"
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
        return ExportPlan(
            mode="incremental",
            rows=filtered,
            total_rows=total_rows,
            target_dir=_unique_delta_dir(base_chat_dir, ref_now),
            file_prefix="chat_delta",
            date_range=date_range,
            watermark_before=watermark_before,
            should_update_watermark=(end_date is None or not str(end_date).strip()),
            scope_label=scope_label,
            empty_reason=None if filtered else "no_new_messages",
        )

    if date_range is not None:
        filtered = filter_rows_by_date(rows, date_range)
        scope_label = f"按日期导出（{_describe_date_range(date_range)}）"
        return ExportPlan(
            mode="range",
            rows=filtered,
            total_rows=total_rows,
            target_dir=base_chat_dir / _range_folder_name(date_range),
            file_prefix="chat_range",
            date_range=date_range,
            watermark_before=None,
            should_update_watermark=False,
            scope_label=scope_label,
            empty_reason=None if filtered else "no_matching_messages",
        )

    return ExportPlan(
        mode="full",
        rows=list(rows),
        total_rows=total_rows,
        target_dir=base_chat_dir,
        file_prefix="chat_full",
        date_range=None,
        watermark_before=None,
        should_update_watermark=True,
        scope_label="全部记录",
        empty_reason=None,
    )
