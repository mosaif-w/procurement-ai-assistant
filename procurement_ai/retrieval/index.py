"""Building the search index. Like ingestion, running it again adds nothing twice."""

import sqlite3
from datetime import date

from ..config import EMBEDDING_MODEL
from .chunking import chunk_page
from .models import embed_passages

# Chunks made by another model or an older chunker are thrown away and rebuilt.
INDEX_VERSION = f"{EMBEDDING_MODEL}/chunker-3"


def _label(row: sqlite3.Row) -> str:
    """Says whose document this is. The contracts read alike, so this tells them apart."""
    if row["kind"] == "contract":
        return f"Contract {row['reference']} with {row['vendor']} ({row['category']})"
    if row["invoice_number"]:
        issued = date.fromisoformat(row["issued"])  # written both ways, since people ask both ways
        return (f"Invoice {row['invoice_number']} from {row['vendor']} "
                f"dated {issued} ({issued.day} {issued:%B %Y})")
    return row["path"].rsplit("/", 1)[-1]


def build_index(db: sqlite3.Connection) -> int:
    """Index every document that has no chunks yet. Returns the number of chunks added."""
    with db:
        db.execute("DELETE FROM chunks WHERE index_version <> ?", (INDEX_VERSION,))
    documents = db.execute("""
        SELECT d.id, d.kind, f.path, v.name AS vendor, v.category, c.reference, i.invoice_number, i.issued
        FROM documents d
        JOIN v_files f ON f.document_id = d.id AND NOT f.is_duplicate
        LEFT JOIN invoices i ON i.document_id = d.id
        LEFT JOIN contracts c ON c.document_id = d.id
        LEFT JOIN vendors v ON v.id = COALESCE(i.vendor_id, c.vendor_id)
        WHERE d.id NOT IN (SELECT document_id FROM chunks) ORDER BY d.id""").fetchall()

    rows = []
    for document in documents:
        if document["kind"] == "vendor_list":
            for entry in db.execute("SELECT a.*, v.name FROM vendor_aliases a "
                                    "JOIN vendors v ON v.id = a.vendor_id WHERE document_id = ?", (document["id"],)):
                text = (f"Vendor list entry: {entry['alias']}, same company as {entry['name']}. "
                        f"Category {entry['category'] or 'not given'}. Tax number {entry['tax_number'] or 'not given'}. "
                        f"Created {entry['created_date']}. Payment terms Net {entry['net_days']} days.")
                rows.append((document["id"], "Row", entry["row"], 0, text))
        else:
            for page in db.execute("SELECT page, text FROM pages WHERE document_id = ?", (document["id"],)):
                for position, chunk in enumerate(chunk_page(page["text"])):
                    rows.append((document["id"], "Page", page["page"], position, f"{_label(document)}\n{chunk}"))
    if not rows:
        return 0
    vectors = embed_passages([row[-1] for row in rows])
    with db:
        db.executemany(
            "INSERT INTO chunks (document_id, place, place_no, position, text, embedding, index_version) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(*row, vector.tobytes(), INDEX_VERSION) for row, vector in zip(rows, vectors)])
    return len(rows)
