"""Vectors for engine/backup_storage.py. Plans name real directories through placeholders that each
side substitutes: "$tmp" (the scratch root), "$dev"/"$ino" (the scratch directory's device and
inode) and "$home_dev" (the home's device). On a host without O_TMPFILE (macOS) `stage` refuses
after checking the plan, and the Snapshot is built on an unlinked owner-only file instead.
Run: python3 -I -B engine-rs/mw-engine/tests/vectors/backup_storage.py"""

import io
import json
import os
import pathlib
import shutil
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from common import CLOCK, outcome  # noqa: E402

import backup_storage as s  # noqa: E402

cases = []


class Member:
    def __init__(self, name, size, isfile):
        self.name, self.size, self._isfile = name, size, isfile

    def isfile(self):
        return self._isfile


def sub(value, env):
    if isinstance(value, str):
        if value in env:
            return env[value]
        if value.startswith("$tmp"):
            return env["$tmp"] + value[4:]
        return value
    if isinstance(value, dict):
        return {k: sub(v, env) for k, v in value.items()}
    if isinstance(value, list):
        return [sub(v, env) for v in value]
    return value


def world():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="mw-storage-")).resolve()
    (tmp / "home").mkdir(mode=0o700)
    (tmp / "scratch").mkdir(mode=0o700)
    (tmp / "open").mkdir(mode=0o755)
    (tmp / "link").symlink_to("scratch")
    st = (tmp / "scratch").stat()
    env = {"$tmp": str(tmp), "$dev": st.st_dev, "$ino": st.st_ino, "$home_dev": (tmp / "home").stat().st_dev,
           "$open_ino": (tmp / "open").stat().st_ino}
    return tmp, env


def case(name, fn, args, run):
    tmp, env = world()
    try:
        expect = json.loads(json.dumps(run(tmp, sub(args, env))).replace(str(tmp), "$tmp"))
        cases.append(dict(name=name, fn=fn, args=args, expect=expect))
    finally:
        shutil.rmtree(tmp)


# expansion: members [name, size, isfile], copies [[dest, source]], block, limit
def run_expansion(tmp, a):
    members = [Member(*m) for m in a[0]]
    return outcome(lambda: s.expansion(members, dict(a[1]), a[2], a[3]))


for name, args in {
    "one": [[["a/b", 10, True]], [], 4096, 10**6],
    "parents": [[["a/b/c", 1, True], ["a/d", 4097, True], ["e", 0, True]], [], 4096, 10**6],
    "root names": [[["/x", 1, True], ["/y/z", 1, True]], [], 512, 10**6],
    "dot names": [[["./a", 1, True], ["a//b", 1, True], ["a/", 1, True], ["", 1, True]], [], 512, 10**6],
    "copies": [[["w/a/b/src", 100, True]], [["w/a/b/dst", "w/a/b/src"], ["w/c/d", "w/a/b/src"]], 512, 10**6],
    "copy missing": [[["a", 1, True]], [["b", "z"]], 512, 10**6],
    "copy is member": [[["a", 1, True], ["b", 1, True]], [["b", "a"]], 512, 10**6],
    "source twice": [[["a", 1, True], ["a", 2, True]], [["b", "a"]], 512, 10**6],
    "not file": [[["a", 1, False]], [], 512, 10**6],
    "limit exact": [[["a", 1, True]], [], 512, 1536],
    "limit over": [[["a", 1, True]], [], 512, 1535],
    "limit bool": [[["a", 1, True]], [], 512, True],
    "limit float": [[["a", 1, True]], [], 512, 1e6],
    "limit zero": [[["a", 1, True]], [], 512, 0],
    "limit max": [[["a", 1, True]], [], 512, 2**63 - 1],
    "limit too big": [[["a", 1, True]], [], 512, 2**63],
    "block zero": [[["a", 1, True]], [], 0, 10],
    "empty": [[], [], 512, 10],
    "zero size": [[["a", 0, True]], [], 512, 10**6],
    "huge sizes": [[["a", 2**62, True], ["b", 2**62, True]], [], 512, 2**63 - 1],
}.items():
    case(f"expansion {name}", "expansion", args, run_expansion)


