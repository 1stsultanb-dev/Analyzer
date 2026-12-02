from __future__ import annotations

import re
from pathlib import Path

import fitz

from app.schemas.statement import (
    ParsedStatement,
    StatementMetadata,
    StatementTotals,
    StatementTransaction,
)
from app.services.document_service import StatementIncompleteError

_DATE_FULL_RE = re.compile(r"^\d{2}\.\d{2}\.\d{4}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_PERIOD_RE = re.compile(r"с\s+(\d{2}\.\d{2}\.\d{4})\s+по\s+(\d{2}\.\d{2}\.\d{4})")
_BALANCE_AMOUNT_RE = re.compile(r"([\d\s\xa0]+,\d{2})\s*KZT")

_AUTOCONV_MARKER = "Автоконвертация"

# Колонки таблицы ищутся по подписям шапки, а не по номерам: номер верен,
# пока банк не добавил колонку. Подпись сравнивается без регистра и переносов
# строк («Дата\nпроведения\nоперации» → «дата проведения операции»).
_HEADER_ANCHORS: tuple[tuple[str, str], ...] = (
    ("date_op", "дата проведения"),
    ("date_proc", "дата обработки"),
    ("description", "описание"),
    ("amount_op", "сумма операции"),
    ("currency", "валюта операции"),
    ("income", "приход"),
    ("expense", "расход"),
    ("commission", "комиссия"),
    ("account", "карточк"),
)
_REQUIRED_COLUMNS = frozenset(
    {"date_op", "date_proc", "description", "amount_op", "currency", "income", "expense"}
)

# Слова одной строки ячейки: середины по высоте расходятся меньше чем на 2 pt.
_LINE_TOLERANCE = 2.0

_MINUS_SIGNS = str.maketrans({"−": "-", "–": "-", "­": "-"})


def looks_like_halyk_personal(text: str) -> bool:
    """Выписка физлица Halyk: в шапке «ФИО:» и «ИИН:».

    У выписки ТОО тот же банк, но в шапке «Клиент» и «ИИН/БИН», а таблица
    другая — дебет, кредит, контрагент, детали платежа. Её читает общий
    разбор и показывает видом для юрлица.
    """
    # Пробелы приводятся к обычным: у Arial пробел и неразрывный пробел — один
    # глиф, и из PDF он может прочитаться как U+00A0.
    text = " ".join(text.split())
    return "Народный Банк Казахстана" in text and "Выписка по счету" in text and "ФИО" in text


def detect_halyk_fiz_statement(filename: str, content: bytes) -> float:
    if Path(filename).suffix.lower() != ".pdf":
        return 0.0
    try:
        doc = fitz.open(stream=content, filetype="pdf")
        sample = doc[0].get_text("text")
        doc.close()
    except Exception:
        return 0.0
    return 1.0 if looks_like_halyk_personal(sample) else 0.0


def parse_halyk_fiz_statement(filename: str, content: bytes) -> ParsedStatement:
    doc = fitz.open(stream=content, filetype="pdf")
    try:
        page0_text = doc[0].get_text("text").replace("\xa0", " ")
        transactions, statement_totals = _extract_transactions(doc)
    finally:
        doc.close()

    _check_against_statement_totals(transactions, statement_totals)
    totals = _calculate_totals(transactions)
    metadata = _extract_metadata(filename, page0_text, transactions, totals)
    return ParsedStatement(metadata=metadata, transactions=transactions)


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------

def _extract_metadata(
    filename: str,
    page0_text: str,
    transactions: list[StatementTransaction],
    totals: StatementTotals,
) -> StatementMetadata:
    lines = [line.strip() for line in page0_text.splitlines() if line.strip()]

    account_holder = _find_after_label(lines, "ФИО:")
    account_number = _find_after_label(lines, "Номер счета KZT:")
    period_start = period_end = None
    period_match = _PERIOD_RE.search(page0_text)
    if period_match:
        period_start = _normalize_date(period_match.group(1))
        period_end = _normalize_date(period_match.group(2))

    opening_balance = _extract_kzt_balance(page0_text, "Входящий остаток:")
    closing_balance = _extract_kzt_balance(page0_text, "Исходящий остаток:")

    period_label = ""
    if period_start and period_end:
        period_label = f" за период с {period_start} по {period_end}"

    return StatementMetadata(
        source_filename=filename,
        title=f"ВЫПИСКА по счету Халык Банк{period_label}",
        parser_key="halyk_fiz_statement",
        account_holder=account_holder,
        account_number=account_number,
        currency="KZT",
        period_start=period_start,
        period_end=period_end,
        opening_balance=opening_balance,
        closing_balance=closing_balance,
        transaction_count=len(transactions),
        totals=totals,
        holder_kind="personal",
    )


def _find_after_label(lines: list[str], label: str) -> str | None:
    for i, line in enumerate(lines):
        if label in line:
            # Value may be on same line after the label, or on next line
            after = line.split(label, 1)[1].strip()
            if after:
                return after
            if i + 1 < len(lines):
                return lines[i + 1]
    return None


def _extract_kzt_balance(text: str, label: str) -> float | None:
    idx = text.find(label)
    if idx == -1:
        return None
    snippet = text[idx:idx + 80]
    m = _BALANCE_AMOUNT_RE.search(snippet)
    if not m:
        return None
    return _parse_amount(m.group(1))


# ---------------------------------------------------------------------------
# Transaction extraction
# ---------------------------------------------------------------------------

class _Layout:
    """Какая колонка где — по шапке таблицы. Переносится на следующие страницы."""

    def __init__(self, columns: dict[str, int], width: int) -> None:
        self.columns = columns
        self.width = width

    def cells(self, row: list[str]) -> dict[str, str]:
        return {key: row[index] if index < len(row) else "" for key, index in self.columns.items()}


def _extract_transactions(
    doc: fitz.Document,
) -> tuple[list[StatementTransaction], dict[str, tuple[float, float]]]:
    """Строки операций и строка «Всего» по валютам счёта.

    От `find_tables()` берётся только сетка — где какая ячейка. Текст ячейки
    собирается из слов страницы самостоятельно: `Table.extract()` в PyMuPDF
    2.0–2.1 терял на этой выписке пробелы и сдвигал знаки препинания в конец
    («30.11.2026» → «30112026\\n. .»), и выписка уходила в Excel пустой.
    Слова и сетка от этой поломки не пострадали.
    """
    transactions: list[StatementTransaction] = []
    statement_totals: dict[str, tuple[float, float]] = {}
    layout: _Layout | None = None
    tables_seen = 0

    for page in doc:
        try:
            tables = page.find_tables().tables
        except Exception:
            tables = []
        if not tables:
            continue
        words = page.get_text("words")
        for table in tables:
            tables_seen += 1
            for table_row in table.rows:
                row = [_text_in(words, cell) if cell else "" for cell in table_row.cells]
                header = _header_layout(row)
                if header is not None:
                    layout = header
                    continue
                if layout is None or len(row) != layout.width:
                    continue
                cells = layout.cells(row)
                first = _first_line(cells["date_op"])
                if _CURRENCY_RE.match(first):
                    # «Всего:» печатается один раз на выписку; если банк
                    # повторит его на каждой странице, берём первую.
                    statement_totals.setdefault(
                        first,
                        (_parse_amount(cells["income"]), _parse_amount(cells["expense"])),
                    )
                    continue
                tx = _row_to_transaction(cells)
                if tx is not None:
                    transactions.append(tx)

    if layout is None:
        found = "таблица без шапки" if tables_seen else "таблица не найдена"
        raise StatementIncompleteError(
            "Выписка Halyk узнана, но таблицу операций прочитать не удалось "
            f"({found}). Excel не собран, чтобы не отдать пустой файл."
        )
    return transactions, statement_totals


def _header_layout(row: list[str]) -> _Layout | None:
    """Шапка — строка, где нашлись все обязательные подписи, каждая один раз.

    Две колонки под одну подпись — отказ, а не выбор наугад.
    """
    normalized = [" ".join(cell.lower().split()) for cell in row]
    found: dict[str, list[int]] = {}
    for key, anchor in _HEADER_ANCHORS:
        found[key] = [index for index, text in enumerate(normalized) if anchor in text]
    if any(not found[key] for key in _REQUIRED_COLUMNS):
        return None
    doubled = [key for key, indexes in found.items() if len(indexes) > 1]
    if doubled:
        raise StatementIncompleteError(
            "В шапке выписки Halyk несколько колонок с одной подписью "
            f"({', '.join(doubled)}) — непонятно, какую читать."
        )
    return _Layout({key: indexes[0] for key, indexes in found.items() if indexes}, len(row))


def _text_in(words: list, bbox: tuple[float, float, float, float]) -> str:
    """Текст ячейки из слов, чья середина внутри её рамки: строки через «\\n»."""
    x0, y0, x1, y1 = bbox
    inside = [
        word for word in words
        if x0 <= (word[0] + word[2]) / 2 <= x1 and y0 <= (word[1] + word[3]) / 2 <= y1
    ]
    inside.sort(key=lambda word: ((word[1] + word[3]) / 2, word[0]))
    lines: list[tuple[float, list]] = []
    for word in inside:
        middle = (word[1] + word[3]) / 2
        if lines and abs(middle - lines[-1][0]) <= _LINE_TOLERANCE:
            lines[-1][1].append(word)
        else:
            lines.append((middle, [word]))
    return "\n".join(
        " ".join(str(word[4]) for word in sorted(line, key=lambda word: word[0]))
        for _, line in lines
    )


def _first_line(text: str) -> str:
    return text.split("\n", 1)[0].strip()


def _row_to_transaction(cells: dict[str, str]) -> StatementTransaction | None:
    date_str = _first_line(cells["date_op"])
    if not _DATE_FULL_RE.match(date_str):
        return None

    description = cells["description"].replace("\n", " ").strip()

    income_raw = _parse_amount(cells["income"])
    expense_raw = _parse_amount(cells["expense"])
    income_val = income_raw if income_raw > 0 else None
    expense_val = abs(expense_raw) if expense_raw < 0 else None
    amount = (income_val or 0.0) - (expense_val or 0.0)
    currency_op = cells["currency"].strip() or None
    date_short = _normalize_date(date_str)
    processing_date = _normalize_date(_first_line(cells["date_proc"]))

    if _AUTOCONV_MARKER in description:
        # Store the operation-currency amount in note for later KZT merging
        op_amount = _parse_amount(cells["amount_op"])
        return StatementTransaction(
            date=date_short,
            amount=amount,
            income=income_val,
            expense=expense_val,
            operation="autoconv",
            detail=description,
            details_operation=description,
            direction="outflow" if expense_val else "inflow",
            currency_op=currency_op,
            processing_date=processing_date,
            note=f"fx:{op_amount}",
        )

    direction = "inflow" if income_val else "outflow"
    operation = _derive_operation(description)

    return StatementTransaction(
        date=date_short,
        amount=amount,
        income=income_val,
        expense=expense_val,
        operation=operation,
        detail=description,
        details_operation=f"{description} / {operation}" if operation else description,
        direction=direction,
        currency_op=currency_op,
        processing_date=processing_date,
        comment=f"Дата тр: {date_short}",
    )


def _check_against_statement_totals(
    transactions: list[StatementTransaction],
    statement_totals: dict[str, tuple[float, float]],
) -> None:
    """Сверка с банковской строкой «Всего»: приход и расход по всем валютам счёта.

    Строки, которые не прочитались или прочитались не так, иначе ушли бы в
    Excel молча — цифры выглядят как цифры. Без строки «Всего» сверять не с чем.
    """
    if not statement_totals:
        return
    expected_income = round(sum(income for income, _ in statement_totals.values()), 2)
    expected_expense = round(sum(abs(expense) for _, expense in statement_totals.values()), 2)
    read_income = round(sum(tx.income or 0.0 for tx in transactions), 2)
    read_expense = round(sum(tx.expense or 0.0 for tx in transactions), 2)
    if abs(expected_income - read_income) < 0.005 and abs(expected_expense - read_expense) < 0.005:
        return
    raise StatementIncompleteError(
        "Выписка Halyk прочитана не полностью: в строках операций "
        f"приход {_money(read_income)} и расход {_money(read_expense)} "
        f"({len(transactions)} опер.), а в строке «Всего» у банка — "
        f"{_money(expected_income)} и {_money(expected_expense)}. "
        "Excel не собран, чтобы не отдать неполные цифры."
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _money(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ").replace(".", ",")


def _parse_amount(s: str) -> float:
    if not s:
        return 0.0
    # Минус бывает и не дефисом: знак U+2212, тире, а у Arial дефис и мягкий
    # перенос U+00AD — один глиф, и из PDF он может прочитаться как перенос.
    s = s.translate(_MINUS_SIGNS)
    cleaned = re.sub(r"[\s\xa0 ]", "", s).replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _normalize_date(date_str: str) -> str:
    """Convert DD.MM.YYYY to DD.MM.YY for consistency with other parsers."""
    parts = date_str.split(".")
    if len(parts) == 3 and len(parts[2]) == 4:
        return f"{parts[0]}.{parts[1]}.{parts[2][2:]}"
    return date_str


def _derive_operation(description: str) -> str:
    d = description.lower()
    if "поступление" in d:
        return "Поступление"
    if "оплаты у коммерсанта" in d or "оплата" in d:
        return "Покупка"
    if "перевод" in d:
        return "Перевод"
    if "автоконвертация" in d:
        return "Конвертация"
    return "Разное"


def _calculate_totals(transactions: list[StatementTransaction]) -> StatementTotals:
    income_total = sum(t.income or 0.0 for t in transactions)
    expense_total = sum(t.expense or 0.0 for t in transactions)
    transfer_total = sum(
        (t.expense or 0.0) for t in transactions if t.operation == "Перевод"
    )
    topup_total = sum(
        (t.income or 0.0) for t in transactions if t.operation == "Поступление"
    )
    purchase_total = sum(
        (t.expense or 0.0) for t in transactions if t.operation == "Покупка"
    )
    return StatementTotals(
        income_total=round(income_total, 2),
        expense_total=round(expense_total, 2),
        purchase_total=round(purchase_total, 2),
        transfer_total=round(transfer_total, 2),
        topup_total=round(topup_total, 2),
    )
