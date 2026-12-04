# -*- coding: utf-8 -*-
"""Windows Task Scheduler integration and headless daily incremental export runner."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape as _xml_escape

import psutil

from app_config import load_settings, persistent_app_data_dir
from asr_engine import close_all_active_gpu_recognizers, default_asr_model
import exporter_core

TASK_NAME = "WeChatChatExportDaily"
WECHAT_PROCESS_NAMES = {"weixin.exe", "wechat.exe"}
_TIME_RE = re.compile(r"^\s*(\d{1,2})\s*[:：]\s*(\d{1,2})\s*$")
_MAX_LOG_BYTES = 1024 * 1024
_TRIM_LOG_BYTES = 512 * 1024
MAX_RUN_HISTORY = 30
_LOG_LINE_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s*(.+)$")
_TERMINAL_LOG_PREFIXES = (
    "完成：",
    "微信未运行",
    "未配置任何定时导出",
    "定时导出异常：",
    "已有定时导出任务正在运行",
)

DEFAULT_SCHEDULE = {
    "enabled": False,
    "time": "22:00",
    "catch_up": True,
    "chats": [],
    "last_run_at": "",
    "last_status": "",
    "last_summary": "",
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
        cleaned.append({
            "run_at": run_at,
            "status": status,
            "summary": summary,
            "detail": detail,
            "source": source,
        })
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

    if "enabled" in raw:
        merged["enabled"] = bool(raw.get("enabled"))
    if "time" in raw:
        try:
            merged["time"] = validate_time_hhmm(str(raw.get("time") or ""))
        except ValueError:
            pass
    if "catch_up" in raw:
        merged["catch_up"] = bool(raw.get("catch_up"))
    if "chats" in raw:
        merged["chats"] = _sanitize_schedule_chats(raw.get("chats"))
    if "run_history" in raw:
        merged["run_history"] = _sanitize_run_history(raw.get("run_history"))
    for s_key in ("last_run_at", "last_status", "last_summary"):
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
    if cfg_path.is_file():
        try:
            existing = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(existing, dict):
                if "run_history" in existing:
                    existing_history = _sanitize_run_history(existing.get("run_history"))
                for extra_k, extra_v in existing.items():
                    if extra_k not in DEFAULT_SCHEDULE:
                        payload[extra_k] = extra_v
        except (OSError, ValueError, json.JSONDecodeError):
            pass

    payload["enabled"] = bool(cfg.get("enabled", DEFAULT_SCHEDULE["enabled"]))
    payload["time"] = validate_time_hhmm(str(cfg.get("time") or DEFAULT_SCHEDULE["time"]))
    payload["catch_up"] = bool(cfg.get("catch_up", DEFAULT_SCHEDULE["catch_up"]))
    payload["chats"] = _sanitize_schedule_chats(cfg.get("chats"))
    for s_key in ("last_run_at", "last_status", "last_summary"):
        val = cfg.get(s_key, DEFAULT_SCHEDULE[s_key])
        payload[s_key] = str(val) if val is not None else ""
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
    time_hhmm: str,
    command: str,
    arguments: str,
    *,
    catch_up: bool = True,
    working_dir: str = "",
) -> str:
    norm_time = validate_time_hhmm(time_hhmm)
    cmd_xml = _xml_escape(str(command))
    arg_xml = _xml_escape(str(arguments)) if arguments else ""
    wd_xml = _xml_escape(str(working_dir)) if working_dir else ""
    start_when_avail = "true" if catch_up else "false"
    arg_tag = f"\n      <Arguments>{arg_xml}</Arguments>" if arg_xml else ""
    wd_tag = f"\n      <WorkingDirectory>{wd_xml}</WorkingDirectory>" if wd_xml else ""

    return (
        '<?xml version="1.0" encoding="UTF-16"?>\r\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\r\n'
        "  <RegistrationInfo>\r\n"
        "    <Description>WeChat Chat Export for LLM daily incremental export</Description>\r\n"
        "  </RegistrationInfo>\r\n"
        "  <Triggers>\r\n"
        "    <CalendarTrigger>\r\n"
        f"      <StartBoundary>2026-01-01T{norm_time}:00</StartBoundary>\r\n"
        "      <Enabled>true</Enabled>\r\n"
        "      <ScheduleByDay>\r\n"
        "        <DaysInterval>1</DaysInterval>\r\n"
        "      </ScheduleByDay>\r\n"
        "    </CalendarTrigger>\r\n"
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
    time_hhmm: str,
    *,
    catch_up: bool = True,
    task_name: str = TASK_NAME,
) -> tuple[bool, str]:
    norm_time = validate_time_hhmm(time_hhmm)
    command, arguments = build_task_command()
    working_dir = str(Path(command).resolve().parent) if not getattr(sys, "frozen", False) else str(Path(command).resolve().parent)
    if not getattr(sys, "frozen", False):
        working_dir = str(Path(__file__).resolve().parent)
    xml_text = build_task_xml(
        norm_time,
        command,
        arguments,
        catch_up=catch_up,
        working_dir=working_dir,
    )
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
            return True, output or f"已注册每日 {norm_time} 自动任务"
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

    parts: list[str] = []
    if updated:
        head = "、".join(updated[:8])
        if len(updated) > 8:
            head += f" 等{len(updated)}个"
        parts.append(f"更新：{head}")
    if failed:
        head = "、".join(failed[:5])
        if len(failed) > 5:
            head += f" 等{len(failed)}个"
        parts.append(f"失败：{head}")
    return "；".join(parts)


def _save_run_status(
    cfg_path: Path,
    cfg: dict,
    status: str,
    summary: str,
    *,
    detail: str = "",
    source: str = "scheduled",
) -> dict:
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    base = load_schedule(cfg_path) if cfg_path.is_file() else dict(cfg)
    src = source if source in ("scheduled", "test") else "scheduled"
    entry = {
        "run_at": now_str,
        "status": str(status or ""),
        "summary": str(summary or ""),
        "detail": str(detail or "").strip(),
        "source": src,
    }
    history = _sanitize_run_history(base.get("run_history"))
    history.append(entry)
    base["last_run_at"] = now_str
    base["last_status"] = entry["status"]
    base["last_summary"] = entry["summary"]
    base["run_history"] = _sanitize_run_history(history, limit=MAX_RUN_HISTORY)
    save_schedule(base, path=cfg_path)
    return entry


def _infer_log_status(summary: str) -> str:
    s = str(summary or "").strip()
    if s.startswith("微信未运行"):
        return "skipped_wechat_not_running"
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
    elif status in ("skipped_wechat_not_running", "empty", "locked"):
        icon = "· "
    else:
        icon = ""

    head = f"[{tag}] {run_at} | {icon}{summary}" if run_at else f"[{tag}] {icon}{summary}"
    out = [head]
    if detail:
        out.append(f"    └ {detail}")
    return out


def run_scheduled_export(
    *,
    schedule_path: Path | None = None,
    settings_path: Path | None = None,
    log_path: Path | None = None,
    lock_path: Path | None = None,
    progress=None,
    cancel_event=None,
    source: str = "scheduled",
) -> dict:
    """Execute scheduled incremental export for all configured chats headlessly."""
    cfg_path = Path(schedule_path) if schedule_path is not None else schedule_config_path()
    lp = Path(log_path) if log_path is not None else schedule_log_path()
    lkp = Path(lock_path) if lock_path is not None else schedule_lock_path()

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

            _emit(f"开始每日定时增量导出：共 {len(targets)} 个目标会话。")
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
                )
            except Exception as exc:
                summary = f"定时导出异常：{type(exc).__name__}: {exc}"
                _emit(summary)
                entry = _save_run_status(cfg_path, cfg, "error", summary, source=source)
                append_schedule_log(log_lines, lp)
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
            summary = (
                f"完成：新增更新 {exported} 个会话（共 +{added_total} 条消息），"
                f"无新增 {up_to_date} 个，跳过空/未找到 {skipped_empty} 个，失败 {failed} 个。"
            )
            _emit(summary)
            entry = _save_run_status(
                cfg_path,
                cfg,
                status,
                summary,
                detail=detail,
                source=source,
            )
            append_schedule_log(log_lines, lp)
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
        return {"status": "locked", "summary": summary, "exported": 0, "failed": 0}
