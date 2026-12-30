"""Credential files, a project and a local synthetic broker for credentials.jsonl."""
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fixture import FILES, context, private_file  # noqa: E402

private_file("broker-token", "synthetic-broker-token\n")
private_file("other-token", "another-synthetic-token\n")
private_file("open-token", "synthetic-broker-token\n", 0o644)
private_file("multiline-token", "first\nsecond\n")
private_file("linked-token", "synthetic-broker-token\n")
(FILES / "linked-token-2").unlink(missing_ok=True)
os.link(FILES / "linked-token", FILES / "linked-token-2")
# Stop a broker left by an earlier fixture run, then start a fresh one and wait until it listens.
try:
    urllib.request.urlopen("http://127.0.0.1:48731/quit", timeout=2).read()
except Exception:
    pass
for _ in range(100):
    try:
        with socket.create_connection(("127.0.0.1", 48731), timeout=1):
            time.sleep(0.1)
    except OSError:
        break
subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).parent / "broker.py")],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                 start_new_session=True)
for _ in range(100):
    try:
        with socket.create_connection(("127.0.0.1", 48731), timeout=1):
            break
    except OSError:
        time.sleep(0.1)
c = context()
c.put("project", "demo", dict(branch="main", repos={}, mirrors={}, dependencies={}, project="demo", policy={}))
c.unlock()
c.close()
