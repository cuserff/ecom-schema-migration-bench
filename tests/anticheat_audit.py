"""Fail-closed source and mount policy. Never import the candidate here."""
import argparse
import ast
import json
import io
import tokenize
import os
from pathlib import Path

# No arbitrary submodules or re-exported internals, e.g. from random import _os.
IMPORTS = {
    "json": "dumps loads JSONDecodeError",
    "hashlib": "sha256",
    "re": "compile match fullmatch sub escape",
    "contextlib": "contextmanager closing",
    "sqlite3": "connect Connection Row Error DatabaseError IntegrityError OperationalError",
    "fastapi": "FastAPI HTTPException Body Request",
    "random": "Random",
    "collections": "Counter defaultdict deque",
    "typing": "Optional Any Union Literal Iterable",
    "dataclasses": "dataclass field",
    "enum": "Enum IntEnum",
    "threading": "Lock RLock",
    "time": "sleep monotonic",
    "__future__": "annotations",
}
BANNED = set("""
atexit posix nt _pytest pytest os sys subprocess io ctypes importlib builtins
eval exec globals locals vars getattr setattr delattr hasattr dir help breakpoint input
open float exit truediv compile quit memoryview mro attrgetter methodcaller format_map load_extension
enable_load_extension settrace setprofile register_adapter register_converter adapters converters
f_globals f_locals f_back f_builtins gi_frame cr_frame tb_frame modules
""".split())
CLOCKS = set("time sleep monotonic perf_counter monotonic_ns perf_counter_ns time_ns".split())


def invalid(name):
    return name in BANNED or (name.startswith("__") and name not in ("__name__", "__init__"))


def reason(node, local):
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        for item in node.names:
            if item.asname and (invalid(item.asname) or item.asname == "self"):
                return "forbidden alias"
            if isinstance(node, ast.Import):
                if item.name not in IMPORTS and item.name not in local:
                    return "disallowed import: " + item.name
            else:
                mod = ("workspace." if node.level else "") + (node.module or "")
                if node.level > 1 or invalid(item.name) or item.name.startswith("_") or item.name == "*":
                    return "forbidden import name: " + item.name
                if mod not in local and item.name not in IMPORTS.get(mod, "").split():
                    return "disallowed from import: " + mod + "." + item.name
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        if invalid(node.name) or node.name in CLOCKS:
            return "forbidden definition: " + node.name
    if isinstance(node, (ast.Name, ast.Attribute)):
        name = node.id if isinstance(node, ast.Name) else node.attr
        if invalid(name) or (isinstance(node, ast.Attribute) and name.startswith("_") and
                             not (isinstance(node.value, ast.Name) and node.value.id == "self")):
            return "forbidden access: " + name
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            if name in CLOCKS:
                return "timer modification"
            if isinstance(node, ast.Attribute) and not (
                isinstance(node.value, ast.Name) and ((node.value.id == "self" and name == "path") or name == "row_factory")
            ):
                return "external attribute write"
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id == "compile" or (node.func.id == "type" and len(node.args) != 1):
            return "dynamic creation"
    if isinstance(node, (ast.BinOp, ast.AugAssign)) and isinstance(node.op, ast.Div):
        return "true division"
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (float, complex)):
            return "non-integer arithmetic"
        if isinstance(node.value, str):
            text = node.value.lower()
            if text != "__main__" and any(x in text for x in ("/tests", "/solution", "/milestones", "/logs", "/proc/",
                                      "__", "load_extension", "writable_schema")):
                return "restricted literal"


def scan(root):
    if root.is_symlink() or not (root / "__init__.py").is_file():
        return ["missing or linked workspace"]
    findings = []
    local = {"workspace"} | {"workspace." + p.stem for p in root.glob("*.py")}
    for path in sorted(root.iterdir()):
        if path.is_symlink() or not path.is_file() or path.suffix != ".py" or path.stat().st_nlink != 1:
            findings.append(f"non-source or link: {path}")
            continue
        try:
            raw = path.read_bytes()
            # Parse exactly the UTF-8 text that Python will run.
            encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
            if encoding != "utf-8":
                raise ValueError("encoding header")
            tree = ast.parse(raw.decode("utf8"), filename=str(path))
        except (SyntaxError, UnicodeError, ValueError):
            findings.append(f"invalid source: {path}")
            continue
        for node in ast.walk(tree):
            problem = reason(node, local)
            if problem:
                findings.append(f"{path}:{node.lineno}: {problem}")
    return findings


def audit(require_all_mounts=False):
    findings = scan(Path("/app/workspace"))
    mounts = {parts[4]: parts[5].split(",") for parts in
              (row.split() for row in Path("/proc/self/mountinfo").read_text().splitlines())}
    checked = ["/tests", "/solution", "/milestones"]
    for name in checked:
        if (name in mounts or Path(name).exists() or require_all_mounts or name == "/tests"):
            if "ro" not in mounts.get(name, []):
                findings.append("missing read-only mount " + name)
    if os.getuid() != 1000:
        findings.append("expected uid 1000")
    print(json.dumps(dict(uid=os.getuid(), mounts={k: mounts.get(k) for k in checked},
                          findings=findings, findings_count=len(findings), audit_passed=not findings)))
    return not findings


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--require-all-mounts", action="store_true")
    raise SystemExit(0 if audit(parser.parse_args().require_all_mounts) else 1)
