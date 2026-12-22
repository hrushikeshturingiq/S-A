# GPU setup for the OCR machine (NVIDIA, e.g. RTX A2000). Run in PowerShell from the project root:
#     powershell -ExecutionPolicy Bypass -File tools\setup_gpu.ps1
# What it does (stops at the first failure, changes nothing outside .venv-gpu):
#   1. checks the NVIDIA driver (nvidia-smi, driver >= 522.06), CUDA 11.8 and cuDNN 8 DLLs on PATH
#   2. creates .venv-gpu with Python 3.11 (python.org per-user install)
#   3. installs requirements-gpu.txt with --no-deps (paddlepaddle-gpu 2.6.2, approved 2026-12-21):
#      offline from wheels-gpu\ when that folder exists, otherwise from PyPI (needs network ONCE, at setup only)
#   4. pip check + offline OCR check on the GPU (expects "used gpu", 4/4 lines, 0 network attempts)
# After this, tools\fundtrail.py and the UI use .venv-gpu for OCR automatically (config ocr.device: gpu).
$ErrorActionPreference = "Stop"
function Fail($m) { Write-Host "FAILED: $m" -ForegroundColor Red; exit 1 }
function Ok($m) { Write-Host "OK: $m" -ForegroundColor Green }

# 1. driver / CUDA / cuDNN
$smi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
if (-not $smi) { Fail "nvidia-smi not found: install the NVIDIA driver (>= 522.06) for this GPU" }
$drv = (& nvidia-smi --query-gpu=name,driver_version --format=csv,noheader | Select-Object -First 1)
Ok "GPU: $drv"
$ver = [version](($drv -split ",")[1].Trim())
if ($ver -lt [version]"522.6") { Fail "driver $ver is older than 522.06 (needed for CUDA 11.8)" }
$cudart = Get-Command cudart64_110.dll -ErrorAction SilentlyContinue
$cublas = Get-Command cublas64_11.dll -ErrorAction SilentlyContinue
if (-not ($cudart -and $cublas)) { Fail "CUDA 11.8 runtime DLLs not on PATH (install CUDA 11.8 from NVIDIA and reopen PowerShell)" }
Ok "CUDA 11.x runtime found"
$cudnn = Get-Command cudnn64_8.dll -ErrorAction SilentlyContinue
if (-not $cudnn) { Fail "cudnn64_8.dll not on PATH (install cuDNN 8.6 for CUDA 11.x from NVIDIA, add its bin folder to PATH)" }
Ok "cuDNN 8 found"

# 2. venv
$py = "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe"
if (-not (Test-Path $py)) { Fail "Python 3.11 not found at $py (python.org python-3.11.9-amd64.exe, per-user)" }
if (-not (Test-Path .venv-gpu)) { & $py -m venv .venv-gpu; Ok "created .venv-gpu" } else { Ok ".venv-gpu exists" }
$vpy = ".\.venv-gpu\Scripts\python.exe"

# 3. packages (exact pins, --no-deps: one OpenCV only)
if (Test-Path wheels-gpu) {
    & $vpy -m pip install --no-index --find-links wheels-gpu --no-deps -r requirements-gpu.txt
} else {
    Write-Host "wheels-gpu\ not found: installing from PyPI (network needed for this step only)"
    & $vpy -m pip install --no-deps -r requirements-gpu.txt
}
if ($LASTEXITCODE -ne 0) { Fail "pip install" }
& $vpy -m pip check   # expect ONLY the 3 known opencv lines (see README.md)

# 4. GPU OCR check, network guard on
& $vpy tools\offline_ocr_check.py --device gpu
if ($LASTEXITCODE -ne 0) { Fail "offline OCR check on the GPU" }
Ok "GPU OCR ready. Start with: .\.venv-gpu\Scripts\python.exe tools\fundtrail.py"
