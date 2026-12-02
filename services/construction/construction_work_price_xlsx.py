"""Read the selected CON-030 worksheet as exact decimal import rows."""
from decimal import Decimal, DecimalException
from io import BytesIO
from pathlib import PurePosixPath
import re
from uuid import UUID
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile
from zlib import error as CompressionError

from services.construction.construction_price_books import PriceBookValidationError
from services.construction.construction_work_price_import import WorkPriceImportRow

MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
PACKAGE_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"
HEADERS = frozenset({"organization_work_item_id", "unit_code", "base_sell_price"})
CELL_REF = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})")
DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
NUMBER_FORMATS = frozenset(range(9)) | {11, 12, 13, 37, 38, 39, 40, 41, 42, 43, 44, 48}
FORMAT_LITERALS = re.compile(r'"[^"]*"|\\.|_.|\*.|\[[^]]*\]')
NON_PRICE_FORMAT = re.compile(r"[ymdhs%]", re.IGNORECASE)
INVALID = object()


class WorkPriceWorkbookError(PriceBookValidationError):
    pass


class NoDoctype(ET.TreeBuilder):
    def doctype(self, name, public_id, system_id):
        raise WorkPriceWorkbookError("XLSX XML cannot contain a document type.")


def _xml(archive, path):
    return ET.fromstring(archive.read(path), parser=ET.XMLParser(target=NoDoctype()))


def _worksheet(archive, sheet_name):
    book = _xml(archive, "xl/workbook.xml")
    ids = [
        sheet.get(REL_ID) for sheet in book.findall(f"{MAIN}sheets/{MAIN}sheet")
        if sheet.get("name") == sheet_name
    ]
    if len(ids) != 1 or not ids[0]:
        raise WorkPriceWorkbookError("The selected XLSX worksheet is unavailable.")
    relationships = _xml(archive, "xl/_rels/workbook.xml.rels")
    matches = [rel for rel in relationships.findall(PACKAGE_REL) if rel.get("Id") == ids[0]]
    if len(matches) != 1:
        raise WorkPriceWorkbookError("XLSX worksheet reference is invalid.")
    rel = matches[0]
    target = rel.get("Target", "")
    path = PurePosixPath(target.lstrip("/") if target.startswith("/") else f"xl/{target}")
    if (
        rel.get("TargetMode", "Internal") != "Internal"
        or not rel.get("Type", "").endswith("/worksheet")
        or not target or "\\" in target or ".." in path.parts or path.parts[:1] != ("xl",)
    ):
        raise WorkPriceWorkbookError("XLSX worksheet reference is invalid.")
    sheet = _xml(archive, str(path))
    if sheet.tag != f"{MAIN}worksheet":
        raise WorkPriceWorkbookError("The selected part is not an XLSX worksheet.")
    return sheet


def _text_runs(container):
    return "".join(
        element.text or ""
        for element in container.findall(f"{MAIN}t") + container.findall(f"{MAIN}r/{MAIN}t")
    )


def _shared_strings(archive):
    if "xl/sharedStrings.xml" not in archive.namelist():
        return ()
    return tuple(_text_runs(entry) for entry in _xml(archive, "xl/sharedStrings.xml").findall(f"{MAIN}si"))


def _numeric_styles(archive):
    if "xl/styles.xml" not in archive.namelist():
        return (True,)
    styles = _xml(archive, "xl/styles.xml")
    custom = {}
    for entry in styles.findall(f"{MAIN}numFmts/{MAIN}numFmt"):
        code = entry.attrib["formatCode"]
        stripped = FORMAT_LITERALS.sub("", code)
        custom[int(entry.attrib["numFmtId"])] = (
            not NON_PRICE_FORMAT.search(stripped) and not re.search(r"\[[hms]+\]", code, re.IGNORECASE)
        )
    formats = tuple(
        int(entry.get("numFmtId", "0")) for entry in styles.findall(f"{MAIN}cellXfs/{MAIN}xf")
    )
    return tuple(identifier in NUMBER_FORMATS or custom.get(identifier, False) for identifier in formats) or (True,)


