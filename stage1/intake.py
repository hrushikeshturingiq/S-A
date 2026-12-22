"""Stage 1 intake: find input files, identify them by CONTENT, give each a content-hash document ID, load pages.

Verdicts (document and page): only "ok", "needs_review", "needs_password".
Rules:
- Never decide on format alone. The real content type (magic bytes) is used; a name/content mismatch is a
  WARNING. No file gets a final verdict until every applicable step was tried. Nothing is deleted or skipped:
  every file gets a Document with status, reason codes, warnings and the list of attempts made.
- Supported content: JPEG, PNG, TIFF (multi-page), PDF, Excel (xlsx/xlsm via openpyxl, xls via xlrd;
  stage1/excel.py, run in a worker process with a time limit).
- Document ID = "doc_" + first N hex chars of SHA256(file bytes). Logs/JSON use the ID, never the file name.
  The ID -> file name table lives in output/doc_index.csv (gitignored).
- Images: EXIF rotation read, reported and applied; DPI reported and judged, never trusted blindly.
- PDFs are untrusted: size / page-count limits, per-page time limit (worker process, killed on timeout).
  Encrypted -> needs_password. Damaged -> repair attempts first; still unreadable -> needs_review + attempts.
- Decision per PAGE: each PDF page is "text_layer" or "needs_ocr" (stage1.pdf_text.analyze_page).
- Nothing here depends on a language: types come from bytes, text checks are script-neutral (pdf_text).
"""
from __future__ import annotations

import csv
import hashlib
import io
import multiprocessing as mp
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from stage1.logging_setup import log_event

MM_PER_INCH = 25.4
EXIF_ORIENTATION_TAG = 0x0112
OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
VERDICTS = ("ok", "needs_review", "needs_password")


# --------------------------------------------------------------------------- data classes
@dataclass
class PageRecord:
    page: int                                  # 1-based
    source: str                                # "image_file" | "pdf"
    status: str = "ok"                         # "ok" | "needs_review"
    method: str | None = None                  # "text_layer" | "needs_ocr" | None (page could not be read)
    reasons: list[str] = field(default_factory=list)
    attempts: list[dict] = field(default_factory=list)
    text_layer: dict[str, Any] | None = None   # analyze_page() result (PDF pages)
    text_items: list[dict] | None = None       # text-layer lines (only when method == "text_layer")
    image: np.ndarray | None = None            # BGR uint8 "original" image (only when method == "needs_ocr")
    image_meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class Document:
    doc_id: str
    sha256: str
    size_bytes: int
    kind: str | None = None                    # content type: jpeg|png|tiff|pdf|xlsx|xls|encrypted_office|...
    declared_kind: str | None = None           # type implied by the file extension (warning only)
    status: str = "ok"                         # "ok" | "needs_review" | "needs_password"
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    attempts: list[dict] = field(default_factory=list)   # [{"step": code, "result": code}, ...]
    page_count: int = 0
    pages: list[PageRecord] = field(default_factory=list)
    sheets: list[dict] = field(default_factory=list)      # Excel only: see stage1.excel.read_workbook
    sheet_counts: dict[str, int] = field(default_factory=dict)


def _attempt(target: list[dict], step: str, result: str) -> None:
    target.append({"step": step, "result": result})


# --------------------------------------------------------------------------- discovery / identity
def discover_files(input_dir: str | Path) -> list[Path]:
    """All regular files below input_dir (sorted). Every file gets a result; none is silently ignored."""
    root = Path(input_dir)
    return sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink())


def sniff_type(head: bytes) -> str | None:
    """Identify by content (magic bytes), not by name. Container types are refined by classify_container()."""
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return "tiff"
    if b"%PDF-" in head[:1024]:          # the PDF spec tolerates leading bytes before the header
        return "pdf"
    if head.startswith(b"PK\x03\x04"):
        return "zip"
    if head.startswith(OLE2_MAGIC):
        return "ole2"
    return None


