# -*- coding: utf-8 -*-
"""LLM-friendly compact formatting, token/char chunk splitting, and full+delta merge."""
from __future__ import annotations

from datetime import datetime
import html
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import quote

from export_range import (
    PARSER_SCHEMA_VERSION,
    _low_type,
    _safe_int,
    msg_dedup_key as _msg_dedup_key,
)

_DATE_BANNER_RE = re.compile(r"^========== (\d{4}-\d{2}-\d{2}) ==========", re.M)


def media_label(media: dict) -> str:
    return {
        "image": "图片",
        "file": "文件",
        "voice": "语音",
        "video": "视频",
    }.get(media.get("kind"), "附件")


def markdown_href(rel_path: str) -> str:
    return quote(rel_path.replace("\\", "/"), safe="/._-~")


def md_message_content(content: str) -> str:
    return (content or "").replace("\n", "  \n")


def write_txt(
    parsed: list[dict],
    path: Path,
    is_group: bool,
    target_name: str,
    app_version: str = "",
    scope_note: str | None = None,
) -> Path:
    """Write human- and LLM-readable chat transcript TXT."""
    path = Path(path)
    with path.open("w", encoding="utf-8-sig", newline="\n") as f:
        f.write(f"WeChat Chat Export for LLM{' v' + app_version if app_version else ''}\n")
        f.write(f"会话类型：{'群聊' if is_group else '私聊'}\n")
        f.write(f"会话名称：{target_name}\n")
        if scope_note:
            f.write(f"导出范围：{scope_note}\n")
        f.write(f"消息总数：{len(parsed)}\n")
        f.write("=" * 70 + "\n\n")
        last_date = None
        for m in parsed:
            date = m["time"][:10] if len(m["time"]) >= 10 else ""
            if date and date != last_date:
                if last_date is not None:
                    f.write("\n")
                f.write(f"========== {date} ==========\n\n")
                last_date = date
            f.write(f"{m['time']} | {m['sender']}：{m['content'] or '[' + m['type'] + ']'}\n")
            media = m.get("media")
            if media and media.get("available") and media.get("path"):
                f.write(f"    ↳ {media_label(media)}：{media['path']}\n")
            transcript = m.get("transcript") or (media or {}).get("transcript")
            if transcript:
                source = m.get("transcript_source") or (media or {}).get("transcript_source")
                label = "转文字（本地识别）" if source == "local_asr" else "转文字"
                f.write(f"    ↳ {label}：{transcript}\n")
    return path


def write_markdown(
    parsed: list[dict],
    path: Path,
    is_group: bool,
    target_name: str,
    app_version: str = "",
    scope_note: str | None = None,
) -> Path:
    """Write Markdown chat export with inline image previews and relative media links."""
    path = Path(path)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        f.write(f"# {target_name}\n\n")
        f.write(f"- 导出器：WeChat Chat Export for LLM{' v' + app_version if app_version else ''}\n")
        f.write(f"- 会话类型：{'群聊' if is_group else '私聊'}\n")
        if scope_note:
            f.write(f"- 导出范围：{scope_note}\n")
        f.write(f"- 消息总数：{len(parsed)}\n\n")
        last_date = None
        for m in parsed:
            date = m["time"][:10] if len(m["time"]) >= 10 else ""
            time_only = m["time"][11:19] if len(m["time"]) >= 19 else m["time"]
            if date and date != last_date:
                f.write(f"\n## {date}\n\n")
                last_date = date
            content = md_message_content(m["content"] or f"[{m['type']}]")
            f.write(f"**{time_only} | {m['sender']}：** {content}\n\n")
            media = m.get("media")
            if media and media.get("available") and media.get("path"):
                href = markdown_href(media["path"])
                kind = media.get("kind")
                if kind == "image":
                    if media.get("previewable"):
                        alt = "图片"
                        if str(media.get("variant") or "").startswith("thumbnail"):
                            alt = "图片（缩略图）"
                        safe_alt = html.escape(alt, quote=True)
                        f.write(f'<img src="{href}" alt="{safe_alt}" width="640">\n\n')
                    else:
                        f.write(f"[打开图片文件]({href})\n\n")
                elif kind == "file":
                    label = (media.get("name") or Path(media["path"]).name).replace("[", "\\[").replace("]", "\\]")
                    f.write(f"[文件：{label}]({href})\n\n")
                elif kind == "voice":
                    label = "播放语音（WAV）" if media.get("decoded") else "打开语音文件（SILK）"
                    f.write(f"[{label}]({href})\n\n")
                elif kind == "video":
                    f.write(f"[播放视频]({href})\n\n")
            transcript = m.get("transcript") or (media or {}).get("transcript")
            if transcript:
                source = m.get("transcript_source") or (media or {}).get("transcript_source")
                label = "语音转文字（本地识别）" if source == "local_asr" else "语音转文字"
                f.write(f"> {label}：{md_message_content(transcript)}\n\n")
    return path


