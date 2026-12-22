"""Quality gate (Stage 1). All thresholds in config.yaml `quality:` are PLACEHOLDERS until tuned on real samples.

Measured on the ORIGINAL image (before any processing):
  - resolution: pixel size (short side) and, when known and trusted, effective DPI
  - brightness: mean gray level
  - blur: variance of the Laplacian on a COPY of the original resized to a fixed working size
    (quality.blur_working_long_side_px), because the score depends on image size. For the measurement
    only, the contrast of that copy is normalised first (percentile stretch, capped gain), because the
    Laplacian variance also falls with contrast. The original and all later steps are never changed by this.
Measured again AFTER preprocessing: brightness (recorded, not gated).

Verdict: "ok" or "needs_review" with reason "rescan_required" plus the failing check codes
(blur_low, resolution_low, dpi_low, too_dark, too_bright). A failed gate does NOT stop processing:
the page still goes through OCR and this result travels with it.
"""
from __future__ import annotations

from typing import Any

import cv2
import numpy as np


def to_gray_any(img: np.ndarray) -> np.ndarray:
    if img.ndim == 2:
        return img
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)


def blur_score(img: np.ndarray, working_long_side: int, cfg: dict | None = None) -> float:
    """Variance of the Laplacian on a COPY resized so its long side == working_long_side, with the copy's
    contrast normalised when quality.blur_normalize_contrast is true. Never modifies `img`."""
    return blur_measure(img, working_long_side, cfg)["score"]


def blur_measure(img: np.ndarray, working_long_side: int, cfg: dict | None = None) -> dict[str, float]:
    q = (cfg or {}).get("quality", {})
    gray = to_gray_any(img)
    h, w = gray.shape[:2]
    scale = working_long_side / float(max(h, w))
    interp = cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC
    work = cv2.resize(gray, (max(1, round(w * scale)), max(1, round(h * scale))),
                      interpolation=interp).astype(np.float32)          # a copy; the original is untouched
    gain, rng = 1.0, float(work.max() - work.min())
    if q.get("blur_normalize_contrast", False):
        p_lo, p_hi = q.get("blur_contrast_percentiles", [1, 99])
        lo, hi = (float(v) for v in np.percentile(work, [p_lo, p_hi]))
        rng = hi - lo
        if rng >= float(q.get("blur_min_range", 20)):
            gain = min(float(q.get("blur_max_gain", 8.0)), 255.0 / rng)
            work = (work - lo) * gain
    return {"score": float(cv2.Laplacian(work, cv2.CV_32F).var()), "contrast_gain": round(gain, 3),
            "contrast_range": round(rng, 2)}


def known_dpi(meta: dict[str, Any]) -> float | None:
    """A DPI we may use for the resolution check: trusted metadata or the embedded-image effective DPI.
    Render DPI is NOT used (a rendered page has whatever DPI we asked for)."""
    if meta.get("dpi_trusted") and meta.get("dpi_reported"):
        return float(min(meta["dpi_reported"]))
    if meta.get("effective_dpi"):
        return float(min(meta["effective_dpi"]))
    return None


def measure_original(img: np.ndarray, meta: dict[str, Any], cfg: dict) -> dict[str, Any]:
    q = cfg["quality"]
    gray = to_gray_any(img)
    h, w = gray.shape[:2]
    dpi = known_dpi(meta)
    return {
        "width_px": int(w), "height_px": int(h), "short_side_px": int(min(h, w)),
        "effective_dpi": None if dpi is None else round(dpi, 1),
        "brightness_original": round(float(gray.mean()), 2),
        **_blur_fields(gray, cfg),
    }


def _blur_fields(gray: np.ndarray, cfg: dict) -> dict[str, Any]:
    q = cfg["quality"]
    b = blur_measure(gray, int(q["blur_working_long_side_px"]), cfg)
    return {"blur_laplacian_var": round(b["score"], 2), "blur_working_long_side_px": int(q["blur_working_long_side_px"]),
            "blur_contrast_normalised": bool(q.get("blur_normalize_contrast", False)),
            "blur_contrast_gain": b["contrast_gain"], "blur_contrast_range": b["contrast_range"]}


def gate(metrics: dict[str, Any], cfg: dict) -> dict[str, Any]:
    """Decide ok / needs_review from ORIGINAL metrics. Never blocks processing."""
    q = cfg["quality"]
    checks = []
    if metrics["blur_laplacian_var"] < q["min_laplacian_var"]:
        checks.append("blur_low")
    if metrics["short_side_px"] < q["min_short_side_px"]:
        checks.append("resolution_low")
    if metrics["effective_dpi"] is not None and metrics["effective_dpi"] < q["min_effective_dpi"]:
        checks.append("dpi_low")
    if metrics["brightness_original"] < q["brightness_min"]:
        checks.append("too_dark")
    if metrics["brightness_original"] > q["brightness_max"]:
        checks.append("too_bright")
    return {"status": "needs_review" if checks else "ok",
            "reasons": (["rescan_required"] + checks) if checks else [],
            "failed_checks": checks,
            "thresholds_are_placeholders": True}
