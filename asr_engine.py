# -*- coding: utf-8 -*-
"""Pluggable local ASR engine (Qwen3-ASR / FireRedASR2 / SenseVoice) and versioned cache."""
from __future__ import annotations

import atexit
import collections
import concurrent.futures
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import weakref
from pathlib import Path

from app_config import load_settings, persistent_app_data_dir

DEFAULT_ASR_MODEL = "qwen3_asr"
GPU_DIR_ENV = "WECHAT_EXPORT_GPU_DIR"

ASR_MODELS: dict[str, dict] = {
    "qwen3_asr_1_7b_gpu": {
        "id": "qwen3_asr_1_7b_gpu",
        "backend": "gpu_worker",
        "display_name": "Qwen3-ASR 1.7B GPU（RTX 显卡旗舰 · 最准最快 · 支持专有词）",
        "short_name": "Qwen3-ASR 1.7B (GPU)",
        "description": "使用本机独立 PyTorch CUDA 12.8 引擎跑完整 1.7B 大参数模型，准确率与长句完整度最高，支持批量 GPU 加速与专有词纠错。",
        "dir_name": "Qwen3-ASR-1.7B",
        "size_hint": "约 4.7 GB + GPU 运行库",
        "supports_hotwords": True,
        "required_files": (
            "config.json",
            "vocab.json",
            "merges.txt",
            "model.safetensors.index.json",
        ),
        "sha256_map": {},
    },
    "qwen3_asr": {
        "id": "qwen3_asr",
        "display_name": "Qwen3-ASR 0.6B INT8（推荐 · 支持热词）",
        "short_name": "Qwen3-ASR 0.6B",
        "description": "最新阿里开源多语种与方言识别模型，支持热词/专有词汇上下文偏置，中文口语与标点精度极佳。",
        "dir_name": "qwen3_asr",
        "size_hint": "约 840 MB",
        "supports_hotwords": True,
        "url": (
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
            "sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25.tar.bz2"
        ),
        "required_files": (
            "conv_frontend.onnx",
            "encoder.int8.onnx",
            "decoder.int8.onnx",
            "tokenizer/vocab.json",
            "tokenizer/merges.txt",
            "tokenizer/tokenizer_config.json",
        ),
        "sha256_map": {
            "conv_frontend.onnx": "d22dc4423e0940e49884e903d2ea2f7e5567c14fc1aed97e4e26d6b8f208ef9e",
            "encoder.int8.onnx": "60748d3e6744a57c9c91e1b17424a6c2990567e8adceb0783940c03ed98fa9d9",
            "decoder.int8.onnx": "4f6885be5959ae26af3089d38ee7972c5fafbeeb1cf8d5e76eab6d8b61ca5771",
        },
    },
    "firered_asr2": {
        "id": "firered_asr2",
        "display_name": "FireRedASR2-AED INT8（工业级中文）",
        "short_name": "FireRedASR2",
        "description": "小红书工业级中文/中英混读模型，针对嘈杂语音、口音与长难句优化，无需热词也有极低字错率。",
        "dir_name": "firered_asr2",
        "size_hint": "约 800 MB",
        "supports_hotwords": False,
        "url": (
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
            "sherpa-onnx-fire-red-asr2-zh_en-int8-2026-02-26.tar.bz2"
        ),
        "required_files": (
            "encoder.int8.onnx",
            "decoder.int8.onnx",
            "tokens.txt",
        ),
        "sha256_map": {
            "encoder.int8.onnx": "54048d66b6e8f3c80ea7ce95efe794587b0fd81d7271651d0decd3803852ae82",
            "decoder.int8.onnx": "b840ce7196ae4a14d05ae84bbf56082b6b61ccec5610fda907dddbcea37354ff",
            "tokens.txt": "1bc613de2112d257e61a349c3e72d1b1a9cf19c33d3ca954197ad2171e5ea07b",
        },
    },
    "sensevoice": {
        "id": "sensevoice",
        "display_name": "SenseVoice Small INT8（轻量极速）",
        "short_name": "SenseVoice",
        "description": "阿里非自回归轻量模型，体积仅 ~230 MB、CPU 推理速度最快，适合配置受限设备。",
        "dir_name": "sensevoice",
        "size_hint": "约 230 MB",
        "supports_hotwords": False,
        "url": (
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
            "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2"
        ),
        "required_files": (
            "model.int8.onnx",
            "tokens.txt",
        ),
        "sha256_map": {
            "model.int8.onnx": "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51",
        },
    },
}

_SPECIAL_TOKEN_RE = re.compile(r"<\|[^|>]+?\|>")


