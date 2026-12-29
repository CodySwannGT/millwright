"""Local integration for a job that must not overlap an automatic factory upgrade.

Use a trusted copy owned by the service account. The job supplies the exact scheduled
slot and confirms its own durable result. This module never launches or retries work.
"""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time


def save(path, row, fd):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        file.write(json.dumps(row, sort_keys=True).encode())
        file.flush()
        os.fsync(file.fileno())
    os.replace(file.name, path)
    os.fsync(fd)


def read(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022
            or info.st_nlink != 1 or info.st_size > 4096):
        raise ValueError("unsafe job record")
    return json.loads(path.read_bytes())


@contextmanager
def exclusive(prefix, name, due):
    if (not isinstance(name, str) or not re.fullmatch("[a-z][a-z0-9-]{0,47}", name)
            or type(due) is not int or due <= 0 or due % 60):
        raise ValueError("expected job name and UTC slot in epoch seconds")
    parent = Path(prefix) / "priority"
    info = parent.lstat()
    if parent.resolve(strict=True) != parent or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError("unsafe priority directory")
    path = parent / name
    path.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022 or not os.path.samestat(info, path.lstat()):
            raise ValueError("unsafe job journal")
        yield fd, path / f"pending-{due}", path / "last.json"
    finally:
        os.close(fd)


def completed(fd, pending, last, row, receipt):
    now = int(time.time())
    if not isinstance(receipt, str) or not re.fullmatch("[0-9a-f]{64}", receipt) or now < row["started"]:
        raise ValueError("expected a verified outcome digest and a stable clock")
    if not os.path.samestat(os.fstat(fd), pending.parent.lstat()) or read(pending) != row:
        raise ValueError("pending job changed")
    # A later slot can run despite a failed predecessor. Reconciling the predecessor
    # must never erase the newer receipt or discharge any other pending start.
    prior = read(last) if os.path.lexists(last) else None
    if not prior or prior["due"] < row["due"]:
        save(last, dict(row, finished=now, receipt=receipt), fd)
    elif prior["due"] == row["due"] and prior != dict(row, finished=prior["finished"], receipt=receipt):
        raise ValueError("completion changed")
    pending.unlink()
    os.fsync(fd)


@contextmanager
def priority_job(prefix, name, due):
    """Take the lock before work. Call confirm exactly once after independent readback."""
    with exclusive(prefix, name, due) as (fd, pending, last):
        if os.path.lexists(pending) or os.path.lexists(last) and read(last)["due"] >= due:
            raise ValueError("inspect the existing job before starting another")
        now = int(time.time())
        if now < due:
            raise ValueError("job is not due")
        row = dict(name=name, due=due, started=now)
        save(pending, row, fd)
        result = []

        def confirm(receipt):
            if result:
                raise ValueError("duplicate confirmation")
            result.append(receipt)

        yield confirm
        if not result:
            raise ValueError("unconfirmed outcome")
        completed(fd, pending, last, row, result[0])


def reconcile(prefix, name, due, started, receipt):
    """Finish the exact pending record from independent evidence, without resending anything."""
    with exclusive(prefix, name, due) as (fd, pending, last):
        if type(started) is not int or started < due:
            raise ValueError("invalid job start")
        completed(fd, pending, last, dict(name=name, due=due, started=started), receipt)
