"""One broken ticket or project must not keep the others waiting.

The service goes through all projects in one pass. An error that nobody expected, in one of them, would end that pass, and
each later one at the same place. So the piece that failed is undone, its place is written down, and the rest goes on.
"""

from contextlib import contextmanager
import errno
from pathlib import Path
import sqlite3
import traceback

from core import Error, now

WHOLE = {errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EIO, errno.EMFILE, errno.ENFILE, errno.ENOMEM}
AGAIN = 3600  # Seconds after which the same fault is written down again.
FRESH = 2 * AGAIN  # As long as health reports it.
TRIES = 3  # A slow disk or a busy moment passes. After that many passes a ticket waits for a person.


def alone(e):
    """Whether only this piece of work is in trouble. A full disk or a store that cannot be used concerns everybody."""
    if isinstance(e, Error):
        return not e.code.startswith("WRITER_")  # Another controller has taken over, so this one may not write.
    return not isinstance(e, (sqlite3.Error, MemoryError)) and getattr(e, "errno", None) not in WHOLE


def reason(e):
    return e.code if isinstance(e, Error) else type(e).__name__


def note(c, kind, id, e):
    """Its text can hold private content, so only the kind and the place are kept. The same fault is no news for an hour."""
    here = Path(__file__).parent
    frames = [f for f in traceback.extract_tb(e.__traceback__) if Path(f.filename).parent == here and f.filename != __file__]
    found = dict(reason=reason(e), at=f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else None)
    row = c.get("fault", key := kind + ":" + id, {})
    if {k: row.get(k) for k in found} != found or row["last"] + AGAIN <= now():
        c.put("fault", key, dict(found, kind=kind, of=id, last=now()))


@contextmanager
def apart(c, kind, id):
    """Do one piece of a pass. What fails in it is undone and noted, and the list that this gives has the reason."""
    failed = []
    c.db.execute("SAVEPOINT apart")
    try:
        yield failed
    except Exception as e:
        if not alone(e):
            raise
        try:
            c.db.execute("ROLLBACK TO apart")
        except sqlite3.OperationalError:
            # A step in between has saved its work and began anew. What came after that is undone.
            c.db.rollback()
            c.lock()
        failed.append(reason(e))
        note(c, kind, id, e)
    finally:
        try:
            c.db.execute("RELEASE apart")
        except sqlite3.OperationalError:
            pass  # As above, or the store itself is in trouble, which is on its way up.


def step(c, work, *args, **fields):
    """One step of a pass that looks after all projects by itself."""
    with apart(c, "step", f"{work.__module__}.{getattr(work, '__name__', 'step')}"):
        return work(c, *args, **fields)


def fresh(c, stamp):
    return [row for row in c.all("fault") if row["last"] + FRESH > stamp]
