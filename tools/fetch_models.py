"""One-time download of the official PaddleOCR models (Stage 1). Run only with explicit approval.

Rules: HTTPS only, certificate checks on, redirects are NOT followed (any 3xx = stop),
only host paddleocr.bj.bcebos.com. Original .tar files are kept in models/archive/.
Tars are unpacked safely: no absolute paths, no '..', no links or special files.
"""
from __future__ import annotations

import hashlib
import http.client
import ssl
import sys
import tarfile
from pathlib import Path, PurePosixPath

HOST = "paddleocr.bj.bcebos.com"
MODELS = {  # target folder -> URL path (as hard-coded in paddleocr 2.9.1 MODEL_URLS, lang=en)
    "det": "/PP-OCRv3/english/en_PP-OCRv3_det_infer.tar",
    "rec": "/PP-OCRv4/english/en_PP-OCRv4_rec_infer.tar",
    "cls": "/dygraph_v2.0/ch/ch_ppocr_mobile_v2.0_cls_infer.tar",
    "table": "/ppstructure/models/slanet/en_ppstructure_mobile_v2.0_SLANet_infer.tar",
    "layout": "/ppstructure/models/layout/picodet_lcnet_x1_0_fgd_layout_infer.tar",
}


def download(path: str, dest: Path) -> None:
    ctx = ssl.create_default_context()  # verifies certificate + hostname
    conn = http.client.HTTPSConnection(HOST, context=ctx, timeout=60)
    conn.request("GET", path, headers={"User-Agent": "python-http-client"})
    resp = conn.getresponse()
    if 300 <= resp.status < 400:
        raise SystemExit(f"STOP: redirect {resp.status} to {resp.getheader('Location')!r} for {path}")
    if resp.status != 200:
        raise SystemExit(f"STOP: HTTP {resp.status} for {path}")
    expected = int(resp.getheader("Content-Length", "-1"))
    tmp = dest.with_suffix(".part")
    with open(tmp, "wb") as fh:
        while chunk := resp.read(1 << 16):
            fh.write(chunk)
    conn.close()
    if expected >= 0 and tmp.stat().st_size != expected:
        tmp.unlink()
        raise SystemExit(f"STOP: size mismatch for {path}")
    tmp.replace(dest)


SUFFIXES = (".pdiparams.info", ".pdiparams", ".pdmodel")  # same as paddleocr's maybe_download


def safe_extract(tar_path: Path, target: Path) -> list[str]:
    """Extract model files the way paddleocr 2.9.1 does (files renamed to inference.<suffix>),
    after rejecting the whole archive if it holds any unsafe path, link or special file.
    macOS metadata files ('._*') are skipped."""
    target.mkdir(parents=True, exist_ok=True)
    root = target.resolve()
    written = []
    with tarfile.open(tar_path, "r:*") as tf:
        members = tf.getmembers()
        for m in members:
            p = PurePosixPath(m.name)
            if p.is_absolute() or ".." in p.parts or m.name.startswith(("/", "\\")) or ":" in m.name:
                raise SystemExit(f"STOP: unsafe path in {tar_path.name}: {m.name!r}")
            if m.issym() or m.islnk() or m.isdev() or m.isfifo() or not (m.isfile() or m.isdir()):
                raise SystemExit(f"STOP: link/special file in {tar_path.name}: {m.name!r}")
        for m in members:
            base = PurePosixPath(m.name).name
            if not m.isfile() or base.startswith("._"):
                continue
            suffix = next((s for s in SUFFIXES if base.endswith(s)), None)
            if suffix is None:
                continue
            out = (root / ("inference" + suffix)).resolve()
            if out.parent != root:
                raise SystemExit(f"STOP: path escapes target: {m.name!r}")
            if out.name in written:
                raise SystemExit(f"STOP: duplicate model file in {tar_path.name}: {m.name!r}")
            with open(out, "wb") as fh:
                fh.write(tf.extractfile(m).read())
            written.append(out.name)
    if sorted(written) != sorted("inference" + s for s in SUFFIXES):
        raise SystemExit(f"STOP: unexpected model files in {tar_path.name}: {written}")
    return written


def main(models_dir: str = "models") -> None:
    base = Path(models_dir)
    archive = base / "archive"
    archive.mkdir(parents=True, exist_ok=True)
    for folder, path in MODELS.items():
        name = PurePosixPath(path).name
        tar_path = archive / name
        if not tar_path.exists():
            download(path, tar_path)
        sha = hashlib.sha256(tar_path.read_bytes()).hexdigest()
        files = safe_extract(tar_path, base / folder)
        print(f"{folder}|{name}|{tar_path.stat().st_size}|{sha}|https://{HOST}{path}|{','.join(files)}")


if __name__ == "__main__":
    main(*sys.argv[1:])