def classify_container(kind: str | None, data: bytes, cfg: dict, warnings: list[str],
                       attempts: list[dict]) -> str | None:
    """zip -> xlsx | zip_other | zip_unsafe ; ole2 -> encrypted_office | xls | ole_other. Others unchanged."""
    if kind == "zip":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                infos = zf.infolist()
                total = sum(i.file_size for i in infos)
                names = {i.filename for i in infos}
        except zipfile.BadZipFile:
            _attempt(attempts, "zip_open", "failed")
            return "zip_damaged"
        if len(infos) > cfg["input"]["max_zip_members"] or total > cfg["input"]["max_unzipped_mb"] * 1024 * 1024:
            _attempt(attempts, "zip_open", "limit_exceeded")
            return "zip_unsafe"
        _attempt(attempts, "zip_open", "ok")
        if "xl/workbook.xml" in names:
            if "xl/vbaProject.bin" in names:
                warnings.append("contains_macros")       # never executed
            if any(n.startswith("xl/externalLinks/") for n in names):
                warnings.append("external_links_ignored")
            return "xlsx"
        return "zip_other"
    if kind == "ole2":
        utf16 = lambda s: s.encode("utf-16-le")  # noqa: E731  (OLE directory entry names are UTF-16)
        if utf16("EncryptionInfo") in data or utf16("EncryptedPackage") in data:
            return "encrypted_office"            # password-protected xlsx/docx (OOXML encryption)
        if utf16("Workbook") in data or utf16("Book") in data:
            if utf16("_VBA_PROJECT_CUR") in data:
                warnings.append("contains_macros")       # never executed
            return "xls"
        return "ole_other"
    return kind


def extension_kind(path: Path, cfg: dict) -> str | None:
    ext = path.suffix.lower()
    if ext in cfg["input"]["pdf_extensions"]:
        return "pdf"
    if ext in cfg["input"]["image_extensions"]:
        return {".jpg": "jpeg", ".jpeg": "jpeg", ".png": "png", ".tif": "tiff", ".tiff": "tiff"}.get(ext)
    if ext in cfg["input"]["excel_extensions"]:
        return "xls" if ext == ".xls" else "xlsx"
    if ext in cfg["input"].get("csv_extensions", [".csv", ".tsv"]):
        return "csv"
    return None


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def make_doc_id(sha256_hex: str, cfg: dict) -> str:
    return "doc_" + sha256_hex[: int(cfg["input"]["doc_id_hex_chars"])]