def _cell_value(cell, shared, numeric_styles):
    if cell.find(f"{MAIN}f") is not None:
        return INVALID
    kind = cell.get("t", "n")
    if kind == "inlineStr":
        inline = cell.find(f"{MAIN}is")
        return _text_runs(inline) if inline is not None else None
    value = cell.findtext(f"{MAIN}v")
    if value is None or value == "":
        return None
    if kind == "s":
        index = int(value)
        return shared[index] if 0 <= index < len(shared) else INVALID
    if kind == "str":
        return value
    if kind == "n":
        style = int(cell.get("s", "0"))
        if 0 <= style < len(numeric_styles) and numeric_styles[style]:
            return value
    return INVALID


def _row_cells(row, row_number, shared, numeric_styles):
    cells = {}
    for cell in row.findall(f"{MAIN}c"):
        reference = CELL_REF.fullmatch(cell.get("r", ""))
        if reference is None or int(reference[2]) != row_number or reference[1] in cells:
            raise WorkPriceWorkbookError("XLSX cell references are invalid.")
        cells[reference[1]] = _cell_value(cell, shared, numeric_styles)
    return cells


def _import_row(number, values):
    work, unit, raw_amount = (values[name] for name in (
        "organization_work_item_id", "unit_code", "base_sell_price",
    ))
    try:
        work_id = UUID(work.strip()) if isinstance(work, str) else None
    except ValueError:
        work_id = None
    unit_code = unit.strip() if isinstance(unit, str) else None
    if raw_amount is None or isinstance(raw_amount, str) and not raw_amount.strip():
        return WorkPriceImportRow(number, work_id, unit_code, None)
    if isinstance(raw_amount, str) and DECIMAL.fullmatch(raw_amount.strip()):
        try:
            return WorkPriceImportRow(number, work_id, unit_code, Decimal(raw_amount.strip()))
        except DecimalException:
            pass
    return WorkPriceImportRow(number, work_id, unit_code, None, ("INVALID_PRICE",))


def read_work_price_xlsx(content: bytes, *, sheet_name: str, max_bytes: int = 32 * 1024 * 1024):
    """Use the raw numeric cell value, so prices never pass through float."""
    if (
        not isinstance(content, bytes) or not content or type(max_bytes) is not int
        or max_bytes <= 0 or len(content) > max_bytes
        or not isinstance(sheet_name, str) or not sheet_name.strip()
    ):
        raise WorkPriceWorkbookError("An XLSX file and its worksheet are required within the size limit.")
    try:
        with ZipFile(BytesIO(content)) as archive:
            parts = archive.infolist()
            if (
                len({part.filename for part in parts}) != len(parts)
                or sum(part.file_size for part in parts) > max_bytes
                or "xl/vbaProject.bin" in archive.namelist()
            ):
                raise WorkPriceWorkbookError("XLSX package exceeds the supported format or size.")
            sheet = _worksheet(archive, sheet_name)
            shared, numeric_styles = _shared_strings(archive), _numeric_styles(archive)

        columns = None
        result = []
        previous_number = 0
        for row in sheet.findall(f"{MAIN}sheetData/{MAIN}row"):
            number = int(row.get("r", "0"))
            if not previous_number < number <= 1_048_576:
                raise WorkPriceWorkbookError("XLSX row references are invalid.")
            previous_number = number
            cells = _row_cells(row, number, shared, numeric_styles)
            if columns is None:
                if number != 1:
                    raise WorkPriceWorkbookError("The XLSX header must be on row 1.")
                header = {column: value for column, value in cells.items() if value is not None}
                if len(header) != len(HEADERS) or set(header.values()) != HEADERS:
                    raise WorkPriceWorkbookError("XLSX work-price headers differ.")
                columns = {value: column for column, value in header.items()}
                continue
            values = {name: cells.get(column) for name, column in columns.items()}
            if any(value is not None for value in values.values()):
                result.append(_import_row(number, values))
        if columns is None:
            raise WorkPriceWorkbookError("The XLSX header is missing.")
        return tuple(result)
    except WorkPriceWorkbookError:
        raise
    except (BadZipFile, CompressionError, ET.ParseError, KeyError, ValueError, RuntimeError, OSError):
        raise WorkPriceWorkbookError("Work-price XLSX cannot be read.") from None
