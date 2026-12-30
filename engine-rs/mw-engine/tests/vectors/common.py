"""Shared helpers for the port-d vector generators: run a Python engine function on a fresh home and
record what it returned or raised, and the records and events it left.

Run a generator with `python3 -I -B engine-rs/mw-engine/tests/vectors/<module>.py`; it rewrites
`<module>.json` next to it. Only fixtures defined in the generators are used.
"""

import json
import os
import pathlib
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "engine"))
CLOCK = 1767000000
os.environ["MW_SHADOW_CLOCK"] = str(CLOCK)
os.environ["MW_SHADOW_SEED"] = "vectors"

import core  # noqa: E402
import hashlib  # noqa: E402

# The shipped engine has no test clock: patch it as engine-rs/shadow/python_entry.py does.
_count = [0]


def _now():
    return int(os.environ["MW_SHADOW_CLOCK"])


def _uid():
    _count[0] += 1
    return hashlib.sha256(f"{os.environ['MW_SHADOW_SEED']}/{_count[0]}".encode()).hexdigest()[:32]


core.now, core.uid = _now, _uid


class Pending(Exception):
    """A call into a module the Rust engine has not ported: Rust returns FALLBACK there."""


def patch(names):
    """Make each `module.function` raise Pending, as `crate::pending` does in Rust."""
    saved = []
    for name in names:
        module, attr = name.rsplit(".", 1)
        mod = __import__(module)

        def raiser(*_args, _name=name, **_kwargs):
            raise Pending(_name)

        saved.append((mod, attr, getattr(mod, attr)))
        setattr(mod, attr, raiser)
    return saved


def unpatch(saved):
    for mod, attr, value in reversed(saved):
        setattr(mod, attr, value)


def encode(value):
    if isinstance(value, (set, frozenset)):
        return sorted((encode(v) for v in value), key=lambda v: json.dumps(v, sort_keys=True))
    if isinstance(value, tuple):
        return [encode(v) for v in value]
    if isinstance(value, list):
        return [encode(v) for v in value]
    if isinstance(value, dict):
        return {k: encode(v) for k, v in value.items()}
    if hasattr(value, "__next__"):
        return [encode(v) for v in value]
    return value


def outcome(run):
    try:
        return {"ok": encode(run())}
    except Pending as e:
        return {"pending": e.args[0]}
    except core.Error as e:
        return {"error": [e.code, "" if e.message == e.code else e.message]}
    except Exception as e:  # noqa: BLE001 - the vectors record any exception type
        return {"raise": type(e).__name__}


def make_home(rows, files=None):
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="mw-vectors-"))
    home = tmp / "home"
    c = core.Context(home, "vectors", init=True)
    for kind, key, data in rows:
        c.db.execute("insert or replace into records values(?,?,?)", (kind, key, core.canonical(data)))
    for rel, spec in (files or {}).items():
        path = home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if spec.get("link"):
            path.symlink_to(spec["link"])
            continue
        path.write_bytes(spec.get("text", "").encode())
        path.chmod(int(spec.get("mode", "600"), 8))
    c.db.execute("delete from events")
    c.instance = c.get("system", "instance")["uuid"]
    return tmp, c


def dump(c):
    records = [list(r) for r in c.db.execute("select rowid,kind,id,data from records order by rowid")]
    events = [list(r) for r in c.db.execute(
        "select kind,id,actor,at,data,prev,hash from events order by seq")]
    return records, events


class Cases:
    def __init__(self, module):
        self.module = module
        self.cases = []

    def add(self, name, fn, args, call, rows=None, files=None, pending=(), **extra):
        """`call(c)` runs the Python function; `rows` (a list, possibly empty) asks for a home."""
        saved = patch(pending)
        case = dict(name=name, fn=fn, args=args, **extra)
        try:
            if rows is None:
                case["expect"] = outcome(lambda: call(None))
            else:
                tmp, c = make_home(rows, files)
                try:
                    case["records"], _ = dump(c)
                    case["files"] = files or {}
                    case["expect"] = outcome(lambda: call(c))
                    case["after"], case["events"] = dump(c)
                finally:
                    c.close()
                    shutil.rmtree(tmp)
        finally:
            unpatch(saved)
        self.cases.append(case)

    def write(self):
        path = pathlib.Path(__file__).with_name(self.module + ".json")
        text = json.dumps(dict(module=self.module, clock=CLOCK, cases=self.cases), indent=1,
                          sort_keys=False, ensure_ascii=True)
        path.write_text(text + "\n")
        print(f"{path.name}: {len(self.cases)} cases")
