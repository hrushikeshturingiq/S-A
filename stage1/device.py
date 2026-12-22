"""CPU / GPU choice for PaddleOCR + PP-Structure (approved 2026-12-21: CPU default, switchable).

ocr.device: cpu | gpu. 'gpu' needs the paddlepaddle-gpu build (requirements-gpu.txt, separate .venv-gpu) with
CUDA 11.8 + cuDNN 8.6 and an NVIDIA GPU (target: RTX A2000 12 GB). When gpu is asked for but cannot be used,
the engine falls back to CPU with a reason code (ocr.gpu_fallback_to_cpu: true) or refuses to start (false).
Never silent: the result is logged (step 'device') and written into every output JSON as ocr_device.
Image preprocessing stays on CPU (the locked OpenCV build has no CUDA).
"""
from __future__ import annotations

from typing import Any

from stage1.config import ConfigError
from stage1.logging_setup import log_event

DEVICES = ("cpu", "gpu")


def probe_gpu(gpu_id: int) -> tuple[bool, str | None]:
    """(usable, reason code when not). Imports paddle; never raises."""
    try:
        import paddle
    except Exception:  # noqa: BLE001
        return False, "paddle_not_importable"
    try:
        if not paddle.device.is_compiled_with_cuda():
            return False, "paddle_cpu_build"
        n = paddle.device.cuda.device_count()
        if n <= 0:
            return False, "gpu_not_available"
        if gpu_id >= n:
            return False, "gpu_id_out_of_range"
        return True, None
    except Exception:  # noqa: BLE001 - driver / CUDA / cuDNN problems
        return False, "gpu_init_failed"


def resolve_device(cfg: dict, probe=None) -> dict[str, Any]:
    """Decide which device OCR runs on. Returns {requested, used, gpu_id, gpu_mem_mb, reasons}."""
    probe = probe or probe_gpu
    o = cfg["ocr"]
    requested = o.get("device", "cpu")
    if requested not in DEVICES:
        raise ConfigError(f"ocr.device must be one of {DEVICES}")
    gpu_id = int(o.get("gpu_id", 0))
    out = {"requested": requested, "used": "cpu", "gpu_id": None, "gpu_mem_mb": None, "reasons": []}
    if requested == "gpu":
        ok, why = probe(gpu_id)
        if ok:
            out.update(used="gpu", gpu_id=gpu_id, gpu_mem_mb=int(o.get("gpu_mem_mb", 4000)))
        elif o.get("gpu_fallback_to_cpu", True):
            out["reasons"] = [why, "fell_back_to_cpu"]
        else:
            log_event("device", status="error", reasons=[why])
            raise ConfigError(f"ocr.device is gpu but the GPU cannot be used ({why}); "
                              "install the GPU build (.venv-gpu) or set ocr.device: cpu")
    log_event("device", status=out["used"], reasons=out["reasons"] or None,
              gpu_id=-1 if out["gpu_id"] is None else out["gpu_id"],
              gpu_mem_mb=-1 if out["gpu_mem_mb"] is None else out["gpu_mem_mb"])
    return out


def apply_device_arg(cfg: dict, device: str | None) -> None:
    """--device cpu|gpu from a command line overrides ocr.device for that run only (config file unchanged)."""
    if device:
        if device not in DEVICES:
            raise ConfigError(f"--device must be one of {DEVICES}")
        cfg["ocr"]["device"] = device
