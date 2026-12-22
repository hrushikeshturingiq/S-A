"""Machine-readable live progress for the UI: one stdout line per event, '@@PROGRESS {json}'.
Only fixed step codes, counts and doc IDs (same privacy rule as the logs: never file names or document text)."""
from __future__ import annotations

import json
import re
import sys
import time

_DOC = re.compile(r"^doc_[0-9a-f]{16}$")
_T0 = time.time()


def emit(stage: str, step: str, **kw) -> None:
    ev = {"stage": stage, "step": step, "t": round(time.time() - _T0, 1)}
    for k, v in kw.items():
        if k == "doc" and v is not None and not _DOC.match(str(v)):
            continue                                   # never anything but a doc ID
        if isinstance(v, (int, float)) or v is None or (isinstance(v, str) and re.fullmatch(r"[a-z0-9_]{0,40}|doc_[0-9a-f]{16}", v)):
            ev[k] = v
    print("@@PROGRESS " + json.dumps(ev), flush=True)
    sys.stdout.flush()
