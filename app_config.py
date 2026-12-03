# -*- coding: utf-8 -*-
"""Persistent GUI/CLI user preferences stored under LOCALAPPDATA."""
from __future__ import annotations

import json
import os
from pathlib import Path

APP_DATA_DIR_NAME = "WeChat-Chat-Export-for-LLM"
SETTINGS_FILENAME = "settings.json"

DEFAULT_SETTINGS = {
    "out_dir": "",
    "db_dir": "",
    "last_chat_name": "",
    "images": True,
    "files": True,
    "voices": False,
    "videos": False,
    "transcribe": False,
    "asr_model": "",
    "asr_hotwords": "",
    "retranscribe": False,
    "llm_compact": False,
    "split_chars": 0,
}


def persistent_app_data_dir() -> Path:
    """Return persistent per-user app data directory."""
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        return Path(local_appdata) / APP_DATA_DIR_NAME
    return Path.home() / ".wechat-chat-export-for-llm"


def settings_file_path() -> Path:
    return persistent_app_data_dir() / SETTINGS_FILENAME


def load_settings(path: Path | None = None) -> dict:
    """Load saved user settings, falling back to safe defaults on missing/corrupt JSON."""
    cfg_path = Path(path) if path is not None else settings_file_path()
    merged = dict(DEFAULT_SETTINGS)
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
        if isinstance(default_val, bool):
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
    for key, default_val in DEFAULT_SETTINGS.items():
        val = settings.get(key, default_val)
        if isinstance(default_val, bool):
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
    os.replace(tmp, cfg_path)
    return cfg_path
