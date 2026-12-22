"""Stage 1 preprocessing, steps 1-7, in the agreed order. Each step is its own function; every parameter
comes from config.yaml. Thresholds are placeholders until tuned on real samples (by the user).

  quality (original) -> 1 resize_to_dpi -> 2 correct_perspective -> 3 to_gray + flatten_illumination
  -> 4 denoise -> 5 apply_clahe -> 6 deskew -> 7 binarize_sauvola (optional) -> quality gate

- Each step returns (image, info). info holds only numbers / booleans / fixed reason codes.
- preprocess_page() saves an image after every step ONLY when debug.enabled (default off):
  <debug.dir>/<doc_id>/p<NNN>/<NN>_<step>.png (document ID only, never the file name). Logs: doc ID, step,
  scores and timings only.
- The quality gate never stops processing: the page continues to OCR, the result travels with it.
- Nothing here depends on a language or script.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from stage1 import quality
from stage1.logging_setup import log_event


# --------------------------------------------------------------------------- step 1
def source_dpi(meta: dict[str, Any], cfg: dict) -> tuple[float, str]:
    """Best available DPI of the page image and where it came from."""
    if meta.get("dpi_trusted") and meta.get("dpi_reported"):
        return float(min(meta["dpi_reported"])), "metadata"
    if meta.get("effective_dpi"):
        return float(min(meta["effective_dpi"])), "embedded_image"
    if meta.get("render_dpi"):
        return float(meta["render_dpi"]), "render"
    return float(cfg["resize"]["assumed_photo_dpi"]), "assumed"


def resize_to_dpi(img: np.ndarray, meta: dict[str, Any], cfg: dict) -> tuple[np.ndarray, dict]:
    r = cfg["resize"]
    dpi, src = source_dpi(meta, cfg)
    scale = float(r["target_dpi"]) / dpi
    reasons = []
    if scale > r["max_upscale"]:
        scale, reasons = float(r["max_upscale"]), ["upscale_capped"]
    h, w = img.shape[:2]
    if max(h, w) * scale > r["max_long_side_px"]:
        scale, reasons = r["max_long_side_px"] / float(max(h, w)), reasons + ["long_side_capped"]
    if abs(scale - 1.0) <= r["tolerance"]:
        return img, {"applied": False, "scale": 1.0, "source_dpi": round(dpi, 1), "dpi_source": src,
                     "reasons": reasons + ["within_tolerance"]}
    interp = cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC
    out = cv2.resize(img, (max(1, round(w * scale)), max(1, round(h * scale))), interpolation=interp)
    return out, {"applied": True, "scale": round(scale, 4), "source_dpi": round(dpi, 1), "dpi_source": src,
                 "reasons": reasons}


# --------------------------------------------------------------------------- step 2
def _order_corners(pts: np.ndarray) -> np.ndarray:
    pts = pts.reshape(4, 2).astype(np.float32)
    s, d = pts.sum(axis=1), np.diff(pts, axis=1).ravel()
    return np.array([pts[np.argmin(s)], pts[np.argmin(d)], pts[np.argmax(s)], pts[np.argmax(d)]], np.float32)


def find_page_quad(img: np.ndarray, cfg: dict) -> tuple[np.ndarray | None, float]:
    """Largest convex 4-corner contour (in full-image coordinates) and its area ratio."""
    p = cfg["perspective"]
    gray = quality.to_gray_any(img)
    h, w = gray.shape[:2]
    scale = min(1.0, p["detect_long_side_px"] / float(max(h, w)))
    small = cv2.resize(gray, (max(1, round(w * scale)), max(1, round(h * scale))), interpolation=cv2.INTER_AREA)
    small = cv2.GaussianBlur(small, (5, 5), 0)
    edges = cv2.Canny(small, p["canny_low"], p["canny_high"])
    edges = cv2.dilate(edges, np.ones((3, 3), np.uint8), iterations=2)
    contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    best, best_area = None, 0.0
    total = float(small.shape[0] * small.shape[1])
    for c in sorted(contours, key=cv2.contourArea, reverse=True)[:10]:
        peri = cv2.arcLength(c, True)
        approx = cv2.approxPolyDP(c, p["approx_epsilon"] * peri, True)
        if len(approx) == 4 and cv2.isContourConvex(approx):
            area = cv2.contourArea(approx)
            if area > best_area:
                best, best_area = approx, area
    if best is None:
        return None, 0.0
    return _order_corners(best) / scale, best_area / total


def correct_perspective(img: np.ndarray, cfg: dict) -> tuple[np.ndarray, dict]:
    p = cfg["perspective"]
    if not p["enabled"]:
        return img, {"applied": False, "reasons": ["disabled"]}
    quad, ratio = find_page_quad(img, cfg)
    if quad is None:
        return img, {"applied": False, "area_ratio": 0.0, "reasons": ["no_quad_found"]}
    if ratio < p["min_area_ratio"]:
        return img, {"applied": False, "area_ratio": round(ratio, 4), "reasons": ["quad_too_small"]}
    if ratio > p["max_area_ratio"]:
        return img, {"applied": False, "area_ratio": round(ratio, 4), "reasons": ["quad_is_image_border"]}
    tl, tr, br, bl = quad
    width = int(round(max(np.linalg.norm(tr - tl), np.linalg.norm(br - bl))))
    height = int(round(max(np.linalg.norm(bl - tl), np.linalg.norm(br - tr))))
    dst = np.array([[0, 0], [width - 1, 0], [width - 1, height - 1], [0, height - 1]], np.float32)
    m = cv2.getPerspectiveTransform(quad.astype(np.float32), dst)
    out = cv2.warpPerspective(img, m, (width, height), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
    return out, {"applied": True, "area_ratio": round(ratio, 4), "out_w": width, "out_h": height, "reasons": []}


# --------------------------------------------------------------------------- step 3
def to_gray(img: np.ndarray) -> tuple[np.ndarray, dict]:
    return quality.to_gray_any(img).copy(), {"applied": img.ndim == 3}


def flatten_illumination(gray: np.ndarray, cfg: dict) -> tuple[np.ndarray, dict]:
    """gray / background * 255, background = GaussianBlur(closing(gray)). Removes shadows / uneven light."""
    c = cfg["illumination"]
    k = int(c["close_kernel"])
    bg = cv2.morphologyEx(gray, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (k, k)))
    bk = int(c["blur_kernel"])
    bg = cv2.GaussianBlur(bg, (bk, bk), 0).astype(np.float32)
    out = cv2.divide(gray.astype(np.float32), np.maximum(bg, 1.0), scale=255.0)
    out = np.clip(out, 0, 255).astype(np.uint8)
    return out, {"applied": True, "background_std_before": round(float(bg.std()), 2)}


# --------------------------------------------------------------------------- step 4
def denoise(gray: np.ndarray, cfg: dict) -> tuple[np.ndarray, dict]:
    d = cfg["denoise"]
    if d["method"] == "median":
        return cv2.medianBlur(gray, int(d["median_ksize"])), {"applied": True, "method": "median"}
    out = cv2.fastNlMeansDenoising(gray, None, h=float(d["nlm_h"]), templateWindowSize=int(d["nlm_template_window"]),
                                   searchWindowSize=int(d["nlm_search_window"]))
    return out, {"applied": True, "method": "nlm"}


# --------------------------------------------------------------------------- step 5
def apply_clahe(gray: np.ndarray, cfg: dict) -> tuple[np.ndarray, dict]:
    c = cfg["clahe"]
    t = int(c["tile_grid"])
    out = cv2.createCLAHE(clipLimit=float(c["clip_limit"]), tileGridSize=(t, t)).apply(gray)
    return out, {"applied": True, "std_before": round(float(gray.std()), 2), "std_after": round(float(out.std()), 2)}


# --------------------------------------------------------------------------- step 6
def _rotate(img: np.ndarray, angle_deg: float, border: int = 255) -> np.ndarray:
    """Rotate counter-clockwise by angle_deg around the centre, enlarging the canvas so nothing is cut."""
    h, w = img.shape[:2]
    m = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), angle_deg, 1.0)
    cos, sin = abs(m[0, 0]), abs(m[0, 1])
    nw, nh = int(h * sin + w * cos), int(h * cos + w * sin)
    m[0, 2] += nw / 2.0 - w / 2.0
    m[1, 2] += nh / 2.0 - h / 2.0
    return cv2.warpAffine(img, m, (nw, nh), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_CONSTANT,
                          borderValue=border)


def estimate_skew(gray: np.ndarray, cfg: dict) -> tuple[float, float]:
    """Angle (degrees, counter-clockwise rotation that straightens the text) by projection-profile search:
    the angle at which horizontal row sums of the ink mask vary most. Returns (angle, confidence 0..1)."""
    d = cfg["deskew"]
    h, w = gray.shape[:2]
    scale = min(1.0, d["detect_long_side_px"] / float(max(h, w)))
    small = cv2.resize(gray, (max(1, round(w * scale)), max(1, round(h * scale))), interpolation=cv2.INTER_AREA)
    _, ink = cv2.threshold(small, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    if ink.mean() < 0.5:  # (0..255 scale) practically no ink
        return 0.0, 0.0

    def score(a: float) -> float:
        rot = _rotate(ink, a, border=0)
        return float(np.var(rot.sum(axis=1, dtype=np.float64)))

    mx = float(d["max_angle_deg"])
    coarse = np.arange(-mx, mx + 1e-9, float(d["coarse_step_deg"]))
    scores = [score(a) for a in coarse]
    best = float(coarse[int(np.argmax(scores))])
    fine = np.arange(best - d["coarse_step_deg"], best + d["coarse_step_deg"] + 1e-9, float(d["fine_step_deg"]))
    fscores = [score(a) for a in fine]
    best = float(fine[int(np.argmax(fscores))])
    conf = 0.0 if max(scores) <= 0 else 1.0 - float(np.median(scores)) / float(max(scores))
    return best, round(conf, 4)


def deskew(gray: np.ndarray, cfg: dict) -> tuple[np.ndarray, dict]:
    d = cfg["deskew"]
    angle, conf = estimate_skew(gray, cfg)
    if abs(angle) < d["min_angle_deg"]:
        return gray, {"applied": False, "angle_deg": round(angle, 2), "confidence": conf, "reasons": ["below_min_angle"]}
    if abs(angle) >= d["max_angle_deg"] - 1e-6:
        return gray, {"applied": False, "angle_deg": round(angle, 2), "confidence": conf,
                      "reasons": ["at_search_limit"]}
    return _rotate(gray, angle), {"applied": True, "angle_deg": round(angle, 2), "confidence": conf, "reasons": []}


# --------------------------------------------------------------------------- step 7
def sauvola_threshold(gray: np.ndarray, window_size: int, k: float, r: float = 127.5) -> np.ndarray:
    """Sauvola threshold T = m * (1 + k * (s / r - 1)) with local mean m and std s over a window.

    OpenCV box filters in float64 with BORDER_REFLECT_101, which is the same edge rule as scikit-image's
    numpy 'reflect' padding; r = 127.5 = half the uint8 range, scikit-image's default. The scikit-image
    version is kept in the tests as the reference (pixel-equal on synthetic pages, borders included)."""
    g = gray.astype(np.float64)
    m = cv2.boxFilter(g, cv2.CV_64F, (window_size, window_size), normalize=True,
                      borderType=cv2.BORDER_REFLECT_101)
    m2 = cv2.boxFilter(g * g, cv2.CV_64F, (window_size, window_size), normalize=True,
                       borderType=cv2.BORDER_REFLECT_101)
    s = np.sqrt(np.clip(m2 - m * m, 0, None))
    return m * (1 + k * ((s / r) - 1))


def binarize_sauvola(gray: np.ndarray, cfg: dict) -> tuple[np.ndarray | None, dict]:
    """Runs only when binarize.enabled is true."""
    b = cfg["binarize"]
    if not b["enabled"]:
        return None, {"applied": False, "reasons": ["disabled"]}
    t = sauvola_threshold(gray, int(b["window_size"]), float(b["k"]))
    out = np.where(gray > t, 255, 0).astype(np.uint8)
    return out, {"applied": True, "ink_ratio": round(float((out == 0).mean()), 4)}


# --------------------------------------------------------------------------- page runner
STEP_ORDER = ["00_original", "01_resize", "02_perspective", "03a_gray", "03b_flatten", "04_denoise",
              "05_clahe", "06_deskew", "07_binarize"]


def _save_debug(debug_root: Path | None, doc_id: str, page: int, name: str, img: np.ndarray | None) -> None:
    """Only when debug.enabled. Logs that debug mode wrote an image: document ID and step only (no path)."""
    if debug_root is None or img is None:
        return
    folder = debug_root / doc_id / f"p{page:03d}"
    folder.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(folder / f"{name}.png"), img)
    log_event("debug_image_" + name, doc=doc_id, page=page, status="done")


def preprocess_page(img: np.ndarray, meta: dict[str, Any], cfg: dict, doc_id: str, page: int,
                    keep_steps: bool = False) -> dict[str, Any]:
    """Run steps 1-7 + quality gate on one page image (BGR or gray). Returns gray, binary (or None), per-step
    info + timings, and the quality result. Never raises for an odd image size; never stops on a failed gate.
    keep_steps (tools/document_viewer.py only): also return step_images {step: image} IN MEMORY; nothing is
    written to disk by this flag."""
    debug_root = Path(cfg["debug"]["dir"]) if cfg["debug"]["enabled"] else None
    steps: dict[str, dict] = {}
    step_images: dict[str, np.ndarray | None] = {"00_original": img} if keep_steps else {}
    t_all = time.perf_counter()

    def run(name: str, fn, *args):
        t0 = time.perf_counter()
        out, info = fn(*args)
        info["ms"] = round((time.perf_counter() - t0) * 1000, 1)
        steps[name] = info
        _save_debug(debug_root, doc_id, page, name, out)
        if keep_steps:
            step_images[name] = out
        scores = {k: v for k, v in info.items() if isinstance(v, (int, float, bool)) and not isinstance(v, str)}
        log_event(name.split("_", 1)[1], doc=doc_id, page=page,
                  status="applied" if info.get("applied") else "skipped",
                  reasons=info.get("reasons") or None, **scores)
        return out

    # quality measured on the ORIGINAL, before anything else
    t0 = time.perf_counter()
    q_original = quality.measure_original(img, meta, cfg)
    _save_debug(debug_root, doc_id, page, "00_original", img)
    q_ms = round((time.perf_counter() - t0) * 1000, 1)

    x = run("01_resize", resize_to_dpi, img, meta, cfg)
    x = run("02_perspective", correct_perspective, x, cfg)
    g = run("03a_gray", to_gray, x)
    g = run("03b_flatten", flatten_illumination, g, cfg)
    g = run("04_denoise", denoise, g, cfg)
    g = run("05_clahe", apply_clahe, g, cfg)
    g = run("06_deskew", deskew, g, cfg)
    binary = run("07_binarize", binarize_sauvola, g, cfg)

    verdict = quality.gate(q_original, cfg)
    q = dict(q_original)
    if cfg["quality"].get("record_brightness_after", True):
        q["brightness_after"] = round(float(g.mean()), 2)
    q.update(verdict)
    q["ms"] = q_ms
    total_ms = round((time.perf_counter() - t_all) * 1000, 1)
    log_event("quality_gate", doc=doc_id, page=page, status=q["status"], reasons=q["reasons"] or None,
              blur=q["blur_laplacian_var"], short_side_px=q["short_side_px"],
              brightness_original=q["brightness_original"], brightness_after=q.get("brightness_after", -1.0),
              dpi=-1.0 if q["effective_dpi"] is None else q["effective_dpi"])
    log_event("preprocess", doc=doc_id, page=page, status="done", total_ms=total_ms)
    out = {"gray": g, "binary": binary, "steps": steps, "quality": q, "total_ms": total_ms}
    if keep_steps:
        out["step_images"] = step_images
    return out
