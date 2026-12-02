"""Minimal local XLSX packages for the CON-030 reader."""
from decimal import Decimal
from io import BytesIO
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from services.construction.construction_work_price_import import preview_work_price_import
from services.construction.construction_work_price_xlsx import WorkPriceWorkbookError, read_work_price_xlsx
from test_construction_03_work_price_import import sources

MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_REL = "http://schemas.openxmlformats.org/package/2006/relationships"


def workbook(rows, *, header=None, styles=None):
    if header is None:
        header = (
            '<c r="A1" t="s"><v>0</v></c>'
            '<c r="B1" t="s"><v>1</v></c>'
            '<c r="C1" t="s"><v>2</v></c>'
        )
    stream = BytesIO()
    with ZipFile(stream, "w", ZIP_DEFLATED) as archive:
        archive.writestr("xl/workbook.xml", (
            f'<workbook xmlns="{MAIN}" xmlns:r="{REL}">'
            '<sheets><sheet name="Prices" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ))
        archive.writestr("xl/_rels/workbook.xml.rels", (
            f'<Relationships xmlns="{PACKAGE_REL}"><Relationship Id="rId1" '
            f'Type="{REL}/worksheet" Target="worksheets/prices.xml"/></Relationships>'
        ))
        archive.writestr("xl/sharedStrings.xml", (
            f'<sst xmlns="{MAIN}"><si><t>organization_work_item_id</t></si>'
            '<si><t>unit_code</t></si><si><r><t>base_sell_</t></r><r><t>price</t></r></si>'
            '<si><t>M2</t></si></sst>'
        ))
        archive.writestr("xl/worksheets/prices.xml", (
            f'<worksheet xmlns="{MAIN}"><sheetData><row r="1">{header}</row>{rows}</sheetData></worksheet>'
        ))
        if styles is not None:
            archive.writestr("xl/styles.xml", f'<styleSheet xmlns="{MAIN}">{styles}</styleSheet>')
    return stream.getvalue()


def row(number, item_id, price_xml):
    return (
        f'<row r="{number}"><c r="A{number}" t="inlineStr"><is><t>{item_id}</t></is></c>'
        f'<c r="B{number}" t="s"><v>3</v></c>{price_xml}</row>'
    )


def test_reads_exact_native_amount_and_preserves_excel_row_numbers(sources):
    first, second, _ = sources["work_items"]
    raw = "12.3456789012345678901234567"
    content = workbook(
        row(3, first.id, f'<c r="C3"><v>{raw}</v></c>')
        + row(8, second.id, '<c r="C8"><v>0</v></c>')
    )
    normalized = read_work_price_xlsx(content, sheet_name="Prices")
    preview = preview_work_price_import(rows=normalized, **sources)
    assert [(entry.row.number, entry.row.amount, entry.action) for entry in preview.rows] == [
        (3, Decimal(raw), "CREATE"), (8, Decimal("0"), "UPDATE"),
    ]


def test_formula_date_and_blank_are_reported_as_row_issues(sources):
    first, second, third = sources["work_items"]
    content = workbook(
        row(2, first.id, '<c r="C2"><f>1+2</f><v>3</v></c>')
        + row(5, second.id, '<c r="C5" s="1"><v>46000</v></c>')
        + row(9, third.id, ""),
        styles='<cellXfs><xf numFmtId="0"/><xf numFmtId="14"/></cellXfs>',
    )
    normalized = read_work_price_xlsx(content, sheet_name="Prices")
    preview = preview_work_price_import(rows=normalized, **sources)
    assert [(entry.row.number, entry.issues) for entry in preview.rows] == [
        (2, ("INVALID_PRICE",)), (5, ("INVALID_PRICE",)), (9, ("PRICE_REQUIRED",)),
    ]


def test_reordered_headers_and_excel_numeric_price_style():
    content = workbook(
        '<row r="2"><c r="A2" s="1"><v>123.45</v></c>'
        f'<c r="B2" t="inlineStr"><is><t>{uuid4()}</t></is></c>'
        '<c r="C2" t="s"><v>3</v></c></row>',
        header='<c r="A1" t="s"><v>2</v></c><c r="B1" t="s"><v>0</v></c><c r="C1" t="s"><v>1</v></c>',
        styles='<cellXfs><xf numFmtId="0"/><xf numFmtId="4"/></cellXfs>',
    )
    result = read_work_price_xlsx(content, sheet_name="Prices")
    assert len(result) == 1 and result[0].unit_code == "M2" and result[0].amount == Decimal("123.45")


@pytest.mark.parametrize("failure", ["file", "sheet", "header", "size"])
def test_rejects_unusable_workbooks(failure):
    content = workbook("", header="" if failure == "header" else None)
    if failure == "file":
        content = b"not an XLSX file"
    with pytest.raises(WorkPriceWorkbookError):
        read_work_price_xlsx(
            content, sheet_name="Missing" if failure == "sheet" else "Prices",
            max_bytes=len(content) - 1 if failure == "size" else 1024 * 1024,
        )
