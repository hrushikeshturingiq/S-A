"""Delete debug image folders older than debug.keep_days (retention). Debug images contain document content.

    .venv\\Scripts\\python.exe tools\\cleanup_debug.py                 # uses config.yaml debug.dir / keep_days
    .venv\\Scripts\\python.exe tools\\cleanup_debug.py --dry-run
    .venv\\Scripts\\python.exe tools\\cleanup_debug.py --dir E:\\encrypted\\stage1_debug --keep-days 3

Only folders named like a document ID (doc_<hex>) directly inside the debug dir are ever deleted; anything
else is left alone and counted. Age = newest file time inside the folder. Prints counts only.
"""
from __future__ import annotations

import argparse
import re
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DOC_DIR = re.compile(r"^doc_[0-9a-f]{8,64}$")


def newest_mtime(folder: Path) -> float:
    times = [p.stat().st_mtime for p in folder.rglob("*")]
    return max(times + [folder.stat().st_mtime])


def cleanup(debug_dir: Path, keep_days: float, dry_run: bool = False, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    cutoff = now - keep_days * 86400
    out = {"deleted": 0, "kept": 0, "ignored": 0}
    if not debug_dir.is_dir():
        return out
    for child in debug_dir.iterdir():
        if not (child.is_dir() and not child.is_symlink() and DOC_DIR.match(child.name)):
            out["ignored"] += 1
            continue
        if newest_mtime(child) < cutoff:
            if not dry_run:
                shutil.rmtree(child)
            out["deleted"] += 1
        else:
            out["kept"] += 1
    return out


def main() -> int:
    from stage1.config import load_config

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    ap.add_argument("--dir", default=None, help="debug dir (default: debug.dir from config)")
    ap.add_argument("--keep-days", type=float, default=None)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    cfg = load_config(a.config)
    d = a.dir or cfg["debug"].get("dir")
    if not d:
        print("Nothing to do: debug.dir is not set and --dir was not given.")
        return 0
    res = cleanup(Path(d), a.keep_days if a.keep_days is not None else float(cfg["debug"]["keep_days"]), a.dry_run)
    print(("DRY RUN " if a.dry_run else "") + f"deleted={res['deleted']} kept={res['kept']} ignored={res['ignored']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
