"""Reading scanned pages with Pleias-OCR, and keeping where each line was.

Pleias-OCR is a small modular OCR system (about 28M parameters, MIT licensed)
that runs on a CPU through ONNX. This module is the whole of Orpheus's contact
with it, and it is kept to two jobs:

* **Run it.** `provider()` returns what `textract` calls with a page image. The
  model is downloaded once, on request (`orpheus ocr setup`), at a pinned
  revision, and loaded once per process.
* **Keep the geometry.** The page text Orpheus stores is built here from the
  model's elements in reading order, and every line is recorded with its box on
  the page. A fact quoted from that text can therefore be shown on the scan,
  highlighted -- which is the only way to check handwriting or a stamp that a
  text layer would simply have lost.

The text is plain on purpose. Pleias's own Markdown renders tables as HTML, which
reads badly to a model and worse to full-text search, so a table row becomes one
line (`cell | cell | cell`) with the row's box. Headers, footers and page numbers
are kept: a Bates number in a footer is often the most useful thing on the page.

Importing this module needs only the standard library. onnxruntime, numpy,
OpenCV and Pillow (`pip install 'orpheus[ocr]'`) are imported when the model is
actually used.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Callable

from .utils import OrpheusError

REPO = "PleIAs/Pleias-OCR"
# The revision macrox was tested against. A model directory holds code that is
# imported and language models that are unpickled, so it is fetched at a fixed
# commit rather than whatever the branch says today.
REVISION = "c156e83be3c54dd39a61e2645a4c7bdc9a6da2c3"
ENGINE = "pleias-ocr"
LAYOUT_VERSION = 1

#: Elements with nothing to read. A picture has no text and would only add a
#: blank line.
_SKIP = frozenset({"image", "figure", "picture"})


def model_dir() -> Path:
    configured = os.environ.get("ORPHEUS_PLEIAS_DIR")
    if configured:
        return Path(configured).expanduser()
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "orpheus" / "pleias-ocr"


def _have_module(name: str) -> bool:
    import importlib.util
    return importlib.util.find_spec(name) is not None


_DEPENDENCIES = ("onnxruntime", "numpy", "cv2", "PIL")


def missing_dependencies() -> list[str]:
    return [m for m in _DEPENDENCIES if not _have_module(m)]


def installed(directory: Path | None = None) -> bool:
    d = directory or model_dir()
    return (d / "pleias_ocr" / "__init__.py").is_file() and (d / "onnx" / "det.onnx").is_file()


def ready() -> bool:
    """Can a page be read right now?"""
    return installed() and not missing_dependencies()


def status() -> dict:
    return {"engine": ENGINE, "model_dir": str(model_dir()), "model_installed": installed(),
            "missing_dependencies": missing_dependencies(), "revision": REVISION,
            "ready": ready()}


def setup(directory: Path | None = None) -> dict:
    """Download the pinned model. About 110 MB, once."""
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        raise OrpheusError(
            "Downloading the model needs huggingface-hub: "
            "pip install 'orpheus[ocr]'.") from None
    target = directory or model_dir()
    target.mkdir(parents=True, exist_ok=True)
    snapshot_download(REPO, revision=REVISION, local_dir=str(target),
                      allow_patterns=["pleias_ocr/*", "pleias_ocr/**/*", "onnx/*"])
    if not installed(target):
        raise OrpheusError(f"The download finished but {target} does not hold the model.")
    return {**status(), "model_dir": str(target)}


# ---------------------------------------------------------------------------
# From the model's elements to page text with geometry. Pure: no model needed.
# ---------------------------------------------------------------------------

def _union(boxes: list[list[int]]) -> list[int]:
    return [min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes)]


def _valid(box) -> bool:
    return (isinstance(box, (list, tuple)) and len(box) >= 4
            and all(isinstance(v, (int, float)) for v in box[:4]))


def _element_lines(element: dict) -> list[tuple[str, list[int] | None]]:
    """(text, box) for each line of one element, in order."""
    kind = element.get("type")
    if kind in _SKIP:
        return []
    if kind == "table" and element.get("cells"):
        rows: dict[int, list[dict]] = {}
        for cell in element["cells"]:
            rows.setdefault(int(cell.get("row", 0)), []).append(cell)
        out = []
        for row in sorted(rows):
            cells = sorted(rows[row], key=lambda c: int(c.get("col", 0)))
            text = " | ".join((c.get("text") or "").strip() for c in cells)
            if not text.replace("|", "").strip():
                continue                      # a row with nothing in it
            boxes = [list(c["bbox"][:4]) for c in cells if _valid(c.get("bbox"))]
            out.append((text, _union(boxes) if boxes else None))
        return out
    lines = element.get("lines") or []
    if lines:
        return [((ln.get("text") or "").strip(),
                 list(ln["bbox"][:4]) if _valid(ln.get("bbox")) else None)
                for ln in lines if (ln.get("text") or "").strip()]
    text = (element.get("text") or "").strip()
    if not text:
        return []
    box = list(element["bbox"][:4]) if _valid(element.get("bbox")) else None
    return [(part.strip(), box) for part in text.splitlines() if part.strip()]


def layout_text(doc: dict) -> dict:
    """Page text and its geometry, from Pleias's `json` result.

    Returns `{"text", "layout"}`. `layout` is JSON-serialisable and refers to
    the text by offset: each line is `{"s": start, "e": end, "b": [x1,y1,x2,y2]}`
    with the box on the page's 0-1000 grid. Elements are separated by a blank
    line and lines within one by a newline, so the text still has paragraphs.
    """
    page = doc.get("page") or {}
    text_parts: list[str] = []
    lines: list[dict] = []
    cursor = 0
    for element in doc.get("elements") or []:
        found = _element_lines(element)
        if not found:
            continue
        if text_parts:
            text_parts.append("\n\n")
            cursor += 2
        for i, (line, box) in enumerate(found):
            if i:
                text_parts.append("\n")
                cursor += 1
            lines.append({"s": cursor, "e": cursor + len(line), **({"b": box} if box else {})})
            text_parts.append(line)
            cursor += len(line)
    text = "".join(text_parts)
    return {"text": text,
            "layout": {"v": LAYOUT_VERSION, "engine": ENGINE,
                       "width": page.get("width") or 1000, "height": page.get("height") or 1000,
                       "lines": lines}}


def boxes_for(layout: dict | str | None, start: int, end: int) -> list[list[int]]:
    """The boxes of every line that overlaps `[start, end)` of the page text."""
    if isinstance(layout, str):
        try:
            layout = json.loads(layout)
        except ValueError:
            return []
    if not isinstance(layout, dict) or end <= start:
        return []
    return [ln["b"] for ln in layout.get("lines", [])
            if ln.get("b") and ln["s"] < end and ln["e"] > start]


# ---------------------------------------------------------------------------
# Running it
# ---------------------------------------------------------------------------

_engine = None
_lock = threading.Lock()


def _load():
    global _engine
    with _lock:
        if _engine is None:
            if not installed():
                raise OrpheusError("Pleias-OCR is not downloaded. Run `orpheus ocr setup`.")
            missing = missing_dependencies()
            if missing:
                raise OrpheusError("Pleias-OCR needs " + ", ".join(missing)
                                   + ": pip install 'orpheus[ocr]'.")
            import sys
            directory = str(model_dir())
            if directory not in sys.path:
                sys.path.insert(0, directory)
            from pleias_ocr import PleiasOCR        # type: ignore[import-not-found]
            threads = int(os.environ.get("ORPHEUS_OCR_THREADS") or min(8, os.cpu_count() or 4))
            _engine = PleiasOCR(str(model_dir() / "onnx"), threads=threads, device="cpu")
        return _engine


def read_page(image_path: str) -> dict:
    """OCR one page image. Returns `{"text", "layout"}`."""
    engine = _load()
    # One page at a time: the engine holds per-call state, and the pipeline
    # already runs one document at a time.
    with _lock:
        result = engine.predict_file(image_path, include_furniture=True)
    return layout_text(result.get("json") or {})


def provider() -> Callable[[str], dict]:
    return read_page
