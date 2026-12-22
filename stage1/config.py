"""Load and validate config.yaml. All pipeline parameters come from here."""
from __future__ import annotations

from pathlib import Path
from typing import Any

REQUIRED_SECTIONS = (
    "paths", "debug", "logging", "input", "pdf_limits", "excel_limits", "pdf", "tables", "units", "quality", "resize", "perspective",
    "illumination", "denoise", "clahe", "deskew", "binarize", "ocr",
)


class ConfigError(ValueError):
    pass


def check_config(cfg: dict[str, Any]) -> None:
    """Validate a (possibly modified) config. Raises ConfigError with the reason."""
    _check(cfg)


def _check(cfg: dict[str, Any]) -> None:
    missing = [s for s in REQUIRED_SECTIONS if s not in cfg]
    if missing:
        raise ConfigError(f"config missing sections: {missing}")
    if not 0.0 < cfg["perspective"]["min_area_ratio"] <= 1.0:
        raise ConfigError("perspective.min_area_ratio must be in (0, 1]")
    if cfg["ocr"].get("device", "cpu") not in ("cpu", "gpu"):
        raise ConfigError("ocr.device must be cpu or gpu")
    if int(cfg["ocr"].get("gpu_mem_mb", 4000)) < 256:
        raise ConfigError("ocr.gpu_mem_mb must be >= 256")
    if not 0.0 <= cfg["ocr"]["confidence_threshold"] <= 1.0:
        raise ConfigError("ocr.confidence_threshold must be in [0, 1]")
    for key in ("illumination.blur_kernel", "binarize.window_size"):
        sec, name = key.split(".")
        if cfg[sec][name] % 2 == 0:
            raise ConfigError(f"{key} must be odd")
    if cfg["denoise"]["method"] not in ("nlm", "median"):
        raise ConfigError("denoise.method must be 'nlm' or 'median'")
    if cfg["tables"]["method"] not in ("ppstructure", "position", "pdfplumber", "compare"):
        raise ConfigError("tables.method must be ppstructure, position, pdfplumber or compare")
    if cfg["units"]["common"] not in ("pt", "px"):
        raise ConfigError("units.common must be pt or px")
    dbg = cfg["debug"]
    if not isinstance(dbg.get("enabled"), bool):
        raise ConfigError("debug.enabled must be true or false")
    if dbg["enabled"] and not dbg.get("dir"):
        raise ConfigError("debug.enabled is true but debug.dir is not set. Debug images contain document "
                          "content; set debug.dir to a folder on the encrypted disk, or turn debug off.")
    if int(dbg.get("keep_days", 0)) < 1:
        raise ConfigError("debug.keep_days must be >= 1")
    rec = cfg["ocr"].get("rec_models") or {}
    if cfg["ocr"].get("default_script") not in rec or not rec[cfg["ocr"]["default_script"]]:
        raise ConfigError("ocr.default_script must name an installed entry in ocr.rec_models")
    for script, entry in rec.items():
        if entry is not None and not {"lang", "rec_model_dir"} <= set(entry):
            raise ConfigError(f"ocr.rec_models.{script} needs lang and rec_model_dir (or null)")
    if cfg["quality"]["brightness_min"] >= cfg["quality"]["brightness_max"]:
        raise ConfigError("quality.brightness_min must be < brightness_max")


def load_config(path: str | Path = "config.yaml") -> dict[str, Any]:
    import yaml  # PyYAML

    with open(path, "r", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    if not isinstance(cfg, dict):
        raise ConfigError("config root must be a mapping")
    _check(cfg)
    if not cfg["input"].get("doc_index_file") and cfg["paths"].get("output_dir"):
        cfg["input"]["doc_index_file"] = str(Path(cfg["paths"]["output_dir"]) / "doc_index.csv")
    return cfg


def rec_model_for(cfg: dict[str, Any], script: str | None) -> dict[str, Any] | None:
    """Recognition model entry for a script (None if that script has no installed model).
    script=None -> ocr.default_script."""
    if cfg["tables"]["method"] not in ("ppstructure", "position", "pdfplumber", "compare"):
        raise ConfigError("tables.method must be ppstructure, position, pdfplumber or compare")
    if cfg["units"]["common"] not in ("pt", "px"):
        raise ConfigError("units.common must be pt or px")
    dbg = cfg["debug"]
    if not isinstance(dbg.get("enabled"), bool):
        raise ConfigError("debug.enabled must be true or false")
    if dbg["enabled"] and not dbg.get("dir"):
        raise ConfigError("debug.enabled is true but debug.dir is not set. Debug images contain document "
                          "content; set debug.dir to a folder on the encrypted disk, or turn debug off.")
    if int(dbg.get("keep_days", 0)) < 1:
        raise ConfigError("debug.keep_days must be >= 1")
    rec = cfg["ocr"].get("rec_models") or {}
    return rec.get(script or cfg["ocr"]["default_script"])
