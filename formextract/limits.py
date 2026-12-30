"""Input limits. Exceeding one refuses the document; nothing is truncated.

The values are module attributes, so a caller with a legitimately larger
document can raise one (``formextract.limits.MAX_PAGES = 5000``). Each is read
at the time of use and the PDF ones are passed on to the parser process.
"""
from __future__ import annotations


class IngestError(ValueError):
    """The one error type ``ingest()`` raises. The message is fixed text,
    numbers and class names only, so it is safe to store in a record."""


class IngestRefused(IngestError):
    """A document was refused. The message is fixed text and numbers only (no
    path, no document content), so it is safe to store in a record."""


class UnsupportedDocument(IngestError):
    """The file suffix names no supported format."""


class IngestFailed(IngestError):
    """A parser or the OS failed. ``kind`` is its exception class name; the
    original exception, whose text may hold paths, is ``__cause__``."""

    def __init__(self, kind: str):
        super().__init__(f"could not read the document: {kind}")
        self.kind = kind


class NoTextLayer(IngestError, NotImplementedError):
    """A PDF with no text layer; image ingestion is not implemented."""


#: Size of the input file. Checked before it is read into the store.
MAX_FILE_BYTES = 100 * 1024 * 1024

# -- XLSX, checked from the zip directory and the XML before openpyxl loads it
MAX_ZIP_ENTRIES = 10_000
#: Uncompressed size of one zip member, and of all of them together.
MAX_ZIP_PART_BYTES = 50 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 200 * 1024 * 1024
#: Cells stored in the sheet XML, styled-but-empty ones included.
MAX_XLSX_CELLS = 500_000
MAX_XLSX_ROWS = 200_000
#: XML elements of any kind in the sheet and comment parts together.
MAX_SHEET_XML_ELEMENTS = 5_000_000
#: Cell positions covered by merge, hyperlink and comment ranges (openpyxl
#: creates an object for each).
MAX_RANGE_CELLS = 500_000
#: Merge ranges; openpyxl's handling of them is quadratic in their number.
MAX_MERGES = 20_000
#: Sum of the column spans of all ``<col>`` entries.
MAX_COL_SPAN = 2_000_000

# -- PDF, parsed in a separate process
PDF_TIMEOUT_SECONDS = 60.0
#: Address space the parser process may add after start-up (POSIX only).
PDF_MEMORY_BYTES = 2 * 1024 * 1024 * 1024
MAX_PAGES = 2_000

# -- both formats
#: Text elements (XLSX cells with a value, PDF words).
MAX_ELEMENTS = 500_000
#: Characters of element text, a shared string counted once per use.
MAX_TEXT_CHARS = 20_000_000
#: Layout analysis: same-row element pairings plus mark tokens.
MAX_LAYOUT_WORK = 20_000_000


def printable(text: str) -> str:
    """`text` with lone surrogates (from a file name that is not valid UTF-8)
    replaced, so that it can be written out as UTF-8."""
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def check(value: int, limit: int, what: str) -> None:
    if value > limit:
        raise IngestRefused(f"document refused: {what} exceeds the limit of {limit}")