def default_asr_threads() -> int:
    """Use half of logical CPUs clamped to [4, 8] for fast CPU ONNX inference."""
    cpus = os.cpu_count() or 4
    return min(8, max(4, cpus // 2))


def resolve_gpu_engine_dir(gpu_engine_dir: str | Path | None = None) -> Path:
    """Resolve external GPU runtime root: explicit > env > settings.json > LOCALAPPDATA."""
    if gpu_engine_dir is not None and str(gpu_engine_dir).strip():
        return Path(str(gpu_engine_dir).strip()).expanduser()
    env_val = (os.environ.get(GPU_DIR_ENV) or "").strip()
    if env_val:
        return Path(env_val).expanduser()
    try:
        cfg_val = (load_settings().get("gpu_engine_dir") or "").strip()
        if cfg_val:
            return Path(cfg_val).expanduser()
    except Exception:
        pass
    return persistent_app_data_dir() / "gpu-engine"


def find_gpu_worker_python(gpu_engine_dir: str | Path | None = None) -> Path | None:
    root = resolve_gpu_engine_dir(gpu_engine_dir)
    for cand in (
        root / ".venv" / "Scripts" / "python.exe",
        root / "venv" / "Scripts" / "python.exe",
        root / "python" / "python.exe",
    ):
        if cand.is_file():
            return cand
    return None


def find_gpu_worker_script(*, runtime_resource_fn=None) -> Path | None:
    candidates = []
    if runtime_resource_fn is not None:
        candidates.append(runtime_resource_fn("gpu_asr_worker.py"))
    candidates.append(Path(__file__).resolve().parent / "gpu_asr_worker.py")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def default_asr_model(gpu_engine_dir: str | Path | None = None, *, runtime_resource_fn=None) -> str:
    """Prefer 1.7B GPU model automatically when the external GPU engine is installed."""
    ok, _ = local_asr_status(
        "qwen3_asr_1_7b_gpu",
        runtime_resource_fn=runtime_resource_fn,
        gpu_engine_dir=gpu_engine_dir,
    )
    return "qwen3_asr_1_7b_gpu" if ok else DEFAULT_ASR_MODEL


def normalize_model_id(model_id: str | None) -> str:
    key = (model_id or "").strip().lower()
    if key in ASR_MODELS:
        return key
    return DEFAULT_ASR_MODEL


def normalize_hotwords(raw: str | None) -> str:
    """Normalize comma/newline/space-separated hotwords into comma-separated string."""
    if not raw:
        return ""
    parts = [p.strip() for p in re.split(r"[,，;\r\n]+", str(raw)) if p.strip()]
    # Deduplicate preserving order.
    seen = set()
    unique = []
    for p in parts:
        k = p.casefold()
        if k not in seen:
            seen.add(k)
            unique.append(p)
    return ",".join(unique)


def persistent_asr_model_dir(model_id: str | None = None) -> Path:
    mid = normalize_model_id(model_id)
    return persistent_app_data_dir() / "models" / ASR_MODELS[mid]["dir_name"]


def persistent_asr_cache_path() -> Path:
    return persistent_app_data_dir() / "cache" / "voice_asr_cache.json"


def _model_dir_has_all_files(base_dir: Path, required_files: tuple[str, ...]) -> bool:
    if not base_dir.is_dir():
        return False
    return all((base_dir / rel).is_file() for rel in required_files)


def find_asr_model(
    model_id: str | None = None,
    *,
    runtime_resource_fn=None,
    gpu_engine_dir: str | Path | None = None,
) -> Path | None:
    """Locate extracted model directory if all required files exist."""
    mid = normalize_model_id(model_id)
    spec = ASR_MODELS[mid]
    required = spec["required_files"]
    if spec.get("backend") == "gpu_worker":
        gpu_root = resolve_gpu_engine_dir(gpu_engine_dir)
        cand = gpu_root / "models" / spec["dir_name"]
        if _model_dir_has_all_files(cand, required):
            return cand
        return None
    candidates = [persistent_asr_model_dir(mid)]
    if runtime_resource_fn is not None:
        candidates.append(runtime_resource_fn("tools", "asr", spec["dir_name"]))
    candidates.append(
        Path(__file__).resolve().parent / "tools" / "asr" / spec["dir_name"]
    )
    for cand in candidates:
        if _model_dir_has_all_files(cand, required):
            return cand
    return None


def local_asr_runtime_status() -> tuple[bool, str]:
    try:
        import sherpa_onnx  # noqa: F401
        import soundfile  # noqa: F401
    except Exception as exc:
        return False, f"本地语音识别运行库不可用：{type(exc).__name__}: {exc}"
    return True, ""


def local_asr_status(
    model_id: str | None = None,
    *,
    runtime_resource_fn=None,
    gpu_engine_dir: str | Path | None = None,
) -> tuple[bool, str]:
    mid = normalize_model_id(model_id)
    spec = ASR_MODELS[mid]
    if spec.get("backend") == "gpu_worker":
        py = find_gpu_worker_python(gpu_engine_dir)
        if py is None:
            gpu_root = resolve_gpu_engine_dir(gpu_engine_dir)
            return False, f"未检测到外接 GPU 引擎环境（期望位于 {gpu_root}）"
        script = find_gpu_worker_script(runtime_resource_fn=runtime_resource_fn)
        if script is None:
            return False, "缺少 gpu_asr_worker.py 启动脚本"
        model_dir = find_asr_model(
            mid,
            runtime_resource_fn=runtime_resource_fn,
            gpu_engine_dir=gpu_engine_dir,
        )
        if model_dir is None:
            return False, f"未找到 {spec['short_name']} 模型权重目录"
        return True, ""

    ok, reason = local_asr_runtime_status()
    if not ok:
        return False, reason
    model_dir = find_asr_model(mid, runtime_resource_fn=runtime_resource_fn)
    if model_dir is None:
        return False, f"未安装 {spec['short_name']} 本地语音识别模型"
    return True, ""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify_model_hashes(model_dir: Path, sha256_map: dict[str, str]) -> bool:
    for rel, expected in (sha256_map or {}).items():
        p = model_dir / rel
        if not p.is_file():
            return False
        if _sha256_file(p).lower() != expected.lower():
            return False
    return True


def _download_file_fast(url: str, dest: Path, *, user_agent: str, log):
    """Download using parallel HTTP Range requests when supported, falling back to single stream."""
    headers = {"User-Agent": user_agent}
    total = 0
    accept_ranges = ""
    final_url = url
    try:
        head_req = urllib.request.Request(url, method="HEAD", headers=headers)
        with urllib.request.urlopen(head_req, timeout=20) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            accept_ranges = (resp.headers.get("Accept-Ranges") or "").lower()
            final_url = resp.geturl()
    except Exception:
        total = 0

    if total > 8 * 1024 * 1024 and "bytes" in accept_ranges:
        workers = 8
        chunk_size = max(4 * 1024 * 1024, (total + workers - 1) // workers)
        ranges = [
            (s, min(total - 1, s + chunk_size - 1))
            for s in range(0, total, chunk_size)
        ]
        part = dest.with_suffix(dest.suffix + ".part")
        with part.open("wb") as f:
            f.truncate(total)
        lock = threading.Lock()
        downloaded = [0]
        last_pct = [-10]

        def fetch_range(start: int, end: int):
            for attempt in range(4):
                try:
                    req = urllib.request.Request(
                        final_url,
                        headers={**headers, "Range": f"bytes={start}-{end}"},
                    )
                    with urllib.request.urlopen(req, timeout=90) as r:
                        data = r.read()
                    if len(data) != (end - start + 1):
                        raise IOError(f"Range size mismatch: {len(data)} != {end - start + 1}")
                    with lock:
                        with part.open("r+b") as f:
                            f.seek(start)
                            f.write(data)
                        downloaded[0] += len(data)
                        pct = int(downloaded[0] * 100 / total)
                        if pct >= last_pct[0] + 10:
                            last_pct[0] = (pct // 10) * 10
                            log(f"模型下载：{min(pct, 100)}%")
                    return
                except Exception:
                    if attempt == 3:
                        raise
                    time.sleep(1 + attempt)

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(lambda rg: fetch_range(*rg), ranges))
            os.replace(part, dest)
            return
        except Exception:
            part.unlink(missing_ok=True)

    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=180) as response, dest.open("wb") as f:
        total_single = int(response.headers.get("Content-Length") or 0)
        downloaded_single = 0
        last_percent = -10
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)
            downloaded_single += len(chunk)
            if total_single:
                percent = int(downloaded_single * 100 / total_single)
                if percent >= last_percent + 10:
                    last_percent = (percent // 10) * 10
                    log(f"模型下载：{min(percent, 100)}%")


def install_local_asr_model(
    model_id: str | None = None,
    *,
    progress=None,
    app_version: str = "1.7.0",
    runtime_resource_fn=None,
) -> str:
    """Download, verify, and atomically install the selected local ASR model."""
    def log(msg: str):
        if progress:
            progress(msg)

    mid = normalize_model_id(model_id)
    spec = ASR_MODELS[mid]
    if spec.get("backend") == "gpu_worker":
        ok_gpu, reason_gpu = local_asr_status(
            mid,
            runtime_resource_fn=runtime_resource_fn,
        )
        if ok_gpu:
            log(f"{spec['short_name']} 已就绪。")
            return str(find_asr_model(mid, runtime_resource_fn=runtime_resource_fn))
        raise RuntimeError(
            f"{reason_gpu}。请先配置或安装外接 GPU 引擎后再使用，或改选内置 CPU 模型（如 Qwen3-ASR 0.6B）。"
        )

    ok, reason = local_asr_runtime_status()
    if not ok:
        raise RuntimeError(reason)

    existing = find_asr_model(mid, runtime_resource_fn=runtime_resource_fn)
    if existing is not None and _verify_model_hashes(existing, spec.get("sha256_map", {})):
        log(f"{spec['short_name']} 模型已经安装，无需重复下载。")
        return str(existing)

    target_dir = persistent_asr_model_dir(mid)
    target_dir.mkdir(parents=True, exist_ok=True)
    required = spec["required_files"]

    with tempfile.TemporaryDirectory(prefix=f"wechat-chat-export-asr-{mid}-") as td:
        td_path = Path(td)
        archive = td_path / f"{mid}.tar.bz2"
        log(f"正在下载 {spec['short_name']} 模型（{spec['size_hint']}）…")

        _download_file_fast(
            spec["url"],
            archive,
            user_agent=f"WeChat-Chat-Export-for-LLM/{app_version}",
            log=log,
        )

        log(f"正在解压 {spec['short_name']} 模型…")
        extract_dir = td_path / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive, "r:bz2") as tf:
            # Strip leading archive directory component safely.
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                parts = Path(member.name).parts
                if len(parts) < 2:
                    continue
                rel = Path(*parts[1:])
                if rel.is_absolute() or ".." in rel.parts:
                    continue
                rel_posix = rel.as_posix()
                is_needed = (
                    rel_posix in required
                    or rel.name in {"LICENSE", "README.md"}
                )
                if not is_needed:
                    continue
                dest_name = (
                    f"MODEL_{rel.name}"
                    if len(rel.parts) == 1 and rel.name in {"LICENSE", "README.md"}
                    else rel_posix
                )
                out_file = extract_dir / dest_name
                out_file.parent.mkdir(parents=True, exist_ok=True)
                src_fp = tf.extractfile(member)
                if src_fp is None:
                    continue
                with src_fp, out_file.open("wb") as dst:
                    shutil.copyfileobj(src_fp, dst)

        if not _model_dir_has_all_files(extract_dir, required):
            raise RuntimeError(f"下载的 {spec['short_name']} 模型包缺少必需文件。")

        sha_map = spec.get("sha256_map", {})
        if sha_map and not _verify_model_hashes(extract_dir, sha_map):
            raise RuntimeError(f"{spec['short_name']} 模型 SHA-256 校验失败。")

        log("模型校验通过，正在安装…")
        for src_file in extract_dir.rglob("*"):
            if not src_file.is_file():
                continue
            rel = src_file.relative_to(extract_dir)
            final_dest = target_dir / rel
            final_dest.parent.mkdir(parents=True, exist_ok=True)
            tmp_dest = final_dest.with_suffix(final_dest.suffix + ".tmp")
            shutil.copy2(src_file, tmp_dest)
            os.replace(tmp_dest, final_dest)

    log(f"{spec['short_name']} 本地语音识别模型安装完成。")
    return str(target_dir)


def _clean_asr_text(raw: str) -> str:
    text = _SPECIAL_TOKEN_RE.sub("", raw or "")
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    return text


def _asr_result_text(result) -> str:
    text = getattr(result, "text", None)
    if isinstance(text, str):
        return _clean_asr_text(text)
    raw = result.strip() if isinstance(result, str) else str(result).strip()
    if not raw:
        return ""
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict) and isinstance(obj.get("text"), str):
            return _clean_asr_text(obj["text"])
    except Exception:
        pass
    return _clean_asr_text(raw)


