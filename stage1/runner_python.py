"""Which Python runs Stage 1 (OCR). GPU-first: use .venv-gpu (paddlepaddle-gpu) when it exists, else this Python.
Only the project's own venvs are considered; nothing is downloaded or installed here."""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GPU_PY = ROOT / ".venv-gpu" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def stage1_python() -> tuple[str, str]:
    """-> (python executable, 'venv-gpu' | 'current')."""
    if GPU_PY.is_file():
        return str(GPU_PY), "venv-gpu"
    return sys.executable, "current"
