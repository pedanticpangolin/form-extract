"""Format-adaptive ingestion: pure I/O → Element stream (no geometry/typing logic)."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .. import limits
from ..limits import IngestRefused, UnsupportedDocument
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


def ingest(path: str | Path) -> IngestResult:
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in (".xlsx", ".pdf"):
        raise UnsupportedDocument(f"unsupported document type: {suffix or path.name}")
    check_file_size(path)
    if suffix == ".xlsx":
        elements, sheets, sheet_state = xlsx.ingest_xlsx(path)
        import openpyxl

        return IngestResult(
            elements=elements,
            backend=BackendChoice("xlsx", "source workbook present (.xlsx)"),
            parser="openpyxl",
            parser_version=openpyxl.__version__,
            page_count=len(sheets),
            sheet_names=sheets,
            sheet_state=sheet_state,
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
    )


def check_file_size(path: Path) -> None:
    """Refuse a file over ``limits.MAX_FILE_BYTES``. Raises IngestRefused."""
    if path.is_file():
        limits.check(path.stat().st_size, limits.MAX_FILE_BYTES, "file size (bytes)")
