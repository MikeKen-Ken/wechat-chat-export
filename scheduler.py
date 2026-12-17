# -*- coding: utf-8 -*-
"""Windows Task Scheduler integration and headless daily incremental export runner."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape as _xml_escape

import psutil

from app_config import load_settings, persistent_app_data_dir
from asr_engine import close_all_active_gpu_recognizers, default_asr_model
from event_log import append_event
import export_range
import exporter_core

TASK_NAME = "WeChatChatExportDaily"
WECHAT_PROCESS_NAMES = {"weixin.exe", "wechat.exe"}
INTERVAL_HOURS_CHOICES = (1, 2, 3, 4, 6, 8, 12)
_TIME_RE = re.compile(r"^\s*(\d{1,2})\s*[:：]\s*(\d{1,2})\s*$")
_MAX_LOG_BYTES = 1024 * 1024
_TRIM_LOG_BYTES = 512 * 1024
MAX_RUN_HISTORY = 30
_LOG_LINE_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s*(.+)$")
_TERMINAL_LOG_PREFIXES = (
    "完成：",
    "微信未运行",
    "微信消息库无变化",
    "未配置任何定时导出",
    "定时导出异常：",
    "已有定时导出任务正在运行",
)

DEFAULT_SCHEDULE = {
    "enabled": False,
    "daily_enabled": False,
    "time": "22:00",
    "interval_enabled": False,
    "interval_hours": 2,
    "catch_up": True,
    "chats": [],
    "last_run_at": "",
    "last_status": "",
    "last_summary": "",
    "last_db_fingerprint": "",
    "last_context_hash": "",
    "run_history": [],
}


def schedule_config_path() -> Path:
    return persistent_app_data_dir() / "schedule.json"


def schedule_log_path() -> Path:
    return persistent_app_data_dir() / "logs" / "schedule.log"


def schedule_lock_path() -> Path:
    return persistent_app_data_dir() / "schedule.lock"


def _default_exports_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "exports"
    return Path(__file__).resolve().parent / "exports"


def _subprocess_no_window() -> dict:
    if os.name != "nt":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
    si.wShowWindow = 0
    return {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
        "startupinfo": si,
    }


def validate_time_hhmm(value: str) -> str:
    m = _TIME_RE.match(str(value or ""))
    if not m:
        raise ValueError("时间格式无效，请使用 HH:MM（例如 22:00）。")
    hour = int(m.group(1))
    minute = int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("时间超出范围，小时应为 00–23，分钟应为 00–59。")
    return f"{hour:02d}:{minute:02d}"


def validate_interval_hours(value) -> int:
    if isinstance(value, bool):
        raise ValueError("间隔小时数必须是 1–24 之间的整数。")
    try:
        hours = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("间隔小时数必须是 1–24 之间的整数。") from exc
    if not (1 <= hours <= 24):
        raise ValueError("间隔小时数必须是 1–24 之间的整数。")
    return hours


def describe_schedule_triggers(cfg: dict) -> str:
    daily_on = bool(cfg.get("daily_enabled"))
    interval_on = bool(cfg.get("interval_enabled"))
    if not daily_on and not interval_on and cfg.get("enabled"):
        daily_on = True
    time_str = str(cfg.get("time") or DEFAULT_SCHEDULE["time"])
    try:
        hours = validate_interval_hours(cfg.get("interval_hours", DEFAULT_SCHEDULE["interval_hours"]))
    except ValueError:
        hours = DEFAULT_SCHEDULE["interval_hours"]

    if daily_on and interval_on:
        return f"每天 {time_str} + 每隔 {hours} 小时"
    if daily_on:
        return f"每天 {time_str}"
    if interval_on:
        return f"每隔 {hours} 小时"
    return "未开启"


def format_schedule_button_label(cfg: dict) -> str:
    daily_on = bool(cfg.get("daily_enabled"))
    interval_on = bool(cfg.get("interval_enabled"))
    if not daily_on and not interval_on and cfg.get("enabled"):
        daily_on = True
    if not (daily_on or interval_on):
        return "定时自动导出…"
    if not (cfg.get("chats") or []):
        return "定时导出（未选会话）"
    time_str = str(cfg.get("time") or DEFAULT_SCHEDULE["time"])
    try:
        hours = validate_interval_hours(cfg.get("interval_hours", DEFAULT_SCHEDULE["interval_hours"]))
    except ValueError:
        hours = DEFAULT_SCHEDULE["interval_hours"]

    if daily_on and interval_on:
        return f"定时（{time_str}+每{hours}h）"
    if daily_on:
        return f"定时（每天 {time_str}）"
    return f"定时（每 {hours} 小时）"


def _sanitize_schedule_chats(items) -> list[dict]:
    if not isinstance(items, list):
        return []
    cleaned: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for raw in items:
        if isinstance(raw, dict):
            name = str(raw.get("name") or "").strip()
            username = str(raw.get("username") or "").strip()
            is_group = bool(raw.get("is_group")) or username.endswith("@chatroom")
        else:
            name = str(raw or "").strip()
            username = ""
            is_group = False
        if not name and not username:
            continue
        dedup_key = ("u", username) if username else ("n", name)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        cleaned.append({
            "name": name or username,
            "username": username,
            "is_group": is_group,
        })
    return cleaned


def _sanitize_run_history(items, limit: int = MAX_RUN_HISTORY) -> list[dict]:
    if not isinstance(items, list):
        return []
    cleaned: list[dict] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        run_at = str(raw.get("run_at") or "").strip()
        status = str(raw.get("status") or "").strip()
        summary = str(raw.get("summary") or "").strip()
        detail = str(raw.get("detail") or "").strip()
        source = str(raw.get("source") or "scheduled").strip()
        if source not in ("scheduled", "test"):
            source = "scheduled"
        if not run_at and not summary:
            continue
        item = {
            "run_at": run_at,
            "status": status,
            "summary": summary,
            "detail": detail,
            "source": source,
        }
        first_run_at = str(raw.get("first_run_at") or "").strip()
        if first_run_at:
            item["first_run_at"] = first_run_at
        if "check_count" in raw:
            try:
                cnt = int(raw.get("check_count") or 1)
                if cnt >= 1:
                    item["check_count"] = cnt
            except (TypeError, ValueError):
                pass
        if "foldable_idle" in raw:
            item["foldable_idle"] = bool(raw.get("foldable_idle"))
        cleaned.append(item)
    if limit > 0:
        return cleaned[-limit:]
    return cleaned


def load_schedule(path: Path | None = None) -> dict:
    cfg_path = Path(path) if path is not None else schedule_config_path()
    merged = {
        k: (list(v) if isinstance(v, list) else v)
        for k, v in DEFAULT_SCHEDULE.items()
    }
    if not cfg_path.is_file():
        return merged
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, json.JSONDecodeError):
        return merged
    if not isinstance(raw, dict):
        return merged

    if "daily_enabled" in raw or "interval_enabled" in raw:
        merged["daily_enabled"] = bool(raw.get("daily_enabled"))
        merged["interval_enabled"] = bool(raw.get("interval_enabled"))
    elif "enabled" in raw:
        # Migrate legacy single-mode config: enabled=True meant daily fixed time.
        merged["daily_enabled"] = bool(raw.get("enabled"))
        merged["interval_enabled"] = False
    merged["enabled"] = bool(merged["daily_enabled"] or merged["interval_enabled"])

    if "time" in raw:
        try:
            merged["time"] = validate_time_hhmm(str(raw.get("time") or ""))
        except ValueError:
            pass
    if "interval_hours" in raw:
        try:
            merged["interval_hours"] = validate_interval_hours(raw.get("interval_hours"))
        except ValueError:
            pass
    if "catch_up" in raw:
        merged["catch_up"] = bool(raw.get("catch_up"))
    if "chats" in raw:
        merged["chats"] = _sanitize_schedule_chats(raw.get("chats"))
    if "run_history" in raw:
        merged["run_history"] = _sanitize_run_history(raw.get("run_history"))
    for s_key in ("last_run_at", "last_status", "last_summary", "last_db_fingerprint", "last_context_hash"):
        if s_key in raw and raw[s_key] is not None:
            merged[s_key] = str(raw[s_key])
    for extra_k, extra_v in raw.items():
        if extra_k not in merged:
            merged[extra_k] = extra_v
    return merged


def save_schedule(cfg: dict, path: Path | None = None) -> Path:
    cfg_path = Path(path) if path is not None else schedule_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {}
    existing_history: list[dict] | None = None
    existing_fp = ""
    existing_ctx = ""
    if cfg_path.is_file():
        try:
            existing = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(existing, dict):
                if "run_history" in existing:
                    existing_history = _sanitize_run_history(existing.get("run_history"))
                if existing.get("last_db_fingerprint") is not None:
                    existing_fp = str(existing.get("last_db_fingerprint") or "")
                if existing.get("last_context_hash") is not None:
                    existing_ctx = str(existing.get("last_context_hash") or "")
                for extra_k, extra_v in existing.items():
                    if extra_k not in DEFAULT_SCHEDULE:
                        payload[extra_k] = extra_v
        except (OSError, ValueError, json.JSONDecodeError):
            pass

    if "daily_enabled" in cfg or "interval_enabled" in cfg:
        daily_enabled = bool(cfg.get("daily_enabled", False))
        interval_enabled = bool(cfg.get("interval_enabled", False))
    else:
        daily_enabled = bool(cfg.get("enabled", DEFAULT_SCHEDULE["enabled"]))
        interval_enabled = False

    payload["daily_enabled"] = daily_enabled
    payload["interval_enabled"] = interval_enabled
    payload["enabled"] = bool(daily_enabled or interval_enabled)
    payload["time"] = validate_time_hhmm(str(cfg.get("time") or DEFAULT_SCHEDULE["time"]))
    payload["interval_hours"] = validate_interval_hours(
        cfg.get("interval_hours", DEFAULT_SCHEDULE["interval_hours"])
    )
    payload["catch_up"] = bool(cfg.get("catch_up", DEFAULT_SCHEDULE["catch_up"]))
    payload["chats"] = _sanitize_schedule_chats(cfg.get("chats"))
    for s_key in ("last_run_at", "last_status", "last_summary"):
        val = cfg.get(s_key, DEFAULT_SCHEDULE[s_key])
        payload[s_key] = str(val) if val is not None else ""
    payload["last_db_fingerprint"] = (
        str(cfg["last_db_fingerprint"] or "")
        if "last_db_fingerprint" in cfg
        else existing_fp
    )
    payload["last_context_hash"] = (
        str(cfg["last_context_hash"] or "")
        if "last_context_hash" in cfg
        else existing_ctx
    )
    if "run_history" in cfg:
        payload["run_history"] = _sanitize_run_history(cfg.get("run_history"))
    elif existing_history is not None:
        payload["run_history"] = existing_history
    else:
        payload["run_history"] = []
    for extra_k, extra_v in cfg.items():
        if extra_k not in payload:
            payload[extra_k] = extra_v

    tmp = cfg_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if cfg_path.exists():
        try:
            os.chmod(cfg_path, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
    os.replace(tmp, cfg_path)
    return cfg_path


def build_task_command() -> tuple[str, str]:
    if getattr(sys, "frozen", False):
        exe_path = str(Path(sys.executable).resolve())
        return exe_path, "--run-scheduled"
    py_path = Path(sys.executable).resolve()
    if os.name == "nt":
        pyw = py_path.with_name("pythonw.exe")
        if pyw.is_file():
            py_path = pyw
    app_py = str((Path(__file__).resolve().parent / "app.py").resolve())
    return str(py_path), f'"{app_py}" --run-scheduled'


def build_task_xml(
    time_hhmm: str = "22:00",
    command: str = "",
    arguments: str = "",
    *,
    catch_up: bool = True,
    working_dir: str = "",
    daily_enabled: bool = True,
    interval_enabled: bool = False,
    interval_hours: int = 2,
) -> str:
    if not daily_enabled and not interval_enabled:
        raise ValueError("请至少开启「每日固定时间」或「按频率间隔」中的一种定时模式。")
    norm_time = validate_time_hhmm(time_hhmm)
    norm_hours = validate_interval_hours(interval_hours)
    cmd_xml = _xml_escape(str(command))
    arg_xml = _xml_escape(str(arguments)) if arguments else ""
    wd_xml = _xml_escape(str(working_dir)) if working_dir else ""
    start_when_avail = "true" if catch_up else "false"
    arg_tag = f"\n      <Arguments>{arg_xml}</Arguments>" if arg_xml else ""
    wd_tag = f"\n      <WorkingDirectory>{wd_xml}</WorkingDirectory>" if wd_xml else ""

    trigger_blocks: list[str] = []
    if daily_enabled:
        trigger_blocks.append(
            "    <CalendarTrigger>\r\n"
            f"      <StartBoundary>2026-01-01T{norm_time}:00</StartBoundary>\r\n"
            "      <Enabled>true</Enabled>\r\n"
            "      <ScheduleByDay>\r\n"
            "        <DaysInterval>1</DaysInterval>\r\n"
            "      </ScheduleByDay>\r\n"
            "    </CalendarTrigger>"
        )
    if interval_enabled:
        trigger_blocks.append(
            "    <CalendarTrigger>\r\n"
            "      <Repetition>\r\n"
            f"        <Interval>PT{norm_hours}H</Interval>\r\n"
            "        <Duration>P1D</Duration>\r\n"
            "        <StopAtDurationEnd>false</StopAtDurationEnd>\r\n"
            "      </Repetition>\r\n"
            "      <StartBoundary>2026-01-01T00:00:00</StartBoundary>\r\n"
            "      <Enabled>true</Enabled>\r\n"
            "      <ScheduleByDay>\r\n"
            "        <DaysInterval>1</DaysInterval>\r\n"
            "      </ScheduleByDay>\r\n"
            "    </CalendarTrigger>"
        )
    triggers_xml = "\r\n".join(trigger_blocks)

    return (
        '<?xml version="1.0" encoding="UTF-16"?>\r\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\r\n'
        "  <RegistrationInfo>\r\n"
        "    <Description>WeChat Chat Export for LLM automated incremental export</Description>\r\n"
        "  </RegistrationInfo>\r\n"
        "  <Triggers>\r\n"
        f"{triggers_xml}\r\n"
        "  </Triggers>\r\n"
        "  <Principals>\r\n"
        '    <Principal id="Author">\r\n'
        "      <LogonType>InteractiveToken</LogonType>\r\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\r\n"
        "    </Principal>\r\n"
        "  </Principals>\r\n"
        "  <Settings>\r\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\r\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\r\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\r\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\r\n"
        f"    <StartWhenAvailable>{start_when_avail}</StartWhenAvailable>\r\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\r\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\r\n"
        "    <Enabled>true</Enabled>\r\n"
        "    <Hidden>false</Hidden>\r\n"
        "    <ExecutionTimeLimit>PT2H</ExecutionTimeLimit>\r\n"
        "    <Priority>7</Priority>\r\n"
        "  </Settings>\r\n"
        "  <Actions Context=\"Author\">\r\n"
        "    <Exec>\r\n"
        f"      <Command>{cmd_xml}</Command>{arg_tag}{wd_tag}\r\n"
        "    </Exec>\r\n"
        "  </Actions>\r\n"
        "</Task>\r\n"
    )


def register_windows_task(
    time_hhmm: str = "22:00",
    *,
    catch_up: bool = True,
    task_name: str = TASK_NAME,
    daily_enabled: bool = True,
    interval_enabled: bool = False,
    interval_hours: int = 2,
) -> tuple[bool, str]:
    norm_time = validate_time_hhmm(time_hhmm)
    norm_hours = validate_interval_hours(interval_hours)
    command, arguments = build_task_command()
    working_dir = str(Path(command).resolve().parent)
    if not getattr(sys, "frozen", False):
        working_dir = str(Path(__file__).resolve().parent)
    xml_text = build_task_xml(
        norm_time,
        command,
        arguments,
        catch_up=catch_up,
        working_dir=working_dir,
        daily_enabled=daily_enabled,
        interval_enabled=interval_enabled,
        interval_hours=norm_hours,
    )
    desc = describe_schedule_triggers({
        "daily_enabled": daily_enabled,
        "time": norm_time,
        "interval_enabled": interval_enabled,
        "interval_hours": norm_hours,
    })
    fd, tmp_xml = tempfile.mkstemp(prefix="wce_task_", suffix=".xml")
    os.close(fd)
    xml_path = Path(tmp_xml)
    try:
        xml_path.write_bytes(xml_text.encode("utf-16"))
        proc = subprocess.run(
            ["schtasks", "/Create", "/TN", task_name, "/XML", str(xml_path), "/F"],
            capture_output=True,
            text=True,
            encoding="gbk",
            errors="replace",
            timeout=20,
            **_subprocess_no_window(),
        )
        output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        if proc.returncode == 0:
            return True, output or f"已注册自动任务（{desc}）"
        return False, output or f"schtasks 返回错误码 {proc.returncode}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        xml_path.unlink(missing_ok=True)


def unregister_windows_task(task_name: str = TASK_NAME) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            ["schtasks", "/Delete", "/TN", task_name, "/F"],
            capture_output=True,
            text=True,
            encoding="gbk",
            errors="replace",
            timeout=20,
            **_subprocess_no_window(),
        )
        output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        if proc.returncode == 0:
            return True, output or "已关闭并移除自动任务"
        low = output.lower()
        if "cannot find" in low or "找不到" in output or "does not exist" in low:
            return True, "未找到已注册任务（已处于关闭状态）"
        return False, output or f"schtasks 返回错误码 {proc.returncode}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}: {exc}"


def query_windows_task(task_name: str = TASK_NAME) -> dict:
    try:
        proc = subprocess.run(
            ["schtasks", "/Query", "/TN", task_name, "/FO", "LIST"],
            capture_output=True,
            text=True,
            encoding="gbk",
            errors="replace",
            timeout=15,
            **_subprocess_no_window(),
        )
        raw = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return {"registered": proc.returncode == 0, "raw": raw}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"registered": False, "raw": f"{type(exc).__name__}: {exc}"}


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        return bool(psutil.pid_exists(pid))
    except Exception:
        return False


class ScheduleBusyError(RuntimeError):
    """Raised when another scheduled export instance is already active."""


@contextmanager
def _acquire_schedule_lock(lock_path: Path):
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    if lock_path.exists():
        try:
            old_pid = int(lock_path.read_text(encoding="utf-8").strip() or "0")
        except (OSError, ValueError):
            old_pid = 0
        if old_pid and old_pid != os.getpid() and _is_pid_alive(old_pid):
            raise ScheduleBusyError(f"已有定时导出任务正在运行（PID={old_pid}）。")
        try:
            os.chmod(lock_path, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        lock_path.unlink(missing_ok=True)

    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise ScheduleBusyError("已有定时导出任务正在运行。")
    try:
        os.write(fd, str(os.getpid()).encode("ascii"))
    finally:
        os.close(fd)

    try:
        yield
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def append_schedule_log(lines: list[str], log_path: Path | None = None) -> Path:
    lp = Path(log_path) if log_path is not None else schedule_log_path()
    lp.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    text = "".join(f"[{stamp}] {line}\n" for line in lines if str(line).strip())
    if text:
        with lp.open("a", encoding="utf-8", newline="\n") as f:
            f.write(text)
        try:
            if lp.stat().st_size > _MAX_LOG_BYTES:
                raw_bytes = lp.read_bytes()[-_TRIM_LOG_BYTES:]
                nl_idx = raw_bytes.find(b"\n")
                if nl_idx >= 0:
                    raw_bytes = raw_bytes[nl_idx + 1:]
                lp.write_bytes(raw_bytes)
        except OSError:
            pass
    return lp


def is_wechat_running() -> bool:
    try:
        for proc in psutil.process_iter(["name"]):
            name = (proc.info.get("name") or "").lower()
            if name in WECHAT_PROCESS_NAMES:
                return True
    except Exception:
        pass
    return False


def _format_run_detail(chats: list[dict] | None) -> str:
    if not chats:
        return ""
    updated: list[str] = []
    failed: list[str] = []
    missing_media: list[str] = []
    for item in chats:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("username") or "").strip() or "未命名"
        st = str(item.get("status") or "").strip()
        if st == "exported":
            added = int(item.get("added_message_count") or 0)
            updated.append(f"{name}(+{added})")
        elif st == "failed":
            raw_err = str(item.get("error") or "").strip().splitlines()
            err_line = (raw_err[0].strip()[:40] if raw_err else "失败") or "失败"
            failed.append(f"{name}({err_line})")
        mm_cnt = int(item.get("missing_media_count") or 0)
        if mm_cnt > 0:
            mm_dates = item.get("missing_media_dates") or []
            date_hint = f":{mm_dates[0]}{'等' if len(mm_dates) > 1 else ''}" if mm_dates else ""
            missing_media.append(f"{name}({mm_cnt}项{date_hint})")

    parts: list[str] = []
    if updated:
        head = "、".join(updated[:8])
        if len(updated) > 8:
            head += f" 等{len(updated)}个"
        parts.append(f"更新：{head}")
    if missing_media:
        head = "、".join(missing_media[:5])
        if len(missing_media) > 5:
            head += f" 等{len(missing_media)}个"
        parts.append(f"待补附件：{head}")
    if failed:
        head = "、".join(failed[:5])
        if len(failed) > 5:
            head += f" 等{len(failed)}个"
        parts.append(f"失败：{head}")
    return "；".join(parts)


def compute_wechat_message_db_fingerprint(db_dir: str | None = None) -> str:
    """Compute a lightweight mtime+size fingerprint of WeChat message DB/WAL files."""
    try:
        if db_dir:
            root = Path(exporter_core.resolve_db_dir(db_dir))
        else:
            from wechatauto import auto_detect_db_dir
            detected = auto_detect_db_dir()
            if not detected:
                return ""
            root = Path(detected)
        if not root.is_dir():
            return ""
        entries: list[list] = []
        with os.scandir(root) as acct_it:
            for acct_entry in acct_it:
                if not acct_entry.is_dir():
                    continue
                msg_dir = Path(acct_entry.path) / "db_storage" / "message"
                if not msg_dir.is_dir():
                    continue
                with os.scandir(msg_dir) as db_it:
                    for item in db_it:
                        if not item.is_file():
                            continue
                        low = item.name.lower()
                        if not (low.endswith(".db") or low.endswith(".db-wal")):
                            continue
                        try:
                            st_info = item.stat()
                        except OSError:
                            continue
                        entries.append([
                            f"{acct_entry.name}/{item.name}",
                            int(st_info.st_size),
                            int(st_info.st_mtime_ns),
                        ])
        if not entries:
            return ""
        entries.sort(key=lambda x: x[0])
        raw = json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()
    except Exception:
        return ""


def _build_schedule_context_hash(targets: list[dict], settings: dict, out_dir: str) -> str:
    payload = {
        "targets": [
            [
                str(t.get("username") or "").strip(),
                str(t.get("name") or "").strip(),
            ]
            for t in (targets or [])
        ],
        "out_dir": str(out_dir or "").strip(),
        "db_dir": str(settings.get("db_dir") or "").strip(),
        "images": bool(settings.get("images", True)),
        "files": bool(settings.get("files", True)),
        "voices": bool(settings.get("voices", True)),
        "videos": bool(settings.get("videos", True)),
        "transcribe": bool(settings.get("transcribe", True)),
        "asr_model": str(settings.get("asr_model") or "").strip(),
        "asr_hotwords": str(settings.get("asr_hotwords") or "").strip(),
        "llm_compact": bool(settings.get("llm_compact", True)),
        "split_chars": int(settings.get("split_chars", 50000)),
        "parser_schema_version": export_range.PARSER_SCHEMA_VERSION,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _all_targets_have_watermarks(out_dir: str, targets: list[dict]) -> bool:
    if not targets:
        return False
    state_path = Path(out_dir) / ".export_state.json"
    if not state_path.is_file():
        return False
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return False
    chats = data.get("chats") if isinstance(data, dict) else None
    if not isinstance(chats, dict):
        return False
    for t in targets:
        uname = str(t.get("username") or "").strip() if isinstance(t, dict) else ""
        if not uname or not isinstance(chats.get(uname), dict):
            return False
    return True


def _save_run_status(
    cfg_path: Path,
    cfg: dict,
    status: str,
    summary: str,
    *,
    detail: str = "",
    source: str = "scheduled",
    foldable_idle: bool = False,
    db_fingerprint: str | None = None,
    context_hash: str | None = None,
) -> dict:
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    base = load_schedule(cfg_path) if cfg_path.is_file() else dict(cfg)
    src = source if source in ("scheduled", "test") else "scheduled"
    history = _sanitize_run_history(base.get("run_history"))

    folded = False
    if (
        foldable_idle
        and src == "scheduled"
        and history
        and history[-1].get("source") == "scheduled"
        and bool(history[-1].get("foldable_idle"))
    ):
        prev = history[-1]
        first_at = str(prev.get("first_run_at") or prev.get("run_at") or now_str)
        count = int(prev.get("check_count") or 1) + 1
        folded_summary = f"无新增消息（连续检查 {count} 次，{first_at[5:16]} ～ {now_str[5:16]}）"
        entry = {
            "run_at": now_str,
            "first_run_at": first_at,
            "check_count": count,
            "status": str(status or ""),
            "summary": folded_summary,
            "detail": "",
            "source": src,
            "foldable_idle": True,
        }
        history[-1] = entry
        folded = True
    else:
        entry = {
            "run_at": now_str,
            "status": str(status or ""),
            "summary": str(summary or ""),
            "detail": str(detail or "").strip(),
            "source": src,
        }
        if foldable_idle and src == "scheduled":
            entry["first_run_at"] = now_str
            entry["check_count"] = 1
            entry["foldable_idle"] = True
        history.append(entry)

    base["last_run_at"] = now_str
    base["last_status"] = entry["status"]
    base["last_summary"] = entry["summary"] if folded else str(summary or "")
    if db_fingerprint is not None:
        base["last_db_fingerprint"] = str(db_fingerprint)
    if context_hash is not None:
        base["last_context_hash"] = str(context_hash)
    base["run_history"] = _sanitize_run_history(history, limit=MAX_RUN_HISTORY)
    save_schedule(base, path=cfg_path)
    return entry


def _infer_log_status(summary: str) -> str:
    s = str(summary or "").strip()
    if s.startswith("微信未运行"):
        return "skipped_wechat_not_running"
    if s.startswith("微信消息库无变化"):
        return "skipped_no_change"
    if s.startswith("未配置任何定时导出"):
        return "empty"
    if s.startswith("定时导出异常："):
        return "error"
    if s.startswith("已有定时导出任务正在运行"):
        return "locked"
    if s.startswith("完成："):
        m = re.search(r"失败\s*(\d+)\s*个", s)
        if m and int(m.group(1)) > 0:
            if "新增更新 0 个" in s and "无新增 0 个" in s:
                return "error"
            return "partial"
        return "ok"
    return "ok"


def _parse_legacy_schedule_log(log_path: Path, max_runs: int = MAX_RUN_HISTORY) -> list[dict]:
    if not log_path.is_file():
        return []
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    groups: list[tuple[str, list[str]]] = []
    for raw in lines:
        m = _LOG_LINE_RE.match(raw.strip())
        if not m:
            continue
        ts, msg = m.group(1), m.group(2).strip()
        if not msg:
            continue
        if groups and groups[-1][0] == ts:
            groups[-1][1].append(msg)
        else:
            groups.append((ts, [msg]))

    runs: list[dict] = []
    for ts, msgs in groups:
        term_idx = None
        for idx in range(len(msgs) - 1, -1, -1):
            if any(msgs[idx].startswith(pfx) for pfx in _TERMINAL_LOG_PREFIXES):
                term_idx = idx
                break
        if term_idx is None:
            term_idx = len(msgs) - 1
        summary = msgs[term_idx]
        detail = ""
        if term_idx > 0 and msgs[term_idx - 1].startswith(("更新：", "失败：")):
            detail = msgs[term_idx - 1]
        runs.append({
            "run_at": ts,
            "status": _infer_log_status(summary),
            "summary": summary,
            "detail": detail,
            "source": "scheduled",
        })
    if max_runs > 0:
        return runs[-max_runs:]
    return runs


def read_recent_schedule_runs(
    schedule_path: Path | None = None,
    log_path: Path | None = None,
    max_runs: int = 10,
) -> list[dict]:
    cfg_path = Path(schedule_path) if schedule_path is not None else schedule_config_path()
    lp = Path(log_path) if log_path is not None else schedule_log_path()
    cfg = load_schedule(cfg_path)
    history = _sanitize_run_history(cfg.get("run_history"), limit=MAX_RUN_HISTORY)

    if len(history) < max_runs:
        legacy = _parse_legacy_schedule_log(lp, max_runs=max_runs * 2)
        if history:
            earliest_at = history[0].get("run_at") or ""
            older = [
                item for item in legacy
                if earliest_at and (item.get("run_at") or "") < earliest_at
            ]
            history = older + history
        elif legacy:
            history = legacy

    if not history and cfg.get("last_run_at") and cfg.get("last_summary"):
        history = [{
            "run_at": str(cfg.get("last_run_at") or "").strip(),
            "status": str(cfg.get("last_status") or "").strip(),
            "summary": str(cfg.get("last_summary") or "").strip(),
            "detail": "",
            "source": "scheduled",
        }]

    if max_runs > 0:
        return history[-max_runs:]
    return history


def format_schedule_run_lines(entry: dict) -> list[str]:
    tag = "定时试跑" if entry.get("source") == "test" else "定时导出"
    run_at = str(entry.get("run_at") or "").strip()
    status = str(entry.get("status") or "").strip()
    summary = str(entry.get("summary") or "").strip()
    detail = str(entry.get("detail") or "").strip()

    if status == "ok":
        icon = "✓ "
    elif status in ("error", "partial"):
        icon = "⚠ "
    elif status in ("skipped_wechat_not_running", "skipped_no_change", "empty", "locked"):
        icon = "· "
    else:
        icon = ""

    head = f"[{tag}] {run_at} | {icon}{summary}" if run_at else f"[{tag}] {icon}{summary}"
    out = [head]
    if detail:
        out.append(f"    └ {detail}")
    return out


def _aggregate_voice_stats(chats: list[dict] | None) -> tuple[int, int]:
    ok_n = 0
    fail_n = 0
    for item in chats or []:
        if not isinstance(item, dict):
            continue
        ms = item.get("media_stats") or {}
        if isinstance(ms, dict):
            ok_n += int(ms.get("voice_transcripts") or 0)
            fail_n += int(ms.get("voice_transcripts_failed") or 0)
    return ok_n, fail_n


def _record_schedule_event(
    history_dir: Path | None,
    *,
    status: str,
    summary: str,
    source: str,
    detail: str = "",
    metrics: dict | None = None,
    output_dir: str = "",
    error: str = "",
    level: str | None = None,
):
    try:
        append_event(
            category="scheduled_export",
            action="test_run" if source == "test" else "auto_run",
            source=source,
            status=status,
            level=level,
            summary=summary,
            detail=detail,
            metrics=metrics,
            output_dir=output_dir,
            error=error,
            history_dir=history_dir,
        )
    except Exception:
        pass


def run_scheduled_export(
    *,
    schedule_path: Path | None = None,
    settings_path: Path | None = None,
    log_path: Path | None = None,
    lock_path: Path | None = None,
    event_log_dir: Path | None = None,
    progress=None,
    cancel_event=None,
    source: str = "scheduled",
) -> dict:
    """Execute scheduled incremental export for all configured chats headlessly."""
    cfg_path = Path(schedule_path) if schedule_path is not None else schedule_config_path()
    lp = Path(log_path) if log_path is not None else schedule_log_path()
    lkp = Path(lock_path) if lock_path is not None else schedule_lock_path()
    if event_log_dir is not None:
        hist_dir = Path(event_log_dir)
    elif schedule_path is not None or log_path is not None:
        hist_dir = cfg_path.parent / "history"
    else:
        hist_dir = None

    started = time.monotonic()
    log_lines: list[str] = []

    def _emit(msg: str):
        log_lines.append(msg)
        if progress:
            try:
                progress(msg)
            except Exception:
                pass

    cfg = load_schedule(cfg_path)
    targets = list(cfg.get("chats") or [])

    try:
        with _acquire_schedule_lock(lkp):
            if not targets:
                summary = "未配置任何定时导出好友或群聊，已跳过。"
                _emit(summary)
                entry = _save_run_status(cfg_path, cfg, "empty", summary, source=source)
                append_schedule_log(log_lines, lp)
                _record_schedule_event(
                    hist_dir,
                    status="empty",
                    summary=summary,
                    source=source,
                    metrics={"target_chats": 0, "duration_sec": time.monotonic() - started},
                )
                return {
                    "status": "empty",
                    "summary": summary,
                    "run_at": entry["run_at"],
                    "exported": 0,
                    "failed": 0,
                }

            if not is_wechat_running():
                summary = "微信未运行，已跳过本次定时增量导出。"
                _emit(summary)
                entry = _save_run_status(
                    cfg_path,
                    cfg,
                    "skipped_wechat_not_running",
                    summary,
                    source=source,
                )
                append_schedule_log(log_lines, lp)
                _record_schedule_event(
                    hist_dir,
                    status="skipped_wechat_not_running",
                    summary=summary,
                    source=source,
                    metrics={"target_chats": len(targets), "duration_sec": time.monotonic() - started},
                )
                return {
                    "status": "skipped_wechat_not_running",
                    "summary": summary,
                    "run_at": entry["run_at"],
                    "exported": 0,
                    "failed": 0,
                }

            settings = load_settings(settings_path)
            out_dir = str(settings.get("out_dir") or "").strip() or str(_default_exports_dir())
            db_dir = str(settings.get("db_dir") or "").strip() or None
            gpu_engine_dir = str(settings.get("gpu_engine_dir") or "").strip() or None
            raw_asr = str(settings.get("asr_model") or "").strip()
            asr_model = raw_asr or default_asr_model(gpu_engine_dir)

            db_fp = compute_wechat_message_db_fingerprint(db_dir)
            ctx_hash = _build_schedule_context_hash(targets, settings, out_dir)
            if (
                source == "scheduled"
                and db_fp
                and db_fp == cfg.get("last_db_fingerprint")
                and ctx_hash == cfg.get("last_context_hash")
                and cfg.get("last_status") in ("ok", "skipped_no_change")
                and _all_targets_have_watermarks(out_dir, targets)
            ):
                summary = "微信消息库无变化，已快速跳过本次检查（未扫描内存/未解密数据库）。"
                _emit(summary)
                entry = _save_run_status(
                    cfg_path,
                    cfg,
                    "skipped_no_change",
                    summary,
                    source=source,
                    foldable_idle=True,
                    db_fingerprint=db_fp,
                    context_hash=ctx_hash,
                )
                append_schedule_log(log_lines, lp)
                _record_schedule_event(
                    hist_dir,
                    status="skipped_no_change",
                    summary=summary,
                    source=source,
                    metrics={
                        "target_chats": len(targets),
                        "exported_chats": 0,
                        "added_messages": 0,
                        "duration_sec": time.monotonic() - started,
                    },
                    output_dir=out_dir,
                )
                return {
                    "status": "skipped_no_change",
                    "summary": summary,
                    "run_at": entry["run_at"],
                    "exported": 0,
                    "failed": 0,
                }

            _emit(f"开始定时增量导出：共 {len(targets)} 个目标会话。")
            try:
                res = exporter_core.export_selected_chats(
                    targets,
                    out_root=out_dir,
                    progress=_emit,
                    export_images=bool(settings.get("images", True)),
                    export_files=bool(settings.get("files", True)),
                    export_voices=bool(settings.get("voices", True)),
                    export_videos=bool(settings.get("videos", True)),
                    transcribe_voices=bool(settings.get("transcribe", True)),
                    db_dir=db_dir,
                    incremental=True,
                    asr_model=asr_model,
                    asr_hotwords=str(settings.get("asr_hotwords") or "").strip(),
                    retranscribe=False,
                    llm_compact=bool(settings.get("llm_compact", True)),
                    split_chars=int(settings.get("split_chars", 50000)),
                    cancel_event=cancel_event,
                    overwrite_existing=True,
                    gpu_engine_dir=gpu_engine_dir,
                    allow_repair_only_asr=False,
                    fallback_on_asr_startup_error=True,
                )
            except Exception as exc:
                summary = f"定时导出异常：{type(exc).__name__}: {exc}"
                _emit(summary)
                entry = _save_run_status(
                    cfg_path,
                    cfg,
                    "error",
                    summary,
                    source=source,
                    db_fingerprint="",
                    context_hash=ctx_hash,
                )
                append_schedule_log(log_lines, lp)
                _record_schedule_event(
                    hist_dir,
                    status="error",
                    summary=summary,
                    source=source,
                    metrics={
                        "target_chats": len(targets),
                        "failed_chats": len(targets),
                        "duration_sec": time.monotonic() - started,
                    },
                    output_dir=out_dir,
                    error=f"{type(exc).__name__}: {exc}",
                )
                return {
                    "status": "error",
                    "summary": summary,
                    "run_at": entry["run_at"],
                    "exported": 0,
                    "failed": len(targets),
                }
            finally:
                try:
                    close_all_active_gpu_recognizers()
                except Exception:
                    pass

            exported = int(res.get("exported", 0))
            up_to_date = int(res.get("skipped_up_to_date", 0))
            skipped_empty = int(res.get("skipped_empty", 0))
            failed = int(res.get("failed", 0))
            added_total = int(res.get("total_added_messages", 0))
            status = "partial" if failed > 0 and (exported + up_to_date) > 0 else ("error" if failed > 0 else "ok")
            detail = _format_run_detail(res.get("chats"))
            if detail:
                _emit(detail)
            total_missing_media = int(res.get("total_missing_media") or 0)
            if total_missing_media > 0:
                chats_mm = int(res.get("chats_with_missing_media") or 0)
                _emit(
                    f"待补下载附件提醒：{chats_mm} 个会话共有 {total_missing_media} 项附件未缓存到电脑，"
                    "详情见各会话目录下的「待下载附件清单.txt」。"
                )
            summary = (
                f"完成：新增更新 {exported} 个会话（共 +{added_total} 条消息），"
                f"无新增 {up_to_date} 个，跳过空/未找到 {skipped_empty} 个，失败 {failed} 个。"
            )
            _emit(summary)
            is_idle = (
                source == "scheduled"
                and failed == 0
                and exported == 0
                and added_total == 0
            )
            next_fp = db_fp if failed == 0 else ""
            entry = _save_run_status(
                cfg_path,
                cfg,
                status,
                summary,
                detail=detail,
                source=source,
                foldable_idle=is_idle,
                db_fingerprint=next_fp,
                context_hash=ctx_hash,
            )
            append_schedule_log(log_lines, lp)
            voice_ok, voice_failed = _aggregate_voice_stats(res.get("chats"))
            _record_schedule_event(
                hist_dir,
                status=status,
                summary=summary,
                source=source,
                detail=detail,
                metrics={
                    "target_chats": len(targets),
                    "exported_chats": exported,
                    "up_to_date_chats": up_to_date,
                    "skipped_empty_chats": skipped_empty,
                    "failed_chats": failed,
                    "added_messages": added_total,
                    "voice_transcripts": voice_ok,
                    "voice_transcripts_failed": voice_failed,
                    "duration_sec": time.monotonic() - started,
                },
                output_dir=str(res.get("output_dir") or out_dir),
                error=detail if status in ("error", "partial") else "",
            )
            if res.get("sensitive_cache_cleanup") is False:
                try:
                    append_event(
                        category="cache_cleanup",
                        action="scheduled_post_cleanup",
                        source=source,
                        status="warning",
                        summary="定时导出后敏感临时缓存自动清理失败",
                        error=str(res.get("sensitive_cache_cleanup_error") or ""),
                        history_dir=hist_dir,
                    )
                except Exception:
                    pass
            return {
                **res,
                "status": status,
                "summary": summary,
                "detail": detail,
                "run_at": entry["run_at"],
            }
    except ScheduleBusyError as exc:
        summary = str(exc)
        _emit(summary)
        append_schedule_log(log_lines, lp)
        _record_schedule_event(
            hist_dir,
            status="locked",
            summary=summary,
            source=source,
            metrics={"target_chats": len(targets), "duration_sec": time.monotonic() - started},
        )
        return {"status": "locked", "summary": summary, "exported": 0, "failed": 0}
