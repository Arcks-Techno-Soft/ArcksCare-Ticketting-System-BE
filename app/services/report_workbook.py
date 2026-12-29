"""Excel workbook writing shared by the ticket and installation reports (CR-001).

Holds everything the two reports have in common: the date window, the typed
columns, the code labels and the sheet writer. What goes in each column lives
in services/report_exports.py.

openpyxl provides the styles and the workbook packaging; the sheet rows are
written here, straight into a ZIP held in memory. openpyxl's own save() puts
every sheet in a temporary file, and report data must never touch the server's
disk (NFR-06). It also needs over 40 seconds for 20,000 tickets, against a
limit of 15 (NFR-01). Rows are written as they are read, which keeps a large
report small in memory (NFR-02).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from io import BytesIO
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Sequence, Set, Tuple
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.packaging.relationship import RelationshipList
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter
from openpyxl.writer.excel import ExcelWriter
from openpyxl.xml.constants import SHEET_MAIN_NS

from ..models.installation import InstallationStatus
from ..models.ticket import PaymentStatus, ServiceType, Severity, TicketStatus, WarrantyStatus
from ..models.user import UserRole
from .reports import IST, _aware

logger = logging.getLogger("skposcare.reports")

MAX_RANGE_DAYS = 366

# --------------------------------------------------------------------------- #
# Date window
# --------------------------------------------------------------------------- #


class ReportWindowError(ValueError):
    """The chosen dates can't be used. The message is shown to the user as is."""


@dataclass(frozen=True)
class ReportWindow:
    """An inclusive range of IST calendar days."""

    date_from: date
    date_to: date

    @property
    def start_utc(self) -> datetime:
        """First instant of the From day."""
        return datetime.combine(self.date_from, time.min, tzinfo=IST).astimezone(timezone.utc)

    @property
    def end_utc(self) -> datetime:
        """First instant after the To day, for an exclusive upper bound."""
        next_day = self.date_to + timedelta(days=1)
        return datetime.combine(next_day, time.min, tzinfo=IST).astimezone(timezone.utc)

    def validate(self, today: date) -> None:
        """Raise ReportWindowError when the window breaks a rule. The messages
        match the web dialog word for word."""
        if self.date_to < self.date_from:
            raise ReportWindowError("To date can’t be before From date")
        if self.date_to > today:
            raise ReportWindowError("To date can’t be in the future")
        if (self.date_to - self.date_from).days + 1 > MAX_RANGE_DAYS:
            raise ReportWindowError("Choose a range of 366 days or less")


def today_ist() -> date:
    """Today by the IST calendar, whatever the server's own timezone."""
    return datetime.now(IST).date()


def elapsed_seconds(start: Optional[datetime], end: Optional[datetime]) -> Optional[float]:
    """Seconds between two stored timestamps, or None when either is missing."""
    if start is None or end is None:
        return None
    return (_aware(end) - _aware(start)).total_seconds()


# --------------------------------------------------------------------------- #
# Labels
# --------------------------------------------------------------------------- #

LABELS: Dict[str, Dict[str, str]] = {
    "ticket status": {
        TicketStatus.OPEN.value: "Open",
        TicketStatus.ACKNOWLEDGED.value: "Acknowledged",
        TicketStatus.ASSIGNED.value: "Assigned",
        TicketStatus.ACCEPTED.value: "Accepted",
        TicketStatus.RESOLVING.value: "Resolving",
        TicketStatus.RESOLVED.value: "Resolved",
        TicketStatus.CLOSED.value: "Closed",
    },
    "installation status": {
        InstallationStatus.NEW.value: "New",
        InstallationStatus.ASSIGNED.value: "Assigned",
        InstallationStatus.COMPLETED.value: "Completed",
        InstallationStatus.CLOSED.value: "Closed",
    },
    "service type": {
        ServiceType.SITE_VISIT.value: "Site visit",
        ServiceType.REMOTE_SUPPORT.value: "Remote support",
        ServiceType.THIRD_PARTY_SUPPORT.value: "Third-party support",
    },
    "severity": {
        Severity.LOW.value: "Low",
        Severity.MEDIUM.value: "Medium",
        Severity.HIGH.value: "High",
        Severity.CRITICAL.value: "Critical",
    },
    "warranty status": {
        WarrantyStatus.UNKNOWN.value: "Unknown",
        WarrantyStatus.UNDER_WARRANTY.value: "Under warranty",
        WarrantyStatus.OUT_OF_WARRANTY.value: "Out of warranty",
        WarrantyStatus.AMC.value: "AMC",
    },
    "payment status": {
        PaymentStatus.PENDING.value: "Pending",
        PaymentStatus.COLLECTED.value: "Collected (legacy)",
        PaymentStatus.AWAITING_VERIFICATION.value: "Awaiting verification",
        PaymentStatus.VERIFIED.value: "Verified",
    },
    "role": {
        UserRole.SUPER_ADMIN.value: "Super Admin",
        UserRole.OWNER.value: "Super Admin",
        UserRole.ADMIN.value: "Admin",
        UserRole.MANAGER.value: "Manager",
    },
}


