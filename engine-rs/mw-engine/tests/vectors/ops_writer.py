"""Vectors for engine/ops_writer.py: each scenario builds a scratch directory from declarative steps,
runs one function, and records its outcome and the directory left behind (names, types, modes,
link counts and bytes; random staging names normalized).
Run: python3 -I -B engine-rs/mw-engine/tests/vectors/ops_writer.py"""

import fcntl
import json
import os
import pathlib
import re
import shutil
import stat
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from common import CLOCK, make_home, outcome  # noqa: E402

import core  # noqa: E402
import ops_writer as w  # noqa: E402

# Modes of what a case creates follow the umask in both engines: record them under 022
# (the tests set the same value, common::recorded_umask).
os.umask(0o022)
TOKEN = "vectors"
FENCE = core.digest(TOKEN)


def setup(root, steps):
    for step in steps:
        op, rel = step[0], root / step[1]
        if op == "file":
            rel.parent.mkdir(parents=True, exist_ok=True)
            rel.write_bytes(bytes.fromhex(step[2]))
            rel.chmod(int(step[3], 8))
        elif op == "dir":
            rel.mkdir(parents=True, exist_ok=True)
            rel.chmod(int(step[2], 8))
        elif op == "link":
            rel.symlink_to(step[2])
        elif op == "hard":
            os.link(root / step[2], rel)
        elif op == "rm":
            if rel.is_dir() and not rel.is_symlink():
                shutil.rmtree(rel)
            else:
                rel.unlink()
        else:
            raise ValueError(op)


def name(rel):
    rel = re.sub(r"(^|/)tmp[a-z0-9_]{8}$", r"\1tmp*", rel)
    return re.sub(r"(^|/)\.transfer-[a-z0-9_]{8}$", r"\1.transfer-*", rel)


def listing(root, skip=()):
    out = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if rel.split("/")[0] in skip:
            continue
        st = path.lstat()
        row = [name(rel), stat.S_IFMT(st.st_mode), st.st_mode & 0o7777]
        if stat.S_ISREG(st.st_mode):
            row += [st.st_nlink, path.read_bytes().hex()]
        elif stat.S_ISLNK(st.st_mode):
            row.append(os.readlink(path))
        out.append(row)
    return sorted(out)


cases = []


def scenario(label, fn, args, steps=(), **extra):
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="mw-writer-")).resolve()
    root = tmp / "d"
    root.mkdir()
    try:
        setup(root, steps)
        result, seen = RUN[fn](root, *args)
        cases.append(dict(name=label, fn=fn, args=args, steps=list(steps), expect=result, seen=seen,
                          after=listing(root), **extra))
    finally:
        for path in [tmp, *tmp.rglob("*")]:
            if path.is_dir() and not path.is_symlink():
                path.chmod(0o700)
        shutil.rmtree(tmp)


def run_write(root, rel, data, exclusive):
    return outcome(lambda: w.write(root / rel, bytes.fromhex(data), exclusive)), None


def run_private(root, rel):
    return outcome(lambda: w.private(root / rel)), None


def run_exclusive(root, rel, held):
    other = (root / rel).open("rb") if held else None
    try:
        if held:
            fcntl.flock(other, fcntl.LOCK_EX if held == "ex" else fcntl.LOCK_SH)
        with (root / rel).open("rb") as owner:
            result = outcome(lambda: w.exclusive(owner))
            probe = (root / rel).open("rb")
            try:
                fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
                seen = "free"
            except BlockingIOError:
                seen = "locked"
            finally:
                probe.close()
        return result, seen
    finally:
        if other:
            other.close()


def mutate(root, rel, then):
    path = root / rel
    if then == "replace":
        other = root / "other"
        other.write_bytes(b"other")
        os.replace(other, path)
    elif then == "unlink":
        path.unlink()
    elif then == "hardlink":
        os.link(path, root / "second")
    elif then == "symlink":
        path.unlink()
        path.symlink_to("elsewhere")


def run_current(root, rel, then):
    with (root / rel).open("rb") as owner:
        mutate(root, rel, then)
        return outcome(lambda: w.current(owner).hex()), None


