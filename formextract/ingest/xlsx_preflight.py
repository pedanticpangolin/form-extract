"""Bound an .xlsx before openpyxl loads it, and confirm no sheet is missing.

openpyxl expands ranges into cell objects while loading and silently skips a
sheet whose part is absent, so both have to be checked beforehand. The workbook
is resolved with openpyxl's own reader steps, so the parts inspected are the
parts it will load; the sheet XML is streamed, not built into a tree.
"""
from __future__ import annotations

import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree.ElementTree import iterparse

from openpyxl.packaging.relationship import get_dependents, get_rels_path
from openpyxl.reader.excel import ExcelReader
from openpyxl.utils.cell import coordinate_to_tuple, range_boundaries
from openpyxl.xml.constants import COMMENTS_NS

from .. import limits
from ..limits import IngestRefused, check


def _check_archive(path: str) -> None:
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
    check(len(infos), limits.MAX_ZIP_ENTRIES, "number of zip entries")
    total = 0
    for info in infos:
        # zipfile never returns more than the declared size for a member.
        check(info.file_size, limits.MAX_ZIP_PART_BYTES, "uncompressed size of one part (bytes)")
        total += info.file_size
    check(total, limits.MAX_ZIP_TOTAL_BYTES, "total uncompressed size (bytes)")


_HEADER_FOOTER = {
    f"{page}{part}" for page in ("odd", "even", "first") for part in ("Header", "Footer")
}


@dataclass
class SheetContent:
    """What one worksheet's XML holds, to compare with what is extracted."""

    #: (row, column) of cells whose last occurrence has a stored value.
    valued: set = field(default_factory=set)
    uncached_formulas: int = 0
    #: Values overwritten by a later cell with the same reference.
    overwritten: int = 0
    comments: int = 0
    header_footer: bool = False


class _Totals:
    elements = cells = rows = range_cells = merges = col_span = 0

    def add_range(self, ref: str | None) -> None:
        if not ref:
            return
        min_col, min_row, max_col, max_row = range_boundaries(ref)
        if None in (min_col, min_row, max_col, max_row):
            raise IngestRefused("document refused: a cell range with no row or column bounds")
        self.range_cells += (abs(max_col - min_col) + 1) * (abs(max_row - min_row) + 1)
        check(self.range_cells, limits.MAX_RANGE_CELLS, "cells covered by merge, link and comment ranges")


def _scan(
    archive: zipfile.ZipFile, part: str, totals: _Totals, content: SheetContent
) -> None:
    """Stream one XML part, counting what openpyxl would materialise and noting
    in `content` what extraction cannot carry."""
    stack: list = []
    # Cell positions are numbered as openpyxl's reader numbers them.
    row = column = 0
    formula = value = inline = False
    with archive.open(part) as src:
        for event, element in iterparse(src, events=("start", "end")):
            if event == "start":
                name = element.tag.rsplit("}", 1)[-1]
                if name == "row":
                    given = element.get("r")
                    row, column = int(float(given)) if given else row + 1, 0
                elif stack and stack[-1].tag.rsplit("}", 1)[-1] == "row":
                    formula = value = inline = False
                stack.append(element)
                continue
            stack.pop()
            totals.elements += 1
            check(totals.elements, limits.MAX_SHEET_XML_ELEMENTS, "number of XML elements in the sheets")
            name = element.tag.rsplit("}", 1)[-1]
            parent = stack[-1].tag.rsplit("}", 1)[-1] if stack else ""
            if parent == "row":
                # openpyxl reads every child of a row as a cell.
                totals.cells += 1
                check(totals.cells, limits.MAX_XLSX_CELLS, "number of stored cells")
                ref = element.get("r")
                if ref:
                    at = coordinate_to_tuple(ref)
                    column = at[1]
                else:
                    column += 1
                    at = (row, column)
                stored = inline if element.get("t") == "inlineStr" else value
                if at in content.valued:
                    content.overwritten += 1
                    content.valued.discard(at)
                if stored:
                    content.valued.add(at)
                elif formula:
                    content.uncached_formulas += 1
            elif name == "row":
                totals.rows += 1
                check(totals.rows, limits.MAX_XLSX_ROWS, "number of rows")
            elif name == "mergeCell":
                totals.merges += 1
                check(totals.merges, limits.MAX_MERGES, "number of merged ranges")
                totals.add_range(element.get("ref"))
            elif name in ("hyperlink", "comment"):
                totals.add_range(element.get("ref"))
                content.comments += name == "comment"
            elif name == "f":
                formula = True
            elif name == "v":
                # A text formula may store an empty result; nothing is lost.
                value = bool(element.text)
                if not element.text and stack and stack[-1].get("t") == "str":
                    formula = False
            elif name == "t" and element.text:
                inline = True
            elif name in _HEADER_FOOTER and element.text:
                content.header_footer = True
            elif name == "col" and element.get("min") and element.get("max"):
                totals.col_span += max(0, int(element.get("max")) - int(element.get("min")) + 1)
                check(totals.col_span, limits.MAX_COL_SPAN, "columns covered by width declarations")
            # Drop finished elements so memory stays flat. Cells keep no children
            # that are needed once they are counted.
            if stack:
                del stack[-1][-1]


def preflight_xlsx(path: str | Path) -> list[SheetContent]:
    """Raise IngestRefused if the workbook is over a limit or incomplete.

    Returns the content of each worksheet, in openpyxl's worksheet order."""
    path = str(path)
    _check_archive(path)
    reader = ExcelReader(path, data_only=True)
    try:
        reader.read_manifest()
        reader.read_workbook()
        parser = reader.parser
        parts = set(reader.valid_files)
        totals = _Totals()
        worksheets = []
        missing = 0
        for sheet in parser.sheets:
            rel = parser.rels.get(sheet.id) if sheet.id else None
            if rel is None or rel.target not in parts:
                missing += 1
            elif "chartsheet" not in rel.Type:
                worksheets.append(rel.target)
        if missing:
            raise IngestRefused(
                f"document refused: {missing} of {len(parser.sheets)} sheets listed in the "
                "workbook have no sheet part"
            )
        contents = []
        for target in worksheets:
            content = SheetContent()
            contents.append(content)
            _scan(reader.archive, target, totals, content)
            rels_path = get_rels_path(target)
            if rels_path in parts:
                for rel in get_dependents(reader.archive, rels_path).find(COMMENTS_NS):
                    _scan(reader.archive, rel.target, totals, content)
    finally:
        reader.archive.close()
    return contents
