"""All control decisions and cursor updates are serialized with business writes."""
from .domain import number
from .shadow import compare, project_order, project_stock
from .storage import legacy_order, legacy_stock, transaction


def state(db):
    return dict(db.execute("SELECT * FROM migration_state").fetchone())


def phase(db):
    return db.execute("SELECT phase FROM migration_state").fetchone()[0]


def rollback(db, entity):
    db.execute("UPDATE migration_state SET phase='DUAL_WRITE'")
    db.execute("INSERT INTO dual_write_audit(kind,entity) VALUES('MISMATCH',?)", (entity,))


class Migration:
    def progress(self):
        with transaction(self.path, False) as db:
            return state(db)

    def advance(self, target):
        with transaction(self.path) as db:
            current = phase(db)
            if current == "LEGACY_ONLY" and target == "DUAL_WRITE":
                db.execute("""UPDATE migration_state SET phase='DUAL_WRITE',
                    order_limit=(SELECT coalesce(max(rowid),0) FROM legacy_orders),
                    stock_limit=(SELECT coalesce(max(rowid),0) FROM legacy_inventory)""")
                return
            if (current, target) not in (("BACKFILLED", "SHADOW_READ"), ("SHADOW_READ", "CUTOVER_V2")):
                raise ValueError("phase jump")
            if not state(db)["complete"]:
                raise ValueError("incomplete")
            if compare(db)["drift"]:
                rollback(db, "gate")
            else:
                db.execute("UPDATE migration_state SET phase=?", (target,))
                return
        # Persist the fallback before reporting the rejected transition.
        raise ValueError("parity drift")

    def rollback_cutover(self):
        with transaction(self.path) as db:
            if phase(db) not in ("BACKFILLED", "SHADOW_READ", "CUTOVER_V2"):
                raise ValueError("bad rollback")
            db.execute("UPDATE migration_state SET phase='DUAL_WRITE'")

    def backfill(self, batch_size=100, max_batches=None):
        number(batch_size)
        if max_batches is not None:
            number(max_batches, 0)
        batches = 0
        while max_batches is None or batches < max_batches:
            with transaction(self.path) as db:
                s = state(db)
                if s["phase"] == "LEGACY_ONLY":
                    raise ValueError("not dual")
                if s["phase"] != "DUAL_WRITE":
                    return s
                remaining = batch_size
                for kind, table, column, read, write in (
                    ("order", "legacy_orders", "id", legacy_order, project_order),
                    ("stock", "legacy_inventory", "sku", legacy_stock, project_stock),
                ):
                    cursor, limit = kind+"_cursor", kind+"_limit"
                    if remaining and s[cursor] < s[limit]:
                        rows = db.execute(f"""SELECT rowid,{column} FROM {table}
                            WHERE rowid>? AND rowid<=? ORDER BY rowid LIMIT ?""",
                                          (s[cursor], s[limit], remaining)).fetchall()
                        for position, key in rows:
                            write(db, read(db, key))
                            s[cursor] = position
                        remaining -= len(rows)
                complete = s["order_cursor"] == s["order_limit"] and s["stock_cursor"] == s["stock_limit"]
                db.execute("""UPDATE migration_state SET order_cursor=?,stock_cursor=?,
                           complete=?,phase=?""", (s["order_cursor"], s["stock_cursor"],
                           int(complete), "BACKFILLED" if complete else "DUAL_WRITE"))
                batches += 1
                if complete:
                    return state(db)
        return self.progress()

    def verify_parity(self, repair=False):
        with transaction(self.path, True) as db:
            current = phase(db)
            if repair and (current != "DUAL_WRITE" or not state(db)["complete"]):
                raise ValueError("repair requires complete rollback")
            result = compare(db, repair)
            if result["drift"] and current in ("SHADOW_READ", "CUTOVER_V2"):
                rollback(db, "verification")
            return result
