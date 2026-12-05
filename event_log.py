# -*- coding: utf-8 -*-
"""Append-only monthly JSONL operational history log (never wiped on restart or cache cleanup)."""
from __future__ import annotations

import csv
import json
import os
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from app_config import persistent_app_data_dir

HISTORY_DIR_NAME = "history"

CATEGORY_LABELS = {
    "scheduled_export": "定时导出",
    "manual_export": "手动导出",
    "schedule_config": "定时配置",
    "asr_event": "语音识别",
    "cache_cleanup": "敏感缓存",
    "merge_export": "合并增量",
    "app_error": "系统异常",
}

STATUS_LABELS = {
    "ok": "成功",
    "partial": "部分失败",
    "error": "失败",
    "warning": "警告",
    "skipped_no_change": "无变化跳过",
    "skipped_wechat_not_running": "微信未运行",
    "no_new_messages": "无新增消息",
    "cancelled": "已取消",
    "empty": "未选目标",
    "locked": "任务占用中",
}

_ERROR_STATUSES = {"error", "partial", "warning"}


def event_log_dir(base_dir: Path | None = None) -> Path:
    root = Path(base_dir) if base_dir is not None else persistent_app_data_dir()
    return root / HISTORY_DIR_NAME


def monthly_log_path(ts: datetime | None = None, history_dir: Path | None = None) -> Path:
    dt = ts if ts is not None else datetime.now()
    hdir = Path(history_dir) if history_dir is not None else event_log_dir()
    return hdir / f"events-{dt:%Y-%m}.jsonl"


def _infer_level(status: str, level: str | None) -> str:
    if level in ("info", "warning", "error"):
        return level
    st = str(status or "").strip()
    if st == "error":
        return "error"
    if st in ("partial", "warning", "locked"):
        return "warning"
    return "info"


def _sanitize_metrics(metrics: dict | None) -> dict:
    if not isinstance(metrics, dict):
        return {}
    clean: dict = {}
    for k, v in metrics.items():
        key = str(k or "").strip()
        if not key or v is None:
            continue
        if isinstance(v, bool):
            clean[key] = v
        elif isinstance(v, int):
            clean[key] = v
        elif isinstance(v, float):
            clean[key] = round(v, 2)
        else:
            s = str(v).strip()
            if s:
                clean[key] = s[:300]
    return clean


def append_event(
    *,
    category: str,
    status: str,
    summary: str,
    level: str | None = None,
    action: str = "",
    source: str = "gui",
    detail: str = "",
    metrics: dict | None = None,
    output_dir: str = "",
    error: str = "",
    ts: datetime | None = None,
    history_dir: Path | None = None,
) -> dict:
    """Append one operational metadata record to the monthly JSONL file."""
    dt = ts if ts is not None else datetime.now()
    lp = monthly_log_path(dt, history_dir=history_dir)
    lp.parent.mkdir(parents=True, exist_ok=True)

    clean_status = str(status or "").strip() or "ok"
    clean_level = _infer_level(clean_status, level)
    event = {
        "id": f"{dt:%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:6]}",
        "ts": dt.strftime("%Y-%m-%d %H:%M:%S"),
        "level": clean_level,
        "category": str(category or "").strip() or "manual_export",
        "action": str(action or "").strip(),
        "source": str(source or "gui").strip() or "gui",
        "status": clean_status,
        "summary": str(summary or "").strip(),
        "detail": str(detail or "").strip(),
        "metrics": _sanitize_metrics(metrics),
        "output_dir": str(output_dir or "").strip(),
        "error": str(error or "").strip(),
    }
    line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
    data = line.encode("utf-8")

    last_exc = None
    for attempt in range(4):
        try:
            with lp.open("ab") as f:
                f.write(data)
                f.flush()
            return event
        except OSError as exc:
            last_exc = exc
            time.sleep(0.03 * (attempt + 1))
    if last_exc is not None:
        raise last_exc
    return event


