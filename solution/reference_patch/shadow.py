"""Shadow projection, version fences, and snapshot comparison."""
import hashlib
from .domain import FINAL, encode
from .storage import legacy_order, legacy_stock


def install(db):
    # executescript would implicitly commit the writer lock.
    for ddl in (
        """orders_v2(id TEXT PRIMARY KEY, total_cents INTEGER NOT NULL,
           refunded_cents INTEGER NOT NULL, status TEXT NOT NULL, revision INTEGER NOT NULL)""",
        """order_items_v2(order_id TEXT REFERENCES orders_v2(id), pos INTEGER NOT NULL,
           sku TEXT NOT NULL, qty INTEGER NOT NULL, unit_cents INTEGER NOT NULL,
           PRIMARY KEY(order_id,pos), UNIQUE(order_id,sku))""",
        """inventory_ledger_v2(sku TEXT NOT NULL, revision INTEGER NOT NULL,
           available INTEGER NOT NULL, delta INTEGER, cause TEXT, PRIMARY KEY(sku,revision))""",
        """migration_state(singleton INTEGER PRIMARY KEY CHECK(singleton=1), phase TEXT,
           order_cursor INTEGER, stock_cursor INTEGER, order_limit INTEGER, stock_limit INTEGER,
           complete INTEGER)""",
        """dual_write_audit(seq INTEGER PRIMARY KEY, kind TEXT, entity TEXT,
           request_key TEXT UNIQUE, revision INTEGER)""",
    ):
        db.execute("CREATE TABLE IF NOT EXISTS " + ddl)
    db.execute("INSERT OR IGNORE INTO migration_state VALUES(1,'LEGACY_ONLY',0,0,0,0,0)")
    for table in ("legacy_orders", "orders_v2", "order_items_v2"):
        for action in ("UPDATE", "DELETE", "INSERT"):
            alias = "NEW" if action == "INSERT" else "OLD"
            if table == "order_items_v2":
                condition = f"id={alias}.order_id"
                if action == "UPDATE":
                    condition = "id IN (OLD.order_id,NEW.order_id)"
                guard = f"SELECT status FROM orders_v2 WHERE ({condition})"
            else:
                guard = f"SELECT status FROM {table} WHERE id={alias}.id"
                if action == "UPDATE":
                    guard = f"SELECT status FROM {table} WHERE id IN (OLD.id,NEW.id)"
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS protect_{table}_{action}
                BEFORE {action} ON {table}
                WHEN EXISTS({guard} AND status IN ('CANCELLED','REFUNDED'))
                BEGIN SELECT RAISE(ABORT,'final order'); END""")


def shadow_order(db, oid):
    head = db.execute("SELECT * FROM orders_v2 WHERE id=?", (oid,)).fetchone()
    if head:
        items = db.execute("""SELECT sku,qty,unit_cents FROM order_items_v2
                              WHERE order_id=? ORDER BY pos""", (oid,))
        return dict(dict(head), items=[dict(i) for i in items])


def shadow_stock(db, sku):
    row = db.execute("""SELECT sku,available,revision FROM inventory_ledger_v2
                        WHERE sku=? ORDER BY revision DESC LIMIT 1""", (sku,)).fetchone()
    return dict(row) if row else None


def project_order(db, value, repair=False):
    oid = value["id"]
    current = shadow_order(db, oid)
    if current:
        if current["revision"] > value["revision"]:
            return False
        if current["revision"] == value["revision"] and not repair:
            return False
        if current["status"] in FINAL or current == value:
            return False
        db.execute("DELETE FROM order_items_v2 WHERE order_id=?", (oid,))
    else:
        # Populate lines before sealing an already final historical snapshot.
        db.execute("INSERT INTO orders_v2 VALUES(?,0,0,'PENDING',0)", (oid,))
    db.executemany("INSERT INTO order_items_v2 VALUES(?,?,?,?,?)",
                   [(oid, i, x["sku"], x["qty"], x["unit_cents"])
                    for i, x in enumerate(value["items"])])
    db.execute("""UPDATE orders_v2 SET total_cents=:total_cents,refunded_cents=:refunded_cents,
                  status=:status,revision=:revision WHERE id=:id""", value)
    return True


def project_stock(db, value, delta=None, cause=None, repair=False):
    current = shadow_stock(db, value["sku"])
    if current and current["revision"] >= value["revision"]:
        if repair and current["revision"] == value["revision"] and current != value:
            db.execute("""UPDATE inventory_ledger_v2 SET available=:available
                          WHERE sku=:sku AND revision=:revision""", value)
            return True
        return False
    db.execute("""INSERT INTO inventory_ledger_v2 VALUES(:sku,:revision,:available,:delta,:cause)""",
               dict(value, delta=delta, cause=cause))
    return True


def digest(row):
    return hashlib.sha256(encode(row).encode()).hexdigest() if row else None


def compare(db, repair=False):
    report = {"orders": {}, "inventory": {}, "drift": 0}
    for group, query, legacy, shadow, project in (
        ("orders", "SELECT id FROM legacy_orders UNION SELECT id FROM orders_v2",
         legacy_order, shadow_order, project_order),
        ("inventory", "SELECT sku FROM legacy_inventory UNION SELECT sku FROM inventory_ledger_v2",
         legacy_stock, shadow_stock, project_stock),
    ):
        for key, in db.execute(query + " ORDER BY 1").fetchall():
            source, target = legacy(db, key), shadow(db, key)
            if repair and source and source != target:
                project(db, source, repair=True)
                target = shadow(db, key)
            pair = [digest(source), digest(target)]
            report[group][key] = pair
            report["drift"] += int(pair[0] != pair[1])
    return report
