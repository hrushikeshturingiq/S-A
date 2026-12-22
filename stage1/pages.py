"""Stage 1 page assembly: intake result -> preprocess -> OCR -> tables -> one JSON-ready dict per document.

The document JSON (output/<doc_id>.json) CONTAINS DOCUMENT TEXT. It is written only under paths.output_dir
(gitignored) and is never logged or printed. Logs carry IDs, steps, codes, scores and timings only.

Verdicts stay ok / needs_review / needs_password. A page is needs_review when intake, the quality gate, OCR
(low-confidence items, no text, model_not_installed) or the table step says so; reasons are merged and kept.
Never claims 100% accuracy: every field carries a confidence and the threshold that was applied.
"""
from __future__ import annotations

from typing import Any

from stage1.logging_setup import log_event
from stage1.ocr import OcrEngine, ocr_page, text_layer_items
from stage1.preprocess import preprocess_page
from stage1.tables import extract_page_tables
from stage1.units import add_common_boxes, page_px_dpi


def is_scan(p, cfg: dict) -> bool:
    """Preprocessing + quality gate are for SCANS only (user rule 2026-12-21).
    Scan = an image file, a PDF page whose original is its embedded scan image, or a rendered PDF page whose
    images still cover more than pdf.max_image_cover_ratio of it (e.g. a scan stored as strips or rotated).
    A rendered page that is mostly text (born-digital, sent to OCR for a sparse / legacy-font / garbled text
    layer) is NOT a scan: no preprocessing, no rescan check."""
    src = (p.image_meta or {}).get("original_source")
    if src in ("image_file", "embedded_image"):
        return True
    cover = float((p.text_layer or {}).get("image_area_ratio", 0.0) or 0.0)
    return src == "rendered" and cover > float(cfg["pdf"]["max_image_cover_ratio"])


def _no_preprocess(p, cfg: dict, reason: str = "not_a_scan") -> dict[str, Any]:
    """OCR on the page image as it is (gray only, no binary variant): born-digital pages, or every page when
    preprocess.enabled is false (evaluation runs: preprocessing off vs on)."""
    import cv2

    img = p.image
    gray = img if img.ndim == 2 else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    dpi = float((p.image_meta or {}).get("render_dpi") or cfg["pdf"]["render_dpi"])
    return {"gray": gray, "binary": None,
            "steps": {"01_resize": {"applied": False, "scale": 1.0, "source_dpi": dpi, "dpi_source": "render"}},
            "quality": {"status": "ok", "reasons": [], "checked": False, "not_checked_reason": reason},
            "total_ms": 0.0}


def _merge(status: str, reasons: list[str], new_status: str, new_reasons: list[str]) -> str:
    for r in new_reasons:
        if r not in reasons:
            reasons.append(r)
    return "needs_review" if "needs_review" in (status, new_status) else status


def process_page(p, doc, cfg: dict, engine: OcrEngine, pdf_bytes: bytes | None,
                 keep_image: bool = False) -> dict[str, Any]:
    """One PageRecord -> page dict. Never drops a page: unreadable pages keep their status and reasons.
    keep_image (tools/table_viewer.py only): page["_image"] = the image the OCR/table boxes refer to. Never
    set for JSON output."""
    page: dict[str, Any] = {"page": p.page, "source": p.source, "status": p.status, "reasons": list(p.reasons),
                            "extraction_method": None, "attempts": p.attempts, "quality": None,
                            "text_layer_check": p.text_layer, "items": [], "tables": None,
                            "confidence_threshold": float(cfg["ocr"]["confidence_threshold"])}
    px_dpi = None
    if p.method == "needs_ocr" and p.image is not None:
        scan = is_scan(p, cfg)
        enabled = bool(cfg.get("preprocess", {}).get("enabled", True))
        if scan and enabled:
            prep = preprocess_page(p.image, p.image_meta, cfg, doc.doc_id, p.page)
        else:
            reason = "not_a_scan" if not scan else "preprocess_disabled"
            prep = _no_preprocess(p, cfg, reason)
            log_event("preprocess", doc=doc.doc_id, page=p.page, status="skipped", reasons=[reason])
        page["preprocessed"] = scan and enabled
        px_dpi, dpi_src = page_px_dpi(prep["steps"], cfg)
        o = _ocr_with_retry(engine, prep, p, cfg, doc.doc_id)
        page.update(extraction_method="ocr", quality=prep["quality"], preprocess_steps=prep["steps"],
                    items=o["items"], script=o["script"], script_source=o["script_source"],
                    ocr_variant_used=o["variant_used"], ocr_variant_mean_confidence=o["variant_mean_confidence"],
                    px_dpi=round(px_dpi, 1), px_dpi_source=dpi_src)
        page["status"] = _merge(page["status"], page["reasons"], prep["quality"]["status"], prep["quality"]["reasons"])
        page["status"] = _merge(page["status"], page["reasons"], o["status"], o["reasons"])
        if keep_image:
            page["_image"] = prep[o["variant_used"]] if o["variant_used"] is not None else prep["gray"]
        if o["variant_used"] is not None:
            page["tables"] = extract_page_tables(cfg, doc.doc_id, p.page, ocr_items=o["items"],
                                                 image=prep[o["variant_used"]],
                                                 structure_engine=_structure_or_none(engine, o["script"], doc.doc_id, p.page))
        else:   # no OCR ran (model_not_installed): tables need OCR too; say so instead of skipping silently
            page["tables"] = {"method": cfg["tables"]["method"], "primary_used": None, "tables": [],
                              "by_method": {}, "reasons": o["reasons"]}
    elif p.method == "text_layer":
        a = p.text_layer or {}
        items = text_layer_items(p.text_items or [], a, cfg)
        page.update(extraction_method="text_layer", items=items, scripts=a.get("scripts"))
        if any(it["needs_review"] for it in items):
            page["status"] = _merge(page["status"], page["reasons"], "needs_review", ["low_confidence_items"])
        page["tables"] = extract_page_tables(cfg, doc.doc_id, p.page, text_items=items, pdf_bytes=pdf_bytes,
                                             page_index=p.page - 1,
                                             page_conf=float(a.get("cleanliness_score", 0.0)))
    else:
        page["status"] = _merge(page["status"], page["reasons"], "needs_review", [])
    prim = page["tables"] or {}
    if any(t["needs_review"] for t in prim.get("tables", [])):
        page["status"] = _merge(page["status"], page["reasons"], "needs_review", ["table_needs_review"])
    add_common_boxes(page["items"], cfg, px_dpi)
    if page["tables"]:
        add_common_boxes(page["tables"], cfg, px_dpi)
    return page


