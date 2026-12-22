"""Enforce `ocr.allow_model_download: false` for PaddleOCR 2.9.1.

PaddleOCR / PPStructure call `maybe_download(model_dir, url)` for every model in __init__.
PPStructure 2.9.1 does this for the formula (LaTeX-OCR) model even when formula=False, although that
model is then never loaded. We replace `maybe_download` (runtime only, installed files untouched) with a
strict version that never downloads:
  - model files present           -> OK
  - formula model and formula off -> skipped (never used)
  - anything else missing         -> ModelMissingError
"""
from __future__ import annotations

import os

REQUIRED = ("inference.pdiparams", "inference.pdmodel")


class ModelMissingError(RuntimeError):
    pass


def disable_auto_download(formula_enabled: bool = False) -> None:
    import paddleocr.paddleocr as po

    def strict_maybe_download(model_storage_directory, url):
        if all(os.path.exists(os.path.join(model_storage_directory, f)) for f in REQUIRED):
            return
        if "formula" in str(model_storage_directory).replace("\\", "/").split("/") and not formula_enabled:
            return
        raise ModelMissingError(
            f"model files missing in {model_storage_directory!r}; automatic download is disabled "
            "(ocr.allow_model_download: false)")

    po.maybe_download = strict_maybe_download