def register_document(doc: Document, path: Path, input_root: Path | None, cfg: dict) -> None:
    """Append doc_id -> file name to the local index (output/, gitignored). One row per (doc_id, path)."""
    if not cfg["input"].get("doc_index_file"):
        return      # viewers without an output folder: nothing is written (the runners always set one)
    index = Path(cfg["input"]["doc_index_file"])
    index.parent.mkdir(parents=True, exist_ok=True)
    try:
        rel = str(path.resolve().relative_to(input_root.resolve())) if input_root else path.name
    except ValueError:
        rel = path.name
    rows: set[tuple[str, str]] = set()
    if index.exists():
        with open(index, newline="", encoding="utf-8") as fh:
            rows = {(r["doc_id"], r["relative_path"]) for r in csv.DictReader(fh)}
    if (doc.doc_id, rel) in rows:
        return
    new = not index.exists()
    with open(index, "a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(["doc_id", "sha256", "size_bytes", "relative_path", "kind", "status", "first_seen"])
        w.writerow([doc.doc_id, doc.sha256, doc.size_bytes, rel, doc.kind or "", doc.status,
                    datetime.now().isoformat(timespec="seconds")])


# --------------------------------------------------------------------------- DPI / EXIF / images
def assess_dpi(dpi_xy: tuple[float, float] | None, width_px: int, height_px: int, cfg: dict) -> dict:
    """Report DPI metadata and whether it is plausible. Never trusted blindly."""
    dcfg = cfg["input"]["dpi"]
    out: dict[str, Any] = {"dpi_reported": None, "dpi_trusted": False, "dpi_reasons": []}
    if not dpi_xy or not dpi_xy[0] or not dpi_xy[1]:
        out["dpi_reasons"].append("dpi_missing")
        return out
    dx, dy = float(dpi_xy[0]), float(dpi_xy[1])
    out["dpi_reported"] = [round(dx, 2), round(dy, 2)]
    if abs(dx - dy) > 1:
        out["dpi_reasons"].append("dpi_x_y_differ")
    if round(dx) in dcfg["untrusted_values"]:
        out["dpi_reasons"].append("dpi_software_default")
    if not dcfg["min_plausible"] <= dx <= dcfg["max_plausible"]:
        out["dpi_reasons"].append("dpi_out_of_range")
    w_mm, h_mm = width_px / dx * MM_PER_INCH, height_px / dy * MM_PER_INCH
    out["implied_size_mm"] = [round(w_mm, 1), round(h_mm, 1)]
    if not (dcfg["min_page_mm"] <= min(w_mm, h_mm) and max(w_mm, h_mm) <= dcfg["max_page_mm"]):
        out["dpi_reasons"].append("implied_size_implausible")
    out["dpi_trusted"] = not out["dpi_reasons"]
    return out


def _pil_to_bgr(img) -> np.ndarray:
    """Any PIL mode -> BGR uint8."""
    if img.mode in ("I;16", "I;16B", "I;16L", "I", "F"):
        arr = np.asarray(img, dtype=np.float64)
        lo, hi = float(arr.min()), float(arr.max())
        arr = np.zeros_like(arr) if hi <= lo else (arr - lo) / (hi - lo) * 255.0
        gray = arr.astype(np.uint8)
        return np.ascontiguousarray(np.stack([gray] * 3, axis=-1))
    rgb = np.asarray(img.convert("RGB"), dtype=np.uint8)
    return np.ascontiguousarray(rgb[:, :, ::-1])


def _decode_with_pil(data: bytes, cfg: dict, truncated_ok: bool) -> list[PageRecord]:
    from PIL import Image, ImageFile, ImageOps, ImageSequence

    max_px = int(cfg["input"]["max_image_pixels"])
    Image.MAX_IMAGE_PIXELS = max_px
    old = ImageFile.LOAD_TRUNCATED_IMAGES
    ImageFile.LOAD_TRUNCATED_IMAGES = truncated_ok
    pages: list[PageRecord] = []
    try:
        with Image.open(io.BytesIO(data)) as im:
            if getattr(im, "n_frames", 1) > cfg["input"]["max_tiff_frames"]:
                raise _LimitError("too_many_frames")
            for i, frame in enumerate(ImageSequence.Iterator(im), start=1):
                rec = PageRecord(page=i, source="image_file", method="needs_ocr")
                w, h = frame.size
                if w * h > max_px:
                    rec.status, rec.method, rec.reasons = "needs_review", None, ["image_too_large"]
                    pages.append(rec)
                    continue
                orientation = int(frame.getexif().get(EXIF_ORIENTATION_TAG, 1) or 1)
                upright = ImageOps.exif_transpose(frame) if orientation != 1 else frame
                upright.load()
                uw, uh = upright.size
                rec.image = _pil_to_bgr(upright)
                rec.image_meta = {
                    "original_source": "image_file", "width_px": uw, "height_px": uh, "mode": frame.mode,
                    "exif_orientation": orientation, "exif_rotation_applied": orientation != 1,
                    **assess_dpi(frame.info.get("dpi"), uw, uh, cfg),
                }
                pages.append(rec)
    finally:
        ImageFile.LOAD_TRUNCATED_IMAGES = old
    return pages


class _LimitError(Exception):
    """A safety limit was hit: stop trying other decoders."""


def load_image_pages(data: bytes, cfg: dict, doc: Document) -> list[PageRecord]:
    """Decode an image file. Attempts in order: pil_open, pil_truncated (repair), opencv_decode."""
    from PIL import Image

    for step, truncated_ok in (("pil_open", False), ("pil_truncated", True)):
        try:
            pages = _decode_with_pil(data, cfg, truncated_ok)
            _attempt(doc.attempts, step, "ok")
            if truncated_ok:
                doc.warnings.append("image_repaired_truncated")
            return pages
        except Image.DecompressionBombError:
            _attempt(doc.attempts, step, "image_too_large")
            doc.reasons.append("image_too_large")
            return []
        except _LimitError as e:
            _attempt(doc.attempts, step, str(e))
            doc.reasons.append(str(e))
            return []
        except Exception:  # noqa: BLE001
            _attempt(doc.attempts, step, "failed")
    import cv2

    arr = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if arr is not None and arr.shape[0] * arr.shape[1] <= cfg["input"]["max_image_pixels"]:
        _attempt(doc.attempts, "opencv_decode", "ok")
        doc.warnings.append("image_decoded_by_fallback")
        rec = PageRecord(page=1, source="image_file", method="needs_ocr", image=arr)
        rec.image_meta = {"original_source": "image_file", "width_px": arr.shape[1], "height_px": arr.shape[0],
                          "exif_orientation": None, "exif_rotation_applied": False,
                          **assess_dpi(None, arr.shape[1], arr.shape[0], cfg)}
        return [rec]
    _attempt(doc.attempts, "opencv_decode", "failed")
    doc.reasons.append("damaged_image")
    return []


# --------------------------------------------------------------------------- PDF (worker process)
_W: dict[str, Any] = {}


def _worker_init(data: bytes, cfg: dict) -> None:
    """Runs once in each worker process: network guard on, open the PDF once (errors are recorded, not raised)."""
    from stage1 import netguard
    from stage1.logging_setup import setup_logging

    if cfg["ocr"].get("network_guard", True):
        netguard.install(Path(cfg["paths"]["log_dir"]) / "network_guard_workers.log", reset=False)
    setup_logging(cfg["logging"]["level"], cfg["logging"]["third_party_level"])
    import fitz

    _W["cfg"] = cfg
    try:
        _W["doc"] = fitz.open(stream=data, filetype="pdf")
    except Exception:  # noqa: BLE001
        _W["doc"] = None


def _worker_probe() -> dict:
    doc = _W.get("doc")
    if doc is None:
        return {"opened": False, "needs_pass": False, "page_count": 0, "repaired": False}
    try:
        return {"opened": True, "needs_pass": bool(doc.needs_pass), "page_count": int(doc.page_count),
                "repaired": bool(getattr(doc, "is_repaired", False))}
    except Exception:  # noqa: BLE001
        return {"opened": False, "needs_pass": False, "page_count": 0, "repaired": False}


def _worker_rewrite() -> bytes | None:
    """Rebuild the PDF with MuPDF (new xref, unused objects dropped). Used as a repair attempt."""
    doc = _W.get("doc")
    if doc is None:
        return None
    try:
        return doc.tobytes(garbage=3, clean=True)
    except Exception:  # noqa: BLE001
        return None


def _embedded_page_image(doc, page, cover_ratio: float):
    """If one embedded image covers most of an unrotated page, return (BGR image, effective DPI), else None.
    That embedded image is the true 'original' of a scanned page (no re-rendering / upsampling)."""
    import cv2

    infos = page.get_image_info(xrefs=True)
    if len(infos) != 1 or page.rotation % 360 != 0:
        return None
    info = infos[0]
    x0, y0, x1, y1 = info["bbox"]
    pw, ph = page.rect.width, page.rect.height
    if pw <= 0 or ph <= 0 or (x1 - x0) * (y1 - y0) / (pw * ph) < cover_ratio or not info.get("xref"):
        return None
    t = info.get("transform", (1, 0, 0, 1, 0, 0))
    if abs(t[1]) > 1e-6 or abs(t[2]) > 1e-6 or t[0] <= 0 or t[3] <= 0:   # rotated / mirrored placement
        return None
    raw = doc.extract_image(info["xref"])
    if not raw or not raw.get("image"):
        return None
    arr = cv2.imdecode(np.frombuffer(raw["image"], np.uint8), cv2.IMREAD_COLOR)
    if arr is None:
        return None
    h, w = arr.shape[:2]
    return arr, (w / ((x1 - x0) / 72.0), h / ((y1 - y0) / 72.0))


def _worker_page(page_index: int) -> dict:
    """Analyze one PDF page (0-based). Returns plain data (picklable)."""
    import fitz

    from stage1.pdf_text import analyze_page, extract_text_items

    doc, cfg = _W["doc"], _W["cfg"]
    page = doc[page_index]
    analysis = analyze_page(page, cfg)
    out: dict[str, Any] = {"analysis": analysis, "text_items": None, "image": None, "image_meta": {}}
    if analysis["method"] == "text_layer":
        out["text_items"] = extract_text_items(page)
        return out
    emb = _embedded_page_image(doc, page, cfg["pdf"]["max_image_cover_ratio"])
    if emb is not None:
        arr, (dx, dy) = emb
        out["image"] = arr
        out["image_meta"] = {"original_source": "embedded_image", "width_px": arr.shape[1],
                             "height_px": arr.shape[0], "effective_dpi": [round(dx, 1), round(dy, 1)]}
    else:
        dpi = int(cfg["pdf"]["render_dpi"])
        pix = page.get_pixmap(matrix=fitz.Matrix(dpi / 72.0, dpi / 72.0), alpha=False, colorspace=fitz.csRGB)
        rgb = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3)
        out["image"] = np.ascontiguousarray(rgb[:, :, ::-1])
        out["image_meta"] = {"original_source": "rendered", "width_px": pix.width, "height_px": pix.height,
                             "render_dpi": dpi, "page_rotation_applied": page.rotation}
    return out


