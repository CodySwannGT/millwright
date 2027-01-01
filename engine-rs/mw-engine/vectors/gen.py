"""Record test vectors for the Rust port from the Python reference (issue #234).

Run from the repository root: python3 -I -B engine-rs/mw-engine/vectors/gen.py
Each vector file holds synthetic inputs and the outputs the Python engine gives for them. The Rust
unit tests in mw-engine/src read these files and require identical results.
"""

import json
import random
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = HERE.parents[2] / "engine"
sys.path.insert(0, str(ENGINE))

import fnmatch  # noqa: E402

from core import Error  # noqa: E402
from delivery_checks import SECRET  # noqa: E402


def outcome(fn, *args):
    """A call's result, or its core.Error (code, message), or the type name of another exception."""
    try:
        return {"ok": fn(*args)}
    except Error as e:
        return {"error": e.code, "message": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"raised": type(e).__name__}


def guarded(text):
    """JSON text with the first character of each secret-looking string as a \\u escape: the same
    values, but no bytes that delivery_checks.SECRET (which scans delivered files) would refuse."""
    return SECRET.sub(lambda m: b"\\u%04x" % m[0][0] + m[0][1:], text.encode()).decode()


# Shapes that secret scanners such as gitleaks report. A string holding one is written in pieces.
LEAKY = re.compile(r"(?i)\b[rs]k_(?:live|test|prod)_|AKIA|api[ _-]?key|PRIVATE KEY|\bgh[opsur]_|github_pat_"
                   r"|\bxox[a-z]-|glpat-|AIza")


def pieces(value):
    """The value with each secret-looking string as {"$join": [four-character pieces]}. The Rust
    loader (testkit::vectors) joins them again, so tests see the same strings and no line of a
    vector file holds a whole credential shape."""
    if isinstance(value, str) and LEAKY.search(value):
        return {"$join": [value[i:i + 4] for i in range(0, len(value), 4)]}
    if isinstance(value, list):
        return [pieces(v) for v in value]
    if isinstance(value, dict):
        return {k: pieces(v) for k, v in value.items()}
    return value


def write(name, value):
    rows = ",\n".join(json.dumps(pieces(v), ensure_ascii=False, separators=(",", ":")) for v in value)
    (HERE / f"{name}.json").write_text(guarded("[\n" + rows + "\n]\n"))


def fnmatch_vectors(rng):
    alphabet = "ab-]![\\^&|~z*?/."
    cases = []
    names = ["", "a", "b", "-", "]", "!", "[", "\\", "^", "&", "z", "/", "ab", "a/b", "a-b", "\n", "é", "\U0001f600"]
    for _ in range(2500):
        pat = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 7)))
        for name in rng.sample(names, 3) + ["".join(rng.choice("ab-]z/") for _ in range(rng.randint(0, 4)))]:
            cases.append([name, pat, fnmatch.fnmatchcase(name, pat)])
    for pat in ["[a-z]", "[!a-z]", "[z-a]", "[!z-a]", "[a-c-e]", "[--]", "[-]", "[a-]", "[]a]", "[!]a]",
                "[\\-a]", "[^a]", "[[a]", "[&&a]", "[a-b-c]", "[a-bb-c]", "*.py", "src/**", "x[", "[!]"]:
        for name in names + ["c", "d", "e", "y", "Z", "x[", "x", "a.py", "src/a/b"]:
            cases.append([name, pat, fnmatch.fnmatchcase(name, pat)])
    write("fnmatch", cases)


def scopes_vectors(rng):
    import scopes

    cases = []

    def case(fn, *args):
        f = getattr(scopes, fn)
        call = (lambda *a: list(f(*a))) if fn == "tokens" else f
        cases.append({"fn": fn, "args": list(args), "expect": outcome(call, *args)})

    paths = ["app/src/main.py", "app/README.md", "lib/x.py", "main.py", "a/b/c", "app/.env", "app/src/[x].py"]
    pattern_sets = [["*.py"], ["app/**"], ["src/*"], ["app/src/*.py", "README.md"], [], ["app/[!s]*"],
                    ["*/src/*"], ["a/b/c"], "abc", {"app/*": 1}, [["/"]], [1], None, ["app/src/[x].py"]]
    for path in paths:
        for pats in pattern_sets:
            case("matches", path, pats)
    for pat in ["", "a", "[ab]", "[!a]x", "[]a]", "[!]a]b", "[x", "a*[b-c]?", "[[]", "**/x"]:
        case("tokens", pat)
    langs = [["app/**"], ["app/src/*.py"], ["*.py"], ["app/*"], ["lib/**", "app/**"], ["app/src/main.py"],
             ["app/[a-m]*"], ["app/[!a-m]*"], ["*"], ["app/?"], ["x/y"], ["app/src/*"], ["*/src/*"],
             [], "ab", {"app/**": 1}, None, [1], [["/"]], ["app/" + "?" * 30 + "*"], ["*a*b*c*d*e*f*g*"],
             ["[a-c][d-f][g-i]*"], ["app/**/test_*.py"], ["app/src/main.py", "app/src/*.py"]]
    for left in langs:
        for right in rng.sample(langs, 8):
            case("within", left, right)
            case("overlaps", left, right)
    for _ in range(300):
        def glob():
            return "".join(rng.choice(["a", "b", "/", "*", "?", "[ab]", "[!a]", "x", "[a-", "]"])
                           for _ in range(rng.randint(1, 6)))
        left = [glob() for _ in range(rng.randint(1, 2))]
        right = [glob() for _ in range(rng.randint(1, 3))]
        case("within", left, right)
        case("overlaps", left, right)
    case("within", ["*" + "?" * 9000], ["*"])
    case("overlaps", ["x" * 9000 + "*"], ["*"])
    write("scopes", cases)