# Material: plan, then charges [path, size]; records `used` after each charge
def run_material(tmp, a):
    def go():
        m = s.Material(pathlib.Path(a[0]), a[1])
        out = [m.used // m.block]
        for path, size in a[2]:
            m.charge(pathlib.Path(path), size)
            out.append(m.used // m.block)
        m.check(a[3])
        return out
    return outcome(go)


plan = dict(limit=10**6, reserve=1)
for name, args in {
    "ok": ["$tmp/scratch", plan, [["$tmp/scratch/a", 1], ["$tmp/scratch/b/c/d", 9000], ["$tmp/scratch/b/e", 0]], 0],
    "outside": ["$tmp/scratch", plan, [["$tmp/other/a", 1]], 0],
    "root file": ["$tmp/scratch", plan, [["$tmp/scratch", 1]], 0],
    "limit": ["$tmp/scratch", dict(limit=20000, reserve=1), [["$tmp/scratch/a", 4096], ["$tmp/scratch/b", 20000]], 0],
    "capacity": ["$tmp/scratch", dict(limit=1, reserve=2**62), [], 0],
    "check extra": ["$tmp/scratch", plan, [], 2**62],
    "not dict": ["$tmp/scratch", [], [], 0],
    "extra key": ["$tmp/scratch", dict(plan, x=1), [], 0],
    "missing key": ["$tmp/scratch", dict(limit=1), [], 0],
    "bool": ["$tmp/scratch", dict(limit=True, reserve=1), [], 0],
    "float": ["$tmp/scratch", dict(limit=1.0, reserve=1), [], 0],
    "zero": ["$tmp/scratch", dict(limit=0, reserve=1), [], 0],
    "too big": ["$tmp/scratch", dict(limit=2**63, reserve=1), [], 0],
    "missing root": ["$tmp/none", plan, [], 0],
}.items():
    case(f"material {name}", "material", args, run_material)


# check_plan(home, plan) and stage(home, plan)
def good(**kw):
    return dict(dict(directory="$tmp/scratch", device="$dev", inode="$ino", limit=4096, reserve=1), **kw)


plans = {
    "ok": ("$tmp/home", good(device=1)),
    "same device": ("$tmp/home", good()),
    "relative": ("$tmp/home", good(device=1, directory="scratch")),
    "root": ("$tmp/home", good(device=1, directory="/")),
    "dotdot": ("$tmp/home", good(device=1, directory="$tmp/home/../scratch")),
    "double slash": ("$tmp/home", good(device=1, directory="$tmp//scratch")),
    "trailing slash": ("$tmp/home", good(device=1, directory="$tmp/scratch/")),
    "dot part": ("$tmp/home", good(device=1, directory="$tmp/./scratch")),
    "inside home": ("$tmp/home", good(device=1, directory="$tmp/home/x")),
    "is home": ("$tmp/home", good(device=1, directory="$tmp/home")),
    "home inside": ("$tmp/home", good(device=1, directory="$tmp")),
    "nul": ("$tmp/home", good(device=1, directory="$tmp/a\x00b")),
    "not str": ("$tmp/home", good(device=1, directory=5)),
    "bool device": ("$tmp/home", good(device=True)),
    "zero inode": ("$tmp/home", good(device=1, inode=0)),
    "big limit": ("$tmp/home", good(device=1, limit=2**63)),
    "extra key": ("$tmp/home", dict(good(device=1), x=1)),
    "missing key": ("$tmp/home", {k: v for k, v in good(device=1).items() if k != "reserve"}),
    "not dict": ("$tmp/home", []),
    "missing home": ("$tmp/none", good(device=1)),
}
for name, (home, p) in plans.items():
    case(f"check_plan {name}", "check_plan", [home, p],
         lambda tmp, a: outcome(lambda: str(s.check_plan(pathlib.Path(a[0]), a[1]))))

# stage from /dev, a different device from any scratch directory
stages = {
    "unavailable here": ("/dev", good()),
    "capacity": ("/dev", good(reserve=2**62)),
    "changed inode": ("/dev", good(inode="$open_ino")),
    "open mode": ("/dev", good(directory="$tmp/open", inode="$open_ino")),
    "through link": ("/dev", good(directory="$tmp/link")),
    "missing": ("/dev", good(directory="$tmp/none")),
    "not dir": ("/dev", good(directory="/dev/null")),
    "plan refused": ("/dev", good(directory="x")),
}
for name, (home, p) in stages.items():
    case(f"stage {name}", "stage", [home, p],
         lambda tmp, a: outcome(lambda: s.stage(pathlib.Path(a[0]), a[1]).__enter__() and None))


# Snapshot on an unlinked owner-only file: ops [op, arg]
def run_snapshot(tmp, a):
    p, file_mode, ops = a
    scratch = tmp / "scratch"
    fd = os.open(scratch / "f", os.O_CREAT | os.O_RDWR, 0o600)
    os.fchmod(fd, int(file_mode, 8))
    stream = os.fdopen(fd, "w+b")
    if p.pop("linked", None) is None:
        os.unlink(scratch / "f")
    log = []
    try:
        snap = None
        result = outcome(lambda: s.Snapshot(stream, p, scratch))
        if "ok" in result:
            snap = s.Snapshot(stream, p, scratch)
        log.append(result if "ok" not in result else {"ok": None})
        for op, arg in ops if snap else []:
            if op == "write":
                log.append(outcome(lambda: snap.write(bytes.fromhex(arg))))
            elif op == "tell":
                log.append(outcome(snap.tell))
            elif op == "finish":
                log.append(outcome(lambda: snap.finish() and None))
            elif op == "drain":
                target = io.BytesIO()
                log.append(outcome(lambda: snap.drain(target)))
                log.append(target.getvalue().hex())
            elif op == "reserve":
                log.append(outcome(snap.reserve))
            elif op == "chmod":
                scratch.chmod(int(arg, 8))
            elif op == "rename":
                scratch.rename(tmp / "moved")
            elif op == "seek":
                stream.seek(int(arg))
    finally:
        stream.close()
        for d in (scratch, tmp / "moved"):
            if d.exists():
                d.chmod(0o700)
    return log


snap_plan = dict(directory="$tmp/scratch", device="$dev", inode="$ino", limit=10, reserve=1)
for name, (p, mode, ops) in {
    "write finish": (snap_plan, "600", [["write", "616263"], ["tell", None], ["write", ""], ["write", "6465"],
                                        ["finish", None], ["tell", None]]),
    "drain": (snap_plan, "600", [["write", "616263"], ["drain", None]]),
    "drain twice": (snap_plan, "600", [["write", "616263"], ["drain", None], ["write", "78"], ["drain", None]]),
    "limit": (snap_plan, "600", [["write", "00" * 10], ["write", "00"], ["tell", None]]),
    "over limit": (snap_plan, "600", [["write", "00" * 11], ["tell", None]]),
    "empty finish": (snap_plan, "600", [["finish", None]]),
    "dir changed": (snap_plan, "600", [["write", "61"], ["chmod", "755"], ["finish", None]]),
    "dir moved": (snap_plan, "600", [["write", "61"], ["rename", None], ["finish", None]]),
    "capacity": (dict(snap_plan, reserve=2**62), "600", [["write", "61"], ["finish", None]]),
    "reserve": (snap_plan, "600", [["reserve", None]]),
    "group readable": (snap_plan, "640", []),
    "linked": (dict(snap_plan, linked=True), "600", []),
    "wrong device": (dict(snap_plan, device=1), "600", []),
}.items():
    case(f"snapshot {name}", "snapshot", [p, mode, ops], run_snapshot)

# `expect` is recorded on macOS. Run on Linux, this keeps `expect` and records as `expect_linux` the
# outcomes that differ there: Linux has O_TMPFILE and posix_fallocate. Those two cases do not depend on
# the Python version, so any Linux Python records them (python:3.12-slim did).
target = pathlib.Path(__file__).with_name("backup_storage.json")
if sys.platform == "linux":
    recorded = json.loads(target.read_text())["cases"]
    assert [c["name"] for c in recorded] == [c["name"] for c in cases]
    for old, new in zip(recorded, cases):
        old.pop("expect_linux", None)
        if new["expect"] != old["expect"]:
            old["expect_linux"] = new["expect"]
    cases = recorded
else:
    linux = {c["name"]: c["expect_linux"] for c in json.loads(target.read_text())["cases"] if "expect_linux" in c} \
        if target.exists() else {}
    for c in cases:
        if c["name"] in linux:
            c["expect_linux"] = linux[c["name"]]
target.write_text(json.dumps(dict(clock=CLOCK, cases=cases), indent=0) + "\n")
print(f"{target.name}: {len(cases)} cases")
