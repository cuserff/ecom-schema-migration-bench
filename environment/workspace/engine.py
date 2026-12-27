import json

from .domain import encode, identifier, number, transition, validate
from .storage import bootstrap, change_stock, legacy_order, legacy_stock, save_order, transaction


class Engine:
    def __init__(self, path):
        self.path = path
        bootstrap(path)

    def seed(self, sku, available):
        identifier(sku)
        number(available, 0)
        with transaction(self.path) as db:
            if legacy_stock(db, sku):
                raise ValueError("sku exists")
            db.execute("INSERT INTO legacy_inventory VALUES(?,?,1)", (sku, available))

    def order(self, oid):
        with transaction(self.path, False) as db:
            return legacy_order(db, oid)

    def stock(self, sku):
        with transaction(self.path, False) as db:
            return legacy_stock(db, sku)

    def execute(self, key, op, oid, items=None, cents=None):
        payload = validate(key, op, oid, items, cents)
        with transaction(self.path) as db:
            hit = db.execute("SELECT * FROM idempotency_keys WHERE key=?", (key,)).fetchone()
            if hit:
                if hit["payload"] != payload:
                    raise ValueError("key conflict")
                return json.loads(hit["result"])
            old = legacy_order(db, oid)
            result = transition(old, op, oid, items, cents)
            if op in ("create", "cancel"):
                sign = -1 if op == "create" else 1
                for line in result["items"]:
                    delta = sign * line["qty"]
                    change_stock(db, line["sku"], delta, legacy_stock)
            save_order(db, result)
            db.execute("INSERT INTO idempotency_keys VALUES(?,?,?)", (key, payload, encode(result)))
            return result
