"""Run Stage 1 intake + preprocessing (steps 1-7 + quality gate) on a folder. For the USER to run on real samples.

    .venv\\Scripts\\python.exe tools\\run_stage1.py --input D:\\Cases\\01\\statements --output D:\\Cases\\01\\results
    .venv\\Scripts\\python.exe tools\\run_stage1.py --input samples --binarize off
    .venv\\Scripts\\python.exe tools\\run_stage1.py --input samples --debug-dir E:\\encrypted\\stage1_debug

Writes (output/ = the chosen output folder, outside the project):
  output/stage1_metrics.csv   one row per page: doc ID, verdicts, reason codes, quality metrics, per-step
                              applied flags / scores / timings. NO document text, NO file names.
  output/doc_index.csv        doc ID -> file name (local only)
  <debug.dir>/<doc_id>/p<NNN>/...  image after every step, ONLY in debug mode (debug.enabled in a tuning
                              config, or --debug-dir). Must be on the encrypted disk. Clean up with
                              tools/cleanup_debug.py (debug.keep_days).
  logs/stage1.log, logs/network_guard*.log

  output/<doc_id>.json        one per document: verdicts, quality, OCR items, tables. CONTAINS DOCUMENT TEXT
                              (gitignored; never open it in a shared session). No file name inside.

Pages with a text layer use it; scanned pages go through preprocessing + OCR. Tables use tables.method
(compare = all methods side by side; --tables overrides). The network guard is on for the whole run,
including worker processes.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _num(v):
    """JSON fallback for numpy scalars."""
    try:
        return v.item()
    except AttributeError:
        return str(v)


def _metrics_row(pg: dict) -> dict:
    """Numbers and codes only (no text): page verdict, quality, preprocessing steps, OCR and table summary."""
    row = {"page": pg["page"], "page_status": pg["status"], "method": pg["extraction_method"] or "",
           "page_reasons": "|".join(pg["reasons"])}
    for k, v in (pg.get("quality") or {}).items():
        row[f"q_{k}"] = "|".join(v) if isinstance(v, list) else v
    for step, info in (pg.get("preprocess_steps") or {}).items():
        for k, v in info.items():
            if isinstance(v, (int, float, bool)) or k == "reasons":
                row[f"{step}_{k}"] = "|".join(v) if isinstance(v, list) else v
    items = pg.get("items") or []
    confs = [it["confidence"] for it in items if it.get("confidence") is not None]
    row.update(items=len(items), items_needs_review=sum(1 for it in items if it.get("needs_review")),
               mean_confidence=round(sum(confs) / len(confs), 4) if confs else "",
               min_confidence=min(confs) if confs else "", script=pg.get("script", ""),
               ocr_variant=pg.get("ocr_variant_used") or "")
    for name, mc in (pg.get("ocr_variant_mean_confidence") or {}).items():
        row[f"ocr_mean_conf_{name}"] = mc
    t = pg.get("tables") or {}
    row["tables_primary_used"] = t.get("primary_used") or ""
    for m, r in (t.get("by_method") or {}).items():
        row[f"tab_{m}_status"] = r["status"]
        row[f"tab_{m}_tables"] = len(r["tables"])
        row[f"tab_{m}_rows"] = sum(x["n_rows"] for x in r["tables"])
        row[f"tab_{m}_cols"] = max((x["n_cols"] for x in r["tables"]), default=0)
        row[f"tab_{m}_empty_rows"] = sum(x["empty_rows"] for x in r["tables"])
        row[f"tab_{m}_cells_needs_review"] = sum(c["needs_review"] for x in r["tables"] for rr in x["rows"] for c in rr)
        row[f"tab_{m}_ms"] = r["ms"]
    return row


def _private_mb() -> int:
    """This process's private (committed) memory in MB; 0 where unknown."""
    try:
        import ctypes
        import ctypes.wintypes as W

        class PMC(ctypes.Structure):
            _fields_ = [("cb", W.DWORD), ("PageFaultCount", W.DWORD)] + \
                [(n, ctypes.c_size_t) for n in ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                                                "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                                                "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage",
                                                "PrivateUsage")]
        c = PMC()
        c.cb = ctypes.sizeof(c)
        ctypes.windll.psapi.GetProcessMemoryInfo(W.HANDLE(-1), ctypes.byref(c), c.cb)
        return int(c.PrivateUsage // 2**20)
    except Exception:  # noqa: BLE001 - non-Windows: fall back to resource
        try:
            import resource
            return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024)
        except Exception:  # noqa: BLE001
            return 0