def run_verify(root, rel, meta, archive):
    with (root / rel).open("rb") as owner:
        return outcome(lambda: w.verify_transfer(owner, meta, archive).hex()), None


def run_transfer(root, rel, observed, target, archive, mode):
    calls = []
    with (root / rel).open("r+b") as owner:
        def commit():
            calls.append("commit")
            if mode == "commit error":
                raise core.Error("RETIRE_FAILED")
            if mode == "commit replaces":
                mutate(root, rel, "replace")

        def body():
            with w.transfer(owner, bytes.fromhex(observed), target, archive,
                            commit_retirement=commit if mode.startswith("commit") else None):
                calls.append("body")
                if mode == "body error":
                    raise core.Error("BODY_FAILED")
            return "done"

        if mode == "changed":
            mutate(root, rel, "replace")
        result = outcome(body)
        old = os.pread(owner.fileno(), 1024, 0).hex()
    return result, dict(calls=calls, old=old)


def run_fence(root, rows, mutations, held):
    """`fence(c)` on a home laid out as the Rust harness lays it out: fence file `fence` beside
    `home`, holding digest("vectors"), named by `home/writer.json`."""
    _tmp, c = make_home(rows)
    try:
        c._writer_lock.close()
        c._writer_lock = None
        c.db.execute("delete from records where kind='writer'")
        for kind, key, data in rows:
            if kind == "writer":
                c.db.execute("insert into records values(?,?,?)", (kind, key, core.canonical(data)))
        shutil.rmtree(c.home.parent / ".mw-fences")
        home = c.home
        tmp = home.parent
        (tmp / "fence").write_text(FENCE)
        meta = home / "writer.json"
        meta.unlink()
        meta.write_text(core.canonical(dict(path=str(tmp / "fence"), token=TOKEN)))
        meta.chmod(0o600)
        c.db.execute("delete from events")
        before = [list(r) for r in c.db.execute("select rowid,kind,id,data from records order by rowid")]
        setup(tmp, mutations)
        if held:
            c._writer_lock = open(tmp / "fence", "rb")
        result = outcome(lambda: w.fence(c))
        seen = observe(c, tmp)
        return result, seen, before
    finally:
        c.close()
        shutil.rmtree(_tmp)


def observe(c, tmp):
    """What fence left: lock, writer.json, the fence directory and the writer record."""
    home = c.home
    seen = {}
    meta = home / "writer.json"
    record = None
    if meta.exists() and not meta.is_symlink():
        seen["meta_mode"] = meta.stat().st_mode & 0o777
        try:
            record = json.loads(meta.read_text())
        except ValueError:
            record = None
    if isinstance(record, dict) and isinstance(record.get("path"), str):
        path = pathlib.Path(record["path"])
        seen["path"] = ("fences/*" if path.parent.name == ".mw-fences" else
                        path.relative_to(tmp).as_posix() if path.is_relative_to(tmp) else "outside")
        seen["token"] = "64 hex" if re.fullmatch("[0-9a-f]{64}", str(record.get("token"))) else record.get("token")
        seen["valid"] = path.exists() and path.read_text() == core.digest(record.get("token"))
        authority = c.get("writer", "primary")
        seen["authority"] = None if authority is None else authority.get("authority") == core.digest(str(path))
    fences = tmp / ".mw-fences"
    if fences.is_dir() and not fences.is_symlink():
        seen["fences"] = [[p.stat().st_mode & 0o777, bool(re.fullmatch("[0-9a-f]{32}", p.name))]
                          for p in sorted(fences.iterdir())]
        seen["fences_mode"] = fences.stat().st_mode & 0o777
    seen["locked"] = c._writer_lock is not None
    if c._writer_lock is not None:
        probe = open(c._writer_lock.name, "rb")
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            seen["shared"] = False
        except BlockingIOError:
            seen["shared"] = True
        finally:
            probe.close()
    seen["records"] = [[k, i] for k, i in c.db.execute("select kind,id from records order by rowid")]
    seen["events"] = [[k, i] for k, i in c.db.execute("select kind,id from events order by seq")]
    return seen