class LocalASRRecognizer:
    """Unified wrapper over sherpa-onnx OfflineRecognizer models."""

    def __init__(self, model_id: str, recognizer, hotwords: str = ""):
        self.model_id = model_id
        self.recognizer = recognizer
        self.hotwords = hotwords

    def _decode_segment(self, sample_rate: int, samples) -> str:
        stream = self.recognizer.create_stream()
        stream.accept_waveform(int(sample_rate), samples)
        self.recognizer.decode_stream(stream)
        return _asr_result_text(stream.result)

    @staticmethod
    def _split_long_audio(samples, sample_rate: int, max_sec: float = 18.0, min_sec: float = 7.0):
        """Split long audio near quietest pause windows so bounded-KV models never truncate."""
        total = len(samples)
        max_samples = int(max_sec * sample_rate)
        if total <= max_samples or sample_rate <= 0:
            return [samples]

        min_samples = int(min_sec * sample_rate)
        win = max(1, int(0.25 * sample_rate))
        chunks = []
        start = 0
        while start < total:
            if total - start <= max_samples:
                chunks.append(samples[start:])
                break
            search_lo = min(total, start + min_samples)
            search_hi = min(total, start + max_samples)
            best_split = search_hi
            best_energy = None
            # Scan 0.25s windows in [min_sec, max_sec] to pick the quietest pause.
            pos = search_lo
            while pos + win <= search_hi:
                seg = samples[pos:pos + win]
                energy = float((seg * seg).mean())
                if best_energy is None or energy < best_energy:
                    best_energy = energy
                    best_split = pos + win // 2
                pos += win
            if best_split <= start:
                best_split = min(total, start + max_samples)
            chunks.append(samples[start:best_split])
            start = best_split
        return chunks

    def transcribe_wav(self, wav_path: Path) -> tuple[str, str | None]:
        try:
            import soundfile as sf

            audio, sample_rate = sf.read(
                str(wav_path),
                dtype="float32",
                always_2d=True,
            )
            if len(audio) == 0:
                return "", "WAV 没有音频采样"

            samples = audio[:, 0] if audio.shape[1] == 1 else audio.mean(axis=1)
            if self.model_id == "qwen3_asr" and len(samples) > int(18.0 * sample_rate):
                parts = []
                for chunk in self._split_long_audio(samples, int(sample_rate)):
                    part = self._decode_segment(int(sample_rate), chunk)
                    if part:
                        parts.append(part)
                text = "".join(parts).strip()
            else:
                text = self._decode_segment(int(sample_rate), samples)
            if not text:
                return "", "本地语音识别未返回文字"
            return text, None
        except Exception as exc:
            return "", f"本地语音识别失败：{type(exc).__name__}: {exc}"


