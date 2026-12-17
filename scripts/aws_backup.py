"""Run as the unprivileged controller owner for local and off-host application exports."""

import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import uuid


def call(*args):
    output = subprocess.check_output(["millwright", *args])
    return json.loads(output)["result"]


if len(sys.argv) == 3 and call("status")["instance"]["uuid"] != sys.argv[2]:
    raise SystemExit("controller changed")
directory = Path.home().parent / "backups"
if directory.is_symlink() or directory.stat().st_mode & 0o077:
    raise SystemExit("unsafe backup directory")
target = directory / ("mw-" + uuid.uuid4().hex + ".age")
try:
    receipt = call("backup", "--recipient", sys.argv[1], "--output", str(target))
except subprocess.CalledProcessError:
    target.unlink(missing_ok=True)
    raise


def intact(path, record):
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == record["sha256"]


if not intact(target, receipt):
    raise SystemExit("backup integrity failure")
# Only prune intact local exports with controller receipts, after success.
copies = []
for item in call("list", "--kind", "backup"):
    path = Path(item["output"])
    if path.parent == directory and re.fullmatch(r"mw-[0-9a-f]{32}\.age", path.name) and path.exists():
        copies.append((path, item))
for path, item in sorted(copies, key=lambda pair: pair[1]["updated"])[:-4]:
    if intact(path, item):
        path.unlink()
print(json.dumps({k: receipt[k] for k in ("output", "bytes", "sha256", "recipient", "updated")}))
