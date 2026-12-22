"""Stage 1, build step 4: OCR per page on the PREPROCESSED image (PaddleOCR 2.9.1, offline models only).

- Recognition model chosen PER SCRIPT from config (ocr.rec_models). A page whose script has no installed model
  (devanagari, telugu today) gets needs_review, reason model_not_installed, and no OCR is run. Never skipped
  silently: the page result says so.
- Page script rule: ocr.script_override if set; else the dominant letter script of the page's own text layer
  (PDF pages that went to OCR, e.g. legacy fonts or garbage layers, still report their scripts) when it is
  >= 50% of letters; else ocr.default_script. Scanned images have no script signal before OCR (open item).
- Variants: OCR on gray, and on binary when ocr.compare_variants and binarization is on; keep the variant with
  the higher mean confidence. Both means are recorded.
- Every item carries confidence; items below ocr.confidence_threshold are needs_review. PaddleOCR's drop_score
  is 0.0, so low-confidence text is kept and flagged, never dropped.
- Boxes are pixels of the preprocessed image (bbox_units "px"). Text-layer items stay in PDF points ("pt").
  Conversion only in stage1/units.py.
- No automatic model download (stage1/offline_models). Logs: doc ID, page, step, codes, scores, timings only.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import numpy as np

from stage1.config import rec_model_for
from stage1.logging_setup import log_event, silence_third_party

ROOT = Path(__file__).resolve().parents[1]


def _abs(path: str) -> str:
    p = Path(path)
    return str(p if p.is_absolute() else ROOT / p)


class OcrEngine:
    """Loads PaddleOCR / PPStructure lazily, one recogniser per script. Reuse one engine per process."""

    def __init__(self, cfg: dict):
        import os

        # cap CPU math threads BEFORE paddle loads (resolve_device imports it): Paddle/MKL read these at load time
        n = str(int(cfg["ocr"].get("cpu_threads", 4)))
        for var in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
            os.environ.setdefault(var, n)
        from stage1.device import resolve_device

        self.cfg = cfg
        self._text: dict[str, Any] = {}
        self._structure = None
        self.device = resolve_device(cfg)          # cpu | gpu actually used (+ fallback reasons)
        if not cfg["ocr"]["allow_model_download"]:
            from stage1.offline_models import disable_auto_download

            disable_auto_download(formula_enabled=False)

    def _common(self, rec: dict) -> dict:
        o = self.cfg["ocr"]
        gpu = self.device["used"] == "gpu"
        dev = dict(use_gpu=gpu)
        if gpu:
            dev.update(gpu_id=int(self.device["gpu_id"]), gpu_mem=int(self.device["gpu_mem_mb"]))
        if not gpu:
            dev.update(enable_mkldnn=False, cpu_threads=int(o.get("cpu_threads", 4)))
        return dict(lang=rec["lang"], show_log=False, **dev,
                    det_model_dir=_abs(o["det_model_dir"]), rec_model_dir=_abs(rec["rec_model_dir"]),
                    det_limit_side_len=int(o["det_limit_side_len"]), det_limit_type=o["det_limit_type"],
                    drop_score=float(o["drop_score"]), rec_batch_num=int(o["rec_batch_num"]))

    def retry_engine(self) -> "OcrEngine":
        """Same engine settings with detection at ocr.retry_det_limit_side_len (used once after an engine error).
        Shares the device decision; loads its own small-detection PaddleOCR lazily."""
        if getattr(self, "_retry", None) is None:
            import copy

            c = copy.deepcopy(self.cfg)
            c["ocr"]["det_limit_side_len"] = int(c["ocr"].get("retry_det_limit_side_len", 960))
            r = OcrEngine.__new__(OcrEngine)
            r.cfg, r._text, r._structure, r.device, r._retry = c, {}, None, self.device, None
            self._retry = r
        return self._retry

    def text(self, script: str):
        """PaddleOCR for this script, or None when no model is installed for it."""
        rec = rec_model_for(self.cfg, script)
        if rec is None:
            return None
        if script not in self._text:
            from paddleocr import PaddleOCR

            self._text[script] = PaddleOCR(use_angle_cls=True, cls_model_dir=_abs(self.cfg["ocr"]["cls_model_dir"]),
                                           **self._common(rec))
            silence_third_party(self.cfg["logging"]["third_party_level"])
        return self._text[script]

    def structure(self, script: str):
        rec = rec_model_for(self.cfg, script)
        if rec is None:
            return None
        if self._structure is None:
            from paddleocr import PPStructure

            self._structure = PPStructure(table=True, layout=True, ocr=True, recovery=False, formula=False,
                                          table_model_dir=_abs(self.cfg["ocr"]["table_model_dir"]),
                                          layout_model_dir=_abs(self.cfg["ocr"]["layout_model_dir"]),
                                          **self._common(rec))
            silence_third_party(self.cfg["logging"]["third_party_level"])
        return self._structure


# --------------------------------------------------------------------------- script choice
def choose_script(text_layer: dict | None, cfg: dict) -> tuple[str, str]:
    """(script, source). source: override | text_layer | default."""
    o = cfg["ocr"]
    if o.get("script_override"):
        return o["script_override"], "override"
    scripts = (text_layer or {}).get("scripts") or {}
    letters = {k: v for k, v in scripts.items() if k not in ("digits", "other")}
    if letters:
        total = sum(letters.values())
        best = max(letters, key=letters.get)
        if total > 0 and letters[best] / total >= 0.5 and best in (o.get("rec_models") or {}):
            return best, "text_layer"
    return o["default_script"], "default"


# --------------------------------------------------------------------------- OCR
def _bbox(poly) -> list[float]:
    xs = [float(p[0]) for p in poly]
    ys = [float(p[1]) for p in poly]
    return [round(min(xs), 1), round(min(ys), 1), round(max(xs), 1), round(max(ys), 1)]


def ocr_image(engine_text, img: np.ndarray, cfg: dict) -> list[dict]:
    """Run PaddleOCR on one image. Items in reading order (top-to-bottom, left-to-right)."""
    thr = float(cfg["ocr"]["confidence_threshold"])
    res = engine_text.ocr(img, det=True, rec=True, cls=True)
    lines = (res[0] if res else None) or []
    items = []
    for poly, (text, conf) in lines:
        conf = float(conf)
        items.append({"text": text, "bbox": _bbox(poly), "polygon": [[round(float(x), 1), round(float(y), 1)]
                                                                      for x, y in poly],
                      "bbox_units": "px", "coordinate_space": "preprocessed_image",
                      "confidence": round(conf, 4), "confidence_source": "ocr",
                      "needs_review": conf < thr})
    items.sort(key=lambda it: (round((it["bbox"][1] + it["bbox"][3]) / 2 / 10), it["bbox"][0]))
    return items


def _mean_conf(items: list[dict]) -> float:
    return float(np.mean([it["confidence"] for it in items])) if items else 0.0


def ocr_page(engine: OcrEngine, prep: dict, text_layer: dict | None, cfg: dict, doc_id: str,
             page: int) -> dict[str, Any]:
    """OCR one preprocessed page. Always returns a result with status + reasons (never skips silently)."""
    t0 = time.perf_counter()
    script, source = choose_script(text_layer, cfg)
    out: dict[str, Any] = {"script": script, "script_source": source, "items": [], "variant_used": None,
                           "variant_mean_confidence": {}, "status": "ok", "reasons": []}
    eng = engine.text(script)
    if eng is None:
        out.update(status="needs_review", reasons=["model_not_installed"])
        out["ms"] = round((time.perf_counter() - t0) * 1000, 1)
        log_event("ocr", doc=doc_id, page=page, status="needs_review",
                  reasons=["model_not_installed", f"script_{script}"], ms=out["ms"])
        return out
    variants = {"gray": prep["gray"]}
    if cfg["ocr"]["compare_variants"] and prep.get("binary") is not None:
        variants["binary"] = prep["binary"]
    results = {}
    for name, img in variants.items():
        t1 = time.perf_counter()
        results[name] = ocr_image(eng, img, cfg)
        out["variant_mean_confidence"][name] = round(_mean_conf(results[name]), 4)
        out.setdefault("variant_ms", {})[name] = round((time.perf_counter() - t1) * 1000, 1)
    best = max(results, key=lambda n: (out["variant_mean_confidence"][n], n == "gray"))
    out["variant_used"], out["items"] = best, results[best]
    low = sum(1 for it in out["items"] if it["needs_review"])
    if not out["items"]:
        out.update(status="needs_review", reasons=["no_text_found"])
    elif low:
        out.update(status="needs_review", reasons=["low_confidence_items"])
    out["low_confidence_count"] = low
    out["ms"] = round((time.perf_counter() - t0) * 1000, 1)
    log_event("ocr", doc=doc_id, page=page, status=out["status"],
              reasons=out["reasons"] + [f"script_{script}", f"script_from_{source}", f"variant_{best}"],
              items=len(out["items"]), low_confidence=low,
              mean_conf_gray=out["variant_mean_confidence"].get("gray", -1.0),
              mean_conf_binary=out["variant_mean_confidence"].get("binary", -1.0), ms=out["ms"])
    return out


# --------------------------------------------------------------------------- text-layer pages
def text_layer_items(text_items: list[dict], analysis: dict, cfg: dict) -> list[dict]:
    """Give text-layer lines a confidence (the page cleanliness score; a text layer has no OCR score) and the
    needs_review flag. Boxes stay in PDF points."""
    thr = float(cfg["ocr"]["confidence_threshold"])
    conf = float(analysis.get("cleanliness_score", 0.0))
    out = []
    for it in text_items or []:
        item = dict(it)
        item.update(confidence=round(conf, 4), confidence_source="text_layer_cleanliness",
                    needs_review=conf < thr, coordinate_space="pdf_page")
        out.append(item)
    return out