class _PagePool:
    """One worker process per PDF version; killed and recreated when a call exceeds its time limit."""

    def __init__(self, data: bytes, cfg: dict):
        self.data, self.cfg = data, cfg
        self.ctx = mp.get_context("spawn")
        self.pool = None
        self._start()

    def _start(self) -> None:
        self.pool = self.ctx.Pool(1, initializer=_worker_init, initargs=(self.data, self.cfg))
        # start-up (imports) does not count against the page time limit; opening the PDF does (probe)
        self.pool.apply_async(int, (0,)).get(timeout=120)

    def call(self, fn, args: tuple, timeout: float):
        try:
            return self.pool.apply_async(fn, args).get(timeout=timeout)
        except mp.TimeoutError:
            self.pool.terminate()
            self.pool.join()
            self._start()
            raise

    def close(self) -> None:
        if self.pool is not None:
            self.pool.terminate()
            self.pool.join()
            self.pool = None


class _InlinePool:
    """Same interface without a worker process (pdf_limits.use_worker_process: false; no time limit)."""

    def __init__(self, data: bytes, cfg: dict):
        _worker_init(data, cfg)

    def call(self, fn, args: tuple, timeout: float):
        return fn(*args)

    def close(self) -> None:
        _W.clear()


def _trim_to_last_eof(data: bytes) -> bytes | None:
    """Repair attempt: drop bytes after the last %%EOF marker (appended garbage)."""
    i = data.rfind(b"%%EOF")
    if i < 0:
        return None
    trimmed = data[: i + 5] + b"\n"
    return trimmed if trimmed != data and len(trimmed) < len(data) else None


