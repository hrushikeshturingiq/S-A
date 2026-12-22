"""The ONE place where box units are converted (user rule).

Every box elsewhere keeps its own unit, stored next to it:
  - "px": pixels of the PREPROCESSED page image that OCR ran on (coordinate_space "preprocessed_image").
          Its nominal resolution is resize.target_dpi (300). For phone photos without a real DPI this is
          the assumed DPI, so the converted size is approximate.
  - "pt": PDF points (1/72 inch) in unrotated page space (coordinate_space "pdf_page").

to_common() converts a box to units.common ("pt" or "px") and returns the unit it produced.
Note: preprocessed-image pixels are NOT the original image's pixels (perspective / deskew moved them).
Mapping back to the original needs the stored step transforms; that is an open item.
"""
from __future__ import annotations

from typing import Sequence

PT_PER_INCH = 72.0
UNITS = ("px", "pt")


def to_common(bbox: Sequence[float], unit: str, cfg: dict, dpi: float | None = None) -> tuple[list[float], str]:
    """Convert [x0, y0, x1, y1] from `unit` to cfg["units"]["common"]. dpi = pixels per inch of a "px" box
    (default resize.target_dpi)."""
    if unit not in UNITS:
        raise ValueError(f"unknown box unit {unit!r}; expected one of {UNITS}")
    target = cfg["units"]["common"]
    if unit == target:
        return [float(v) for v in bbox], target
    d = float(dpi or cfg["resize"]["target_dpi"])
    if d <= 0:
        raise ValueError("dpi must be > 0")
    factor = PT_PER_INCH / d if unit == "px" else d / PT_PER_INCH
    return [round(float(v) * factor, 3) for v in bbox], target


def page_px_dpi(prep_steps: dict, cfg: dict) -> tuple[float, str]:
    """Resolution of the preprocessed image a page's OCR boxes refer to: source DPI x resize scale.
    Second value says where the source DPI came from (trusted metadata, embedded image, render, assumed)."""
    r = prep_steps.get("01_resize", {}) or {}
    src = r.get("source_dpi") or cfg["resize"]["target_dpi"]
    return float(src) * float(r.get("scale", 1.0) or 1.0), str(r.get("dpi_source", "unknown"))


def add_common_boxes(obj, cfg: dict, px_dpi: float | None = None):
    """Walk a page result and add `bbox_common` + `bbox_common_units` next to every `bbox` that has
    `bbox_units`. The original bbox and its unit are kept unchanged."""
    if isinstance(obj, dict):
        if obj.get("bbox") is not None and obj.get("bbox_units") in UNITS:
            obj["bbox_common"], obj["bbox_common_units"] = to_common(obj["bbox"], obj["bbox_units"], cfg, px_dpi)
        for v in obj.values():
            if isinstance(v, (dict, list)):
                add_common_boxes(v, cfg, px_dpi)
    elif isinstance(obj, list):
        for v in obj:
            add_common_boxes(v, cfg, px_dpi)
    return obj
