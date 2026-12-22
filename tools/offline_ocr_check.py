"""Offline OCR check: synthetic images only, network guard on.

    python tools/offline_ocr_check.py            # the real check; guard log must show 0 attempts
    python tools/offline_ocr_check.py --selftest # proves the guard blocks + logs (separate log file)

The guard is installed BEFORE paddle/paddleocr are imported, so import-time network calls are caught too.
Synthetic text is printed on purpose (it is not document content).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from stage1 import netguard  # noqa: E402

if "--selftest" in sys.argv:
    netguard.install("logs/network_guard_selftest.log")
    import urllib.request
    for url in ("https://paddleocr.bj.bcebos.com/", "https://pypi.org/"):
        try:
            urllib.request.urlopen(url, timeout=5)
            print("SELFTEST FAIL: connection succeeded to", url)
            sys.exit(1)
        except Exception as e:  # blocked, as intended
            print("blocked as expected:", type(e).__name__)
    print("attempts logged:", len(netguard.attempts()))
    print(Path("logs/network_guard_selftest.log").read_text(encoding="utf-8"))
    sys.exit(0)

GUARD_LOG = "logs/network_guard.log"
netguard.install(GUARD_LOG)

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from stage1.config import load_config, rec_model_for  # noqa: E402
from stage1.logging_setup import setup_logging, silence_third_party  # noqa: E402

cfg = load_config("config.yaml")
if "--device" in sys.argv:                       # --device cpu|gpu for this check only
    from stage1.device import apply_device_arg

    apply_device_arg(cfg, sys.argv[sys.argv.index("--device") + 1])
setup_logging(cfg["logging"]["level"], cfg["logging"]["third_party_level"])
ocfg = cfg["ocr"]
REC = rec_model_for(cfg, None)  # default script (latin)

# allow_model_download: false -> every model dir must already hold the model files
REQUIRED = ("inference.pdmodel", "inference.pdiparams")
for key in ("det_model_dir", "rec_model_dir", "cls_model_dir", "table_model_dir", "layout_model_dir"):
    d = ROOT / (REC[key] if key == "rec_model_dir" else ocfg[key])
    missing = [f for f in REQUIRED if not (d / f).is_file()]
    if missing:
        sys.exit(f"STOP: {key} incomplete ({missing}); automatic download is disabled")
print("model dirs: all 5 present")

import tempfile  # noqa: E402

SYN_DIR = Path(tempfile.mkdtemp(prefix="stage1_ocrcheck_"))   # synthetic images only, outside the project


def text_image() -> tuple[np.ndarray, list[str]]:
    lines = ["PAY TO THE ORDER OF ACME TRADING LTD", "RUPEES TWELVE THOUSAND FIVE HUNDRED", "AMOUNT 12500.00", "DATE 15 03 2026"]
    img = np.full((420, 1400, 3), 255, np.uint8)
    for i, t in enumerate(lines):
        cv2.putText(img, t, (40, 80 + i * 95), cv2.FONT_HERSHEY_SIMPLEX, 1.4, (20, 20, 20), 3, cv2.LINE_AA)
    return img, lines


def table_image() -> np.ndarray:
    rows = [["DATE", "DESCRIPTION", "DEBIT", "CREDIT", "BALANCE"],
            ["01/03/2026", "OPENING BALANCE", "", "", "50000.00"],
            ["02/03/2026", "NEFT ACME LTD", "12500.00", "", "37500.00"],
            ["05/03/2026", "CASH DEPOSIT", "", "9000.00", "46500.00"],
            ["07/03/2026", "UPI TRANSFER", "3000.00", "", "43500.00"]]
    widths = [260, 420, 220, 220, 240]
    h, top, left = 70, 60, 40
    img = np.full((top * 2 + h * len(rows), left * 2 + sum(widths), 3), 255, np.uint8)
    for r, row in enumerate(rows):
        x = left
        for c, cell in enumerate(row):
            y = top + r * h
            cv2.rectangle(img, (x, y), (x + widths[c], y + h), (0, 0, 0), 2)
            if cell:
                cv2.putText(img, cell, (x + 12, y + 46), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 0), 2, cv2.LINE_AA)
            x += widths[c]
    return img


from paddleocr import PaddleOCR, PPStructure  # noqa: E402
from stage1.offline_models import disable_auto_download  # noqa: E402

if not ocfg["allow_model_download"]:
    disable_auto_download(formula_enabled=False)

silence_third_party(cfg["logging"]["third_party_level"])
from stage1.device import resolve_device  # noqa: E402

_dev = resolve_device(cfg)
print(f"OCR device: requested {_dev['requested']}, used {_dev['used']}"
      + (f" ({', '.join(_dev['reasons'])})" if _dev["reasons"] else ""))
common = dict(lang=REC["lang"], use_gpu=_dev["used"] == "gpu", show_log=False,
              **({"gpu_id": _dev["gpu_id"], "gpu_mem": _dev["gpu_mem_mb"]} if _dev["used"] == "gpu" else {}),
              det_model_dir=str(ROOT / ocfg["det_model_dir"]), rec_model_dir=str(ROOT / REC["rec_model_dir"]))

# ---- 1. text OCR
ocr = PaddleOCR(use_angle_cls=True, cls_model_dir=str(ROOT / ocfg["cls_model_dir"]), **common)
silence_third_party(cfg["logging"]["third_party_level"])
img, expected = text_image()
cv2.imwrite(str(SYN_DIR / "synthetic_text.png"), img)
res = ocr.ocr(img, cls=True)[0] or []
print(f"\n[1] text OCR on synthetic image: {len(res)} lines")
got = []
for box, (txt, conf) in res:
    got.append(txt)
    print(f"    conf={conf:.3f}  text={txt!r}")
norm = lambda s: "".join(s.upper().split())  # noqa: E731
hits = sum(1 for e in expected if any(norm(e) == norm(g) for g in got))
print(f"    exact line matches: {hits}/{len(expected)}")

# ---- 2. table structure + layout
st = PPStructure(table=True, layout=True, ocr=True, recovery=False,
                 table_model_dir=str(ROOT / ocfg["table_model_dir"]),
                 layout_model_dir=str(ROOT / ocfg["layout_model_dir"]), **common)
silence_third_party(cfg["logging"]["third_party_level"])
print("\n[2] PP-Structure loaded: layout model =", type(st.layout_predictor).__name__ if st.layout_predictor else None,
      "| table model =", type(st.table_system).__name__ if st.table_system else None)
timg = table_image()
cv2.imwrite(str(SYN_DIR / "synthetic_table.png"), timg)
regions = st(timg)
for r in regions:
    html = (r.get("res") or {}).get("html", "") if isinstance(r.get("res"), dict) else ""
    n_rows, n_cols = html.count("<tr>"), (html.split("</tr>")[0].count("<td") if html else 0)
    print(f"    region type={r['type']:6s} score={r.get('score', 0):.3f} rows={n_rows} cols={n_cols}")
    if html:
        print("    html:", html[:600] + ("..." if len(html) > 600 else ""))

# ---- 3. network proof
attempts = netguard.attempts()
print(f"\n[3] network attempts blocked during run: {len(attempts)}")
print("--- " + GUARD_LOG)
print(Path(GUARD_LOG).read_text(encoding="utf-8"), end="")
sys.exit(0 if not attempts else 2)