def load_pdf_pages(data: bytes, cfg: dict, doc: Document) -> list[PageRecord]:
    """Open (with repair attempts) and analyze every page. Sets doc.status/reasons for document-level problems."""
    lim = cfg["pdf_limits"]
    timeout = float(lim["page_timeout_s"])
    open_timeout = float(lim["open_timeout_s"])
    pool_cls = _PagePool if lim["use_worker_process"] else _InlinePool

    def probe(candidate: bytes, step: str):
        pool = pool_cls(candidate, cfg)
        try:
            info = pool.call(_worker_probe, (), open_timeout)
        except mp.TimeoutError:
            pool.close()
            _attempt(doc.attempts, step, "timeout")
            return None, None
        if info["needs_pass"]:
            _attempt(doc.attempts, step, "needs_password")
        elif info["opened"] and info["page_count"] > 0:
            _attempt(doc.attempts, step, "repaired" if info["repaired"] else "ok")
            if info["repaired"]:
                doc.warnings.append("pdf_repaired")
        else:
            _attempt(doc.attempts, step, "opened_no_pages" if info["opened"] else "failed")
        return pool, info

    pool, info = probe(data, "mupdf_open")
    if info and info["needs_pass"]:
        pool.close()
        doc.status, doc.reasons = "needs_password", ["encrypted_pdf"]
        return []
    usable = bool(info and info["opened"] and info["page_count"] > 0)
    rewritten: bytes | None = None
    if not usable:
        trimmed = _trim_to_last_eof(data)
        if trimmed is not None:
            if pool:
                pool.close()
            pool, info = probe(trimmed, "trim_to_last_eof")
            usable = bool(info and info["opened"] and info["page_count"] > 0)
            if usable:
                doc.warnings.append("pdf_repaired")
        else:
            _attempt(doc.attempts, "trim_to_last_eof", "not_applicable")
    if not usable and info and info["opened"]:
        try:
            rewritten = pool.call(_worker_rewrite, (), open_timeout)
        except mp.TimeoutError:
            rewritten = None
        pool.close()
        if rewritten:
            pool, info = probe(rewritten, "mupdf_rewrite")
            usable = bool(info and info["opened"] and info["page_count"] > 0)
            if usable:
                doc.warnings.append("pdf_repaired")
        else:
            _attempt(doc.attempts, "mupdf_rewrite", "failed")
    if not usable:
        if pool:
            pool.close()
        doc.status, doc.reasons = "needs_review", ["damaged_pdf"]
        return []

    n = info["page_count"]
    doc.page_count = n
    if n > lim["max_pages"]:
        pool.close()
        doc.status, doc.reasons = "needs_review", ["too_many_pages"]
        return []

    pages: list[PageRecord] = []
    try:
        for i in range(n):
            pages.append(_analyze_one_page(pool, i, timeout, doc.doc_id))
        failed = [p for p in pages if p.status != "ok"]
        if failed and rewritten is None:          # page-level repair: retry on a MuPDF-rebuilt copy
            try:
                rewritten = pool.call(_worker_rewrite, (), open_timeout)
            except mp.TimeoutError:
                rewritten = None
        if failed and rewritten:
            pool.close()
            pool = pool_cls(rewritten, cfg)
            for p in failed:
                retry = _analyze_one_page(pool, p.page - 1, timeout, doc.doc_id, step="page_retry_rewritten")
                retry.attempts = p.attempts + retry.attempts
                pages[p.page - 1] = retry
        elif failed:
            for p in failed:
                _attempt(p.attempts, "page_retry_rewritten", "not_available")
    finally:
        pool.close()
    return pages


