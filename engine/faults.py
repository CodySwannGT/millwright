"""One broken ticket or project must not keep the others waiting.

The service goes through all projects in one pass. An error that nobody expected, in one of them, would end that pass, and
each later one at the same place. So the piece that failed is undone, its place is written down, and the rest goes on.
"""

from contextlib import contextmanager, nullcontext, suppress
import errno
import os
from pathlib import Path
import sqlite3
import traceback

from core import Error, now

WHOLE = {errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EIO, errno.EMFILE, errno.ENFILE, errno.ENOMEM}
AGAIN = 3600  # Seconds after which the same fault is written down again.
FRESH = 2 * AGAIN  # As long as health reports it.
PAUSES = (60, 300, 1800)  # A slow disk or a busy moment passes. After the last try a ticket waits for a person.
FOLDERS = ("repos", "workspaces", "artifacts")


def alone(c, e):
    """Whether only this piece of work is in trouble. A full disk or a store that cannot be used concerns everybody."""
    if isinstance(e, Error) and e.code.startswith("WRITER_"):
        return False  # Another controller has taken over, so this one may not write.
    if not isinstance(e, Exception) or isinstance(e, (sqlite3.Error, MemoryError)) or getattr(e, "errno", None) in WHOLE:
        return False
    # Without its own folder nothing works, whatever the error says.
    own = [c.home, *(path for name in FOLDERS if os.path.lexists(path := c.home / name))]
    return all(os.access(path, os.R_OK | os.W_OK | os.X_OK) for path in own)


def pause(x, state):
    """Count a failed try of this attempt, and say when the next one is. A ticket that got further starts anew."""
    last = x.get("faults", {})
    times = last["times"] + 1 if last.get("state") == state else 1
    return dict(state=state, times=times, again=now() + PAUSES[min(times, len(PAUSES)) - 1])


def until(x):
    """When the pause of this attempt ends. None when it has none, or when it is over."""
    return x["faults"]["again"] if rests(x) and x["faults"]["again"] > now() else None


def rests(x):
    """Whether this attempt gave its place to others after an error. That lasts until it takes one again. One that a process
    works on has a place, whoever started it. An older version goes on with it and leaves the mark."""
    import work

    return x.get("state") == "active" and bool(x.get("faults", {}).get("again")) and not work.alive(x["driver"])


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
    except BaseException as e:
        mine = alone(c, e)
        try:
            c.db.execute("ROLLBACK TO apart")
        except sqlite3.Error:
            # A step in between has saved its work and began anew. What came after that is undone.
            with nullcontext() if mine else suppress(sqlite3.Error):
                c.db.rollback()
            if mine:
                c.lock()
        if not mine:
            raise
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
