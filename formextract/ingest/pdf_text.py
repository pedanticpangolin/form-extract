"""PDF-with-text-layer ingestion → Element stream (word-level bounding boxes)."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from .. import limits
from ..model import BBox, Element


class PdfBackendUnavailable(ImportError):
    """The optional PDF backend (pymupdf) is not installed."""


def _fitz():
    try:
        import pymupdf as fitz
    except ImportError as exc:  # pragma: no cover - exercised via subprocess
        raise PdfBackendUnavailable(
            "PDF support requires the optional 'pdf' extra: "
            "pip install 'form-extract[pdf]'"
        ) from exc
    return fitz


def probe_text_layer(path: str | Path) -> bool:
    fitz = _fitz()
    with fitz.open(str(path)) as doc:
        for page in doc:
            if page.get_text("words"):
                return True
    return False


def _span_styles(page) -> list[tuple[tuple[float, float, float, float], str | None, float | None, int | None]]:
    fitz = _fitz()
    styles = []
    data = page.get_text("dict", flags=fitz.TEXTFLAGS_TEXT)
    for block in data.get("blocks", []):
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                if span.get("text", "").strip():
                    styles.append((span["bbox"], span.get("font"), span.get("size"), span.get("color")))
    return styles


#: What a ticked checkbox or selected radio button becomes; ``layout`` reads it
#: as a mark. An unticked one adds nothing.
_TICK = "\u2714"


def _apply_buttons(doc, page, page_index: int, elements: list[Element]) -> list[Element]:
    """Replace checkbox and radio appearance glyphs with the widget's state.

    MuPDF reads the appearance of a ticked box as the letters of its
    ZapfDingbats glyph ("3" for a check mark). Words that exist only because of
    annotation appearances, inside a button, are those glyphs; text printed on
    the page itself is kept.
    """
    fitz = _fitz()
    buttons = []
    for widget in page.widgets():
        if widget.field_type not in (
            fitz.PDF_WIDGET_TYPE_CHECKBOX,
            fitz.PDF_WIDGET_TYPE_RADIOBUTTON,
        ):
            continue
        flags = doc.xref_get_key(widget.xref, "F")
        if flags[0] == "int" and int(flags[1]) & (2 | 32):  # Hidden, NoView
            continue
        kind, state = doc.xref_get_key(widget.xref, "AS")
        if kind != "name":
            state = str(widget.field_value)
        buttons.append((widget.xref, widget.rect, state.lstrip("/") not in ("Off", "False", "None", "")))
    if not buttons:
        return elements

    bare = fitz.TextPage(page.get_displaylist(annots=False).get_textpage(flags=fitz.TEXTFLAGS_WORDS))
    printed: dict[str, list[tuple[float, float]]] = {}
    for x0, y0, _x1, _y1, word, *_ in bare.extractWORDS():
        printed.setdefault(word, []).append((x0, y0))

    def is_appearance(e: Element) -> bool:
        cx, cy = e.bbox.center_x, e.bbox.center_y
        if not any(r.x0 <= cx <= r.x1 and r.y0 <= cy <= r.y1 for _, r, _on in buttons):
            return False
        return not any(
            abs(e.bbox.x0 - x) < 0.5 and abs(e.bbox.y0 - y) < 0.5
            for x, y in printed.get(e.text, ())
        )

    kept = [e for e in elements if not is_appearance(e)]
    for xref, rect, ticked in buttons:
        if ticked:
            kept.append(
                Element(
                    element_id=f"p{page_index}:widget{xref}",
                    text=_TICK,
                    bbox=BBox(page=page_index, x0=rect.x0, y0=rect.y0, x1=rect.x1, y1=rect.y1),
                )
            )
    return kept


def ingest_pdf_text(path: str | Path) -> tuple[list[Element], int]:
    fitz = _fitz()
    elements: list[Element] = []
    text_chars = 0
    with fitz.open(str(path)) as doc:
        for page_index, page in enumerate(doc):
            styles = _span_styles(page)
            page_elements: list[Element] = []
            for x0, y0, x1, y1, word, b_i, l_i, w_i in page.get_text("words"):
                if not word.strip():
                    continue
                cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
                font, size, color = None, None, None
                for s_bbox, s_font, s_size, s_color in styles:
                    sx0, sy0, sx1, sy1 = s_bbox
                    if sx0 - 1 <= cx <= sx1 + 1 and sy0 - 1 <= cy <= sy1 + 1:
                        font, size, color = s_font, s_size, s_color
                        break
                text_chars += len(word)
                limits.check(text_chars, limits.MAX_TEXT_CHARS, "characters of text")
                limits.check(
                    len(elements) + len(page_elements) + 1,
                    limits.MAX_ELEMENTS,
                    "number of text elements",
                )
                page_elements.append(
                    Element(
                        element_id=f"p{page_index}:b{b_i}:l{l_i}:w{w_i}",
                        text=word,
                        bbox=BBox(page=page_index, x0=x0, y0=y0, x1=x1, y1=y1),
                        font=font,
                        size=size,
                        color=color,
                    )
                )
            elements.extend(_apply_buttons(doc, page, page_index, page_elements))
        page_count = doc.page_count
    return elements, page_count


def layout_view(path: str | Path) -> str | None:
    """`pdftotext -layout` 2D text view, when the binary is available."""
    exe = shutil.which("pdftotext")
    if exe is None:
        return None
    proc = subprocess.run(
        [exe, "-layout", "-enc", "UTF-8", str(path), "-"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode != 0:
        return None
    return proc.stdout