def _analyze_one_page(pool, i: int, timeout: float, doc_id: str, step: str = "page_analyze") -> PageRecord:
    rec = PageRecord(page=i + 1, source="pdf")
    try:
        res = pool.call(_worker_page, (i,), timeout)
    except mp.TimeoutError:
        _attempt(rec.attempts, step, "timeout")
        rec.status, rec.reasons = "needs_review", ["page_timeout"]
        log_event("intake_page", doc=doc_id, page=i + 1, status="needs_review", reasons=rec.reasons)
        return rec
    except Exception:  # noqa: BLE001 - damaged page
        _attempt(rec.attempts, step, "failed")
        rec.status, rec.reasons = "needs_review", ["damaged_page"]
        log_event("intake_page", doc=doc_id, page=i + 1, status="needs_review", reasons=rec.reasons)
        return rec
    _attempt(rec.attempts, step, "ok")
    a = res["analysis"]
    rec.method, rec.reasons, rec.text_layer = a["method"], list(a["reasons"]), a
    rec.text_items, rec.image, rec.image_meta = res["text_items"], res["image"], res["image_meta"]
    log_event("intake_page", doc=doc_id, page=i + 1, status=rec.method, reasons=rec.reasons,
              cleanliness=float(a["cleanliness_score"]), chars=int(a["char_count"]),
              image_cover=float(a["image_area_ratio"]), text_area=float(a["text_area_ratio"]),
              text_over_scan=bool(a.get("text_layer_over_scan", False)))
    if a.get("text_layer_over_scan"):
        log_event("text_over_scan", doc=doc_id, page=i + 1, status="text_layer",
                  cleanliness=float(a["cleanliness_score"]))
    return rec


# --------------------------------------------------------------------------- entry point
def ingest_file(path: str | Path, cfg: dict, input_root: str | Path | None = None) -> Document:
    """Identify, check and load one file. Never raises for bad input: returns a verdict + reasons + attempts."""
    path = Path(path)
    size = path.stat().st_size
    sha = file_sha256(path)
    doc = Document(doc_id=make_doc_id(sha, cfg), sha256=sha, size_bytes=size)
    doc.declared_kind = extension_kind(path, cfg)

    if size == 0:
        doc.status, doc.reasons = "needs_review", ["empty_file"]
    elif size > cfg["input"]["max_file_mb"] * 1024 * 1024:
        doc.status, doc.reasons = "needs_review", ["file_too_large"]   # safety limit: not opened
    else:
        data = path.read_bytes()
        raw_kind = sniff_type(data[:1024])
        _attempt(doc.attempts, "sniff_content", raw_kind or "unknown")
        doc.kind = classify_container(raw_kind, data, cfg, doc.warnings, doc.attempts)
        if raw_kind is None:                       # no magic bytes: maybe delimited text (CSV / TSV), by content
            from stage1.csvreader import detect_csv

            _csv = detect_csv(data)
            _attempt(doc.attempts, "csv_detect", "found" if _csv else "not_csv")
            if _csv:
                doc.kind = "csv"
        if doc.declared_kind is None:
            doc.warnings.append("unknown_extension")
        elif doc.kind and doc.declared_kind != doc.kind and not (
                doc.declared_kind == "xlsx" and doc.kind == "encrypted_office"):
            doc.warnings.append("extension_mismatch")
        _dispatch(doc, data, cfg)

    if doc.status == "ok" and doc.pages and any(p.status != "ok" for p in doc.pages):
        doc.status = "needs_review"
        doc.reasons.append("no_readable_pages" if all(p.status != "ok" for p in doc.pages)
                           else "pages_need_review")
    assert doc.status in VERDICTS
    register_document(doc, path, Path(input_root) if input_root else None, cfg)
    log_event("intake", doc=doc.doc_id, status=doc.status, reasons=doc.reasons + doc.warnings,
              pages=doc.page_count, size_kb=round(size / 1024, 1), attempts=len(doc.attempts),
              text_layer_pages=sum(1 for p in doc.pages if p.method == "text_layer"),
              needs_ocr_pages=sum(1 for p in doc.pages if p.method == "needs_ocr"))
    return doc


