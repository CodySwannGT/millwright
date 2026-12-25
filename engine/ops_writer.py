"""Local writer fence shared by the controller and operator commands."""

import contextlib
import fcntl
import json
import os
from pathlib import Path
import secrets
import stat
import tempfile

from core import Error, canonical, digest, require, uid


def write(path, data, exclusive=False):
    if isinstance(data, str):
        data = data.encode()
    staged = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    moved = False
    try:
        with staged:
            staged.write(data)
            staged.flush()
            os.fsync(staged.fileno())
        if exclusive:
            os.link(staged.name, path)
        else:
            os.replace(staged.name, path)
            moved = True
    finally:
        if not moved:
            Path(staged.name).unlink(missing_ok=True)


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


def exclusive(owner):
    try:
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Error("WRITER_BUSY", "Wait for the active controller to drain and verify its state.") from None


def current(owner):
    path = Path(owner.name)
    st = path.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1
            and os.path.samestat(st, os.fstat(owner.fileno())), "WRITER_FENCED")
    return os.pread(owner.fileno(), 256, 0)


def suffix(archive):
    return b":transfer:" + archive.encode()


def verify_transfer(owner, meta, archive):
    """An interrupted offboard or transfer allows only the same checked ciphertext."""
    prior = meta["fence"].encode()
    require(len(prior) == 64, "INVALID_BACKUP")
    expected = (b"retired:" if meta.get("retirement") else b"") + prior
    permitted = {expected, expected + suffix(archive)}
    if meta.get("retirement"):
        permitted.add(prior + suffix(archive))
    observed = current(owner)
    require(observed in permitted, "STALE_BACKUP")
    return observed


@contextlib.contextmanager
def transfer(owner, observed, target, archive, *, commit_retirement=None):
    """Publish a complete successor while keeping readers of the old inode fenced."""
    path = Path(owner.name)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".transfer-", delete=False) as staged:
        published = False
        try:
            exclusive(staged)
            staged.write(target.encode())
            staged.flush()
            os.fsync(staged.fileno())
            require(current(owner) == observed, "WRITER_FENCED")
            # A reader may already have opened the old inode and be queued on its lock.
            # Replacing the path alone would let that reader acquire obsolete authority.
            marker = suffix(archive)
            pending = observed
            if not observed.endswith(marker):
                pending += marker
                size = os.pwrite(owner.fileno(), marker, len(observed))
                if size != len(marker):
                    # The prior bytes have never been overwritten. Undo only our short append.
                    require(current(owner) == observed + marker[:size], "TRANSFER_INCOMPLETE")
                    os.ftruncate(owner.fileno(), len(observed))
                    os.fsync(owner.fileno())
                    raise Error("TRANSFER_INCOMPLETE")
            os.fsync(owner.fileno())
            if commit_retirement:
                commit_retirement()
            require(current(owner) == pending and current(staged) == target.encode(), "WRITER_FENCED")
            os.replace(staged.name, path)
            published = True
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            yield
        finally:
            if not published:
                Path(staged.name).unlink(missing_ok=True)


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
