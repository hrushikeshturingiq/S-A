"""Import check for the Stage 1 environment: prints module versions, exits 1 if any import fails."""
import importlib
import sys

print("python", sys.version.split()[0])
failed = 0
for mod in ["cv2", "paddle", "paddleocr", "fitz", "pdfplumber", "skimage", "numpy", "yaml"]:
    try:
        m = importlib.import_module(mod)
        v = m.VersionBind if mod == "fitz" else getattr(m, "__version__", "?")
        print(f"OK   {mod:11s} {v}")
    except Exception as e:  # noqa: BLE001
        failed += 1
        print(f"FAIL {mod:11s} {type(e).__name__}: {e}")
import cv2  # noqa: E402

gui = cv2.getBuildInformation().split("GUI:")[1][:60].upper() if "GUI:" in cv2.getBuildInformation() else "NONE"
print("cv2 GUI backend:", "headless" if "NONE" in gui else "HAS GUI")
sys.exit(1 if failed else 0)