def _dispatch(doc: Document, data: bytes, cfg: dict) -> None:
    k = doc.kind
    if k == "pdf":
        doc.pages = load_pdf_pages(data, cfg, doc)
        if doc.status == "ok" and not doc.pages:
            doc.status, doc.reasons = "needs_review", ["no_pages"]
    elif k in ("jpeg", "png", "tiff"):
        doc.pages = load_image_pages(data, cfg, doc)
        doc.page_count = len(doc.pages)
        if not doc.pages:
            doc.status = "needs_review"
    elif k == "encrypted_office":
        doc.status, doc.reasons = "needs_password", ["encrypted_workbook"]
    elif k in ("xlsx", "xls"):
        _load_excel(doc, data, cfg)
    elif k == "csv":
        _load_csv(doc, data, cfg)
    else:
        # Not a supported type by content. Last attempt before the verdict: maybe a PDF with >1 KB of leading junk.
        if b"%PDF-" in data[:65536]:
            _attempt(doc.attempts, "pdf_header_deep_scan", "found")
            doc.kind = "pdf"
            doc.warnings.append("pdf_header_offset")
            _dispatch(doc, data[data.find(b"%PDF-"):], cfg)
            return
        _attempt(doc.attempts, "pdf_header_deep_scan", "not_found")
        doc.status = "needs_review"
        doc.reasons = [{"zip_unsafe": "unsafe_archive", "zip_damaged": "damaged_archive"}.get(k or "", "unsupported_content")]


def _excel_job(data: bytes, kind: str, cfg: dict) -> dict:
    from stage1.excel import read_workbook

    return read_workbook(data, kind, cfg)


def _load_excel(doc: Document, data: bytes, cfg: dict) -> None:
    """Read a workbook in an isolated worker with a time limit. Logs counts and codes only."""
    from stage1.worker import WorkerTimeout, run_isolated

    lim = cfg["excel_limits"]
    try:
        res = run_isolated(_excel_job, (data, doc.kind, cfg), float(lim["timeout_s"]), cfg,
                           use_worker=bool(lim["use_worker_process"]))
    except WorkerTimeout:
        _attempt(doc.attempts, "excel_read", "timeout")
        doc.status, doc.reasons = "needs_review", ["excel_timeout"]
        return
    _attempt(doc.attempts, "excel_read", res["status"])
    doc.status = res["status"]
    doc.reasons = list(res["reasons"])
    doc.warnings.extend(w for w in res["warnings"] if w not in doc.warnings)
    doc.sheets = res["sheets"]
    doc.sheet_counts = dict(res["counts"])
    log_event("excel_read", doc=doc.doc_id, status=doc.status, reasons=doc.reasons + res["warnings"],
              **{k: int(v) for k, v in res["counts"].items()})


def _load_csv(doc: Document, data: bytes, cfg: dict) -> None:
    """Stored text only, nothing evaluated. Pure-Python parse bounded by max_file_mb + csv_limits. Codes/counts only."""
    from stage1.csvreader import read_csv

    res = read_csv(data, cfg)
    _attempt(doc.attempts, "csv_read", res["status"])
    doc.status = res["status"]
    doc.reasons = list(res["reasons"])
    doc.warnings.extend(w for w in res["warnings"] if w not in doc.warnings)
    doc.sheets = res["sheets"]
    doc.sheet_counts = dict(res["counts"])
    log_event("csv_read", doc=doc.doc_id, status=doc.status, reasons=doc.reasons + res["warnings"],
              **{k: int(v) for k, v in res["counts"].items()})


def ingest_folder(input_dir: str | Path, cfg: dict) -> list[Document]:
    return [ingest_file(p, cfg, input_root=input_dir) for p in discover_files(input_dir)]
