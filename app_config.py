# -*- coding: utf-8 -*-
"""Persistent GUI/CLI user preferences stored under LOCALAPPDATA."""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from window_utils import sanitize_window_bounds_entry

APP_DATA_DIR_NAME = "WeChat-Chat-Export-for-LLM"
SETTINGS_FILENAME = "settings.json"
MAX_RECENT_CHATS = 30
MAX_SELECTED_CHATS = 200
MAX_WINDOW_BOUNDS_KEYS = 20

DEFAULT_SETTINGS = {
    "out_dir": "",
    "db_dir": "",
    "last_chat_name": "",
    "images": True,
    "files": True,
    "voices": True,
    "videos": True,
    "transcribe": True,
    "asr_model": "",
    "asr_hotwords": "",
    "gpu_engine_dir": "",
    "retranscribe": False,
    "llm_compact": True,
    "split_chars": 50000,
    "overwrite_existing": True,
    "recent_chats": [],
    "last_selected_chats": [],
    "window_bounds": {},
}


def persistent_app_data_dir() -> Path:
    """Return persistent per-user app data directory."""
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        return Path(local_appdata) / APP_DATA_DIR_NAME
    return Path.home() / ".wechat-chat-export-for-llm"


def settings_file_path() -> Path:
    return persistent_app_data_dir() / SETTINGS_FILENAME


def _sanitize_recent_chats(raw_list, limit: int = MAX_RECENT_CHATS) -> list[dict]:
    if not isinstance(raw_list, list):
        return []
    cleaned: list[dict] = []
    seen: set[str] = set()
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        username = str(item.get("username") or "").strip()
        is_group = bool(item.get("is_group", False))
        if not name and not username:
            continue
        display = name or username
        dedup_key = f"u:{username}" if username else f"n:{display.casefold()}"
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        cleaned.append({
            "name": display,
            "username": username,
            "is_group": is_group,
        })
        if len(cleaned) >= limit:
            break
    return cleaned


def record_recent_chat(
    recent_list: list[dict] | None,
    name: str,
    username: str = "",
    is_group: bool = False,
    limit: int = MAX_RECENT_CHATS,
) -> list[dict]:
    """Insert/promote a chat to the top of recent_chats with deduplication."""
    clean_name = (name or "").strip()
    clean_user = (username or "").strip()
    if not clean_name and not clean_user:
        return _sanitize_recent_chats(recent_list or [], limit=limit)

    entry = {
        "name": clean_name or clean_user,
        "username": clean_user,
        "is_group": bool(is_group),
    }
    rest = []
    for item in _sanitize_recent_chats(recent_list or [], limit=limit):
        item_user = item.get("username") or ""
        item_name = item.get("name") or ""
        if clean_user and item_user and item_user == clean_user:
            continue
        if not clean_user and not item_user and item_name.casefold() == entry["name"].casefold():
            continue
        if clean_user and not item_user and item_name.casefold() == entry["name"].casefold():
            continue
        rest.append(item)
    return [entry] + rest[: max(0, limit - 1)]


def _sanitize_window_bounds(raw) -> dict[str, dict[str, int]]:
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, dict[str, int]] = {}
    for key, val in raw.items():
        clean_key = str(key or "").strip()
        if not clean_key:
            continue
        entry = sanitize_window_bounds_entry(val)
        if entry is None:
            continue
        cleaned[clean_key] = entry
        if len(cleaned) >= MAX_WINDOW_BOUNDS_KEYS:
            break
    return cleaned


def _normalize_split_chars(val, default_val: int) -> int:
    try:
        num = int(val)
    except (TypeError, ValueError):
        return default_val
    if num == -1:
        return -1
    return max(0, num)


def load_settings(path: Path | None = None) -> dict:
    """Load saved user settings, falling back to safe defaults on missing/corrupt JSON."""
    cfg_path = Path(path) if path is not None else settings_file_path()
    merged = {
        k: (
            list(v)
            if isinstance(v, list)
            else (dict(v) if isinstance(v, dict) else v)
        )
        for k, v in DEFAULT_SETTINGS.items()
    }
    if not cfg_path.is_file():
        return merged
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, json.JSONDecodeError):
        return merged
    if not isinstance(raw, dict):
        return merged

    for key, default_val in DEFAULT_SETTINGS.items():
        if key not in raw:
            continue
        val = raw[key]
        if key == "recent_chats":
            merged[key] = _sanitize_recent_chats(val)
        elif key == "last_selected_chats":
            merged[key] = _sanitize_recent_chats(val, limit=MAX_SELECTED_CHATS)
        elif key == "window_bounds":
            merged[key] = _sanitize_window_bounds(val)
        elif key == "split_chars":
            merged[key] = _normalize_split_chars(val, default_val)
        elif isinstance(default_val, bool):
            merged[key] = bool(val)
        elif isinstance(default_val, int):
            try:
                merged[key] = max(0, int(val))
            except (TypeError, ValueError):
                merged[key] = default_val
        elif isinstance(default_val, str):
            merged[key] = str(val) if val is not None else ""
    return merged


def save_settings(settings: dict, path: Path | None = None) -> Path:
    """Atomically persist user settings (never store secrets or chat content)."""
    cfg_path = Path(path) if path is not None else settings_file_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {}
    if cfg_path.is_file():
        try:
            existing = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(existing, dict):
                for extra_k, extra_v in existing.items():
                    if extra_k not in DEFAULT_SETTINGS:
                        payload[extra_k] = extra_v
        except (OSError, ValueError, json.JSONDecodeError):
            pass

    for key, default_val in DEFAULT_SETTINGS.items():
        val = settings.get(key, default_val)
        if key == "recent_chats":
            payload[key] = _sanitize_recent_chats(val)
        elif key == "last_selected_chats":
            payload[key] = _sanitize_recent_chats(val, limit=MAX_SELECTED_CHATS)
        elif key == "window_bounds":
            payload[key] = _sanitize_window_bounds(val)
        elif key == "split_chars":
            payload[key] = _normalize_split_chars(val, default_val)
        elif isinstance(default_val, bool):
            payload[key] = bool(val)
        elif isinstance(default_val, int):
            try:
                payload[key] = max(0, int(val))
            except (TypeError, ValueError):
                payload[key] = default_val
        else:
            payload[key] = str(val) if val is not None else ""

    tmp = cfg_path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    if cfg_path.exists():
        try:
            os.chmod(cfg_path, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
    os.replace(tmp, cfg_path)
    return cfg_path