def _subprocess_no_window_kwargs() -> dict:
    if os.name != "nt":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
    si.wShowWindow = 0
    return {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
        "startupinfo": si,
    }


_ACTIVE_GPU_LOCK = threading.Lock()
_ACTIVE_GPU_RECOGNIZERS: set[weakref.ReferenceType] = set()
_PYI_POISON_ENV_KEYS = frozenset({
    "PYTHONPATH",
    "PYTHONHOME",
    "_MEIPASS2",
    "TCL_LIBRARY",
    "TK_LIBRARY",
    "LD_LIBRARY_PATH",
    "WECHATAUTO_KEYS_DIR",
})


def _is_meipass_path(path_value: str | Path | None) -> bool:
    if not path_value:
        return False
    raw = str(path_value).strip()
    if not raw:
        return False
    norm = os.path.normcase(os.path.normpath(raw))
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mei_norm = os.path.normcase(os.path.normpath(str(meipass)))
        if norm == mei_norm or norm.startswith(mei_norm + os.sep):
            return True
    parts = [p.lower() for p in Path(raw).parts]
    return any(p.startswith("_mei") for p in parts)


def _clean_gpu_worker_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Strip PyInstaller _MEI* PATH entries and parent Python env vars before spawning GPU worker."""
    src = os.environ if base_env is None else base_env
    cleaned: dict[str, str] = {}
    path_key = None
    for k, v in src.items():
        if k.upper() in _PYI_POISON_ENV_KEYS:
            continue
        cleaned[k] = v
        if k.upper() == "PATH":
            path_key = k

    if path_key is not None:
        kept_entries = [
            entry
            for entry in cleaned[path_key].split(os.pathsep)
            if entry and not _is_meipass_path(entry)
        ]
        cleaned[path_key] = os.pathsep.join(kept_entries)

    cleaned["PYTHONUTF8"] = "1"
    cleaned["PYTHONIOENCODING"] = "utf-8"
    cleaned["PYTHONSAFEPATH"] = "1"
    return cleaned


def _stage_gpu_worker_script(worker_script: Path) -> Path:
    """Copy gpu_asr_worker.py out of PyInstaller _MEI* temp dir so python never adds _MEI* to sys.path[0]."""
    script_path = Path(worker_script)
    if not _is_meipass_path(script_path) or not script_path.is_file():
        return script_path
    staged = persistent_app_data_dir() / "runtime" / "gpu_asr_worker.py"
    try:
        payload = script_path.read_bytes()
        staged.parent.mkdir(parents=True, exist_ok=True)
        if not staged.is_file() or staged.read_bytes() != payload:
            tmp = staged.with_suffix(".py.tmp")
            tmp.write_bytes(payload)
            os.replace(tmp, staged)
        return staged
    except OSError:
        return script_path


def _format_exit_code(rc: int | None) -> str:
    if rc is None:
        return ""
    if os.name == "nt" and (rc < 0 or rc > 0xFFFF):
        return f"退出码 0x{rc & 0xFFFFFFFF:08X}"
    return f"退出码 {rc}"


def close_all_active_gpu_recognizers(*, force: bool = False) -> int:
    """Close all live ExternalGPUASRRecognizer instances (e.g. on app exit)."""
    with _ACTIVE_GPU_LOCK:
        refs = list(_ACTIVE_GPU_RECOGNIZERS)
    closed = 0
    for ref in refs:
        obj = ref()
        if obj is not None:
            try:
                was_closed = getattr(obj, "_closed", False)
                obj.close(force=force)
                if not was_closed:
                    closed += 1
            except Exception:
                pass
        else:
            with _ACTIVE_GPU_LOCK:
                _ACTIVE_GPU_RECOGNIZERS.discard(ref)
    return closed


class ExternalGPUASRRecognizer:
    """Manage a persistent external GPU worker subprocess via NDJSON stdin/stdout."""

    supports_cancel = True

    def __init__(
        self,
        model_id: str,
        python_exe: Path,
        worker_script: Path,
        model_dir: Path,
        *,
        hotwords: str = "",
        device: str = "cuda:0",
        startup_timeout: float = 180.0,
    ):
        self.model_id = model_id
        self.hotwords = hotwords
        self._req_id = 0
        self._lock = threading.Lock()
        self._stderr_lines: collections.deque[str] = collections.deque(maxlen=200)
        self._stderr_lock = threading.Lock()
        self._stdout_queue: queue.Queue[str | None] = queue.Queue()
        self._closed = False
        self._stderr_thread: threading.Thread | None = None
        self._stdout_thread: threading.Thread | None = None
        self.device = device
        self.gpu_name = ""
        self.vram_total_mb = 0
        self.vram_free_mb = 0

        effective_script = _stage_gpu_worker_script(Path(worker_script))
        cmd = [
            str(python_exe),
            "-P",
            "-X",
            "utf8",
            "-u",
            str(effective_script),
            "--model-dir",
            str(model_dir),
            "--device",
            device,
        ]
        child_env = _clean_gpu_worker_env()
        model_parent = Path(model_dir).parent
        worker_cwd = str(model_parent) if model_parent.is_dir() else None
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=child_env,
            cwd=worker_cwd,
            **_subprocess_no_window_kwargs(),
        )
        # Continuously drain stderr & stdout in daemon threads to avoid deadlocks and support timeouts/cancel.
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr,
            daemon=True,
            name="gpu-asr-stderr",
        )
        self._stderr_thread.start()
        self._stdout_thread = threading.Thread(
            target=self._read_stdout,
            daemon=True,
            name="gpu-asr-stdout",
        )
        self._stdout_thread.start()

        self_ref = weakref.ref(self)
        self._self_ref = self_ref
        with _ACTIVE_GPU_LOCK:
            _ACTIVE_GPU_RECOGNIZERS.add(self_ref)

        def _atexit_close():
            obj = self_ref()
            if obj is not None:
                obj.close()

        self._atexit_fn = _atexit_close
        atexit.register(_atexit_close)

        try:
            ready_line, status = self._readline_with_timeout(startup_timeout)
            if status == "timeout":
                tail = self.stderr_tail(400)
                raise RuntimeError(f"GPU 引擎启动超时（>{int(startup_timeout)}s）：{tail or '无输出'}")
            if not ready_line:
                if self._stderr_thread is not None:
                    self._stderr_thread.join(timeout=1.5)
                rc = self._proc.poll()
                if rc is None:
                    try:
                        rc = self._proc.wait(timeout=1.5)
                    except Exception:
                        rc = self._proc.poll()
                err_tail = self.stderr_tail(400)
                rc_text = _format_exit_code(rc)
                detail_parts = [p for p in (rc_text, err_tail) if p]
                detail_msg = "；".join(detail_parts) if detail_parts else "无输出"
                hint = ""
                if rc is not None and (rc & 0xFFFFFFFF) in (0xC0000005, 0xC0000409, 0xC0000135):
                    hint = "（若同时开着游戏或高显存占用软件，可先关闭或切回 CPU 模型后重试）"
                raise RuntimeError(f"GPU 引擎启动失败：{detail_msg}{hint}")
            info = json.loads(ready_line)
            if info.get("event") != "ready":
                raise RuntimeError(info.get("error") or f"GPU 引擎返回异常：{info}")
            self.device = str(info.get("device") or device)
            self.gpu_name = str(info.get("gpu_name") or "")
            self.vram_total_mb = int(info.get("vram_total_mb") or 0)
            self.vram_free_mb = int(info.get("vram_free_mb") or 0)
        except Exception:
            self.close(force=True)
            raise

    def _drain_stderr(self):
        pipe = getattr(self._proc, "stderr", None)
        if pipe is None:
            return
        try:
            for line in pipe:
                text = (line or "").rstrip("\r\n")
                if text:
                    with self._stderr_lock:
                        self._stderr_lines.append(text)
        except (OSError, ValueError):
            pass

    def _read_stdout(self):
        pipe = getattr(self._proc, "stdout", None)
        if pipe is None:
            self._stdout_queue.put(None)
            return
        try:
            for line in pipe:
                self._stdout_queue.put(line)
        except (OSError, ValueError):
            pass
        finally:
            self._stdout_queue.put(None)

    def _readline_with_timeout(
        self,
        timeout_sec: float,
        cancel_event=None,
    ) -> tuple[str | None, str]:
        deadline = time.monotonic() + max(0.1, float(timeout_sec))
        while True:
            if (cancel_event is not None and cancel_event.is_set()) or getattr(self, "_closed", False):
                return None, "cancelled"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, "timeout"
            try:
                item = self._stdout_queue.get(timeout=min(0.25, remaining))
            except queue.Empty:
                continue
            if item is None:
                if (cancel_event is not None and cancel_event.is_set()) or getattr(self, "_closed", False):
                    return None, "cancelled"
                return None, "eof"
            return item, "ok"

    def stderr_tail(self, max_chars: int = 400) -> str:
        with self._stderr_lock:
            joined = "\n".join(self._stderr_lines).strip()
        if max_chars > 0 and len(joined) > max_chars:
            return joined[-max_chars:]
        return joined

    def transcribe_batch(
        self,
        wav_paths: list[Path],
        *,
        cancel_event=None,
        timeout: float = 300.0,
    ) -> list[tuple[str, str | None]]:
        if not wav_paths:
            return []
        with self._lock:
            if cancel_event is not None and cancel_event.is_set():
                return [("", "用户已取消导出")] * len(wav_paths)
            if self._proc.poll() is not None or not self._proc.stdin or not self._proc.stdout:
                tail = self.stderr_tail(240)
                msg = f"GPU 推理进程已意外退出（{tail}）" if tail else "GPU 推理进程已意外退出"
                return [("", msg)] * len(wav_paths)
            self._req_id += 1
            payload = {
                "id": self._req_id,
                "wavs": [str(p) for p in wav_paths],
                "context": self.hotwords,
            }
            try:
                self._proc.stdin.write(json.dumps(payload, ensure_ascii=True) + "\n")
                self._proc.stdin.flush()
                line, status = self._readline_with_timeout(timeout, cancel_event=cancel_event)
                if status == "cancelled":
                    self.close(force=True)
                    return [("", "用户已取消导出")] * len(wav_paths)
                if status == "timeout":
                    self.close(force=True)
                    tail = self.stderr_tail(240)
                    msg = f"GPU 推理超时（>{int(timeout)}s）" + (f"（{tail}）" if tail else "")
                    return [("", msg)] * len(wav_paths)
                if not line:
                    if self._stderr_thread is not None and self._proc.poll() is not None:
                        self._stderr_thread.join(timeout=0.5)
                    tail = self.stderr_tail(240)
                    msg = f"GPU 推理进程未返回结果（{tail}）" if tail else "GPU 推理进程未返回结果"
                    return [("", msg)] * len(wav_paths)
                resp = json.loads(line)
                items = resp.get("results") or []
                out: list[tuple[str, str | None]] = []
                for idx in range(len(wav_paths)):
                    if idx < len(items) and isinstance(items[idx], dict):
                        txt = _clean_asr_text(items[idx].get("text") or "")
                        err = items[idx].get("error")
                        out.append((txt, err if not txt else None))
                    else:
                        out.append(("", "GPU 返回条数不匹配"))
                return out
            except Exception as exc:
                return [("", f"GPU 推理通信异常：{type(exc).__name__}: {exc}")] * len(wav_paths)

    def transcribe_wav(self, wav_path: Path, *, cancel_event=None, timeout: float = 300.0) -> tuple[str, str | None]:
        return self.transcribe_batch([wav_path], cancel_event=cancel_event, timeout=timeout)[0]

    def close(self, *, force: bool = False):
        if getattr(self, "_closed", False):
            return
        self._closed = True
        self_ref = getattr(self, "_self_ref", None)
        if self_ref is not None:
            with _ACTIVE_GPU_LOCK:
                _ACTIVE_GPU_RECOGNIZERS.discard(self_ref)
        atexit_fn = getattr(self, "_atexit_fn", None)
        if atexit_fn is not None:
            try:
                atexit.unregister(atexit_fn)
            except Exception:
                pass
        proc = getattr(self, "_proc", None)
        if proc is None:
            return
        if not force:
            try:
                if proc.poll() is None and proc.stdin:
                    proc.stdin.write('{"cmd":"quit"}\n')
                    proc.stdin.flush()
                    proc.wait(timeout=4)
            except Exception:
                pass
        if proc.poll() is None and os.name == "nt":
            # Kill the full process tree so uv launcher stubs cannot leave child GPU workers holding VRAM.
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    **_subprocess_no_window_kwargs(),
                )
            except Exception:
                pass
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=3)
        except Exception:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass
        for pipe in (proc.stdin, proc.stdout):
            try:
                if pipe:
                    pipe.close()
            except Exception:
                pass
        for t_attr in ("_stdout_thread", "_stderr_thread"):
            th = getattr(self, t_attr, None)
            if th is not None:
                try:
                    th.join(timeout=1.5)
                except Exception:
                    pass
        try:
            if proc.stderr:
                proc.stderr.close()
        except Exception:
            pass
        try:
            self._stdout_queue.put(None)
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def create_local_asr_recognizer(
    model_id: str | None = None,
    *,
    hotwords: str = "",
    num_threads: int | None = None,
    provider: str = "cpu",
    runtime_resource_fn=None,
    gpu_engine_dir: str | Path | None = None,
):
    mid = normalize_model_id(model_id)
    ok, reason = local_asr_status(
        mid,
        runtime_resource_fn=runtime_resource_fn,
        gpu_engine_dir=gpu_engine_dir,
    )
    if not ok:
        raise RuntimeError(reason)

    norm_hotwords = normalize_hotwords(hotwords)
    spec = ASR_MODELS[mid]
    model_dir = find_asr_model(
        mid,
        runtime_resource_fn=runtime_resource_fn,
        gpu_engine_dir=gpu_engine_dir,
    )
    if spec.get("backend") == "gpu_worker":
        py_exe = find_gpu_worker_python(gpu_engine_dir)
        worker_script = find_gpu_worker_script(runtime_resource_fn=runtime_resource_fn)
        last_exc = None
        for attempt in range(2):
            try:
                return ExternalGPUASRRecognizer(
                    mid,
                    py_exe,
                    worker_script,
                    model_dir,
                    hotwords=norm_hotwords,
                )
            except RuntimeError as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(1.5)
        raise last_exc

    import sherpa_onnx

    threads = int(num_threads) if num_threads and num_threads > 0 else default_asr_threads()

    if mid == "qwen3_asr":
        kwargs = {
            "conv_frontend": str(model_dir / "conv_frontend.onnx"),
            "encoder": str(model_dir / "encoder.int8.onnx"),
            "decoder": str(model_dir / "decoder.int8.onnx"),
            "tokenizer": str(model_dir / "tokenizer"),
            "num_threads": threads,
            "provider": provider,
            "debug": False,
        }
        if norm_hotwords:
            kwargs["hotwords"] = norm_hotwords
        recognizer = sherpa_onnx.OfflineRecognizer.from_qwen3_asr(**kwargs)
    elif mid == "firered_asr2":
        recognizer = sherpa_onnx.OfflineRecognizer.from_fire_red_asr(
            encoder=str(model_dir / "encoder.int8.onnx"),
            decoder=str(model_dir / "decoder.int8.onnx"),
            tokens=str(model_dir / "tokens.txt"),
            num_threads=threads,
            decoding_method="greedy_search",
            provider=provider,
            debug=False,
        )
    else:
        recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(model_dir / "model.int8.onnx"),
            tokens=str(model_dir / "tokens.txt"),
            num_threads=threads,
            language="auto",
            use_itn=True,
            provider=provider,
            debug=False,
        )

    return LocalASRRecognizer(mid, recognizer, hotwords=norm_hotwords)


EMPTY_TRANSCRIPT_REASONS = frozenset({
    "GPU 语音识别未返回文字",
    "本地语音识别未返回文字",
    "WAV 没有音频采样",
})


def is_empty_transcript_reason(reason: str | None) -> bool:
    """Return True only when ASR ran cleanly on audio containing no recognizable speech."""
    return str(reason or "").strip() in EMPTY_TRANSCRIPT_REASONS


def make_asr_cache_key(
    voice_sha256: str,
    model_id: str | None = None,
    hotwords: str = "",
) -> str:
    """Build model- and hotword-isolated cache key so model upgrades never reuse stale text."""
    if not voice_sha256:
        return ""
    mid = normalize_model_id(model_id)
    norm_hw = normalize_hotwords(hotwords)
    if norm_hw and ASR_MODELS[mid]["supports_hotwords"]:
        hw_tag = hashlib.sha1(norm_hw.encode("utf-8")).hexdigest()[:8]
        return f"{mid}:hw={hw_tag}:{voice_sha256}"
    return f"{mid}:{voice_sha256}"


def lookup_asr_cache(
    cache: dict,
    voice_sha256: str,
    model_id: str | None = None,
    hotwords: str = "",
) -> str | None:
    """Lookup cached ASR outcome: non-empty str = hit, '' = confirmed empty speech, None = miss."""
    if not voice_sha256 or not cache:
        return None
    mid = normalize_model_id(model_id)
    norm_hw = normalize_hotwords(hotwords)
    key = make_asr_cache_key(voice_sha256, mid, norm_hw)
    if key in cache:
        return cache[key]
    # Only fall back to legacy unprefixed SenseVoice cache when explicitly using SenseVoice without hotwords.
    if mid == "sensevoice" and not norm_hw and voice_sha256 in cache:
        return cache[voice_sha256]
    return None


def read_asr_cache_file(path: Path) -> dict:
    try:
        if path.exists():
            with path.open("r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {
                    str(k): (v if v.strip() else "")
                    for k, v in data.items()
                    if isinstance(k, str) and isinstance(v, str)
                }
    except Exception:
        pass
    return {}


def save_asr_cache(path: Path, cache: dict):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        pass


def load_asr_cache(out_root: Path) -> tuple[Path, dict]:
    """Load persistent ASR cache and migrate legacy pre-1.3.0 cache if present."""
    path = persistent_asr_cache_path()
    cache = read_asr_cache_file(path)

    legacy_path = out_root / ".voice_asr_cache.json"
    legacy_cache = read_asr_cache_file(legacy_path)
    if legacy_cache:
        changed = False
        for key, value in legacy_cache.items():
            if key not in cache:
                cache[key] = value
                changed = True
        if changed or not path.exists():
            save_asr_cache(path, cache)
        try:
            if path.exists():
                legacy_path.unlink(missing_ok=True)
        except OSError:
            pass

    return path, cache