RUN = dict(write=run_write, private=run_private, exclusive=run_exclusive, current=run_current,
           verify_transfer=run_verify, transfer=run_transfer)


def hx(s):
    return s.encode().hex()


# write
for label, (rel, data, excl, steps) in {
    "new": ("t", hx("data"), False, []),
    "replace": ("t", hx("new"), False, [["file", "t", hx("old"), "644"]]),
    "empty": ("t", "", False, []),
    "binary": ("t", "00ff80", False, []),
    "exclusive new": ("t", hx("x"), True, []),
    "exclusive exists": ("t", hx("x"), True, [["file", "t", hx("old"), "600"]]),
    "exclusive dangling link": ("t", hx("x"), True, [["link", "t", "nowhere"]]),
    "replace link": ("t", hx("x"), False, [["file", "real", hx("r"), "600"], ["link", "t", "real"]]),
    "replace directory": ("t", hx("x"), False, [["dir", "t", "755"]]),
    "replace nonempty directory": ("t", hx("x"), False, [["dir", "t", "755"], ["file", "t/f", "", "600"]]),
    "missing parent": ("no/t", hx("x"), False, []),
    "parent is file": ("f/t", hx("x"), False, [["file", "f", "", "600"]]),
    "read-only parent": ("ro/t", hx("x"), False, [["dir", "ro", "500"]]),
    "nested": ("a/b/t", hx("x"), True, [["dir", "a/b", "700"]]),
}.items():
    scenario(f"write {label}", "write", [rel, data, excl], steps)

# private
for label, (rel, steps) in {
    "ok": ("k", [["file", "k", hx("  token\n"), "600"]]),
    "owner read only": ("k", [["file", "k", hx("t"), "400"]]),
    "group": ("k", [["file", "k", hx("t"), "640"]]),
    "other": ("k", [["file", "k", hx("t"), "604"]]),
    "exec": ("k", [["file", "k", hx("t"), "700"]]),
    "symlink": ("l", [["file", "k", hx("t"), "600"], ["link", "l", "k"]]),
    "hard link": ("k", [["file", "k", hx("t"), "600"], ["hard", "k2", "k"]]),
    "directory": ("k", [["dir", "k", "700"]]),
    "missing": ("k", []),
    "limit": ("k", [["file", "k", "61" * 65536, "600"]]),
    "over limit": ("k", [["file", "k", "61" * 65537, "600"]]),
    "unicode space": ("k", [["file", "k", hx("\u3000t\u00a0\u2028"), "600"]]),
    "bad utf8": ("k", [["file", "k", "ff", "600"]]),
    "crlf": ("k", [["file", "k", hx("a\r\nb\r\n"), "600"]]),
    "empty": ("k", [["file", "k", "", "600"]]),
}.items():
    scenario(f"private {label}", "private", [rel], steps)

# exclusive and current
for held in (None, "ex", "sh"):
    scenario(f"exclusive {held}", "exclusive", ["f", held], [["file", "f", hx("x"), "600"]])
for then in (None, "replace", "unlink", "hardlink", "symlink"):
    scenario(f"current {then}", "current", ["f", then], [["file", "f", hx("fence"), "600"]])
scenario("current long", "current", ["f", None], [["file", "f", "62" * 300, "600"]])
scenario("current empty", "current", ["f", None], [["file", "f", "", "600"]])

