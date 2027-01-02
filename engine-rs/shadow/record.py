"""Record calls of Python engine functions while a Python test module runs, for a Rust port to replay.

Usage: python3 -I -B record.py ROOT OUT TESTS [--skip NAME,...] FUNCTION...

ROOT is the repository, OUT an empty directory, TESTS a module under tests/ and each FUNCTION module.name, such as
ticket_voice.schedule. Every call of a FUNCTION with a Context as its first argument that is not inside another
recorded call becomes case N: OUT/N/home is the home as it stood before the call, with the writes of the open
transaction, and line N of OUT/cases.jsonl holds what Rust needs to make the same call and what Python did:

  function, args (the JSON arguments after the Context), request (the Context's), clock and seed (the call runs with a frozen clock and the IDs
  of MW_SHADOW_SEED=seed), http (each signals.http request with its answer: ok, error or raised), result or error or
  raised, and after: every record and event as the same connection sees them after the call.

--skip leaves those folders of the home out of each copy, such as the project's Git repositories when the functions do not
read them: a copy is made for every call. A replay that needs one of them differs.

The suite must pass, or no case counts.
"""
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import time
import unittest
from unittest.mock import patch

root, out, tests, functions = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4:]
skip = {"state.db", "state.db-wal", "state.db-shm", "state.db-journal"}
if functions[:1] == ["--skip"]:
    skip |= set(functions[1].split(","))
    functions = functions[2:]
sys.path[:0] = [str(root / "tests"), str(root / "engine")]

import core  # noqa: E402
import signals  # noqa: E402

suite_module = __import__(tests)
cases = (out / "cases.jsonl").open("w")
state = dict(n=0, inside=False)
uid = core.uid


def plain(v):
    """JSON of a value, with a set as a sorted list (Rust takes sets as slices)."""
    return json.loads(json.dumps(v, default=lambda o: sorted(o) if isinstance(o, (set, frozenset)) else repr(o)))


def rows(db):
    found = dict(records=[[k, i, json.loads(d)] for k, i, d in db.execute("SELECT kind,id,data FROM records ORDER BY kind,id")])
    found["events"] = [list(e[:5]) + [json.loads(e[5]) if e[5] else None] + list(e[6:]) for e in
                       db.execute("SELECT seq,kind,id,actor,at,data,prev,hash FROM events ORDER BY seq")]
    return found


def snapshot(c, to):
    """The home with what this connection sees, open transaction included."""
    shutil.copytree(c.home, to, ignore=lambda d, names: [n for n in names if n in skip] if Path(d) == c.home else [])
    copy = sqlite3.connect(to / "state.db", isolation_level=None)
    # The dump leaves out the schema version. A PRAGMA takes no bound value, and int() leaves
    # nothing but a number to write into it.
    version = int(c.db.execute("PRAGMA user_version").fetchone()[0])
    copy.executescript("\n".join([*c.db.iterdump(), "PRAGMA user_version=%d;" % version]))
    copy.close()
    # The writer's fence lies beside the home, and the test removes it with the home.
    meta = to / "writer.json"
    if meta.exists():
        writer = json.loads(meta.read_text())
        fences = to.parent / ".mw-fences"
        fences.mkdir(mode=0o700, exist_ok=True)
        shutil.copy2(writer["path"], fences / Path(writer["path"]).name)
        meta.write_text(json.dumps(dict(writer, path=str(fences / Path(writer["path"]).name))))


def outcome(f):
    try:
        return dict(ok=plain(f())), None
    except core.Error as e:
        return dict(error=e.code), e
    except Exception as e:
        return dict(raised=type(e).__name__), e


def recorder(name, function):
    def call(c, *args):
        if state["inside"] or not isinstance(c, core.Context):
            return function(c, *args)
        n, seed, clock = state["n"], f"record-{state['n']}", core.now()
        state["n"] += 1
        snapshot(c, out / str(n) / "home")
        made, http, real = [0], [], signals.http

        def seeded():
            made[0] += 1
            return hashlib.sha256(f"{seed}/{made[0]}".encode()).hexdigest()[:32]

        def heard(c, r, path, body=None, key=None, method=None):
            ask = dict(path=path, body=plain(body), key=key, method=method)
            said, e = outcome(lambda: real(c, r, path, body, key, method))
            http.append(dict(ask, **said))
            if e:
                raise e
            return said["ok"]
        uids = [(m, "uid") for m in list(sys.modules.values()) if getattr(m, "uid", None) is uid]
        state["inside"] = True
        try:
            with patch.object(time, "time", lambda: float(clock)), patch.object(signals, "http", heard), \
                    patch.multiple(core, uid=seeded):
                for m, a in uids:
                    setattr(m, a, seeded)
                try:
                    said, e = outcome(lambda: function(c, *args))
                finally:
                    for m, a in uids:
                        setattr(m, a, uid)
            line = dict(n=n, function=name, args=plain(args), clock=clock, seed=seed, request=c.request, http=http,
                        after=rows(c.db), **said)
            cases.write(json.dumps(line) + "\n")
            cases.flush()
        finally:
            state["inside"] = False
        if e:
            raise e
        return said["ok"]
    return call


for spec in functions:
    module, _, attr = spec.partition(".")
    m = __import__(module)
    setattr(m, attr, recorder(spec, getattr(m, attr)))
result = unittest.TextTestRunner(stream=sys.stderr, verbosity=1).run(unittest.defaultTestLoader.loadTestsFromModule(suite_module))
cases.close()
sys.exit(0 if result.wasSuccessful() and state["n"] else 1)
