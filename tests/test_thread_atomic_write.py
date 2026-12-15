#!/usr/bin/env python3
"""Concurrent _write_atomic calls to one file from many threads must all succeed
(the shared pid-only temp name made one thread's os.replace fail with ENOENT)."""
import os, sys, tempfile, threading
from pathlib import Path

TMP = Path(tempfile.mkdtemp())
os.environ["LOAM_VAULT"] = str(TMP / "vault")
os.environ["LOAM_THREADS_STATE"] = str(TMP / "state")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import loam_threads as t

target = TMP / "state" / "index.json"
errors = []
start = threading.Barrier(8)

def work(n):
    start.wait()
    for i in range(300):
        try:
            t.save_state("index.json", {"w": n, "i": i})
        except Exception as e:  # noqa
            errors.append(repr(e))

ths = [threading.Thread(target=work, args=(n,)) for n in range(8)]
[x.start() for x in ths]; [x.join() for x in ths]
assert not errors, errors[:3]
assert "w" in t.load_state("index.json")
left = [p.name for p in target.parent.glob(".*.tmp")]
assert not left, left
print("ok")
