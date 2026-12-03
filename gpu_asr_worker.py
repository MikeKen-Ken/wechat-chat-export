# -*- coding: utf-8 -*-
"""Standalone GPU ASR worker process (NDJSON over stdin/stdout)."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import warnings
from pathlib import Path

os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
warnings.filterwarnings("ignore")

# Keep raw stdout exclusively for NDJSON responses; route noisy library prints to stderr.
_PROTO_OUT = sys.stdout
sys.stdout = sys.stderr


def _emit(obj: dict):
    _PROTO_OUT.write(json.dumps(obj, ensure_ascii=False) + "\n")
    _PROTO_OUT.flush()


def _clean_text(text: str) -> str:
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def _load_model(model_dir: str, device: str, max_new_tokens: int):
    import torch
    from qwen_asr import Qwen3ASRModel

    use_cuda = device.startswith("cuda") and torch.cuda.is_available()
    actual_device = device if use_cuda else "cpu"
    dtype = torch.bfloat16 if use_cuda else torch.float32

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


def _transcribe_one(model, wav_path: str, context: str) -> tuple[str, str | None]:
    try:
        with contextlib.redirect_stdout(sys.stderr):
            res = model.transcribe(audio=wav_path, language=None, context=context or "")
        item = res[0] if isinstance(res, list) and res else res
        txt = _clean_text(getattr(item, "text", "") or "")
        if not txt:
            return "", "GPU 语音识别未返回文字"
        return txt, None
    except Exception as exc:
        return "", f"GPU 语音识别失败：{type(exc).__name__}: {exc}"


def _transcribe_batch(model, torch, wavs: list[str], context: str) -> list[dict]:
    if not wavs:
        return []
    if len(wavs) == 1:
        txt, err = _transcribe_one(model, wavs[0], context)
        return [{"text": txt, "error": err}]

    try:
        with contextlib.redirect_stdout(sys.stderr):
            res = model.transcribe(audio=wavs, language=None, context=context or "")
        if isinstance(res, list) and len(res) == len(wavs):
            out = []
            for item in res:
                txt = _clean_text(getattr(item, "text", "") or "")
                out.append({"text": txt, "error": None if txt else "GPU 语音识别未返回文字"})
            return out
    except Exception as exc:
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        sys.stderr.write(f"Batch fallback to single due to: {type(exc).__name__}: {exc}\n")
        sys.stderr.flush()

    results = []
    for w in wavs:
        if torch.cuda.is_available() and "oom" in w.lower():
            pass
        txt, err = _transcribe_one(model, w, context)
        if err and "OutOfMemory" in err and torch.cuda.is_available():
            torch.cuda.empty_cache()
            txt, err = _transcribe_one(model, w, context)
        results.append({"text": txt, "error": err})
    return results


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
