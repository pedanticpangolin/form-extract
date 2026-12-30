"""PDF parsing in a child process that the parent can kill.

MuPDF can spend unbounded time and memory on a tiny file (nested Form XObjects)
inside native code, where no in-process timeout can interrupt it. The parent
runs this module with a wall-clock limit; the child caps its own memory on
POSIX. The result comes back as JSON, never pickle.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys

from .. import limits
from ..limits import IngestRefused
from ..model import BBox, Element

_LIMIT_NAMES = (
    "PDF_TIMEOUT_SECONDS",
    "PDF_MEMORY_BYTES",
    "MAX_PAGES",
    "MAX_ELEMENTS",
    "MAX_TEXT_CHARS",
)
# -P keeps the working directory off sys.path; the parent's path is then used so
# the child imports the same formextract and pymupdf.
_BOOTSTRAP = (
    "import json, sys; sys.path[:] = json.loads(sys.argv[1]); "
    "from formextract.ingest.pdf_worker import main; main()"
)


def parse_pdf(path: str) -> dict:
    """Parse `path` in a child process.

    Returns ``{"has_text_layer", "elements", "page_count", "parser_version"}``.
    Raises IngestRefused for a limit or a dead parser, and re-raises the
    parser's own exception type otherwise.
    """
    timeout = float(limits.PDF_TIMEOUT_SECONDS)
    command = [
        sys.executable,
        "-P",
        "-c",
        _BOOTSTRAP,
        json.dumps([str(p) for p in sys.path]),
        json.dumps({name: getattr(limits, name) for name in _LIMIT_NAMES}),
        path,
    ]
    try:
        proc = subprocess.run(command, stdout=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise IngestRefused(
            f"document refused: PDF parsing exceeded the limit of {timeout:g} seconds"
        ) from None
    try:
        reply = json.loads(proc.stdout)
    except ValueError:
        raise IngestRefused(
            f"document refused: the PDF parser process died (exit code {proc.returncode}), "
            "from the memory limit or a parser crash"
        ) from None
    if "refused" in reply:
        raise IngestRefused(reply["refused"])
    if "error" in reply:
        raise _exception_type(reply["error"])(reply["message"])
    reply["elements"] = [
        Element(**{**item, "bbox": BBox(**item["bbox"])}) for item in reply["elements"]
    ]
    return reply


def _exception_type(name: str) -> type[Exception]:
    import builtins

    import pymupdf

    for module in (pymupdf, builtins):
        kind = getattr(module, name, None)
        if isinstance(kind, type) and issubclass(kind, Exception):
            return kind
    return RuntimeError


#: How MuPDF words a failed allocation, as an error or a warning.
_OUT_OF_MEMORY = re.compile(r"(?:m|c|re)alloc \(.*failed|out of memory")


def _cap_resources() -> None:
    try:
        import resource
        import signal
    except ImportError:  # Windows: the parent's timeout is the only bound.
        return
    # Ends the child even if the parent is killed before it can.
    if hasattr(signal, "alarm"):
        signal.alarm(int(limits.PDF_TIMEOUT_SECONDS) + 10)
    try:
        with open("/proc/self/statm") as fh:
            used = int(fh.read().split()[0]) * resource.getpagesize()
    except OSError:
        used = 0
    cap = used + int(limits.PDF_MEMORY_BYTES)
    try:
        _, hard = resource.getrlimit(resource.RLIMIT_AS)
        if hard != resource.RLIM_INFINITY:
            cap = min(cap, hard)
        resource.setrlimit(resource.RLIMIT_AS, (cap, hard))
    except (ValueError, OSError):  # not enforceable on this platform
        pass


def _run(path: str) -> dict:
    from dataclasses import asdict

    from . import pdf_text

    fitz = pdf_text._fitz()
    _cap_resources()
    with fitz.open(path) as doc:
        limits.check(doc.page_count, limits.MAX_PAGES, "number of pages")
    has_text_layer = pdf_text.probe_text_layer(path)
    elements, page_count = pdf_text.ingest_pdf_text(path) if has_text_layer else ([], None)
    # MuPDF can recover from a failed allocation and carry on with less text.
    warnings = fitz.TOOLS.mupdf_warnings().lower()
    if _OUT_OF_MEMORY.search(warnings):
        raise MemoryError
    return {
        "has_text_layer": has_text_layer,
        "elements": [asdict(e) for e in elements],
        "page_count": page_count,
        "parser_version": fitz.__version__,
    }


def main() -> None:
    # Keep the reply channel private: anything else printed goes to stderr.
    reply_fd = os.dup(1)
    os.dup2(2, 1)
    for name, value in json.loads(sys.argv[2]).items():
        setattr(limits, name, value)
    try:
        reply = _run(sys.argv[3])
        data = json.dumps(reply)
    except IngestRefused as exc:
        data = json.dumps({"refused": str(exc)})
    except Exception as exc:  # noqa: BLE001 - reported to the parent
        if isinstance(exc, MemoryError) or _OUT_OF_MEMORY.search(str(exc).lower()):
            data = json.dumps({"refused": "document refused: PDF parsing exceeded the memory limit"})
        else:
            data = json.dumps({"error": type(exc).__name__, "message": str(exc)})
    with os.fdopen(reply_fd, "w", encoding="ascii") as out:
        out.write(data)
