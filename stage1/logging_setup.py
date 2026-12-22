"""Privacy-safe logging.

Rule: logs contain only document IDs, page numbers, step names, numeric scores, status and fixed reason codes.
Never file names (they can contain customer names) and never document text.
Never document text. Code must log through `log_event`, which rejects any free-text value.
A filter on the handlers also drops any record that did not come through `log_event`
(e.g. third-party libraries such as PaddleOCR, which print recognized text at DEBUG).
"""
from __future__ import annotations

import logging
import math
import re
from pathlib import Path

LOGGER_NAME = "stage1"
# Verdicts are only ok / needs_review / needs_password; the rest are step outcomes / methods.
ALLOWED_STATUS = {"ok", "needs_review", "needs_password", "skipped", "applied", "error", "start", "done",
                  "text_layer", "ocr", "needs_ocr", "gray", "binary", "cpu", "gpu"}
_DOC_ID_RE = re.compile(r"^doc_[0-9a-f]{8,64}$")
_REASON_RE = re.compile(r"^[a-z0-9_]{1,40}$")  # fixed reason codes only, never free text
_STEP_RE = re.compile(r"^[a-z0-9_]{1,40}$")
_SCORE_KEY_RE = re.compile(r"^[a-z0-9_]{1,40}$")
_SAFE_MARK = "_stage1_safe"
THIRD_PARTY = ("ppocr", "paddle", "paddleocr", "PIL", "fitz", "pdfminer", "pdfplumber")


class _SafeOnlyFilter(logging.Filter):
    """Pass only records produced by log_event."""

    def filter(self, record: logging.LogRecord) -> bool:
        return getattr(record, _SAFE_MARK, False)


def setup_logging(level: str = "INFO", third_party_level: str = "WARNING",
                  log_dir: str | Path | None = None) -> logging.Logger:
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level)
    logger.propagate = False
    for h in list(logger.handlers):
        logger.removeHandler(h)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_dir:
        Path(log_dir).mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(Path(log_dir) / "stage1.log", encoding="utf-8"))
    for h in handlers:
        h.setFormatter(fmt)
        h.addFilter(_SafeOnlyFilter())
        logger.addHandler(h)
    silence_third_party(third_party_level)
    logging.lastResort = None  # no fallback stderr printing of unhandled records
    # Root logger: drop everything that is not a safe record.
    for h in logging.getLogger().handlers:
        h.addFilter(_SafeOnlyFilter())
    return logger


def silence_third_party(level: str = "WARNING") -> None:
    """Block third-party loggers. A logger-level filter applies to every handler,
    including handlers a library adds later (PaddleOCR adds its own on init)."""
    for name in THIRD_PARTY:
        tp = logging.getLogger(name)
        tp.setLevel(level)
        tp.propagate = False
        if not any(isinstance(f, _SafeOnlyFilter) for f in tp.filters):
            tp.addFilter(_SafeOnlyFilter())
        if not tp.handlers:
            tp.addHandler(logging.NullHandler())


def _check_value(key: str, value: object) -> str:
    if isinstance(value, bool) or value is None:
        return str(value)
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return str(value)
        return f"{value:.4g}" if isinstance(value, float) else str(value)
    raise ValueError(f"log_event: score '{key}' must be numeric/bool, got {type(value).__name__}")


def log_event(step: str, doc: str | None = None, page: int | None = None,
              status: str | None = None, reasons: list[str] | tuple[str, ...] | None = None,
              level: int = logging.INFO, **scores: object) -> None:
    """Log one pipeline event. Only safe fields are accepted; anything else raises ValueError.

    doc: document ID ("doc_<hex>"), never a file name. reasons: fixed snake_case codes only."""
    if not _STEP_RE.match(step):
        raise ValueError("log_event: step must be a short snake_case name")
    parts = [f"step={step}"]
    if doc is not None:
        if not isinstance(doc, str) or not _DOC_ID_RE.match(doc):
            raise ValueError("log_event: doc must be a document ID like doc_<hex>, not a file name")
        parts.append(f"doc={doc}")
    if page is not None:
        if not isinstance(page, int):
            raise ValueError("log_event: page must be int")
        parts.append(f"page={page}")
    if status is not None:
        if status not in ALLOWED_STATUS:
            raise ValueError(f"log_event: status must be one of {sorted(ALLOWED_STATUS)}")
        parts.append(f"status={status}")
    if reasons:
        for r in reasons:
            if not isinstance(r, str) or not _REASON_RE.match(r):
                raise ValueError("log_event: reasons must be snake_case codes")
        parts.append("reasons=" + ",".join(reasons))
    for key, value in sorted(scores.items()):
        if not _SCORE_KEY_RE.match(key):
            raise ValueError("log_event: score names must be snake_case")
        parts.append(f"{key}={_check_value(key, value)}")
    logging.getLogger(LOGGER_NAME).log(level, " ".join(parts), extra={_SAFE_MARK: True})
