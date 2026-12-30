"""Bound an .xlsx before openpyxl loads it, and confirm no sheet is missing.

openpyxl expands ranges into cell objects while loading and silently skips a
sheet whose part is absent, so both have to be checked beforehand. The workbook
is resolved with openpyxl's own reader steps, so the parts inspected are the
parts it will load; the sheet XML is streamed, not built into a tree.
"""
from __future__ import annotations

import zipfile
from pathlib import Path
from xml.etree.ElementTree import iterparse

from openpyxl.packaging.relationship import get_dependents, get_rels_path
from openpyxl.reader.excel import ExcelReader
from openpyxl.utils.cell import range_boundaries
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


def _scan(archive: zipfile.ZipFile, part: str, totals: _Totals) -> None:
    """Stream one XML part, counting what openpyxl would materialise."""
    stack: list = []
    with archive.open(part) as src:
        for event, element in iterparse(src, events=("start", "end")):
            if event == "start":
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
            elif name == "row":
                totals.rows += 1
                check(totals.rows, limits.MAX_XLSX_ROWS, "number of rows")
            elif name == "mergeCell":
                totals.merges += 1
                check(totals.merges, limits.MAX_MERGES, "number of merged ranges")
                totals.add_range(element.get("ref"))
            elif name in ("hyperlink", "comment"):
                totals.add_range(element.get("ref"))
            elif name == "col" and element.get("min") and element.get("max"):
                totals.col_span += max(0, int(element.get("max")) - int(element.get("min")) + 1)
                check(totals.col_span, limits.MAX_COL_SPAN, "columns covered by width declarations")
            # Drop finished elements so memory stays flat. Cells keep no children
            # that are needed once they are counted.
            if stack:
                del stack[-1][-1]


def preflight_xlsx(path: str | Path) -> None:
    """Raise IngestRefused if the workbook is over a limit or incomplete."""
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
        for target in worksheets:
            _scan(reader.archive, target, totals)
            rels_path = get_rels_path(target)
            if rels_path in parts:
                for rel in get_dependents(reader.archive, rels_path).find(COMMENTS_NS):
                    _scan(reader.archive, rel.target, totals)
    finally:
        reader.archive.close()
