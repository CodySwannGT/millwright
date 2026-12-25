"""Opt-in incident receipts beside the controller fence, outside restorable snapshots."""

import contextlib
import fcntl
import json
import os
from pathlib import Path
import stat

from core import Error, canonical, digest, require
import ops_writer


def location(c, app):
    # Use the stable authority, not the replaceable home or its generation token.
    authority = Path(c._writer_lock.name)
    root = authority.parent
    st = root.lstat()
    require(root.name == ".mw-fences" and root.resolve() == root and stat.S_ISDIR(st.st_mode)
            and st.st_uid == os.getuid() and not st.st_mode & 0o077, "UNSAFE_AUTHORITY")
    account = app["github"]
    owner = digest([c.instance, authority.name, app["id"], app["project"], app["repository_id"],
                    account["app_id"], account["installation_id"]])
    return root / f"reports-{app['repository_id']}", owner


@contextlib.contextmanager
def journal(c, app):
    """Keep the shared append-only receipts outside snapshots. A torn entry stops writes."""
    path, owner = location(c, app)
    repository = str(app["repository_id"])
    record = c.get("report_writer", repository)
    anchor = record["tip"] if record else owner
    try:
        require(stat.S_ISREG(path.lstat().st_mode), "report_writer_offline")
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r+b", buffering=0) as file:
            st = os.fstat(file.fileno())
            require(st.st_uid == os.getuid() and st.st_nlink == 1 and not st.st_mode & 0o077
                    and os.path.samestat(st, path.lstat()), "UNSAFE_AUTHORITY")
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            require(file.readline() == (owner + "\n").encode(), "report_writer_conflict")
            state = {}
            last = owner
            seen = anchor == owner
            for line in file:
                try:
                    entry, pin = json.loads(line)
                    require(line.endswith(b"\n") and pin == digest([last, entry]), "report_history")
                    # A withheld report can finish after a newer key for the same title.
                    state.pop(entry["key"], None)
                    state[entry["key"]] = entry
                    last = pin
                    seen |= last == anchor
                except (ValueError, RecursionError, KeyError, TypeError):
                    raise Error("report_history") from None

            # An older snapshot may point into the log. A log rolled back behind
            # the snapshot cannot safely stand in for the newer history.
            require(seen, "report_history")

            def append(entry):
                nonlocal last
                last = digest([last, entry])
                row = (canonical([entry, last]) + "\n").encode()
                require(file.write(row) == len(row), "report_history")
                os.fsync(file.fileno())
                c.put("report_writer", repository, dict(owner=owner, tip=last))

            yield state, append
    except OSError:
        raise Error("report_writer_offline") from None


def registration(c, app):
    path, owner = location(c, app)
    known = c.get("report_writer", str(app["repository_id"]))
    require(not known or known["owner"] == owner, "report_writer_conflict")
    create = not os.path.lexists(path)
    if create:
        require(not known, "report_writer_offline")
    else:
        with journal(c, app):
            pass
    return dict(owner=owner, create=create)


def register(c, app, plan):
    path, owner = location(c, app)
    require(plan == registration(c, app), "github_plan_changed")
    if plan["create"]:
        try:
            ops_writer.write(path, owner + "\n", exclusive=True)
        except OSError:
            raise Error("report_writer_offline") from None
    with journal(c, app):
        # Also cover a retry after the file was linked but before the directory was synced.
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        repository = str(app["repository_id"])
        if not c.get("report_writer", repository):
            c.put("report_writer", repository, dict(owner=owner, tip=owner))
