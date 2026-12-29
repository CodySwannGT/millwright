"""Local integration for a job that must not overlap an automatic factory upgrade.

Use a trusted copy owned by the service account. The job supplies the exact scheduled
slot and confirms its own durable result. This module never launches or retries work.
"""
from contextlib import contextmanager, ExitStack
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time

import update_host


def stable(prefix):
    """Verify the supervisor has actually reached the committed healthy release."""
    path = Path(prefix) / "install.json"
    state = update_host.load(path, {})
    active = state.get("active")
    if (not isinstance(active, str) or not re.fullmatch("[0-9a-f]{64}", active)
            or state.get("switch") or state.get("healthy") != active
            or (path.parent / "current").resolve(strict=True) != path.parent / "versions" / active
            or update_host.serving(path.parent) != active or update_host.load(path, {}) != state):
        raise ValueError("controller has not settled")
    return active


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
    with ExitStack() as held:
        root = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        held.callback(os.close, root)
        fcntl.flock(root, fcntl.LOCK_SH)
        path = parent / name
        path.mkdir(mode=0o700, exist_ok=True)
        # Sync even on a retry after the creator stopped before its first sync.
        os.fsync(root)
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        held.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022 or not os.path.samestat(info, path.lstat()):
            raise ValueError("unsafe job journal")
        yield fd, path / f"pending-{due}", path / "last.json"


def completed(fd, pending, last, row, receipt):
    now = int(time.time())
    if not isinstance(receipt, str) or not re.fullmatch("[0-9a-f]{64}", receipt) or now < row["started"]:
        raise ValueError("expected a verified outcome digest and a stable clock")
    if not os.path.samestat(os.fstat(fd), pending.parent.lstat()):
        raise ValueError("pending job changed")
    saved = read(pending)
    if not isinstance(saved, dict) or any(type(saved.get(k)) is not type(v) or saved[k] != v for k, v in row.items()):
        raise ValueError("pending job changed")
    if saved != row:
        finished = saved.get("finished")
        if (type(finished) is not int or not row["started"] <= finished <= now
                or saved != dict(row, finished=finished, receipt=receipt)):
            raise ValueError("completion changed")
    else:
        # Persist this slot's proof before advancing the replaceable latest receipt.
        saved = dict(row, finished=now, receipt=receipt)
        save(pending, saved, fd)
    # A later slot can run despite a failed predecessor. Reconciling the predecessor
    # must never erase the newer receipt or discharge any other pending start.
    prior = read(last) if os.path.lexists(last) else None
    if not prior or prior["due"] < row["due"]:
        save(last, saved, fd)
    elif prior["due"] == row["due"] and prior != saved:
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
        active = stable(prefix)
        row = dict(name=name, due=due, started=int(time.time()))
        save(pending, row, fd)
        result = []

        def confirm(receipt):
            if result:
                raise ValueError("duplicate confirmation")
            result.append(receipt)

        yield confirm
        if not result:
            raise ValueError("unconfirmed outcome")
        if stable(prefix) != active:
            raise ValueError("controller changed during priority job")
        completed(fd, pending, last, row, result[0])


def reconcile(prefix, name, due, started, receipt):
    """Finish the exact pending record from independent evidence, without resending anything."""
    with exclusive(prefix, name, due) as (fd, pending, last):
        if type(started) is not int or started < due:
            raise ValueError("invalid job start")
        completed(fd, pending, last, dict(name=name, due=due, started=started), receipt)
