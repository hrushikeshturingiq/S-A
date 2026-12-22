"""Step 0: per-page PDF text-layer check (stage1/pdf_text.py).

Decides, PER PAGE, whether the embedded text layer can be trusted ("text_layer")
or the page must be rasterized and OCR'd ("needs_ocr").

Privacy: nothing in this module logs or prints text. Every result of
``score_text`` / ``analyze_page`` holds only numbers and fixed reason codes, so
the caller may log it. Only ``extract_text_items`` returns page text (for the
output JSON, never for logs).

No English dictionary is used anywhere. "Word-like" means: made of letters of ANY
script (Unicode categories L*), combining marks (M*; Devanagari/Telugu vowel signs and
viramas), digits (N*), joiners and common punctuation, with at least one letter/digit.

Cleanliness formula (``score_text``), all factors in 0..1, multiplied:

    score = wordlike_ratio
          * printable_ratio
          * (1 - min(1, 10 * (replacement_ratio + cid_ratio)))
          * (1 - min(1, 5 * symbol_run_ratio))
          * (1 - short_word_ratio)

wordlike_ratio     share of whitespace-separated tokens that are word-like
printable_ratio    share of non-space chars that are not control/surrogate/private-use/
                   unassigned/U+FFFD
replacement_ratio  share of non-space chars that are U+FFFD or private-use
cid_ratio          share of non-space chars that belong to "(cid:NN)" strings
symbol_run_ratio   share of non-space chars inside runs of more than ``max_symbol_run``
                   symbol/punctuation characters (benign separators ". - _ = * / | , : ~"
                   are not counted: statements use "-----" and "....." lines)
short_word_ratio   share of tokens that are a single letter (letters split apart)

Reason codes (fixed snake_case, empty list = clean):
  no_text, too_few_chars, replacement_chars, cid_codes, symbol_runs, short_words,
  low_wordlike, low_printable, low_cleanliness, text_only_in_margin, image_covers_page,
  legacy_font.

legacy_font: the page uses a font from a known legacy (pre-Unicode) Indic font family
(config pdf.legacy_font_patterns, e.g. Kruti Dev, Chanakya). Such fonts store Devanagari/Telugu
glyphs under Latin code points, so the text layer looks clean but is wrong -> always OCR.
The font name itself is never returned or logged, only the reason code.

pdf.trust_text_over_scan (default false): when true, a page whose ONLY reason is
image_covers_page and whose cleanliness_score >= pdf.trust_text_min_cleanliness is
"text_layer" with flag text_layer_over_scan=True (scanner-OCR'd PDFs). The caller logs it.

Page rule (analyze_page): method is "text_layer" only if no reason code applies.
A page whose images cover more than ``max_image_cover_ratio`` of it is ALWAYS
"needs_ocr" (user rule), even when it also has a clean text layer (for example a
scanner that already added hidden OCR text): the scan image is the ground truth.
"""
from __future__ import annotations

import re
import unicodedata

import numpy as np

_CID_RE = re.compile(r"\(cid:\d+\)")
# punctuation allowed inside "word-like" tokens (besides all Unicode P*/Sc handled below)
_ALLOWED_PUNCT = set(".,:;/-()[]'\"&@#%+*_!?=<>|\\~\u20b9$\u20ac\u00a3\u00a5\u2018\u2019\u201c\u201d"
                     "\u2013\u2014\u2026\u0964\u0965\u00b0")
_BENIGN_SEP = set(".-_=*/|,:~\u2013\u2014\u2026")
_JOINERS = {"\u200c", "\u200d", "\u200b"}


def _script_of(ch: str) -> str:
    cp = ord(ch)
    if 0x0900 <= cp <= 0x097F or 0xA8E0 <= cp <= 0xA8FF:
        return "devanagari"
    if 0x0C00 <= cp <= 0x0C7F:
        return "telugu"
    if unicodedata.category(ch) == "Nd":
        return "digits"
    name = unicodedata.name(ch, "")
    first = name.split(" ", 1)[0].lower() if name else ""
    if first in ("latin", "tamil", "kannada", "malayalam", "bengali", "gujarati",
                 "gurmukhi", "arabic", "cyrillic", "greek", "hebrew", "thai", "oriya"):
        return first
    if first in ("cjk", "hiragana", "katakana", "hangul"):
        return "cjk"
    return "other"


def _is_unprintable(ch: str) -> bool:
    if ch in "\t\n\r":
        return False
    cat = unicodedata.category(ch)
    return cat in ("Cc", "Cs", "Co", "Cn") or ch == "\ufffd"


def _is_symbol(ch: str) -> bool:
    if ch in _BENIGN_SEP:
        return False
    cat = unicodedata.category(ch)
    return cat[0] in ("S", "P") and ch != "\u0964" and ch != "\u0965"