def _normalize_event(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    ts = str(raw.get("ts") or "").strip()
    summary = str(raw.get("summary") or "").strip()
    if not ts and not summary:
        return None
    status = str(raw.get("status") or "ok").strip()
    level = _infer_level(status, raw.get("level"))
    return {
        "id": str(raw.get("id") or "").strip() or f"evt-{ts}",
        "ts": ts,
        "level": level,
        "category": str(raw.get("category") or "manual_export").strip(),
        "action": str(raw.get("action") or "").strip(),
        "source": str(raw.get("source") or "gui").strip(),
        "status": status,
        "summary": summary,
        "detail": str(raw.get("detail") or "").strip(),
        "metrics": _sanitize_metrics(raw.get("metrics")),
        "output_dir": str(raw.get("output_dir") or "").strip(),
        "error": str(raw.get("error") or "").strip(),
        "legacy": bool(raw.get("legacy", False)),
    }


def _load_legacy_schedule_events(
    schedule_path: Path | None = None,
    schedule_log: Path | None = None,
) -> list[dict]:
    try:
        from scheduler import read_recent_schedule_runs
    except Exception:
        return []

    try:
        runs = read_recent_schedule_runs(
            schedule_path=schedule_path,
            log_path=schedule_log,
            max_runs=200,
        )
    except Exception:
        return []

    out: list[dict] = []
    for item in runs:
        if not isinstance(item, dict):
            continue
        run_at = str(item.get("run_at") or "").strip()
        summary = str(item.get("summary") or "").strip()
        if not run_at and not summary:
            continue
        status = str(item.get("status") or "ok").strip()
        src = str(item.get("source") or "scheduled").strip()
        out.append({
            "id": f"legacy-{run_at}",
            "ts": run_at,
            "level": _infer_level(status, None),
            "category": "scheduled_export",
            "action": "test_run" if src == "test" else "auto_run",
            "source": src,
            "status": status,
            "summary": summary,
            "detail": str(item.get("detail") or "").strip(),
            "metrics": {},
            "output_dir": "",
            "error": summary if status == "error" else "",
            "legacy": True,
        })
    return out


def _matches_category(ev_cat: str, filter_cat: str | None) -> bool:
    if not filter_cat or filter_cat == "all":
        return True
    if filter_cat == "cache_merge":
        return ev_cat in ("cache_cleanup", "merge_export")
    return ev_cat == filter_cat


def _matches_status_group(ev: dict, status_group: str | None) -> bool:
    if not status_group or status_group == "all":
        return True
    st = ev.get("status") or ""
    lvl = ev.get("level") or "info"
    if status_group == "errors":
        return lvl in ("error", "warning") or st in _ERROR_STATUSES
    if status_group == "updated":
        if st != "ok":
            return False
        if ev.get("category") != "scheduled_export":
            return True
        m = ev.get("metrics") or {}
        return (
            int(m.get("added_messages") or 0) > 0
            or int(m.get("total_messages") or 0) > 0
            or int(m.get("exported_chats") or 0) > 0
            or bool(ev.get("detail"))
        )
    return True


def _parse_ts(ts_str: str) -> datetime | None:
    try:
        return datetime.strptime(ts_str[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def read_events(
    history_dir: Path | None = None,
    *,
    days: int | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    category: str | None = None,
    status_group: str | None = None,
    query: str | None = None,
    include_legacy_schedule: bool = True,
    schedule_path: Path | None = None,
    schedule_log: Path | None = None,
    limit: int | None = None,
    now: datetime | None = None,
) -> list[dict]:
    """Read operational history events newest-first with optional filters and legacy merge."""
    hdir = Path(history_dir) if history_dir is not None else event_log_dir()
    events: list[dict] = []
    seen_keys: set[tuple[str, str]] = set()

    if hdir.is_dir():
        for path in sorted(hdir.glob("events-*.jsonl")):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
                s = line.strip()
                if not s:
                    continue
                try:
                    raw = json.loads(s)
                except ValueError:
                    continue
                norm = _normalize_event(raw)
                if norm is None:
                    continue
                events.append(norm)
                seen_keys.add((norm["ts"], norm["summary"]))

    if include_legacy_schedule:
        for leg in _load_legacy_schedule_events(schedule_path=schedule_path, schedule_log=schedule_log):
            key = (leg["ts"], leg["summary"])
            if key in seen_keys:
                continue
            seen_keys.add(key)
            events.append(leg)

    ref_now = now if now is not None else datetime.now()
    eff_since = since
    if days is not None and eff_since is None:
        if days <= 0:
            eff_since = ref_now.replace(hour=0, minute=0, second=0, microsecond=0)
        else:
            start_day = (ref_now - timedelta(days=days - 1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            eff_since = start_day

    q = str(query or "").strip().casefold()
    filtered: list[dict] = []
    for ev in events:
        if not _matches_category(ev.get("category") or "", category):
            continue
        if not _matches_status_group(ev, status_group):
            continue
        if eff_since is not None or until is not None:
            dt = _parse_ts(ev.get("ts") or "")
            if dt is None:
                continue
            if eff_since is not None and dt < eff_since:
                continue
            if until is not None and dt > until:
                continue
        if q:
            haystack = "\n".join([
                ev.get("ts") or "",
                ev.get("category") or "",
                CATEGORY_LABELS.get(ev.get("category") or "", ""),
                ev.get("status") or "",
                STATUS_LABELS.get(ev.get("status") or "", ""),
                ev.get("summary") or "",
                ev.get("detail") or "",
                ev.get("error") or "",
                ev.get("output_dir") or "",
            ]).casefold()
            if q not in haystack:
                continue
        filtered.append(ev)

    filtered.sort(key=lambda item: (item.get("ts") or "", item.get("id") or ""), reverse=True)
    if limit is not None and limit > 0:
        return filtered[:limit]
    return filtered


def summarize_events(events: list[dict], *, now: datetime | None = None) -> dict:
    """Summarize today's operational health and recent 24h failures."""
    ref_now = now if now is not None else datetime.now()
    today_prefix = ref_now.strftime("%Y-%m-%d")
    cutoff_24h = ref_now - timedelta(hours=24)

    sched_total = 0
    sched_updated = 0
    sched_idle = 0
    sched_skipped = 0
    sched_failed = 0
    sched_added = 0

    manual_total = 0
    manual_failed = 0
    manual_added = 0

    today_errors = 0
    today_warnings = 0
    recent_24h_errors: list[dict] = []

    for ev in events:
        ts = str(ev.get("ts") or "")
        cat = str(ev.get("category") or "")
        st = str(ev.get("status") or "")
        lvl = str(ev.get("level") or "info")
        metrics = ev.get("metrics") or {}
        dt = _parse_ts(ts)

        is_failure = lvl == "error" or st in ("error", "partial")
        is_warning = lvl == "warning" or st == "warning"

        if dt is not None and dt >= cutoff_24h and is_failure:
            recent_24h_errors.append(ev)

        if not ts.startswith(today_prefix):
            continue

        if is_failure:
            today_errors += 1
        elif is_warning:
            today_warnings += 1

        if cat == "scheduled_export":
            sched_total += 1
            added = int(metrics.get("added_messages") or 0)
            exported_chats = int(metrics.get("exported_chats") or 0)
            if st in ("error", "partial"):
                sched_failed += 1
                sched_added += added
            elif st == "skipped_no_change":
                sched_idle += 1
            elif st in ("skipped_wechat_not_running", "empty", "locked"):
                sched_skipped += 1
            elif st == "ok":
                if added > 0 or exported_chats > 0:
                    sched_updated += 1
                    sched_added += added
                else:
                    sched_idle += 1
        elif cat == "manual_export":
            manual_total += 1
            added = int(metrics.get("added_messages") or metrics.get("total_messages") or 0)
            if st in ("error", "partial"):
                manual_failed += 1
            elif st == "ok":
                manual_added += added

    recent_24h_errors.sort(key=lambda item: (item.get("ts") or "", item.get("id") or ""), reverse=True)
    latest_failure = recent_24h_errors[0] if recent_24h_errors else None
    has_alert = bool(recent_24h_errors or today_errors > 0)

    parts: list[str] = []
    if sched_total > 0:
        s_txt = f"定时 {sched_total} 次（更新 {sched_updated} / 无新增 {sched_idle}"
        if sched_skipped:
            s_txt += f" / 跳过 {sched_skipped}"
        if sched_failed:
            s_txt += f" / 失败 {sched_failed}"
        s_txt += f"，+{sched_added} 条）"
        parts.append(s_txt)
    if manual_total > 0:
        m_txt = f"手动 {manual_total} 次（+{manual_added} 条"
        if manual_failed:
            m_txt += f"，失败 {manual_failed}"
        m_txt += "）"
        parts.append(m_txt)

    if not parts:
        base_line = "今日暂无导出记录"
    else:
        base_line = "今日：" + " ｜ ".join(parts)

    if latest_failure is not None:
        fail_ts = str(latest_failure.get("ts") or "")[5:16]
        fail_sum = str(latest_failure.get("summary") or "发生异常")
        if len(fail_sum) > 48:
            fail_sum = fail_sum[:45] + "…"
        headline = f"⚠ 近24小时有 {len(recent_24h_errors)} 条失败/异常（最近 {fail_ts}：{fail_sum}） ｜ {base_line}"
    elif today_warnings > 0:
        headline = f"● {base_line} ｜ 警告 {today_warnings} 条"
    elif sched_total > 0 or manual_total > 0:
        headline = f"● {base_line} ｜ 全部正常"
    else:
        headline = f"● {base_line}"

    return {
        "today_date": today_prefix,
        "scheduled_total": sched_total,
        "scheduled_updated": sched_updated,
        "scheduled_idle": sched_idle,
        "scheduled_skipped": sched_skipped,
        "scheduled_failed": sched_failed,
        "scheduled_added": sched_added,
        "manual_total": manual_total,
        "manual_failed": manual_failed,
        "manual_added": manual_added,
        "today_errors": today_errors,
        "today_warnings": today_warnings,
        "recent_24h_error_count": len(recent_24h_errors),
        "latest_failure": latest_failure,
        "has_alert": has_alert,
        "headline": headline,
    }


def format_event_category(category: str) -> str:
    return CATEGORY_LABELS.get(category, category or "其他")


def format_event_status(status: str) -> str:
    return STATUS_LABELS.get(status, status or "—")


def format_event_quantity(event: dict) -> str:
    m = event.get("metrics") or {}
    st = str(event.get("status") or "")
    cat = str(event.get("category") or "")

    added = m.get("added_messages")
    total = m.get("total_messages")
    exp_chats = m.get("exported_chats")
    failed_chats = m.get("failed_chats")

    if cat in ("scheduled_export", "manual_export"):
        if added is not None and int(added) > 0:
            txt = f"+{int(added):,} 条"
            if exp_chats is not None and int(exp_chats) > 1:
                txt += f" ({int(exp_chats)}会话)"
            return txt
        if total is not None and int(total) > 0:
            txt = f"{int(total):,} 条"
            if exp_chats is not None and int(exp_chats) > 1:
                txt += f" ({int(exp_chats)}会话)"
            return txt
        if st == "skipped_no_change" or st == "no_new_messages":
            return "无新增"
        if st == "ok" and exp_chats == 0 and failed_chats == 0:
            return "无新增"
        if failed_chats is not None and int(failed_chats) > 0:
            return f"失败 {int(failed_chats)} 会话"
        return "—"

    if cat == "merge_export" and total is not None:
        return f"{int(total):,} 条"
    if cat == "cache_cleanup" and m.get("removed_count") is not None:
        return f"清理 {int(m['removed_count'])} 项"
    if cat == "schedule_config" and m.get("target_chats") is not None:
        return f"{int(m['target_chats'])} 个会话"
    return "—"


def format_event_detail_text(event: dict) -> str:
    lines = [
        f"时间：{event.get('ts') or '—'}",
        f"类别：{format_event_category(event.get('category') or '')}    状态：{format_event_status(event.get('status') or '')}    来源：{event.get('source') or '—'}",
        f"摘要：{event.get('summary') or '—'}",
    ]
    if event.get("detail"):
        lines.append(f"明细：{event['detail']}")
    metrics = event.get("metrics") or {}
    if metrics:
        m_parts = []
        label_map = {
            "mode": "模式",
            "scope": "范围",
            "target_chats": "目标会话数",
            "exported_chats": "更新会话数",
            "up_to_date_chats": "无新增会话",
            "skipped_empty_chats": "空/未找到",
            "failed_chats": "失败会话",
            "added_messages": "新增消息",
            "total_messages": "消息总数",
            "voice_transcripts": "语音转写",
            "voice_transcripts_failed": "转写失败",
            "duration_sec": "耗时(秒)",
            "removed_count": "清理目录数",
            "failed_count": "清理失败数",
            "source_batches": "合并批次数",
        }
        for k, v in metrics.items():
            lbl = label_map.get(k, k)
            m_parts.append(f"{lbl}={v}")
        lines.append("统计：" + "，".join(m_parts))
    if event.get("output_dir"):
        lines.append(f"输出目录：{event['output_dir']}")
    if event.get("error"):
        lines.append(f"错误信息：{event['error']}")
    if event.get("legacy"):
        lines.append("注：由早期 schedule.log / schedule.json 自动归并展示。")
    return "\n".join(lines)


def export_events_report(events: list[dict], dest_path: Path) -> Path:
    """Export filtered operational events to .csv (UTF-8 BOM) or .txt."""
    out = Path(dest_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.suffix.lower() == ".csv":
        with out.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["时间", "级别", "类别", "来源", "状态", "导出量", "摘要", "明细", "输出目录", "错误信息"])
            for ev in events:
                writer.writerow([
                    ev.get("ts") or "",
                    ev.get("level") or "",
                    format_event_category(ev.get("category") or ""),
                    ev.get("source") or "",
                    format_event_status(ev.get("status") or ""),
                    format_event_quantity(ev),
                    ev.get("summary") or "",
                    ev.get("detail") or "",
                    ev.get("output_dir") or "",
                    ev.get("error") or "",
                ])
        return out

    blocks = [format_event_detail_text(ev) for ev in events]
    content = ("\n" + ("-" * 60) + "\n").join(blocks)
    if content:
        content += "\n"
    out.write_text(content, encoding="utf-8")
    return out
