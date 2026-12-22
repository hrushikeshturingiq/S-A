"""One command, fully local: process a folder of statements and open the review UI on this machine.

    .venv\\Scripts\\python.exe tools\\fundtrail.py                                 # open the UI, use "Load statements"
    .venv\\Scripts\\python.exe tools\\fundtrail.py --input "D:\\Cases\\01\\statements" --output "D:\\Cases\\01\\results"   # process first

Steps (each runs on this computer only, network guard on, nothing is sent anywhere):
  1. Stage 1  tools/run_stage1.py --input <folder>   (read PDFs / Excel, find tables)
  2. Stage 2  tools/run_stage2.py                    (transactions, reconciliation, rule flags)
  3. UI       tools/serve_ui.py --source-dir <folder> on http://127.0.0.1:<port>/ (this machine only)
The output folder is yours to choose (outside the project); asked for when --output is missing.
Options: --port 8765, --skip-processing (open the UI on the last results), --no-ui (process only).
The terminal shows only document IDs and counts, never file names or document text.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(args: list[str], python: str | None = None) -> int:
    print(f"\n=== {Path(args[0]).stem} ===", flush=True)
    return subprocess.call([python or sys.executable, *args], cwd=str(ROOT))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", default=None,
                    help="folder with the statements (PDF, XLSX, XLS); omit to load them from the UI page")
    ap.add_argument("--output", "--output-dir", default=None,
                    help="folder to save the results in (outside the project); asked for when omitted")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    ap.add_argument("--skip-processing", action="store_true", help="only start the UI on existing results")
    ap.add_argument("--no-ui", action="store_true", help="process only, do not start the UI")
    a = ap.parse_args()
    sys.path.insert(0, str(ROOT))
    from stage1.config import ConfigError, load_config
    from stage1.locations import check_input_dir, choose_output_dir

    out_args: list[str] = []
    src = None
    try:
        cfg = load_config(a.config)
        if a.input is not None:
            src = check_input_dir(a.input)
        if a.input is not None or a.output is not None or a.skip_processing:
            out_args = ["--output-dir", str(choose_output_dir(cfg, a.output, src))]
    except ConfigError as e:
        print(f"REFUSED: {e}")
        return 2
    if src is None:
        print(f"\nOpen http://127.0.0.1:{a.port}/ and use 'Load statements' (this computer only). Ctrl+C stops it.",
              flush=True)
        return _run([str(ROOT / "tools" / "serve_ui.py"), "--port", str(a.port), "--config", a.config, *out_args])
    if not a.skip_processing:
        from stage1.runner_python import stage1_python

        py, which = stage1_python()
        print("OCR environment:", "GPU venv (.venv-gpu)" if which == "venv-gpu" else "standard venv (no .venv-gpu)")
        if _run([str(ROOT / "tools" / "run_stage1.py"), "--input", str(src), "--config", a.config, *out_args],
                python=py) != 0:
            print("Stage 1 did not finish; stopping.")
            return 1
        if _run([str(ROOT / "tools" / "run_stage2.py"), "--config", a.config, *out_args]) != 0:
            print("Stage 2 did not finish; stopping.")
            return 1
    if a.no_ui:
        return 0
    print(f"\nOpen http://127.0.0.1:{a.port}/ in your browser (this computer only). Ctrl+C stops the server.",
          flush=True)
    return _run([str(ROOT / "tools" / "serve_ui.py"), "--port", str(a.port), "--source-dir", str(src), "--config", a.config,
                 *out_args])


if __name__ == "__main__":
    raise SystemExit(main())