def _parent(args, cfg, in_dir, out_dir, log_dir, t0) -> int:
    """Run the documents in OCR worker processes. A worker exits (75) when its memory passes
    ocr.worker_max_private_mb and a fresh one continues with the next document. A worker that crashes is
    restarted ONCE on the same document; a second crash skips that document (reason worker_crashed), never the run."""
    import subprocess

    from stage1.intake import discover_files
    from stage1.logging_setup import log_event
    from stage1.progress import emit

    files = list(discover_files(in_dir))
    for f in (".stage1_rows.part.jsonl", ".stage1_next", ".stage1_current"):
        (out_dir / f).unlink(missing_ok=True)
    (log_dir / "network_guard_ocrworker.log").write_text("", encoding="utf-8")
    base = [sys.executable, str(Path(__file__).resolve()), "--input", str(in_dir), "--config", str(args.config),
            "--output-dir", str(out_dir)]
    for flag in ("binarize", "preprocess", "tables", "debug_dir", "device"):
        v = getattr(args, flag)
        if v:
            base += [f"--{flag.replace('_', '-')}", str(v)]
    start, crashes, workers, skipped, code = 0, {}, 0, 0, 0
    while start < len(files) or (start == 0 and not files and workers == 0):
        workers += 1
        rc = subprocess.call(base + ["--worker-start", str(start)])
        nxt = out_dir / ".stage1_next"
        if rc in (0, 75) and nxt.is_file():
            start = int(nxt.read_text(encoding="utf-8"))
            nxt.unlink()
            if not files:
                break
            continue
        if rc in (2, 3):
            code = rc
            break
        cur = out_dir / ".stage1_current"
        fi = int(cur.read_text(encoding="utf-8")) if cur.is_file() else start + 1
        crashes[fi] = crashes.get(fi, 0) + 1
        log_event("ocr_worker", status="error", reasons=["worker_crashed"], exit_code=rc, doc_index=fi, attempt=crashes[fi])
        if crashes[fi] >= 2:
            skipped += 1
            emit("stage1", "skipped", doc_i=fi, doc_n=len(files), reason="worker_crashed")
            print(f"file {fi}/{len(files)}: OCR worker crashed twice (exit {rc}); file skipped, needs manual review",
                  flush=True)
            start = fi
        else:
            print(f"file {fi}/{len(files)}: OCR worker crashed (exit {rc}); retrying in a fresh worker", flush=True)
            start = fi - 1

    rows = []
    parts = out_dir / ".stage1_rows.part.jsonl"
    if parts.is_file():
        rows = [json.loads(x) for x in parts.read_text(encoding="utf-8").splitlines() if x.strip()]
        parts.unlink()
    for f in (".stage1_next", ".stage1_current"):
        (out_dir / f).unlink(missing_ok=True)
    cols: list[str] = []
    for r in rows:
        cols += [k for k in r if k not in cols]
    with open(out_dir / "stage1_metrics.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    from stage1 import netguard

    attempts = sum(netguard.blocked_in_log(log_dir / n) for n in
                   ("network_guard.log", "network_guard_workers.log", "network_guard_ocrworker.log"))
    n_docs = len({r["doc_id"] for r in rows})
    log_event("run_stage1", status="done", documents=n_docs, rows=len(rows), workers=workers, skipped=skipped,
              seconds=round(time.perf_counter() - t0, 1), network_attempts=attempts)
    print(f"documents: {n_docs}  page rows: {len(rows)}  OCR workers used: {workers}  skipped after crashes: {skipped}"
          f"  network attempts: {attempts}")
    print(f"metrics: {out_dir / 'stage1_metrics.csv'}   document JSON: {out_dir}{chr(92)}doc_<id>.json")
    if code:
        return code
    return 0 if attempts == 0 else 2


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", default=None, help="input folder (default: config paths.input_dir, else asked)")
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    ap.add_argument("--binarize", choices=["on", "off"], default=None, help="override binarize.enabled")
    ap.add_argument("--preprocess", choices=["on", "off"], default=None,
                    help="EVALUATION ONLY: off sends scans to OCR without preprocessing")
    ap.add_argument("--output-dir", "--output", default=None,
                    help="write all results here (default: config paths.output_dir, else asked)")
    ap.add_argument("--tables", choices=["ppstructure", "position", "pdfplumber", "compare"], default=None,
                    help="override tables.method")
    ap.add_argument("--debug-dir", default=None,
                    help="turn debug mode ON for this run and save step images here (encrypted disk only)")
    ap.add_argument("--device", choices=["cpu", "gpu"], default=None,
                    help="OCR on cpu or gpu for this run (overrides ocr.device; gpu needs .venv-gpu)")
    ap.add_argument("--worker-start", type=int, default=None, help=argparse.SUPPRESS)   # internal: OCR worker
    args = ap.parse_args()

    from stage1 import netguard
    from stage1.config import load_config
    from stage1.logging_setup import log_event, setup_logging

    from stage1.config import ConfigError, check_config

    try:
        cfg = load_config(args.config)
        if args.debug_dir:
            cfg["debug"]["enabled"], cfg["debug"]["dir"] = True, args.debug_dir
            check_config(cfg)
        from stage1.device import apply_device_arg

        apply_device_arg(cfg, args.device)
        from stage1.locations import choose_input_dir, choose_output_dir

        in_dir = choose_input_dir(cfg, args.input)
        out_dir = choose_output_dir(cfg, args.output_dir, in_dir)     # doc_index.csv follows the output folder
    except ConfigError as e:
        print(f"REFUSED TO START: {e}")
        return 3
    log_dir = Path(cfg["paths"]["log_dir"])
    worker = args.worker_start is not None
    if worker:          # OCR worker child: append to its own guard log (parent resets it)
        netguard.install(log_dir / "network_guard_ocrworker.log", reset=False)
    else:
        netguard.install(log_dir / "network_guard.log")
        (log_dir / "network_guard_workers.log").write_text("", encoding="utf-8")
    setup_logging(cfg["logging"]["level"], cfg["logging"]["third_party_level"], log_dir)
    if args.preprocess:
        cfg.setdefault("preprocess", {})["enabled"] = args.preprocess == "on"
    if args.tables:
        cfg["tables"]["method"] = args.tables
    if args.binarize:
        cfg["binarize"]["enabled"] = args.binarize == "on"
    if cfg["debug"]["enabled"]:
        log_event("debug_mode", status="applied", keep_days=int(cfg["debug"]["keep_days"]))
        print("DEBUG MODE ON: step images contain document content (debug.dir must be on the encrypted disk)")

    from stage1.intake import discover_files, ingest_file
    from stage1.ocr import OcrEngine
    from stage1.pages import process_document

    t0 = time.perf_counter()
    limit_mb = int(cfg["ocr"].get("worker_max_private_mb", 0) or 0)
    if not worker and limit_mb > 0:
        return _parent(args, cfg, in_dir, out_dir, log_dir, t0)
    try:
        engine = OcrEngine(cfg)
    except ConfigError as e:
        print(f"REFUSED TO START: {e}")
        return 3
    d = engine.device
    print(f"OCR device: requested {d['requested']}, used {d['used']}"
          + (f" ({', '.join(d['reasons'])})" if d["reasons"] else ""))

    from stage1.progress import emit

    emit("stage1", "device", used=d["used"], requested=d["requested"], gpu_id=d.get("gpu_id"),
         reason=(d["reasons"][0] if d["reasons"] else None))

    rows, n_docs = [], 0
    files = list(discover_files(in_dir))
    start = args.worker_start or 0
    if start == 0:
        emit("stage1", "found_files", doc_n=len(files))
    parts = out_dir / ".stage1_rows.part.jsonl"
    for fi, path in enumerate(files, 1):
        if fi <= start:
            continue
        if worker:
            (out_dir / ".stage1_current").write_text(str(fi), encoding="utf-8")
            import os
            crash = os.environ.get("FUNDTRAIL_TEST_CRASH_FILE")     # TESTS ONLY: simulate a native OCR crash
            if crash and crash.split(":")[0] == str(fi):
                mark = out_dir / f".crash_{fi}"
                if crash.endswith(":always") or not mark.exists():
                    mark.write_text("1", encoding="utf-8")
                    os._exit(3221225477 & 0xFF if os.name != "nt" else -1073741819)
        emit("stage1", "reading_file", doc_i=fi, doc_n=len(files))
        doc = ingest_file(path, cfg, input_root=in_dir)
        n_docs += 1
        emit("stage1", "file_read", doc_i=fi, doc_n=len(files), doc=doc.doc_id, page_n=len(doc.pages),
             kind=doc.kind or "unknown")
        pdf_bytes = path.read_bytes() if doc.kind == "pdf" else None
        result = process_document(doc, cfg, engine, pdf_bytes,
                                  progress=lambda i, n, act, _f=fi, _d=doc.doc_id: emit(
                                      "stage1", "page", doc_i=_f, doc_n=len(files), doc=_d, page_i=i, page_n=n,
                                      action=act))
        result["ocr_device"] = dict(engine.device)     # which device OCR ran on (+ fallback reasons)
        # document JSON: CONTAINS DOCUMENT TEXT; output/ only (gitignored); file name NOT included (doc_index.csv)
        (out_dir / f"{doc.doc_id}.json").write_text(json.dumps(result, ensure_ascii=False, indent=1, default=_num),
                                                    encoding="utf-8")
        # emitted only AFTER the JSON exists: Stage 2 (--follow) starts on this ID the moment it sees the event
        emit("stage1", "file_done", doc_i=fi, doc_n=len(files), doc=doc.doc_id, status=result["status"])
        base = {"doc_id": doc.doc_id, "doc_kind": doc.kind or "", "ocr_device": engine.device["used"],
                "doc_status": result["status"],
                "doc_reasons": "|".join(result["reasons"]), "doc_warnings": "|".join(doc.warnings)}
        doc_rows = [dict(base, page="")] if not result["pages"] else [dict(base, **_metrics_row(pg))
                                                                       for pg in result["pages"]]
        rows += doc_rows
        if worker:
            with open(parts, "a", encoding="utf-8") as fh:
                for r in doc_rows:
                    fh.write(json.dumps(r, default=_num) + "\n")
            if fi < len(files) and _private_mb() > limit_mb:
                # Paddle keeps the memory it used: hand over to a fresh worker before the machine runs out
                log_event("ocr_worker", status="done", reasons=["worker_memory_limit"], private_mb=_private_mb(), limit_mb=limit_mb, docs=n_docs)
                (out_dir / ".stage1_next").write_text(str(fi), encoding="utf-8")
                return 75
    if worker:
        (out_dir / ".stage1_next").write_text(str(len(files)), encoding="utf-8")
        return 0

    cols: list[str] = []
    for r in rows:
        cols += [k for k in r if k not in cols]
    with open(out_dir / "stage1_metrics.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)

    attempts = netguard.blocked_in_log(log_dir / "network_guard.log") + \
        netguard.blocked_in_log(log_dir / "network_guard_workers.log")
    log_event("run_stage1", status="done", documents=n_docs, rows=len(rows),
              seconds=round(time.perf_counter() - t0, 1), network_attempts=attempts)
    print(f"documents: {n_docs}  page rows: {len(rows)}  network attempts: {attempts}")
    print(f"metrics: {out_dir / 'stage1_metrics.csv'}   document JSON: {out_dir}{chr(92)}doc_<id>.json")
    return 0 if attempts == 0 else 2


if __name__ == "__main__":      # required: PDF/Excel work runs in spawn worker processes (Windows)
    sys.exit(main())