def _parse_msg_timestamp(time_text: str) -> int | None:
    text = (time_text or "").strip()
    if len(text) < 19:
        return None
    try:
        return int(datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S").timestamp())
    except ValueError:
        return None


def _compact_message_body(msg: dict) -> tuple[str, bool]:
    """Return compact message text and whether it is eligible for consecutive merge."""
    content = str(msg.get("content") or "").strip()
    msg_type = str(msg.get("type") or "")
    media = msg.get("media") if isinstance(msg.get("media"), dict) else None
    transcript = str(msg.get("transcript") or (media or {}).get("transcript") or "").strip()

    # Voice message: inline transcript directly so LLM reads speech without extra path noise.
    lt = _low_type(msg.get("type_code"))
    if msg_type == "语音" or lt == 34:
        if transcript:
            return f"[语音] {transcript}", False
        return "[语音]", False

    if media and media.get("kind") == "file" and media.get("name"):
        if content.startswith("[文件]"):
            return content, False
        return f"[文件] {media['name']}", False

    display = content or (f"[{msg_type}]" if msg_type else "[消息]")
    is_plain_text = (
        lt in (1, None)
        and msg_type == "文本"
        and not display.startswith("[")
        and "\n" not in display
        and "\n    ↳ " not in display
    )
    return display, is_plain_text


def render_llm_compact_text(
    parsed: list[dict],
    is_group: bool,
    target_name: str,
    app_version: str = "",
    scope_note: str | None = None,
    merge_window_seconds: int = 120,
) -> str:
    """Render token-efficient TXT for LLMs: inline voice transcripts & merge short bursts."""
    lines = [
        f"WeChat Chat Export (LLM Compact){' v' + app_version if app_version else ''}",
        f"会话类型：{'群聊' if is_group else '私聊'}",
        f"会话名称：{target_name}",
    ]
    if scope_note:
        lines.append(f"导出范围：{scope_note}")
    lines.append(f"消息总数：{len(parsed)}")
    lines.append("=" * 70)
    lines.append("")

    last_date = None
    prev_sender = None
    prev_ts = None
    prev_plain = False
    pending_bodies: list[str] = []
    pending_header = ""

    def flush_pending():
        nonlocal pending_bodies, pending_header
        if pending_header:
            lines.append(f"{pending_header}{chr(10).join(pending_bodies)}")
            pending_header = ""
            pending_bodies = []

    for msg in parsed:
        time_text = str(msg.get("time") or "")
        date = time_text[:10] if len(time_text) >= 10 else ""
        if date and date != last_date:
            flush_pending()
            if last_date is not None:
                lines.append("")
            lines.append(f"========== {date} ==========")
            lines.append("")
            last_date = date
            prev_sender = None
            prev_ts = None
            prev_plain = False

        sender = str(msg.get("sender") or "未知")
        body, is_plain = _compact_message_body(msg)
        ts = _parse_msg_timestamp(time_text)

        can_merge = (
            is_plain
            and prev_plain
            and sender == prev_sender
            and ts is not None
            and prev_ts is not None
            and 0 <= (ts - prev_ts) <= merge_window_seconds
        )
        if can_merge:
            pending_bodies.append(body)
            prev_ts = ts
        else:
            flush_pending()
            hhmmss = time_text[11:19] if len(time_text) >= 19 else time_text
            pending_header = f"{hhmmss} | {sender}："
            pending_bodies = [body]
            prev_sender = sender
            prev_ts = ts
            prev_plain = is_plain

    flush_pending()
    lines.append("")
    return "\n".join(lines)


def write_llm_compact_txt(
    parsed: list[dict],
    path: Path,
    is_group: bool,
    target_name: str,
    app_version: str = "",
    scope_note: str | None = None,
) -> Path:
    text = render_llm_compact_text(
        parsed,
        is_group=is_group,
        target_name=target_name,
        app_version=app_version,
        scope_note=scope_note,
    )
    path.write_text(text, encoding="utf-8-sig", newline="\n")
    return path


def _chunk_date_bounds(chunk_text: str) -> tuple[str | None, str | None, int]:
    dates = _DATE_BANNER_RE.findall(chunk_text)
    if not dates:
        return None, None, 0
    unique_dates = list(dict.fromkeys(dates))
    return unique_dates[0], unique_dates[-1], len(unique_dates)


def _unlink_force(path: Path):
    if path.exists():
        try:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        path.unlink()


def _clear_ai_parts_dir(parts_dir: Path):
    if not parts_dir.is_dir():
        return
    for item in parts_dir.iterdir():
        if item.is_file() and (item.suffix.lower() == ".txt" or item.name == "00_索引_发给AI先看这个.md"):
            try:
                _unlink_force(item)
            except OSError:
                pass


def split_text_by_date_chunks(
    text_path: Path,
    max_chars: int,
) -> list[Path]:
    """Split an exported TXT file into ai_parts/ chunks with date filenames and AI index.

    - max_chars == 0: disabled, returns [].
    - max_chars == -1: split by calendar month (YYYY-MM).
    - max_chars > 0: split along date boundaries up to max_chars per part.
    """
    if max_chars is None or int(max_chars) == 0:
        return []
    max_chars = int(max_chars)
    text_path = Path(text_path)
    full_text = text_path.read_text(encoding="utf-8-sig")
    if max_chars > 0 and len(full_text) <= max_chars:
        return []

    sep = "=" * 70
    header = ""
    body = full_text
    idx = full_text.find(sep)
    if idx != -1:
        end_sep = idx + len(sep)
        header = full_text[:end_sep].rstrip() + "\n\n"
        body = full_text[end_sep:].lstrip("\r\n")

    blocks: list[str] = []
    current_lines: list[str] = []
    for line in body.splitlines(keepends=True):
        if line.startswith("========== ") and current_lines:
            blocks.append("".join(current_lines))
            current_lines = [line]
        else:
            current_lines.append(line)
    if current_lines:
        blocks.append("".join(current_lines))

    chunks_with_tags: list[tuple[str, str | None]] = []

    if max_chars == -1:
        month_groups: dict[str, list[str]] = {}
        current_month = "undated"
        for blk in blocks:
            m = _DATE_BANNER_RE.search(blk)
            if m:
                current_month = m.group(1)[:7]
            month_groups.setdefault(current_month, []).append(blk)
        if len(month_groups) <= 1 and len(full_text) <= 50000:
            return []
        for month_key, blks in month_groups.items():
            joined = "".join(blks).strip("\r\n")
            if joined:
                chunks_with_tags.append((joined, month_key if month_key != "undated" else None))
    else:
        normalized_blocks: list[str] = []
        budget = max(1000, max_chars - len(header) - 100)
        for blk in blocks:
            if len(blk) <= budget:
                normalized_blocks.append(blk)
                continue
            sub_buf: list[str] = []
            sub_len = 0
            for line in blk.splitlines(keepends=True):
                if sub_buf and sub_len + len(line) > budget:
                    normalized_blocks.append("".join(sub_buf))
                    sub_buf = [line]
                    sub_len = len(line)
                else:
                    sub_buf.append(line)
                    sub_len += len(line)
            if sub_buf:
                normalized_blocks.append("".join(sub_buf))

        cur: list[str] = []
        cur_len = 0
        for blk in normalized_blocks:
            if cur and cur_len + len(blk) > budget:
                chunks_with_tags.append(("".join(cur).strip("\r\n"), None))
                cur = [blk]
                cur_len = len(blk)
            else:
                cur.append(blk)
                cur_len += len(blk)
        if cur:
            chunks_with_tags.append(("".join(cur).strip("\r\n"), None))

    if not chunks_with_tags:
        return []

    parts_dir = text_path.parent / "ai_parts"
    parts_dir.mkdir(parents=True, exist_ok=True)
    _clear_ai_parts_dir(parts_dir)
    # Remove any legacy root-level *_part*.txt from earlier versions.
    for stale in text_path.parent.glob(f"{text_path.stem}_part*.txt"):
        try:
            _unlink_force(stale)
        except OSError:
            pass

    out_paths: list[Path] = []
    index_rows: list[str] = []
    total = len(chunks_with_tags)
    last_known_date: str | None = None

    for i, (chunk, month_tag) in enumerate(chunks_with_tags, 1):
        start_d, end_d, day_count = _chunk_date_bounds(chunk)
        if start_d:
            last_known_date = end_d or start_d
        elif last_known_date:
            start_d = end_d = last_known_date

        if month_tag:
            fname = f"{i:02d}_{month_tag}.txt"
            range_label = f"{start_d} ～ {end_d}" if start_d and end_d else month_tag
        elif start_d and end_d and start_d != end_d:
            fname = f"{i:02d}_{start_d}_to_{end_d}.txt"
            range_label = f"{start_d} ～ {end_d}"
        elif start_d:
            fname = f"{i:02d}_{start_d}.txt"
            range_label = start_d
        else:
            fname = f"{i:02d}_part.txt"
            range_label = "未标日期"

        part_path = parts_dir / fname
        if part_path.exists():
            part_path = parts_dir / f"{i:02d}_{part_path.stem.split('_', 1)[1]}_seg{i}.txt"

        part_header = (
            f"{header}[分段 {i}/{total} | 日期范围：{range_label} | 约 {len(chunk):,} 字]\n\n"
            if header
            else f"[分段 {i}/{total} | 日期范围：{range_label} | 约 {len(chunk):,} 字]\n\n"
        )
        part_path.write_text(part_header + chunk + "\n", encoding="utf-8-sig", newline="\n")
        out_paths.append(part_path)
        index_rows.append(
            f"| {i} | `{part_path.name}` | {range_label} | {day_count or '续'} | {len(chunk):,} |"
        )

    index_path = parts_dir / "00_索引_发给AI先看这个.md"
    index_lines = [
        f"# AI 分段阅读索引（共 {total} 个分段）",
        "",
        f"- 来源文件：`{text_path.name}`",
        "- 建议用法：按时间顺序把下面的分段逐个发给 AI，最后让 AI 汇总需求清单。",
        "",
        "> 推荐提示词：「这是一份微信聊天记录的分段，请提取其中客户口头提到、但正式文档里可能漏掉的所有需求、修改意见、时间约定与待确认问题，按日期和模块列成清单。」",
        "",
        "| 序号 | 文件名 | 日期范围 | 包含天数 | 字数 |",
        "| ---: | --- | --- | ---: | ---: |",
        *index_rows,
        "",
    ]
    index_path.write_text("\n".join(index_lines), encoding="utf-8", newline="\n")
    return out_paths


def _msg_sort_key(msg: dict) -> tuple:
    return (
        _safe_int(msg.get("sort_seq")),
        _safe_int(msg.get("local_id")),
        str(msg.get("time") or ""),
    )


def _retarget_media_paths(msg: dict, src_dir: Path, base_dir: Path) -> dict:
    """Copy msg dict and rewrite relative media paths so they resolve from base_dir."""
    out = dict(msg)
    media = msg.get("media")
    if not isinstance(media, dict):
        return out
    media_copy = dict(media)
    if src_dir.resolve() != base_dir.resolve():
        for key in ("path", "silk_path"):
            val = media_copy.get(key)
            if not val:
                continue
            try:
                abs_path = (src_dir / Path(val)).resolve()
                media_copy[key] = os.path.relpath(abs_path, base_dir.resolve()).replace("\\", "/")
            except Exception:
                pass
    out["media"] = media_copy
    return out


def merge_chat_exports(
    base_chat_dir: Path,
    *,
    llm_compact: bool = True,
    split_chars: int = 0,
    write_txt_fn=None,
    write_md_fn=None,
    app_version: str = "",
) -> dict:
    """Merge chat_full_parsed.json and all delta_*/chat_delta_parsed.json into chat_merged_*."""
    base_dir = Path(base_chat_dir)
    if not base_dir.is_dir():
        raise ValueError(f"会话导出目录不存在：{base_dir}")

    sources: list[Path] = []
    full_json = base_dir / "chat_full_parsed.json"
    if full_json.is_file():
        sources.append(full_json)
    for delta_dir in sorted(base_dir.glob("delta_*")):
        if delta_dir.is_dir():
            cand = delta_dir / "chat_delta_parsed.json"
            if cand.is_file():
                sources.append(cand)

    if not sources:
        raise ValueError(
            f"在 {base_dir} 下未找到 chat_full_parsed.json 或 delta_*/chat_delta_parsed.json。"
        )

    merged_map: dict[tuple, dict] = {}
    chat_name = base_dir.name
    is_group = False
    version = app_version

    for src_json in sources:
        data = json.loads(src_json.read_text(encoding="utf-8-sig"))
        chat_name = data.get("chat_name") or chat_name
        is_group = data.get("chat_type") == "group" or is_group
        if not version:
            version = str(data.get("exporter_version") or "")
        for msg in data.get("messages") or []:
            fixed = _retarget_media_paths(msg, src_json.parent, base_dir)
            key = _msg_dedup_key(fixed)
            # Later delta exports overwrite earlier entries with richer transcripts if present.
            merged_map[key] = fixed

    merged_msgs = sorted(merged_map.values(), key=_msg_sort_key)
    scope_note = f"合并全量与增量（共 {len(sources)} 个批次）"

    txt_path = base_dir / "chat_merged_for_llm.txt"
    md_path = base_dir / "chat_merged_for_llm.md"
    json_path = base_dir / "chat_merged_parsed.json"

    if write_txt_fn is not None:
        write_txt_fn(merged_msgs, txt_path, is_group, chat_name, scope_note=scope_note)
    else:
        write_llm_compact_txt(
            merged_msgs, txt_path, is_group, chat_name, app_version=version, scope_note=scope_note
        )
    if write_md_fn is not None:
        write_md_fn(merged_msgs, md_path, is_group, chat_name, scope_note=scope_note)

    compact_path = None
    if llm_compact:
        compact_path = base_dir / "chat_merged_for_llm_compact.txt"
        write_llm_compact_txt(
            merged_msgs,
            compact_path,
            is_group,
            chat_name,
            app_version=version,
            scope_note=scope_note,
        )

    chunk_paths: list[Path] = []
    if split_chars and int(split_chars) != 0:
        chunk_target = compact_path or txt_path
        chunk_paths = split_text_by_date_chunks(chunk_target, int(split_chars))

    json_path.write_text(
        json.dumps(
            {
                "exporter_version": version,
                "parser_schema_version": PARSER_SCHEMA_VERSION,
                "chat_type": "group" if is_group else "private",
                "chat_name": chat_name,
                "export_mode": "merged",
                "scope_label": scope_note,
                "source_files": [str(p.relative_to(base_dir)) for p in sources],
                "message_count": len(merged_msgs),
                "messages": merged_msgs,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8-sig",
    )

    return {
        "chat_name": chat_name,
        "is_group": is_group,
        "source_count": len(sources),
        "message_count": len(merged_msgs),
        "output_dir": str(base_dir.resolve()),
        "txt": str(txt_path.resolve()),
        "md": str(md_path.resolve()) if md_path.exists() else None,
        "compact_txt": str(compact_path.resolve()) if compact_path else None,
        "chunk_files": [str(p.resolve()) for p in chunk_paths],
        "json": str(json_path.resolve()),
    }
