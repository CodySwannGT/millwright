"""Run as the unprivileged controller owner for local and off-host application exports."""

import hashlib
import json
import os
import stat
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
    # The controller can publish a complete export before the client loses its reply.
    # Leave the file and earlier generations available for independent inspection.
    raise SystemExit("backup unconfirmed, inspect local files and controller receipts before retry") from None


def identity(meta):
    if (stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid() and meta.st_nlink == 1
            and meta.st_mode & stat.S_IRUSR and not meta.st_mode & 0o077):
        return meta.st_dev, meta.st_ino, meta.st_ctime_ns, meta.st_size


def current(path):
    try:
        return identity(path.lstat())
    except FileNotFoundError:
        return None


def verified(path, record):
    before = current(path)
    if (not before or record.get("output") != str(path) or type(record.get("bytes")) is not int
            or before[-1] != record["bytes"]):
        return None
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if (identity(os.fstat(stream.fileno())) == before
                and hashlib.file_digest(stream, "sha256").hexdigest() == record["sha256"]
                and current(path) == before):
            return before


latest = verified(target, receipt)
if receipt.get("recipient") != sys.argv[1] or type(receipt.get("updated")) is not int or not latest:
    raise SystemExit("backup integrity failure")


# Keep the current export and three independent verified copies. A repeated receipt,
# missing file or damaged generation cannot displace a usable backup.
def rotate():
    history = call("list", "--kind", "backup")
    if not isinstance(history, list) or any(not isinstance(row, dict) for row in history):
        raise ValueError("unreadable history")
    if [row for row in history if row.get("output") == str(target)] != [receipt]:
        raise ValueError("unconfirmed current generation")
    copies = {}
    for item in history:
        if not isinstance(item.get("output"), str) or type(item.get("updated")) is not int:
            raise ValueError("incomplete history")
        path = Path(item["output"])
        if (path != target and path.parent == directory and re.fullmatch(r"mw-[0-9a-f]{32}\.age", path.name)
                and os.path.lexists(path)):
            copies[path] = item if path not in copies else None
    if len(copies) >= 4:
        retained = {target: latest}
        for path, item in reversed(sorted(copies.items(), key=lambda pair: (pair[1] or {}).get("updated", 0))):
            # A good ciphertext for a different custodian is neither a spare copy
            # for this recipient nor ours to remove.
            version = verified(path, item) if item and item.get("recipient") == receipt["recipient"] else None
            if not version:
                print("unverified local backup preserved for inspection", file=sys.stderr)
            elif len(retained) < 4:
                retained[path] = version
            elif (all(current(p) == v for p, v in retained.items()) and current(path) == version
                  and item["updated"] <= receipt["updated"]):
                path.unlink()


try:
    rotate()
except (OSError, ValueError, KeyError, subprocess.CalledProcessError):
    # An unreadable historical export is a local retention problem. Never suppress a
    # healthy new export on its way off this host because of it.
    print("rotation stopped, older exports preserved for inspection", file=sys.stderr)
if current(target) != latest:
    raise SystemExit("backup changed during rotation")
print(json.dumps({k: receipt[k] for k in ("output", "bytes", "sha256", "recipient", "updated")}))
