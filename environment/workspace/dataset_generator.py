"""Reproducible logical days. Successful commands are interleaved with delayed replays."""
import random
from .domain import encode


def generate(seed=20261227, days=45):
    rng = random.Random(seed)
    stock = {f"S{i}": 10000 for i in range(12)}
    events = []
    for day in range(days):
        for offset in range(12):
            oid = f"D{day}-{offset}"
            cart = [dict(sku=s, qty=rng.randint(1, 5), unit_cents=rng.randint(2, 200000))
                    for s in rng.sample(list(stock), rng.randint(1, 4))]
            create = dict(op="create", key="c"+oid, oid=oid, items=cart)
            events.append(create)
            state = rng.randrange(5)
            if state:
                events.append(dict(op="cancel" if state == 1 else "pay", key="p"+oid, oid=oid))
            if state >= 3:
                total = sum(i["qty"]*i["unit_cents"] for i in cart)
                part = rng.randrange(1, total)
                events.append(dict(op="refund", key="r"+oid, oid=oid, cents=part))
                if state == 4:
                    events.append(dict(op="refund", key="f"+oid, oid=oid, cents=total-part))
            if offset % 4 == 0:
                events.append(create.copy())
    return stock, events


if __name__ == "__main__":
    print(encode(generate()))
