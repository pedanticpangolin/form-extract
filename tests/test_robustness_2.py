"""Known gaps and typed refusals (docs/input-robustness-review.md, M3 and L1-L4),
and the Windows memory limit of the PDF parser. Every input is synthetic."""
from __future__ import annotations

import ctypes
import os
import sys
import types
import zipfile
from pathlib import Path

import pytest

from formextract import limits
from formextract.ingest import ingest, pdf_worker
from formextract.model import InstanceRecord, InstanceStatus, from_json, to_json
from formextract.pipeline import Pipeline
from formextract.store import Store

from test_input_robustness import M, ONE_CELL, R, _cell, _xlsx


def _run(tmp_path: Path, path: Path) -> InstanceRecord:
    return Pipeline(Store(tmp_path / "store")).run(path)


def _gaps(tmp_path: Path, rows: str, **parts) -> list[str]:
    record = _run(tmp_path, _xlsx(tmp_path / "a.xlsx", rows, **parts))
    assert record.status is not InstanceStatus.FAILED, record.errors
    # The gaps survive the round trip through the store's JSON.
    assert from_json(InstanceRecord, to_json(record)).known_gaps == record.known_gaps
    return record.known_gaps


def _row(*cells: str) -> str:
    return f'<row r="1">{"".join(cells)}</row>'


# -- M3, XLSX ----------------------------------------------------------------


def test_a_complete_workbook_has_no_gaps(tmp_path):
    rows = _row(
        _cell("A1", "a"),
        '<c r="B1"><f>1+1</f><v>2</v></c>',
        '<c r="C1" t="str"><f>""</f><v></v></c>',  # a stored, empty result
        '<c r="D1" s="0"/>',
    )
    record = _run(tmp_path, _xlsx(tmp_path / "a.xlsx", rows))
    assert record.known_gaps == []
    assert "known_gaps" not in to_json(record)


def test_m3_formula_without_a_stored_value(tmp_path):
    rows = _row(_cell("A1", "a"), '<c r="B1"><f>1+1</f></c>', '<c r="C1"><f>2+2</f><v></v></c>')
    assert _gaps(tmp_path, rows) == ["sheet 1: formula cells with no stored value were not read: 2"]


@pytest.mark.parametrize(
    "merges, hidden",
    [(["A1:B1"], 1), (["A1:B1", "B1:C1"], 2)],
    ids=["merged", "overlapping"],
)
def test_m3_cells_hidden_by_merges(tmp_path, merges, hidden):
    rows = _row(_cell("A1", "a"), _cell("B1", "b"), _cell("C1", "c") if hidden == 2 else "")
    refs = "".join(f'<mergeCell ref="{m}"/>' for m in merges)
    assert _gaps(tmp_path, rows, after=f"<mergeCells>{refs}</mergeCells>") == [
        f"sheet 1: cells hidden by merged ranges were not read: {hidden}"
    ]


@pytest.mark.parametrize("second", [_cell("A1", "new"), '<c r="A1"/>'], ids=["value", "empty"])
def test_m3_duplicate_cell_reference(tmp_path, second):
    rows = _row(_cell("A1", "old"), second, _cell("B1", "b"))
    assert _gaps(tmp_path, rows) == [
        "sheet 1: values were replaced by a later cell with the same reference: 1"
    ]


def test_m3_comment_and_header(tmp_path):
    gaps = _gaps(
        tmp_path,
        ONE_CELL,
        after="<headerFooter><oddHeader>&amp;CSynthetic header</oddHeader></headerFooter>",
        sheet_rels=f'<Relationship Id="c" Type="{R}/comments" Target="/xl/comments1.xml"/>',
        extra={
            "xl/comments1.xml": f'<comments xmlns="{M}"><authors><author>a</author></authors>'
            '<commentList><comment ref="A1" authorId="0"><text><t>note</t></text>'
            "</comment></commentList></comments>"
        },
    )
    assert gaps == [
        "sheet 1: cell comments were not read: 1",
        "sheet 1: page header or footer text was not read",
    ]


def test_m3_empty_workbook(tmp_path):
    assert _gaps(tmp_path, "") == ["no text was found in the document"]