def _is_wordlike(tok: str) -> bool:
    has_alnum = False
    for ch in tok:
        cat = unicodedata.category(ch)
        if cat[0] in ("L", "N"):
            has_alnum = True
        elif cat[0] == "M" or ch in _JOINERS:
            continue
        elif ch in _ALLOWED_PUNCT or cat == "Sc" or cat in ("Pd", "Pi", "Pf"):
            continue
        else:
            return False
    return has_alnum


def score_text(text: str, cfg: dict) -> dict:
    """Score a string. Returns only numbers and codes (never text).

    {"cleanliness_score", "reasons", "scripts": {script: share}, "metrics": {...}}
    """
    p = cfg["pdf"]
    chars = [c for c in text if not c.isspace()]
    n = len(chars)
    if n == 0:
        return {"cleanliness_score": 0.0, "reasons": ["no_text"], "scripts": {},
                "metrics": {"char_count": 0, "word_count": 0}}

    tokens = text.split()
    n_tok = len(tokens)

    repl = sum(1 for c in chars if c == "\ufffd" or unicodedata.category(c) == "Co")
    repl_ratio = repl / n
    cid_chars = sum(len(m.group(0)) for m in _CID_RE.finditer(text))
    cid_ratio = min(1.0, cid_chars / n)
    unprintable = sum(1 for c in chars if _is_unprintable(c))
    printable_ratio = 1.0 - unprintable / n

    run_chars = 0
    for tok in tokens:
        run = 0
        for ch in tok + " ":
            if ch != " " and _is_symbol(ch):
                run += 1
            else:
                if run > p["max_symbol_run"]:
                    run_chars += run
                run = 0
    symbol_run_ratio = run_chars / n

    short = sum(1 for t in tokens if len(t) == 1 and unicodedata.category(t)[0] == "L")
    short_ratio = short / n_tok
    wordlike_ratio = sum(1 for t in tokens if _is_wordlike(t)) / n_tok

    # scripts: share among letters, marks and digits
    counts: dict[str, int] = {}
    for c in chars:
        if unicodedata.category(c)[0] in ("L", "M", "N"):
            s = _script_of(c)
            counts[s] = counts.get(s, 0) + 1
    tot = sum(counts.values())
    scripts = {k: round(v / tot, 4) for k, v in sorted(counts.items(), key=lambda kv: -kv[1])} if tot else {}

    score = (wordlike_ratio * printable_ratio
             * (1 - min(1.0, 10 * (repl_ratio + cid_ratio)))
             * (1 - min(1.0, 5 * symbol_run_ratio))
             * (1 - short_ratio))
    score = max(0.0, min(1.0, score))

    reasons: list[str] = []
    if n < p["min_chars"]:
        reasons.append("too_few_chars")
    if repl_ratio > p["max_replacement_ratio"]:
        reasons.append("replacement_chars")
    if cid_ratio > p["max_cid_ratio"]:
        reasons.append("cid_codes")
    if symbol_run_ratio > p["max_symbol_run_ratio"]:
        reasons.append("symbol_runs")
    if short_ratio > p["max_short_word_ratio"]:
        reasons.append("short_words")
    if wordlike_ratio < p["min_wordlike_ratio"]:
        reasons.append("low_wordlike")
    if printable_ratio < p["min_printable_ratio"]:
        reasons.append("low_printable")
    if score < p["min_cleanliness"] and not reasons:
        reasons.append("low_cleanliness")

    return {
        "cleanliness_score": round(score, 4),
        "reasons": reasons,
        "scripts": scripts,
        "metrics": {
            "char_count": n, "word_count": n_tok,
            "replacement_ratio": round(repl_ratio, 4), "cid_ratio": round(cid_ratio, 4),
            "printable_ratio": round(printable_ratio, 4),
            "symbol_run_ratio": round(symbol_run_ratio, 4),
            "short_word_ratio": round(short_ratio, 4),
            "wordlike_ratio": round(wordlike_ratio, 4),
        },
    }


def _union_area_ratio(rects, page_rect) -> float:
    """Union area of rects clipped to page_rect, as a share of the page.

    Grid is 1 pt, coarsened for huge pages so the mask never exceeds ~1M cells
    (PDFs are untrusted: a 14400x14400 pt page must not allocate 200 MB)."""
    max_cells = 1_000_000
    pw, ph = max(1.0, float(page_rect.width)), max(1.0, float(page_rect.height))
    scale = min(1.0, (max_cells / (pw * ph)) ** 0.5)  # cells per pt
    w = max(1, int(round(pw * scale)))
    h = max(1, int(round(ph * scale)))
    mask = np.zeros((h, w), dtype=bool)
    for r in rects:
        x0 = max(0, int(np.floor((r[0] - page_rect.x0) * scale)))
        y0 = max(0, int(np.floor((r[1] - page_rect.y0) * scale)))
        x1 = min(w, int(np.ceil((r[2] - page_rect.x0) * scale)))
        y1 = min(h, int(np.ceil((r[3] - page_rect.y0) * scale)))
        if x1 > x0 and y1 > y0:
            mask[y0:y1, x0:x1] = True
    return float(mask.sum()) / float(w * h)