def yes_no(value: Any) -> str:
    """The Y/N column type: the text "Yes" or "No"."""
    return "Yes" if value else "No"


# --------------------------------------------------------------------------- #
# Columns
# --------------------------------------------------------------------------- #


class Kind(Enum):
    """How a column's values are stored and shown: Excel number format, then
    what sort of value it is."""

    TEXT = ("General", "text", False)
    LONG_TEXT = ("General", "text", True)
    DATETIME = ("dd-mmm-yyyy hh:mm", "date", False)
    DATE = ("dd-mmm-yyyy", "date", False)
    RUPEES = ('"₹"#,##0', "number", False)
    NUMBER = ("0", "number", False)
    DECIMAL_1 = ("0.0", "number", False)
    DECIMAL_6 = ("0.000000", "number", False)

    def __init__(self, number_format: str, sort: str, wrapped: bool) -> None:
        self.number_format = number_format
        self.is_text = sort == "text"
        self.is_date = sort == "date"
        self.is_wrapped = wrapped


MIN_WIDTH, MAX_WIDTH = 10, 60
_DEFAULT_WIDTH = {Kind.TEXT: 18, Kind.LONG_TEXT: MAX_WIDTH, Kind.DATETIME: 19, Kind.DATE: 13}
_FILTER_BUTTON_WIDTH = 4  # room for the filter arrow beside the header text


@dataclass(frozen=True)
class Column:
    """One report column: its header, type and (optional) width in characters."""

    header: str
    kind: Kind = Kind.TEXT
    width: int = 0

    @property
    def fitted_width(self) -> int:
        """Wide enough for the header and a typical value, within 10 to 60."""
        wanted = max(self.width or _DEFAULT_WIDTH.get(self.kind, MIN_WIDTH),
                     len(self.header) + _FILTER_BUTTON_WIDTH)
        return min(MAX_WIDTH, max(MIN_WIDTH, wanted))


@dataclass(frozen=True)
class Typed:
    """One value whose type differs from the rest of its column, as on the
    Report info sheet."""

    kind: Kind
    value: Any


# --------------------------------------------------------------------------- #
# Workbook
# --------------------------------------------------------------------------- #

# Characters XML can't hold. One of them would make Excel refuse the file.
_UNSAFE_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_MAX_CELL_CHARS = 32_767  # Excel's own limit
# Starts with a visible character and holds nothing XML treats specially.
_PLAIN_TEXT = re.compile(
    "[^\\s&<>\x00-\x1f\ud800-\udfff\ufffe\uffff]"
    f"[^&<>\x00-\x08\x0b-\x1f\ud800-\udfff\ufffe\uffff]{{0,{_MAX_CELL_CHARS - 1}}}"
).fullmatch
_EXCEL_EPOCH = datetime(1899, 12, 30, tzinfo=IST)  # day 0 of Excel's calendar
_EXCEL_EPOCH_UTC = _EXCEL_EPOCH.astimezone(timezone.utc).replace(tzinfo=None)
_ROWS_PER_WRITE = 200


def _text_xml(value: Any) -> Optional[str]:
    """Text exactly as typed, ready for a string cell, or None if blank.

    A string cell is never calculated, so a customer's "=1+1" shows as typed
    and runs nothing, with no apostrophe added (FR-RPT-12)."""
    text = _UNSAFE_CHARS.sub("", str(value).replace("\r\n", "\n"))[:_MAX_CELL_CHARS]
    if not text or text.isspace():
        return None
    return escape(text, {"\r": "&#13;"})


def _excel_day_number(value: Any) -> float:
    """A stored timestamp or date as Excel's day count, on the IST clock."""
    if isinstance(value, datetime):
        epoch = _EXCEL_EPOCH if value.tzinfo is not None else _EXCEL_EPOCH_UTC
        return int((value - epoch).total_seconds()) / 86_400
    return (value - _EXCEL_EPOCH.date()).days


class _CellFormat(NamedTuple):
    """The parts of a column's cells that repeat on every row, built once
    because a large report has over two million cells."""

    before: str  # up to the row number
    after: str  # from the row number to the value
    end: str
    is_text: bool
    is_date: bool

    @classmethod
    def create(cls, letter: str, style: int, kind: Kind) -> "_CellFormat":
        before = f'<c r="{letter}'
        if kind.is_text:
            after = f'" s="{style}" t="inlineStr"><is><t xml:space="preserve">'
            return cls(before, after, "</t></is></c>", True, False)
        return cls(before, f'" s="{style}"><v>', "</v></c>", False, kind.is_date)


class _InMemoryExcelWriter(ExcelWriter):
    """openpyxl's writer, for a workbook whose sheets are already in the ZIP."""

    def write_worksheet(self, ws) -> None:
        ws._rels = RelationshipList()
        self.manifest.append(ws)


