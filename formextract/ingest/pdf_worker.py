"""PDF parsing in a child process that the parent can kill.

MuPDF can spend unbounded time and memory on a tiny file (nested Form XObjects)
inside native code, where no in-process timeout can interrupt it. The parent
runs this module with a wall-clock limit; the child caps its own memory on
POSIX and Windows. The result comes back as JSON, never pickle.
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

    Returns ``{"has_text_layer", "elements", "page_count", "known_gaps",
    "parser_version"}``.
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


def _cap_windows() -> bool:
    """Put this process in a Job Object that limits its committed memory to what
    it uses now plus ``limits.PDF_MEMORY_BYTES``. False if Windows refuses."""
    import ctypes

    handle, dword, size_t = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_size_t

    class Basic(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", dword),
            ("MinimumWorkingSetSize", size_t),
            ("MaximumWorkingSetSize", size_t),
            ("ActiveProcessLimit", dword),
            ("Affinity", size_t),
            ("PriorityClass", dword),
            ("SchedulingClass", dword),
        ]

    class Extended(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", Basic),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", size_t),
            ("JobMemoryLimit", size_t),
            ("PeakProcessMemoryUsed", size_t),
            ("PeakJobMemoryUsed", size_t),
        ]

    class Counters(ctypes.Structure):
        _fields_ = [("cb", dword), ("PageFaultCount", dword)] + [
            (name, size_t)
            for name in (
                "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage",
            )
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # Handles are pointer sized; ctypes would otherwise truncate them to int.
    for function, result, arguments in (
        (kernel32.CreateJobObjectW, handle, [handle, ctypes.c_wchar_p]),
        (kernel32.SetInformationJobObject, ctypes.c_int, [handle, ctypes.c_int, handle, dword]),
        (kernel32.AssignProcessToJobObject, ctypes.c_int, [handle, handle]),
        (kernel32.GetCurrentProcess, handle, []),
        (kernel32.K32GetProcessMemoryInfo, ctypes.c_int, [handle, handle, dword]),
    ):
        function.restype, function.argtypes = result, arguments

    process = kernel32.GetCurrentProcess()
    counters = Counters(cb=ctypes.sizeof(Counters))
    used = 0
    if kernel32.K32GetProcessMemoryInfo(process, ctypes.byref(counters), counters.cb):
        used = counters.PagefileUsage
    info = Extended()
    info.BasicLimitInformation.LimitFlags = 0x100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
    info.ProcessMemoryLimit = used + int(limits.PDF_MEMORY_BYTES)
    # The handle is left open: the job lasts as long as this process.
    job = kernel32.CreateJobObjectW(None, None)
    return bool(
        job
        and kernel32.SetInformationJobObject(
            job, 9, ctypes.byref(info), ctypes.sizeof(info)  # ExtendedLimitInformation
        )
        and kernel32.AssignProcessToJobObject(job, process)
    )


def _cap_resources() -> None:
    try:
        import resource
        import signal
    except ImportError:  # Windows
        if not _cap_windows():
            print("formextract: the PDF memory limit could not be set", file=sys.stderr)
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
    with pdf_text.open_pdf(path) as doc:
        limits.check(doc.page_count, limits.MAX_PAGES, "number of pages")
    has_text_layer = pdf_text.probe_text_layer(path)
    elements, page_count = pdf_text.ingest_pdf_text(path) if has_text_layer else ([], None)
    known_gaps = pdf_text.pdf_gaps(path) if has_text_layer else []
    # MuPDF can recover from a failed allocation and carry on with less text.
    warnings = fitz.TOOLS.mupdf_warnings().lower()
    if _OUT_OF_MEMORY.search(warnings):
        raise MemoryError
    return {
        "has_text_layer": has_text_layer,
        "elements": [asdict(e) for e in elements],
        "page_count": page_count,
        "known_gaps": known_gaps,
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