def _norm_font(name: str) -> str:
    name = name.split("+", 1)[1] if "+" in name[:8] else name   # drop subset prefix "ABCDEF+"
    return re.sub(r"[\s\-_]+", "", name).lower()


def uses_legacy_font(page, cfg: dict) -> bool:
    """True if the page references a font whose name matches a legacy Indic font family."""
    patterns = [_norm_font(p) for p in cfg["pdf"].get("legacy_font_patterns", [])]
    if not patterns:
        return False
    try:
        fonts = page.get_fonts(full=False)
    except Exception:  # noqa: BLE001
        return False
    for f in fonts:
        base = _norm_font(str(f[3] or "")) + " " + _norm_font(str(f[4] or ""))
        if any(p and p in base for p in patterns):
            return True
    return False


def analyze_page(page, cfg: dict) -> dict:
    """Decide for ONE page: "text_layer" or "needs_ocr". See module docstring."""
    p = cfg["pdf"]
    text = page.get_text("text") or ""
    res = score_text(text, cfg)
    reasons = list(res["reasons"])
    m = res["metrics"]

    # text area: union of line boxes (page.get_text coordinates, rotated page space)
    # (these are in UNROTATED page space, so compare against the unrotated page rect)
    prect = page.rect * page.derotation_matrix
    prect.normalize()
    line_boxes = []
    try:
        for b in page.get_text("dict")["blocks"]:
            if b.get("type") != 0:
                continue
            for ln in b["lines"]:
                if any(s["text"].strip() for s in ln["spans"]):
                    line_boxes.append(ln["bbox"])
    except Exception:
        pass
    text_area = _union_area_ratio(line_boxes, prect) if line_boxes else 0.0

    img_boxes = []
    try:
        img_boxes = [i["bbox"] for i in page.get_image_info()]
    except Exception:
        pass
    image_area = _union_area_ratio(img_boxes, prect) if img_boxes else 0.0

    if (m["char_count"] >= p["min_chars"] and text_area < p["min_text_area_ratio"]
            and "text_only_in_margin" not in reasons):
        reasons.append("text_only_in_margin")
    if image_area > p["max_image_cover_ratio"]:
        reasons.append("image_covers_page")
    if m["char_count"] > 0 and uses_legacy_font(page, cfg):
        reasons.append("legacy_font")

    over_scan = bool(p.get("trust_text_over_scan", False)
                     and reasons == ["image_covers_page"]
                     and res["cleanliness_score"] >= float(p.get("trust_text_min_cleanliness", 1.0)))
    sparse = bool(p.get("trust_sparse_text", False)
                  and reasons == ["text_only_in_margin"]
                  and image_area <= float(p.get("trust_sparse_max_image_ratio", 0.01))
                  and m["char_count"] >= int(p.get("trust_sparse_min_chars", 150))
                  and res["cleanliness_score"] >= float(p.get("trust_text_min_cleanliness", 1.0)))
    return {
        "method": "text_layer" if (over_scan or sparse or not reasons) else "needs_ocr",
        "text_layer_over_scan": over_scan,
        "text_layer_sparse_page": sparse,
        "cleanliness_score": res["cleanliness_score"],
        "reasons": reasons,
        "scripts": res["scripts"],
        "char_count": m["char_count"],
        "word_count": m["word_count"],
        "text_area_ratio": round(text_area, 4),
        "image_area_ratio": round(image_area, 4),
        "rotation": int(page.rotation),
        "metrics": dict(m),
    }


def extract_text_items(page) -> list:
    """Text lines of a "text_layer" page, in reading order (blocks sorted top-to-bottom,
    left-to-right).

    Each item: {"text", "bbox": [x0,y0,x1,y1], "bbox_units": "pt", "confidence": None,
    "block": int, "line": int}. bbox is in UNROTATED page space (the PDF's own
    coordinate frame, origin top-left, 1 pt = 1/72 inch), independent of /Rotate.
    confidence is None: a text layer carries no OCR confidence.
    """
    items = []
    d = page.get_text("dict", sort=True)
    bi = 0
    for b in d["blocks"]:
        if b.get("type") != 0:
            continue
        li = 0
        for ln in b["lines"]:
            txt = "".join(s["text"] for s in ln["spans"]).strip()
            if not txt:
                continue
            x0, y0, x1, y1 = ln["bbox"]  # PyMuPDF already reports unrotated page coordinates
            items.append({"text": txt, "bbox": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
                          "bbox_units": "pt", "confidence": None, "block": bi, "line": li})
            li += 1
        if li:
            bi += 1
    return items
