# Fund trail analyser

Reads bank statements (PDF, Excel, CSV) and scans, builds one transaction list, reconciles the balances and marks
transactions for review. It runs fully offline: nothing is sent to any outside service while it runs.

## Set up on a new machine

Needs **Python 3.11 (64-bit)**. Run these in the project folder. Internet is needed only for steps 2 and 3.

Windows (PowerShell):

```powershell
py -3.11 -m venv .venv                                                     # 1
.\.venv\Scripts\python.exe -m pip install --no-deps -r requirements.txt    # 2  keep --no-deps
.\.venv\Scripts\python.exe tools\fetch_models.py                           # 3  OCR models into models\
.\.venv\Scripts\python.exe tools\offline_ocr_check.py                      # 4  expect 4/4 lines, 0 network attempts
```

On Linux use `python3.11 -m venv .venv`, `.venv/bin/python` and `/` in paths. Tested on Windows only.
`pip check` lists three "requires opencv..." lines; these are expected.
NVIDIA GPU (optional, Windows): `powershell -ExecutionPolicy Bypass -File tools\setup_gpu.ps1`.

## Use

```powershell
.\.venv\Scripts\python.exe tools\fundtrail.py
```

Open http://127.0.0.1:8765/ and go to **Load statements**. Type the **output folder** (where results are saved), then
give the folder with the statements or choose files. **Open earlier results** shows a case that was processed before.

The same from the command line (`--output` is asked for when left out):

```powershell
.\.venv\Scripts\python.exe tools\fundtrail.py --input "D:\Cases\01\statements" --output "D:\Cases\01\results"
```

- Both folders are on the machine that runs the program. Use one output folder per case.
- The output folder must be outside this program folder, and not inside the statements folder.
- Everything of a case is in its output folder: results, uploaded files, your decisions, and the archive.
- To have fixed defaults on one machine, set `paths.input_dir` / `paths.output_dir` in `config.yaml`.

## Opening it from another computer

The page answers only on the server itself (127.0.0.1), because it has no login. From another computer use an SSH tunnel
with the same port on both sides, then open http://127.0.0.1:8765/ there:

```
ssh -L 8765:127.0.0.1:8765 user@server
```
