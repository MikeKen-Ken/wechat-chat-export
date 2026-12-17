# -*- coding: utf-8 -*-
from __future__ import annotations

import concurrent.futures
import hashlib
import html
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.request
import wave
import zipfile
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
import xml.etree.ElementTree as ET

import zstandard as zstd
from wechatauto import MediaDownloader, WeChatDB
from PIL import Image, ImageStat

import asr_engine
import attachment_triage
from export_range import (
    ExportPlan,
    PARSER_SCHEMA_VERSION,
    UPGRADEABLE_IMAGE_THUMB_VARIANTS,
    build_smart_diff_plan,
    classify_incremental_candidates,
    detect_recent_zero_message_gaps,
    extract_watermark_from_row,
    load_exported_message_inventory,
    load_watermark,
    merge_monotonic_watermark,
    parse_date_range,
    plan_export_scope,
    row_cursor,
    save_watermark,
    summarize_missing_media,
    write_or_cleanup_missing_media_report,
)
from llm_formatter import (
    _msg_dedup_key,
    _msg_sort_key,
    markdown_href as _markdown_href,
    md_message_content as _md_message_content,
    media_label as _media_label,
    merge_chat_exports,
    split_text_by_date_chunks,
    write_llm_compact_txt,
    write_markdown as _llm_write_markdown,
    write_txt as _llm_write_txt,
)

APP_VERSION = "1.9.1"
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"

RUST_SILK_URL = (
    "https://github.com/Wangnov/rust-silk/releases/download/v0.1.3/"
    "rust-silk-x86_64-pc-windows-msvc.zip"
)
RUST_SILK_ZIP_SHA256 = (
    "44a01bc0f3ec3ec6f6044b656869b0dd7c298329d12f07c7f7a846be72a89504"
)

TYPE_LABEL = {
    1: "文本",
    3: "图片",
    34: "语音",
    42: "名片",
    43: "视频",
    47: "动画表情",
    48: "位置",
    49: "文件/链接/卡片",
    50: "音视频通话",
    62: "视频",
    66: "企业微信名片",
    10000: "系统消息",
    10002: "系统消息",
    11000: "动画表情",
}
SYSTEM_TYPE_CODES = frozenset({10000, 10002})


# 微信数据目录下常见的一层容器目录名；账号目录就在它们里面。
WECHAT_DATA_SUBDIRS = ("xwechat_files", "WeChat Files", "xwechat_files_data")

SENSITIVE_TEMP_ROOT_NAME = "wechat-chat-export-sensitive"
LEGACY_WECHATAUTO_CACHE_NAME = "wechatauto_db"
SENSITIVE_OWNER_MARKER = ".owner.json"
UNMARKED_STALE_SECONDS = 24 * 60 * 60
UPSTREAM_KEYS_ENV = "WECHATAUTO_KEYS_DIR"
_SENSITIVE_SANDBOX_LOCK = threading.RLock()


class EmptyConversationError(ValueError):
    """A resolved conversation exists, but no local message rows were found."""


class ExportCancelledError(RuntimeError):
    """Raised when the user cancels an active export job."""


def _ensure_writable(path: Path):
    """Clear Windows ReadOnly attribute if set so subsequent re-exports can overwrite safely."""
    try:
        if path.exists():
            mode = path.stat().st_mode
            if not (mode & stat.S_IWRITE):
                os.chmod(path, mode | stat.S_IWRITE)
    except OSError:
        pass


def _safe_copy_media_file(src: Path, dst: Path) -> bool:
    """Copy src to dst without propagating ReadOnly attributes; reuse when size matches.

    Returns True if an existing identical-size destination file was reused.
    """
    src_size = src.stat().st_size
    if dst.exists():
        try:
            if dst.stat().st_size == src_size:
                _ensure_writable(dst)
                return True
        except OSError:
            pass
        _ensure_writable(dst)

    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    _ensure_writable(dst)
    try:
        st = src.stat()
        os.utime(dst, (st.st_atime, st.st_mtime))
    except OSError:
        pass
    return False


def sensitive_cache_locations() -> dict[str, str]:
    # 返回本项目可能涉及的敏感临时缓存目录。
    temp_root = Path(tempfile.gettempdir())
    return {
        "current": str(temp_root / SENSITIVE_TEMP_ROOT_NAME),
        "legacy": str(temp_root / LEGACY_WECHATAUTO_CACHE_NAME),
    }


def _create_sensitive_workdir() -> Path:
    # 只负责创建本次独立工作目录；失效残留由 export_chat() 在导出前统一清理。
    root = Path(sensitive_cache_locations()["current"])
    root.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="run-", dir=root))

    # 记录创建该目录的进程，供下次启动判断“是否仍有实例正在使用”。
    marker = workdir / SENSITIVE_OWNER_MARKER
    try:
        marker.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "created_at": datetime.now().isoformat(timespec="seconds"),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except OSError:
        # 标记失败不应阻止导出；这种目录以后按“无标记目录”保守处理。
        pass

    return workdir



def _suspend_upstream_file_logger():
    """Temporarily stop wechatauto from writing ./wechatauto_logs."""
    state = {
        "param": None,
        "enabled": None,
        "handler": None,
        "handler_attached": False,
    }
    try:
        import logging
        from wechatauto.param import WxParam

        state["param"] = WxParam
        state["enabled"] = getattr(WxParam, "ENABLE_FILE_LOGGER", None)
        if hasattr(WxParam, "ENABLE_FILE_LOGGER"):
            WxParam.ENABLE_FILE_LOGGER = False

        try:
            from wechatauto.logger import wxlog
            handler = getattr(wxlog, "file_handler", None)
            root = logging.getLogger()
            if handler is not None and handler in root.handlers:
                root.removeHandler(handler)
                state["handler"] = handler
                state["handler_attached"] = True
        except Exception:
            pass
    except Exception:
        pass
    return state


def _restore_upstream_file_logger(state):
    if not state:
        return
    try:
        param = state.get("param")
        if param is not None and state.get("enabled") is not None:
            param.ENABLE_FILE_LOGGER = state["enabled"]
    except Exception:
        pass
    if state.get("handler") is not None and state.get("handler_attached"):
        try:
            import logging
            root = logging.getLogger()
            if state["handler"] not in root.handlers:
                root.addHandler(state["handler"])
        except Exception:
            pass



