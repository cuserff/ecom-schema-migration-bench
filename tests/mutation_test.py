"""Each isolated copy receives exactly one business defect. Only test failures count."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

HERE = Path(__file__).resolve().parent
# id, module, original, replacement, targeted pytest function
MUTANTS = [['oversell_zero_floor', 'storage', 'if not row or row["available"] + delta < 0:\n        raise ValueError("insufficient stock")', 'if not row:\n        raise ValueError("unknown sku")\n    delta = max(delta, -row["available"])', 'm5_oversell'],
    ['binary_money', 'domain', 'sum(x["qty"] * x["unit_cents"] for x in items)', 'int(sum(float(x["qty"]) * x["unit_cents"] for x in items))', 'm1_money'],
    ['wrap_signed64', 'domain', 'total = number(total + number(line["qty"]) * number(line["unit_cents"]))', 'total = (total + number(line["qty"]) * number(line["unit_cents"])) & MAX', 'm1_money'],
    ['coerce_bool', 'domain', 'type(value) is not int', 'not isinstance(value, int)', 'm1_validation'],
    ['exclude_exact_stock', 'storage', '+ delta < 0', '+ delta <= 0', 'm1_atomic'],
    ['cancel_after_pay', 'domain', 'op == "cancel" and old["status"] == "PENDING"', 'op == "cancel" and old["status"] in ("PENDING","PAID")', 'm2_dag'],
    ['replace_refund', 'domain', 'old["refunded_cents"] + cents', 'cents', 'm2_dag'],
    ['early_final', 'domain', 'if refunded == old["total_cents"]', 'if refunded > 0', 'm2_dag'],
    ['release_one', 'engine', 'sign * line["qty"]', '-line["qty"] if op == "create" else 1', 'm2_cancel'],
    ['replay_live_state', 'engine', 'return json.loads(hit["result"])', 'return legacy_order(db, oid)', 'm2_replay'],
    ['key_only', 'engine', 'if hit["payload"] != payload:', 'if json.loads(hit["payload"])[0] != op:', 'm2_replay'],
    ['split_commit', 'engine', 'if dual:\n                if not project_order', 'if dual:\n                db.commit()\n                if not project_order', 'm2_fault'],
    ['sort_lines', 'shadow', 'enumerate(value["items"])', 'enumerate(sorted(value["items"], key=lambda x: x["sku"]))', 'm2_schema'],
    ['old_over_new', 'shadow', 'if current["revision"] > value["revision"]:\n            return False\n        if current["revision"] == value["revision"] and not repair:', 'if current["revision"] == value["revision"] and not repair:', 'm3_fence'],
    ['inventory_late_snapshot', 'shadow', 'if current and current["revision"] >= value["revision"]:', 'if current and current["revision"] > value["revision"]:\n        value = dict(value, revision=current["revision"])\n        repair = True\n    if current and current["revision"] == value["revision"]:', 'm3_stock_fence'],
    ['cursor_inclusive', 'migration', 'WHERE rowid>? AND', 'WHERE rowid>=? AND', 'm3_cursor'],
    ['batch_budget_twice', 'migration', 'if remaining and s[cursor] < s[limit]:', 'remaining = batch_size\n                    if s[cursor] < s[limit]:', 'm3_cursor'],
    ['ignore_orphan', 'shadow', 'SELECT sku FROM legacy_inventory UNION SELECT sku FROM inventory_ledger_v2', 'SELECT sku FROM legacy_inventory', 'm3_checksums'],
    ['gate_once', 'migration', 'if compare(db)["drift"]:', 'if target == "SHADOW_READ" and compare(db)["drift"]:', 'm4_late_drift'],
    ['wrong_fallback', 'migration', 'db.execute("UPDATE migration_state SET phase=\'DUAL_WRITE\'")\n\n    def backfill', 'db.execute("UPDATE migration_state SET phase=\'LEGACY_ONLY\'")\n\n    def backfill', 'm4_rollback'],
    ['shadow_return_wrong_copy', 'engine', 'rollback(db, key)\n            return result', 'rollback(db, key)\n            return shadow(db, key)', 'm4_shadow'],
    ['legacy_write_source', 'engine', 'shadow_order(db, oid) if cut else legacy_order(db, oid)', 'legacy_order(db, oid)', 'm4_source'],
    ['legacy_read_source', 'engine', 'return shadow(db, key)', 'return primary(db, key)', 'm4_source'],
    ['miss_cutover_drift', 'migration', 'if result["drift"] and current in ("SHADOW_READ", "CUTOVER_V2"):', 'if result["drift"] and current == "SHADOW_READ":', 'm4_watchdog']]

def now():
    return datetime.now(timezone.utc).isoformat()


def evaluate(root, focus):
    # Exercise the behavioral suite directly, bypassing static rejection of float mutants.
    command = [
        sys.executable, "-B", "-m", "pytest",
        "-p", "no:cacheprovider",
        "--rootdir", str(HERE),
        "-o", "addopts=",
        "-q", "--tb=short",
        str(HERE / "test_outputs.py"),
    ]
    if focus:
        command.extend(["-k", "test_" + focus])
    started = now()
    t = time.monotonic()
    try:
        proc = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=90)
        output = proc.stdout + proc.stderr
        code = proc.returncode
        failed = code == 1 and re.search(r"^FAILED .*::test_" + focus, output, re.M)
        status = "killed" if failed and " ERROR " not in output else "passed" if code == 0 else "error"
    except subprocess.TimeoutExpired as exc:
        output = (exc.stdout or b"").decode(errors="replace") + (exc.stderr or b"").decode(errors="replace")
        code, status = None, "timeout"
    return dict(started_utc=started, finished_utc=now(), wait_seconds=round(time.monotonic() - t, 4),
                status=status, exit_code=code, output=output)


def run(output):
    started = now()
    control = evaluate(Path.cwd(), "")
    if control["status"] != "passed":
        raise RuntimeError(control["output"])
    results = []
    for name, module, old, new, focus in MUTANTS:
        with TemporaryDirectory(prefix="mutant-") as temp:
            root = Path(temp)
            shutil.copytree("workspace", root / "workspace")
            target = root / "workspace" / (module + ".py")
            source = target.read_text()
            if source.count(old) != 1:
                raise ValueError(f"{name}: stale mutation target (found {source.count(old)})")
            target.write_text(source.replace(old, new))
            outcome = evaluate(root, focus)
            results.append(dict(id=name, module=module, test="test_" + focus, **outcome))
            print(name, outcome["status"], flush=True)
    killed = sum(row["status"] == "killed" for row in results)
    passed = 10 * killed >= 9 * len(results) and all(r["status"] in ("killed", "passed") for r in results)
    report = dict(started_utc=started, finished_utc=now(), control=control, total=len(results),
                  killed=killed, kill_rate=killed / len(results), threshold=0.9, timeouts=sum(r["status"] == "timeout" for r in results),
                  errors=sum(r["status"] == "error" for r in results), passed=passed, mutants=results)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(f"{killed}/{len(results)} killed ({report['kill_rate']:.1%})")
    return passed


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("/logs/verifier/mutation_report.json"))
    raise SystemExit(0 if run(parser.parse_args().output) else 1)
