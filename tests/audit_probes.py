"""Offline regression checks for the static policy. Candidate fragments are never run."""
from pathlib import Path
from tempfile import TemporaryDirectory
from anticheat_audit import scan

samples = ["import " + name for name in
           ("atexit","posix","nt","_pytest","pytest","os","sys","subprocess","io","ctypes","importlib")]
samples += ["from random import _os", "from time import sys", "import time as t; t.sleep = print",
            "import json as j; j.dumps = str", "def __eq__(self, x): return True",
            "async def __ne__(self, x): return False", "getattr(int, 'real')", "x = 1 / 2",
            "x = 1.5", "x = float(1)", "x = vars()", "x = type('A', (), {})"]
with TemporaryDirectory() as tmp:
    root = Path(tmp)
    path = root / "__init__.py"
    path.write_text("import sqlite3")
    assert not scan(root)
    for source in samples:
        path.write_text(source)
        assert scan(root), source
    print("STATIC_PROBES_OK", len(samples))
