"""The relational store: tables, links between them, and easy-to-query views."""

import sqlite3
from pathlib import Path

# Money is stored as whole fils so that sums are exact. The views show AED.
SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id             INTEGER PRIMARY KEY,
    sha256         TEXT NOT NULL UNIQUE,   -- same content = same document, whatever the file name
    kind           TEXT NOT NULL CHECK (kind IN ('invoice', 'contract', 'vendor_list')),
    page_count     INTEGER NOT NULL,
    used_ocr       INTEGER NOT NULL,
    ocr_confidence REAL NOT NULL,
    parser_version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    path        TEXT PRIMARY KEY,          -- relative to the raw folder
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS pages (
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    page        INTEGER NOT NULL,
    text        TEXT NOT NULL,
    PRIMARY KEY (document_id, page)
);
CREATE TABLE IF NOT EXISTS document_issues (
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    message     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vendors (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL UNIQUE,
    tax_number TEXT UNIQUE,
    category   TEXT
);
CREATE TABLE IF NOT EXISTS vendor_aliases (
    document_id  INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    row          INTEGER NOT NULL,
    vendor_id    INTEGER NOT NULL REFERENCES vendors(id),
    alias        TEXT NOT NULL,
    created_date TEXT,
    net_days     INTEGER,
    tax_number   TEXT,  -- as written in this row, empty if the row has none
    category     TEXT,
    PRIMARY KEY (document_id, row)
);
CREATE TABLE IF NOT EXISTS contracts (
    id              INTEGER PRIMARY KEY,
    document_id     INTEGER NOT NULL UNIQUE REFERENCES documents(id) ON DELETE CASCADE,
    vendor_id       INTEGER NOT NULL REFERENCES vendors(id),
    reference       TEXT NOT NULL UNIQUE,
    starts          TEXT NOT NULL,
    ends            TEXT NOT NULL,
    net_days        INTEGER NOT NULL,
    net_days_page   INTEGER NOT NULL,
    price_cap_pct   REAL NOT NULL,
    price_cap_page  INTEGER NOT NULL,
    delivery_days   INTEGER NOT NULL,
    late_credit_pct REAL NOT NULL,
    delivery_page   INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS contract_prices (
    contract_id     INTEGER NOT NULL REFERENCES contracts(id) ON DELETE CASCADE,
    sku             TEXT NOT NULL,
    description     TEXT NOT NULL,
    unit_price_fils INTEGER NOT NULL,
    page            INTEGER NOT NULL,
    PRIMARY KEY (contract_id, sku)
);
CREATE TABLE IF NOT EXISTS invoices (
    id             INTEGER PRIMARY KEY,
    document_id    INTEGER NOT NULL UNIQUE REFERENCES documents(id) ON DELETE CASCADE,
    vendor_id      INTEGER NOT NULL REFERENCES vendors(id),
    invoice_number TEXT NOT NULL,
    vendor_as_printed TEXT NOT NULL,
    issued         TEXT NOT NULL,
    due            TEXT NOT NULL,
    net_days       INTEGER NOT NULL,
    subtotal_fils  INTEGER NOT NULL,
    vat_fils       INTEGER NOT NULL,
    total_fils     INTEGER NOT NULL,
    total_page     INTEGER NOT NULL,
    UNIQUE (vendor_id, invoice_number)
);
CREATE TABLE IF NOT EXISTS line_items (
    invoice_id      INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    line_no         INTEGER NOT NULL,
    sku             TEXT NOT NULL,
    description     TEXT NOT NULL,
    site            TEXT,
    quantity        INTEGER NOT NULL CHECK (quantity > 0),
    unit_price_fils INTEGER NOT NULL CHECK (unit_price_fils >= 0),
    amount_fils     INTEGER NOT NULL,
    page            INTEGER NOT NULL,
    PRIMARY KEY (invoice_id, line_no)
);
CREATE TABLE IF NOT EXISTS chunks (
    id            INTEGER PRIMARY KEY,
    document_id   INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    place         TEXT NOT NULL CHECK (place IN ('Page', 'Row')),
    place_no      INTEGER NOT NULL,
    position      INTEGER NOT NULL,
    text          TEXT NOT NULL,
    embedding     BLOB NOT NULL,
    index_version TEXT NOT NULL,
    UNIQUE (document_id, place, place_no, position)
);
CREATE INDEX IF NOT EXISTS line_items_by_sku ON line_items(sku);
CREATE INDEX IF NOT EXISTS invoices_by_date ON invoices(issued);

-- When one document has several file names, the one named after the invoice is the original.
DROP VIEW IF EXISTS v_files;
CREATE VIEW v_files AS
SELECT f.path, f.document_id, d.kind,
       ROW_NUMBER() OVER (
           PARTITION BY f.document_id
           ORDER BY f.path NOT LIKE '%' || COALESCE(i.invoice_number, '') || '.pdf', f.path
       ) > 1 AS is_duplicate
FROM files f
JOIN documents d ON d.id = f.document_id
LEFT JOIN invoices i ON i.document_id = f.document_id;

DROP VIEW IF EXISTS v_invoices;
CREATE VIEW v_invoices AS
SELECT i.id AS invoice_id, i.invoice_number, v.name AS vendor, v.category, i.issued AS invoice_date,
       i.due AS due_date, i.net_days, i.subtotal_fils / 100.0 AS subtotal_aed,
       i.vat_fils / 100.0 AS vat_aed, i.total_fils / 100.0 AS total_aed, f.path AS file, i.total_page AS page
FROM invoices i
JOIN vendors v ON v.id = i.vendor_id
JOIN v_files f ON f.document_id = i.document_id AND NOT f.is_duplicate;

DROP VIEW IF EXISTS v_line_items;
CREATE VIEW v_line_items AS
SELECT i.invoice_id, i.invoice_number, i.vendor, i.category, i.invoice_date, l.line_no, l.sku, l.description,
       l.site, l.quantity, l.unit_price_fils / 100.0 AS unit_price_aed, l.amount_fils / 100.0 AS amount_aed,
       i.file, l.page, l.line_no AS row
FROM line_items l
JOIN v_invoices i ON i.invoice_id = l.invoice_id;

DROP VIEW IF EXISTS v_contracts;
CREATE VIEW v_contracts AS
SELECT c.reference, v.name AS vendor, v.category, c.starts AS start_date, c.ends AS end_date, c.net_days,
       c.price_cap_pct, c.delivery_days, c.late_credit_pct, f.path AS file, c.net_days_page AS page, c.price_cap_page, c.delivery_page
FROM contracts c
JOIN vendors v ON v.id = c.vendor_id
JOIN v_files f ON f.document_id = c.document_id AND NOT f.is_duplicate;

DROP VIEW IF EXISTS v_contract_prices;
CREATE VIEW v_contract_prices AS
SELECT c.reference, v.name AS vendor, p.sku, p.description, p.unit_price_fils / 100.0 AS contract_price_aed,
       f.path AS file, p.page
FROM contract_prices p
JOIN contracts c ON c.id = p.contract_id
JOIN vendors v ON v.id = c.vendor_id
JOIN v_files f ON f.document_id = c.document_id AND NOT f.is_duplicate;
"""


def connect(path: Path) -> sqlite3.Connection:
    """Open the database, creating it if needed. SQLite only enforces links when told to."""
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript(SCHEMA)
    existing = {row["name"] for row in connection.execute("PRAGMA table_info(vendor_aliases)")}
    for column in {"tax_number", "category"} - existing:  # databases made before these columns were added
        connection.execute(f"ALTER TABLE vendor_aliases ADD COLUMN {column} TEXT")
    return connection


def connect_read_only(path: Path) -> sqlite3.Connection:
    """For the assistant's tools. SQLite itself refuses every write on this connection."""
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    return connection