def _find_weixin_pids_compat(_db):
    '''Locale-safe PID lookup for wechatauto-replica 1.2.4.4.

    Upstream 1.2.4.4 lets subprocess choose the text encoding for tasklist.
    Under UTF-8 mode on Chinese Windows that can fail in the reader thread
    and leave stdout as None. Later upstream versions fixed this by decoding
    tasklist explicitly as GBK. Keep the same narrow workaround scoped to
    the export sandbox.
    '''
    try:
        result = subprocess.run(
            [
                "tasklist",
                "/FI",
                "IMAGENAME eq Weixin.exe",
                "/FO",
                "CSV",
                "/NH",
            ],
            capture_output=True,
            text=True,
            encoding="gbk",
            errors="replace",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return []

    pids = []
    for line in (result.stdout or "").strip().splitlines():
        parts = line.strip('"').split('","')
        if len(parts) >= 2 and parts[1].isdigit():
            pids.append(int(parts[1]))
    return pids


@contextmanager
def _upstream_sensitive_sandbox(workdir: Path):
    # Keep wechatauto 1.2.4.4 key caches inside the current run-* directory.
    workdir = Path(workdir)
    stable_keys = workdir / "upstream-stable-keys"
    upstream_temp = workdir / "upstream-temp"
    stable_keys.mkdir(parents=True, exist_ok=True)
    upstream_temp.mkdir(parents=True, exist_ok=True)

    # tempfile.tempdir is process-global. Serialize the whole export sandbox,
    # then restore both settings in finally.
    with _SENSITIVE_SANDBOX_LOCK:
        had_env = UPSTREAM_KEYS_ENV in os.environ
        old_env = os.environ.get(UPSTREAM_KEYS_ENV)
        old_tempdir = tempfile.tempdir
        upstream_logger_state = _suspend_upstream_file_logger()

        # Scoped compatibility fix for wechatauto-replica 1.2.4.4:
        # its tasklist subprocess can decode with UTF-8 on Chinese Windows.
        old_pid_finder = getattr(WeChatDB, "_find_weixin_pids", None)
        pid_finder_patched = False
        if callable(old_pid_finder):
            try:
                WeChatDB._find_weixin_pids = _find_weixin_pids_compat
                pid_finder_patched = True
            except Exception:
                pass

        os.environ[UPSTREAM_KEYS_ENV] = str(stable_keys)
        tempfile.tempdir = str(upstream_temp)
        try:
            yield
        finally:
            tempfile.tempdir = old_tempdir
            if pid_finder_patched:
                try:
                    WeChatDB._find_weixin_pids = old_pid_finder
                except Exception:
                    pass
            if had_env:
                os.environ[UPSTREAM_KEYS_ENV] = old_env or ""
            else:
                os.environ.pop(UPSTREAM_KEYS_ENV, None)
            _restore_upstream_file_logger(upstream_logger_state)


def _pid_is_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False

    try:
        import psutil
        return psutil.pid_exists(pid)
    except Exception:
        # psutil 异常时宁可把目录当作仍在使用，避免误删活动导出。
        return True


def clear_current_sensitive_cache():
    # 自动清理本项目自己的“确定已失效”敏感工作目录。
    # 带 owner 标记且 PID 已不存在：立即删除；PID 仍存在：跳过。
    # 旧测试版的无标记目录：只在超过 24 小时后删除。
    # 永远不自动删除旧版共享目录 %TEMP%\wechatauto_db。
    root = Path(sensitive_cache_locations()["current"])
    report = {"removed": [], "missing": [], "failed": [], "skipped": []}

    if not root.exists():
        report["missing"].append(str(root))
        return report

    try:
        children = list(root.iterdir())
    except OSError as exc:
        report["failed"].append({
            "path": str(root),
            "error": f"{type(exc).__name__}: {exc}",
        })
        return report

    now = datetime.now().timestamp()
    for child in children:
        if not child.is_dir() or not child.name.startswith("run-"):
            report["skipped"].append(str(child))
            continue

        marker = child / SENSITIVE_OWNER_MARKER
        owner_pid = None
        marker_valid = False
        if marker.is_file():
            try:
                payload = json.loads(marker.read_text(encoding="utf-8-sig"))
                owner_pid = payload.get("pid")
                marker_valid = owner_pid is not None
            except (OSError, ValueError, json.JSONDecodeError):
                marker_valid = False

        if marker_valid:
            if _pid_is_alive(owner_pid):
                report["skipped"].append(str(child))
                continue
        else:
            # 兼容此前已经产生的无 owner 标记目录：
            # 最近 24 小时内一律保留，避免误删另一个旧实例正在使用的目录。
            try:
                age = max(0.0, now - child.stat().st_mtime)
            except OSError:
                report["skipped"].append(str(child))
                continue
            if age < UNMARKED_STALE_SECONDS:
                report["skipped"].append(str(child))
                continue

        try:
            shutil.rmtree(child)
        except OSError as exc:
            report["failed"].append({
                "path": str(child),
                "error": f"{type(exc).__name__}: {exc}",
            })
        else:
            report["removed"].append(str(child))

    try:
        root.rmdir()
    except OSError:
        pass

    return report


def _cleanup_sensitive_workdir(workdir: Path, progress=None):
    # 尽力删除一次性工作目录，不用清理错误覆盖原始导出结果。
    workdir = Path(workdir)
    try:
        shutil.rmtree(workdir)
    except FileNotFoundError:
        ok, error = True, None
    except OSError as exc:
        ok, error = False, f"{type(exc).__name__}: {exc}"
    else:
        ok, error = True, None

    if ok:
        if progress:
            progress("敏感临时缓存已清理。")
        try:
            workdir.parent.rmdir()
        except OSError:
            pass
    elif progress:
        progress(
            "敏感临时缓存清理失败："
            f"{workdir}（{error}）。"
            "请在没有导出任务运行时使用“清除敏感缓存”重试。"
        )
    return ok, error


def clear_sensitive_cache():
    # 显式清理当前版本临时目录和旧版 wechatauto 默认缓存。
    # 旧版目录也可能被其他直接使用 wechatauto-replica 的程序共用，
    # 因此只在用户主动触发本函数时删除。
    locations = sensitive_cache_locations()
    report = {"removed": [], "missing": [], "failed": []}

    for key in ("current", "legacy"):
        path = Path(locations[key])
        if not path.exists():
            report["missing"].append(str(path))
            continue
        try:
            shutil.rmtree(path)
        except OSError as exc:
            report["failed"].append({
                "path": str(path),
                "error": f"{type(exc).__name__}: {exc}",
            })
        else:
            report["removed"].append(str(path))

    return report


def resolve_db_dir(path) -> str:
    """把用户给出的微信数据目录规整成 WeChatDB 需要的 db_dir。

    WeChatDB 的 db_dir 指的是「账号目录的父目录」，即满足
    ``<db_dir>/<账号>/db_storage`` 的那一层。但用户通常只知道自己在微信
    「设置 → 文件管理」里看到的那个目录，例如 ``D:/WeChatData``，
    真实布局却是 ``D:/WeChatData/xwechat_files/<账号>/db_storage``。

    上游只在自动探测路径时做这层兼容，显式传 db_dir 时不做，这里补上，
    让两种写法都能用。
    """
    base = Path(path).expanduser()
    if not base.is_dir():
        raise ValueError(f"微信数据目录不存在：{base}")

    last_error = None
    for cand in [base] + [base / name for name in WECHAT_DATA_SUBDIRS]:
        if not cand.is_dir():
            continue
        try:
            if any((child / "db_storage").is_dir() for child in cand.iterdir()):
                return str(cand)
        except OSError as exc:
            # 记下来，等所有候选都试完再决定报哪个错：目录读不动和目录里
            # 确实没有账号数据是两回事，混成一句会让排障走弯路。
            last_error = exc
            continue

    if last_error is not None:
        raise ValueError(
            f"读取 {base} 时出错：{last_error}。"
            "请确认对该目录有读取权限，且目录没有被占用或断开连接。"
        ) from last_error

    raise ValueError(
        f"在 {base} 下没有找到微信账号数据（<账号>/db_storage）。"
        "请指向微信「设置 → 文件管理」里显示的数据目录。"
    )


def safe_folder_name(name: str) -> str:
    name = (name or "未命名会话").strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(" .")
    if not name:
        name = "未命名会话"
    reserved = {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    if name.upper() in reserved:
        name = "_" + name
    return name[:100]


def safe_file_name(name: str, fallback="file") -> str:
    name = Path(name or fallback).name.strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(" .")
    if not name:
        name = fallback
    stem = Path(name).stem[:120] or fallback
    suffix = Path(name).suffix[:20]
    result = stem + suffix
    reserved = {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    if Path(result).stem.upper() in reserved:
        result = "_" + result
    return result


def low_type(t):
    if isinstance(t, int) and t > 0xFFFF:
        base = t & 0xFFFFFFFF
        return base if (base in TYPE_LABEL or base <= 0xFFFF) else (base & 0xFF)
    return t


def high_type(t) -> int | None:
    if isinstance(t, int) and t > 0xFFFFFFFF:
        return (t >> 32) & 0xFFFFFFFF
    return None


def decompress_zstd(data: bytes) -> bytes:
    with zstd.ZstdDecompressor().stream_reader(io.BytesIO(data)) as reader:
        return reader.read()


def _looks_like_readable_text(t: str) -> bool:
    if not t:
        return False
    bad = 0
    printable = 0
    for ch in t:
        if ch in "\n\r\t":
            printable += 1
            continue
        if unicodedata.category(ch) in ("Cc", "Co", "Cs", "Cn"):
            bad += 1
        else:
            printable += 1
    if printable / len(t) < 0.7:
        return False
    return bad / len(t) <= 0.1


def _extract_container_text(data: bytes) -> str:
    """Fallback for WeChat 4.x container headers starting with ZSTD_MAGIC or binary tails."""
    def _try_off(off: int) -> str:
        if off >= len(data):
            return ""
        chunk = data[off:]
        if b"\x01\x00" in chunk:
            chunk = chunk.split(b"\x01\x00", 1)[0]
        try:
            text = chunk.decode("utf-8")
        except UnicodeDecodeError as exc:
            if exc.start > 0:
                try:
                    text = chunk[:exc.start].decode("utf-8")
                except UnicodeDecodeError:
                    return ""
            else:
                return ""
        text = re.sub(r"[\x00-\x09\x0b\x0c\x0e-\x1f\x7f]+", "", text).strip()
        if not text:
            return ""
        if _looks_like_readable_text(text) or any(
            tag in text for tag in ("<msg", "<appmsg", "<sysmsg", "<voipmsg")
        ):
            return text
        return ""

    hit = _try_off(10)
    if hit:
        return hit
    for off in range(0, min(16, len(data))):
        if off == 10:
            continue
        hit = _try_off(off)
        if hit:
            return hit
    return ""


def decode_blob(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.replace("\x00", "").strip()
    if not isinstance(value, (bytes, bytearray)):
        return str(value).strip()

    data = bytes(value)
    text = ""
    if data.startswith(ZSTD_MAGIC):
        try:
            data = decompress_zstd(data)
        except Exception:
            text = _extract_container_text(data)
            if not text:
                return ""
            data = b""

    if not text and data:
        if b"\x01\x00" in data and not any(
            tag in data for tag in (b"<msg", b"<appmsg", b"<sysmsg", b"<voipmsg")
        ):
            head = data.split(b"\x01\x00", 1)[0]
            if head:
                data = head
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("utf-8", errors="ignore")

    text = text.replace("\x00", "").strip()
    positions = [
        p for p in (text.find("<msg"), text.find("<appmsg"), text.find("<sysmsg"))
        if p >= 0
    ]
    if positions:
        text = text[min(positions):]
    else:
        voip_pos = text.find("<voipmsg")
        if voip_pos >= 0 and (
            voip_pos == 0 or any(ord(c) < 32 and c not in "\r\n\t" for c in text[:voip_pos])
        ):
            text = text[voip_pos:]
    return text.strip()


def clean_text(s: str) -> str:
    s = html.unescape(s or "")
    return s.replace("\r\n", "\n").replace("\r", "\n").strip()


def xml_root(text: str):
    if not text or "<" not in text:
        return None
    candidate = text.strip()
    starts = [
        p for p in (
            candidate.find("<msg"),
            candidate.find("<appmsg"),
            candidate.find("<sysmsg"),
            candidate.find("<voipmsg"),
            candidate.find("<recordinfo"),
        )
        if p >= 0
    ]
    if starts:
        candidate = candidate[min(starts):]

    endings = []
    for closing in ("</msg>", "</appmsg>", "</sysmsg>", "</voipmsg>", "</recordinfo>"):
        idx = candidate.rfind(closing)
        if idx >= 0:
            endings.append(idx + len(closing))
    if endings:
        candidate = candidate[:max(endings)]

    try:
        return ET.fromstring(candidate)
    except Exception:
        return None


_UPGRADE_BOILERPLATE_RE = re.compile(
    r"(?:当前微信版本不支持展示该内容，请升级至最新版本[。！!]?|如需收钱，请点此升级至最新版本[。！!]?)"
)
_TRANSFER_STATUS_MAP = {
    "1": "发起转账",
    "3": "已收款",
    "4": "已退还",
    "5": "已过期退回",
    "7": "待确认",
    "8": "发起转账",
    "9": "已收款",
    "10": "已退还",
}
_TRANSFER_AMOUNT_RE = re.compile(r"([￥¥]\s*\d+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?\s*元)")
_FILE_EXT_RE = re.compile(r"\.[0-9A-Za-z]{1,10}$")
_INLINE_TAG_CLEAN_RE = re.compile(r"<(?:_wc_custom_link_|a)\b[^>]*>(.*?)</(?:_wc_custom_link_|a)>", re.I | re.S)
_INLINE_IMG_TAG_RE = re.compile(r"<img\b[^>]*/?>", re.I)


def _is_upgrade_placeholder_url(url: str) -> bool:
    low = (url or "").strip().lower()
    return bool(low and "support.weixin.qq.com" in low and "upgrade" in low)


def _strip_upgrade_boilerplate(text: str) -> str:
    cleaned = _UPGRADE_BOILERPLATE_RE.sub("", text or "")
    return re.sub(r"\s+", " ", cleaned).strip(" ｜|:-")


def _xml_text_or_attr(node, tag: str) -> str:
    if node is None:
        return ""
    val = node.findtext(tag)
    if val is None:
        val = node.get(tag)
    return clean_text(val or "")


def _parse_wcpay_appmsg(appmsg, app_type: str, title: str, desc: str) -> tuple[str, str, dict]:
    wcpay = appmsg.find("wcpayinfo")
    if wcpay is None:
        wcpay = appmsg.find(".//wcpayinfo")

    if app_type == "2000":
        status_code = _xml_text_or_attr(wcpay, "paysubtype")
        amount = _xml_text_or_attr(wcpay, "feedesc")
        memo = _xml_text_or_attr(wcpay, "pay_memo")
        transfer_id = _xml_text_or_attr(wcpay, "transferid")
        transaction_id = (
            _xml_text_or_attr(wcpay, "transcationid")
            or _xml_text_or_attr(wcpay, "transactionid")
        )
        begin_time = _xml_text_or_attr(wcpay, "begintransfertime")
        invalid_time = _xml_text_or_attr(wcpay, "invalidtime")
        currency = _xml_text_or_attr(wcpay, "feetype")

        desc_clean = _strip_upgrade_boilerplate(desc)
        title_clean = _strip_upgrade_boilerplate(title)
        if not amount:
            for src_txt in (desc_clean, title_clean):
                m_amt = _TRANSFER_AMOUNT_RE.search(src_txt)
                if m_amt:
                    amount = m_amt.group(1).replace(" ", "")
                    break

        status_label = ""
        if status_code:
            status_label = _TRANSFER_STATUS_MAP.get(status_code) or f"状态({status_code})"

        head = " ".join(p for p in (status_label, amount) if p)
        if not head and desc_clean:
            head = desc_clean
        elif not head and title_clean and title_clean != "微信转账":
            head = title_clean

        body = f"[转账] {head}" if head else "[转账]"
        if memo:
            body += f"｜备注：{memo}"

        pay_info = {
            k: v for k, v in {
                "kind": "transfer",
                "amount": amount or None,
                "status_code": status_code or None,
                "status_label": status_label or None,
                "memo": memo or None,
                "transfer_id": transfer_id or None,
                "transaction_id": transaction_id or None,
                "begin_transfer_time": begin_time or None,
                "invalid_time": invalid_time or None,
                "currency": currency or None,
            }.items() if v is not None
        }
        return body, "转账", pay_info

    if app_type in {"2001", "2002"}:
        sender_title = _xml_text_or_attr(wcpay, "sendertitle")
        receiver_title = _xml_text_or_attr(wcpay, "receivertitle")
        scene_text = _xml_text_or_attr(wcpay, "scenetext")
        pay_msg_id = _xml_text_or_attr(wcpay, "paymsgid")
        title_clean = _strip_upgrade_boilerplate(title)
        desc_clean = _strip_upgrade_boilerplate(desc)
        greeting = (
            sender_title
            or receiver_title
            or scene_text
            or (title_clean if title_clean not in {"", "微信红包"} else "")
            or (desc_clean if desc_clean not in {"", "查看红包"} else "")
        )
        body = f"[红包] {greeting}" if greeting else "[红包]"
        pay_info = {
            k: v for k, v in {
                "kind": "red_packet",
                "greeting": greeting or None,
                "scene": scene_text or None,
                "pay_msg_id": pay_msg_id or None,
            }.items() if v is not None
        }
        return body, "红包", pay_info

    # app_type == "2003": 群收款
    title_clean = _strip_upgrade_boilerplate(title)
    desc_clean = _strip_upgrade_boilerplate(desc)
    bill_no = _xml_text_or_attr(wcpay, "billno")
    amount = _xml_text_or_attr(wcpay, "feedesc")
    parts = [p for p in (title_clean, desc_clean if desc_clean != title_clean else "", amount) if p]
    body = f"[群收款] {'｜'.join(parts)}" if parts else "[群收款]"
    pay_info = {
        k: v for k, v in {
            "kind": "group_collect",
            "title": title_clean or None,
            "desc": desc_clean or None,
            "amount": amount or None,
            "bill_no": bill_no or None,
        }.items() if v is not None
    }
    return body, "群收款", pay_info


def _parse_location_node(loc_node) -> tuple[str, dict | None]:
    if loc_node is None:
        return "[位置]", None
    poiname = clean_text(loc_node.get("poiname") or loc_node.findtext("poiname") or "")
    label = clean_text(loc_node.get("label") or loc_node.findtext("label") or "")
    x = clean_text(loc_node.get("x") or loc_node.findtext("lat") or "")
    y = clean_text(loc_node.get("y") or loc_node.findtext("lng") or "")
    if poiname and label and poiname != label:
        text = f"[位置] {poiname}（{label}）"
    elif poiname or label:
        text = f"[位置] {poiname or label}"
    else:
        text = "[位置]"
    info = {
        k: v for k, v in {
            "poiname": poiname or None,
            "label": label or None,
            "lat": x or None,
            "lng": y or None,
        }.items() if v is not None
    }
    return text, (info or None)


def _parse_record_items(record_raw: str, *, _depth: int = 0) -> list[dict]:
    if not record_raw or _depth > 3:
        return []
    xml_text = record_raw.strip()
    if "<recordinfo" not in xml_text and "<datalist" not in xml_text:
        xml_text = html.unescape(xml_text)
    root = xml_root(xml_text)
    if root is None:
        try:
            root = ET.fromstring(xml_text)
        except Exception:
            return []

    items_out: list[dict] = []
    if root.tag == "recordinfo":
        dataitems = root.findall("./datalist/dataitem") or root.findall("./dataitem")
    else:
        dataitems = root.findall(".//datalist/dataitem") or root.findall(".//dataitem")
    for dataitem in dataitems:
        dtype = clean_text(dataitem.get("datatype") or dataitem.findtext("datatype") or "")
        sender = clean_text(dataitem.findtext("sourcename") or "")
        time_str = clean_text(dataitem.findtext("sourcetime") or "")
        item_title = clean_text(dataitem.findtext("datatitle") or "")
        item_desc = clean_text(dataitem.findtext("datadesc") or "")
        dataext = clean_text(dataitem.findtext("dataext") or "")
        loc_node = dataitem.find("locitem")
        nested_rec = _extract_recorditem_raw(dataitem)

        if dtype == "17" and nested_rec.strip():
            sub_items = _parse_record_items(nested_rec, _depth=_depth + 1)
            body = f"[合并转发] {item_title or '聊天记录'}（共 {len(sub_items)} 条）"
        elif loc_node is not None:
            body, _ = _parse_location_node(loc_node)
        elif dtype == "1":
            body = item_desc or item_title or "[文本]"
        elif dtype == "2":
            body = f"[图片] {item_title}".strip()
        elif dtype == "3":
            body = f"[语音] {item_desc}".strip()
        elif dtype == "4":
            body = f"[视频] {item_title}".strip()
        elif dtype == "5":
            if item_title and item_desc:
                body = f"[链接] {item_title}｜{item_desc}"
            else:
                body = f"[链接] {item_title or item_desc}".strip()
        elif dtype == "8" or dataext or (dtype == "6" and _FILE_EXT_RE.search(item_title)):
            body = f"[文件] {item_title or item_desc or '未命名文件'}"
        elif dtype == "6":
            body = f"[位置] {item_title or item_desc}".strip()
        elif dtype == "19":
            body = f"[小程序] {item_title or item_desc}".strip()
        elif dtype in {"29", "51"}:
            body = f"[视频号] {item_title or item_desc}".strip()
        else:
            joined = "｜".join(p for p in (item_title, item_desc) if p)
            body = joined or "[消息]"

        entry = {
            "datatype": dtype or None,
            "sender": sender or None,
            "time": time_str or None,
            "content": body,
        }
        items_out.append({k: v for k, v in entry.items() if v is not None})
    return items_out


def _extract_recorditem_raw(node) -> str:
    if node is None:
        return ""
    rec_node = node.find("recorditem")
    if rec_node is None:
        rec_node = node.find(".//recorditem")
    if rec_node is None:
        return ""
    if len(rec_node) > 0:
        return ET.tostring(rec_node, encoding="unicode")
    return rec_node.text or ""


def _parse_merged_forward(appmsg, title: str, desc: str) -> tuple[str, list[dict]]:
    record_raw = _extract_recorditem_raw(appmsg)
    items = _parse_record_items(record_raw)
    clean_title = _strip_upgrade_boilerplate(title) or "聊天记录"
    if not items:
        clean_desc = _strip_upgrade_boilerplate(desc)
        summary = f"[合并转发] {clean_title}" + (f"｜{clean_desc}" if clean_desc else "")
        return summary, []

    display_cap = 500
    lines = [f"[合并转发] {clean_title}（共 {len(items)} 条）"]
    for item in items[:display_cap]:
        prefix = " ".join(p for p in (item.get("time"), item.get("sender")) if p)
        body = str(item.get("content") or "[消息]").replace("\n", " / ")
        if prefix:
            lines.append(f"    · [{prefix}]：{body}")
        else:
            lines.append(f"    · {body}")
    if len(items) > display_cap:
        lines.append(f"    · … 其余 {len(items) - display_cap} 条转发消息已省略")
    return "\n".join(lines), items[:1000]


def _parse_finder_live(text: str) -> dict | None:
    root = xml_root(text)
    if root is None:
        return None
    appmsg = root if root.tag == "appmsg" else (root.find("appmsg") or root.find(".//appmsg"))
    if appmsg is None:
        return None
    live = appmsg.find("finderLive") or appmsg.find(".//finderLive")
    if live is None:
        return None
    return {
        "nickname": _finder_text(live, "nickname") or None,
        "desc": _finder_text(live, "desc") or None,
    }


def _parse_app_message_details(text: str, *, _depth: int = 0) -> dict:
    root = xml_root(text)
    if root is None:
        plain = re.sub(r"<[^>]+>", " ", text or "")
        plain = re.sub(r"\s+", " ", html.unescape(plain)).strip()
        return {
            "content": plain if plain else "[文件/链接/卡片]",
            "type": "文件/链接/卡片",
            "appmsg_type": None,
            "pay_info": None,
            "forwarded_messages": None,
            "finder_feed": None,
        }

    appmsg = root if root.tag == "appmsg" else root.find("appmsg")
    if appmsg is None:
        appmsg = root.find(".//appmsg")
    if appmsg is None:
        return {
            "content": "[文件/链接/卡片]",
            "type": "文件/链接/卡片",
            "appmsg_type": None,
            "pay_info": None,
            "forwarded_messages": None,
            "finder_feed": None,
        }

    app_type = clean_text(appmsg.findtext("type") or "")
    title = clean_text(appmsg.findtext("title") or "")
    desc = clean_text(appmsg.findtext("des") or "")
    url = clean_text(appmsg.findtext("url") or "")

    # 微信转账 / 红包 / 群收款（显式类型优先匹配）
    if app_type in {"2000", "2001", "2002", "2003"}:
        body, label, pay_info = _parse_wcpay_appmsg(appmsg, app_type, title, desc)
        return {
            "content": body,
            "type": label,
            "appmsg_type": app_type,
            "pay_info": pay_info,
            "forwarded_messages": None,
            "finder_feed": None,
        }

    # 合并转发聊天记录
    if app_type == "19":
        body, fwd_items = _parse_merged_forward(appmsg, title, desc)
        return {
            "content": body,
            "type": "合并转发",
            "appmsg_type": app_type,
            "pay_info": None,
            "forwarded_messages": fwd_items or None,
            "finder_feed": None,
        }

    # 引用回复（支持递归还原非文本被引用消息）
    if app_type == "57":
        refer = appmsg.find("refermsg")
        if refer is None:
            refer = appmsg.find(".//refermsg")
        ref_name = (
            clean_text(refer.findtext("displayname") or "")
            if refer is not None else ""
        )
        raw_ref_content = (
            (refer.findtext("content") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
            if refer is not None else ""
        )
        ref_content = clean_text(raw_ref_content)
        ref_type = (
            clean_text(refer.findtext("type") or "")
            if refer is not None else ""
        )

        if not ref_content and not ref_type:
            ref_content = "[原引用内容未解析]"
        elif ref_type == "34":
            tr = _voice_transcript({"message_content": raw_ref_content or ref_content})
            ref_content = f"[语音] {tr}" if tr else "[语音]"
        elif ref_type and ref_type != "1" and (
            raw_ref_content.startswith("<") or ref_content.startswith("<") or not raw_ref_content
        ):
            if _depth < 2:
                try:
                    ref_type_int = int(ref_type)
                    ref_src = raw_ref_content if raw_ref_content.startswith("<") else ref_content
                    ref_parsed = parse_content(ref_type_int, ref_src, _depth=_depth + 1)
                    if ref_parsed:
                        ref_content = re.sub(r"\s*\n\s*", " / ", ref_parsed).strip()
                    else:
                        ref_content = f"[被引用消息 type={ref_type}]"
                except (TypeError, ValueError):
                    ref_content = f"[被引用消息 type={ref_type}]"
            else:
                ref_content = f"[被引用消息 type={ref_type}]"
        elif not ref_content:
            ref_content = "[原引用内容未解析]"

        reply = title or desc or "[引用回复]"
        return {
            "content": f"{reply}\n    ↳ 引用 {ref_name or '对方'}：{ref_content}",
            "type": "文件/链接/卡片",
            "appmsg_type": app_type,
            "pay_info": None,
            "forwarded_messages": None,
            "finder_feed": None,
        }

    # 视频号分享通常是 local_type 49 + appmsg type 51。
    if app_type == "51":
        finder = _parse_finder_feed(text)
        if finder:
            author = finder.get("nickname") or finder.get("username") or ""
            finder_desc = finder.get("desc") or ""
            if author and finder_desc:
                body = f"[视频号] {author}：{finder_desc}"
            elif finder_desc:
                body = f"[视频号] {finder_desc}"
            elif author:
                body = f"[视频号] {author}"
            else:
                body = "[视频号分享]"
        else:
            body = "[视频号分享]"
        return {
            "content": body,
            "type": "视频号",
            "appmsg_type": app_type,
            "pay_info": None,
            "forwarded_messages": None,
            "finder_feed": finder,
        }

    # 文件
    if app_type == "6":
        return {
            "content": f"[文件] {title}".strip(),
            "type": "文件/链接/卡片",
            "appmsg_type": app_type,
            "pay_info": None,
            "forwarded_messages": None,
            "finder_feed": None,
        }

    # 实时位置共享
    if app_type == "17":
        detail = _strip_upgrade_boilerplate(title) or _strip_upgrade_boilerplate(desc)
        return {
            "content": f"[实时位置共享] {detail}".strip(),
            "type": "位置",
            "appmsg_type": app_type,
            "pay_info": None,
            "forwarded_messages": None,
            "finder_feed": None,
        }

    # 收藏笔记
    if app_type == "24":
        note_items = _parse_record_items(_extract_recorditem_raw(appmsg))
        if note_items:
            lines = [f"[收藏笔记] {_strip_upgrade_boilerplate(title) or '笔记'}（共 {len(note_items)} 项）"]
            for it in note_items[:50]:
                lines.append(f"    · {it.get('content') or '[项]'}")
            body = "\n".join(lines)
        else:
            detail = "｜".join(p for p in (_strip_upgrade_boilerplate(title), _strip_upgrade_boilerplate(desc)) if p)
            body = f"[收藏笔记] {detail}".strip()
        return {
            "content": body,
            "type": "收藏笔记",
            "appmsg_type": app_type,
            "pay_info": None,
            "forwarded_messages": note_items or None,
            "finder_feed": None,
        }

    # 音乐分享
    if app_type in {"3", "76"}:
        t_clean = _strip_upgrade_boilerplate(title)
        d_clean = _strip_upgrade_boilerplate(desc)
        if t_clean and d_clean:
            body = f"[音乐] {t_clean} - {d_clean}"
        else:
            body = f"[音乐] {t_clean or d_clean}".strip()
        return {
            "content": body,
            "type": "音乐",
            "appmsg_type": app_type,
            "pay_info": None,
            "forwarded_messages": None,
            "finder_feed": None,
        }

    # 视频号直播（显式或特征节点兜底）
    if app_type == "63" or (not app_type and appmsg.find(".//finderLive") is not None) or (app_type not in {"5", "33", "36", "44", "48", "53"} and appmsg.find("./finderLive") is not None):
        live = _parse_finder_live(text) or {}
        author = live.get("nickname") or _strip_upgrade_boilerplate(title)
        live_desc = live.get("desc") or _strip_upgrade_boilerplate(desc)
        if author and live_desc and author != live_desc:
            body = f"[视频号直播] {author}：{live_desc}"
        elif author or live_desc:
            body = f"[视频号直播] {author or live_desc}"
        else:
            body = "[视频号直播]"
        return {
            "content": body,
            "type": "视频号直播",
            "appmsg_type": app_type or "63",
            "pay_info": None,
            "forwarded_messages": None,
            "finder_feed": None,
        }

    # 小程序（显式或特征节点兜底）
    if app_type in {"33", "36", "44", "48"} or (not app_type and appmsg.find(".//weappinfo") is not None) or (app_type != "53" and appmsg.find("./weappinfo") is not None):
        src_name = (
            clean_text(appmsg.findtext("sourcedisplayname") or "")
            or clean_text(appmsg.findtext(".//appinfo/appname") or "")
        )
        t_clean = _strip_upgrade_boilerplate(title)
        d_clean = _strip_upgrade_boilerplate(desc)
        main = t_clean or d_clean
        if src_name and main and src_name != main:
            body = f"[小程序] {src_name}：{main}"
        elif main or src_name:
            body = f"[小程序] {main or src_name}"
        else:
            body = "[小程序]"
        return {
            "content": body,
            "type": "小程序",
            "appmsg_type": app_type or "33",
            "pay_info": None,
            "forwarded_messages": None,
            "finder_feed": None,
        }

    # 群接龙（显式或特征节点兜底）
    if app_type == "53" or appmsg.find("./solitaire_info") is not None or (not app_type and appmsg.find(".//solitaire_info") is not None):
        detail = _strip_upgrade_boilerplate(title) or _strip_upgrade_boilerplate(desc)
        return {
            "content": f"[群接龙] {detail}".strip(),
            "type": "群接龙",
            "appmsg_type": app_type or "53",
            "pay_info": None,
            "forwarded_messages": None,
            "finder_feed": None,
        }

    # 无 app_type 但含 <wcpayinfo> 兜底
    if appmsg.find("./wcpayinfo") is not None or (not app_type and appmsg.find(".//wcpayinfo") is not None):
        body, label, pay_info = _parse_wcpay_appmsg(appmsg, "2000", title, desc)
        return {
            "content": body,
            "type": label,
            "appmsg_type": app_type or "2000",
            "pay_info": pay_info,
            "forwarded_messages": None,
            "finder_feed": None,
        }

    # 通用链接 / 卡片（过滤微信升级占位 URL）
    t_clean = _strip_upgrade_boilerplate(title)
    d_clean = _strip_upgrade_boilerplate(desc)
    real_url = "" if _is_upgrade_placeholder_url(url) else url
    if real_url:
        if t_clean and d_clean and d_clean != t_clean:
            body = f"[链接] {t_clean}｜{d_clean}"
        elif t_clean or d_clean:
            body = f"[链接] {t_clean or d_clean}"
        else:
            body = "[链接]"
    elif t_clean and d_clean and d_clean != t_clean:
        body = f"[卡片] {t_clean}｜{d_clean}"
    elif t_clean or d_clean:
        body = f"[卡片] {t_clean or d_clean}"
    else:
        body = "[文件/链接/卡片]"

    return {
        "content": body,
        "type": "文件/链接/卡片",
        "appmsg_type": app_type or None,
        "pay_info": None,
        "forwarded_messages": None,
        "finder_feed": None,
    }


def parse_app_message(text: str) -> str:
    return _parse_app_message_details(text)["content"]


def _clean_system_markup(text: str) -> str:
    s = _INLINE_TAG_CLEAN_RE.sub(r"\1", text or "")
    s = _INLINE_IMG_TAG_RE.sub("", s)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", clean_text(s)).strip()


def _resolve_wxid_display(wxid: str, nicks: dict | None = None, self_username: str | None = None) -> str:
    uid = (wxid or "").strip()
    if not uid:
        return ""
    if self_username and uid == self_username:
        return "我"
    if nicks and uid in nicks:
        return str(nicks[uid] or uid)
    return uid


def parse_system_message(
    text: str,
    *,
    nicks: dict | None = None,
    self_username: str | None = None,
) -> str:
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return "[系统消息]"

    if "<sysmsg" in raw and "revokemsg" in raw:
        root = xml_root(raw)
        if root is not None:
            for xpath in (".//revokemsg/replacemsg", ".//revokemsg/content"):
                content = _clean_system_markup(root.findtext(xpath) or "")
                if content:
                    return f"[撤回] {content}"
        for pat in (r"<replacemsg>(.*?)</replacemsg>", r"<content>(.*?)</content>"):
            m = re.search(pat, raw, re.S)
            if m:
                content = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", m.group(1))
                content = _clean_system_markup(content)
                if content:
                    return f"[撤回] {content}"
        return "[撤回了一条消息]"

    if "<sysmsg" in raw:
        root = xml_root(raw)
        if root is not None:
            sys_type = clean_text(root.get("type") or "")
            pat_node = root.find(".//pat")
            if sys_type == "pat" or pat_node is not None:
                tpl = clean_text(
                    (pat_node.findtext("template") if pat_node is not None else "")
                    or root.findtext(".//pat//template")
                    or ""
                )
                if tpl:
                    def _sub_pat(m):
                        return _resolve_wxid_display(m.group(1), nicks=nicks, self_username=self_username)
                    rendered = re.sub(r"\$\{([^}]+)\}", _sub_pat, tpl)
                    rendered = _clean_system_markup(rendered)
                    if rendered:
                        return f"[系统] {rendered}"
                return "[系统] 拍了拍"

            ct_node = root.find(".//content_template")
            if ct_node is not None:
                tpl = clean_text(ct_node.findtext("template") or "")
                if tpl:
                    link_map: dict[str, str] = {}
                    for link in ct_node.findall(".//link_list/link"):
                        lname = clean_text(link.get("name") or "")
                        if not lname:
                            continue
                        members = [
                            clean_text(n.text or "")
                            for n in link.findall(".//memberlist/member/nickname")
                            if clean_text(n.text or "")
                        ]
                        val = (
                            "、".join(members)
                            or clean_text(link.findtext("plain") or "")
                            or clean_text(link.findtext("title") or "")
                        )
                        if val:
                            link_map[lname] = val
                    rendered = re.sub(
                        r"\$([A-Za-z0-9_]+)\$",
                        lambda m: link_map.get(m.group(1), ""),
                        tpl,
                    )
                    rendered = _clean_system_markup(rendered)
                    if rendered:
                        return f"[系统] {rendered}"

            for xpath in (".//replacemsg", ".//content", ".//title", ".//tips"):
                value = _clean_system_markup(root.findtext(xpath) or "")
                if value:
                    return f"[系统] {value}"
        plain = _clean_system_markup(raw)
        return f"[系统] {plain}" if plain else "[系统消息]"

    plain = _clean_system_markup(raw)
    if plain and re.search(r"(?:撤回了一条消息|recalled a message)", plain, re.I):
        return f"[撤回] {plain}"
    return f"[系统] {plain}" if plain else "[系统消息]"


def _parse_voip_message(text: str) -> tuple[str, dict | None]:
    low_t = (text or "").lower()
    root = xml_root(text)
    room_type = ""
    invite_type = ""
    msg_txt = ""
    if root is not None:
        room_type = clean_text(root.findtext(".//roomtype") or root.get("roomtype") or "")
        invite_type = clean_text(root.findtext(".//invitetype") or "")
        for xpath in (".//VoIPBubbleMsg/msg", ".//msg", ".//content", ".//status"):
            val = clean_text(root.findtext(xpath) or "")
            if val:
                msg_txt = val
                break
    elif text and "<" not in text:
        msg_txt = clean_text(text)

    if not msg_txt and "<" in (text or ""):
        plain = re.sub(r"<[^>]+>", " ", text)
        plain = re.sub(r"\s+", " ", clean_text(plain)).strip()
        if plain and not plain.isdigit():
            msg_txt = plain

    if room_type == "0" or invite_type == "0" or "视频" in msg_txt or "视频" in low_t:
        call_label = "视频通话"
    elif room_type == "1" or invite_type == "1" or "语音" in msg_txt or "语音" in low_t:
        call_label = "语音通话"
    else:
        call_label = "音视频通话"

    content = f"[{call_label}] {msg_txt}" if msg_txt else f"[{call_label}]"
    info = {
        k: v for k, v in {
            "call_type": call_label,
            "status_text": msg_txt or None,
        }.items() if v is not None
    }
    return content, (info or None)


def _parse_card_message(text: str, *, is_wecom: bool = False) -> tuple[str, str, dict | None]:
    root = xml_root(text)
    if root is None:
        label = "企业微信名片" if is_wecom else "名片"
        return f"[{label}]", label, None

    msg_node = root if root.tag == "msg" else (root.find(".//msg") or root)
    nickname = clean_text(msg_node.get("nickname") or msg_node.findtext("nickname") or "")
    alias = clean_text(msg_node.get("alias") or msg_node.findtext("alias") or "")
    username = clean_text(msg_node.get("username") or msg_node.findtext("username") or "")
    certinfo = clean_text(msg_node.get("certinfo") or msg_node.findtext("certinfo") or "")
    company = clean_text(msg_node.get("openimdesc") or msg_node.findtext("openimdesc") or "")

    wecom = bool(is_wecom or company or username.endswith("@openim"))
    label = "企业微信名片" if wecom else "名片"
    extras = []
    if alias:
        extras.append(f"微信号：{alias}")
    if company:
        extras.append(f"企业：{company}")
    if certinfo:
        extras.append(certinfo)

    if nickname and extras:
        content = f"[{label}] {nickname}（{'｜'.join(extras)}）"
    elif nickname:
        content = f"[{label}] {nickname}"
    elif extras:
        content = f"[{label}] {'｜'.join(extras)}"
    else:
        content = f"[{label}]"

    info = {
        k: v for k, v in {
            "nickname": nickname or None,
            "alias": alias or None,
            "username": username or None,
            "company": company or None,
            "certinfo": certinfo or None,
            "is_wecom": wecom,
        }.items() if v is not None
    }
    return content, label, (info or None)


GROUP_PREFIX_RE = re.compile(r"^(wxid_[0-9A-Za-z_-]+|[^:\r\n]+@chatroom):\s*")


def strip_group_prefix(text: str):
    """群文本常见形态：wxid_xxx: 正文。返回 (发送者wxid, 去前缀正文)。"""
    if not text:
        return "", text
    m = GROUP_PREFIX_RE.match(text)
    if not m:
        return "", text
    return m.group(1), text[m.end():]


def _parse_message_details(
    raw_type,
    message_content,
    compress_content=None,
    *,
    source=None,
    group_prefix_strip: bool = False,
    nicks: dict | None = None,
    self_username: str | None = None,
    _depth: int = 0,
) -> dict:
    t = low_type(raw_type)
    ht = high_type(raw_type)
    text = decode_blob(message_content)
    if not text and compress_content not in (None, b"", ""):
        text = decode_blob(compress_content)
    if not text and source not in (None, b"", "") and t in {48, 49, 50, 10000, 10002}:
        text = decode_blob(source)

    if group_prefix_strip:
        _, text = strip_group_prefix(text)
        if not text and compress_content not in (None, b"", ""):
            text = decode_blob(compress_content)
            _, text = strip_group_prefix(text)

    out = {
        "content": "",
        "type": TYPE_LABEL.get(t, str(t)),
        "appmsg_type": None,
        "pay_info": None,
        "forwarded_messages": None,
        "call_info": None,
        "location_info": None,
        "card_info": None,
        "finder_feed": None,
    }

    if t == 1:
        if text:
            if "<appmsg" in text or text.lstrip().startswith("<msg"):
                app_res = _parse_app_message_details(text, _depth=_depth)
                if app_res["content"] and app_res["content"] != "[文件/链接/卡片]":
                    out.update(app_res)
                    return out
            out["content"] = clean_text(text)
            return out
        out["content"] = "[文本]"
        return out

    if t == 49:
        if ht in {2000, 2001, 2002, 2003} and "<appmsg" not in (text or "") and "<wcpayinfo" not in (text or ""):
            app_res = _parse_wcpay_appmsg(ET.Element("appmsg"), str(ht), text, "")
            out["content"] = app_res[0]
            out["type"] = app_res[1]
            out["pay_info"] = app_res[2]
            out["appmsg_type"] = str(ht)
            return out
        app_res = _parse_app_message_details(text, _depth=_depth)
        out.update(app_res)
        return out

    if t == 3:
        out["content"] = "[图片]"
        return out
    if t == 34:
        out["content"] = "[语音]"
        return out
    if t in {43, 62}:
        out["content"] = "[视频]"
        return out
    if t in {47, 11000}:
        out["content"] = "[动画表情]"
        out["type"] = "动画表情"
        return out
    if t == 48:
        root = xml_root(text)
        loc_node = None
        if root is not None:
            loc_node = root if root.tag == "location" else root.find(".//location")
        loc_text, loc_info = _parse_location_node(loc_node)
        out["content"] = loc_text
        out["location_info"] = loc_info
        return out
    if t == 50:
        call_text, call_info = _parse_voip_message(text)
        out["content"] = call_text
        out["call_info"] = call_info
        return out
    if t in {42, 66}:
        card_text, card_label, card_info = _parse_card_message(text, is_wecom=(t == 66))
        out["content"] = card_text
        out["type"] = card_label
        out["card_info"] = card_info
        return out
    if t in SYSTEM_TYPE_CODES:
        out["content"] = parse_system_message(text, nicks=nicks, self_username=self_username)
        out["type"] = "系统消息"
        return out

    out["content"] = clean_text(text) if text else f"[消息 type={raw_type}]"
    return out


def parse_content(
    raw_type,
    message_content,
    compress_content=None,
    group_prefix_strip=False,
    *,
    _depth: int = 0,
) -> str:
    return _parse_message_details(
        raw_type,
        message_content,
        compress_content,
        group_prefix_strip=group_prefix_strip,
        _depth=_depth,
    )["content"]

def find_contact(db: WeChatDB, keyword: str):
    results = db.search_contact(keyword)
    if not results:
        raise ValueError(f"没有找到联系人或群聊：{keyword}")

    exact = [
        x for x in results
        if x.get("remark") == keyword or x.get("nick_name") == keyword
    ]
    return exact[0] if exact else results[0]


def table_columns(conn, table: str) -> set[str]:
    return {
        r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }


def _sender_id(value) -> int | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        value = value.lstrip("0") or "0"
        if len(value) > 19:
            return None
        value = int(value)
    if type(value) is int and 0 < value <= 0x7FFFFFFFFFFFFFFF:
        return value
    return None


def _sender_map(conn) -> tuple[dict, str]:
    cols = {name.lower() for name in table_columns(conn, "Name2Id")}
    if not cols:
        return {}, "missing_name2id"
    if "user_name" not in cols:
        return {}, "unsupported_name2id"
    # real_sender_id is a rowid in this shard, not in message_resource.db.
    # Query errors must propagate rather than turning into guessed identities.
    return dict(conn.execute("SELECT rowid, user_name FROM Name2Id")), "resolved"


def _identity_username(value) -> str | None:
    if isinstance(value, str) and value and not any(c.isspace() or c == "\x00" for c in value):
        return value
    return None


def _json_message_id(value):
    # Malformed SQLite BLOB IDs still need lossless, JSON-safe diagnostics.
    if isinstance(value, bytes):
        return {"encoding": "hex", "value": value.hex()}
    return value


def count_rows(db: WeChatDB, username: str) -> int:
    """Count total local message rows across all message_*.db shards."""
    md5hex = hashlib.md5(username.encode("utf-8")).hexdigest()
    table = "Msg_" + md5hex
    total = 0
    for rel in db._message_dbs():
        conn = db._open(rel)
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if not exists:
                continue
            row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            if row and row[0]:
                total += int(row[0])
        finally:
            conn.close()
    return total


def load_row_index(db: WeChatDB, username: str) -> list[dict]:
    """Scan lightweight indexing columns across all message_*.db shards without reading blobs."""
    md5hex = hashlib.md5(username.encode("utf-8")).hexdigest()
    table = "Msg_" + md5hex
    rows: list[dict] = []
    wanted = ["local_id", "local_type", "server_id", "create_time", "sort_seq"]

    for rel in db._message_dbs():
        conn = db._open(rel)
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if not exists:
                continue
            cols = table_columns(conn, table)
            select_cols = [c for c in wanted if c in cols]
            if not select_cols:
                continue
            cur = conn.execute(f"SELECT {', '.join(select_cols)} FROM {table}")
            names = [d[0] for d in cur.description]
            for raw in cur.fetchall():
                item = dict(zip(names, raw))
                for c in wanted:
                    item.setdefault(c, None)
                item["_db_rel"] = rel
                rows.append(item)
        finally:
            conn.close()

    rows.sort(
        key=lambda r: (
            (r.get("sort_seq") or 0),
            (r.get("local_id") or 0),
        )
    )
    return rows


def load_rows_by_targets(
    db: WeChatDB,
    username: str,
    targets_by_db: dict[str, set[int] | None],
) -> list[dict]:
    """Fetch full message rows only for the targeted (shard, local_id) sets."""
    if not targets_by_db:
        return []
    md5hex = hashlib.md5(username.encode("utf-8")).hexdigest()
    table = "Msg_" + md5hex
    rows: list[dict] = []
    wanted = [
        "local_id", "local_type", "server_id", "real_sender_id",
        "create_time", "message_content", "source", "compress_content",
        "packed_info_data", "sort_seq",
    ]

    for rel in db._message_dbs():
        if rel not in targets_by_db:
            continue
        target_ids = targets_by_db[rel]
        if target_ids is not None and not target_ids:
            continue
        conn = db._open(rel)
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if not exists:
                continue
            cols = table_columns(conn, table)
            select_cols = [c for c in wanted if c in cols]
            sender_index, map_status = _sender_map(conn)

            if target_ids is None or "local_id" not in cols:
                id_batches: list[list[int] | None] = [None]
            else:
                sorted_ids = sorted(target_ids)
                id_batches = [
                    sorted_ids[i : i + 500] for i in range(0, len(sorted_ids), 500)
                ]

            for batch in id_batches:
                if batch is None:
                    sql = "SELECT " + ", ".join(select_cols) + f" FROM {table}"
                    params: list = []
                else:
                    placeholders = ", ".join("?" for _ in batch)
                    sql = (
                        "SELECT "
                        + ", ".join(select_cols)
                        + f" FROM {table} WHERE local_id IN ({placeholders})"
                    )
                    params = batch
                cur = conn.execute(sql, params)
                names = [d[0] for d in cur.description]
                for raw in cur.fetchall():
                    item = dict(zip(names, raw))
                    for c in wanted:
                        item.setdefault(c, None)
                    item["_db_rel"] = rel
                    sid = _sender_id(item["real_sender_id"])
                    sender_username = _identity_username(sender_index.get(sid))
                    if sid is None:
                        sender_status = "invalid_sender_id"
                    elif map_status != "resolved":
                        sender_status = map_status
                    elif sid not in sender_index:
                        sender_status = "unmapped_sender_id"
                    elif sender_username is None:
                        sender_status = "invalid_sender_username"
                    else:
                        sender_status = "resolved"
                    item["_sender_username"] = sender_username
                    item["_sender_status"] = sender_status
                    rows.append(item)
        finally:
            conn.close()

    rows.sort(
        key=lambda r: (
            (r.get("sort_seq") or 0),
            (r.get("local_id") or 0),
        )
    )
    return rows


def load_rows(
    db: WeChatDB,
    username: str,
    *,
    min_sort_seq: int | None = None,
    start_ts: int | None = None,
    end_ts: int | None = None,
):
    """跨全部 message_*.db 读取，保留来源库，避免只命中第一个分片。"""
    md5hex = hashlib.md5(username.encode("utf-8")).hexdigest()
    table = "Msg_" + md5hex
    rows = []

    for rel in db._message_dbs():
        conn = db._open(rel)
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if not exists:
                continue

            cols = table_columns(conn, table)
            wanted = [
                "local_id", "local_type", "server_id", "real_sender_id",
                "create_time", "message_content", "source", "compress_content",
                "packed_info_data", "sort_seq",
            ]
            select_cols = [c for c in wanted if c in cols]
            sender_index, map_status = _sender_map(conn)

            where_clauses = []
            params = []
            if min_sort_seq is not None and min_sort_seq > 0 and "sort_seq" in cols:
                where_clauses.append("sort_seq >= ?")
                params.append(int(min_sort_seq))
            if (start_ts is not None or end_ts is not None) and "create_time" in cols:
                # 兼容秒级与毫秒级 create_time
                sec_parts = []
                ms_parts = []
                if start_ts is not None:
                    sec_parts.append("create_time >= ?")
                    ms_parts.append("create_time >= ?")
                if end_ts is not None:
                    sec_parts.append("create_time <= ?")
                    ms_parts.append("create_time <= ?")
                sec_sql = " AND ".join(sec_parts)
                ms_sql = " AND ".join(ms_parts)
                where_clauses.append(
                    f"(({sec_sql} AND create_time < 10000000000) OR ({ms_sql}))"
                )
                if start_ts is not None:
                    params.append(int(start_ts))
                if end_ts is not None:
                    params.append(int(end_ts))
                if start_ts is not None:
                    params.append(int(start_ts) * 1000)
                if end_ts is not None:
                    params.append(int(end_ts) * 1000 + 999)

            sql = "SELECT " + ", ".join(select_cols) + f" FROM {table}"
            if where_clauses:
                sql += " WHERE " + " AND ".join(where_clauses)

            cur = conn.execute(sql, params)
            names = [d[0] for d in cur.description]
            for raw in cur.fetchall():
                item = dict(zip(names, raw))
                for c in wanted:
                    item.setdefault(c, None)
                item["_db_rel"] = rel
                sid = _sender_id(item["real_sender_id"])
                sender_username = _identity_username(sender_index.get(sid))
                if sid is None:
                    sender_status = "invalid_sender_id"
                elif map_status != "resolved":
                    sender_status = map_status
                elif sid not in sender_index:
                    sender_status = "unmapped_sender_id"
                elif sender_username is None:
                    sender_status = "invalid_sender_username"
                else:
                    sender_status = "resolved"
                item["_sender_username"] = sender_username
                item["_sender_status"] = sender_status
                rows.append(item)
        finally:
            conn.close()

    rows.sort(
        key=lambda r: (
            (r.get("sort_seq") or 0),
            (r.get("local_id") or 0),
        )
    )
    return rows


def _is_transient_checkpoint_error(exc: BaseException) -> bool:
    """Detect transient SQLite/WCDB errors caused by WeChat checkpointing."""
    msg = str(exc or "").lower()
    if "checkpoint" in msg:
        return True
    if isinstance(exc, sqlite3.DatabaseError) and any(
        tok in msg for tok in ("malformed", "locked", "busy")
    ):
        return True
    return False


def _run_with_checkpoint_retry(
    db,
    fn,
    *,
    retries: int = 2,
    delay: float = 2.5,
    progress=None,
    cancel_event=None,
):
    """Run a DB operation with short backoff retries on transient checkpoint races."""
    total_retries = max(0, int(retries))
    for attempt in range(total_retries + 1):
        try:
            return fn()
        except Exception as exc:
            if attempt >= total_retries or not _is_transient_checkpoint_error(exc):
                raise
            _check_cancelled(cancel_event)
            if progress:
                try:
                    progress(
                        f"检测到微信正在写入数据库（checkpoint），"
                        f"{delay:.1f} 秒后自动重试（第 {attempt + 1}/{total_retries} 次）…"
                    )
                except Exception:
                    pass
            remaining = max(0.0, float(delay))
            while remaining > 0:
                step = min(0.25, remaining)
                time.sleep(step)
                remaining -= step
                _check_cancelled(cancel_event)
            if db is not None and hasattr(db, "_invalidate_cache"):
                try:
                    db._invalidate_cache()
                except Exception:
                    pass


def fmt_time(ts) -> str:
    try:
        value = int(ts)
        if value > 10_000_000_000:
            value //= 1000
        return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts or "")


def resolve_sender(
    row,
    is_group,
    target_username,
    target_name,
    nicks,
    self_username,
):
    username = row.get("_sender_username")
    status = row.get("_sender_status", "unmapped_sender_id")
    is_self = None
    used_group_prefix = False

    if low_type(row.get("local_type")) in SYSTEM_TYPE_CODES:
        sender = "系统消息"
        status = "system"
    elif username is None:
        sender = "未知发送者"
    else:
        is_self = username == self_username if self_username else None
        if is_self:
            sender = "我"
        elif not is_group and username != target_username:
            sender = "未知发送者（私聊身份异常）" if self_username else "未知发送者（本机账号未确认）"
            status = "unexpected_private_sender" if self_username else "self_unknown"
        else:
            sender = (nicks.get(username) or username) if is_group else target_name
        if self_username is None:
            status = "self_unknown"
        if sender == "我" and is_self is not True:
            sender = f"我（{username}）"

    if is_group and username and status != "system":
        raw_text = decode_blob(row.get("message_content")) or decode_blob(row.get("compress_content"))
        prefix_wxid, _ = strip_group_prefix(raw_text)
        # A wxid-looking sentence is not evidence of authorship.
        used_group_prefix = prefix_wxid == username and not username.endswith("@chatroom")

    return {
        "sender": sender,
        "sender_username": username,
        "is_self": is_self,
        "sender_status": status,
    }, used_group_prefix



def _extract_media_md5(row: dict) -> str:
    """旧式兜底：从消息自身字段里找 32 位十六进制串。

    注意：微信 4.x 图片文件名使用的 fileHash 不一定等于消息 XML 里的 md5，
    所以图片定位会优先查询 message_resource.db，这里只做 fallback。
    """
    for value in (row.get("packed_info_data"), row.get("message_content")):
        if isinstance(value, (bytes, bytearray)):
            m = re.search(rb"([0-9a-fA-F]{32})", bytes(value))
            if m:
                return m.group(1).decode("ascii").lower()
        elif isinstance(value, str):
            m = re.search(r"([0-9a-fA-F]{32})", value)
            if m:
                return m.group(1).lower()
    return ""


def _find_db_rel(db: WeChatDB, basename: str):
    target = basename.casefold()
    for item in getattr(db, "_db_files", []):
        if len(item) < 2:
            continue
        rel, path = item[0], item[1]
        if Path(path).name.casefold() == target:
            return rel
    return None


def _extract_resource_hash(blob) -> str:
    """从 MessageResourceInfo.packed_info 的 protobuf blob 中提取图片 fileHash。"""
    if blob is None:
        return ""
    if isinstance(blob, str):
        data = blob.encode("utf-8", "ignore")
    elif isinstance(blob, (bytes, bytearray, memoryview)):
        data = bytes(blob)
    else:
        return ""

    # 常见 protobuf: 12 22 0a 20 + 32 ASCII hex
    marker = b"\x12\x22\x0a\x20"
    pos = data.find(marker)
    if pos >= 0 and pos + 4 + 32 <= len(data):
        cand = data[pos + 4: pos + 4 + 32]
        if re.fullmatch(rb"[0-9a-fA-F]{32}", cand):
            return cand.decode("ascii").lower()

    # 兜底：任意独立的 32 位 hex 串。
    m = re.search(rb"(?<![0-9a-fA-F])([0-9a-fA-F]{32})(?![0-9a-fA-F])", data)
    if m:
        return m.group(1).decode("ascii").lower()
    return ""


def _resource_image_hash(db: WeChatDB, username: str, local_id) -> str:
    """通过 message_resource.db 的 chat_id + message_local_id 取得真实 .dat fileHash。"""
    if local_id in (None, ""):
        return ""
    rel = _find_db_rel(db, "message_resource.db")
    if not rel:
        return ""

    conn = db._open(rel)
    try:
        row = conn.execute(
            "SELECT rowid FROM ChatName2Id WHERE user_name=? LIMIT 1",
            (username,),
        ).fetchone()
        if not row:
            return ""
        chat_id = row[0]

        info = conn.execute(
            "SELECT packed_info FROM MessageResourceInfo "
            "WHERE chat_id=? AND message_local_id=? LIMIT 1",
            (chat_id, local_id),
        ).fetchone()
        if not info:
            return ""
        return _extract_resource_hash(info[0])
    except Exception:
        return ""
    finally:
        conn.close()


def _load_resource_image_hashes(db: WeChatDB, username: str) -> dict[int, str]:
    """批量从 message_resource.db 读取会话内全部 message_local_id -> fileHash 映射。"""
    rel = _find_db_rel(db, "message_resource.db")
    if not rel:
        return {}

    conn = db._open(rel)
    try:
        row = conn.execute(
            "SELECT rowid FROM ChatName2Id WHERE user_name=? LIMIT 1",
            (username,),
        ).fetchone()
        if not row:
            return {}
        chat_id = row[0]

        out: dict[int, str] = {}
        cur = conn.execute(
            "SELECT message_local_id, packed_info FROM MessageResourceInfo WHERE chat_id=?",
            (chat_id,),
        )
        for lid, packed in cur:
            if lid in (None, ""):
                continue
            h = _extract_resource_hash(packed)
            if h:
                try:
                    out[int(lid)] = h
                except (TypeError, ValueError):
                    pass
        return out
    except Exception:
        return {}
    finally:
        conn.close()


def _index_image_files(db: WeChatDB, username: str) -> dict[str, Path]:
    account_dir = getattr(db, "account_dir", None)
    if not account_dir:
        return {}
    chat_md5 = hashlib.md5(username.encode("utf-8")).hexdigest()
    base = Path(account_dir) / "msg" / "attach" / chat_md5
    if not base.exists():
        return {}

    out = {}
    try:
        for p in base.rglob("*.dat"):
            out.setdefault(p.name.lower(), p)
    except OSError:
        pass
    return out


def _normalize_timestamp(ts) -> int:
    try:
        value = int(ts)
        if value > 10_000_000_000:
            value //= 1000
        return value
    except Exception:
        return 0


def _find_plain_thumbnail(
    db: WeChatDB,
    username: str,
    local_id,
    create_time,
) -> Path | None:
    """查找微信已生成的明文聊天缩略图，不需要图片 AES 密钥。"""
    ts = _normalize_timestamp(create_time)
    if not ts or local_id in (None, ""):
        return None

    chat_md5 = hashlib.md5(username.encode("utf-8")).hexdigest()
    month = datetime.fromtimestamp(ts).strftime("%Y-%m")
    thumb_dir = (
        Path(db.account_dir)
        / "cache"
        / month
        / "Message"
        / chat_md5
        / "Thumb"
    )
    if not thumb_dir.exists():
        return None

    exact = thumb_dir / f"{local_id}_{ts}_thumb.jpg"
    if exact.exists():
        return exact

    # create_time 在部分表中精度/值会略有差异，按 local_id 兜底。
    prefix = f"{local_id}_"
    try:
        hits = [
            p for p in thumb_dir.iterdir()
            if p.is_file() and p.name.startswith(prefix)
        ]
    except OSError:
        return None
    if not hits:
        return None
    try:
        return max(hits, key=lambda p: p.stat().st_mtime)
    except OSError:
        return hits[0]


def _filename_key(name: str) -> str:
    return unicodedata.normalize("NFC", name or "").strip().casefold()


def _filename_loose_key(name: str) -> str:
    """忽略 Windows 重名下载产生的 (1)/(2) 后缀后匹配。"""
    name = unicodedata.normalize("NFC", name or "").strip()
    p = Path(name)
    stem = re.sub(r"\s*[\(（]\d+[\)）]\s*$", "", p.stem)
    return (stem + p.suffix).casefold()


def _index_local_files(db: WeChatDB) -> dict:
    """索引微信可能使用的文件缓存目录；同时建立严格/宽松文件名索引。"""
    roots = [
        Path(db.account_dir) / "msg" / "file",
        Path(db.account_dir) / "FileStorage" / "File",
        Path(db.account_dir) / "file",
    ]
    # 老版本/迁移目录可能还保留 MsgAttach。仅在目录存在时索引。
    msg_attach = Path(db.account_dir) / "FileStorage" / "MsgAttach"
    if msg_attach.exists():
        roots.append(msg_attach)

    exact: dict[str, list[Path]] = {}
    loose: dict[str, list[Path]] = {}
    seen = set()

    for base in roots:
        if not base.exists():
            continue
        try:
            iterator = base.rglob("*")
            for p in iterator:
                if not p.is_file():
                    continue
                try:
                    rp = str(p.resolve())
                except OSError:
                    rp = str(p)
                if rp in seen:
                    continue
                seen.add(rp)
                exact.setdefault(_filename_key(p.name), []).append(p)
                loose.setdefault(_filename_loose_key(p.name), []).append(p)
        except OSError:
            continue

    return {
        "exact": exact,
        "loose": loose,
        "count": len(seen),
        "roots": [str(p) for p in roots if p.exists()],
    }


def _pick_file_candidate(candidates: list[Path], create_time) -> Path | None:
    if not candidates:
        return None
    month = ""
    try:
        value = _normalize_timestamp(create_time)
        if value:
            month = datetime.fromtimestamp(value).strftime("%Y-%m")
    except Exception:
        pass

    if month:
        month_hits = [p for p in candidates if month in p.parts]
        if month_hits:
            candidates = month_hits

    try:
        return max(candidates, key=lambda p: p.stat().st_mtime)
    except OSError:
        return candidates[0]


def _relative_media_path(chat_dir: Path, path: Path) -> str:
    return path.resolve().relative_to(chat_dir.resolve()).as_posix()




def _ensure_cfg_dword(db: WeChatDB):
    """keys.json 命中时上游不会再提取 cfgDword / image_digest；媒体导出时主动补取一次。"""
    current = getattr(db, "cfg_dword", None)
    digest = getattr(db, "image_digest", None)
    if current and digest:
        return current, None
    try:
        if not digest:
            try:
                from wechatauto.db import extract_image_key_seed
                find_pids = getattr(db, "_find_weixin_pids", None)
                pids = find_pids() if callable(find_pids) else []
                for pid in pids:
                    seed = extract_image_key_seed(pid)
                    if seed:
                        s_cfg, s_dig = seed
                        if s_cfg and not getattr(db, "cfg_dword", None):
                            db.cfg_dword = s_cfg
                        if s_dig and not getattr(db, "image_digest", None):
                            db.image_digest = s_dig
                        if getattr(db, "cfg_dword", None) or getattr(db, "image_digest", None):
                            break
            except Exception:
                pass
        if getattr(db, "cfg_dword", None) and getattr(db, "image_digest", None):
            return db.cfg_dword, None

        if not getattr(db, "cfg_dword", None):
            auto = db.extract_master_key()
            if auto:
                master, cfg_dword, _wxid = auto
                if master:
                    db.master_key = master
                if cfg_dword:
                    db.cfg_dword = cfg_dword
                    return cfg_dword, None
            elif getattr(db, "image_digest", None):
                return None, None
            else:
                return None, "未能从当前微信进程提取 cfgDword / image_digest"
        return getattr(db, "cfg_dword", None), None
    except Exception as exc:
        if getattr(db, "cfg_dword", None) or getattr(db, "image_digest", None):
            return getattr(db, "cfg_dword", None), None
        return None, f"{type(exc).__name__}: {exc}"


def _persist_image_key_safe(md: MediaDownloader, aes_key: str, xor_key=None):
    """安全写入一次性沙箱内的图片密钥缓存，兼容单/双参上游签名。"""
    persist = getattr(md, "_persist_key", None)
    if not callable(persist):
        return
    try:
        if xor_key is not None:
            try:
                persist(aes_key, xor_key)
                return
            except TypeError:
                pass
        persist(aes_key)
    except Exception:
        pass


def _detect_image_keys_fast(md: MediaDownloader):
    """尽量快速获取图片 AES/XOR 密钥，不进入上游 120 秒监控等待。"""
    try:
        templates = md._collect_templates()
        xor_key = md._get_xor_key(templates)
        if xor_key is None:
            dat = md._dbg_last_dat()
            xor_key = md._derive_xor_key(dat) if dat else 0x88

        derived = md._derive_cfg_key()
        if derived:
            derived_xor = derived[1] if len(derived) > 1 and derived[1] is not None else None
            resolved_xor = derived_xor or xor_key
            _persist_image_key_safe(md, derived[0], resolved_xor)
            return derived[0], resolved_xor

        aes_key = None
        image_key = getattr(md, "_image_key", None)
        if image_key and md._validate_key(image_key):
            aes_key = image_key
        if not aes_key:
            aes_key = md._load_persisted_key()
        if not aes_key:
            aes_key = md._scan_aes_key(monitor=False)
            if aes_key:
                _persist_image_key_safe(md, aes_key, xor_key)
        if not aes_key:
            return None
        return aes_key, xor_key
    except Exception:
        return None




def _wxgf_extract_units(buf: bytes):
    starts = []
    i = 4
    n = len(buf)
    while i < n - 3:
        if buf[i:i + 4] == b"\x00\x00\x00\x01":
            starts.append((i, 4))
            i += 4
            continue
        if buf[i:i + 3] == b"\x00\x00\x01":
            starts.append((i, 3))
            i += 3
            continue
        i += 1

    units = []
    for k, (start, prefix_len) in enumerate(starts):
        end = starts[k + 1][0] if k + 1 < len(starts) else n
        payload = buf[start + prefix_len:end]
        if len(payload) < 2:
            continue
        if payload[0] & 0x80:
            continue
        units.append(payload)
    return units


def _wxgf_nal_type(unit: bytes) -> int:
    return (unit[0] >> 1) & 0x3F if len(unit) >= 2 else -1


def _wxgf_merge_units(units) -> bytes:
    return b"".join(b"\x00\x00\x00\x01" + u for u in units if len(u) >= 2)


def _wxgf_candidates(buf: bytes):
    units = _wxgf_extract_units(buf)
    candidates = []

    def add(name, data):
        if not data or len(data) < 100:
            return
        if any(existing == data for _, existing in candidates):
            return
        candidates.append((name, data))

    vps_starts = [i for i, u in enumerate(units) if _wxgf_nal_type(u) == 32]
    groups = []
    for gi, start in enumerate(vps_starts):
        end = vps_starts[gi + 1] if gi + 1 < len(vps_starts) else len(units)
        group_units = units[start:end]
        if not group_units:
            continue
        if not any(_wxgf_nal_type(u) in {1, 19, 20} for u in group_units):
            continue
        merged = _wxgf_merge_units(group_units)
        groups.append((gi, merged))

    groups.sort(key=lambda x: len(x[1]), reverse=True)
    for gi, data in groups:
        add(f"group_{gi}", data)

    add("scan_all_nalus", _wxgf_merge_units(units))
    add("raw_skip4", buf[4:])
    return candidates


def _subprocess_no_window():
    if os.name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
    startupinfo.wShowWindow = 0
    return {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
        "startupinfo": startupinfo,
    }


def _jpeg_quality_score(path: Path):
    try:
        with Image.open(path) as im:
            im.load()
            rgb = im.convert("RGB")
            rgb.thumbnail((256, 256))
            stat = ImageStat.Stat(rgb)
            contrast = sum(stat.stddev) / 3.0
            gray = rgb.convert("L")
            hist = gray.histogram()
            total = max(1, sum(hist))
            near_white = sum(hist[250:256]) / total
            near_black = sum(hist[0:6]) / total
            uniform = max(near_white, near_black)
            blank = contrast < 2.0 and uniform > 0.985
            score = contrast + (1.0 - uniform) * 50.0
            return score, blank
    except Exception:
        return -1.0, True


def _wxgf_to_jpg_robust(data: bytes):
    if data[:4] != b"wxgf":
        return None

    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None

    best = None
    best_score = -1.0

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        for idx, (_name, candidate) in enumerate(_wxgf_candidates(data)):
            src = td_path / f"in_{idx}.hevc"
            dst = td_path / f"out_{idx}.jpg"
            try:
                src.write_bytes(candidate)
                r = subprocess.run(
                    [
                        exe, "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "hevc", "-i", str(src),
                        "-vframes", "1", "-q:v", "2",
                        "-f", "image2", str(dst),
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=30,
                    **_subprocess_no_window(),
                )
            except Exception:
                continue

            if r.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
                continue

            score, blank = _jpeg_quality_score(dst)
            if blank:
                continue

            try:
                jpg = dst.read_bytes()
            except OSError:
                continue

            if jpg[:3] != b"\xff\xd8\xff":
                continue

            if score > best_score:
                best_score = score
                best = jpg

    return best



def _write_image_from_row(
    db: WeChatDB,
    md: MediaDownloader,
    row: dict,
    username: str,
    image_index: dict[str, Path],
    image_dir: Path,
    image_keys,
):
    """优先导出原图；无法解密时回退微信明文缩略图。"""
    local_id = row.get("local_id")

    # 微信 4.x .dat 文件名通常不是 XML md5，优先从 message_resource.db 解析 fileHash。
    file_hash = _resource_image_hash(db, username, local_id)
    if not file_hash:
        file_hash = _extract_media_md5(row)

    dat_path = None
    variant = "original"
    if file_hash:
        # 顺序：高清/原图 _h.dat → 普通压缩图 .dat → 加密缩略图 _t.dat。
        # wechatauto 1.2.4.2/1.2.4.3 已确认 _h.dat 是更高质量来源。
        for suffix, var in (
            ("_h.dat", "high"),
            (".dat", "original"),
            ("_t.dat", "thumbnail-dat"),
        ):
            candidate = image_index.get((file_hash + suffix).lower())
            if candidate is not None:
                dat_path = candidate
                variant = var
                break

    # 找到了 .dat 且有密钥/旧格式可解，就优先输出它。
    dat_reason = None
    if dat_path is not None:
        seq = row.get("sort_seq") or local_id or "image"
        lid = local_id or "0"
        suffix = (
            "_thumb"
            if variant.startswith("thumbnail")
            else "_high" if variant == "high" else ""
        )
        if image_dir.is_dir():
            for cand_ext in (".jpg", ".jpeg", ".png", ".gif", ".webp"):
                cand = image_dir / f"{seq}_{lid}{suffix}{cand_ext}"
                try:
                    if cand.is_file() and cand.stat().st_size > 0:
                        _ensure_writable(cand)
                        return {
                            "kind": "image",
                            "path": str(cand),
                            "variant": variant,
                            "previewable": True,
                        }, None
                except OSError:
                    pass

        aes_key = image_keys[0] if image_keys else None
        xor_key = image_keys[1] if image_keys else None

        try:
            with dat_path.open("rb") as fh:
                magic = fh.read(6)
        except OSError as exc:
            magic = b""
            dat_reason = f"图片缓存读取失败：{exc}"

        if not dat_reason:
            if magic == b"\x07\x08\x56\x32\x08\x07" and not image_keys:
                dat_reason = "V2 图片缺少解密密钥（请在微信里点开任意一张原图后重试导出）"
            else:
                try:
                    data = md.decrypt_image(
                        str(dat_path),
                        aes_key=aes_key,
                        xor_key=xor_key,
                    )
                except Exception as exc:
                    dat_reason = f"图片解密失败：{type(exc).__name__}: {exc}"
                else:
                    if data[:3] == b"\xff\xd8\xff":
                        ext = ".jpg"
                    elif data[:4] == b"\x89PNG":
                        ext = ".png"
                    elif data[:3] == b"GIF":
                        ext = ".gif"
                    elif data[:4] == b"RIFF":
                        ext = ".webp"
                    elif data[:4] == b"wxgf":
                        # 微信 4.x 的 wxgf/HEVC 图片直接取“第一帧”有时会得到纯白图。
                        # 优先使用微信自己已经生成的明文聊天缩略图，稳定性更高，
                        # 且足够用于 Markdown 直接预览；只有没有缩略图时才尝试 ffmpeg。
                        plain_thumb = _find_plain_thumbnail(
                            db,
                            username,
                            local_id,
                            row.get("create_time"),
                        )
                        if plain_thumb is not None:
                            image_dir.mkdir(parents=True, exist_ok=True)
                            seq = row.get("sort_seq") or local_id or "image"
                            lid = local_id or "0"
                            thumb_ext = plain_thumb.suffix.lower() if plain_thumb.suffix else ".jpg"
                            if thumb_ext not in {".jpg", ".jpeg", ".png", ".gif", ".webp"}:
                                thumb_ext = ".jpg"
                            out = image_dir / f"{seq}_{lid}_thumb{thumb_ext}"
                            try:
                                _safe_copy_media_file(plain_thumb, out)
                            except OSError as exc:
                                dat_reason = f"wxgf 缩略图复制失败：{exc}"
                            else:
                                return {
                                    "kind": "image",
                                    "path": str(out),
                                    "variant": "thumbnail-cache",
                                    "wxgf_fallback": True,
                                    "previewable": True,
                                }, None
                        try:
                            jpg = _wxgf_to_jpg_robust(data)
                        except Exception:
                            jpg = None
                        if jpg is not None:
                            data = jpg
                            ext = ".jpg"
                        else:
                            ext = ".wxgf"
                    else:
                        ext = ".img"

                    image_dir.mkdir(parents=True, exist_ok=True)
                    seq = row.get("sort_seq") or local_id or "image"
                    lid = local_id or "0"
                    suffix = (
                        "_thumb"
                        if variant.startswith("thumbnail")
                        else "_high" if variant == "high" else ""
                    )
                    out = image_dir / f"{seq}_{lid}{suffix}{ext}"
                    try:
                        _ensure_writable(out)
                        out.write_bytes(data)
                    except OSError as exc:
                        dat_reason = f"图片写入失败：{exc}"
                    else:
                        return {
                            "kind": "image",
                            "path": str(out),
                            "variant": variant,
                            "previewable": ext.lower()
                            in {".jpg", ".jpeg", ".png", ".gif", ".webp"},
                        }, None

    # 关键兜底：微信聊天缩略图缓存本身是明文 JPEG，不需要图片 AES 密钥。
    thumb = _find_plain_thumbnail(
        db,
        username,
        local_id,
        row.get("create_time"),
    )
    if thumb is not None:
        image_dir.mkdir(parents=True, exist_ok=True)
        seq = row.get("sort_seq") or local_id or "image"
        lid = local_id or "0"
        ext = thumb.suffix.lower() if thumb.suffix else ".jpg"
        if ext not in {".jpg", ".jpeg", ".png", ".gif", ".webp"}:
            ext = ".jpg"
        out = image_dir / f"{seq}_{lid}_thumb{ext}"
        try:
            _safe_copy_media_file(thumb, out)
        except OSError as exc:
            return None, f"缩略图复制失败：{exc}"
        return {
            "kind": "image",
            "path": str(out),
            "variant": "thumbnail-cache",
            "previewable": True,
        }, None

    if not file_hash:
        return None, "未从 message_resource/消息字段解析到图片 fileHash，且无明文缩略图"
    if dat_path is None:
        return None, "已解析图片 fileHash，但本机 attach 目录没有对应 .dat，且无明文缩略图"
    return None, dat_reason or "图片缓存存在但无法导出"



def _file_name_candidates(
    md: MediaDownloader,
    row: dict,
    parsed_content: str,
) -> list[str]:
    """同时使用 appmsg 标题和 message_resource 文件名，避免单一路径误判。"""
    names = []

    if parsed_content.startswith("[文件]"):
        title = parsed_content[len("[文件]"):].strip()
        if title:
            names.append(safe_file_name(title, "file"))

    media_row = {"server_id": row.get("server_id")}
    try:
        resource_name = md._file_name(media_row)
    except Exception:
        resource_name = None
    if resource_name:
        resource_name = safe_file_name(resource_name, "file")
        if resource_name not in names:
            names.append(resource_name)

    return names


def _copy_file_from_row(
    md: MediaDownloader,
    row: dict,
    parsed_content: str,
    file_index: dict,
    file_dir: Path,
):
    names = _file_name_candidates(md, row, parsed_content)
    if not names:
        return None, "未从文件消息中解析到文件名"

    exact = file_index.get("exact", {})
    loose = file_index.get("loose", {})
    src = None
    matched_name = None

    # 先严格匹配；再兼容 Windows 下载重名时自动变成 xxx(1).ext。
    for name in names:
        candidates = exact.get(_filename_key(name), [])
        src = _pick_file_candidate(candidates, row.get("create_time"))
        if src is not None:
            matched_name = name
            break

    if src is None:
        for name in names:
            candidates = loose.get(_filename_loose_key(name), [])
            src = _pick_file_candidate(candidates, row.get("create_time"))
            if src is not None:
                matched_name = src.name
                break

    if src is None:
        shown = " / ".join(names)
        roots = file_index.get("roots", [])
        if not roots:
            return None, f"没有找到微信本地文件缓存目录；消息文件名：{shown}"
        return None, f"缓存目录中未匹配到文件：{shown}"

    file_dir.mkdir(parents=True, exist_ok=True)
    seq = row.get("sort_seq") or row.get("local_id") or "file"
    lid = row.get("local_id") or "0"
    out_name = safe_file_name(src.name or matched_name or names[0], "file")
    out = file_dir / f"{seq}_{lid}_{out_name}"

    try:
        src_size = src.stat().st_size
        if out.exists() and out.stat().st_size != src_size:
            out = file_dir / f"{seq}_{lid}_{src_size}_{out_name}"
        _safe_copy_media_file(src, out)
    except OSError as exc:
        return None, f"文件复制失败：{exc}"

    return {
        "kind": "file",
        "path": str(out),
        "name": src.name or matched_name or names[0],
        "previewable": False,
    }, None


def _voice_transcript(row: dict) -> str:
    """读取微信本机已存在的语音转文字。

    微信 4.x 不同小版本/消息形态可能把转写放在 message_content、
    source、compress_content 或 packed_info_data 中，因此这里统一扫描。
    """
    values = (
        row.get("message_content"),
        row.get("source"),
        row.get("compress_content"),
        row.get("packed_info_data"),
    )

    for value in values:
        if value in (None, b"", ""):
            continue

        candidates = []
        decoded = decode_blob(value)
        if decoded:
            candidates.append(decoded)
            unescaped = html.unescape(decoded)
            if unescaped != decoded:
                candidates.append(unescaped)

        if isinstance(value, (bytes, bytearray, memoryview)):
            raw_text = bytes(value).decode("utf-8", errors="ignore").replace("\x00", "")
            if raw_text and raw_text not in candidates:
                candidates.append(raw_text)

        for text_value in candidates:
            if not text_value:
                continue

            # 标准 XML: <voicetrans transtext="..." ... />
            if "voicetrans" in text_value.lower():
                root = xml_root(text_value)
                if root is None:
                    try:
                        root = ET.fromstring(f"<root>{text_value}</root>")
                    except Exception:
                        root = None
                if root is not None:
                    node = root.find(".//voicetrans")
                    if node is not None:
                        transcript = clean_text(
                            node.get("transtext")
                            or node.get("text")
                            or node.text
                            or ""
                        )
                        if transcript:
                            return transcript

            patterns = (
                r'transtext\s*=\s*["\'](.*?)["\']',
                r'"transtext"\s*:\s*"((?:\\.|[^"])*)"',
                r"'transtext'\s*:\s*'((?:\\.|[^'])*)'",
                r'voice[_-]?trans(?:cript|text)\s*[:=]\s*["\'](.*?)["\']',
            )
            for pattern in patterns:
                hit = re.search(pattern, text_value, re.I | re.S)
                if not hit:
                    continue
                transcript = hit.group(1)
                if "\\u" in transcript or "\\x" in transcript or "\\n" in transcript or '\\"' in transcript:
                    try:
                        transcript = re.sub(
                            r"\\u([0-9a-fA-F]{4})",
                            lambda m: chr(int(m.group(1), 16)),
                            transcript,
                        ).replace('\\"', '"').replace("\\'", "'").replace("\\n", "\n")
                    except Exception:
                        pass
                transcript = clean_text(transcript)
                if transcript:
                    return transcript

    return ""


class _VoiceDBSession:
    """Cache opened media_*.db connections, Name2Id mappings, and VoiceInfo schemas."""

    def __init__(self, db: WeChatDB):
        self.db = db
        self._entries: list[dict] = []
        self._chat_ids: dict[tuple[str, str], int | None] = {}
        self._init_entries()

    def _init_entries(self):
        for item in getattr(self.db, "_db_files", []) or []:
            if len(item) < 2:
                continue
            rel, path = item[0], item[1]
            if not Path(path).name.lower().startswith("media_"):
                continue
            try:
                conn = self.db._open(rel)
            except Exception:
                continue
            try:
                has_name = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='Name2Id'"
                ).fetchone()
                has_voice = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='VoiceInfo'"
                ).fetchone()
                if not has_name or not has_voice:
                    conn.close()
                    continue
                cols = table_columns(conn, "VoiceInfo")
                self._entries.append({
                    "rel": rel,
                    "conn": conn,
                    "cols": cols,
                })
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass

    def _chat_id(self, entry: dict, username: str) -> int | None:
        key = (entry["rel"], username)
        if key not in self._chat_ids:
            try:
                cid = entry["conn"].execute(
                    "SELECT rowid FROM Name2Id WHERE user_name=? LIMIT 1",
                    (username,),
                ).fetchone()
                self._chat_ids[key] = cid[0] if cid else None
            except Exception:
                self._chat_ids[key] = None
        return self._chat_ids[key]

    def fetch_voice_data(self, username: str, row: dict):
        server_id = row.get("server_id")
        local_id = row.get("local_id")
        create_time = _normalize_timestamp(row.get("create_time"))

        for entry in self._entries:
            chat_id = self._chat_id(entry, username)
            if not chat_id:
                continue
            cols = entry["cols"]
            attempts = []
            if server_id not in (None, "") and "svr_id" in cols:
                attempts.append(("chat_name_id=? AND svr_id=?", [chat_id, server_id]))
            if local_id not in (None, "") and "local_id" in cols:
                attempts.append(("chat_name_id=? AND local_id=?", [chat_id, local_id]))
            if create_time and "create_time" in cols:
                attempts.append(("chat_name_id=? AND create_time=?", [chat_id, create_time]))
            for where, params in attempts:
                try:
                    found = entry["conn"].execute(
                        f"SELECT voice_data FROM VoiceInfo WHERE {where} "
                        "AND voice_data IS NOT NULL LIMIT 1",
                        params,
                    ).fetchone()
                    if found and found[0]:
                        return bytes(found[0]), None
                except Exception:
                    continue
        return None, "media_*.db 中没有匹配到 VoiceInfo.voice_data"

    def close(self):
        for entry in self._entries:
            try:
                entry["conn"].close()
            except Exception:
                pass
        self._entries.clear()
        self._chat_ids.clear()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def _voice_data_from_row(
    db: WeChatDB,
    username: str,
    row: dict,
    voice_session: _VoiceDBSession | None = None,
):
    if voice_session is not None:
        return voice_session.fetch_voice_data(username, row)
    with _VoiceDBSession(db) as session:
        return session.fetch_voice_data(username, row)


def _runtime_resource(*parts) -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base = Path(sys._MEIPASS)
    else:
        base = Path(__file__).resolve().parent
    return base.joinpath(*parts)


def _find_rust_silk() -> Path | None:
    candidates = [
        _runtime_resource("tools", "rust-silk.exe"),
        Path(__file__).resolve().parent / "tools" / "rust-silk.exe",
        _persistent_app_data_dir() / "tools" / "rust-silk.exe",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    found = shutil.which("rust-silk")
    return Path(found) if found else None


def rust_silk_status():
    exe = _find_rust_silk()
    if exe is None:
        return False, "未找到 rust-silk 语音解码器"
    return True, str(exe)


def install_rust_silk(progress=None):
    """从官方 Release 下载固定版本 rust-silk，并校验压缩包 SHA-256。"""
    def log(message):
        if progress:
            progress(message)

    if os.name != "nt":
        raise RuntimeError("rust-silk 自动安装目前只支持 Windows")

    existing = _find_rust_silk()
    if existing is not None:
        log(f"rust-silk 已存在：{existing}")
        return str(existing)

    target = _persistent_app_data_dir() / "tools" / "rust-silk.exe"
    target.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="wechat-chat-export-rust-silk-") as td:
        td = Path(td)
        archive = td / "rust-silk.zip"
        extracted = td / "rust-silk.exe"

        log("正在从官方 GitHub Release 下载 rust-silk v0.1.3…")
        request = urllib.request.Request(
            RUST_SILK_URL,
            headers={"User-Agent": f"WeChat-Chat-Export-for-LLM/{APP_VERSION}"},
        )
        with urllib.request.urlopen(request, timeout=60) as response, archive.open("wb") as f:
            shutil.copyfileobj(response, f)

        actual = _sha256_file(archive).lower()
        if actual != RUST_SILK_ZIP_SHA256:
            raise RuntimeError(
                "rust-silk SHA-256 校验失败。"
                f"期望 {RUST_SILK_ZIP_SHA256}，实际 {actual}"
            )
        log("rust-silk 下载完成，SHA-256 校验通过。")

        with zipfile.ZipFile(archive, "r") as zf:
            member = next(
                (
                    name for name in zf.namelist()
                    if Path(name).name.lower() == "rust-silk.exe"
                ),
                None,
            )
            if member is None:
                raise RuntimeError("下载包里没有找到 rust-silk.exe")
            with zf.open(member) as src, extracted.open("wb") as dst:
                shutil.copyfileobj(src, dst)

        temp_target = target.with_suffix(".exe.tmp")
        shutil.copy2(extracted, temp_target)
        os.replace(temp_target, target)

    log(f"rust-silk 已安装：{target}")
    return str(target)


def _decode_silk_to_wav(silk_path: Path, wav_path: Path):
    exe = _find_rust_silk()
    if exe is None:
        return False, "未找到 rust-silk 解码器；已保留原始 SILK"
    try:
        result = subprocess.run(
            [
                str(exe), "decode",
                "-i", str(silk_path),
                "-o", str(wav_path),
                "--tolerant", "skip",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
            **_subprocess_no_window(),
        )
    except Exception as exc:
        return False, f"rust-silk 启动失败：{type(exc).__name__}: {exc}"
    if result.returncode == 0 and wav_path.exists() and wav_path.stat().st_size > 44:
        return True, None
    err = result.stderr.decode("utf-8", "ignore").strip()
    return False, f"SILK→WAV 失败：{err[:300] or '未知错误'}"


def _convert_audio_to_wav(src_path: Path, dst_wav: Path) -> tuple[bool, str | None]:
    """Convert non-WAV manual audio (e.g. MP3/M4A/OGG) to 16kHz mono PCM WAV for ASR."""
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:
        return False, f"未找到 ffmpeg 转换器：{exc}"
    try:
        result = subprocess.run(
            [
                exe, "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(src_path),
                "-ar", "16000", "-ac", "1", "-f", "wav", str(dst_wav),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
            **_subprocess_no_window(),
        )
    except Exception as exc:
        return False, f"音频转 WAV 失败：{type(exc).__name__}: {exc}"
    if result.returncode == 0 and dst_wav.is_file() and dst_wav.stat().st_size > 44:
        return True, None
    err = result.stderr.decode("utf-8", "ignore").strip()
    return False, f"音频转 WAV 失败：{err[:300] or '未知错误'}"


def _write_voice_from_row(
    db,
    row,
    username,
    voice_dir: Path,
    *,
    voice_session: _VoiceDBSession | None = None,
    defer_decode: bool = False,
):
    data, reason = _voice_data_from_row(db, username, row, voice_session=voice_session)
    transcript = _voice_transcript(row)
    if not data:
        return None, reason, transcript

    voice_dir.mkdir(parents=True, exist_ok=True)
    seq = row.get("sort_seq") or row.get("local_id") or "voice"
    lid = row.get("local_id") or "0"
    silk_path = voice_dir / f"{seq}_{lid}.silk"
    wav_path = voice_dir / f"{seq}_{lid}.wav"
    voice_sha256 = hashlib.sha256(data).hexdigest()

    # If a valid decoded WAV already exists (e.g. re-running full export), reuse it directly.
    if wav_path.is_file() and wav_path.stat().st_size > 44:
        _ensure_writable(wav_path)
        media = {
            "kind": "voice",
            "path": str(wav_path),
            "silk_path": None,
            "format": "wav",
            "decoded": True,
            "transcript": transcript,
            "voice_sha256": voice_sha256,
            "previewable": False,
        }
        return media, None, transcript

    try:
        _ensure_writable(silk_path)
        silk_path.write_bytes(data)
    except OSError as exc:
        return None, f"写入 SILK 失败：{exc}", transcript

    if defer_decode:
        media = {
            "kind": "voice",
            "path": str(silk_path),
            "silk_path": str(silk_path),
            "wav_target": str(wav_path),
            "format": "silk",
            "decoded": False,
            "transcript": transcript,
            "voice_sha256": voice_sha256,
            "previewable": False,
        }
        return media, None, transcript

    decoded, decode_reason = _decode_silk_to_wav(silk_path, wav_path)

    # 对普通用户只保留可直接播放的 WAV。
    # SILK 仅在 WAV 解码失败时作为兜底保留。
    if decoded:
        try:
            silk_path.unlink(missing_ok=True)
        except OSError:
            pass

    media = {
        "kind": "voice",
        "path": str(wav_path if decoded else silk_path),
        "silk_path": None if decoded else str(silk_path),
        "format": "wav" if decoded else "silk",
        "decoded": decoded,
        "transcript": transcript,
        "voice_sha256": voice_sha256,
        "previewable": False,
    }
    return media, decode_reason, transcript



SENSEVOICE_MODEL_URL = asr_engine.ASR_MODELS["sensevoice"]["url"]
SENSEVOICE_MODEL_SHA256 = asr_engine.ASR_MODELS["sensevoice"]["sha256_map"]["model.int8.onnx"]


def _persistent_app_data_dir() -> Path:
    return asr_engine.persistent_app_data_dir()


def _persistent_sensevoice_dir() -> Path:
    return asr_engine.persistent_asr_model_dir("sensevoice")


def _persistent_asr_cache_path() -> Path:
    return asr_engine.persistent_asr_cache_path()


def _find_sensevoice_model():
    """Backward-compatible lookup for legacy callers/tests."""
    model_dir = asr_engine.find_asr_model("sensevoice", runtime_resource_fn=_runtime_resource)
    if model_dir is None:
        return None, None
    return model_dir / "model.int8.onnx", model_dir / "tokens.txt"


def _local_asr_runtime_status():
    return asr_engine.local_asr_runtime_status()


def local_asr_status(model_id: str | None = None, gpu_engine_dir: str | None = None):
    """供 GUI/CLI 在开始导出前检查本地语音识别。"""
    return asr_engine.local_asr_status(
        model_id,
        runtime_resource_fn=_runtime_resource,
        gpu_engine_dir=gpu_engine_dir,
    )


def _sha256_file(path: Path) -> str:
    return asr_engine._sha256_file(path)


def install_local_asr_model(model_id: str | None = None, progress=None):
    """显式下载并安装指定本地 ASR 模型。不会上传聊天内容。"""
    return asr_engine.install_local_asr_model(
        model_id,
        progress=progress,
        app_version=APP_VERSION,
        runtime_resource_fn=_runtime_resource,
    )


def _create_local_asr_recognizer(
    model_id: str | None = None,
    hotwords: str = "",
    num_threads: int | None = None,
    gpu_engine_dir: str | None = None,
):
    return asr_engine.create_local_asr_recognizer(
        model_id,
        hotwords=hotwords,
        num_threads=num_threads,
        runtime_resource_fn=_runtime_resource,
        gpu_engine_dir=gpu_engine_dir,
    )


def _asr_result_text(result) -> str:
    return asr_engine._asr_result_text(result)


def _transcribe_wav_local(recognizer, wav_path: Path):
    if hasattr(recognizer, "transcribe_wav"):
        return recognizer.transcribe_wav(wav_path)
    return asr_engine.LocalASRRecognizer("custom", recognizer).transcribe_wav(wav_path)


def _estimate_wav_duration_sec(wav_path: Path) -> float:
    try:
        with wave.open(str(wav_path), "rb") as w:
            sr = w.getframerate()
            frames = w.getnframes()
            if sr > 0 and frames >= 0:
                return frames / float(sr)
    except Exception:
        pass
    try:
        return wav_path.stat().st_size / 48000.0
    except OSError:
        return 0.0


def _build_gpu_asr_batches(uncached_items: list) -> list[list]:
    """Sort uncached voice items by duration and pack dynamic GPU batches."""
    if not uncached_items:
        return []

    def _cap_for_dur(dur: float) -> int:
        if dur <= 12.0:
            return 8
        if dur <= 28.0:
            return 4
        return 2

    scored = sorted(
        (
            (
                _estimate_wav_duration_sec(Path(item[2].get("asr_wav_path") or item[2]["path"])),
                idx,
                item,
            )
            for idx, item in enumerate(uncached_items)
        ),
        key=lambda x: (x[0], x[1]),
    )

    batches: list[list] = []
    cur_batch: list = []
    batch_min_dur = 0.0
    for dur, _idx, item in scored:
        cap = _cap_for_dur(dur)
        if not cur_batch:
            cur_batch = [item]
            batch_min_dur = dur
            continue
        if len(cur_batch) >= cap or dur > max(batch_min_dur * 1.8, batch_min_dur + 4.0):
            batches.append(cur_batch)
            cur_batch = [item]
            batch_min_dur = dur
        else:
            cur_batch.append(item)
    if cur_batch:
        batches.append(cur_batch)
    return batches


def _read_asr_cache_file(path: Path) -> dict:
    return asr_engine.read_asr_cache_file(path)


def _load_asr_cache(out_root: Path):
    return asr_engine.load_asr_cache(out_root)


def _save_asr_cache(path: Path, cache: dict):
    return asr_engine.save_asr_cache(path, cache)


def _finder_text(node, path: str) -> str:
    if node is None:
        return ""
    return clean_text(node.findtext(path) or "")


def _parse_finder_feed(text: str):
    """解析 appmsg type 51 / finderFeed，保留后续定位媒体所需字段。

    这里只做本地解析，不发起任何网络请求。
    """
    root = xml_root(text)
    if root is None:
        return None

    appmsg = root if root.tag == "appmsg" else root.find("appmsg")
    if appmsg is None:
        appmsg = root.find(".//appmsg")
    if appmsg is None:
        return None

    app_type = clean_text(appmsg.findtext("type") or "")
    finder = appmsg.find("finderFeed")
    if finder is None:
        finder = appmsg.find(".//finderFeed")
    if finder is None:
        return None

    media_items = []
    for media in finder.findall("./mediaList/media"):
        item = {
            "media_type": _finder_text(media, "mediaType"),
            "url": _finder_text(media, "url"),
            "thumb_url": _finder_text(media, "thumbUrl"),
            "cover_url": _finder_text(media, "coverUrl"),
            "full_cover_url": _finder_text(media, "fullCoverUrl"),
            "width": _finder_text(media, "width"),
            "height": _finder_text(media, "height"),
            "video_play_duration": _finder_text(media, "videoPlayDuration"),
        }
        item = {k: v for k, v in item.items() if v not in ("", None)}
        if item:
            media_items.append(item)

    mega = finder.find("megaVideo")
    result = {
        "appmsg_type": app_type or None,
        "object_id": _finder_text(finder, "objectId") or None,
        "object_nonce_id": _finder_text(finder, "objectNonceId") or None,
        "feed_type": _finder_text(finder, "feedType") or None,
        "nickname": _finder_text(finder, "nickname") or None,
        "username": _finder_text(finder, "username") or None,
        "avatar": _finder_text(finder, "avatar") or None,
        "desc": _finder_text(finder, "desc") or None,
        "media_count": _finder_text(finder, "mediaCount") or None,
        "media": media_items,
        "mega_video": {
            "object_id": _finder_text(mega, "objectId") or None,
            "object_nonce_id": _finder_text(mega, "objectNonceId") or None,
        } if mega is not None else None,
    }
    return result


def _finder_feed_from_row(row: dict):
    for value in (
        row.get("message_content"),
        row.get("compress_content"),
        row.get("source"),
    ):
        text = decode_blob(value)
        if not text or "finderFeed" not in text:
            continue
        parsed = _parse_finder_feed(text)
        if parsed:
            return parsed
    return None


def _add_video_id(out: list[str], value):
    if value is None:
        return
    value = str(value).strip().lower()
    if re.fullmatch(r"[0-9a-f]{32}", value) and value not in out:
        out.append(value)


def _collect_video_ids(row: dict, finder_feed=None) -> list[str]:
    """收集可能对应本机视频文件名的标识，按可靠程度排序。"""
    ids: list[str] = []

    # 视频号 media URL 中常见 m=<32hex> / md5=<32hex>。
    if finder_feed:
        for media in finder_feed.get("media") or []:
            for key in ("url", "thumb_url", "cover_url", "full_cover_url"):
                value = media.get(key)
                if not value:
                    continue
                for hit in re.finditer(
                    r"(?i)(?:[?&](?:m|md5)=)([0-9a-f]{32})(?:[&#]|$)",
                    str(value),
                ):
                    _add_video_id(ids, hit.group(1))

                # 有些链接/路径直接以 hash 作为文件名。
                path_part = str(value).split("?", 1)[0].replace("\\", "/")
                stem = Path(path_part.rsplit("/", 1)[-1]).stem
                if stem.lower().endswith("_raw"):
                    stem = stem[:-4]
                _add_video_id(ids, stem)

    # 普通视频 / packed_info 的现有逻辑扩展为“收集全部”，不再只取第一个。
    for value in (
        row.get("packed_info_data"),
        row.get("message_content"),
        row.get("compress_content"),
        row.get("source"),
    ):
        if value in (None, b"", ""):
            continue
        if isinstance(value, (bytes, bytearray, memoryview)):
            data = bytes(value)
            for hit in re.finditer(
                rb"(?<![0-9a-fA-F])([0-9a-fA-F]{32})(?![0-9a-fA-F])",
                data,
            ):
                _add_video_id(ids, hit.group(1).decode("ascii"))
        else:
            text = str(value)
            for hit in re.finditer(
                r"(?i)(?<![0-9a-f])([0-9a-f]{32})(?![0-9a-f])",
                text,
            ):
                _add_video_id(ids, hit.group(1))

    return ids


def _extract_video_id(row: dict) -> str:
    """向后兼容旧调用：返回第一个候选视频标识。"""
    ids = _collect_video_ids(row)
    return ids[0] if ids else ""

def _index_video_files(db: WeChatDB, username: str | None = None):
    """索引普通视频目录，并补充当前会话 attach/.../Video 目录。

    同时把 `<hash>_raw.mp4` 以 `<hash>` 作为别名加入索引。
    """
    account = Path(db.account_dir)
    roots = [
        account / "msg" / "video",
        account / "video",
        account / "FileStorage" / "Video",
    ]

    if username:
        chat_md5 = hashlib.md5(username.encode("utf-8")).hexdigest()
        chat_attach = account / "msg" / "attach" / chat_md5
        if chat_attach.exists():
            roots.append(chat_attach)

    allowed_exts = {
        ".mp4", ".mov", ".mkv", ".avi",
        ".flv", ".wmv", ".webm", ".m4v", ".3gp",
    }
    index: dict[str, list[Path]] = {}
    seen = set()

    for root in roots:
        if not root.exists():
            continue
        try:
            for p in root.rglob("*"):
                if not p.is_file() or p.suffix.lower() not in allowed_exts:
                    continue

                try:
                    unique = str(p.resolve())
                except OSError:
                    unique = str(p)
                if unique in seen:
                    continue
                seen.add(unique)

                stem = p.stem.casefold()
                keys = {stem}
                if stem.endswith("_raw"):
                    keys.add(stem[:-4])

                for hit in re.finditer(
                    r"(?i)(?<![0-9a-f])([0-9a-f]{32})(?![0-9a-f])",
                    stem,
                ):
                    keys.add(hit.group(1).lower())

                for key in keys:
                    if key:
                        index.setdefault(key, []).append(p)
        except OSError:
            continue

    return {
        "by_stem": index,
        "count": len(seen),
        "roots": [str(p) for p in roots if p.exists()],
    }

def _pick_video_candidate(candidates: list[Path], create_time) -> Path | None:
    if not candidates:
        return None

    unique = []
    seen = set()
    for p in candidates:
        key = str(p)
        if key not in seen:
            seen.add(key)
            unique.append(p)
    candidates = unique

    ts = _normalize_timestamp(create_time)
    if ts:
        month = datetime.fromtimestamp(ts).strftime("%Y-%m")
        month_hits = [p for p in candidates if month in p.parts]
        if month_hits:
            candidates = month_hits

    def score(path: Path):
        # 普通播放版优先于 _raw；同类时再取更大、更新的文件。
        regular = 0 if path.stem.casefold().endswith("_raw") else 1
        try:
            stat = path.stat()
            return regular, stat.st_size, stat.st_mtime
        except OSError:
            return regular, 0, 0

    try:
        return max(candidates, key=score)
    except Exception:
        return candidates[0]


def _write_video_from_row(
    row,
    video_index,
    video_dir: Path,
    finder_feed=None,
):
    ids = _collect_video_ids(row, finder_feed=finder_feed)
    src = None
    matched_id = None

    for vid in ids:
        candidates = video_index.get("by_stem", {}).get(vid.casefold(), [])
        src = _pick_video_candidate(candidates, row.get("create_time"))
        if src is not None:
            matched_id = vid
            break

    if src is None:
        if finder_feed:
            if ids:
                return None, (
                    "视频号信息已解析；当前本地只读导出无法获得与视频 URL "
                    "配对的解密信息，因此未导出视频本体。"
                    "不会自动联网下载或猜测缓存文件"
                    f"（候选标识：{' / '.join(ids[:3])}）"
                )
            return None, (
                "视频号信息已解析；当前本地只读导出无法获得可靠的视频资源标识"
                "及配对解密信息，因此未导出视频本体。"
                "不会自动联网下载或猜测缓存文件"
            )

        if ids:
            return None, f"本机没有找到视频缓存：{' / '.join(ids[:3])}"
        return None, "没有从消息中解析到视频标识"

    video_dir.mkdir(parents=True, exist_ok=True)
    seq = row.get("sort_seq") or row.get("local_id") or "video"
    lid = row.get("local_id") or "0"
    ext = src.suffix.lower() if src.suffix else ".mp4"
    out = video_dir / f"{seq}_{lid}{ext}"

    try:
        _safe_copy_media_file(src, out)
    except OSError as exc:
        return None, f"复制视频失败：{exc}"

    return {
        "kind": "video",
        "path": str(out),
        "format": ext.lstrip("."),
        "source": "finder_feed" if finder_feed else "video_message",
        "matched_id": matched_id,
        "source_variant": "raw" if src.stem.casefold().endswith("_raw") else "play",
        "previewable": False,
    }, None

def _relativize_media(chat_dir: Path, media: dict):
    for key in ("path", "silk_path"):
        value = media.get(key)
        if not value:
            continue
        try:
            media[key] = _relative_media_path(chat_dir, Path(value))
        except Exception:
            pass
    media["available"] = True
    return media


def _write_txt(
    parsed: list[dict],
    path: Path,
    is_group: bool,
    target_name: str,
    scope_note: str | None = None,
):
    _llm_write_txt(
        parsed,
        path,
        is_group,
        target_name,
        app_version=APP_VERSION,
        scope_note=scope_note,
    )


def _write_markdown(
    parsed: list[dict],
    path: Path,
    is_group: bool,
    target_name: str,
    scope_note: str | None = None,
):
    _llm_write_markdown(
        parsed,
        path,
        is_group,
        target_name,
        app_version=APP_VERSION,
        scope_note=scope_note,
    )


def _empty_media_stats() -> dict:
    return {
        "images_requested": 0, "images_exported": 0,
        "files_requested": 0, "files_exported": 0,
        "voices_requested": 0, "voices_exported": 0, "voices_decoded": 0,
        "voice_transcripts": 0,
        "voice_transcripts_native": 0,
        "voice_transcripts_local": 0,
        "voice_transcripts_cached": 0,
        "voice_transcripts_failed": 0,
        "videos_requested": 0, "videos_exported": 0,
    }


def _check_cancelled(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise ExportCancelledError("用户已取消导出。")


def _emit_pct(progress_pct, done: int, total: int):
    if progress_pct is None or total <= 0:
        return
    try:
        pct = max(0.0, min(100.0, (done * 100.0) / total))
        progress_pct(pct)
    except Exception:
        pass


def _rmtree_force(path: Path):
    """Recursively delete a directory tree, clearing Windows ReadOnly attributes first."""
    def _on_err(func, p, _exc_info):
        try:
            _ensure_writable(Path(p))
            func(p)
        except OSError:
            pass

    if path.exists():
        shutil.rmtree(path, onerror=_on_err)


def _cleanup_stale_full_export_artifacts(
    chat_dir: Path,
    *,
    keep_compact: bool,
    keep_ai_parts: bool,
    enabled_media_kinds: set[str],
    final_messages: list[dict],
    protected_paths: set[Path] | None = None,
) -> int:
    """Remove obsolete delta_*/range_*/full_*/merged/orphan media after a full overwrite succeeds."""
    removed = 0
    for child in list(chat_dir.iterdir()):
        name = child.name
        if child.is_dir():
            if name.startswith(("delta_", "range_", "full_")):
                try:
                    _rmtree_force(child)
                    removed += 1
                except OSError:
                    pass
        elif child.is_file():
            if name.startswith("chat_merged_") or (
                name.startswith("chat_full_for_llm") and "_part" in name and name.endswith(".txt")
            ):
                try:
                    _ensure_writable(child)
                    child.unlink()
                    removed += 1
                except OSError:
                    pass

    if not keep_ai_parts:
        parts_dir = chat_dir / "ai_parts"
        if parts_dir.is_dir():
            try:
                _rmtree_force(parts_dir)
                removed += 1
            except OSError:
                pass

    if not keep_compact:
        compact_p = chat_dir / "chat_full_for_llm_compact.txt"
        if compact_p.is_file():
            try:
                _ensure_writable(compact_p)
                compact_p.unlink()
                removed += 1
            except OSError:
                pass

    if enabled_media_kinds:
        referenced: set[Path] = set()
        for msg in final_messages:
            med = msg.get("media")
            if not isinstance(med, dict) or not med.get("available"):
                continue
            for key in ("path", "silk_path"):
                rel = med.get(key)
                if rel:
                    try:
                        referenced.add((chat_dir / Path(rel)).resolve())
                    except OSError:
                        pass
        if protected_paths:
            for p in protected_paths:
                try:
                    referenced.add(Path(p).resolve())
                except OSError:
                    pass

        kind_dirs = {
            "image": chat_dir / "media" / "images",
            "file": chat_dir / "media" / "files",
            "voice": chat_dir / "media" / "voices",
            "video": chat_dir / "media" / "videos",
        }
        for kind in enabled_media_kinds:
            mdir = kind_dirs.get(kind)
            if mdir is None or not mdir.is_dir():
                continue
            for item in list(mdir.iterdir()):
                if not item.is_file():
                    continue
                try:
                    if item.resolve() not in referenced:
                        _ensure_writable(item)
                        item.unlink()
                        removed += 1
                except OSError:
                    pass

    return removed


def _export_chat_impl(
    keyword: str | None = None,
    out_root="exports",
    progress=None,
    export_images=False,
    export_files=False,
    export_voices=False,
    export_videos=False,
    transcribe_voices=False,
    db_dir=None,
    workdir=None,
    db=None,
    contact=None,
    folder_name=None,
    index_cache=None,
    start_date=None,
    end_date=None,
    incremental=False,
    asr_model: str | None = None,
    asr_hotwords: str = "",
    retranscribe: bool = False,
    llm_compact: bool = False,
    split_chars: int = 0,
    cancel_event=None,
    progress_pct=None,
    overwrite_existing: bool = True,
    gpu_engine_dir: str | None = None,
    allow_repair_only_asr: bool = True,
    fallback_on_asr_startup_error: bool = False,
):
    def log(msg):
        if progress:
            progress(msg)

    if transcribe_voices:
        export_voices = True

    date_spec = parse_date_range(start_date, end_date)
    if asr_model:
        selected_asr_model = asr_engine.normalize_model_id(asr_model)
    else:
        selected_asr_model = asr_engine.default_asr_model(
            gpu_engine_dir=gpu_engine_dir,
            runtime_resource_fn=_runtime_resource,
        )
    norm_hotwords = asr_engine.normalize_hotwords(asr_hotwords)

    _check_cancelled(cancel_event)
    if db is None:
        if db_dir:
            db_dir = resolve_db_dir(db_dir)
            log(f"正在连接微信本地数据库…（指定目录：{db_dir}）")
        else:
            log("正在连接微信本地数据库…")
        db = WeChatDB(db_dir=db_dir, workdir=workdir)

    if contact is not None:
        username = contact["username"]
        target_name = contact.get("name") or username
    elif keyword:
        target = find_contact(db, keyword)
        username = target["username"]
        target_name = target.get("remark") or target.get("nick_name") or keyword
    else:
        raise ValueError("必须提供会话关键词或已解析的联系人。")
    is_group = username.endswith("@chatroom")
    log(f"已识别：{'群聊' if is_group else '私聊'} · {target_name}")
    log("正在读取消息…")

    out_root = Path(out_root)
    base_chat_dir = out_root / safe_folder_name(folder_name or target_name)

    existing_full_data: dict | None = None
    existing_map: dict[tuple, dict] = {}
    smart_diff_enabled = False
    if incremental:
        existing_full_data, existing_map = load_exported_message_inventory(
            base_chat_dir,
            include_deltas=(not overwrite_existing),
        )
        smart_diff_enabled = bool(existing_map)

    cache = index_cache if index_cache is not None else {}
    pre_asr_bundle_key = None
    pre_asr_cache_path = None
    pre_asr_cache: dict | None = None
    if smart_diff_enabled and transcribe_voices:
        pre_asr_bundle_key = ("asr_bundle", selected_asr_model, norm_hotwords, str(gpu_engine_dir or ""))
        if pre_asr_bundle_key in cache:
            _pre_rec, pre_asr_cache_path, pre_asr_cache = cache[pre_asr_bundle_key]
        else:
            pre_asr_cache_path, pre_asr_cache = _load_asr_cache(out_root)
            if index_cache is not None:
                cache[pre_asr_bundle_key] = (None, pre_asr_cache_path, pre_asr_cache)

    preloaded_image_index: dict[str, Path] | None = None

    # Smart diff for incremental mode when existing exports are present;
    # otherwise fall back to SQL pushdown via numeric sort_seq watermark.
    def _read_rows():
        nonlocal preloaded_image_index
        preloaded_image_index = None
        override = None
        diff_info = None
        wm_before = None
        if smart_diff_enabled:
            index_rows = load_row_index(db, username)
            if not index_rows:
                raise EmptyConversationError("没有读取到该会话的消息。")
            override = len(index_rows)
            wm_before = load_watermark(out_root, username, base_chat_dir=base_chat_dir)
            thumb_probe_state = {
                "loaded": False,
                "has_full_dat": False,
                "resource_rel": "",
                "resource_hashes": {},
            }

            def _can_upgrade_thumbnail_image(row: dict) -> bool:
                nonlocal preloaded_image_index
                if not thumb_probe_state["loaded"]:
                    thumb_probe_state["loaded"] = True
                    preloaded_image_index = _index_image_files(db, username)
                    has_full_dat = any(
                        name.endswith(".dat") and not name.endswith("_t.dat")
                        for name in preloaded_image_index
                    )
                    thumb_probe_state["has_full_dat"] = has_full_dat
                    if has_full_dat:
                        rel = _find_db_rel(db, "message_resource.db") or ""
                        thumb_probe_state["resource_rel"] = rel
                        if rel:
                            thumb_probe_state["resource_hashes"] = _load_resource_image_hashes(db, username)
                if not thumb_probe_state["has_full_dat"]:
                    return False
                lid = row.get("local_id")
                file_hash = ""
                if lid not in (None, ""):
                    try:
                        lid_int = int(lid)
                    except (TypeError, ValueError):
                        lid_int = None
                    if lid_int is not None:
                        file_hash = thumb_probe_state["resource_hashes"].get(lid_int, "")
                    if not file_hash and not thumb_probe_state["resource_rel"]:
                        file_hash = _resource_image_hash(db, username, lid)
                if not file_hash:
                    file_hash = _extract_media_md5(row)
                if not file_hash:
                    return False
                idx = preloaded_image_index or {}
                fh_low = file_hash.lower()
                return (f"{fh_low}_h.dat" in idx) or (f"{fh_low}.dat" in idx)

            retry_opts = (
                {
                    "images": bool(export_images),
                    "files": bool(export_files),
                    "voices": bool(export_voices),
                    "videos": bool(export_videos),
                    "transcribe": bool(transcribe_voices),
                    "retranscribe": bool(retranscribe),
                    "can_upgrade_thumbnail_image": (
                        _can_upgrade_thumbnail_image if export_images else None
                    ),
                    "is_voice_empty_cached": (
                        (lambda sha: asr_engine.lookup_asr_cache(pre_asr_cache, sha, selected_asr_model, norm_hotwords) == "")
                        if transcribe_voices and pre_asr_cache is not None
                        else None
                    ),
                    "is_voice_positive_cached": (
                        (lambda sha: bool(asr_engine.lookup_asr_cache(pre_asr_cache, sha, selected_asr_model, norm_hotwords)))
                        if transcribe_voices and pre_asr_cache is not None
                        else None
                    ),
                    "skip_asr_only_repair_when_no_new": not allow_repair_only_asr,
                }
                if overwrite_existing
                else None
            )
            existing_schema_ver = (
                int(existing_full_data.get("parser_schema_version") or 1)
                if isinstance(existing_full_data, dict)
                else 1
            )
            diff_info = classify_incremental_candidates(
                index_rows,
                existing_map,
                wm_before,
                retry_media_opts=retry_opts,
                date_range=date_spec,
                existing_schema_version=(existing_schema_ver if overwrite_existing else None),
            )
            needed = (
                diff_info["missing_rows"]
                + diff_info["repair_rows"]
                + diff_info.get("parse_upgrade_rows", [])
            )
            needed_keys = {_msg_dedup_key(r) for r in needed}
            targets_by_db: dict[str, set[int] | None] = {}
            for r in needed:
                rel = r.get("_db_rel")
                if not rel:
                    continue
                lid = r.get("local_id")
                if lid is None:
                    targets_by_db[rel] = None
                elif rel not in targets_by_db:
                    targets_by_db[rel] = {int(lid)}
                elif targets_by_db[rel] is not None:
                    targets_by_db[rel].add(int(lid))
            loaded_raw = load_rows_by_targets(db, username, targets_by_db) if targets_by_db else []
            loaded = [r for r in loaded_raw if _msg_dedup_key(r) in needed_keys]
            return loaded, override, diff_info, wm_before
        if incremental and not date_spec:
            wm = load_watermark(out_root, username, base_chat_dir=base_chat_dir)
            last_seq = int(wm.get("last_sort_seq") or 0) if isinstance(wm, dict) else 0
            if last_seq > 0:
                override = count_rows(db, username)
                if override == 0:
                    raise EmptyConversationError("没有读取到该会话的消息。")
                loaded = load_rows(db, username, min_sort_seq=last_seq)
            else:
                loaded = load_rows(db, username)
                if not loaded:
                    raise EmptyConversationError("没有读取到该会话的消息。")
        elif date_spec is not None and not incremental:
            override = count_rows(db, username)
            if override == 0:
                raise EmptyConversationError("没有读取到该会话的消息。")
            loaded = load_rows(
                db,
                username,
                start_ts=date_spec.start_ts,
                end_ts=date_spec.end_ts,
            )
        else:
            loaded = load_rows(db, username)
            if not loaded:
                raise EmptyConversationError("没有读取到该会话的消息。")
        return loaded, override, None, None

    rows, total_rows_override, diff_info, smart_wm_before = _run_with_checkpoint_retry(
        db,
        _read_rows,
        retries=2,
        delay=2.5,
        progress=progress,
        cancel_event=cancel_event,
    )

    if diff_info is not None:
        plan = build_smart_diff_plan(
            rows,
            total_rows=total_rows_override if total_rows_override is not None else len(rows),
            base_chat_dir=base_chat_dir,
            watermark_before=smart_wm_before,
            diff_info=diff_info,
            date_range=date_spec,
            end_date=end_date,
            overwrite_existing=overwrite_existing,
        )
    else:
        plan = plan_export_scope(
            rows,
            out_root=out_root,
            base_chat_dir=base_chat_dir,
            username=username,
            start_date=start_date,
            end_date=end_date,
            incremental=incremental,
            overwrite_existing=overwrite_existing,
        )
        if total_rows_override is not None:
            plan.total_rows = total_rows_override

    enabled_kinds: set[str] = set()
    if export_images:
        enabled_kinds.add("image")
    if export_files:
        enabled_kinds.add("file")
    if export_voices:
        enabled_kinds.add("voice")
    if export_videos:
        enabled_kinds.add("video")

    triage_enabled_for_dir = (plan.target_dir.resolve() == base_chat_dir.resolve())
    triage_ledger = (
        attachment_triage.load_triage_ledger(base_chat_dir)
        if triage_enabled_for_dir
        else {"version": attachment_triage.LEDGER_VERSION, "records": {}}
    )

    def _build_reminder_bundle(
        messages_list: list[dict],
        target_dir: Path,
        *,
        allow_write_report: bool,
        check_gaps: bool,
    ) -> tuple[dict, Path | None, list[str]]:
        missing_summary = summarize_missing_media(
            messages_list,
            enabled_kinds=enabled_kinds,
        )
        rep_path = (
            write_or_cleanup_missing_media_report(target_dir, target_name, missing_summary)
            if allow_write_report
            else None
        )
        gaps = detect_recent_zero_message_gaps(messages_list) if check_gaps else []
        return missing_summary, rep_path, gaps

    def _log_reminder_bundle(missing_summary: dict, rep_path: Path | None, gaps: list[str], *, repaired_n: int = 0):
        total_missing = int(missing_summary.get("total_count") or 0)
        if total_missing > 0:
            day_n = int(missing_summary.get("day_count") or 0)
            log(f"待补下载附件提醒：发现 {total_missing} 项附件未缓存到本机（涉及 {day_n} 天），建议按以下时间在电脑微信内点开加载后再增量补齐：")
            for line in (missing_summary.get("compact_lines") or [])[:5]:
                log(f"  · {line}")
            if len(missing_summary.get("compact_lines") or []) > 5:
                log(f"  · … 其余 {len(missing_summary['compact_lines']) - 5} 天详见清单文件")
            if rep_path is not None:
                log(f"  · 完整清单已保存：{rep_path}")
        elif repaired_n > 0:
            log("历史缺失附件已全部补齐，待下载清单已自动清理。")
        if gaps:
            log(
                f"疑似空档日参考（高频会话当天 0 条记录）：{'、'.join(gaps)}"
                "；若当天有过聊天，请先从手机同步到电脑再点「仅导出新增」。"
            )

    def _empty_incremental_result(no_new: bool, no_match: bool) -> dict:
        empty_summary = {
            "total_count": 0,
            "day_count": 0,
            "by_kind": {},
            "dates": [],
            "date_keys": [],
            "compact_lines": [],
        }
        rep_path = None
        gaps: list[str] = []
        if no_new and isinstance(existing_full_data, dict) and isinstance(existing_full_data.get("messages"), list):
            empty_summary, rep_path, gaps = _build_reminder_bundle(
                existing_full_data["messages"],
                base_chat_dir,
                allow_write_report=bool(overwrite_existing),
                check_gaps=True,
            )
            _log_reminder_bundle(empty_summary, rep_path, gaps)
            if isinstance(plan.watermark_before, dict) and (
                plan.watermark_before.get("missing_media_count") != empty_summary["total_count"]
                or plan.watermark_before.get("missing_media_days") != empty_summary["day_count"]
            ):
                synced_wm = dict(plan.watermark_before)
                synced_wm["missing_media_count"] = int(empty_summary["total_count"])
                synced_wm["missing_media_days"] = int(empty_summary["day_count"])
                try:
                    save_watermark(out_root, username, synced_wm)
                except OSError:
                    pass
        return {
            "chat_name": target_name,
            "is_group": is_group,
            "message_count": 0,
            "added_message_count": 0,
            "backfill_message_count": 0,
            "backfill_dates": {},
            "repaired_media_count": 0,
            "upgraded_parse_count": 0,
            "missing_media_count": int(empty_summary.get("total_count") or 0),
            "missing_media_days": int(empty_summary.get("day_count") or 0),
            "missing_media_summary": empty_summary,
            "missing_media_report": str(rep_path.resolve()) if rep_path else None,
            "suspected_gap_dates": gaps,
            "total_chat_messages": plan.total_rows,
            "export_mode": plan.mode,
            "scope_label": plan.scope_label,
            "no_new_messages": no_new,
            "no_matching_messages": no_match,
            "merged_from_existing": False,
            "watermark_before": plan.watermark_before,
            "watermark_after": plan.watermark_before,
            "sender_resolution_counts": {},
            "media_stats": _empty_media_stats(),
            "output_dir": str(base_chat_dir.resolve()),
            "txt": None,
            "compact_txt": None,
            "chunk_files": [],
            "md": None,
            "json": None,
        }

    if plan.empty_reason is not None:
        if plan.empty_reason == "no_new_messages":
            last_text = (
                (plan.watermark_before or {}).get("last_time_text")
                or str((plan.watermark_before or {}).get("last_sort_seq") or "")
            )
            deferred_n = int((diff_info or {}).get("deferred_asr_repair_count") or 0)
            if deferred_n > 0:
                log(
                    f"没有新增消息，已跳过 {deferred_n} 条历史语音的后台模型重检（未启动 GPU/语音识别引擎；"
                    f"上次已导出至 {last_text or '最新断点'}）。"
                )
            elif diff_info is not None:
                log(f"没有新增或缺失消息（上次已导出至 {last_text or '最新断点'}），跳过本次增量导出。")
            else:
                log(f"没有新增消息（上次已导出至 {last_text or '最新断点'}），跳过本次增量导出。")
        else:
            log(f"{plan.scope_label}：没有符合条件的消息，跳过导出。")
        _emit_pct(progress_pct, 1, 1)
        return _empty_incremental_result(
            plan.empty_reason == "no_new_messages",
            plan.empty_reason == "no_matching_messages",
        )

    rows = plan.rows
    chat_dir = plan.target_dir
    chat_dir.mkdir(parents=True, exist_ok=True)
    if diff_info is not None:
        backfill_dates = diff_info.get("backfill_dates") or {}
        if backfill_dates:
            date_items = list(backfill_dates.items())
            preview_str = "、".join(f"{d}: {cnt} 条" for d, cnt in date_items[:5])
            if len(date_items) > 5:
                preview_str += f" 等共 {len(date_items)} 天"
            log(f"发现历史缺失记录（{preview_str}），将与新增消息一并查漏补缺。")
        if diff_info.get("repair_rows"):
            repair_total = len(diff_info["repair_rows"])
            thumb_upgrade_n = int(diff_info.get("thumb_upgrade_count") or 0)
            missing_repair_n = max(0, repair_total - thumb_upgrade_n)
            if missing_repair_n > 0:
                if retranscribe:
                    log(f"检测到 {missing_repair_n} 条历史消息需要补齐附件或重新识别语音，将顺便处理。")
                else:
                    log(f"检测到 {missing_repair_n} 条历史消息存在未导出成功的附件/语音转文字，将顺便尝试补齐。")
            if thumb_upgrade_n > 0:
                log(f"检测到 {thumb_upgrade_n} 条历史缩略图本机已有原图缓存，将顺便自动升级为高清原图。")
        if diff_info.get("parse_upgrade_rows"):
            log(f"检测到 {len(diff_info['parse_upgrade_rows'])} 条历史特殊消息将按新版解析器自动升级（复用已有附件与语音转写）。")
        log(f"{plan.scope_label}：命中 {len(rows)}/{plan.total_rows} 条消息。")
    elif plan.mode != "full":
        log(f"{plan.scope_label}：命中 {len(rows)}/{plan.total_rows} 条消息。")

    if "identity_bundle" in cache:
        self_username, nicks = cache["identity_bundle"]
    else:
        self_info = db.get_self_info()
        # get_self_info already uses the dependency's account-directory normalization.
        # Compare its stable username exactly; never strip suffixes from message IDs.
        self_username = _identity_username(self_info.get("username"))
        nicks = db._nickname_index()
        cache["identity_bundle"] = (self_username, nicks)
    parsed = []
    type_counts = {}
    sender_counts = Counter()

    for idx, row in enumerate(rows, 1):
        if idx % 500 == 0:
            _check_cancelled(cancel_event)
        raw_type = row.get("local_type")
        t = low_type(raw_type)
        type_counts[str(t)] = type_counts.get(str(t), 0) + 1
        identity, used_group_prefix = resolve_sender(
            row, is_group, username, target_name, nicks, self_username,
        )
        sender_counts[identity["sender_status"]] += 1
        details = _parse_message_details(
            raw_type,
            row.get("message_content"),
            row.get("compress_content"),
            source=row.get("source"),
            group_prefix_strip=(is_group and used_group_prefix),
            nicks=nicks,
            self_username=self_username,
        )
        transcript = _voice_transcript(row) if t == 34 else ""
        finder_feed = details["finder_feed"] if t == 49 else None
        if finder_feed is None and t == 49:
            finder_feed = _finder_feed_from_row(row)
        msg_type = "视频号" if finder_feed else details["type"]
        item_dict = {
            "local_id": row.get("local_id"),
            "server_id": _json_message_id(row.get("server_id")),
            "source_db": row.get("_db_rel"),
            "real_sender_id": _json_message_id(row.get("real_sender_id")),
            "type": msg_type,
            "type_code": raw_type,
            **identity,
            "time": fmt_time(row.get("create_time")),
            "content": details["content"],
            "sort_seq": row.get("sort_seq"),
            "transcript": transcript or None,
            "transcript_source": "wechat" if transcript else None,
            "media": None,
            "finder_feed": finder_feed,
        }
        for opt_key in ("pay_info", "forwarded_messages", "call_info", "location_info", "card_info"):
            if details.get(opt_key) is not None:
                item_dict[opt_key] = details[opt_key]
        parsed.append(item_dict)
        if progress and idx % 2000 == 0:
            log(f"已处理 {idx}/{len(rows)} 条消息…")

    if self_username is None:
        log("发送者身份警告：未能确认本机账号 username，无法判断“我”；未使用昵称或数字 ID 猜测。")
    sender_warnings = {
        status: count for status, count in sender_counts.items()
        if status not in {"resolved", "system"}
    }
    if sender_warnings:
        reasons = {
            "missing_name2id": "来源分片缺少 Name2Id",
            "unsupported_name2id": "来源分片 Name2Id 结构不支持",
            "invalid_sender_id": "发送者 ID 无效",
            "unmapped_sender_id": "来源分片没有对应发送者 ID",
            "invalid_sender_username": "映射中的 username 无效",
            "unexpected_private_sender": "私聊映射到双方以外的账号",
            "self_unknown": "本机账号未确认",
        }
        summary = "；".join(
            f"{count}× {reasons.get(status, status)}"
            for status, count in sender_warnings.items()
        )
        log(
            f"发送者身份警告：{sum(sender_warnings.values())}/{len(parsed)} 条消息需复查；"
            f"{summary}。请查看 JSON 的 source_db、real_sender_id、sender_username、sender_status。"
        )

    media_stats = _empty_media_stats()
    parse_upgrade_keys = set((diff_info or {}).get("parse_upgrade_keys") or ())
    repair_keys_set = set((diff_info or {}).get("repair_keys") or ())
    parse_upgrade_only_keys = parse_upgrade_keys - repair_keys_set

    if export_images or export_files or export_voices or export_videos:
        media_pairs = [
            (r, m) for r, m in zip(rows, parsed)
            if _msg_dedup_key(r) not in parse_upgrade_only_keys
        ]
        image_rows_exist = export_images and any(low_type(r.get("local_type")) == 3 for r, _m in media_pairs)
        file_rows_exist = export_files and any(
            low_type(r.get("local_type")) == 49
            and str(m.get("content") or "").startswith("[文件]")
            and m.get("type") != "合并转发"
            for r, m in media_pairs
        )
        video_rows_exist = export_videos and any(
            low_type(r.get("local_type")) in {43, 62}
            or m.get("finder_feed") is not None
            for r, m in media_pairs
        )
        voice_rows_exist = export_voices and any(low_type(r.get("local_type")) == 34 for r, _m in media_pairs)
    else:
        media_pairs = []
        image_rows_exist = file_rows_exist = video_rows_exist = voice_rows_exist = False

    if image_rows_exist or file_rows_exist or video_rows_exist or voice_rows_exist:
        if "media_downloader" in cache:
            md = cache["media_downloader"]
        else:
            md = MediaDownloader(db)
            cache["media_downloader"] = md
        image_index, image_keys, file_index, video_index = {}, None, {}, {}
        image_failures, file_failures, voice_failures, video_failures = Counter(), Counter(), Counter(), Counter()

        if image_rows_exist:
            if preloaded_image_index is not None:
                image_index = preloaded_image_index
                log("复用已索引的本机图片缓存。")
            else:
                log("正在定位本机图片缓存…")
                image_index = _index_image_files(db, username)
            if "cfg_probe" in cache:
                cfg_dword, cfg_error = cache["cfg_probe"]
                log("复用已探测的图片解密配置。")
            else:
                log("正在准备图片解密配置…")
                cfg_dword, cfg_error = _ensure_cfg_dword(db)
                cache["cfg_probe"] = (cfg_dword, cfg_error)
            has_digest = bool(getattr(db, "image_digest", None))
            if cfg_dword:
                try:
                    md._cfg_dword = cfg_dword
                except Exception:
                    pass
                log("已获取图片解密配置。")
            elif has_digest:
                log("已获取微信 4.2+ 图片解密摘要。")
            if image_index:
                reused_keys = "image_keys" in cache
                if reused_keys:
                    image_keys = cache["image_keys"]
                else:
                    image_keys = _detect_image_keys_fast(md)
                    cache["image_keys"] = image_keys
                if image_keys:
                    resolved_cfg = getattr(md, "_cfg_dword", None) or getattr(db, "cfg_dword", None)
                    if resolved_cfg:
                        cache["cfg_probe"] = (resolved_cfg, None)
                    log("复用已探测的图片解密密钥。" if reused_keys else "图片解密密钥已就绪。")
                else:
                    if not cfg_dword and not has_digest and cfg_error:
                        log(f"图片解密配置暂未获取：{cfg_error}")
                    log(
                        "复用已探测的图片解密密钥。"
                        if reused_keys
                        else "未获取到图片解密密钥（可先在微信内点击原图查看后重试）；将优先回退导出微信明文缩略图。"
                    )
            elif not cfg_dword and not has_digest and cfg_error:
                log(f"图片解密配置暂未获取：{cfg_error}")

        if file_rows_exist:
            if "file_index" in cache:
                file_index = cache["file_index"]
                log(f"复用已索引的本机文件缓存：{file_index.get('count', 0)} 个文件。")
            else:
                log("正在索引本机文件缓存…")
                file_index = _index_local_files(db)
                cache["file_index"] = file_index
                log(f"已索引本机文件缓存：{file_index.get('count', 0)} 个文件。")

        if video_rows_exist:
            log("正在索引本机视频缓存…")
            video_index = _index_video_files(db, username)
            log(f"已索引本机视频缓存：{video_index.get('count', 0)} 个 MP4。")

        if voice_rows_exist and _find_rust_silk() is None:
            log("未找到 rust-silk：语音仍会导出为 SILK，但暂不能自动生成 WAV。")

        asr_recognizer = None
        asr_cache_path = None
        asr_cache = {}
        asr_cache_dirty = False
        asr_unsaved_count = 0
        asr_failures = Counter()
        own_asr_recognizer = False
        own_voice_session = None
        model_spec = None
        model_short = ""
        asr_bundle_key = None

        image_dir = chat_dir / "media" / "images"
        file_dir = chat_dir / "media" / "files"
        voice_dir = chat_dir / "media" / "voices"
        video_dir = chat_dir / "media" / "videos"

        voice_entries: list[tuple[dict, dict]] = []
        pending_decodes: list[tuple[dict, dict]] = []
        manual_asr_tmpdir: tempfile.TemporaryDirectory | None = None

        try:
            active_asr_model = selected_asr_model
            asr_status_ok = True
            asr_status_reason = ""
            if transcribe_voices and voice_rows_exist:
                ok, reason = local_asr_status(selected_asr_model, gpu_engine_dir=gpu_engine_dir)
                asr_status_ok = ok
                asr_status_reason = reason
                if not ok and not fallback_on_asr_startup_error:
                    raise RuntimeError(
                        reason
                        + "。请先安装本地语音识别模型后重新导出。"
                    )
                model_spec = asr_engine.ASR_MODELS[selected_asr_model]
                model_short = model_spec["short_name"]
                asr_bundle_key = ("asr_bundle", selected_asr_model, norm_hotwords, str(gpu_engine_dir or ""))
                if asr_bundle_key in cache:
                    asr_recognizer, asr_cache_path, asr_cache = cache[asr_bundle_key]
                    if asr_recognizer is not None:
                        log(f"复用已加载的 {model_short} 本地语音识别模型。")
                elif pre_asr_cache is not None and pre_asr_bundle_key == asr_bundle_key:
                    asr_cache_path, asr_cache = pre_asr_cache_path, pre_asr_cache
                else:
                    asr_cache_path, asr_cache = _load_asr_cache(Path(out_root))
                    if index_cache is not None:
                        cache[asr_bundle_key] = (None, asr_cache_path, asr_cache)

            if voice_rows_exist:
                if "voice_session" in cache and cache["voice_session"] is not None:
                    voice_session = cache["voice_session"]
                else:
                    own_voice_session = _VoiceDBSession(db)
                    voice_session = own_voice_session
            else:
                voice_session = None

            total_rows_n = len(rows)
            for idx, (row, msg) in enumerate(zip(rows, parsed), 1):
                if idx % 25 == 0:
                    _check_cancelled(cancel_event)
                    _emit_pct(progress_pct, idx, total_rows_n * (2 if transcribe_voices and voice_rows_exist else 1))

                if _msg_dedup_key(row) in parse_upgrade_only_keys:
                    continue

                t = low_type(row.get("local_type"))
                if export_images and t == 3:
                    media_stats["images_requested"] += 1
                    media, reason = _write_image_from_row(db, md, row, username, image_index, image_dir, image_keys)
                    if media:
                        msg["media"] = _relativize_media(chat_dir, media)
                        media_stats["images_exported"] += 1
                    else:
                        reason = reason or "未知原因"; image_failures[reason] += 1
                        msg["media"] = {"kind": "image", "available": False, "path": None, "reason": reason}

                elif export_files and t == 49 and msg["content"].startswith("[文件]") and msg.get("type") != "合并转发":
                    media_stats["files_requested"] += 1
                    media, reason = _copy_file_from_row(md, row, msg["content"], file_index, file_dir)
                    if media:
                        msg["media"] = _relativize_media(chat_dir, media)
                        media_stats["files_exported"] += 1
                    else:
                        reason = reason or "未知原因"; file_failures[reason] += 1
                        msg["media"] = {"kind": "file", "available": False, "path": None, "reason": reason}

                elif export_voices and t == 34:
                    media_stats["voices_requested"] += 1
                    manual_voice_media = None
                    if triage_enabled_for_dir:
                        triage_rec = triage_ledger["records"].get(attachment_triage.serialize_msg_key(row))
                        if triage_rec and triage_rec.get("status") == "manual":
                            manual_path = attachment_triage.resolve_chat_media_path(
                                base_chat_dir, triage_rec.get("path")
                            )
                            if manual_path is not None and manual_path.is_file():
                                native_tr = msg.get("transcript") or ""
                                if native_tr:
                                    media_stats["voice_transcripts"] += 1
                                    media_stats["voice_transcripts_native"] += 1
                                ext = manual_path.suffix.lower()
                                try:
                                    voice_sha256 = hashlib.sha256(manual_path.read_bytes()).hexdigest()
                                except OSError:
                                    voice_sha256 = ""
                                asr_wav: Path | None = None
                                if ext == ".wav":
                                    asr_wav = manual_path
                                    fmt = "wav"
                                    decoded = True
                                    silk_path = None
                                else:
                                    fmt = ext.lstrip(".") or "audio"
                                    decoded = False
                                    silk_path = str(manual_path) if ext == ".silk" else None
                                    if transcribe_voices and not native_tr:
                                        if manual_asr_tmpdir is None:
                                            manual_asr_tmpdir = tempfile.TemporaryDirectory(
                                                prefix="wechat-triage-voice-"
                                            )
                                        tmp_wav = Path(manual_asr_tmpdir.name) / f"manual_{idx}.wav"
                                        if ext == ".silk":
                                            ok_conv, _ = _decode_silk_to_wav(manual_path, tmp_wav)
                                        else:
                                            ok_conv, _ = _convert_audio_to_wav(manual_path, tmp_wav)
                                        if ok_conv:
                                            asr_wav = tmp_wav

                                manual_voice_media = {
                                    "kind": "voice",
                                    "available": True,
                                    "path": str(manual_path),
                                    "silk_path": silk_path,
                                    "format": fmt,
                                    "decoded": decoded,
                                    "transcript": native_tr,
                                    "voice_sha256": voice_sha256,
                                    "previewable": False,
                                    "triage_status": "manual",
                                    "triage_source": triage_rec.get("source") or "manual_file",
                                }
                                if asr_wav is not None:
                                    manual_voice_media["asr_wav_path"] = str(asr_wav)
                                msg["media"] = manual_voice_media
                                media_stats["voices_exported"] += 1
                                if decoded:
                                    media_stats["voices_decoded"] += 1
                                voice_entries.append((msg, manual_voice_media))

                    if manual_voice_media is None:
                        media, reason, transcript = _write_voice_from_row(
                            db,
                            row,
                            username,
                            voice_dir,
                            voice_session=voice_session,
                            defer_decode=True,
                        )

                        if transcript:
                            msg["transcript"] = transcript
                            msg["transcript_source"] = "wechat"
                            media_stats["voice_transcripts"] += 1
                            media_stats["voice_transcripts_native"] += 1

                        if media:
                            media_stats["voices_exported"] += 1
                            if media.get("decoded"):
                                media_stats["voices_decoded"] += 1
                                voice_entries.append((msg, media))
                            elif media.get("wav_target"):
                                pending_decodes.append((msg, media))
                                voice_entries.append((msg, media))
                            else:
                                if reason:
                                    voice_failures[reason] += 1
                                voice_entries.append((msg, media))
                        else:
                            reason = reason or "未知原因"
                            voice_failures[reason] += 1
                            if transcribe_voices and not msg.get("transcript"):
                                media_stats["voice_transcripts_failed"] += 1
                                asr_failures["语音文件未成功导出"] += 1
                            msg["media"] = {
                                "kind": "voice",
                                "available": False,
                                "path": None,
                                "reason": reason,
                                "transcript": transcript,
                            }

                elif export_videos and (
                    t in {43, 62} or msg.get("finder_feed")
                ):
                    media_stats["videos_requested"] += 1
                    media, reason = _write_video_from_row(
                        row,
                        video_index,
                        video_dir,
                        finder_feed=msg.get("finder_feed"),
                    )
                    if media:
                        msg["media"] = _relativize_media(chat_dir, media)
                        media_stats["videos_exported"] += 1
                    else:
                        reason = reason or "未知原因"
                        video_failures[reason] += 1
                        msg["media"] = {
                            "kind": "video",
                            "available": False,
                            "path": None,
                            "reason": reason,
                            "source": (
                                "finder_feed"
                                if msg.get("finder_feed")
                                else "video_message"
                            ),
                        }

                if progress and idx % 200 == 0:
                    log(
                        f"附件处理进度：{idx}/{len(rows)}，"
                        f"图片 {media_stats['images_exported']}/{media_stats['images_requested']}，"
                        f"文件 {media_stats['files_exported']}/{media_stats['files_requested']}，"
                        f"语音 {media_stats['voices_exported']}/{media_stats['voices_requested']}，"
                        f"视频 {media_stats['videos_exported']}/{media_stats['videos_requested']}"
                    )

            # Stage 2: Concurrent SILK -> WAV decoding.
            if pending_decodes:
                _check_cancelled(cancel_event)
                silk_exe = _find_rust_silk()
                if silk_exe is None:
                    reason = "未找到 rust-silk 解码器；已保留原始 SILK"
                    for _msg, media in pending_decodes:
                        media.pop("wav_target", None)
                        voice_failures[reason] += 1
                else:
                    max_workers = min(8, os.cpu_count() or 4)
                    log(f"正在并发解码 {len(pending_decodes)} 条语音为 WAV（{max_workers} 线程）…")

                    def _decode_one(pair):
                        _m, med = pair
                        silk_p = Path(med["silk_path"])
                        wav_p = Path(med["wav_target"])
                        ok_dec, dec_reason = _decode_silk_to_wav(silk_p, wav_p)
                        return pair, ok_dec, dec_reason

                    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                        futures = [pool.submit(_decode_one, item) for item in pending_decodes]
                        for fut in concurrent.futures.as_completed(futures):
                            _check_cancelled(cancel_event)
                            (msg_item, med_item), ok_dec, dec_reason = fut.result()
                            wav_p = Path(med_item.pop("wav_target"))
                            silk_p = Path(med_item["silk_path"])
                            if ok_dec:
                                try:
                                    silk_p.unlink(missing_ok=True)
                                except OSError:
                                    pass
                                med_item["path"] = str(wav_p)
                                med_item["silk_path"] = None
                                med_item["format"] = "wav"
                                med_item["decoded"] = True
                                media_stats["voices_decoded"] += 1
                            else:
                                if dec_reason:
                                    voice_failures[dec_reason] += 1

            # Stage 3: Local ASR transcription with periodic checkpointing & batch GPU support.
            asr_targets = [
                (msg, media)
                for msg, media in voice_entries
                if transcribe_voices and not msg.get("transcript")
            ]
            if asr_targets:
                log(f"正在进行本地语音转文字（待处理 {len(asr_targets)} 条）…")

            uncached_items: list[tuple[int, dict, dict, str]] = []
            empty_cached_count = 0
            for asr_idx, (msg, media) in enumerate(asr_targets, 1):
                _check_cancelled(cancel_event)
                wav_for_asr = media.get("asr_wav_path") or (
                    media.get("path")
                    if media.get("decoded") and str(media.get("path") or "").lower().endswith(".wav")
                    else None
                )
                if wav_for_asr:
                    voice_sha = media.get("voice_sha256") or ""
                    cached = None if retranscribe else asr_engine.lookup_asr_cache(
                        asr_cache,
                        voice_sha,
                        active_asr_model,
                        norm_hotwords,
                    )
                    if cached is not None:
                        if cached:
                            msg["transcript"] = cached
                            msg["transcript_source"] = "local_asr"
                            media["transcript"] = cached
                            media["transcript_source"] = "local_asr"
                            media_stats["voice_transcripts"] += 1
                            media_stats["voice_transcripts_local"] += 1
                            media_stats["voice_transcripts_cached"] += 1
                        else:
                            empty_cached_count += 1
                        _emit_pct(progress_pct, total_rows_n + asr_idx, total_rows_n + len(asr_targets))
                    else:
                        uncached_items.append((asr_idx, msg, media, voice_sha))
                else:
                    media_stats["voice_transcripts_failed"] += 1
                    asr_failures["语音未成功转换为 WAV，无法进行本地识别"] += 1
                    _emit_pct(progress_pct, total_rows_n + asr_idx, total_rows_n + len(asr_targets))

            if asr_targets and not uncached_items:
                if empty_cached_count > 0:
                    log(f"全部待处理语音均已命中本地转写缓存（其中 {empty_cached_count} 条已确认无语音文字），无需加载语音识别引擎。")
                else:
                    log("全部待处理语音均已命中本地转写缓存，无需加载语音识别引擎。")

            repair_only_no_new = (
                diff_info is not None
                and not diff_info.get("missing_rows")
                and not retranscribe
                and not allow_repair_only_asr
            )
            if uncached_items and repair_only_no_new:
                log(
                    f"本次会话无新增聊天消息，跳过 {len(uncached_items)} 条历史语音的本地模型识别（未启动 GPU/语音识别引擎）；"
                    "待有新消息或手动增量导出时再顺带补齐。"
                )
                uncached_items = []

            def _record_asr_outcome(msg, media, voice_sha, asr_text, asr_reason):
                nonlocal asr_cache_dirty, asr_unsaved_count
                if asr_text:
                    msg["transcript"] = asr_text
                    msg["transcript_source"] = "local_asr"
                    media["transcript"] = asr_text
                    media["transcript_source"] = "local_asr"
                    media_stats["voice_transcripts"] += 1
                    media_stats["voice_transcripts_local"] += 1
                    cache_key = asr_engine.make_asr_cache_key(
                        voice_sha,
                        active_asr_model,
                        norm_hotwords,
                    )
                    if cache_key:
                        asr_cache[cache_key] = asr_text
                        asr_cache_dirty = True
                        asr_unsaved_count += 1
                        if asr_unsaved_count >= 24 and asr_cache_path:
                            _save_asr_cache(asr_cache_path, asr_cache)
                            asr_unsaved_count = 0
                            asr_cache_dirty = False
                else:
                    media_stats["voice_transcripts_failed"] += 1
                    asr_failures[asr_reason or "未知识别错误"] += 1
                    if asr_engine.is_empty_transcript_reason(asr_reason):
                        cache_key = asr_engine.make_asr_cache_key(
                            voice_sha,
                            active_asr_model,
                            norm_hotwords,
                        )
                        if cache_key:
                            asr_cache[cache_key] = ""
                            asr_cache_dirty = True
                            asr_unsaved_count += 1
                            if asr_unsaved_count >= 24 and asr_cache_path:
                                _save_asr_cache(asr_cache_path, asr_cache)
                                asr_unsaved_count = 0
                                asr_cache_dirty = False

            if uncached_items and asr_recognizer is None:
                _check_cancelled(cancel_event)
                if model_spec is None:
                    model_spec = asr_engine.ASR_MODELS[selected_asr_model]
                    model_short = model_spec["short_name"]
                try:
                    if not asr_status_ok:
                        raise RuntimeError(asr_status_reason or f"{model_short} 本地语音识别模型不可用")
                    if model_spec.get("backend") == "gpu_worker":
                        log(f"正在启动 {model_short} 显卡加速引擎（首次加载约需数秒）…")
                        asr_recognizer = _create_local_asr_recognizer(
                            selected_asr_model,
                            hotwords=norm_hotwords,
                            gpu_engine_dir=gpu_engine_dir,
                        )
                        gpu_name = getattr(asr_recognizer, "gpu_name", "") or "GPU"
                        vram_free = getattr(asr_recognizer, "vram_free_mb", 0)
                        log(f"{model_short} 已就绪（设备：{gpu_name}，剩余可用显存约 {vram_free} MB）。")
                    else:
                        threads = asr_engine.default_asr_threads()
                        log(f"正在加载 {model_short} 本地语音识别模型（CPU，{threads} 线程）…")
                        asr_recognizer = _create_local_asr_recognizer(
                            selected_asr_model,
                            hotwords=norm_hotwords,
                            num_threads=threads,
                        )
                        log("本地语音识别已就绪。")
                    if index_cache is not None and asr_bundle_key is not None:
                        cache[asr_bundle_key] = (
                            asr_recognizer,
                            asr_cache_path,
                            asr_cache,
                        )
                        own_asr_recognizer = False
                    else:
                        own_asr_recognizer = True
                except ExportCancelledError:
                    raise
                except Exception as startup_exc:
                    if not fallback_on_asr_startup_error:
                        raise
                    fallback_loaded = False
                    if model_spec.get("backend") == "gpu_worker":
                        fallback_model = asr_engine.DEFAULT_ASR_MODEL
                        fb_spec = asr_engine.ASR_MODELS[fallback_model]
                        ok_cpu, _cpu_reason = local_asr_status(fallback_model)
                        if ok_cpu:
                            cpu_bundle_key = ("asr_bundle", fallback_model, norm_hotwords, "")
                            try:
                                if cpu_bundle_key in cache and cache[cpu_bundle_key][0] is not None:
                                    asr_recognizer, _fb_cp, _fb_c = cache[cpu_bundle_key]
                                    own_asr_recognizer = False
                                else:
                                    threads = asr_engine.default_asr_threads()
                                    log(
                                        f"{model_short} 显卡引擎启动失败（{startup_exc}），"
                                        f"已自动降级为内置 CPU 版「{fb_spec['short_name']}」（{threads} 线程）继续…"
                                    )
                                    asr_recognizer = _create_local_asr_recognizer(
                                        fallback_model,
                                        hotwords=norm_hotwords,
                                        num_threads=threads,
                                    )
                                    if index_cache is not None:
                                        cache[cpu_bundle_key] = (asr_recognizer, asr_cache_path, asr_cache)
                                        own_asr_recognizer = False
                                    else:
                                        own_asr_recognizer = True
                                active_asr_model = fallback_model
                                fallback_loaded = True
                            except ExportCancelledError:
                                raise
                            except Exception as cpu_exc:
                                log(f"CPU 降级模型启动也失败（{cpu_exc}），本次先跳过语音转文字以优先保存新增聊天记录。")
                        if fallback_loaded:
                            still_uncached = []
                            for u_idx, u_msg, u_media, u_sha in uncached_items:
                                fb_cached = None if retranscribe else asr_engine.lookup_asr_cache(
                                    asr_cache,
                                    u_sha,
                                    active_asr_model,
                                    norm_hotwords,
                                )
                                if fb_cached is not None:
                                    if fb_cached:
                                        u_msg["transcript"] = fb_cached
                                        u_msg["transcript_source"] = "local_asr"
                                        u_media["transcript"] = fb_cached
                                        u_media["transcript_source"] = "local_asr"
                                        media_stats["voice_transcripts"] += 1
                                        media_stats["voice_transcripts_local"] += 1
                                        media_stats["voice_transcripts_cached"] += 1
                                    else:
                                        empty_cached_count += 1
                                else:
                                    still_uncached.append((u_idx, u_msg, u_media, u_sha))
                            uncached_items = still_uncached
                    if not fallback_loaded:
                        log(
                            f"语音识别引擎启动失败（{startup_exc}），"
                            "本次先跳过语音转文字以优先保存新增聊天记录，待下次增量或手动导出时自动补齐。"
                        )
                        skip_reason = f"语音识别引擎启动失败（已跳过转写保留消息）：{startup_exc}"
                        for _u_idx, u_msg, u_media, u_sha in uncached_items:
                            _record_asr_outcome(u_msg, u_media, u_sha, "", skip_reason)
                        uncached_items = []

            use_batch_gpu = hasattr(asr_recognizer, "transcribe_batch") and uncached_items
            if use_batch_gpu:
                batches = _build_gpu_asr_batches(uncached_items)
                processed_uncached = 0
                last_logged_uncached = 0
                t_asr_start = time.monotonic()
                for batch in batches:
                    _check_cancelled(cancel_event)
                    wav_paths = [Path(item[2].get("asr_wav_path") or item[2]["path"]) for item in batch]
                    if getattr(asr_recognizer, "supports_cancel", False):
                        batch_res = asr_recognizer.transcribe_batch(wav_paths, cancel_event=cancel_event)
                    else:
                        batch_res = asr_recognizer.transcribe_batch(wav_paths)
                    _check_cancelled(cancel_event)
                    for (_idx, msg, media, voice_sha), (asr_text, asr_reason) in zip(batch, batch_res):
                        _record_asr_outcome(msg, media, voice_sha, asr_text, asr_reason)
                        processed_uncached += 1
                        done_total = media_stats["voice_transcripts_cached"] + empty_cached_count + processed_uncached
                        _emit_pct(progress_pct, total_rows_n + done_total, total_rows_n + len(asr_targets))
                    if progress and (
                        processed_uncached == len(batch)
                        or processed_uncached - last_logged_uncached >= 16
                        or processed_uncached == len(uncached_items)
                    ):
                        last_logged_uncached = processed_uncached
                        done_total = media_stats["voice_transcripts_cached"] + empty_cached_count + processed_uncached
                        elapsed = time.monotonic() - t_asr_start
                        speed_hint = ""
                        if elapsed >= 0.5 and processed_uncached > 0:
                            rate = processed_uncached / elapsed
                            remain = len(uncached_items) - processed_uncached
                            eta_sec = int(round(remain / rate)) if rate > 0 else 0
                            speed_hint = f"，约 {rate:.1f} 条/秒" + (f"，预计剩余 {eta_sec} 秒" if remain > 0 else "")
                        log(
                            f"语音转文字进度：{done_total}/{len(asr_targets)}"
                            f"（已识别 {media_stats['voice_transcripts_local']}，缓存 {media_stats['voice_transcripts_cached']}{speed_hint}）"
                        )
            else:
                for step_i, (_idx, msg, media, voice_sha) in enumerate(uncached_items, 1):
                    _check_cancelled(cancel_event)
                    asr_text, asr_reason = _transcribe_wav_local(
                        asr_recognizer,
                        Path(media.get("asr_wav_path") or media["path"]),
                    )
                    _record_asr_outcome(msg, media, voice_sha, asr_text, asr_reason)
                    done_total = media_stats["voice_transcripts_cached"] + empty_cached_count + step_i
                    _emit_pct(progress_pct, total_rows_n + done_total, total_rows_n + len(asr_targets))
                    if progress and done_total % 20 == 0:
                        log(
                            f"语音转文字进度：{done_total}/{len(asr_targets)}"
                            f"（已识别 {media_stats['voice_transcripts_local']}，缓存 {media_stats['voice_transcripts_cached']}）"
                        )

            for msg, media in voice_entries:
                media.pop("wav_target", None)
                media.pop("asr_wav_path", None)
                msg["media"] = _relativize_media(chat_dir, media)
        finally:
            if manual_asr_tmpdir is not None:
                try:
                    manual_asr_tmpdir.cleanup()
                except OSError:
                    pass
            if transcribe_voices and asr_cache_dirty and asr_cache_path:
                _save_asr_cache(asr_cache_path, asr_cache)
            if own_asr_recognizer and hasattr(asr_recognizer, "close"):
                try:
                    asr_recognizer.close()
                except Exception:
                    pass
            if own_voice_session is not None:
                own_voice_session.close()

    txt_path = chat_dir / f"{plan.file_prefix}_for_llm.txt"
    md_path = chat_dir / f"{plan.file_prefix}_for_llm.md"
    json_path = chat_dir / f"{plan.file_prefix}_parsed.json"

    added_count = len(parsed)
    repaired_media_count = 0
    upgraded_parse_count = 0
    backfill_count = int((diff_info or {}).get("backfill_count") or 0)
    backfill_dates = dict((diff_info or {}).get("backfill_dates") or {})
    final_messages = parsed
    final_type_counts = type_counts
    final_sender_counts = dict(sender_counts)
    merged_from_existing = False

    def _atomic_write_via_tmp(target_path: Path, writer_fn):
        tmp_path = target_path.with_name(f".{target_path.name}.tmp")
        try:
            writer_fn(tmp_path)
            if target_path.exists():
                _ensure_writable(target_path)
            os.replace(tmp_path, target_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    if plan.mode == "incremental" and overwrite_existing and (existing_full_data is not None or json_path.is_file()):
        existing_data = existing_full_data
        if existing_data is None:
            try:
                existing_data = json.loads(json_path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                log(f"读取已有主文件失败，将备份原文件后重建：{exc}")
                try:
                    backup_path = json_path.with_suffix(".json.bak")
                    shutil.copy2(json_path, backup_path)
                except OSError:
                    pass
                existing_data = None

        if isinstance(existing_data, dict) and isinstance(existing_data.get("messages"), list):
            repair_keys = set((diff_info or {}).get("repair_keys") or ())
            upgrade_only_keys = set((diff_info or {}).get("parse_upgrade_keys") or ()) - repair_keys
            schema_upgrade_touched = False
            wxgf_meta_marked = 0
            merged_map = {}
            for old_msg in existing_data["messages"]:
                if isinstance(old_msg, dict):
                    merged_map[_msg_dedup_key(old_msg)] = old_msg

            added_count = 0
            for new_msg in parsed:
                k = _msg_dedup_key(new_msg)
                if k in repair_keys and k in merged_map:
                    old_msg = merged_map[k]
                    old_media = old_msg.get("media") if isinstance(old_msg.get("media"), dict) else None
                    new_media = new_msg.get("media") if isinstance(new_msg.get("media"), dict) else None
                    old_ok = bool(old_media and old_media.get("available") and old_media.get("path"))
                    new_ok = bool(new_media and new_media.get("available") and new_media.get("path"))
                    old_is_reused = (old_media or {}).get("triage_status") == "reused"
                    new_wechat_ok = new_ok and not (new_media or {}).get("triage_status")
                    old_variant = str((old_media or {}).get("variant") or "")
                    new_variant = str((new_media or {}).get("variant") or "")
                    thumb_upgraded = (
                        old_ok
                        and new_ok
                        and old_variant in UPGRADEABLE_IMAGE_THUMB_VARIANTS
                        and new_variant in {"high", "original"}
                    )
                    media_upgraded = new_ok and (
                        (not old_ok)
                        or (old_is_reused and new_wechat_ok)
                        or thumb_upgraded
                    )
                    old_tr = str(old_msg.get("transcript") or (old_media or {}).get("transcript") or "").strip()
                    new_tr = str(new_msg.get("transcript") or (new_media or {}).get("transcript") or "").strip()
                    tr_updated = bool(new_tr) and ((not old_tr) or (retranscribe and new_tr != old_tr))
                    if media_upgraded or tr_updated:
                        if old_is_reused and new_wechat_ok:
                            updated_msg = dict(new_msg)
                            if old_tr and not new_tr:
                                updated_msg["transcript"] = old_tr
                                if old_msg.get("transcript_source"):
                                    updated_msg["transcript_source"] = old_msg["transcript_source"]
                                if isinstance(updated_msg.get("media"), dict):
                                    updated_msg["media"] = dict(updated_msg["media"])
                                    updated_msg["media"]["transcript"] = old_tr
                                    if old_msg.get("transcript_source"):
                                        updated_msg["media"]["transcript_source"] = old_msg["transcript_source"]
                        else:
                            updated_msg = dict(old_msg)
                            if media_upgraded:
                                updated_msg["media"] = dict(new_media)
                            if tr_updated:
                                updated_msg["transcript"] = new_tr
                                updated_msg["transcript_source"] = (
                                    new_msg.get("transcript_source")
                                    or (new_media or {}).get("transcript_source")
                                )
                                if isinstance(updated_msg.get("media"), dict):
                                    updated_msg["media"] = dict(updated_msg["media"])
                                    updated_msg["media"]["transcript"] = new_tr
                                    if updated_msg["transcript_source"]:
                                        updated_msg["media"]["transcript_source"] = updated_msg["transcript_source"]
                        merged_map[k] = updated_msg
                        repaired_media_count += 1
                    elif (
                        old_ok
                        and new_ok
                        and old_variant == "thumbnail-cache"
                        and not (old_media or {}).get("wxgf_fallback")
                        and bool((new_media or {}).get("wxgf_fallback"))
                    ):
                        updated_msg = dict(old_msg)
                        updated_media = dict(old_media)
                        updated_media["wxgf_fallback"] = True
                        updated_msg["media"] = updated_media
                        merged_map[k] = updated_msg
                        wxgf_meta_marked += 1
                elif k in upgrade_only_keys and k in merged_map:
                    old_msg = merged_map[k]
                    updated_msg = dict(old_msg)
                    for field in (
                        "type", "type_code", "content", "sender", "sender_username",
                        "is_self", "sender_status", "finder_feed",
                    ):
                        if field in new_msg:
                            updated_msg[field] = new_msg[field]
                    for opt_field in (
                        "pay_info", "forwarded_messages", "call_info",
                        "location_info", "card_info",
                    ):
                        if opt_field in new_msg:
                            updated_msg[opt_field] = new_msg[opt_field]
                        else:
                            updated_msg.pop(opt_field, None)
                    if "media" in old_msg:
                        updated_msg["media"] = old_msg["media"]
                    if "transcript" in old_msg:
                        updated_msg["transcript"] = old_msg["transcript"]
                    if "transcript_source" in old_msg:
                        updated_msg["transcript_source"] = old_msg["transcript_source"]
                    schema_upgrade_touched = True
                    if updated_msg != old_msg:
                        merged_map[k] = updated_msg
                        upgraded_parse_count += 1
                else:
                    if k not in merged_map:
                        added_count += 1
                    merged_map[k] = new_msg

            existing_schema_ver = int(existing_data.get("parser_schema_version") or 1)
            need_schema_bump = schema_upgrade_touched or (
                existing_schema_ver < PARSER_SCHEMA_VERSION and bool(upgrade_only_keys)
            )
            if (
                diff_info is not None
                and added_count == 0
                and repaired_media_count == 0
                and upgraded_parse_count == 0
                and not need_schema_bump
            ):
                if wxgf_meta_marked > 0 and json_path.is_file():
                    updated_existing = dict(existing_data)
                    updated_existing["messages"] = [
                        merged_map.get(_msg_dedup_key(m), m) if isinstance(m, dict) else m
                        for m in existing_data["messages"]
                    ]
                    _atomic_write_via_tmp(
                        json_path,
                        lambda p: p.write_text(
                            json.dumps(updated_existing, ensure_ascii=False, indent=2),
                            encoding="utf-8-sig",
                        ),
                    )
                log("没有新增或缺失消息，且历史缺失附件仍未下载就绪，跳过覆盖原文件。")
                _emit_pct(progress_pct, 1, 1)
                return _empty_incremental_result(True, False)

            final_messages = sorted(merged_map.values(), key=_msg_sort_key)

            recomputed_types = {}
            recomputed_senders = Counter()
            for m in final_messages:
                t_key = str(low_type(m.get("type_code")))
                recomputed_types[t_key] = recomputed_types.get(t_key, 0) + 1
                recomputed_senders[m.get("sender_status") or "resolved"] += 1
            final_type_counts = recomputed_types
            final_sender_counts = dict(recomputed_senders)
            merged_from_existing = True

    protected_media_paths: set[Path] = set()
    if triage_enabled_for_dir:
        triage_replay = attachment_triage.replay_triage_ledger(
            final_messages,
            triage_ledger,
            chat_dir=chat_dir,
        )
        final_messages = triage_replay.messages
        protected_media_paths = triage_replay.protected_paths
        if triage_replay.ledger_changed:
            attachment_triage.save_triage_ledger(chat_dir, triage_replay.ledger)

    scope_note = plan.scope_label if plan.mode == "range" else None

    _atomic_write_via_tmp(
        txt_path,
        lambda p: _write_txt(final_messages, p, is_group, target_name, scope_note=scope_note),
    )
    _atomic_write_via_tmp(
        md_path,
        lambda p: _write_markdown(final_messages, p, is_group, target_name, scope_note=scope_note),
    )

    compact_txt_path = None
    if llm_compact:
        compact_txt_path = chat_dir / f"{plan.file_prefix}_for_llm_compact.txt"
        _atomic_write_via_tmp(
            compact_txt_path,
            lambda p: write_llm_compact_txt(
                final_messages,
                p,
                is_group,
                target_name,
                app_version=APP_VERSION,
                scope_note=scope_note,
            ),
        )

    chunk_files: list[Path] = []
    if split_chars and int(split_chars) != 0:
        chunk_target = compact_txt_path or txt_path
        chunk_files = split_text_by_date_chunks(chunk_target, int(split_chars))

    is_first_incremental_baseline = (
        plan.mode == "incremental"
        and plan.watermark_before is None
        and not merged_from_existing
    )
    allow_report = (plan.mode == "full") or (
        plan.mode == "incremental" and (overwrite_existing or is_first_incremental_baseline)
    )
    check_gaps = (plan.mode == "full") or (
        plan.mode == "incremental" and (merged_from_existing or is_first_incremental_baseline)
    )
    missing_media_summary, missing_media_report_path, suspected_gap_dates = _build_reminder_bundle(
        final_messages,
        chat_dir,
        allow_write_report=allow_report,
        check_gaps=check_gaps,
    )

    watermark_after = plan.watermark_before
    if plan.should_update_watermark and rows:
        candidate_wm = extract_watermark_from_row(
            max(rows, key=row_cursor),
            target_name,
            plan.mode,
            None,
            message_count=len(final_messages),
            is_group=is_group,
            output_dir_name=chat_dir.name,
        )
        watermark_after = merge_monotonic_watermark(
            plan.watermark_before,
            candidate_wm,
            message_count=len(final_messages),
            export_mode=plan.mode,
            output_dir_name=chat_dir.name,
        )
    if isinstance(watermark_after, dict) and allow_report:
        watermark_after = dict(watermark_after)
        watermark_after["missing_media_count"] = int(missing_media_summary.get("total_count") or 0)
        watermark_after["missing_media_days"] = int(missing_media_summary.get("day_count") or 0)

    date_range_meta = (
        {
            "start_date": plan.date_range.start_date,
            "end_date": plan.date_range.end_date,
        }
        if plan.date_range is not None
        else None
    )

    def _write_json_payload(p: Path):
        with p.open("w", encoding="utf-8-sig") as f:
            json.dump({
                "exporter_version": APP_VERSION,
                "parser_schema_version": PARSER_SCHEMA_VERSION,
                "chat_type": "group" if is_group else "private",
                "chat_name": target_name,
                "export_mode": "full" if merged_from_existing else plan.mode,
                "scope_label": "全部记录（含增量更新）" if merged_from_existing else plan.scope_label,
                "last_export_mode": plan.mode,
                "split_chars": int(split_chars),
                "date_range": date_range_meta,
                "total_chat_messages": plan.total_rows,
                "message_count": len(final_messages),
                "added_message_count": added_count,
                "backfill_message_count": backfill_count,
                "backfill_dates": backfill_dates,
                "repaired_media_count": repaired_media_count,
                "missing_media_count": int(missing_media_summary.get("total_count") or 0),
                "missing_media_days": int(missing_media_summary.get("day_count") or 0),
                "suspected_gap_dates": suspected_gap_dates,
                "watermark_before": plan.watermark_before,
                "watermark_after": watermark_after,
                "type_counts": final_type_counts,
                "sender_resolution_counts": final_sender_counts,
                "media_stats": media_stats,
                "messages": final_messages,
            }, f, ensure_ascii=False, indent=2)

    _atomic_write_via_tmp(json_path, _write_json_payload)

    if plan.should_update_watermark and watermark_after is not None:
        save_watermark(out_root, username, watermark_after)

    if overwrite_existing and plan.mode == "full":
        cleaned_items = _cleanup_stale_full_export_artifacts(
            chat_dir,
            keep_compact=bool(compact_txt_path),
            keep_ai_parts=bool(chunk_files),
            enabled_media_kinds=enabled_kinds,
            final_messages=final_messages,
            protected_paths=protected_media_paths,
        )
        if cleaned_items:
            log(f"已清理旧导出残留：{cleaned_items} 项（仅保留本次最新全量结果）。")
    elif overwrite_existing and plan.mode == "incremental":
        if not chunk_files and (chat_dir / "ai_parts").is_dir():
            _rmtree_force(chat_dir / "ai_parts")
        if not compact_txt_path and (chat_dir / "chat_full_for_llm_compact.txt").is_file():
            try:
                _ensure_writable(chat_dir / "chat_full_for_llm_compact.txt")
                (chat_dir / "chat_full_for_llm_compact.txt").unlink()
            except OSError:
                pass

    if plan.mode == "incremental" and merged_from_existing:
        extras = []
        if backfill_count > 0:
            extras.append(f"含历史补漏 {backfill_count} 条")
        if repaired_media_count > 0:
            extras.append(f"补齐附件/转写 {repaired_media_count} 条")
        if upgraded_parse_count > 0:
            extras.append(f"升级解析历史特殊消息 {upgraded_parse_count} 条")
        extra_str = f"（{'，'.join(extras)}）" if extras else ""
        log(f"增量合并完成：本次新增 {added_count} 条{extra_str}，已更新原文件（当前共 {len(final_messages)} 条消息）")
    else:
        log(f"完成：{len(final_messages)} 条消息")
    summaries = [
        (export_images, "图片", "images", image_failures if 'image_failures' in locals() else Counter()),
        (export_files, "文件", "files", file_failures if 'file_failures' in locals() else Counter()),
        (export_voices, "语音", "voices", voice_failures if 'voice_failures' in locals() else Counter()),
        (export_videos, "视频", "videos", video_failures if 'video_failures' in locals() else Counter()),
    ]
    for enabled, label, key, failures in summaries:
        if not enabled:
            continue
        requested = media_stats[f"{key}_requested"]
        exported = media_stats[f"{key}_exported"]
        log(f"{label}：{exported}/{requested} 已导出")
        if failures:
            summary = "；".join(f"{count}× {reason}" for reason, count in failures.most_common(3))
            log(f"{label}提示：{summary}")
    if export_voices:
        log(f"语音 WAV：{media_stats['voices_decoded']}/{media_stats['voices_exported']}")
    if transcribe_voices:
        log(
            f"语音转文字：{media_stats['voice_transcripts']}/{media_stats['voices_requested']}；"
            f"本地识别 {media_stats['voice_transcripts_local']}；"
            f"复用缓存 {media_stats['voice_transcripts_cached']}；"
            f"失败 {media_stats['voice_transcripts_failed']}"
        )
        if 'asr_failures' in locals() and asr_failures:
            summary = "；".join(
                f"{count}× {reason}"
                for reason, count in asr_failures.most_common(3)
            )
            log(f"语音转文字提示：{summary}")

    _log_reminder_bundle(
        missing_media_summary,
        missing_media_report_path,
        suspected_gap_dates,
        repaired_n=repaired_media_count,
    )

    _emit_pct(progress_pct, 1, 1)
    return {
        "chat_name": target_name,
        "is_group": is_group,
        "message_count": len(final_messages),
        "added_message_count": added_count,
        "backfill_message_count": backfill_count,
        "backfill_dates": backfill_dates,
        "repaired_media_count": repaired_media_count,
        "upgraded_parse_count": upgraded_parse_count,
        "missing_media_count": int(missing_media_summary.get("total_count") or 0),
        "missing_media_days": int(missing_media_summary.get("day_count") or 0),
        "missing_media_summary": missing_media_summary,
        "missing_media_report": str(missing_media_report_path.resolve()) if missing_media_report_path else None,
        "suspected_gap_dates": suspected_gap_dates,
        "total_chat_messages": plan.total_rows,
        "export_mode": plan.mode,
        "scope_label": plan.scope_label,
        "no_new_messages": False,
        "no_matching_messages": False,
        "merged_from_existing": bool(merged_from_existing),
        "watermark_before": plan.watermark_before,
        "watermark_after": watermark_after,
        "sender_resolution_counts": final_sender_counts,
        "media_stats": media_stats,
        "output_dir": str(chat_dir.resolve()),
        "txt": str(txt_path.resolve()),
        "compact_txt": str(compact_txt_path.resolve()) if compact_txt_path else None,
        "chunk_files": [str(p.resolve()) for p in chunk_files],
        "md": str(md_path.resolve()),
        "json": str(json_path.resolve()),
    }

# System/service identities that are not ordinary private/group chats.
_BATCH_SPECIAL_EXACT = frozenset({
    "filehelper", "fmessage", "floatbottle", "medianote", "newsapp",
    "weixin", "weixinreminder", "notifymessage", "qqmail", "tmessage",
    "qmessage", "mphelper", "weibo", "weixinloglevel",
    "brandservicesessionholder", "brandsessionholder",
})
_BATCH_SPECIAL_PREFIXES = ("gh_",)
_BATCH_MSG_TABLE_RE = re.compile(r"^Msg_([0-9a-fA-F]{32})$")


def _stable_batch_folder(username: str) -> str:
    """Folder identity depends only on stable username, never display order/name."""
    value = _identity_username(username)
    if value is None:
        raise ValueError("批量导出的会话 username 无效。")
    base = safe_folder_name(value)
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:10]
    stem = base[: max(1, 96 - len(digest))]
    return safe_folder_name(f"{stem} [{digest}]")


def _batch_message_hashes(db) -> set[str]:
    hashes = set()
    for rel in db._message_dbs():
        conn = db._open(rel)
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name LIKE 'Msg_%'"
            )
            for row in rows:
                name = row[0]
                if not isinstance(name, str):
                    continue
                match = _BATCH_MSG_TABLE_RE.fullmatch(name)
                if match:
                    hashes.add(match.group(1).casefold())
        finally:
            conn.close()
    return hashes


def _is_raw_chat_id_name(name: str | None, username: str) -> bool:
    clean = str(name or "").strip()
    if not clean:
        return True
    uname = str(username or "").strip()
    return bool(uname and clean.casefold() == uname.casefold())


def _format_unnamed_group_name(
    member_names: list[str],
    total_count: int,
    max_names: int = 3,
) -> str:
    deduped: list[str] = []
    seen: set[str] = set()
    for raw in member_names:
        text = str(raw or "").strip()
        if not text:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(text)
    if not deduped:
        return ""
    base = "、".join(deduped[:max_names])
    if len(deduped) > max_names:
        base += "等"
    return f"{base} ({total_count})" if total_count > 0 else base


def _load_unnamed_group_metadata(
    conn,
    target_rooms: set[str],
    *,
    self_username: str | None = None,
    nick_lookup: dict[str, str] | None = None,
) -> dict[str, dict]:
    if not target_rooms:
        return {}
    try:
        tables = {
            str(r[0]).casefold()
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    except Exception:
        return {}
    if not {"chat_room", "chatroom_member", "contact"}.issubset(tables):
        return {}

    room_id_to_username: dict[int, str] = {}
    try:
        for rid, uname in conn.execute(
            "SELECT id, username FROM chat_room WHERE username IS NOT NULL"
        ):
            clean_u = _identity_username(uname)
            if clean_u and clean_u in target_rooms and rid is not None:
                room_id_to_username[int(rid)] = clean_u
    except Exception:
        return {}

    if not room_id_to_username:
        return {}

    has_name2id = "name2id" in tables
    has_stranger = "stranger" in tables
    nicks = nick_lookup or {}
    self_key = str(self_username or "").strip().casefold()

    room_buckets: dict[str, dict] = {}
    room_ids = sorted(room_id_to_username.keys())
    for start in range(0, len(room_ids), 400):
        chunk = room_ids[start : start + 400]
        placeholders = ",".join("?" for _ in chunk)
        if has_name2id and has_stranger:
            sql = (
                "SELECT m.room_id, m.member_id, "
                "COALESCE(NULLIF(c1.username, ''), NULLIF(c2.username, ''), NULLIF(n.username, ''), ''), "
                "COALESCE(NULLIF(c1.remark, ''), NULLIF(c2.remark, ''), NULLIF(s.remark, ''), ''), "
                "COALESCE(NULLIF(c1.nick_name, ''), NULLIF(c2.nick_name, ''), NULLIF(s.nick_name, ''), '') "
                "FROM chatroom_member m "
                "LEFT JOIN contact c1 ON c1.id = m.member_id "
                "LEFT JOIN name2id n ON n.rowid = m.member_id "
                "LEFT JOIN contact c2 ON c2.username = n.username "
                "LEFT JOIN stranger s ON s.username = n.username "
                f"WHERE m.room_id IN ({placeholders}) "
                "ORDER BY m.room_id, m.rowid"
            )
        elif has_name2id:
            sql = (
                "SELECT m.room_id, m.member_id, "
                "COALESCE(NULLIF(c1.username, ''), NULLIF(c2.username, ''), NULLIF(n.username, ''), ''), "
                "COALESCE(NULLIF(c1.remark, ''), NULLIF(c2.remark, ''), ''), "
                "COALESCE(NULLIF(c1.nick_name, ''), NULLIF(c2.nick_name, ''), '') "
                "FROM chatroom_member m "
                "LEFT JOIN contact c1 ON c1.id = m.member_id "
                "LEFT JOIN name2id n ON n.rowid = m.member_id "
                "LEFT JOIN contact c2 ON c2.username = n.username "
                f"WHERE m.room_id IN ({placeholders}) "
                "ORDER BY m.room_id, m.rowid"
            )
        else:
            sql = (
                "SELECT m.room_id, m.member_id, "
                "COALESCE(NULLIF(c.username, ''), ''), "
                "COALESCE(NULLIF(c.remark, ''), ''), "
                "COALESCE(NULLIF(c.nick_name, ''), '') "
                "FROM chatroom_member m "
                "LEFT JOIN contact c ON c.id = m.member_id "
                f"WHERE m.room_id IN ({placeholders}) "
                "ORDER BY m.room_id, m.rowid"
            )
        try:
            rows = conn.execute(sql, chunk).fetchall()
        except Exception:
            continue

        for rid, mid, raw_mu, remark, nick in rows:
            room_u = room_id_to_username.get(int(rid)) if rid is not None else None
            if not room_u:
                continue
            bucket = room_buckets.setdefault(
                room_u,
                {"seen_members": set(), "all_names": [], "other_names": []},
            )
            mu = str(raw_mu or "").strip()
            member_key = ("u", mu) if mu else ("id", str(mid))
            if member_key in bucket["seen_members"]:
                continue
            bucket["seen_members"].add(member_key)

            disp = str(remark or nick or "").strip()
            if (not disp or (mu and disp.casefold() == mu.casefold())) and mu:
                fallback = str(nicks.get(mu) or "").strip()
                if fallback and fallback.casefold() != mu.casefold():
                    disp = fallback
            if disp and (not mu or disp.casefold() != mu.casefold()):
                bucket["all_names"].append(disp)
                if not (self_key and mu.casefold() == self_key):
                    bucket["other_names"].append(disp)

    result: dict[str, dict] = {}
    for room_u, bucket in room_buckets.items():
        total_count = len(bucket["seen_members"])
        chosen = bucket["other_names"] or bucket["all_names"]
        synth_name = _format_unnamed_group_name(chosen, total_count)
        if synth_name:
            result[room_u] = {
                "name": synth_name,
                "members": bucket["all_names"],
                "member_count": total_count,
            }
    return result


def _resolve_unnamed_group_names_from_db(
    db,
    target_rooms: set[str],
    *,
    self_username: str | None = None,
    nick_lookup: dict[str, str] | None = None,
) -> dict[str, dict]:
    if not target_rooms:
        return {}
    for item in getattr(db, "_db_files", []) or []:
        if len(item) < 2:
            continue
        rel, path = item[0], item[1]
        if Path(str(path)).name.casefold() != "contact.db":
            continue
        try:
            conn = db._open(rel)
        except Exception:
            return {}
        try:
            return _load_unnamed_group_metadata(
                conn,
                target_rooms,
                self_username=self_username,
                nick_lookup=nick_lookup,
            )
        finally:
            try:
                conn.close()
            except Exception:
                pass
    return {}


def _batch_chat_candidates(db, progress=None):
    """Resolve actual local message tables to stable private/group usernames."""
    def log(message):
        if progress:
            progress(message)

    names = {}
    last_times = {}
    md5_to_username = {}
    unnamed_group_meta: dict[str, dict] = {}

    try:
        nicks = db._nickname_index() or {}
    except Exception:
        nicks = {}

    self_username = None
    try:
        self_username = _identity_username(
            (db.get_self_info() or {}).get("username")
        )
    except Exception:
        pass

    def add_username(raw_username, display=None, last_time=None):
        username = _identity_username(raw_username)
        if username is None:
            return
        md5hex = hashlib.md5(username.encode("utf-8")).hexdigest()
        md5_to_username.setdefault(md5hex, username)
        clean_display = str(display or "").strip()
        if clean_display and not _is_raw_chat_id_name(clean_display, username):
            if username not in names or _is_raw_chat_id_name(names.get(username), username):
                names[username] = clean_display
        else:
            cand = str(nicks.get(username) or "").strip()
            if cand and not _is_raw_chat_id_name(cand, username):
                if username not in names or _is_raw_chat_id_name(names.get(username), username):
                    names[username] = cand
            else:
                names.setdefault(username, "")
        if last_time not in (None, ""):
            try:
                last_times[username] = int(last_time)
            except (TypeError, ValueError):
                pass

    for username, display in nicks.items():
        add_username(username, display)

    # Scan only the exact upstream contact/session tables, not arbitrary tables
    # containing a generic "username" column.
    for item in getattr(db, "_db_files", []) or []:
        if len(item) < 2:
            continue
        rel, path = item[0], item[1]
        basename = Path(str(path)).name.casefold()
        if basename not in {"contact.db", "session.db"}:
            continue
        try:
            conn = db._open(rel)
        except Exception:
            continue
        try:
            if basename == "contact.db":
                try:
                    rows = conn.execute(
                        "SELECT username, nick_name, remark FROM contact"
                    )
                    for username, nick_name, remark in rows:
                        add_username(
                            username,
                            remark or nick_name or nicks.get(username) or "",
                        )
                except Exception:
                    pass
                try:
                    room_rows = conn.execute(
                        "SELECT username FROM chat_room WHERE username IS NOT NULL"
                    )
                    for (room_u,) in room_rows:
                        add_username(room_u, "")
                except Exception:
                    pass
                unnamed_rooms = {
                    u
                    for u in md5_to_username.values()
                    if u.casefold().endswith("@chatroom")
                    and _is_raw_chat_id_name(names.get(u, ""), u)
                }
                if unnamed_rooms:
                    resolved = _load_unnamed_group_metadata(
                        conn,
                        unnamed_rooms,
                        self_username=self_username,
                        nick_lookup=nicks,
                    )
                    for room_u, meta in resolved.items():
                        unnamed_group_meta[room_u] = meta
                        if meta.get("name"):
                            names[room_u] = meta["name"]
            else:
                try:
                    rows = conn.execute(
                        "SELECT username, last_timestamp "
                        "FROM SessionTable WHERE is_hidden=0"
                    )
                    for username, last_timestamp in rows:
                        add_username(
                            username,
                            nicks.get(username) or "",
                            last_timestamp,
                        )
                except Exception:
                    pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    hashes = _batch_message_hashes(db)

    chats = []
    unresolved = 0
    for md5hex in hashes:
        username = md5_to_username.get(md5hex)
        if not username:
            unresolved += 1
            continue
        low = username.casefold()
        if username == self_username:
            continue
        if low in _BATCH_SPECIAL_EXACT or low.startswith(_BATCH_SPECIAL_PREFIXES):
            continue
        display_name = names.get(username)
        if _is_raw_chat_id_name(display_name, username):
            display_name = nicks.get(username) or username
        chats.append({
            "username": username,
            "name": display_name,
            "is_group": low.endswith("@chatroom"),
            "last_time": last_times.get(username),
            "members": list((unnamed_group_meta.get(username) or {}).get("members") or []),
        })

    def priority(item):
        value = item.get("last_time")
        known = value if isinstance(value, int) and value > 0 else 0
        return (
            0 if known else 1,
            -known,
            item["is_group"],
            item["name"].casefold(),
            item["username"],
        )

    chats.sort(key=priority)
    if unresolved:
        log(
            f"有 {unresolved} 个本地消息表无法从 contact/session 数据可靠反查 username，"
            "已跳过而不是猜测会话身份。"
        )
    return chats, unresolved


def _batch_time_text(value) -> str:
    if value in (None, ""):
        return ""
    return fmt_time(value)


def _write_all_chats_index(out_root: Path, chats: list[dict], meta: dict):
    out_root = Path(out_root)
    json_path = out_root / "all_chats_index.json"
    md_path = out_root / "all_chats_index.md"

    with json_path.open("w", encoding="utf-8-sig") as f:
        json.dump(
            {"exporter_version": APP_VERSION, **meta, "chats": chats},
            f,
            ensure_ascii=False,
            indent=2,
        )

    lines = [
        "# 全部聊天导出索引",
        "",
        f"- 导出器版本：{APP_VERSION}",
        f"- 生成时间：{meta['generated_at']}",
        f"- 可可靠识别的本地会话：{meta['discovered_total']}",
        f"- 无法可靠反查身份的消息表：{meta['unresolved_message_tables']}",
        f"- 本次处理：{meta['selected_total']}",
        f"- 成功：{meta['exported']}；无消息：{meta['skipped_empty']}；失败：{meta['failed']}",
        f"- 消息总数：{meta['total_messages']}",
        "",
    ]
    if meta.get("limited"):
        lines.extend([
            f"- 本次使用 `--limit`，仅处理最近的 {meta['selected_total']} 个会话。",
            "",
        ])
    lines.extend([
        "| 会话 | 类型 | 最近消息 | 消息数 | 状态 / 文件夹 |",
        "| --- | --- | --- | ---: | --- |",
    ])

    for item in chats:
        label = str(item.get("name") or item["username"]).replace("|", "\\|")
        if item["status"] == "exported":
            rel_target = item.get("relative_folder") or item["folder"]
            href = _markdown_href(rel_target)
            status = f"[{rel_target}]({href})"
        elif item["status"] == "skipped_up_to_date":
            status = "无新增消息"
        elif item["status"] == "skipped_empty_range":
            status = "范围内无消息"
        elif item["status"] == "skipped_empty":
            status = "无消息"
        else:
            error = str(item.get("error") or "未知错误").replace("|", "\\|")
            status = f"失败：{error}"
        lines.append(
            f"| {label} | {'群聊' if item['is_group'] else '私聊'} "
            f"| {item.get('last_time_text') or '—'} "
            f"| {item.get('message_count', 0)} | {status} |"
        )
    lines.append("")

    with md_path.open("w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines))
    return json_path, md_path


def _export_all_chats_impl(
    out_root="exports",
    progress=None,
    export_images=False,
    export_files=False,
    export_voices=False,
    export_videos=False,
    transcribe_voices=False,
    db_dir=None,
    workdir=None,
    limit=None,
    start_date=None,
    end_date=None,
    incremental=False,
    asr_model: str | None = None,
    asr_hotwords: str = "",
    retranscribe: bool = False,
    llm_compact: bool = False,
    split_chars: int = 0,
    cancel_event=None,
    progress_pct=None,
    overwrite_existing: bool = True,
    gpu_engine_dir: str | None = None,
    allow_repair_only_asr: bool = True,
    fallback_on_asr_startup_error: bool = False,
):
    def log(message):
        if progress:
            progress(message)

    if transcribe_voices:
        export_voices = True

    parse_date_range(start_date, end_date)
    _check_cancelled(cancel_event)

    if db_dir:
        db_dir = resolve_db_dir(db_dir)
        log(f"正在连接微信本地数据库…（指定目录：{db_dir}）")
    else:
        log("正在连接微信本地数据库…")

    db = WeChatDB(db_dir=db_dir, workdir=str(workdir) if workdir else None)
    log("正在枚举本机实际存在消息记录的私聊和群聊…")
    chats, unresolved = _batch_chat_candidates(db, progress=progress)
    if not chats:
        extra = (
            f"；另有 {unresolved} 个消息表无法可靠反查会话身份"
            if unresolved
            else ""
        )
        raise ValueError(
            "没有发现可可靠识别并导出的本地私聊或群聊" + extra + "。"
        )

    discovered_total = len(chats)
    if limit is not None:
        chats = chats[:limit]
    limited = len(chats) < discovered_total

    if limited:
        log(f"已按数量上限只处理最近的 {len(chats)} 个会话。")
    else:
        log(f"共发现 {discovered_total} 个可可靠识别的本地会话。")

    out_root = Path(out_root)
    out_root.mkdir(parents=True, exist_ok=True)
    index_cache = {}
    batch_voice_session = _VoiceDBSession(db) if export_voices else None
    if batch_voice_session is not None:
        index_cache["voice_session"] = batch_voice_session
    results = []
    exported = skipped_empty = failed = total_messages = 0

    try:
        for position, contact in enumerate(chats, 1):
            _check_cancelled(cancel_event)
            _emit_pct(progress_pct, position - 1, len(chats))
            name = contact.get("name") or contact["username"]
            folder = _stable_batch_folder(contact["username"])
            entry = {
                "name": name,
                "username": contact["username"],
                "is_group": bool(contact["is_group"]),
                "last_time": contact.get("last_time"),
                "last_time_text": _batch_time_text(contact.get("last_time")),
                "folder": folder,
                "status": "failed",
                "message_count": 0,
                "output_dir": None,
                "txt": None,
                "md": None,
                "json": None,
                "media_stats": None,
                "sender_resolution_counts": None,
                "error": None,
            }
            kind = "群聊" if entry["is_group"] else "私聊"
            log(f"[{position}/{len(chats)}] {kind}：{name}")

            try:
                result = _export_chat_impl(
                    out_root=out_root,
                    progress=progress,
                    export_images=export_images,
                    export_files=export_files,
                    export_voices=export_voices,
                    export_videos=export_videos,
                    transcribe_voices=transcribe_voices,
                    db=db,
                    contact=contact,
                    folder_name=folder,
                    index_cache=index_cache,
                    start_date=start_date,
                    end_date=end_date,
                    incremental=incremental,
                    asr_model=asr_model,
                    asr_hotwords=asr_hotwords,
                    retranscribe=retranscribe,
                    llm_compact=llm_compact,
                    split_chars=split_chars,
                    cancel_event=cancel_event,
                    overwrite_existing=overwrite_existing,
                    gpu_engine_dir=gpu_engine_dir,
                    allow_repair_only_asr=allow_repair_only_asr,
                    fallback_on_asr_startup_error=fallback_on_asr_startup_error,
                )
            except ExportCancelledError:
                raise
            except EmptyConversationError as exc:
                entry["status"] = "skipped_empty"
                entry["error"] = str(exc)
                skipped_empty += 1
                log(f"该会话没有可读取的本地消息，已跳过：{name}")
            except Exception as exc:
                entry["status"] = "failed"
                entry["error"] = f"{type(exc).__name__}: {exc}"
                failed += 1
                log(f"该会话导出失败，继续下一个：{entry['error']}")
            else:
                mm_summary = result.get("missing_media_summary") or {}
                mm_dates = list((mm_summary.get("date_keys") or [])[:5])
                if result.get("no_new_messages"):
                    entry["status"] = "skipped_up_to_date"
                    if result.get("output_dir"):
                        entry["output_dir"] = result["output_dir"]
                    if result.get("missing_media_count"):
                        entry["missing_media_count"] = int(result["missing_media_count"])
                    if mm_dates:
                        entry["missing_media_dates"] = mm_dates
                    if result.get("missing_media_report"):
                        entry["missing_media_report"] = result["missing_media_report"]
                    skipped_empty += 1
                elif result.get("no_matching_messages"):
                    entry["status"] = "skipped_empty_range"
                    skipped_empty += 1
                else:
                    rel_folder = folder
                    try:
                        rel_folder = (
                            Path(result["output_dir"])
                            .resolve()
                            .relative_to(out_root.resolve())
                            .as_posix()
                        )
                    except Exception:
                        pass
                    entry.update({
                        "status": "exported",
                        "relative_folder": rel_folder,
                        "upgraded_parse_count": int(result.get("upgraded_parse_count") or 0),
                        "message_count": result["message_count"],
                        "output_dir": result["output_dir"],
                        "txt": result["txt"],
                        "md": result["md"],
                        "json": result["json"],
                        "media_stats": result["media_stats"],
                        "sender_resolution_counts": result["sender_resolution_counts"],
                        **(
                            {"missing_media_count": int(result["missing_media_count"])}
                            if result.get("missing_media_count")
                            else {}
                        ),
                        **(
                            {"missing_media_dates": mm_dates}
                            if mm_dates
                            else {}
                        ),
                        **(
                            {"missing_media_report": result["missing_media_report"]}
                            if result.get("missing_media_report")
                            else {}
                        ),
                    })
                    exported += 1
                    total_messages += result["message_count"]

            results.append(entry)
    finally:
        for k, val in list(index_cache.items()):
            if isinstance(k, tuple) and len(k) >= 1 and k[0] == "asr_bundle" and isinstance(val, tuple) and val:
                rec = val[0]
                if hasattr(rec, "close"):
                    try:
                        rec.close()
                    except Exception:
                        pass
        if batch_voice_session is not None:
            batch_voice_session.close()

    _emit_pct(progress_pct, len(chats), len(chats))
    meta = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "discovered_total": discovered_total,
        "unresolved_message_tables": unresolved,
        "selected_total": len(chats),
        "limited": limited,
        "exported": exported,
        "skipped_empty": skipped_empty,
        "failed": failed,
        "total_messages": total_messages,
        "export_images": bool(export_images),
        "export_files": bool(export_files),
        "export_voices": bool(export_voices),
        "export_videos": bool(export_videos),
        "transcribe_voices": bool(transcribe_voices),
        "start_date": start_date,
        "end_date": end_date,
        "incremental": bool(incremental),
    }
    index_json, index_md = _write_all_chats_index(out_root, results, meta)
    log(
        f"全部完成：成功 {exported}、无消息 {skipped_empty}、失败 {failed}；"
        f"共 {total_messages} 条消息。"
    )
    log(f"总索引：{index_md}")

    return {
        **meta,
        "output_dir": str(out_root.resolve()),
        "index_json": str(index_json.resolve()),
        "index_md": str(index_md.resolve()),
        "chats": results,
    }


def export_all_chats(
    out_root="exports",
    progress=None,
    export_images=False,
    export_files=False,
    export_voices=False,
    export_videos=False,
    transcribe_voices=False,
    db_dir=None,
    limit=None,
    start_date=None,
    end_date=None,
    incremental=False,
    asr_model: str | None = None,
    asr_hotwords: str = "",
    retranscribe: bool = False,
    llm_compact: bool = False,
    split_chars: int = 0,
    cancel_event=None,
    progress_pct=None,
    overwrite_existing: bool = True,
    gpu_engine_dir: str | None = None,
    allow_repair_only_asr: bool = True,
    fallback_on_asr_startup_error: bool = False,
):
    """Export all reliably identified local private/group conversations."""
    parse_date_range(start_date, end_date)
    if limit is not None:
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            raise ValueError("会话数量上限（limit）必须是正整数。")
        if limit <= 0:
            raise ValueError("会话数量上限（limit）必须是正整数。")

    stale_report = clear_current_sensitive_cache()
    if progress and stale_report.get("removed"):
        progress(
            f"已自动清理 {len(stale_report['removed'])} 个上次异常退出留下的敏感临时目录。"
        )

    workdir = _create_sensitive_workdir()
    if progress:
        progress("敏感数据库密钥和解密缓存将使用一次性临时目录，导出结束后自动清理。")

    result = None
    try:
        with _upstream_sensitive_sandbox(workdir):
            result = _export_all_chats_impl(
                out_root=out_root,
                progress=progress,
                export_images=export_images,
                export_files=export_files,
                export_voices=export_voices,
                export_videos=export_videos,
                transcribe_voices=transcribe_voices,
                db_dir=db_dir,
                workdir=str(workdir),
                limit=limit,
                start_date=start_date,
                end_date=end_date,
                incremental=incremental,
                asr_model=asr_model,
                asr_hotwords=asr_hotwords,
                retranscribe=retranscribe,
                llm_compact=llm_compact,
                split_chars=split_chars,
                cancel_event=cancel_event,
                progress_pct=progress_pct,
                overwrite_existing=overwrite_existing,
                gpu_engine_dir=gpu_engine_dir,
                allow_repair_only_asr=allow_repair_only_asr,
                fallback_on_asr_startup_error=fallback_on_asr_startup_error,
            )
    except BaseException:
        _cleanup_sensitive_workdir(workdir, progress=progress)
        raise

    cleanup_ok, cleanup_error = _cleanup_sensitive_workdir(
        workdir,
        progress=progress,
    )
    result["sensitive_cache_cleanup"] = cleanup_ok
    result["sensitive_cache_cleanup_error"] = cleanup_error
    return result


def _export_selected_chats_impl(
    targets: list[dict | str],
    out_root="exports",
    progress=None,
    export_images=True,
    export_files=True,
    export_voices=True,
    export_videos=True,
    transcribe_voices=True,
    db_dir=None,
    workdir=None,
    start_date=None,
    end_date=None,
    incremental=True,
    asr_model: str | None = None,
    asr_hotwords: str = "",
    retranscribe: bool = False,
    llm_compact: bool = True,
    split_chars: int = 50000,
    cancel_event=None,
    progress_pct=None,
    overwrite_existing: bool = True,
    gpu_engine_dir: str | None = None,
    allow_repair_only_asr: bool = True,
    fallback_on_asr_startup_error: bool = False,
) -> dict:
    def log(message):
        if progress:
            progress(message)

    if transcribe_voices:
        export_voices = True

    normalized_targets: list[tuple[str | None, dict | None, str, bool]] = []
    for raw in targets or []:
        if isinstance(raw, dict):
            uname = str(raw.get("username") or "").strip()
            name = str(raw.get("name") or "").strip()
            is_grp = bool(raw.get("is_group")) or uname.endswith("@chatroom")
        else:
            uname = ""
            name = str(raw or "").strip()
            is_grp = False
        if not uname and not name:
            continue
        normalized_targets.append((None if uname else name, {"username": uname, "name": name or uname, "is_group": is_grp} if uname else None, name or uname, is_grp))

    if not normalized_targets:
        raise ValueError("请至少指定一个要导出的好友或群聊。")

    _check_cancelled(cancel_event)

    if db_dir:
        db_dir = resolve_db_dir(db_dir)
        log(f"正在连接微信本地数据库…（指定目录：{db_dir}）")
    else:
        log("正在连接微信本地数据库…")

    db = WeChatDB(db_dir=db_dir, workdir=str(workdir) if workdir else None)
    try:
        nick_lookup = db._nickname_index() or {}
    except Exception:
        nick_lookup = {}

    self_username = None
    try:
        self_username = _identity_username(
            (db.get_self_info() or {}).get("username")
        )
    except Exception:
        pass

    unnamed_target_rooms = {
        contact["username"]
        for _kw, contact, _disp_name, is_grp in normalized_targets
        if contact is not None
        and is_grp
        and _is_raw_chat_id_name(contact.get("name"), contact["username"])
        and _is_raw_chat_id_name(nick_lookup.get(contact["username"]), contact["username"])
    }
    unnamed_group_meta = (
        _resolve_unnamed_group_names_from_db(
            db,
            unnamed_target_rooms,
            self_username=self_username,
            nick_lookup=nick_lookup,
        )
        if unnamed_target_rooms
        else {}
    )

    out_root = Path(out_root)
    out_root.mkdir(parents=True, exist_ok=True)
    index_cache: dict = {}
    batch_voice_session = _VoiceDBSession(db) if export_voices else None
    if batch_voice_session is not None:
        index_cache["voice_session"] = batch_voice_session

    results = []
    exported = skipped_up_to_date = skipped_empty = failed = total_added_messages = total_messages = 0

    try:
        total_n = len(normalized_targets)
        for position, (kw, contact, disp_name, is_grp) in enumerate(normalized_targets, 1):
            _check_cancelled(cancel_event)
            _emit_pct(progress_pct, position - 1, total_n)

            if contact is not None:
                uname = contact["username"]
                resolved_name = str(contact.get("name") or "").strip()
                if _is_raw_chat_id_name(resolved_name, uname):
                    cand_nick = str(nick_lookup.get(uname) or "").strip()
                    if cand_nick and not _is_raw_chat_id_name(cand_nick, uname):
                        resolved_name = cand_nick
                    else:
                        synth = str((unnamed_group_meta.get(uname) or {}).get("name") or "").strip()
                        if synth:
                            resolved_name = synth
                contact = {
                    "username": uname,
                    "name": resolved_name or uname,
                    "is_group": is_grp,
                }
                disp_name = contact["name"]

            kind = "群聊" if is_grp else "私聊"
            log(f"[{position}/{total_n}] {kind}：{disp_name}")
            entry = {
                "name": disp_name,
                "username": contact["username"] if contact else "",
                "is_group": is_grp,
                "status": "failed",
                "added_message_count": 0,
                "message_count": 0,
                "output_dir": None,
                "json": None,
                "media_stats": None,
                "error": None,
            }
            try:
                res = _run_with_checkpoint_retry(
                    db,
                    lambda: _export_chat_impl(
                        keyword=kw,
                        out_root=out_root,
                        progress=progress,
                        export_images=export_images,
                        export_files=export_files,
                        export_voices=export_voices,
                        export_videos=export_videos,
                        transcribe_voices=transcribe_voices,
                        db=db,
                        contact=contact,
                        folder_name=None,
                        index_cache=index_cache,
                        start_date=start_date,
                        end_date=end_date,
                        incremental=incremental,
                        asr_model=asr_model,
                        asr_hotwords=asr_hotwords,
                        retranscribe=retranscribe,
                        llm_compact=llm_compact,
                        split_chars=split_chars,
                        cancel_event=cancel_event,
                        overwrite_existing=overwrite_existing,
                        gpu_engine_dir=gpu_engine_dir,
                        allow_repair_only_asr=allow_repair_only_asr,
                        fallback_on_asr_startup_error=fallback_on_asr_startup_error,
                    ),
                    retries=1,
                    delay=2.5,
                    progress=progress,
                    cancel_event=cancel_event,
                )
            except ExportCancelledError:
                raise
            except EmptyConversationError as exc:
                entry["status"] = "skipped_empty"
                entry["error"] = str(exc)
                skipped_empty += 1
                log(f"该会话暂无本地消息，已跳过：{disp_name}")
            except Exception as exc:
                entry["status"] = "failed"
                entry["error"] = f"{type(exc).__name__}: {exc}"
                failed += 1
                log(f"该会话导出失败，继续下一个：{entry['error']}")
            else:
                mm_summary = res.get("missing_media_summary") or {}
                mm_count = int(res.get("missing_media_count") or mm_summary.get("total_count") or 0)
                mm_days = int(res.get("missing_media_days") or mm_summary.get("day_count") or 0)
                mm_dates = list((mm_summary.get("date_keys") or [])[:5])
                mm_report = res.get("missing_media_report")
                gaps = list(res.get("suspected_gap_dates") or [])
                if res.get("no_new_messages"):
                    entry["status"] = "skipped_up_to_date"
                    entry["output_dir"] = res.get("output_dir")
                    entry["missing_media_count"] = mm_count
                    entry["missing_media_days"] = mm_days
                    entry["missing_media_dates"] = mm_dates
                    entry["missing_media_report"] = mm_report
                    entry["suspected_gap_dates"] = gaps
                    skipped_up_to_date += 1
                elif res.get("no_matching_messages"):
                    entry["status"] = "skipped_empty"
                    entry["output_dir"] = res.get("output_dir")
                    skipped_empty += 1
                else:
                    added_n = int(res.get("added_message_count", res.get("message_count", 0)) or 0)
                    msg_n = int(res.get("message_count") or 0)
                    entry.update({
                        "status": "exported",
                        "name": res.get("chat_name") or disp_name,
                        "added_message_count": added_n,
                        "upgraded_parse_count": int(res.get("upgraded_parse_count") or 0),
                        "message_count": msg_n,
                        "output_dir": res.get("output_dir"),
                        "json": res.get("json"),
                        "media_stats": res.get("media_stats"),
                        "missing_media_count": mm_count,
                        "missing_media_days": mm_days,
                        "missing_media_dates": mm_dates,
                        "missing_media_report": mm_report,
                        "suspected_gap_dates": gaps,
                    })
                    exported += 1
                    total_added_messages += added_n
                    total_messages += msg_n
            results.append(entry)
    finally:
        for k, val in list(index_cache.items()):
            if isinstance(k, tuple) and len(k) >= 1 and k[0] == "asr_bundle" and isinstance(val, tuple) and val:
                rec = val[0]
                if hasattr(rec, "close"):
                    try:
                        rec.close()
                    except Exception:
                        pass
        if batch_voice_session is not None:
            batch_voice_session.close()

    _emit_pct(progress_pct, len(normalized_targets), len(normalized_targets))
    total_missing_media = sum(int(item.get("missing_media_count") or 0) for item in results)
    chats_with_missing_media = sum(1 for item in results if int(item.get("missing_media_count") or 0) > 0)
    return {
        "selected_total": len(normalized_targets),
        "exported": exported,
        "skipped_up_to_date": skipped_up_to_date,
        "skipped_empty": skipped_empty,
        "failed": failed,
        "total_added_messages": total_added_messages,
        "total_messages": total_messages,
        "total_missing_media": total_missing_media,
        "chats_with_missing_media": chats_with_missing_media,
        "output_dir": str(out_root.resolve()),
        "chats": results,
    }


def export_selected_chats(
    targets: list[dict | str],
    out_root="exports",
    progress=None,
    export_images=True,
    export_files=True,
    export_voices=True,
    export_videos=True,
    transcribe_voices=True,
    db_dir=None,
    start_date=None,
    end_date=None,
    incremental=True,
    asr_model: str | None = None,
    asr_hotwords: str = "",
    retranscribe: bool = False,
    llm_compact: bool = True,
    split_chars: int = 50000,
    cancel_event=None,
    progress_pct=None,
    overwrite_existing: bool = True,
    gpu_engine_dir: str | None = None,
    allow_repair_only_asr: bool = True,
    fallback_on_asr_startup_error: bool = False,
) -> dict:
    """Export incremental updates for multiple user-selected chats sharing DB & GPU engine."""
    parse_date_range(start_date, end_date)
    stale_report = clear_current_sensitive_cache()
    if progress and stale_report.get("removed"):
        progress(
            f"已自动清理 {len(stale_report['removed'])} 个上次异常退出留下的敏感临时目录。"
        )

    workdir = _create_sensitive_workdir()
    if progress:
        progress("敏感数据库密钥和解密缓存将使用一次性临时目录，导出结束后自动清理。")

    result = None
    try:
        with _upstream_sensitive_sandbox(workdir):
            result = _export_selected_chats_impl(
                targets,
                out_root=out_root,
                progress=progress,
                export_images=export_images,
                export_files=export_files,
                export_voices=export_voices,
                export_videos=export_videos,
                transcribe_voices=transcribe_voices,
                db_dir=db_dir,
                workdir=str(workdir),
                start_date=start_date,
                end_date=end_date,
                incremental=incremental,
                asr_model=asr_model,
                asr_hotwords=asr_hotwords,
                retranscribe=retranscribe,
                llm_compact=llm_compact,
                split_chars=split_chars,
                cancel_event=cancel_event,
                progress_pct=progress_pct,
                overwrite_existing=overwrite_existing,
                gpu_engine_dir=gpu_engine_dir,
                allow_repair_only_asr=allow_repair_only_asr,
                fallback_on_asr_startup_error=fallback_on_asr_startup_error,
            )
    except BaseException:
        _cleanup_sensitive_workdir(workdir, progress=progress)
        raise

    cleanup_ok, cleanup_error = _cleanup_sensitive_workdir(
        workdir,
        progress=progress,
    )
    result["sensitive_cache_cleanup"] = cleanup_ok
    result["sensitive_cache_cleanup_error"] = cleanup_error
    return result


def export_chat(
    keyword: str | None,
    out_root="exports",
    progress=None,
    export_images=False,
    export_files=False,
    export_voices=False,
    export_videos=False,
    transcribe_voices=False,
    db_dir=None,
    start_date=None,
    end_date=None,
    incremental=False,
    asr_model: str | None = None,
    asr_hotwords: str = "",
    retranscribe: bool = False,
    llm_compact: bool = False,
    split_chars: int = 0,
    cancel_event=None,
    progress_pct=None,
    contact: dict | None = None,
    overwrite_existing: bool = True,
    gpu_engine_dir: str | None = None,
    allow_repair_only_asr: bool = True,
    fallback_on_asr_startup_error: bool = False,
):
    parse_date_range(start_date, end_date)
    # 导出前顺便清理本项目上次异常退出留下、且已确认失效的工作目录。
    stale_report = clear_current_sensitive_cache()
    if progress and stale_report.get("removed"):
        progress(
            f"已自动清理 {len(stale_report['removed'])} 个上次异常退出留下的敏感临时目录。"
        )

    # 在一次性临时 workdir 中完成导出，并在结束后清理敏感缓存。
    workdir = _create_sensitive_workdir()
    if progress:
        progress("敏感数据库密钥和解密缓存将使用一次性临时目录，导出结束后自动清理。")

    result = None
    try:
        # Enter before WeChatDB construction: upstream may write durable keys
        # or switch account workdirs during __init__.
        with _upstream_sensitive_sandbox(workdir):
            result = _export_chat_impl(
                keyword,
                out_root=out_root,
                progress=progress,
                export_images=export_images,
                export_files=export_files,
                export_voices=export_voices,
                export_videos=export_videos,
                transcribe_voices=transcribe_voices,
                db_dir=db_dir,
                workdir=str(workdir),
                contact=contact,
                start_date=start_date,
                end_date=end_date,
                incremental=incremental,
                asr_model=asr_model,
                asr_hotwords=asr_hotwords,
                retranscribe=retranscribe,
                llm_compact=llm_compact,
                split_chars=split_chars,
                cancel_event=cancel_event,
                progress_pct=progress_pct,
                overwrite_existing=overwrite_existing,
                gpu_engine_dir=gpu_engine_dir,
                allow_repair_only_asr=allow_repair_only_asr,
                fallback_on_asr_startup_error=fallback_on_asr_startup_error,
            )
    except BaseException:
        # KeyboardInterrupt / SystemExit 也先尽力删除本次敏感工作目录，再原样抛出。
        _cleanup_sensitive_workdir(workdir, progress=progress)
        raise

    cleanup_ok, cleanup_error = _cleanup_sensitive_workdir(
        workdir,
        progress=progress,
    )
    result["sensitive_cache_cleanup"] = cleanup_ok
    result["sensitive_cache_cleanup_error"] = cleanup_error
    return result


def list_available_chats(db_dir=None, progress=None) -> list[dict]:
    """Safely enumerate all reliably identifiable local chats inside a one-time sandbox."""
    clear_current_sensitive_cache()
    workdir = _create_sensitive_workdir()
    try:
        with _upstream_sensitive_sandbox(workdir):
            resolved_dir = resolve_db_dir(db_dir) if db_dir else None
            db = WeChatDB(db_dir=resolved_dir, workdir=str(workdir))
            chats, _unresolved = _batch_chat_candidates(db, progress=progress)
            for item in chats:
                item["last_time_text"] = _batch_time_text(item.get("last_time"))
            return chats
    finally:
        _cleanup_sensitive_workdir(workdir, progress=progress)


def merge_chat_exports_dir(
    base_chat_dir,
    *,
    llm_compact: bool = True,
    split_chars: int = 0,
) -> dict:
    """Merge chat_full_parsed.json and all delta_*/chat_delta_parsed.json for a chat."""
    return merge_chat_exports(
        Path(base_chat_dir),
        llm_compact=llm_compact,
        split_chars=split_chars,
        write_txt_fn=_write_txt,
        write_md_fn=_write_markdown,
        app_version=APP_VERSION,
    )
