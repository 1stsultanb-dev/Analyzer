"""Выписка физлица Halyk: таблица читается целиком или не читается вовсе.

Данные вымышленные; раскладка повторяет карточную выписку Halyk (PDFsharp):
таблица с линейками, описание в несколько строк, суммы с пробелом между
тысячами, строка «Всего» по каждой валюте счёта.

На проде 23.11–03.12.2026 стоял PyMuPDF 2.1, у которого `Table.extract()`
терял пробелы и сдвигал точки и запятые в конец ячейки. Каждая строка
отбрасывалась как «без даты», и финансисты получали пустой Excel без ошибки.
"""

import re
from pathlib import Path

import fitz
import pymupdf.table
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.schemas.statement import ParsedStatement, StatementMetadata
from app.services.document_service import (
    StatementIncompleteError,
    _refuse_empty_with_moved_balance,
    parse_statement_with_diagnostics,
)
from app.services.halyk_fiz_statement_service import parse_halyk_fiz_statement
from app.services.variant_service import build_variants

_FONT = Path(r"C:\Windows\Fonts\arial.ttf")

pytestmark = pytest.mark.skipif(not _FONT.exists(), reason="нужен шрифт с кириллицей")

# Колонки: дата проведения, дата обработки, описание, сумма, валюта, приход,
# расход, комиссия, №карточки/счета — те же доли страницы, что у банка.
_XS = [19, 68, 112, 215, 265, 310, 380, 440, 490, 577]

_HEADER = [
    ["Дата", "проведения", "операции"],
    ["Дата", "обработки", "операции"],
    ["Описание операции"],
    ["Сумма", "операции"],
    ["Валюта", "операции"],
    ["Приход в", "валюте счета"],
    ["Расход в", "валюте счета"],
    ["Комиссия"],
    ["№карточки/счета"],
]

_ROWS = [
    [["30.11.2026"], ["01.12.2026"], ["Операция оплаты у", "коммерсанта", "SHOP.ONE"],
     ["-17 949,00"], ["KZT"], ["0,00"], ["-17 949,00"], ["0,00"], ["400000******0001"]],
    [["01.12.2026"], ["01.12.2026"], ["Конвертация клиентом в", "Homebank"],
     ["10,00"], ["USD"], ["5 000,00"], ["0,00"], ["0,00"], ["KZ000000000000000001", "(KZT)"]],
    [["01.12.2026"], ["01.12.2026"], ["Конвертация клиентом в", "Homebank"],
     ["-10,00"], ["USD"], ["0,00"], ["-10,00"], ["0,00"], ["KZ000000000000000002", "(USD)"]],
    [["01.12.2026"], ["01.12.2026"], ["Поступление перевода"],
     ["246 000,00"], ["KZT"], ["246 000,00"], ["0,00"], ["0,00"], ["KZ000000000000000001", "(KZT)"]],
]


def _halyk_pdf(*, kzt_total_income: str = "251 000,00", ruled: bool = True) -> bytes:
    document = fitz.open()
    page = document.new_page(width=595.28, height=841.89)
    # TextWriter, а не insert_text: тот кладёт пробел как U+00A0, а минус —
    # как мягкий перенос U+00AD, и выписка перестаёт походить на банковскую.
    font = fitz.Font(fontfile=str(_FONT))
    writer = fitz.TextWriter(page.rect)

    def text(x: float, y: float, value: str, size: float = 7) -> None:
        writer.append((x, y), value, font=font, fontsize=size)

    text(340, 52, 'АО "Народный Банк Казахстана"')
    text(264, 126, "Выписка по счету")
    text(23, 167, "ФИО: ТЕСТОВ ТЕСТ ТЕСТОВИЧ")
    text(23, 177, "ИИН: 000000000000")
    text(340, 177, "Период выписки: с 01.12.2026 по 01.12.2026")
    text(23, 204, "Номер счета KZT: KZ000000000000000001")
    text(340, 204, "Входящий остаток: 100 000,00 KZT; 10,00 USD; 0,00 EUR;")
    text(340, 213, "Исходящий остаток: 333 051,00 KZT; 0,00 USD; 0,00 EUR;")

    def cell_lines(column: int, top: float, lines: list[str]) -> None:
        for index, line in enumerate(lines):
            text(_XS[column] + 3, top + 9 + index * 9, line)

    row_tops = [339.0]
    heights = [33.0, 12.0, 12.0, 12.0] + [31.0, 31.0, 22.0, 22.0]
    for height in heights:
        row_tops.append(row_tops[-1] + height)

    for column, lines in enumerate(_HEADER):
        cell_lines(column, row_tops[0], lines)
    cell_lines(0, row_tops[1], ["Всего:"])
    totals = [
        ["KZT", kzt_total_income, "-17 949,00", "0,00"],
        ["USD", "0,00", "-10,00", "0,00"],
    ]
    for offset, (currency, income, expense, fee) in enumerate(totals, start=2):
        cell_lines(0, row_tops[offset], [currency])
        cell_lines(5, row_tops[offset], [income])
        cell_lines(6, row_tops[offset], [expense])
        cell_lines(7, row_tops[offset], [fee])
    for offset, row in enumerate(_ROWS, start=4):
        for column, lines in enumerate(row):
            cell_lines(column, row_tops[offset], lines)

    if ruled:
        for x in _XS:
            page.draw_line((x, row_tops[0]), (x, row_tops[-1]))
        for y in row_tops:
            page.draw_line((_XS[0], y), (_XS[-1], y))

    text(23, 704, "Место печати Банка")
    writer.write_text(page)
    return document.tobytes()