# -- M3, PDF -----------------------------------------------------------------


def _pdf(path: Path, pages: list[str]) -> Path:
    """One page per entry: "text", "image", "both" or "blank"."""
    fitz = pytest.importorskip("pymupdf")
    doc = fitz.open()
    for kind in pages:
        page = doc.new_page()
        if kind in ("text", "both"):
            page.insert_text((72, 72), "typed words here")
        if kind in ("image", "both"):
            pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 8, 8))
            pixmap.clear_with(128)
            page.insert_image(fitz.Rect(72, 200, 300, 400), pixmap=pixmap)
    doc.save(path)
    return path


def test_m3_image_pages_and_images(tmp_path):
    record = _run(tmp_path, _pdf(tmp_path / "a.pdf", ["text", "image", "both", "blank"]))
    assert record.known_gaps == [
        "pages with no text layer were not read: 2",
        "images were not read on pages: 3",
    ]


def test_m3_truncated_pdf(tmp_path):
    whole = _pdf(tmp_path / "whole.pdf", ["text"] * 20).read_bytes()
    path = tmp_path / "cut.pdf"
    path.write_bytes(whole[: len(whole) * 3 // 10])
    record = _run(tmp_path, path)
    assert record.status is not InstanceStatus.FAILED, record.errors
    assert (
        "the PDF is damaged and was repaired on opening; content may be missing"
        in record.known_gaps
    )


def test_m3_corrupt_page_stream(tmp_path):
    fitz = pytest.importorskip("pymupdf")
    path = _pdf(tmp_path / "a.pdf", ["text", "text"])
    with fitz.open(path) as doc:
        xref = doc[1].get_contents()[0]
        doc.update_stream(xref, b"not a flate stream", compress=False)
        doc.xref_set_key(xref, "Filter", "/FlateDecode")
        doc.save(tmp_path / "bad.pdf")
    record = _run(tmp_path, tmp_path / "bad.pdf")
    assert record.known_gaps == ["the PDF parser reported errors; content may be missing"]


# -- L1: names and file types ------------------------------------------------


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs a byte file name")
@pytest.mark.parametrize("suffix", [".xlsx", ".pdf", ".xl\udcff"])
def test_l1_file_name_that_is_not_utf8(tmp_path, suffix):
    if suffix == ".pdf":
        source = _pdf(tmp_path / "s.pdf", ["text"])
    else:
        source = _xlsx(tmp_path / "s.xlsx", ONE_CELL)
    path = tmp_path / os.fsdecode(b"form\xff" + os.fsencode(suffix))
    source.rename(path)
    record = _run(tmp_path, path)
    assert record.source.original_filename.startswith("form\ufffd")
    assert "the file name is not valid UTF-8 and was stored altered" in record.known_gaps
    if suffix in (".xlsx", ".pdf"):
        assert record.status is not InstanceStatus.FAILED, record.errors


@pytest.mark.parametrize("kind", ["directory", "fifo"])
@pytest.mark.parametrize("suffix", [".xlsx", ".pdf"])
def test_l1_not_a_regular_file(tmp_path, kind, suffix):
    path = tmp_path / f"x{suffix}"
    if kind == "directory":
        path.mkdir()
    elif hasattr(os, "mkfifo"):
        os.mkfifo(path)
    else:
        pytest.skip("no FIFOs on this platform")
    # A child process, so that a regression blocks the child and not the suite.
    import subprocess

    script = (
        f"import sys; sys.path[:] = {sys.path!r}\n"
        "from formextract.pipeline import Pipeline\n"
        "from formextract.store import Store\n"
        f"r = Pipeline(Store({str(tmp_path / 'store')!r})).run({str(path)!r})\n"
        "print(r.status.value, r.errors)\n"
    )
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30)
    assert proc.stdout.strip() == (
        "failed ['ingest failed: document refused: not a regular file']"
    ), proc.stderr[-2000:]


# -- L2 and L3: one error type, fixed messages -------------------------------


@pytest.mark.parametrize("name", ["garbage.xlsx", "garbage.pdf", "missing.xlsx", "scan.pdf", "a.doc"])
def test_l2_ingest_raises_one_type_with_a_fixed_message(tmp_path, name):
    path = tmp_path / name
    if name.endswith(".pdf"):
        pytest.importorskip("pymupdf")
    if name == "scan.pdf":
        _pdf(path, ["image"])
    elif name != "missing.xlsx":
        path.write_bytes(b"%PDF-1.7 synthetic garbage")
    with pytest.raises(limits.IngestError) as caught:
        ingest(path)
    assert str(tmp_path) not in str(caught.value) and name not in str(caught.value)


def test_l3_document_string_is_not_in_the_message(tmp_path):
    path = _xlsx(tmp_path / "a.xlsx", ONE_CELL)
    with zipfile.ZipFile(path) as src:
        parts = {n: src.read(n) for n in src.namelist()}
    parts["xl/workbook.xml"] = parts["xl/workbook.xml"].replace(b"rId1", b"Jane_Roe_secret")
    with zipfile.ZipFile(path, "w") as out:
        for n, data in parts.items():
            out.writestr(n, data)
    with pytest.raises(limits.IngestError) as caught:
        ingest(path)
    assert "Jane_Roe" not in str(caught.value) and str(caught.value)


def test_l3_resolution_failure_names_the_exception_only(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise KeyError("Jane_Roe_secret")

    monkeypatch.setattr("formextract.pipeline.author_drafts", fail)
    pipeline = Pipeline(Store(tmp_path / "store"), llm_client=object())
    record = pipeline.run(_xlsx(tmp_path / "a.xlsx", ONE_CELL))
    assert record.errors == ["resolution failed: KeyError"]


# -- L4: the suffix does not choose the parser -------------------------------


@pytest.mark.parametrize(
    "content",
    [
        b"<html><body><p>synthetic words</p></body></html>",
        b"<html><!-- %PDF-1.7 --><body><p>synthetic words</p></body></html>",
        b'<svg xmlns="http://www.w3.org/2000/svg"><text x="1" y="9">word</text></svg>',
    ],
    ids=["html", "html-with-header-text", "svg"],
)
def test_l4_other_formats_named_pdf_are_not_read(tmp_path, content):
    pytest.importorskip("pymupdf")
    path = tmp_path / "a.pdf"
    path.write_bytes(content)
    record = _run(tmp_path, path)
    assert record.status is InstanceStatus.FAILED
    assert record.residuals == []


# -- the PDF memory limit on Windows ------------------------------------------


class _Function:
    def __init__(self, result):
        self.result, self.calls = result, []

    def __call__(self, *args):
        self.calls.append(args)
        return self.result


def _fake_kernel32(monkeypatch, *, accepted=1):
    kernel32 = types.SimpleNamespace(
        CreateJobObjectW=_Function(11),
        SetInformationJobObject=_Function(accepted),
        AssignProcessToJobObject=_Function(1),
        GetCurrentProcess=_Function(-1),
        K32GetProcessMemoryInfo=_Function(0),
    )
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: kernel32, raising=False)
    monkeypatch.setitem(sys.modules, "resource", None)  # as on Windows
    return kernel32


def test_windows_parser_joins_a_job_with_a_memory_limit(monkeypatch):
    kernel32 = _fake_kernel32(monkeypatch)
    monkeypatch.setattr(limits, "PDF_MEMORY_BYTES", 123456)
    pdf_worker._cap_resources()
    (job, info_class, pointer, size), = kernel32.SetInformationJobObject.calls
    info = pointer._obj
    assert (job, info_class, size) == (11, 9, ctypes.sizeof(info))
    assert info.BasicLimitInformation.LimitFlags == 0x100
    assert info.ProcessMemoryLimit == 123456
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert size == 144  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, 64-bit
    assert kernel32.AssignProcessToJobObject.calls == [(11, -1)]


def test_windows_refusal_of_the_limit_is_reported(monkeypatch, capsys):
    _fake_kernel32(monkeypatch, accepted=0)
    pdf_worker._cap_resources()
    assert "memory limit could not be set" in capsys.readouterr().err
