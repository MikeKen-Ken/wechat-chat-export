# -*- coding: utf-8 -*-
"""Standalone GPU ASR worker process (NDJSON over stdin/stdout)."""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import sys
import warnings
from pathlib import Path

os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("TQDM_DISABLE", "1")
os.environ.setdefault("TRANSFORMERS_NO_ADVISORY_WARNINGS", "1")
warnings.filterwarnings("ignore")

for _stream in (sys.stdin, sys.stdout, sys.stderr):
    try:
        if _stream is not None and hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Keep raw stdout exclusively for NDJSON responses; route noisy library prints to stderr.
_PROTO_OUT = sys.stdout
sys.stdout = sys.stderr


def _emit(obj: dict):
    _PROTO_OUT.write(json.dumps(obj, ensure_ascii=True) + "\n")
    _PROTO_OUT.flush()


def _clean_text(text: str) -> str:
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def _load_model(model_dir: str, device: str, max_new_tokens: int):
    import torch
    try:
        from transformers.utils import logging as hf_logging
        hf_logging.set_verbosity_error()
    except Exception:
        pass
    from qwen_asr import Qwen3ASRModel

    use_cuda = device.startswith("cuda") and torch.cuda.is_available()
    actual_device = device if use_cuda else "cpu"
    dtype = torch.bfloat16 if use_cuda else torch.float32
    if use_cuda:
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True

    with contextlib.redirect_stdout(sys.stderr):
        try:
            model = Qwen3ASRModel.from_pretrained(
                model_dir,
                dtype=dtype,
                device_map=actual_device,
                max_new_tokens=max_new_tokens,
                attn_implementation="sdpa" if use_cuda else "eager",
            )
        except TypeError:
            model = Qwen3ASRModel.from_pretrained(
                model_dir,
                dtype=dtype,
                device_map=actual_device,
                max_new_tokens=max_new_tokens,
            )

    for holder in (getattr(model, "model", None), getattr(getattr(model, "model", None), "thinker", None)):
        try:
            gc = getattr(holder, "generation_config", None)
            if gc is not None and getattr(gc, "do_sample", None) is False:
                gc.temperature = None
                gc.top_p = None
                gc.top_k = None
        except Exception:
            pass

    gpu_name = "CPU"
    vram_total_mb = 0
    vram_free_mb = 0
    if use_cuda:
        idx = 0
        if ":" in actual_device:
            try:
                idx = int(actual_device.split(":", 1)[1])
            except ValueError:
                idx = 0
        gpu_name = torch.cuda.get_device_name(idx)
        free_b, total_b = torch.cuda.mem_get_info(idx)
        vram_free_mb = int(free_b // (1024 * 1024))
        vram_total_mb = int(total_b // (1024 * 1024))

    return model, torch, actual_device, gpu_name, vram_total_mb, vram_free_mb


def _cuda_available(torch) -> bool:
    cuda = getattr(torch, "cuda", None)
    return bool(cuda is not None and callable(getattr(cuda, "is_available", None)) and cuda.is_available())


def _inference_ctx(torch):
    fn = getattr(torch, "inference_mode", None)
    if callable(fn):
        return fn()
    return contextlib.nullcontext()


def _load_wav_16k(wav_path: str):
    try:
        import numpy as np
        import soundfile as sf
        from scipy.signal import resample_poly

        audio, sr = sf.read(wav_path, dtype="float32", always_2d=False)
        audio = np.asarray(audio, dtype=np.float32)
        if audio.size == 0:
            return wav_path
        if audio.ndim > 1:
            if audio.shape[0] <= 8 and audio.shape[1] > audio.shape[0]:
                audio = audio.T
            audio = audio.mean(axis=-1).astype(np.float32)
        sr_int = int(sr)
        if sr_int != 16000 and sr_int > 0:
            g = math.gcd(sr_int, 16000)
            audio = resample_poly(audio, 16000 // g, sr_int // g).astype(np.float32)
        peak = float(np.max(np.abs(audio)))
        if peak > 1.0:
            audio = audio / peak
        audio = np.clip(audio, -1.0, 1.0).astype(np.float32)
        return (audio, 16000)
    except Exception:
        return wav_path


def _transcribe_one(model, torch, audio_item, context: str) -> tuple[str, str | None]:
    try:
        with _inference_ctx(torch), contextlib.redirect_stdout(sys.stderr):
            res = model.transcribe(audio=audio_item, language=None, context=context or "")
        item = res[0] if isinstance(res, list) and res else res
        txt = _clean_text(getattr(item, "text", "") or "")
        if not txt:
            return "", "GPU 语音识别未返回文字"
        return txt, None
    except Exception as exc:
        return "", f"GPU 语音识别失败：{type(exc).__name__}: {exc}"


def _run_batch(model, torch, items: list, context: str) -> list[dict]:
    if not items:
        return []
    if len(items) == 1:
        txt, err = _transcribe_one(model, torch, items[0], context)
        if err and "OutOfMemory" in err and _cuda_available(torch):
            torch.cuda.empty_cache()
            txt, err = _transcribe_one(model, torch, items[0], context)
        return [{"text": txt, "error": err}]

    try:
        with _inference_ctx(torch), contextlib.redirect_stdout(sys.stderr):
            res = model.transcribe(audio=items, language=None, context=context or "")
        if isinstance(res, list) and len(res) == len(items):
            out = []
            for item in res:
                txt = _clean_text(getattr(item, "text", "") or "")
                out.append({"text": txt, "error": None if txt else "GPU 语音识别未返回文字"})
            return out
    except Exception as exc:
        if _cuda_available(torch):
            torch.cuda.empty_cache()
        sys.stderr.write(f"Batch size {len(items)} failed, splitting: {type(exc).__name__}: {exc}\n")
        sys.stderr.flush()

    mid = len(items) // 2
    return _run_batch(model, torch, items[:mid], context) + _run_batch(model, torch, items[mid:], context)


def _transcribe_batch(model, torch, wavs: list[str], context: str) -> list[dict]:
    if not wavs:
        return []
    preloaded = [_load_wav_16k(w) for w in wavs]
    return _run_batch(model, torch, preloaded, context)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--model-dir", required=True)
    p.add_argument("--device", default="cuda:0")
    p.add_argument("--max-new-tokens", type=int, default=512)
    args = p.parse_args()

    if not Path(args.model_dir).is_dir():
        _emit({"event": "error", "error": f"模型目录不存在：{args.model_dir}"})
        raise SystemExit(1)

    try:
        model, torch, actual_device, gpu_name, vram_total_mb, vram_free_mb = _load_model(
            args.model_dir,
            args.device,
            args.max_new_tokens,
        )
    except Exception as exc:
        _emit({"event": "error", "error": f"加载 GPU 模型失败：{type(exc).__name__}: {exc}"})
        raise SystemExit(1)

    _emit({
        "event": "ready",
        "device": actual_device,
        "gpu_name": gpu_name,
        "vram_total_mb": vram_total_mb,
        "vram_free_mb": vram_free_mb,
    })

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as exc:
            _emit({"id": None, "error": f"无效请求 JSON：{exc}"})
            continue

        if req.get("cmd") == "quit":
            break

        req_id = req.get("id")
        wavs = [str(x) for x in (req.get("wavs") or [])]
        context = str(req.get("context") or "")
        results = _transcribe_batch(model, torch, wavs, context)
        _emit({"id": req_id, "results": results})

    try:
        del model
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


if __name__ == "__main__":
    main()
