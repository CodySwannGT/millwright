"""Local writer fence shared by the controller and operator commands."""

import fcntl
import json
import os
from pathlib import Path
import secrets
import stat
import tempfile

from core import canonical, digest, require, uid


def write(path, data, exclusive=False):
    if isinstance(data, str):
        data = data.encode()
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    if exclusive:
        try:
            os.link(f.name, path)
        finally:
            os.unlink(f.name)
    else:
        os.replace(f.name, path)


def private(path):
    st = path.lstat()
    require(
        stat.S_ISREG(st.st_mode)
        and st.st_uid == os.getuid()
        and st.st_nlink == 1
        and not st.st_mode & 0o077
        and st.st_size <= 65536,
        "UNSAFE_CREDENTIAL",
    )
    return path.read_text().strip()


def fence(c):
    """Guard the lifetime of even unlocked effects, sharing only a tiny lock file across hosts."""
    if getattr(c, "_writer_lock", None):
        return
    # A durable retirement remains effective across a crash between the SQLite
    # commit and replacing the shared writer fence.
    require(not c.all("retirement"), "WRITER_FENCED")
    meta = c.home / "writer.json"
    if not meta.exists():
        require(not c.get("writer", "primary"), "WRITER_AUTHORITY_OFFLINE")
        root = c.home.parent / ".mw-fences"
        root.mkdir(mode=0o700, exist_ok=True)
        require(
            root.stat().st_uid == os.getuid() and not root.is_symlink() and not root.stat().st_mode & 0o077,
            "UNSAFE_AUTHORITY",
        )
        auth = root / uid()
        token = secrets.token_hex(32)
        write(auth, digest(token), True)
        try:
            write(meta, canonical(dict(path=str(auth), token=token)), True)
        except FileExistsError:
            auth.unlink()
    record = json.loads(private(meta))
    p = Path(record["path"])
    require(p.exists(), "WRITER_AUTHORITY_OFFLINE")
    c._writer_lock = p.open("rb")
    fcntl.flock(c._writer_lock, fcntl.LOCK_SH)
    require(c._writer_lock.read().decode() == digest(record["token"]), "WRITER_FENCED")
    if not c.get("writer", "primary"):
        c.put("writer", "primary", dict(authority=digest(str(p))))
