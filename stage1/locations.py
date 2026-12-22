"""Where the case data is: input folder and output folder are chosen by the USER, never fixed in the code.

Order: command-line option (or the web page) > config.yaml `paths.*` (optional default) > ask in the terminal.
Everything that belongs to a case follows the output folder: results, doc_index.csv, uploads/, case_inputs/, archive/.
The output folder may not be inside the project (no case data there) nor inside the input folder (results would be
read back as statements on the next run).
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from stage1.config import ConfigError

ROOT = Path(__file__).resolve().parents[1]

MESSAGES = {
    "folder_not_found": "the input folder does not exist",
    "output_required": "no output folder given",
    "input_required": "no input folder given",
    "output_not_absolute": "the output folder must be a full path",
    "output_inside_project": "the output folder must be outside the project folder (it holds case data)",
    "output_inside_input": "the output folder must not be the input folder or inside it",
    "output_not_writable": "the output folder cannot be created or written to",
    "output_not_found": "the output folder does not exist",
}


class LocationError(ConfigError):
    """`code` is a fixed reason code; the message never contains the path (it can hold a customer name)."""

    def __init__(self, code: str):
        super().__init__(MESSAGES[code])
        self.code = code


def _clean(raw) -> str:
    return str(raw or "").strip().strip('"').strip("'").strip()


def _path(raw, base: Path | None) -> Path:
    p = Path(_clean(raw)).expanduser()
    return (p if p.is_absolute() or base is None else base / p).resolve()


def _inside(child: Path, parent: Path) -> bool:
    return child == parent or parent in child.parents


def check_input_dir(raw, base: Path | None = None) -> Path:
    if not _clean(raw):
        raise LocationError("input_required")
    p = _path(raw, base)
    if not p.is_dir():
        raise LocationError("folder_not_found")
    return p


def check_output_dir(raw, input_dir: Path | None = None, base: Path | None = None, must_exist: bool = False,
                     absolute_only: bool = False) -> Path:
    """Validated output folder. Created when missing, unless must_exist (tools that only read results)."""
    if not _clean(raw):
        raise LocationError("output_required")
    if absolute_only and not Path(_clean(raw)).expanduser().is_absolute():
        raise LocationError("output_not_absolute")
    p = _path(raw, base)
    if _inside(p, ROOT):
        raise LocationError("output_inside_project")
    if input_dir is not None and _inside(p, Path(input_dir).resolve()):
        raise LocationError("output_inside_input")
    if must_exist:
        if not p.is_dir():
            raise LocationError("output_not_found")
        return p
    try:
        p.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=p):
            pass
    except OSError:
        raise LocationError("output_not_writable") from None
    return p


def apply_output_dir(cfg: dict, out: Path) -> None:
    """Point every case-data path of cfg at the chosen output folder."""
    cfg["paths"]["output_dir"] = str(out)
    cfg["input"]["doc_index_file"] = str(Path(out) / "doc_index.csv")


def _choose(arg, configured, question: str, check):
    """arg > config > ask in the terminal (again until valid). Without a terminal: LocationError."""
    if _clean(arg):
        return check(arg, None)
    if _clean(configured):
        return check(configured, ROOT)          # relative config paths are relative to the project
    if not (sys.stdin and sys.stdin.isatty()):
        return check("", None)                  # raises input_required / output_required
    while True:
        try:
            return check(input(question), None)
        except LocationError as e:
            print(f"  {e}. Try again, or Ctrl+C to stop.")
        except EOFError:                        # Windows reports the null device as a terminal
            return check("", None)


def choose_input_dir(cfg: dict, arg=None) -> Path:
    return _choose(arg, cfg["paths"].get("input_dir"), "Folder with the statements: ", check_input_dir)


def choose_output_dir(cfg: dict, arg=None, input_dir: Path | None = None, must_exist: bool = False) -> Path:
    """Chosen output folder; also applied to cfg."""
    q = "Folder with the results: " if must_exist else "Folder to save the results in: "
    out = _choose(arg, cfg["paths"].get("output_dir"), q,
                  lambda raw, base: check_output_dir(raw, input_dir, base, must_exist))
    apply_output_dir(cfg, out)
    return out