# verify_transfer
prior = "a" * 64
for label, (content, meta, archive) in {
    "same": (prior, dict(fence=prior), "z"),
    "marked": (prior + ":transfer:z", dict(fence=prior), "z"),
    "other archive": (prior + ":transfer:y", dict(fence=prior), "z"),
    "retired": ("retired:" + prior, dict(fence=prior, retirement=True), "z"),
    "retired marked": ("retired:" + prior + ":transfer:z", dict(fence=prior, retirement={"a": 1}), "z"),
    "retired prior marked": (prior + ":transfer:z", dict(fence=prior, retirement=1), "z"),
    "retired plain": (prior, dict(fence=prior, retirement=True), "z"),
    "retirement falsy": (prior, dict(fence=prior, retirement=0), "z"),
    "short fence": (prior, dict(fence="a" * 63), "z"),
    "unicode fence": (prior, dict(fence="é" * 32), "z"),
    "fence number": (prior, dict(fence=5), "z"),
    "no fence": (prior, {}, "z"),
    "stale": ("b" * 64, dict(fence=prior), "z"),
    "unicode archive": (prior + ":transfer:é", dict(fence=prior), "é"),
    "long archive": (prior + ":transfer:" + "x" * 200, dict(fence=prior), "x" * 200),
}.items():
    scenario(f"verify_transfer {label}", "verify_transfer", ["f", meta, archive],
             [["file", "f", hx(content), "600"]])

# transfer
for label, (content, observed, mode) in {
    "ok": (prior, prior, "plain"),
    "already marked": (prior + ":transfer:z", prior + ":transfer:z", "plain"),
    "mismatch": (prior, "b" * 64, "plain"),
    "changed": (prior, prior, "changed"),
    "body error": (prior, prior, "body error"),
    "commit": (prior, prior, "commit ok"),
    "commit error": (prior, prior, "commit error"),
    "commit replaces": (prior, prior, "commit replaces"),
    "retired": ("retired:" + prior, "retired:" + prior, "commit ok"),
}.items():
    scenario(f"transfer {label}", "transfer", ["f", hx(observed), "target-" + label, "z", mode],
             [["file", "f", hx(content), "600"]])
scenario("transfer read-only dir", "transfer", ["d/f", hx(prior), "t", "z", "plain"],
         [["file", "d/f", hx(prior), "600"], ["dir", "d", "500"]])


# fence
fences = []
base_rows = []
for label, (rows, mutations, held) in {
    "enrolls": ([], [], False),
    "held": ([], [], True),
    "recorded": ([["writer", "primary", dict(authority="x")]], [], False),
    "retirement": ([["retirement", "r1", dict(at=1)]], [], False),
    "wrong fence": ([], [["rm", "fence"], ["file", "fence", hx("nope"), "600"]], False),
    "fence missing": ([], [["rm", "fence"]], False),
    "meta mode": ([], [["file", "home/writer.json", hx(json.dumps(dict(path="/nowhere", token="t"))), "644"]],
                  False),
    "meta link": ([], [["rm", "home/writer.json"], ["link", "home/writer.json", "../fence"]], False),
    "meta bad json": ([], [["rm", "home/writer.json"], ["file", "home/writer.json", hx("{"), "600"]], False),
    "meta not dict": ([], [["rm", "home/writer.json"], ["file", "home/writer.json", hx("[]"), "600"]], False),
    "new authority": ([], [["rm", "home/writer.json"]], False),
    "new authority recorded": ([["writer", "primary", dict(authority="x")]], [["rm", "home/writer.json"]], False),
    "new authority falsy record": ([["writer", "primary", {}]], [["rm", "home/writer.json"]], False),
    "fences exist": ([], [["rm", "home/writer.json"], ["dir", ".mw-fences", "700"]], False),
    "fences open": ([], [["rm", "home/writer.json"], ["dir", ".mw-fences", "755"]], False),
    "fences link": ([], [["rm", "home/writer.json"], ["dir", "real", "700"], ["link", ".mw-fences", "real"]], False),
    "fences file": ([], [["rm", "home/writer.json"], ["file", ".mw-fences", "", "600"]], False),
}.items():
    rows_all = [["system", "instance", dict(uuid="u1")], *rows]
    result, seen, before = run_fence(None, rows_all, mutations, held)
    fences.append(dict(name=f"fence {label}", records=before, mutations=mutations, held=held, expect=result,
                       seen=seen))

target = pathlib.Path(__file__).with_name("ops_writer.json")
target.write_text(json.dumps(dict(clock=CLOCK, cases=cases, fences=fences), indent=0) + "\n")
print(f"{target.name}: {len(cases)} scenarios, {len(fences)} fences")
