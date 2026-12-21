"""Running the model's SQL without trusting it.

Four independent limits: the connection is read-only, only SELECTs on a few views
pass the authorizer, the number of rows is capped, and slow queries are stopped.
"""

import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from ..database import connect_read_only

VIEWS = {"v_invoices", "v_line_items", "v_contracts", "v_contract_prices"}
INNER_VIEWS = VIEWS | {"v_files"}  # used inside the views above
FUNCTIONS = {"sum", "avg", "count", "min", "max", "total", "round", "abs", "coalesce", "ifnull", "nullif", "lower",
             "upper", "like", "substr", "substring", "strftime", "date", "julianday", "length", "row_number",
             "instr", "printf", "format", "group_concat", "iif", "lag", "rank"}
MAX_ROWS = 40
MAX_SECONDS = 5.0


class UnsafeSql(ValueError):
    """The query tried something that is not allowed."""


@dataclass(frozen=True)
class QueryResult:
    columns: list[str]
    rows: list[tuple]
    truncated: bool
    sources: list[tuple[str, int]]  # every (file, page) the answer was calculated from


def _authorize(action: int, arg1: str | None, arg2: str | None, _db: str | None, inner: str | None) -> int:
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    # An empty column name means only rows are counted; no value is read.
    if action == sqlite3.SQLITE_READ and (arg1 in VIEWS or inner in INNER_VIEWS or not arg2):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in FUNCTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _check_logic(sql: str) -> None:
    """Refuse valid SQL that usually gives a wrong answer. The message tells the model how to fix it."""
    text = re.sub(r"'[^']*'", "''", sql)
    if re.search(r"\bv_invoices\b", text, re.IGNORECASE) and re.search(r"\bv_line_items\b", text, re.IGNORECASE):
        raise ValueError("do not combine v_invoices and v_line_items, because totals would be counted several times. "
                         "Each view already has vendor, category and invoice_date")
    text = re.sub(r"\bBETWEEN\s+\S+\s+AND\b", "BETWEEN", text, flags=re.IGNORECASE)
    previous = None
    while previous != text:  # remove bracketed parts from the inside out, checking each one
        previous = text
        for part in re.findall(r"\(([^()]*)\)", text):
            _check_and_or(part)
        text = re.sub(r"\([^()]*\)", " ", text)
    _check_and_or(text)


def _check_and_or(text: str) -> None:
    if re.search(r"\bAND\b", text, re.IGNORECASE) and re.search(r"\bOR\b", text, re.IGNORECASE):
        raise ValueError("AND and OR are mixed without brackets. Put the OR conditions in brackets, "
                         "or use BETWEEN for a range of dates")


def _contract_pages(sql: str) -> list[str]:
    """Contract rules are on different pages, so cite the page of each rule that was asked for."""
    asked = sql.lower().split(" from ")[0]
    pages = ["price_cap_page"] if "price_cap" in asked else []
    pages += ["delivery_page"] if "delivery" in asked or "late_credit" in asked else []
    if not pages or re.search(r"\*|net_days|_date|reference|vendor", asked):
        pages.append("page")
    return ["page", "price_cap_page", "delivery_page"] if "*" in asked else pages


def _sources(db: sqlite3.Connection, sql: str) -> list[tuple[str, int]]:
    """Run the same FROM and WHERE again, but ask for the files and pages behind the result."""
    match = re.match(r"\s*SELECT\s.+?\sFROM\s+(v_\w+)(?:\s+(?:AS\s+)?(?!WHERE|GROUP|ORDER|LIMIT|HAVING|JOIN)\w+)?"
                     r"(\s+WHERE\s.+?)?(?=\s+(?:GROUP\s+BY|ORDER\s+BY|LIMIT|HAVING)\b|\s*$)", sql, re.IGNORECASE | re.DOTALL)
    if not match or len(re.findall(r"\bSELECT\b", sql, re.IGNORECASE)) > 1 or re.search(r"\bJOIN\b", sql, re.IGNORECASE):
        return []
    try:
        columns = _contract_pages(sql) if match.group(1).lower() == "v_contracts" else ["page"]
        rest = match.group(0)[match.start(1):]
        if not re.search(r"\b(SUM|AVG|COUNT|MIN|MAX|TOTAL|GROUP_CONCAT)\s*\(|\bGROUP\s+BY\b|\bDISTINCT\b", sql, re.IGNORECASE):
            rest = sql[match.start(1):]  # plain rows: keep ORDER BY and LIMIT, to cite only the rows shown
            columns_sql = ", ".join(["file", *columns])
            rows = db.execute(f"SELECT {columns_sql} FROM {rest}").fetchmany(MAX_ROWS)
            return sorted({(row[0], page) for row in rows for page in row[1:]})
        return sorted({(row[0], row[1]) for column in columns
                       for row in db.execute(f"SELECT DISTINCT file, {column} FROM {rest}")})
    except sqlite3.Error:
        return []


def run_query(path: Path, sql: str) -> QueryResult:
    sql = sql.strip().rstrip(";").strip()
    if not re.match(r"(SELECT|WITH)\b", sql, re.IGNORECASE):
        raise UnsafeSql("only SELECT queries are allowed")
    _check_logic(sql)
    db = connect_read_only(path)
    try:
        db.set_authorizer(_authorize)
        deadline = time.monotonic() + MAX_SECONDS
        db.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)
        try:
            cursor = db.execute(sql)  # sqlite3 refuses more than one statement
            rows = cursor.fetchmany(MAX_ROWS + 1)
        except sqlite3.DatabaseError as error:
            message = str(error)
            if "prohibited" in message or "not authorized" in message:
                raise UnsafeSql(f"not allowed: {message}. Use only {', '.join(sorted(VIEWS))}") from error
            if "interrupted" in message:
                raise TimeoutError("the query took too long") from error
            raise ValueError(f"SQL error: {message}") from error
        columns = [column[0] for column in cursor.description]
        return QueryResult(columns, [tuple(row) for row in rows[:MAX_ROWS]], len(rows) > MAX_ROWS, _sources(db, sql))
    finally:
        db.close()