class ReportWorkbook:
    """Builds one .xlsx in memory, one sheet at a time."""

    def __init__(self) -> None:
        self._buffer = BytesIO()
        # Level 1 is much faster than the default and the file stays small.
        self._zip = ZipFile(self._buffer, "w", ZIP_DEFLATED, compresslevel=1)
        self._book = Workbook(write_only=True)
        self._unknown: Set[Tuple[str, str]] = set()
        # (sheet title, data rows), in sheet order.
        self.row_counts: List[Tuple[str, int]] = []

        style_source = self._book.create_sheet("styles")
        self._styles = {
            kind: self._style_id(style_source, kind.number_format, wrapped=kind.is_wrapped)
            for kind in Kind
        }
        self._header_style = self._style_id(style_source, "General", wrapped=True, bold=True)
        self._book.remove(style_source)

    @staticmethod
    def _style_id(ws, number_format: str, wrapped: bool, bold: bool = False) -> int:
        """Register a cell style with the workbook and return its number."""
        cell = WriteOnlyCell(ws)
        cell.number_format = number_format
        cell.alignment = Alignment(vertical="top", wrap_text=wrapped or None)
        if bold:
            cell.font = Font(bold=True)
        return cell.style_id

    def label(self, field: str, value: Optional[str]) -> Optional[str]:
        """The readable label for a stored code. An unknown code is kept as it
        is stored, and logged once per report."""
        if not value:
            return None
        found = LABELS[field].get(value)
        if found is None:
            if (field, value) not in self._unknown:
                self._unknown.add((field, value))
                logger.warning("Report: unknown %s %r written as stored", field, value)
            return value
        return found

    def add_sheet(
        self, title: str, columns: Sequence[Column], rows: Iterable[Sequence[Any]]
    ) -> int:
        """Write a whole sheet and return its number of data rows.

        Every sheet gets the same finish: bold header frozen at row 1, a filter
        on every column, sensible widths and wrapped long text."""
        ws = self._book.create_sheet(title)
        ws._id = len(self._book.worksheets)  # fixes the sheet's path in the ZIP
        letters = [get_column_letter(i) for i in range(1, len(columns) + 1)]
        count = 0
        with self._zip.open(ws.path[1:], "w", force_zip64=True) as out:
            out.write(self._sheet_start(letters, columns).encode("utf-8"))
            formats = [
                _CellFormat.create(letter, self._styles[c.kind], c.kind)
                for letter, c in zip(letters, columns)
            ]
            pending: List[str] = []
            for count, row in enumerate(rows, 1):
                pending.append(self._row_xml(formats, count + 1, row))
                if len(pending) == _ROWS_PER_WRITE:
                    out.write("".join(pending).encode("utf-8"))
                    pending.clear()
            table = f"A1:{letters[-1]}{count + 1}"
            pending.append(f'</sheetData><autoFilter ref="{table}"/></worksheet>')
            out.write("".join(pending).encode("utf-8"))
        ws.auto_filter.ref = table  # openpyxl also lists the filter in the workbook
        self.row_counts.append((title, count))
        return count

    def finish(self) -> BytesIO:
        """Complete the workbook and return it, ready to read from the start."""
        _InMemoryExcelWriter(self._book, self._zip).save()
        self._buffer.seek(0)
        return self._buffer

    def _sheet_start(self, letters: Sequence[str], columns: Sequence[Column]) -> str:
        """Everything before the data rows, header row included."""
        first = " tabSelected=\"1\"" if len(self._book.worksheets) == 1 else ""
        widths = "".join(
            f'<col min="{i}" max="{i}" width="{c.fitted_width}" customWidth="1"/>'
            for i, c in enumerate(columns, 1)
        )
        header = self._row_xml(
            [_CellFormat.create(letter, self._header_style, Kind.TEXT) for letter in letters],
            1, [c.header for c in columns],
        )
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<worksheet xmlns="{SHEET_MAIN_NS}">'
            f'<sheetViews><sheetView{first} workbookViewId="0">'
            '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
            '<selection pane="bottomLeft" activeCell="A2" sqref="A2"/></sheetView></sheetViews>'
            f'<sheetFormatPr defaultRowHeight="15"/><cols>{widths}</cols>'
            f'<sheetData>{header}'
        )

    def _row_xml(
        self, formats: Sequence[_CellFormat], row_no: int, row: Sequence[Any]
    ) -> str:
        """One data row. Empty values leave no cell behind."""
        parts: List[str] = [f'<row r="{row_no}">']
        for i, (cell, value) in enumerate(zip(formats, row, strict=True), 1):
            if value is None:
                continue
            if type(value) is Typed:
                kind, value = value.kind, value.value
                cell = _CellFormat.create(get_column_letter(i), self._styles[kind], kind)
            before, after, end, is_text, is_date = cell
            if is_text:
                # Most text is plain and needs no cleaning at all.
                if type(value) is not str or not _PLAIN_TEXT(value):
                    value = _text_xml(value)
                    if value is None:
                        continue
            elif is_date:
                value = _excel_day_number(value)
            parts.append(f"{before}{row_no}{after}{value}{end}")
        parts.append("</row>")
        return "".join(parts)