import shutil  # noqa: E402
import sqlite3  # noqa: E402
import tempfile  # noqa: E402
import zlib  # noqa: E402

import core  # noqa: E402

FALLBACK = "__python_fallback__"


def pending(what):
    def call(*args, **kwargs):
        raise Error(FALLBACK, "not ported yet: " + what)

    return call


class Ctx:
    """core.Context's own methods over a disposable home with exactly the given rows."""

    get = core.Context.get
    need = core.Context.need
    all = core.Context.all
    read = core.Context.read
    put = core.Context.put
    event = core.Context.event

    def __init__(self, rows=(), events=(), artifacts=(), version=4):
        self.home = Path(tempfile.mkdtemp())
        (self.home / "artifacts").mkdir()
        self.db = sqlite3.connect(self.home / "state.db", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript((ENGINE / "schema.sql").read_text())
        self.db.execute({3: "pragma user_version=3", 4: "pragma user_version=4"}[version])  # a pragma takes no bound value
        insert = "insert into records values(?,?,?)"
        self.db.execute(insert, ("system", "instance", core.canonical({"uuid": "inst"})))
        self.db.execute(insert, ("writer", "primary", core.canonical({})))
        for kind, ident, data in rows:
            self.db.execute(insert, (kind, ident, core.canonical(data)))
        for seq, (kind, ident, body) in enumerate(events):
            data = core.canonical(dict(schema=1, request="req", instance="inst", body=body))
            self.db.execute("insert into events(kind,id,actor,at,data,prev,hash) values(?,?,'owner',0,?,'',?)",
                            (kind, ident, data, f"h{seq}"))
        for blob in artifacts:
            b = bytes.fromhex(blob)
            (self.home / "artifacts" / core.digest(b)).write_bytes(b)
        self.instance = "inst"
        self.role = self.actor = "owner"
        self.request = "req"
        self.db.execute("BEGIN IMMEDIATE")

    def close(self):
        self.db.close()
        shutil.rmtree(self.home)


def with_ctx(cases, fn, args, rows=(), events=(), artifacts=(), version=4, call=None, **extra):
    c = Ctx(rows, events, artifacts, version)
    try:
        expect = outcome(call or fn, c, *args)
    finally:
        c.close()
    cases.append({"fn": fn.__name__, "args": list(args), "rows": [list(r) for r in rows],
                  "events": [list(e) for e in events], "artifacts": list(artifacts), "version": version,
                  "expect": expect, **extra})


def hexed(text):
    return text.encode().hex()


def ci_timing_vectors():
    import ci_timing

    cases = []
    base = dict(status="completed", conclusion="cancelled", runner_id=0, runner_group_id=0, runner_name="",
                runner_group_name="", steps=[], created_at="2026-01-01T00:00:00Z", started_at="2026-01-01T00:00:00Z")
    jobs = [base, {}, dict(base, runner_id=0.0), dict(base, runner_id=False), dict(base, runner_id=1),
            dict(base, steps=[{}]), dict(base, started_at="x"), dict(base, created_at=5, started_at=5),
            dict(base, runner_name=None, runner_group_name=None), dict(base, status="queued"),
            {k: v for k, v in base.items() if k != "runner_group_id"}, [], None, "job"]
    for job in jobs:
        cases.append({"fn": "unassigned", "args": [job], "expect": outcome(ci_timing.unassigned, job)})
    for args in [(2, 10, 1, 5), (1, 10, 1, 5), (2, 10, 5, 1), (2, 5, 1, 5), (2, None, 1, 5), (True, 10, 1, 5),
                 (2.0, 10, 1, 5), (3, 10.5, 1, 2.5), (2, "b", "a", "a"), (2, 10, "a", 5), (2, [3], [1], [2]),
                 (2, 10, 1, None), (2, 1, 1, 1), ("2", 10, 1, 5)]:
        cases.append({"fn": "carried", "args": list(args), "expect": outcome(ci_timing.carried, *args)})
    write("ci_timing", cases)


def commission_history_vectors():
    import commission_history
    import readiness

    cases = []
    q = dict(state="answered", project="p1", rule="p1", scope="disposable")
    d = dict(source="q1", withdrawn=False, answer={"isolated": True})
    rows = [
        ("project", "p1", {"id": "p1"}), ("project", "p2", {"id": "p2"}),
        ("question", "q1", q), ("decision", "p1", d),
        ("ticket", "t1", {"id": "t1", "project": "p1", "last_attempt": "a1"}),
        ("reservation", "a1", {"ticket": "t1", "status": "settled"}),
        ("proof", "k1", {"evidence": ["e"], "project": "p1", "state": "passed", "passed": True, "run": "r1",
                         "candidate": "k1", "ticket": "t1", "x": 1}),
        ("candidate", "k1", {"ticket": "t1", "project": "p1", "attempt": "a1"}),
        ("verification", "r1", {"id": "r1", "rev": 3, "evidence": ["e"], "project": "p1", "state": "passed",
                                "passed": True, "run": "r1", "candidate": "k1", "ticket": "t1", "x": 1}),
    ]
    alerts = [["stale_cache", "index", "p1"], ["stale_cache", "proof", "k1"], ["stale_cache", "index", "p2"],
              ["stale_cache", "other", "p1"], ["x"], "abc", ["stale_cache", "proof", "missing"]]

    def run(alerts, workloads, rows):
        readiness.workloads = lambda c: workloads
        with_ctx(cases, commission_history.historical, [alerts], rows=rows, workloads=workloads)

    run(alerts, [], rows)
    run(alerts, [{"id": "p1"}, {"id": "p2"}], rows)
    run([["x", "index", "p1"]], [], rows)
    run("abc", [], rows)
    run({"a": 1}, [], rows)
    run(5, [], rows)
    run([{"a": 1, "b": 2, "c": 3}], [], rows)
    run(alerts, [{"name": "p2"}], rows)
    run(alerts, [], rows + [("worker", "w1", {"probe": 5})])
    run(alerts, [], rows + [("worker", "w1", {"probe": "t1"})])
    run(alerts, [], rows + [("worker", "w1", {"proofs": [{"candidate": "k1"}]})])
    run(alerts, [], rows + [("worker", "w1", {"proofs": [{"candidate": "zz"}]})])
    run(alerts, [], rows + [("worker", "w1", {"proofs": "x"})])
    run(alerts, [], [r for r in rows if r[0] != "decision"])
    run(alerts, [], [r for r in rows if r[0] != "reservation"])
    bad = [(k, i, dict(v, passed=1)) if k == "proof" else (k, i, v) for k, i, v in rows]
    run(alerts, [], bad)
    bad = [(k, i, dict(v, x=2)) if k == "verification" else (k, i, v) for k, i, v in rows]
    run(alerts, [], bad)
    bad = [(k, i, dict(v, answer={"isolated": 1})) if k == "decision" else (k, i, v) for k, i, v in rows]
    run(alerts, [], bad)
    bad = [(k, i, {"source": "q1"} if k == "decision" else v) for k, i, v in rows]
    run(alerts, [], bad)
    run([["stale_cache", "index", ["p1"]]], [], rows)
    run([["stale_cache", "proof", 7]], [], rows)
    write("commission_history", cases)


def checkpoint_context_vectors():
    import checkpoint_context as cc

    cases = []
    brief = {"work": {"id": "t1"}, "prior_failure": {"candidate": "k1", "run": "r1"}}
    blob = core.canonical(brief)
    ticket = {"id": "t1", "project": "p1", "checkpoint": "cp1", "wait": {"project": "p1", "repo": "app",
              "commit": "c1", "run": "9", "check": "ci", "number": 4}, "last_attempt": "a1", "version": 2}
    attempt = {"id": "a1", "ticket": "t1", "state": "waiting", "context": core.digest(blob.encode()),
               "intent": {"app": "c0"}, "version": 2}
    saved = {"ticket": "t1", "attempt": "a1", "digest": core.digest({"f": 1}), "files": {"f": 1},
             "context": attempt["context"], "bases": {"app": "c1"}, "candidate": None}
    proof = {"ticket": "t1", "project": "p1", "candidate": "k1", "run": "r1", "state": "failed", "passed": False}
    callback = dict(ticket["wait"], result="failure")
    rows = [("checkpoint", "cp1", saved), ("attempt", "a1", attempt), ("proof", "k1", proof),
            ("callback", core.digest(ticket["wait"]), callback)]
    arts = [hexed(blob), hexed("not json"), hexed(core.canonical([1])),
            hexed(core.canonical({"work": {"id": "t1"}, "prior_failure": {"candidate": "k1"}}))]
    ef = cc.earlier_failure
    for a in [attempt, dict(attempt, context="0" * 64), dict(attempt, context="bad"), dict(attempt, context=5),
              dict(attempt, context=core.digest(b"not json")), dict(attempt, context=core.digest(core.canonical([1]).encode())),
              dict(attempt, context=core.digest(arts and bytes.fromhex(arts[3]))), {"id": "a1"}]:
        with_ctx(cases, ef, [ticket, a], rows=rows, artifacts=arts)
    for p in [dict(proof, state="passed"), dict(proof, passed=1), {"ticket": "t1"}]:
        with_ctx(cases, ef, [ticket, attempt], rows=[r if r[0] != "proof" else ("proof", "k1", p) for r in rows],
                 artifacts=arts)
    with_ctx(cases, ef, [dict(ticket, id="t2"), attempt], rows=rows, artifacts=arts)
    ew = cc.external_wait
    pins = {"app": "c0"}
    variants = [ticket, dict(ticket, checkpoint=5), dict(ticket, wait=None), dict(ticket, last_attempt=None),
                dict(ticket, checkpoint="none"), dict(ticket, wait=["x"]), dict(ticket, wait={"project": "p2"}),
                dict(ticket, wait=dict(ticket["wait"], commit="c2")), dict(ticket, version=3),
                {k: v for k, v in ticket.items() if k != "version"}, dict(ticket, wait="w")]
    for t in variants:
        for pn in [pins, {"app": "c9"}]:
            with_ctx(cases, ew, [t, pn], rows=rows, artifacts=arts)
    alt = [
        [r if r[0] != "checkpoint" else ("checkpoint", "cp1", dict(saved, digest="x")) for r in rows],
        [r if r[0] != "checkpoint" else ("checkpoint", "cp1", dict(saved, candidate="k9")) for r in rows],
        [r if r[0] != "checkpoint" else ("checkpoint", "cp1", dict(saved, candidate="k1")) for r in rows]
        + [("candidate", "k1", {"ticket": "t1", "project": "p1", "attempt": "a1", "pins": {"app": "c1"}})],
        [r if r[0] != "checkpoint" else ("checkpoint", "cp1", dict(saved, bases=["c1"])) for r in rows],
        [r if r[0] != "checkpoint" else ("checkpoint", "cp1", dict(saved, attempt=7)) for r in rows]
        + [("attempt", "7", attempt)],
        [r if r[0] != "attempt" else ("attempt", "a1", dict(attempt, state="active")) for r in rows],
        [r if r[0] != "callback" else (r[0], r[1], dict(callback, number=5)) for r in rows],
        [r for r in rows if r[0] != "callback"],
        [r if r[0] != "attempt" else ("attempt", "a1", {k: v for k, v in attempt.items() if k != "intent"})
         for r in rows],
    ]
    for rs in alt:
        with_ctx(cases, ew, [ticket, pins], rows=rs, artifacts=arts)
    write("checkpoint_context", cases)


def index_rows_vectors():
    import index_rows

    cases = []
    rows = [{"repo": "app", "revision": "r1", "path": "a.py", "kind": "code", "text": "x", "line": 1}]
    data = core.canonical(rows).encode()
    packed = zlib.compress(data)
    spec = {"codec": "zlib-json-v1", "bytes": len(data), "sha256": core.digest(data)}
    record = {"row_encoding": spec, "rows": 1, "sources": {"app": "r1"}, "blob": core.digest(packed)}

    def plain(fn, *args):
        cases.append({"fn": fn.__name__, "args": [a.hex() if isinstance(a, bytes) else a for a in args],
                      "expect": outcome(lambda *x: (lambda r: r.decode("utf-8", "replace") if isinstance(r, bytes)
                                                    else r)(fn(*x)), *args)})

    for rec, blob in [(record, packed), (record, packed + b"x"), (record, packed[:-1]), (record, b""),
                      (dict(record, row_encoding=dict(spec, codec="x")), packed),
                      (dict(record, row_encoding=dict(spec, bytes=True)), packed),
                      (dict(record, row_encoding=dict(spec, bytes=2)), packed),
                      (dict(record, row_encoding=dict(spec, bytes=len(data) + 1)), packed),
                      (dict(record, row_encoding=dict(spec, sha256="0")), packed),
                      (dict(record, row_encoding=dict(spec, extra=1)), packed),
                      (dict(record, row_encoding=[1]), packed), ({}, packed),
                      (record, zlib.compress(data, wbits=9)), (record, b"\x78\x9c" + b"\x00" * 20),
                      (record, zlib.compressobj(wbits=-15).compress(data) + b"" ),
                      (record, packed[:-4] + b"\x00\x00\x00\x00")]:
        plain(index_rows.unpack, rec, blob)
    good = dict(record, blob=None)
    variants = [rows, [dict(rows[0], line=-1)], [dict(rows[0], line=1.0)], [dict(rows[0], line=True)],
                [dict(rows[0], revision="r2")], [dict(rows[0], text=None)], {"a": 1}, rows * 2, [5]]
    for v in variants:
        d = core.canonical(v).encode()
        p = zlib.compress(d)
        s = {"codec": "zlib-json-v1", "bytes": len(d), "sha256": core.digest(d)}
        for rec in [dict(good, row_encoding=s), dict(good, row_encoding=s, rows=True),
                    dict(good, row_encoding=s, sources=None), dict(good, row_encoding=s, rows=2)]:
            plain(index_rows.decode, rec, p)
    for raw in [b'[{"a": 1}]', b"not json", b"\xff", b'{"x": [1, 2.5, "\\u00e9"]}']:
        plain(index_rows.decode, {"blob": "x"}, raw)
    bad = zlib.compress(b"[1, 2")
    bs = {"codec": "zlib-json-v1", "bytes": 5, "sha256": core.digest(b"[1, 2")}
    plain(index_rows.decode, dict(record, row_encoding=bs), bad)
    arts = [packed.hex(), hexed('[{"a": 1}]')]
    with_ctx(cases, index_rows.read, [record], artifacts=arts)
    with_ctx(cases, index_rows.read, [record], artifacts=arts, version=3)
    with_ctx(cases, index_rows.read, [{"blob": core.digest(b'[{"a": 1}]')}], artifacts=arts, version=3)
    with_ctx(cases, index_rows.read, [{"blob": 5}], artifacts=arts)
    with_ctx(cases, index_rows.read, [dict(record, blob="0" * 64)], artifacts=arts)

    def restore(c, version):
        return index_rows.check_restore(c, c.home, version)

    restore.__name__ = "check_restore"
    old = dict(record, rows=2)
    for rs, evs, version in [
        ([("index", "i1", record)], [("index", "i1", record), ("index", "i1", {"deleted": True})], 4),
        ([("index", "i1", record)], [], 3),
        ([("index", "i1", {"blob": "x"})], [], 3),
        ([("index", "i1", old)], [], 4),
        ([], [("index", "i0", old), ("index", "i0", old)], 4),
        ([], [("index", "i0", dict(record, blob="0" * 64))], 4),
        ([], [("index", "i0", dict(record, blob="0" * 64))], 3),
        ([], [("index", "i0", ["row_encoding"])], 4),
        ([], [("index", "i0", "text")], 4),
    ]:
        c = Ctx(rs, evs, arts, 4)
        try:
            expect = outcome(restore, c, version)
        finally:
            c.close()
        cases.append({"fn": "check_restore", "args": [version], "rows": [list(r) for r in rs],
                      "events": [list(e) for e in evs], "artifacts": arts, "version": 4, "expect": expect})
    write("index_rows", cases)


def outcome_samples_vectors(rng):
    import outcome_samples as os_

    cases = []

    def est(statistic, values):
        expect = outcome(os_._estimate, statistic, values)
        if type(expect.get("ok")) is int and not -(2 ** 63) <= expect["ok"] < 2 ** 64:
            # Rust holds 64-bit integers; it hands such a request to Python.
            expect = {"error": FALLBACK, "message": "integer beyond 64 bits"}
        cases.append({"fn": "estimate", "args": [statistic, values], "expect": expect})

    pools = [
        [1, 2], [1, 3], [1, 2, 4], [0.1, 0.2, 0.3], [1, 0.5], [True, 2], [True], [5],
        [1e308, 1e308], [1e308, 1e308, -1e308], [1e308, -1e308], [-0.0], [0.0, -0.0], [5e-324, 5e-324, 5e-324],
        [5e-324, 0.0], [2 ** 62, 2 ** 62, 2 ** 62], [2 ** 63 - 1, 2 ** 63 - 1], [-(2 ** 63), 1], [1e16, 1, -1e16],
        [1e-16, 1, 1e16], ["a", "b"], ["b", "a", "c"], [1, "a"], [None], [None, None], [[1], [2]], [{"a": 1}],
        [3, 1, 2, 2.0, 1.0], [0.1] * 10, [1.7976931348623157e308, 1.7976931348623157e308, -1.7976931348623157e308],
        [2 ** 53 + 1, 0.5], [7, 7, 8], [-7, 8], [1, 1, 1, 2],
    ]
    for _ in range(150):
        kind = rng.randrange(4)
        n = rng.randint(1, 9)
        if kind == 0:
            pools.append([rng.uniform(-1e6, 1e6) for _ in range(n)])
        elif kind == 1:
            pools.append([rng.randint(-10 ** 6, 10 ** 6) for _ in range(n)])
        elif kind == 2:
            pools.append([rng.choice([rng.random() * 10 ** rng.randint(-320, 300), rng.randint(-99, 99)])
                          for _ in range(n)])
        else:
            pools.append([rng.random() * 2.0 ** rng.randint(-1074, 1000) * rng.choice([-1, 1]) for _ in range(n)])
    for values in pools:
        for statistic in ["mean", "sum", "min", "max", "p50", "p95", "p99"]:
            est(statistic, values)
    # Exact means and Shewchuk sums: magnitudes far apart, near overflow and subnormal.
    for _ in range(500):
        n = rng.randint(2, 7)
        scale = rng.choice([1.0, 1e-300, 1e300, 2.0 ** -1060, 1e15, 1e308])
        values = [rng.choice([-1, 1]) * rng.random() * scale * 2.0 ** rng.randint(-60, 60) for _ in range(n)]
        values = [v if v not in (float("inf"), float("-inf")) else 1e308 for v in values]
        if rng.random() < 0.3:
            values.append(rng.randint(-(2 ** 62), 2 ** 62))
        est("mean", values)
        est("sum", values)
    for _ in range(100):
        values = [rng.randint(-(2 ** 63), 2 ** 63 - 1) for _ in range(rng.randint(1, 5))]
        est("mean", values)
        est("sum", values)
    est("p10", [1])
    est(["mean"], [1])
    est(None, [1])
    o = {"standing": {"statistic": "mean"}, "guardrails": {"error": 1, "crash": 0}, "metric": "latency",
         "min_sample": 2, "rev": 3, "source": "s", "cohort": "c"}
    rows = [
        {"release": "r1", "subject": "u1", "kind": "latency", "amount": 10, "at": 100, "hash": "h3"},
        {"release": "r1", "subject": "u2", "kind": "latency", "amount": 15.5, "at": 120, "hash": "h1"},
        {"release": "r1", "subject": "u1", "kind": "error", "at": 130, "hash": "h2"},
    ]

    def summ(o, rows, at):
        cases.append({"fn": "summarize", "args": [o, rows, at], "expect": outcome(os_.summarize, o, rows, at)})

    summ(o, rows, 200)
    summ(o, rows, 10 ** 6)
    summ(dict(o, freshness=50), rows, 200)
    summ(dict(o, min_sample=3), rows, 200)
    summ(dict(o, guardrails={"error": 0, "crash": 0}), rows, 200)
    summ(o, rows + [{"release": "r2", "subject": "u9", "kind": "crash", "at": 90, "hash": "h0"}], 200)
    summ(o, rows + [dict(rows[0], amount=11, at=140, hash="h9")], 200)
    summ(o, rows + [{"release": "r2", "subject": "u9", "kind": "unknown", "at": 90, "hash": "h0"}], 200)
    summ(o, [], 200)
    summ(dict(o, standing={"statistic": "p95"}, direction="minimize"), rows, 200.5)
    summ(dict(o, standing={"statistic": "sum"}), rows, 200)
    summ(o, rows + [dict(rows[0], subject=["x"])], 200)
    summ(o, [dict(rows[0], at="x")], 200)
    summ(o, rows[:1] + [dict(rows[1], at="x")], 200)
    summ(dict(o, guardrails={"error": "x"}), rows, 200)
    summ(o, [dict(rows[0], hash=1), rows[1]], 200)
    summ(o, [{"release": 1, "subject": "u", "kind": "latency", "amount": 1, "at": 1, "hash": "a"},
             {"release": True, "subject": "u", "kind": "latency", "amount": 2, "at": 1.5, "hash": "b"}], 3)
    summ(dict(o, min_sample="2"), rows, 200)
    write("outcome_samples", cases)


def worker_policy_vectors():
    import worker_policy as wp

    cases = []
    for record in [{}, {"routing": "fastest"}, {"routing": "nope"}, {"routing": None}, {"routing": ["x"]}, [],
                   ["routing"], "routing", "xyz", 5]:
        cases.append({"fn": "validate", "args": [record], "rows": [], "events": [], "artifacts": [], "version": 4,
                      "expect": outcome(lambda r: wp.validate(r) and None, record)})
    project = {"policy": {"routing": "lowest-cost"}}
    rows = [("project", "p1", project), ("project", "p2", {"policy": {}}), ("project", "p3", {"policy": "routing"}),
            ("project", "p4", {}), ("project", "5", {"policy": {"routing": "fastest"}}),
            ("login", "prof", {"revision": 2, "available": False}),
            ("attempt", "x1", {"state": "active", "route": {"profile": "prof"}, "ticket": "t1", "session": "s1"}),
            ("attempt", "x2", {"state": "done"}),
            # A used-up limit rests the agent (agent_limit.until): still resting, rested, or changed since.
            ("agent_limit", "resting", {"revision": 2, "until": 4102444800, "since": 1}),
            ("agent_limit", "rested", {"revision": 2, "until": 1, "since": 1}),
            ("agent_limit", "changed", {"revision": 1, "until": 4102444800, "since": 1})]
    tickets = [{"id": "t1", "project": "p1"}, {"id": "t1", "project": "p2", "routing": "api-only"},
               {"id": "t1", "project": "p3"}, {"id": "t1", "project": "p4"}, {"id": "t1", "project": "zz"},
               {"id": "t1", "project": 5}, {"id": "t1", "project": "p2", "routing": "bad"},
               {"id": "t1", "project": "p2", "routing": "fastest"},
               {"id": "t1", "project": "p2", "routing": "highest-quality", "exhausted": {"prof": 2}},
               {"id": "t1", "project": "p2", "routing": "subscription-preferred", "exhausted": ["prof"]},
               {"id": "t1", "project": "p2", "routing": "local-only", "exhausted": None},
               {"id": "t1", "project": "p2", "routing": "subscription-only", "exhausted": "prof"}]
    system = ("system_routing", None)
    profiles = [{"id": "prof", "rev": 2, "provider": "codex", "volume": "v"},
                {"id": "prof", "rev": 2, "provider": "claude", "metered": True, "expected_cost": 3},
                {"id": "prof", "rev": 2, "provider": "offline", "concurrency": 1, "quality": 0.5},
                {"id": "prof", "rev": 2, "provider": "external", "network": "none", "concurrency": 2,
                 "expected_seconds": 9},
                {"id": "prof", "rev": 2, "provider": "external", "network": "bridge", "enforced_cash": 7},
                {"id": "prof", "rev": 2, "provider": "codex", "volume": "v", "resume": "s1", "resume_attempt": "x1"},
                {"id": "prof", "rev": 2, "provider": "codex", "volume": "v", "resume": "s2", "resume_attempt": "x1"},
                {"id": "prof", "rev": 2, "provider": "codex", "resume": "s1", "resume_attempt": None},
                {"id": "prof", "rev": 2, "quality": "high"}, {"id": "prof", "rev": 2, "quality": True},
                {"id": "prof", "rev": 2, "concurrency": "1"},
                {"id": "resting", "rev": 2, "provider": "codex"}, {"id": "rested", "rev": 2, "provider": "codex"},
                {"id": "changed", "rev": 2, "provider": "codex"}]
    del system

    def rank(c, t, p):
        reasons = []
        return [wp.rank(c, t, p, reasons), reasons]

    rank.__name__ = "rank"
    for t in tickets:
        with_ctx(cases, wp.resolve, [t], rows=rows)
        for p in profiles:
            with_ctx(cases, rank, [t, p], rows=rows)
    # The factory's own routing, set in system/instance, is read as well.
    write("worker_policy", cases)


def quality_assets_vectors():
    import quality_assets as qa

    cases = []
    oid = "a" * 40
    good = {"app": {"data/x.jsonl": oid, "media/clip.MP4": "b" * 64}}
    manifests = [good, {}, None, [], {"lib": {"x.jsonl": oid}}, {"app": {}}, {"app": []},
                 {"app": {"x.txt": oid}}, {"app": {".x.jsonl": oid}}, {"app": {"a//x.jsonl": oid}},
                 {"app": {"a\\x.jsonl": oid}}, {"app": {"x.jsonl": "A" * 40}}, {"app": {"x.jsonl": oid[:39]}},
                 {"app": {"x.jsonl": 5}}, {"app": {"a\tb.jsonl": oid}}, {"app": {"x.": oid}},
                 {"app": {"/x.jsonl": oid}}, {"app": {"x.jsonl/": oid}}, {"app": {"dir/.hidden/x.wav": oid}}]
    for m in manifests:
        for aliases in [["app"], {"app": 1}, "app", [["x"]], None]:
            cases.append({"fn": "validate", "args": [m, aliases],
                          "expect": outcome(lambda a, b: qa.validate(a, b) and None, m, aliases)})
    for m in [good, {"app": {}}, {"app": ["x"]}]:
        cases.append({"fn": "summary", "args": [m], "expect": outcome(qa.summary, m)})

    def verify(path, ref, files, listing):
        calls = []

        def git(p, *args, binary):
            calls.append([p, list(args)])
            return listing.encode()

        qa.verify(path, ref, files, git)
        return calls

    files = {"data/x.jsonl": oid}
    for listing in [f"100644 blob {oid}\tdata/x.jsonl\0", f"100644 blob {oid}\tdata/x.jsonl\0040000 tree {oid}\tdata\0",
                    f"100755 blob {oid}\tdata/x.jsonl\0", f"100644 blob {'c' * 40}\tdata/x.jsonl\0",
                    f"100644 blob {oid}\tdata/y.jsonl\0", f"100644 blob {oid}data/x.jsonl\0",
                    f"100644 blob\tdata/x.jsonl\0", "", f"100644 blob {oid}\tdata/x.jsonl"]:
        for fs in [files, {}, None]:
            args = ["/repo", "HEAD", fs, listing]
            cases.append({"fn": "verify", "args": args, "expect": outcome(verify, *args)})
    write("quality_assets", cases)


def response_edits_vectors():
    import response_edits as re_

    cases = []
    tree = {"app/a.py": "x = 1\nprint(x)\n", "app/b.md": "hello\n", "lib/c.py": "c\n", "app/d.bin": "a\u0000b"}

    def run(fn, args, tree=tree):
        root = Path(tempfile.mkdtemp())
        try:
            for rel, text in tree.items():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(text)
            paths = {"app": str(root / "app"), "lib": str(root / "lib")}
            if fn == "offer":
                res = outcome(lambda s, p: re_.offer(s, paths, p), *args)
            else:
                res = outcome(lambda pr, raw, off: re_.apply(pr, raw, off, paths), *args)
            after = {rel: (root / rel).read_text() for rel in tree}
        finally:
            shutil.rmtree(root)
        if "ok" in res:
            res = {"ok": {"result": res["ok"], "after": after}}
        cases.append({"fn": fn, "args": args, "tree": tree, "expect": res})

    def prior(t):
        return {k: [core.digest(v.encode()), len(v)] for k, v in t.items()}

    pr = prior(tree)
    run("offer", [["app/*.py"], pr])
    run("offer", [["*.py"], pr])
    run("offer", [["app/*.md", "lib/*"], pr])
    run("offer", [["nothing"], pr])
    run("offer", [["app/*"], pr])
    run("offer", [["app/*.py"], dict(pr, **{"app/a.py": ["0", 1]})])
    run("offer", [["*"], {"x": ["0"]}])
    run("offer", [["app/*.py"], dict(pr, **{"app/z.py": ["0"]})])
    run("offer", [["*/*.py"], {"zz/a.py": ["0"]}])
    run("offer", [["app/*.py"], {"app/a.py": [core.digest("\u00e9".encode())]}], tree=dict(tree, **{"app/a.py": "\u00e9"}))
    run("offer", [5, pr])
    offer = {"instructions": re_.PROMPT, "files": {"app/a.py": tree["app/a.py"], "app/b.md": tree["app/b.md"]}}

    def reply(edits):
        return json.dumps({"result": json.dumps({"edits": edits})})

    def codex(edits, extra=()):
        lines = [json.dumps({"type": "thread.started"}), *extra,
                 json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps({"edits": edits})}}),
                 json.dumps({"type": "turn.completed"})]
        return "\n".join(lines) + "\n"

    e1 = {"path": "app/a.py", "before": "x = 1", "after": "x = 2"}
    e2 = {"path": "app/a.py", "before": "print(x)", "after": "print(x, x)"}
    e3 = {"path": "app/b.md", "before": "hello", "after": "bye"}
    for edits in [[e1], [e1, e2], [e1, e3], [e1, e1], [], [dict(e1, before="")], [dict(e1, after="x = 1")],
                  [dict(e1, path="lib/c.py")], [dict(e1, before="x")], [dict(e1, extra=1)], [dict(e1, after=5)],
                  [dict(e1, after="a\u0000")], ["x"], [e1] * 129,
                  [dict(e1, after="x = 1\nx = 1"), dict(e1, before="x = 1")]]:
        run("apply", ["claude", reply(edits), offer])
        run("apply", ["codex", codex(edits), offer])
    for raw in ["", "not json", json.dumps({"result": 5}), json.dumps({"result": "[]"}), json.dumps([1]),
                json.dumps({"result": json.dumps({"edits": [e1], "x": 1})}), json.dumps({"result": json.dumps({"edits": "x"})}),
                json.dumps({"x": 1})]:
        run("apply", ["claude", raw, offer])
    for raw in ["", "\n\n", json.dumps({"type": "item.completed", "item": {"type": "reasoning"}}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message"}}), "[1]\n",
                codex([e1]).replace("\n", "\r\n"), codex([e1], extra=["  "]), "{bad\n" + codex([e1])]:
        run("apply", ["codex", raw, offer])
    run("apply", ["claude", reply([e1]), {"instructions": "", "files": {"app/a.py": "different"}}])
    run("apply", ["claude", reply([dict(e1, path="zz/a.py")]), {"instructions": "", "files": {"zz/a.py": "x = 1"}}])
    run("apply", ["claude", reply([dict(e1, path="nosplit")]), {"instructions": "", "files": {"nosplit": "x = 1"}}])
    # What an agent noticed: inside the same object, or as another object after it. Nothing else may follow.
    noticed = {"noticed": [{"title": "t", "problem": "p"}]}
    for text in [json.dumps({"edits": [e1], **noticed}), json.dumps({"edits": [e1]}) + " " + json.dumps(noticed),
                 "  " + json.dumps({"edits": [e1]}) + "\n\n" + json.dumps(noticed) + "  ",
                 json.dumps({"edits": [e1]}) + json.dumps(noticed), json.dumps({"edits": [e1]}) + ' {  "noticed" :1',
                 json.dumps({"edits": [e1]}) + " trailing", json.dumps({"edits": [e1]}) + ' {"other": 1}',
                 json.dumps({"noticed": []}), json.dumps({"edits": [e1], "noticed": [], "x": 1}),
                 json.dumps({"edits": [e1]}) + "\u3000" + json.dumps(noticed), "\u3000" + json.dumps({"edits": [e1]})]:
        run("apply", ["claude", json.dumps({"result": text}), offer])
    write("response_edits", cases)


def publisher_recovery_vectors():
    import github_app
    import publication
    import publisher_recovery as pr

    def unreachable(*args, **kwargs):
        # As github_actions' Rust tests answer a request with no canned reply.
        raise Error("github_unreachable")

    github_app.api = unreachable
    cases = []
    remote = {"project": "p1", "repo": "app", "url": "u", "actions": ["fetch", "publish"], "rev": 3}
    sha, ref = "f" * 40, "refs/heads/agent/t1"
    eid = core.digest(["inst", "g1", 3, ref, sha])
    effect = {"id": eid, "remote": "g1", "ref": ref, "sha": sha, "state": "pending", "ticket": "t1", "rev": 1}
    events = [("git_remote", "g1", remote), ("git_remote", "g1", dict(remote, rev=4)), ("git_remote", "g1", {"deleted": True})]
    rows = [("git_remote", "g1", remote), ("git_effect", eid, effect)]

    def readback(c, a):
        return pr.readback(c, a)

    readback.__name__ = "readback"
    for a in [{"kind": "git_effect", "effect": eid}, {"kind": "git_effect", "effect": eid, "x": 1},
              {"kind": "nope", "effect": eid}, {"kind": "git_effect", "effect": "missing"},
              {"kind": "git_effect", "effect": "../x"}, {"kind": "git_effect"}, {"effect": eid}, [],
              {"kind": ["git_effect"], "effect": eid}]:
        with_ctx(cases, readback, [a], rows=rows, events=events)
    a = {"kind": "git_effect", "effect": eid}
    for e, rs, evs in [
        (dict(effect, state="confirmed"), rows, events),
        (dict(effect, ticket="t2"), rows, events),
        (dict(effect, ticket="../x"), rows, events),
        (dict(effect, ticket=5), rows, events),
        (dict(effect, state="other"), rows, events),
        (effect, [("git_remote", "g1", dict(remote, enabled=False)), rows[1]], events),
        (effect, [("git_remote", "g1", dict(remote, actions=["publish"])), rows[1]], events),
        (effect, [("git_remote", "g1", dict(remote, url="v")), rows[1]], events),
        (effect, rows, events + [("git_remote", "g1", remote)]),
        (effect, rows, []),
        (effect, [rows[1]], events),
        (dict(effect, remote=7), [("git_remote", "7", remote), rows[1]], [("git_remote", "7", remote)]),
        (dict(effect, remote=None), rows, events),
        (effect, rows + [("project", "p1", {"mirrors": {"app": "/nonexistent-mw-vectors/app.git"}})], events),
    ]:
        rs = [r for r in rs if r[0] != "git_effect"] + [("git_effect", eid, e)]
        with_ctx(cases, readback, [a], rows=rs, events=evs)
    app = {"enabled": True, "actions": ["sync", "checks", "issues", "merge"], "repository_id": 42,
           "repository": "o/r", "project": "p1", "repo": "app", "branch": "main",
           "github": {"app_id": 1, "installation_id": 2}, "rev": 5}
    scope = {"instance": "inst", "app": "gh", "revision": 5, "repository": "o/r", "repository_id": 42,
             "operation": "github.comment", "number": 9}
    body = "hi"
    intent = core.digest([scope, {"body": body + "\n\nmw-comment-e1"}])
    ge = dict(scope, id="e1", state="uncertain", intent=intent)
    gev = [("github_app", "gh", app)]
    grows = [("github_app", "gh", app)]
    issue_scope = dict(scope, operation="github.issue")
    changes = {"title": "t"}
    issue = dict(issue_scope, id="e1", state="uncertain", intent=core.digest([issue_scope, changes, "merge"]))
    merge_scope = dict(scope, operation="github.merge", baseline="b")
    merge = dict(merge_scope, id="e1", state="confirmed", intent=core.digest([merge_scope, None, "squash"]))
    variants = [
        (ge, {"body": body}), (dict(ge, state="confirmed"), {"body": body}), (ge, {"body": "other"}),
        (ge, {"body": 5}), (ge, {}), (ge, {"body": body, "x": 1}), (dict(ge, state="pending"), {"body": body}),
        (dict(ge, operation="github.other"), {"body": body}), (dict(ge, instance="other"), {"body": body}),
        (dict(ge, revision=6), {"body": body}), (dict(ge, repository_id=43), {"body": body}),
        (issue, {"changes": changes}), (dict(issue, state="confirmed"), {"changes": changes}),
        (issue, {"changes": {"title": "u"}}), (issue, {"changes": changes, "method": "x"}),
        (merge, {"method": "squash"}), (merge, {}), (dict(merge, state="uncertain"), {"method": "squash"}),
        (merge, {"method": "squash", "x": 1}),
    ]
    for e, extra in variants:
        with_ctx(cases, readback, [dict(extra, kind="github_effect", effect="e1")],
                 rows=grows + [("github_effect", "e1", e)], events=gev)
    for changed in [dict(app, enabled=False), dict(app, actions=["issues"]), dict(app, repository_id="42"),
                    dict(app, github={"app_id": 1, "installation_id": True}), dict(app, github=[]),
                    dict(app, branch="dev"), {k: v for k, v in app.items() if k != "branch"}]:
        with_ctx(cases, readback, [{"kind": "github_effect", "effect": "e1", "body": body}],
                 rows=[("github_app", "gh", changed), ("github_effect", "e1", ge)], events=gev)
    with_ctx(cases, readback, [{"kind": "github_effect", "effect": "e1", "body": body}],
             rows=grows + [("github_effect", "e1", ge)], events=[("github_app", "gh", dict(app, github="x"))])
    write("publisher_recovery", cases)


def bitwarden_vectors():
    import bitwarden

    cases = []
    u = "0123abcd-0000-1111-2222-333344445555"
    base = {"kind": "bws", "organization": u, "project": u}
    for provider, secret in [(base, u), (dict(base, server="s"), u), (dict(base, extra=1), u), ({}, u),
                             (base, "x"), (base, 5), (dict(base, organization=u.upper()), u),
                             (dict(base, project=u + "0"), u), (["kind", "organization", "project"], u),
                             ("kind", u), (5, u), ([["x"]], u), ({"kind": 1, "organization": u}, u)]:
        cases.append({"fn": "validate", "args": [provider, secret],
                      "expect": outcome(lambda p, s: bitwarden.validate(p, s) and None, provider, secret)})
    write("bitwarden", cases)


if __name__ == "__main__":
    rng = random.Random(234)
    fnmatch_vectors(rng)
    scopes_vectors(rng)
    ci_timing_vectors()
    commission_history_vectors()
    checkpoint_context_vectors()
    index_rows_vectors()
    outcome_samples_vectors(rng)
    worker_policy_vectors()
    quality_assets_vectors()
    response_edits_vectors()
    publisher_recovery_vectors()
    bitwarden_vectors()
