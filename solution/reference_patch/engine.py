import json

from .domain import encode, identifier, number, transition, validate
from .storage import bootstrap, change_stock, legacy_order, legacy_stock, save_order, transaction


from .migration import Migration, phase, rollback
from .shadow import install, project_order, project_stock, shadow_order, shadow_stock


class Engine(Migration):
    def __init__(self, path):
        self.path = path
        bootstrap(path)
        with transaction(path) as db:
            install(db)

    def seed(self, sku, available):
        identifier(sku)
        number(available, 0)
        with transaction(self.path) as db:
            if legacy_stock(db, sku):
                raise ValueError("sku exists")
            db.execute("INSERT INTO legacy_inventory VALUES(?,?,1)", (sku, available))

            if phase(db) != "LEGACY_ONLY":
                project_stock(db, legacy_stock(db, sku))

    def order(self, oid):
        return self._read(oid, legacy_order, shadow_order)

    def stock(self, sku):
        return self._read(sku, legacy_stock, shadow_stock)

    def _read(self, key, primary, shadow):
        with transaction(self.path, False) as db:
            mode = phase(db)
            if mode == "CUTOVER_V2":
                return shadow(db, key)
            result = primary(db, key)
            if mode != "SHADOW_READ" or result == shadow(db, key):
                return result
        # Upgrade to a writer only for a mismatch, rechecking under lock.
        with transaction(self.path) as db:
            result = primary(db, key)
            if phase(db) == "SHADOW_READ" and result != shadow(db, key):
                rollback(db, key)
            return result

    def execute(self, key, op, oid, items=None, cents=None):
        payload = validate(key, op, oid, items, cents)
        with transaction(self.path) as db:
            hit = db.execute("SELECT * FROM idempotency_keys WHERE key=?", (key,)).fetchone()
            if hit:
                if hit["payload"] != payload:
                    raise ValueError("key conflict")
                return json.loads(hit["result"])
            mode = phase(db)
            cut = mode == "CUTOVER_V2"
            dual = mode != "LEGACY_ONLY"
            old = shadow_order(db, oid) if cut else legacy_order(db, oid)
            result = transition(old, op, oid, items, cents)
            if op in ("create", "cancel"):
                sign = -1 if op == "create" else 1
                for line in result["items"]:
                    delta = sign * line["qty"]
                    stock = change_stock(db, line["sku"], delta, shadow_stock if cut else legacy_stock)
                    if dual and not project_stock(db, stock, delta, key):
                        raise ValueError("inventory version conflict")
            if dual:
                if not project_order(db, result):
                    raise ValueError("order version conflict")
                db.execute("""INSERT INTO dual_write_audit(kind,entity,request_key,revision)
                              VALUES(?,?,?,?)""", (op, oid, key, result["revision"]))
            save_order(db, result)
            db.execute("INSERT INTO idempotency_keys VALUES(?,?,?)", (key, payload, encode(result)))
            return result
