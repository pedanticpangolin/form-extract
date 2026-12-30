"""Format-adaptive ingestion: pure I/O → Element stream (no geometry/typing logic)."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .. import limits
from ..limits import IngestError, IngestFailed, IngestRefused, UnsupportedDocument
from ..model import Element
from . import pdf_text, pdf_worker, xlsx
from .pdf_image import ingest_pdf_image


@dataclass
class BackendChoice:
    name: str
    reason: str
    has_text_layer: bool | None = None


@dataclass
class IngestResult:
    elements: list[Element]
    backend: BackendChoice
    parser: str
    parser_version: str
    page_count: int | None = None
    sheet_names: list[str] = field(default_factory=list)
    sheet_state: dict[str, str] = field(default_factory=dict)
    #: Content that is in the document and not in ``elements``. Fixed text,
    #: counts, and sheet or page numbers only.
    known_gaps: list[str] = field(default_factory=list)


def ingest(path: str | Path) -> IngestResult:
    """Read a document. Raises IngestError (or a subclass) for anything wrong
    with the file, and PdfBackendUnavailable when PyMuPDF is not installed."""
    try:
        result = _ingest(path)
    except (IngestError, pdf_text.PdfBackendUnavailable):
        raise
    except Exception as exc:
        raise IngestFailed(type(exc).__name__) from exc
    if not result.elements:
        result.known_gaps.append("no text was found in the document")
    return result


def _ingest(path: str | Path) -> IngestResult:
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in (".xlsx", ".pdf"):
        raise UnsupportedDocument("unsupported document type (only .xlsx and .pdf are read)")
    check_file_size(path)
    if suffix == ".xlsx":
        gaps: list[str] = []
        elements, sheets, sheet_state = xlsx.ingest_xlsx(path, gaps)
        import openpyxl

        return IngestResult(
            elements=elements,
            backend=BackendChoice("xlsx", "source workbook present (.xlsx)"),
            parser="openpyxl",
            parser_version=openpyxl.__version__,
            page_count=len(sheets),
            sheet_names=sheets,
            sheet_state=sheet_state,
            known_gaps=gaps,
        )
    pdf_text._fitz()  # fail here, typed, when the optional backend is missing
    parsed = pdf_worker.parse_pdf(str(path))
    if not parsed["has_text_layer"]:
        return ingest_pdf_image(path)
    return IngestResult(
        elements=parsed["elements"],
        backend=BackendChoice("pdf_text", "pdf with text layer", has_text_layer=True),
        parser="pymupdf",
        parser_version=parsed["parser_version"],
        page_count=parsed["page_count"],
        known_gaps=parsed["known_gaps"],
    )


def check_file_size(path: Path) -> None:
    """Refuse a directory, FIFO or device, and a file over
    ``limits.MAX_FILE_BYTES``. Raises IngestRefused."""
    if path.exists() and not path.is_file():
        # Opening a FIFO blocks until something writes to it.
        raise IngestRefused("document refused: not a regular file")
    if path.is_file():
        limits.check(path.stat().st_size, limits.MAX_FILE_BYTES, "file size (bytes)")
