"""Short-lived connections allow independent workers on the same WAL file."""
from contextlib import contextmanager
import json
import sqlite3

from .domain import encode, number


@contextmanager
def transaction(path, write=True):
    db = sqlite3.connect(path, isolation_level=None, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db
        db.commit()
    finally:
        db.close()


def bootstrap(path):
    with sqlite3.connect(path, timeout=30) as setup:
        setup.execute("PRAGMA journal_mode=WAL")
    setup.close()
    with transaction(path) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS legacy_orders(
            id TEXT PRIMARY KEY, items TEXT NOT NULL, total_cents INTEGER NOT NULL,
            refunded_cents INTEGER NOT NULL, status TEXT NOT NULL, revision INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS legacy_inventory(
            sku TEXT PRIMARY KEY, available INTEGER NOT NULL, revision INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS idempotency_keys(
            key TEXT PRIMARY KEY, payload TEXT NOT NULL, result TEXT NOT NULL)""")


def legacy_order(db, oid):
    row = db.execute("SELECT * FROM legacy_orders WHERE id=?", (oid,)).fetchone()
    if row:
        return dict(dict(row), items=json.loads(row["items"]))


def legacy_stock(db, sku):
    row = db.execute("SELECT * FROM legacy_inventory WHERE sku=?", (sku,)).fetchone()
    return dict(row) if row else None


def save_order(db, order):
    db.execute("""INSERT INTO legacy_orders VALUES
        (:id,:items,:total_cents,:refunded_cents,:status,:revision)
        ON CONFLICT(id) DO UPDATE SET items=excluded.items,total_cents=excluded.total_cents,
        status=excluded.status,
        refunded_cents=excluded.refunded_cents,revision=excluded.revision""",
               dict(order, items=encode(order["items"])))


def change_stock(db, sku, delta, read):
    row = read(db, sku)
    if not row or row["available"] + delta < 0:
        raise ValueError("insufficient stock")
    row.update(available=number(row["available"] + delta, 0), revision=number(row["revision"] + 1))
    db.execute("UPDATE legacy_inventory SET available=:available,revision=:revision WHERE sku=:sku", row)
    return row