def _err_code(e: BaseException) -> str:
    return "ocr_engine_error_memory" if "primitive" in str(e) or isinstance(e, MemoryError) else "ocr_engine_error"


def _ocr_with_retry(engine, prep, p, cfg, doc_id):
    """OCR a page; an engine error (e.g. Paddle/oneDNN 'could not create a primitive') gets ONE retry at
    ocr.retry_det_limit_side_len, then needs_review with a reason code. Never stops the run."""
    try:
        return ocr_page(engine, prep, p.text_layer, cfg, doc_id, p.page)
    except Exception as e:  # noqa: BLE001
        code = _err_code(e)
    log_event("ocr", doc=doc_id, page=p.page, status="needs_review", reasons=[code, "ocr_retry_smaller"])
    try:
        retry = engine.retry_engine() if engine is not None and hasattr(engine, "retry_engine") else None
        if retry is not None:
            o = ocr_page(retry, prep, p.text_layer, retry.cfg, doc_id, p.page)
            o["reasons"] = list(o.get("reasons", [])) + ["ocr_retried_smaller_detection"]
            return o
    except Exception as e2:  # noqa: BLE001
        code = _err_code(e2)
    log_event("ocr", doc=doc_id, page=p.page, status="needs_review", reasons=[code])
    return {"script": None, "script_source": None, "items": [], "variant_used": None,
            "variant_mean_confidence": {}, "status": "needs_review", "reasons": [code]}


def _structure_or_none(engine, script, doc_id, page):
    """PP-Structure engine, or None when it cannot be created (tables then fall back to the other methods)."""
    try:
        return engine.structure(script)
    except Exception:  # noqa: BLE001
        log_event("tables", doc=doc_id, page=page, status="needs_review", reasons=["structure_engine_error"])
        return None


def process_document(doc, cfg: dict, engine: OcrEngine, pdf_bytes: bytes | None = None,
                     progress=None) -> dict[str, Any]:
    """progress (optional): called before each page as progress(page_no, n_pages, action) - numbers/codes only."""
    pages = []
    for i, p in enumerate(doc.pages, 1):
        if progress:
            progress(i, len(doc.pages), "ocr" if p.method == "needs_ocr" else "text_layer")
        pages.append(process_page(p, doc, cfg, engine, pdf_bytes))
    status = doc.status
    if status != "needs_password" and any(pg["status"] == "needs_review" for pg in pages):
        status = "needs_review"
    reasons = list(doc.reasons)
    if status == "needs_review" and doc.status == "ok" and "page_needs_review" not in reasons:
        reasons.append("page_needs_review")
    return {"doc_id": doc.doc_id, "sha256": doc.sha256, "size_bytes": doc.size_bytes, "kind": doc.kind,
            "declared_kind": doc.declared_kind, "status": status, "reasons": reasons, "warnings": doc.warnings,
            "attempts": doc.attempts, "page_count": doc.page_count, "pages": pages,
            "sheets": doc.sheets, "sheet_counts": doc.sheet_counts,
            "units_note": "bbox in its own unit (bbox_units: px = preprocessed image, pt = PDF points); "
                          "bbox_common in units.common, converted only in stage1/units.py",
            "accuracy_note": "confidence is reported per field; results are not guaranteed correct"}
