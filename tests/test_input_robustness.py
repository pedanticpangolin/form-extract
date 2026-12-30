"""Hostile and oversized inputs (docs/input-robustness-review.md, H1-H4, M1, M2, M4).

Every input is synthetic. PDF tests skip without PyMuPDF; the tests that cap a
child's memory skip where that cannot be enforced.
"""
from __future__ import annotations

import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

from formextract import limits
from formextract.ingest import ingest
from formextract.layout import analyze
from formextract.limits import IngestRefused
from formextract.model import BBox, Element, InstanceStatus
from formextract.pipeline import Pipeline
from formextract.store import Store

M = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
P = "http://schemas.openxmlformats.org/package/2006/relationships"
LINUX = sys.platform.startswith("linux")


def _cell(ref: str, text: str) -> str:
    return f'<c r="{ref}" t="inlineStr"><is><t>{text}</t></is></c>'


def _xlsx(path: Path, rows: str = "", *, before: str = "", after: str = "",
          sheets=(("S", True),), extra: dict[str, str] | None = None,
          sheet_rels: str = "") -> Path:
    """A hand-written workbook; `sheets` is (name, has_part) pairs."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/'
            'vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/></Types>',
        )
        z.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{M}" xmlns:r="{R}"><sheets>'
            + "".join(
                f'<sheet name="{n}" sheetId="{i}" r:id="rId{i}"/>'
                for i, (n, _) in enumerate(sheets, 1)
            )
            + "</sheets></workbook>",
        )
        z.writestr(
            "xl/_rels/workbook.xml.rels",
            f'<Relationships xmlns="{P}">'
            + "".join(
                f'<Relationship Id="rId{i}" Type="{R}/worksheet" Target="worksheets/sheet{i}.xml"/>'
                for i in range(1, len(sheets) + 1)
            )
            + "</Relationships>",
        )
        for i, (_, has_part) in enumerate(sheets, 1):
            if has_part:
                z.writestr(
                    f"xl/worksheets/sheet{i}.xml",
                    f'<worksheet xmlns="{M}">{before}<sheetData>{rows}</sheetData>{after}</worksheet>',
                )
        if sheet_rels:
            z.writestr(
                "xl/worksheets/_rels/sheet1.xml.rels",
                f'<Relationships xmlns="{P}">{sheet_rels}</Relationships>',
            )
        for name, data in (extra or {}).items():
            z.writestr(name, data)
    return path


ONE_CELL = f'<row r="1">{_cell("A1", "a")}</row>'


def _run(tmp_path: Path, path: Path):
    return Pipeline(Store(tmp_path / "store")).run(path)


def _ingest_capped(path: Path) -> str:
    """ingest() in a child with 1.5 GB of address space and 40 s."""
    script = (
        "import resource, sys\n"
        "resource.setrlimit(resource.RLIMIT_AS, (1536 << 20, 1536 << 20))\n"
        f"sys.path[:] = {sys.path!r}\n"
        "from formextract.ingest import ingest\n"
        "from formextract.limits import IngestRefused\n"
        "try:\n"
        f"    print(len(ingest({str(path)!r}).elements))\n"
        "except IngestRefused as exc:\n"
        "    print(exc)\n"
    )
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=40)
    assert proc.returncode == 0, proc.stderr[-2000:]
    return proc.stdout.strip()


# -- H2: ranges must not be expanded -----------------------------------------


@pytest.mark.skipif(not LINUX, reason="needs an enforceable address-space limit")
def test_h2_two_far_apart_cells_do_not_fill_the_rectangle(tmp_path):
    rows = f'<row r="1">{_cell("A1", "a")}</row><row r="1048576">{_cell("XFD1048576", "z")}</row>'
    assert _ingest_capped(_xlsx(tmp_path / "a.xlsx", rows)) == "2"


@pytest.mark.skipif(not LINUX, reason="needs an enforceable address-space limit")
@pytest.mark.parametrize(
    "parts",
    [
        {"after": '<mergeCells><mergeCell ref="A1:XFD1048576"/></mergeCells>'},
        {"after": '<hyperlinks><hyperlink ref="A1:XFD1048576" location="S!A1"/></hyperlinks>'},
        {"before": '<cols><col min="1" max="100000000" width="2"/></cols>'},
        {
            "sheet_rels": f'<Relationship Id="c" Type="{R}/comments" Target="/xl/comments1.xml"/>',
            "extra": {
                "xl/comments1.xml": f'<comments xmlns="{M}"><authors><author>a</author></authors>'
                '<commentList><comment ref="A1:XFD1048576" authorId="0"><text><t>n</t></text>'
                "</comment></commentList></comments>"
            },
        },
    ],
    ids=["merge", "hyperlink", "columns", "comment"],
)
def test_h2_huge_ranges_are_refused(tmp_path, parts):
    path = _xlsx(tmp_path / "a.xlsx", ONE_CELL, **parts)
    assert _ingest_capped(path).startswith("document refused:")


def test_h2_ordinary_merge_is_still_read(tmp_path):
    path = _xlsx(tmp_path / "a.xlsx", ONE_CELL, after='<mergeCells><mergeCell ref="A1:XFD1"/></mergeCells>')
    (element,) = ingest(path).elements
    assert element.merged and element.bbox.x1 == 16384


# -- H4: a sheet with no part ------------------------------------------------


@pytest.mark.parametrize(
    "sheets", [(("Gone", False),), (("Kept", True), ("Gone", False))], ids=["only", "second"]
)
def test_h4_missing_sheet_part_fails_the_document(tmp_path, sheets):
    record = _run(tmp_path, _xlsx(tmp_path / "a.xlsx", ONE_CELL, sheets=sheets))
    assert record.status is InstanceStatus.FAILED
    assert record.errors == [
        f"ingest failed: document refused: 1 of {len(sheets)} sheets listed in the "
        "workbook have no sheet part"
    ]


# -- M1: layout cost ---------------------------------------------------------


def _element(i: int, x: int, y: int, text: str = "a") -> Element:
    return Element(f"e{i}", text, BBox(0, x, y, x + 1, y + 1), sheet="S")


def test_m1_long_sheet_analyses_quickly():
    elements = [
        _element(3 * row + col, col, row, text)
        for row in range(8000)
        for col, text in enumerate((f"Question {row}", "Yes", "X"))
    ]
    started = time.perf_counter()
    result = analyze(elements)
    assert time.perf_counter() - started < 25  # took over 60 s before
    assert len(result.anchors) == 8000 and len(result.marker_classes) == 8000


def test_m1_very_wide_row_is_refused(monkeypatch):
    monkeypatch.setattr(limits, "MAX_LAYOUT_WORK", 1000)
    with pytest.raises(IngestRefused, match="layout analysis work"):
        # Widening gaps, so the row does not merge into one layout column.
        analyze([_element(i, 3 * i * i, 0) for i in range(100)])


def test_m1_layout_refusal_is_recorded(tmp_path, monkeypatch):
    monkeypatch.setattr(limits, "MAX_LAYOUT_WORK", 0)
    rows = f'<row r="1">{_cell("A1", "a")}{_cell("B1", "X")}</row>'
    record = _run(tmp_path, _xlsx(tmp_path / "a.xlsx", rows))
    assert record.status is InstanceStatus.FAILED
    assert record.errors[0].startswith("layout failed: document refused:")
    assert record.residuals == [] and record.regions == []


# -- M2: no paths or document strings in records -----------------------------


@pytest.mark.parametrize("name", ["a.xlsx", "a.pdf"])
def test_m2_errors_name_the_exception_not_the_path(tmp_path, name):
    if name.endswith(".pdf"):
        pytest.importorskip("pymupdf")
    path = tmp_path / name
    path.write_bytes(b"")
    record = _run(tmp_path, path)
    expected = {"a.xlsx": "BadZipFile", "a.pdf": "EmptyFileError"}[name]
    assert record.errors == [f"ingest failed: {expected}"]
    assert record.source.backend_reason == record.errors[0]


def test_m2_relationship_id_is_not_echoed(tmp_path):
    path = _xlsx(tmp_path / "a.xlsx", ONE_CELL)
    with zipfile.ZipFile(path) as src:
        parts = {n: src.read(n) for n in src.namelist()}
    parts["xl/workbook.xml"] = parts["xl/workbook.xml"].replace(b'r:id="rId1"', b'r:id="Jane_Roe_secret"')
    with zipfile.ZipFile(path, "w") as out:
        for n, data in parts.items():
            out.writestr(n, data)
    record = _run(tmp_path, path)
    assert record.status is InstanceStatus.FAILED
    assert "Jane_Roe" not in " ".join(record.errors)


# -- M4: size limits ---------------------------------------------------------


def test_m4_oversized_part_is_refused(tmp_path):
    padding = "<!--" + " " * limits.MAX_ZIP_PART_BYTES + "-->"
    path = _xlsx(tmp_path / "a.xlsx", ONE_CELL, extra={"xl/theme/theme1.xml": padding})
    with pytest.raises(IngestRefused, match="uncompressed size of one part"):
        ingest(path)


@pytest.mark.parametrize(
    "name, value",
    [
        ("MAX_ZIP_ENTRIES", 2),
        ("MAX_ZIP_TOTAL_BYTES", 100),
        ("MAX_XLSX_CELLS", 2),
        ("MAX_XLSX_ROWS", 0),
        ("MAX_SHEET_XML_ELEMENTS", 3),
        ("MAX_MERGES", 0),
        ("MAX_RANGE_CELLS", 1),
        ("MAX_ELEMENTS", 2),
        ("MAX_TEXT_CHARS", 2),
    ],
)
def test_m4_each_xlsx_limit_refuses_rather_than_truncates(tmp_path, monkeypatch, name, value):
    rows = f'<row r="1">{_cell("A1", "a")}{_cell("B1", "b")}{_cell("C1", "c")}</row>'
    path = _xlsx(tmp_path / "a.xlsx", rows, after='<mergeCells><mergeCell ref="D1:E1"/></mergeCells>')
    assert len(ingest(path).elements) == 3
    monkeypatch.setattr(limits, name, value)
    with pytest.raises(IngestRefused):
        ingest(path)


def test_m4_oversized_file_is_not_copied_into_the_store(tmp_path, monkeypatch):
    monkeypatch.setattr(limits, "MAX_FILE_BYTES", 10)
    record = _run(tmp_path, _xlsx(tmp_path / "a.xlsx", ONE_CELL))
    assert record.status is InstanceStatus.FAILED
    assert record.errors == [
        "ingest failed: document refused: file size (bytes) exceeds the limit of 10"
    ]
    assert list((tmp_path / "store" / "raw").iterdir()) == []


# -- PDF: H1, H3, M4 ---------------------------------------------------------


def _fan_pdf(path: Path, levels: int) -> Path:
    """Nested Form XObjects, each drawing the next ten times."""

    def stream(head: bytes, data: bytes) -> bytes:
        return b"<<" + head + b"/Length %d>>\nstream\n" % len(data) + data + b"\nendstream"

    def form(ref: int, data: bytes) -> bytes:
        head = (
            b"/Type/XObject/Subtype/Form/BBox[0 0 612 792]"
            b"/Resources<</Font<</H 5 0 R>>/XObject<</F %d 0 R>>>>" % ref
        )
        return stream(head, data)

    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R"
        b"/Resources<</Font<</H 5 0 R>>/XObject<</F 6 0 R>>>>>>",
        stream(b"", b"/F Do"),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
        *[form(7 + i, b"/F Do " * 10) for i in range(levels)],
        form(6 + levels, b"BT /H 1 Tf 1 1 Td (a) Tj ET"),
    ]
    out, offsets = b"%PDF-1.7\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (len(objects) + 1, xref)
    path.write_bytes(out)
    return path


def test_h1_runaway_pdf_is_killed_at_the_time_limit(tmp_path, monkeypatch):
    pytest.importorskip("pymupdf")
    monkeypatch.setattr(limits, "PDF_TIMEOUT_SECONDS", 3.0)
    path = _fan_pdf(tmp_path / "a.pdf", 9)  # hours of work, about 3 KB
    started = time.perf_counter()
    record = _run(tmp_path, path)
    assert time.perf_counter() - started < 20
    assert record.status is InstanceStatus.FAILED
    assert record.errors == [
        "ingest failed: document refused: PDF parsing exceeded the limit of 3 seconds"
    ]


@pytest.mark.skipif(not LINUX, reason="the parser memory cap is checked on Linux")
def test_h1_parser_memory_is_capped(tmp_path, monkeypatch):
    fitz = pytest.importorskip("pymupdf")
    doc = fitz.open()
    for _ in range(100):
        page = doc.new_page()
        for line in range(60):
            page.insert_text((20, 30 + line * 12), "one two three four five six seven eight")
    doc.save(tmp_path / "a.pdf", deflate=True)
    monkeypatch.setattr(limits, "PDF_MEMORY_BYTES", 1 << 20)
    with pytest.raises(IngestRefused, match="memory"):
        ingest(tmp_path / "a.pdf")


def _form_pdf(path: Path, kind: str, on: bool, *, printed: str = "") -> Path:
    fitz = pytest.importorskip("pymupdf")
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 112), "I agree")
    if printed:
        page.insert_text((164, 111), printed)
    widget = fitz.Widget()
    widget.field_name = "agree"
    widget.field_type = getattr(fitz, f"PDF_WIDGET_TYPE_{kind}")
    widget.rect = fitz.Rect(160, 100, 175, 115)
    widget.field_value = True if kind == "CHECKBOX" else False
    page.add_widget(widget)
    if kind == "CHECKBOX":
        widget.field_value = on
        widget.update()
    elif on:
        doc.xref_set_key(next(page.widgets()).xref, "AS", "/Yes")
    doc.save(path)
    return path


def _texts(path: Path) -> list[str]:
    return [e.text for e in ingest(path).elements]


@pytest.mark.parametrize("kind", ["CHECKBOX", "RADIOBUTTON"])
def test_h3_button_state_is_a_mark_or_nothing(tmp_path, kind):
    assert _texts(_form_pdf(tmp_path / "on.pdf", kind, True)) == ["I", "agree", "\u2714"]
    assert _texts(_form_pdf(tmp_path / "off.pdf", kind, False)) == ["I", "agree"]


def test_h3_tick_is_classified_as_a_mark(tmp_path):
    result = ingest(_form_pdf(tmp_path / "on.pdf", "CHECKBOX", True))
    assert [g.kind.value for g in analyze(result.elements).glyphs] == ["check"]


def test_h3_text_printed_inside_a_box_is_kept(tmp_path):
    path = _form_pdf(tmp_path / "a.pdf", "CHECKBOX", False, printed="N")
    assert _texts(path) == ["I", "agree", "N"]


def test_m4_page_limit(tmp_path, monkeypatch):
    fitz = pytest.importorskip("pymupdf")
    doc = fitz.open()
    for _ in range(3):
        doc.new_page().insert_text((72, 72), "word")
    doc.save(tmp_path / "a.pdf")
    assert len(ingest(tmp_path / "a.pdf").elements) == 3
    for name, what in (("MAX_PAGES", "pages"), ("MAX_ELEMENTS", "elements"), ("MAX_TEXT_CHARS", "characters")):
        with monkeypatch.context() as patch:
            patch.setattr(limits, name, 2)
            with pytest.raises(IngestRefused, match=what):
                ingest(tmp_path / "a.pdf")
