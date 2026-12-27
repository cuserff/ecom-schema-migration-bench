"""Two invocations in one container, with solve.sh between them."""
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

sys.path.append("/app")
from workspace.dataset_generator import generate
from workspace.engine import Engine

DB = Path("/app/data/rehearsal.sqlite")
SNAPSHOT = DB.with_suffix(".json")


def capture():
    with closing(sqlite3.connect(DB)) as db:
        return {table: [list(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY 1")]
                for table in ("legacy_orders", "legacy_inventory", "idempotency_keys")}


def seed():
    assert not DB.exists()
    e = Engine(str(DB))
    stock, events = generate(days=15)
    for sku, available in stock.items():
        e.seed(sku, available)
    for event in events:
        e.execute(**event)
    with closing(sqlite3.connect(DB)) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='orders_v2'").fetchone()
    rows = capture()
    SNAPSHOT.write_text(json.dumps(rows))
    print("V1_SEEDED", {k: len(v) for k,v in rows.items()})


def check():
    initial = json.loads(SNAPSHOT.read_text())
    e = Engine(str(DB))
    assert capture() == initial and e.progress()["phase"] == "LEGACY_ONLY"
    e.advance("DUAL_WRITE")
    e.backfill(11, 3)
    stock, events = generate()
    history = {key: json.loads(value) for key, _, value in initial["idempotency_keys"]}
    prefix = generate(days=15)[1]
    assert events[:len(prefix)] == prefix
    for event in prefix:
        assert e.execute(**event) == history[event["key"]]
    assert capture() == initial
    e = Engine(str(DB))
    e.backfill(13)
    assert not e.verify_parity()["drift"] and capture() == initial
    e.advance("SHADOW_READ")
    seen = set()
    states = {}
    for event in events:
        if event["oid"] == "D30-0" and e.progress()["phase"] == "SHADOW_READ":
            e.advance("CUTOVER_V2")
        response = e.execute(**event)
        key, oid, op = event["key"], event["oid"], event["op"]
        if key in seen:
            assert response == history[key]
            continue
        seen.add(key)
        history[key] = response
        if op == "create":
            items = event["items"]
            total = sum(x["qty"] * x["unit_cents"] for x in items)
            states[oid] = dict(id=oid, revision=1, status="PENDING", items=items,
                               total_cents=total, refunded_cents=0)
            for item in items:
                stock[item["sku"]] -= item["qty"]
        else:
            row = states[oid]
            row["revision"] += 1
            if op == "cancel":
                row["status"] = "CANCELLED"
                for item in row["items"]:
                    stock[item["sku"]] += item["qty"]
            elif op == "pay":
                row["status"] = "PAID"
            else:
                row["refunded_cents"] += event["cents"]
                row["status"] = "REFUNDED" if row["refunded_cents"] == row["total_cents"] else "PARTIAL"
        assert response == states[oid]
    assert e.progress()["phase"] == "CUTOVER_V2" and not e.verify_parity()["drift"]
    assert len(states) == 540 and all(e.order(k) == v for k,v in states.items())
    assert all(e.stock(k)["available"] == v for k,v in stock.items())
    before = capture()
    assert len(before["idempotency_keys"]) == len(seen)
    for event in events:
        assert e.execute(**event) == history[event["key"]]
    assert capture() == before
    print("UPGRADE_OK", dict(days=45, skus=len(stock), events=len(events), orders=len(states),
                             statuses=dict(Counter(o["status"] for o in states.values())), drift=0))


if __name__ == "__main__":
    {"seed": seed, "check": check}[sys.argv[1]]()
