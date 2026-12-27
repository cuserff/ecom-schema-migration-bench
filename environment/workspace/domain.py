"""Pure V1 command rules. Money, quantities and revisions use checked integers."""
import json
import re

MAX = 2**63 - 1
FINAL = ("CANCELLED", "REFUNDED")


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def identifier(value):
    if type(value) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value):
        raise ValueError("invalid identifier")
    return value


def number(value, minimum=1):
    if type(value) is not int or not minimum <= value <= MAX:
        raise ValueError("out of range")
    return value


def validate(key, op, oid, items, cents):
    identifier(key)
    identifier(oid)
    if type(op) is not str or op not in ("create", "pay", "cancel", "refund"):
        raise ValueError("unknown command")
    if op == "create":
        if type(items) is not list or not items:
            raise ValueError("empty cart")
        seen = set()
        total = 0
        for line in items:
            if type(line) is not dict or set(line) != {"sku", "qty", "unit_cents"}:
                raise ValueError("bad line")
            sku = identifier(line["sku"])
            if sku in seen:
                raise ValueError("duplicate sku")
            seen.add(sku)
            total = number(total + number(line["qty"]) * number(line["unit_cents"]))
    elif items is not None:
        raise ValueError("unexpected items")
    if op == "refund":
        number(cents)
    elif cents is not None:
        raise ValueError("unexpected amount")
    return encode([op, oid, items, cents])


def transition(old, op, oid, items, cents):
    if op == "create" and not old:
        gross = sum(x["qty"] * x["unit_cents"] for x in items)
        return dict(id=oid, items=items, total_cents=gross, refunded_cents=0,
                    status="PENDING", revision=1)
    if not old or old["status"] in FINAL:
        raise ValueError("missing or final")
    result = dict(old, revision=number(old["revision"] + 1))
    if op == "pay" and old["status"] == "PENDING":
        result["status"] = "PAID"
    elif op == "cancel" and old["status"] == "PENDING":
        result["status"] = "CANCELLED"
    elif op == "refund" and old["status"] in ("PAID", "PARTIAL"):
        refunded = number(old["refunded_cents"] + cents)
        if refunded > old["total_cents"]:
            raise ValueError("excess refund")
        result.update(refunded_cents=refunded,
                      status="REFUNDED" if refunded == old["total_cents"] else "PARTIAL")
    else:
        raise ValueError("invalid transition")
    return result
