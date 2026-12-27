"""Behavioral contract. SQL observations use independent connections and canonical records."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import json
import os
import random
import secrets
import sqlite3
from threading import Barrier

from fastapi.testclient import TestClient
import pytest

from workspace.api import make_app
from workspace.dataset_generator import generate
from workspace.engine import Engine

MAX = (1 << 63) - 1


def line(s="A", q=1, p=100):
    return {"sku": s, "qty": q, "unit_cents": p}


def sql(e, query, *args):
    with closing(sqlite3.connect(e.path)) as db, db:
        return db.execute(query, args).fetchall()


def new(tmp_path, n=20):
    e = Engine(str(tmp_path / "shop.db"))
    e.seed("A", n)
    e.seed("B", 7)
    return e


def create(e, oid="o", cart=None):
    return e.execute("c"+oid, "create", oid, cart if cart is not None else [line()])


def dual(e):
    assert hasattr(e, "advance"), "migration controls missing"
    e.advance("DUAL_WRITE")
    return e


def ready(tmp_path, stage="CUTOVER_V2"):
    e = new(tmp_path)
    create(e)
    dual(e).backfill(1)
    if stage != "BACKFILLED":
        e.advance("SHADOW_READ")
    if stage == "CUTOVER_V2":
        e.advance(stage)
    return e


def fingerprint(row):
    return sha256(json.dumps(row, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_m1_http(tmp_path):
    e = new(tmp_path)
    c = TestClient(make_app(e.path))
    body = dict(key="c", items=[line("B", 2), line()])
    response = c.post("/v1/orders/id/create", json=body)
    expected = dict(id="id", items=body["items"], status="PENDING", revision=1,
                    total_cents=300, refunded_cents=0)
    assert response.status_code == 200 and response.json() == expected
    assert c.get("/v1/orders/id").json() == expected
    assert c.get("/v1/inventory/B").json() == dict(sku="B", available=5, revision=2)
    assert c.get("/v1/orders/unknown").status_code == c.get("/v1/inventory/X").status_code == 404
    assert c.post("/v1/orders/id/pay", json=dict(key="c")).status_code == 409


def test_m1_validation(tmp_path):
    e = new(tmp_path)
    for bad in (True, False, "1", 1.0, None, -1, 0, MAX+1):
        for item in (line(q=bad), line(p=bad)):
            with pytest.raises(ValueError):
                create(e, cart=[item])
    for items in ([], [line("bad id")], [line(), line()], [dict(line(), extra=4)]):
        with pytest.raises(ValueError):
            create(e, cart=items)
    assert not sql(e, "SELECT * FROM idempotency_keys")
    assert sql(e, "PRAGMA journal_mode") == [("wal",)]


def test_m1_money(tmp_path):
    e = new(tmp_path)
    precise = (1 << 53) + 1
    assert create(e, "precise", [line(p=precise)])["total_cents"] == precise
    for items in ([line(q=2, p=MAX)], [line(p=MAX), line("B")]):
        with pytest.raises(ValueError):
            create(e, cart=items)
    assert create(e, cart=[line(p=MAX)])["total_cents"] == MAX
    e.execute("p", "pay", "o")
    assert e.execute("r", "refund", "o", cents=MAX-2)["refunded_cents"] == MAX-2
    with pytest.raises(ValueError):
        e.execute("x", "refund", "o", cents=3)
    assert e.execute("x", "refund", "o", cents=2)["status"] == "REFUNDED"


def test_m1_atomic(tmp_path):
    e = new(tmp_path)
    for bad in (line("missing"), line("B", 8)):
        with pytest.raises(ValueError):
            create(e, cart=[line(), bad])
        assert e.stock("A")["available"] == 20 and not e.order("o")
    create(e, cart=[line(q=20)])
    assert e.stock("A")["available"] == 0
    with pytest.raises(ValueError):
        create(e, "over")
    assert e.execute("x", "cancel", "o")["status"] == "CANCELLED"
    assert e.stock("A") == dict(sku="A", available=20, revision=3)


def test_m1_fixture(tmp_path):
    data = generate(days=2)
    assert data == generate(20261227, 2) and data != generate(20261228, 2)
    e = Engine(str(tmp_path / "legacy.db"))
    for sku, qty in data[0].items():
        e.seed(sku, qty)
    for event in data[1]:
        e.execute(**event)
    assert sql(e, "SELECT count(*) FROM legacy_orders") == [(24,)]


def test_m2_schema(tmp_path):
    e = new(tmp_path)
    create(e)
    dual(e)
    assert sql(e, "SELECT * FROM orders_v2") == []
    result = create(e, "z", [line("B", 4), line("A", 2, 90)])
    assert sql(e, "SELECT id,total_cents,revision FROM orders_v2") == [("z", 580, 1)]
    assert sql(e, "SELECT order_id,pos,sku,qty,unit_cents FROM order_items_v2 ORDER BY pos") == [
        ("z", 0, "B", 4, 100), ("z", 1, "A", 2, 90)]
    assert sql(e, "SELECT sku,available,revision,delta,cause FROM inventory_ledger_v2 ORDER BY sku") == [
        ("A", 17, 3, -2, "cz"), ("B", 3, 2, -4, "cz")]
    assert e.order("z") == result
    e.seed("C", 3)
    assert sql(e, "SELECT available FROM inventory_ledger_v2 WHERE sku='C'") == [(3,)]


def test_m2_dag(tmp_path):
    e = dual(new(tmp_path))
    create(e)
    for op, cents in [("refund", 1), ("create", None)]:
        with pytest.raises(ValueError):
            e.execute("bad", op, "o", [line()] if op == "create" else None, cents)
    e.execute("p", "pay", "o")
    for op in ("pay", "cancel"):
        with pytest.raises(ValueError):
            e.execute("bad", op, "o")
    for x in (True, 0, 101, -2, 1.25):
        with pytest.raises(ValueError):
            e.execute("r", "refund", "o", cents=x)
    for i, x in enumerate((25, 10, 65)):
        obj = e.execute(f"r{i}", "refund", "o", cents=x)
        assert obj["refunded_cents"] == [25, 35, 100][i]
        assert obj["status"] == ("PARTIAL" if i < 2 else "REFUNDED")
    assert sql(e, "SELECT status,revision,refunded_cents FROM orders_v2") == [("REFUNDED", 5, 100)]
    assert e.stock("A")["available"] == 19
    with pytest.raises(ValueError):
        e.execute("bad", "refund", "o", cents=1)


def test_m2_replay(tmp_path):
    e = dual(new(tmp_path))
    first = create(e)
    e.execute("p", "pay", "o")
    restarted = Engine(e.path)
    assert create(restarted) == first
    assert e.stock("A")["revision"] == 2
    assert sql(e, "SELECT kind,entity,request_key,revision FROM dual_write_audit ORDER BY seq") == [
        ("create", "o", "co", 1), ("pay", "o", "p", 2)]
    for args in (("create", "o", [line(q=2)]), ("create", "b", [line()]), ("pay", "o", None)):
        with pytest.raises(ValueError):
            e.execute("co", *args)
    e.execute("r", "refund", "o", cents=1)
    with pytest.raises(ValueError):
        e.execute("r", "refund", "o", cents=2)


def test_m2_fault(tmp_path):
    e = dual(new(tmp_path))
    sql(e, """CREATE TRIGGER fault BEFORE INSERT ON dual_write_audit
              BEGIN SELECT RAISE(ABORT,'injected'); END""")
    with pytest.raises((sqlite3.DatabaseError, ValueError)):
        create(e)
    assert e.stock("A")["available"] == 20 and e.order("o") is None
    for table in ("orders_v2", "order_items_v2", "inventory_ledger_v2", "idempotency_keys"):
        assert not sql(e, "SELECT * FROM "+table)


def test_m2_cancel(tmp_path):
    e = dual(new(tmp_path))
    create(e, cart=[line("A", 3), line("B", 4)])
    final = e.execute("x", "cancel", "o")
    assert final == e.execute("x", "cancel", "o")
    assert sql(e, "SELECT sku,available,delta FROM inventory_ledger_v2 ORDER BY sku,revision") == [
        ("A", 17, -3), ("A", 20, 3), ("B", 3, -4), ("B", 7, 4)]
    for op in ("pay", "cancel"):
        with pytest.raises(ValueError):
            e.execute("bad", op, "o")


def test_m2_final(tmp_path):
    e = dual(new(tmp_path))
    create(e)
    e.execute("x", "cancel", "o")
    for table in ("legacy_orders", "orders_v2", "order_items_v2"):
        col = "qty" if table == "order_items_v2" else "total_cents"
        for q in (f"DELETE FROM {table}", f"UPDATE {table} SET {col}=0"):
            with pytest.raises(sqlite3.IntegrityError):
                sql(e, q)
    with pytest.raises(sqlite3.IntegrityError):
        sql(e, "INSERT INTO order_items_v2 VALUES('o',1,'B',1,1)")
    assert e.order("o")["status"] == "CANCELLED"


def test_m2_history(tmp_path):
    e = new(tmp_path)
    first = create(e)
    dual(e)
    assert create(e) == first and not sql(e, "SELECT * FROM dual_write_audit")
    e.execute("p", "pay", "o")
    assert sql(e, "SELECT status,revision FROM orders_v2") == [("PAID", 2)]
    assert sql(e, "SELECT sku FROM order_items_v2") == [("A",)]


def test_m3_cursor(tmp_path):
    e = new(tmp_path)
    for oid in "zigab":
        create(e, oid)
    dual(e)
    assert e.backfill(1, 0)["order_cursor"] == 0
    for n in (0, -1, True, 2.0):
        with pytest.raises(ValueError):
            e.backfill(n)
    one = e.backfill(2, 1)
    assert one["order_cursor"] == 2 and one["phase"] == "DUAL_WRITE"
    assert sql(e, "SELECT id FROM orders_v2 ORDER BY id") == [("i",), ("z",)]
    create(e, "new")
    f = Engine(e.path)
    assert f.progress() == one
    two = f.backfill(2, 2)
    assert two["order_cursor"] == two["order_limit"] == 5
    assert two["stock_cursor"] == 1 and two["complete"] == 0
    last = f.backfill(1)
    assert last["complete"] == 1 and last["phase"] == "BACKFILLED"
    assert last == f.backfill() and f.verify_parity()["drift"] == 0


def test_m3_crash(tmp_path):
    e = new(tmp_path)
    for oid in "abcd":
        create(e, oid)
    dual(e).backfill(1, 1)
    sql(e, """CREATE TRIGGER fail_mid BEFORE INSERT ON orders_v2 WHEN NEW.id='c'
              BEGIN SELECT RAISE(ABORT,'fault'); END""")
    with pytest.raises((ValueError, sqlite3.DatabaseError)):
        e.backfill(2, 1)
    assert sql(e, "SELECT id FROM orders_v2") == [("a",)]
    assert Engine(e.path).progress()["order_cursor"] == 1
    sql(e, "DROP TRIGGER fail_mid")
    Engine(e.path).backfill(1)
    assert e.verify_parity()["drift"] == 0


def test_m3_fence(tmp_path):
    e = new(tmp_path)
    create(e)
    dual(e)
    e.execute("p", "pay", "o")
    # Simulate a late, older source image arriving at a newer target.
    sql(e, "UPDATE legacy_orders SET status='PENDING',revision=1")
    e.backfill()
    assert sql(e, "SELECT status,revision FROM orders_v2") == [("PAID", 2)]
    assert e.verify_parity()["drift"] == 1
    e.rollback_cutover()
    assert e.verify_parity(repair=True)["drift"] == 1


def test_m3_stock_fence(tmp_path):
    e = dual(new(tmp_path))
    create(e)
    sql(e, "UPDATE legacy_inventory SET revision=1,available=20 WHERE sku='A'")
    e.backfill()
    assert sql(e, "SELECT revision,available FROM inventory_ledger_v2 WHERE sku='A'") == [(2, 19)]
    assert e.verify_parity()["drift"] == 1


def test_m3_checksums(tmp_path):
    e = new(tmp_path)
    value = create(e, cart=[line("B"), line()])
    e.execute("x", "cancel", "o")
    dual(e)
    expected = fingerprint(dict(value, status="CANCELLED", revision=2))
    assert e.verify_parity() == dict(drift=3, orders={"o": [expected, None]},
        inventory={k: [fingerprint(e.stock(k)), None] for k in "AB"})
    e.backfill()
    assert e.verify_parity() == dict(drift=0, orders={"o": [expected]*2},
        inventory={k: [fingerprint(e.stock(k))]*2 for k in "AB"})
    sql(e, "INSERT INTO inventory_ledger_v2(sku,available,revision) VALUES('X',1,1)")
    drift = e.verify_parity()
    assert drift["drift"] == 1 and drift["inventory"]["X"][0] is None


def test_m3_repair(tmp_path):
    e = dual(new(tmp_path))
    create(e)
    e.execute("p", "pay", "o")
    e.backfill()
    sql(e, "UPDATE orders_v2 SET revision=1,status='PENDING'")
    sql(e, "UPDATE order_items_v2 SET qty=5")
    sql(e, "UPDATE inventory_ledger_v2 SET available=1 WHERE sku='B'")
    assert e.verify_parity()["drift"] == 2
    with pytest.raises(ValueError):
        e.verify_parity(repair=True)
    e.rollback_cutover()
    assert e.verify_parity(repair=True)["drift"] == 0
    assert e.verify_parity(repair=True) == e.verify_parity()
    assert sql(e, "SELECT qty FROM order_items_v2") == [(1,)]
    assert sql(e, "SELECT status,revision FROM orders_v2") == [("PAID", 2)]
def test_m4_gates(tmp_path):
    e = new(tmp_path)
    for target in ("SHADOW_READ", "BACKFILLED", "CUTOVER_V2"):
        with pytest.raises(ValueError):
            e.advance(target)
    dual(e)
    e.backfill(1, 1)
    with pytest.raises(ValueError):
        e.advance("SHADOW_READ")
    e.backfill()
    with pytest.raises(ValueError):
        e.advance("CUTOVER_V2")
    sql(e, "UPDATE inventory_ledger_v2 SET available=0")
    with pytest.raises(ValueError):
        e.advance("SHADOW_READ")
    assert e.progress()["phase"] == "DUAL_WRITE"


def test_m4_late_drift(tmp_path):
    e = ready(tmp_path, "SHADOW_READ")
    sql(e, "UPDATE order_items_v2 SET unit_cents=101")
    with pytest.raises(ValueError):
        Engine(e.path).advance("CUTOVER_V2")
    assert e.progress()["phase"] == "DUAL_WRITE"
    assert e.verify_parity(repair=True)["drift"] == 0


def test_m4_shadow(tmp_path):
    e = ready(tmp_path, "SHADOW_READ")
    sql(e, "UPDATE orders_v2 SET total_cents=3")
    assert e.order("o")["total_cents"] == 100
    assert sql(e, "SELECT kind,entity FROM dual_write_audit") == [("MISMATCH", "o")]
    assert e.progress()["phase"] == "DUAL_WRITE"
    e.verify_parity(repair=True)
    e.backfill()
    e.advance("SHADOW_READ")
    sql(e, "UPDATE inventory_ledger_v2 SET available=0 WHERE sku='B'")
    assert e.stock("B")["available"] == 7
    assert e.progress()["phase"] == "DUAL_WRITE"


def test_m4_source(tmp_path):
    e = ready(tmp_path)
    sql(e, "UPDATE legacy_orders SET status='PAID',total_cents=3")
    sql(e, "UPDATE legacy_inventory SET available=0 WHERE sku='B'")
    assert e.order("o")["status"] == "PENDING"
    assert e.stock("B")["available"] == 7
    assert e.execute("p", "pay", "o")["total_cents"] == 100
    create(e, "b", [line("B", 2)])
    assert sql(e, "SELECT available FROM legacy_inventory WHERE sku='B'") == [(5,)]
    assert e.verify_parity()["drift"] == 0


def test_m4_rollback(tmp_path):
    e = ready(tmp_path)
    e.execute("p", "pay", "o")
    e.rollback_cutover()
    assert Engine(e.path).progress()["phase"] == "DUAL_WRITE"
    assert e.order("o")["status"] == "PAID"
    e.execute("r", "refund", "o", cents=100)
    e.backfill()
    e.advance("SHADOW_READ")
    e.advance("CUTOVER_V2")
    assert e.order("o")["status"] == "REFUNDED"
    with pytest.raises(sqlite3.IntegrityError):
        sql(e, "UPDATE orders_v2 SET refunded_cents=0")
    assert e.verify_parity()["drift"] == 0


def test_m4_watchdog(tmp_path):
    e = ready(tmp_path)
    sql(e, "UPDATE inventory_ledger_v2 SET available=0 WHERE sku='A'")
    assert e.verify_parity()["drift"] == 1
    assert e.progress()["phase"] == "DUAL_WRITE"
    assert e.stock("A")["available"] == 19


def test_m4_api(tmp_path):
    e = new(tmp_path)
    client = TestClient(make_app(e.path))
    def post(op, **body):
        return client.post("/v1/orders/o/"+op, json=body)
    first = post("create", key="c", items=[line()])
    dual(e).backfill()
    e.advance("SHADOW_READ")
    assert post("pay", key="p").json()["revision"] == 2
    e.advance("CUTOVER_V2")
    assert post("create", key="c", items=[line()]).json() == first.json()
    assert post("refund", key="r", cents=True).status_code == 409
    assert post("refund", key="r", cents=60).json()["status"] == "PARTIAL"
    assert post("refund", key="r", cents=20).status_code == 409
    assert client.get("/v1/orders/o").json() == e.order("o")
    assert client.get("/v1/inventory/A").json()["available"] == 19


def race(e, count, operation):
    workers = [Engine(e.path) for _ in range(count)]
    barrier = Barrier(count, timeout=15)
    def run(i):
        barrier.wait()
        try:
            return operation(workers[i], i)
        except ValueError:
            return None
    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(run, range(count)))


def test_m5_oversell(tmp_path):
    e = dual(new(tmp_path, 5))
    winners = race(e, 16, lambda f, i: create(f, str(i)))
    assert sum(x is not None for x in winners) == 5
    assert e.stock("A") == dict(sku="A", available=0, revision=6)
    assert sql(e, "SELECT count(*) FROM dual_write_audit") == [(5,)]
    e.backfill()
    assert e.verify_parity()["drift"] == 0


def test_m5_replay_race(tmp_path):
    e = ready(tmp_path)
    results = race(e, 12, lambda f, i: create(f, "same"))
    assert results == [create(e, "same")]*12
    assert e.stock("A")["available"] == 18
    assert sql(e, "SELECT count(*) FROM dual_write_audit") == [(1,)]
    assert e.verify_parity()["drift"] == 0


def test_m5_refund_race(tmp_path):
    e = ready(tmp_path)
    e.execute("p", "pay", "o")
    results = race(e, 10, lambda f, i: f.execute(str(i), "refund", "o", cents=25))
    assert sorted(r["refunded_cents"] for r in results if r) == [25, 50, 75, 100]
    assert e.order("o")["revision"] == 6
    assert e.verify_parity()["drift"] == 0


def test_m5_online(tmp_path):
    e = new(tmp_path, 500)
    for i in range(80):
        create(e, str(i))
    dual(e)
    barrier = Barrier(6, timeout=15)
    def run(i):
        f = Engine(e.path)
        for segment in range(4):
            barrier.wait()
            if i == 0:
                if segment == 0:
                    f.backfill(3, 8)
                elif segment == 1:
                    f.backfill(3)
                else:
                    f.advance("SHADOW_READ" if segment == 2 else "CUTOVER_V2")
            else:
                for j in range(4):
                    oid = str((i-1)*16 + segment*4+j)
                    f.execute("pay"+oid, "pay", oid)
                    create(f, "n"+oid)
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(run, range(6)))
    assert e.progress()["phase"] == "CUTOVER_V2"
    assert e.stock("A")["available"] == 340
    assert sql(e, "SELECT status,count(*) FROM orders_v2 GROUP BY status") == [("PAID",80), ("PENDING",80)]
    assert e.verify_parity()["drift"] == 0


def test_m5_random_oracle(tmp_path):
    seed = int(os.environ["REPLAY_SEED"]) if "REPLAY_SEED" in os.environ else secrets.randbits(64)
    print("ORACLE_SEED", seed, flush=True)
    rng = random.Random(seed)
    skus = [f"s{rng.getrandbits(64)}" for _ in range(9)]
    stock = {s: dict(sku=s, available=500, revision=1) for s in skus}
    orders = {}
    e = Engine(str(tmp_path / "oracle.db"))
    for s in skus:
        e.seed(s, 500)
    for i in range(120):
        if i == 20:
            dual(e)
        if 20 <= i < 50:
            e.backfill(1, 1)
        if i == 50:
            e.advance("SHADOW_READ")
        if i == 70:
            e.advance("CUTOVER_V2")
        if i == 95:
            e.rollback_cutover()
        oid = str(rng.getrandbits(64))
        cart = [line(s, rng.randint(1, 4), rng.randint(2, 10**16))
                for s in rng.sample(skus, rng.randint(1, 4))]
        amount = sum(x["qty"]*x["unit_cents"] for x in cart)
        expected = dict(id=oid, items=cart, total_cents=amount, refunded_cents=0, status="PENDING", revision=1)
        first = expected.copy()
        assert create(e, oid, cart) == expected
        branch = rng.randrange(5)
        for item in cart:
            sku = stock[item["sku"]]
            sku["available"] -= 0 if branch == 1 else item["qty"]
            sku["revision"] += 2 if branch == 1 else 1
        if branch:
            op = "cancel" if branch == 1 else "pay"
            expected.update(status="CANCELLED" if branch == 1 else "PAID", revision=2)
            assert e.execute("p"+oid, op, oid) == expected
        if branch >= 3:
            partial = rng.randrange(1, amount)
            for j, cents in enumerate([partial, amount-partial][:branch-2]):
                expected.update(status="REFUNDED" if j else "PARTIAL", revision=3+j,
                                refunded_cents=expected["refunded_cents"]+cents)
                assert e.execute(f"r{j}"+oid, "refund", oid, cents=cents) == expected
        assert create(e, oid, cart) == first
        orders[oid] = expected
    assert {s: e.stock(s) for s in skus} == stock
    assert {k: e.order(k) for k in orders} == orders
    assert e.verify_parity() == dict(drift=0, orders={k: [fingerprint(v)]*2 for k,v in orders.items()},
                                     inventory={k: [fingerprint(v)]*2 for k,v in stock.items()})


def test_m5_archive(tmp_path):
    # Bulk load a valid legacy export with gaps in rowids and frozen cancellations.
    path = str(tmp_path / "archive.db")
    e = Engine(path)
    e.seed("A", 8192)
    cart = json.dumps([line(q=2)])
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany("INSERT INTO legacy_orders(rowid,id,items,total_cents,refunded_cents,status,revision) "
                       "VALUES(?,?,?,200,0,?,?)",
                       [(i*3, f"a{i}", cart, "CANCELLED" if i%2 else "PENDING", 1+i%2)
                        for i in range(1, 4097)])
        db.execute("UPDATE legacy_inventory SET available=4096,revision=6145 WHERE sku='A'")
    dual(e)
    assert e.backfill(37, 4)["order_cursor"] == 444
    assert sql(e, "SELECT count(*) FROM orders_v2") == [(148,)]
    e.execute("live", "cancel", "a4096")
    f = Engine(path)
    f.backfill(127)
    assert f.verify_parity()["drift"] == 0
    f.advance("SHADOW_READ")
    f.advance("CUTOVER_V2")
    assert f.stock("A") == dict(sku="A", available=4098, revision=6146)
    assert f.order("a4096")["status"] == f.order("a1")["status"] == "CANCELLED"
    assert sql(f, "SELECT count(*) FROM order_items_v2") == [(4096,)]
    for table in ("legacy_orders", "orders_v2"):
        with pytest.raises(sqlite3.IntegrityError):
            sql(e, f"UPDATE {table} SET status='PAID' WHERE id='a1'")