def test_reads_every_row_with_thousands_and_multiline_descriptions() -> None:
    statement = parse_halyk_fiz_statement("halyk.pdf", _halyk_pdf())

    rows = [(tx.date, tx.income, tx.expense, tx.currency_op, tx.detail) for tx in statement.transactions]
    assert rows == [
        ("30.11.26", None, 17949.0, "KZT", "Операция оплаты у коммерсанта SHOP.ONE"),
        ("01.12.26", 5000.0, None, "USD", "Конвертация клиентом в Homebank"),
        ("01.12.26", None, 10.0, "USD", "Конвертация клиентом в Homebank"),
        ("01.12.26", 246000.0, None, "KZT", "Поступление перевода"),
    ]
    assert statement.metadata.totals.income_total == 251000.0
    assert statement.metadata.opening_balance == 100000.0
    assert statement.metadata.closing_balance == 333051.0
    assert len(build_variants(statement)[0].rows) == 4


def test_does_not_depend_on_table_extract_text(monkeypatch) -> None:
    """Текст ячеек — из слов страницы: поломка `extract()` в PyMuPDF 2.1 не задевает разбор."""
    original = pymupdf.table.Table.extract

    def mangled_like_pymupdf_2_1(self):  # «30.11.2026» → «30112026\n. .»
        return [
            [re.sub(r"[ .,-]", "", cell) + "\n. ," if cell else cell for cell in row]
            for row in original(self)
        ]

    monkeypatch.setattr(pymupdf.table.Table, "extract", mangled_like_pymupdf_2_1)
    statement = parse_halyk_fiz_statement("halyk.pdf", _halyk_pdf())

    assert len(statement.transactions) == 4
    assert statement.transactions[0].expense == 17949.0


def test_rows_not_matching_bank_total_refuse_instead_of_partial_excel() -> None:
    content = _halyk_pdf(kzt_total_income="999 000,00")

    with pytest.raises(StatementIncompleteError, match="прочитана не полностью"):
        parse_halyk_fiz_statement("halyk.pdf", content)
    # Общий разбор не подхватывает: он собрал бы часть строк молча.
    with pytest.raises(StatementIncompleteError):
        parse_statement_with_diagnostics("halyk.pdf", content)


def test_statement_without_readable_table_refuses() -> None:
    with pytest.raises(StatementIncompleteError, match="таблица не найдена"):
        parse_statement_with_diagnostics("halyk.pdf", _halyk_pdf(ruled=False))


def test_preview_answers_422_with_reason_not_empty_table() -> None:
    client = TestClient(app)

    response = client.post(
        "/api/v1/transforms/preview",
        files={"file": ("halyk.pdf", _halyk_pdf(kzt_total_income="999 000,00"), "application/pdf")},
    )

    assert response.status_code == 422
    assert "прочитана не полностью" in response.json()["detail"]


def test_no_rows_but_moved_balance_is_an_error_for_any_parser() -> None:
    def statement(opening: float | None, closing: float | None) -> ParsedStatement:
        return ParsedStatement(
            metadata=StatementMetadata(
                source_filename="x.pdf",
                title="x",
                parser_key="kaspi_gold_statement",
                opening_balance=opening,
                closing_balance=closing,
            ),
            transactions=[],
        )

    with pytest.raises(StatementIncompleteError, match="ни одной операции"):
        _refuse_empty_with_moved_balance(statement(144683.0, 406030.68), "Kaspi Gold")
    _refuse_empty_with_moved_balance(statement(500.0, 500.0), "Kaspi Gold")
    _refuse_empty_with_moved_balance(statement(None, 500.0), "Kaspi Gold")
