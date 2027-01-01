"""Vectors for engine/backup_snapshot.py: FrozenTar parts (with small part sizes, as an instance may
set them), drain_file, inventory, expand and relocate_projects on directories built from
declarative steps. `knowledge` runs as ported (its git, page_text and curate are in Rust).
Run: python3 -I -B engine-rs/mw-engine/tests/vectors/backup_snapshot.py"""

import io
import json
import os
import pathlib
import shutil
import stat
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from common import CLOCK, make_home, outcome, patch, unpatch  # noqa: E402

import backup_snapshot as b  # noqa: E402
import core  # noqa: E402

# Modes of what a case creates follow the umask in both engines: record them under 022
# (the tests set the same value, common::recorded_umask).
os.umask(0o022)
PENDING = ()


def setup(root, steps):
    for step in steps:
        op, rel = step[0], root / step[1]
        if op == "file":
            rel.parent.mkdir(parents=True, exist_ok=True)
            rel.write_bytes(step[2].encode())
            rel.chmod(int(step[3], 8))
        elif op == "dir":
            rel.mkdir(parents=True, exist_ok=True)
            rel.chmod(int(step[2], 8))
        elif op == "link":
            rel.parent.mkdir(parents=True, exist_ok=True)
            rel.symlink_to(step[2])
        else:
            raise ValueError(op)


def listing(root):
    out = []
    for path in sorted(root.rglob("*")):
        st = path.lstat()
        row = [path.relative_to(root).as_posix(), stat.S_IFMT(st.st_mode), st.st_mode & 0o7777]
        if stat.S_ISREG(st.st_mode):
            row.append(path.read_bytes().decode())
        elif stat.S_ISLNK(st.st_mode):
            row.append(os.readlink(path))
        out.append(row)
    return out


def scratch():
    return pathlib.Path(tempfile.mkdtemp(prefix="mw-snapshot-")).resolve()


def unlock(tmp):
    for path in [tmp, *tmp.rglob("*")]:
        if path.is_dir() and not path.is_symlink():
            path.chmod(0o700)
    shutil.rmtree(tmp)


cases = []

# FrozenTar: [part_size, max_parts, home exists, ops]
for name, (part, most, home_ok, ops) in {
    "one part": (8, 4, True, [["write", "abc"], ["tell"], ["drain"]]),
    "split": (4, 3, True, [["write", "abcdefghij"], ["tell"], ["parts"], ["drain"]]),
    "last part grows": (2, 2, True, [["write", "abcdefgh"], ["parts"], ["write", "ij"], ["parts"], ["drain"]]),
    "exact boundary": (3, 4, True, [["write", "abc"], ["parts"], ["write", "d"], ["parts"], ["drain"]]),
    "empty write": (3, 4, True, [["write", ""], ["parts"], ["drain"], ["tell"]]),
    "empty drain": (3, 4, True, [["drain"]]),
    "drain twice": (3, 4, True, [["write", "ab"], ["drain"], ["drain"]]),
    "write after drain": (3, 4, True, [["write", "ab"], ["drain"], ["write", "c"], ["tell"], ["write", "d"],
                                       ["tell"], ["parts"], ["drain"]]),
    "write after drain at boundary": (2, 4, True, [["write", "ab"], ["drain"], ["write", "cd"], ["parts"],
                                                   ["drain"]]),
    "missing home": (3, 4, False, [["write", "a"], ["tell"], ["parts"]]),
    "default sizes": (None, None, True, [["write", "x" * 1000], ["parts"], ["drain"]]),
}.items():
    tmp = scratch()
    try:
        home = tmp / "home"
        if home_ok:
            home.mkdir(mode=0o700)
        log = []
        with b.FrozenTar(home) as ft:
            if part is not None:
                ft.part_size, ft.max_parts = part, most
            for op in ops:
                if op[0] == "write":
                    log.append(outcome(lambda: ft.write(op[1].encode())))
                elif op[0] == "tell":
                    log.append(ft.tell())
                elif op[0] == "parts":
                    log.append(len(ft.parts))
                elif op[0] == "drain":
                    target = io.BytesIO()
                    log.append(outcome(lambda: ft.drain(target)))
                    log.append(target.getvalue().decode())
        left = listing(home) if home_ok else None
        cases.append(dict(name=f"frozen {name}", fn="frozen", args=[part, most, home_ok, ops], expect=log,
                          after=left))
    finally:
        unlock(tmp)


# inventory: steps, roots -> sorted [path, mode, size]
for name, (steps, roots) in {
    "tree": ([["file", "a/x", "1", "600"], ["dir", "a/d", "700"], ["file", "a/d/y", "22", "644"],
              ["link", "a/l", "x"], ["file", "b", "333", "600"]], ["a", "b", "missing"]),
    "root link": ([["dir", "real", "700"], ["file", "real/f", "1", "600"], ["link", "r", "real"]], ["r"]),
    "dangling root": ([["link", "r", "nowhere"]], ["r"]),
    "unreadable": ([["dir", "a/d", "000"]], ["a"]),
    "dot roots": ([["file", "a", "1", "600"]], [".", "a"]),
    "empty": ([], []),
}.items():
    tmp = scratch()
    try:
        setup(tmp, steps)

        def go():
            entries = b.inventory(tmp, roots)
            return sorted([p.relative_to(tmp).as_posix() if p != tmp else ".", v[2], v[3] if not
                           stat.S_ISDIR(v[2]) else 0, len(v)] for p, v in entries.items())
        cases.append(dict(name=f"inventory {name}", fn="inventory", args=[steps, roots], expect=outcome(go)))
    finally:
        unlock(tmp)


# expand: steps, meta -> outcome and listing
W = "workspaces/w1/t1"
for name, (steps, meta) in {
    "schema 1": ([], dict(schema=1)),
    "schema 1 copies": ([], dict(schema=1, copies={})),
    "schema 6": ([], dict(schema=6, copies={})),
    "schema true": ([], dict(schema=True)),
    "schema float": ([], dict(schema=2.0, copies={}, workspaces=["w1"])),
    "no copies": ([], dict(schema=2)),
    "copies list": ([], dict(schema=2, copies=[])),
    "no schema": ([], {}),
    "copy": ([["file", f"{W}/src/a.py", "print(1)", "600"], ["file", f"{W}/src/run", "x", "755"]],
             dict(schema=3, workspaces=["w1"], copies={f"{W}/dst/a.py": f"{W}/src/a.py",
                                                         f"{W}/dst/deep/run": f"{W}/src/run"})),
    "chained": ([["file", f"{W}/a", "1", "600"]],
                dict(schema=2, workspaces=["w1"], copies={f"{W}/b": f"{W}/a", f"{W}/c": f"{W}/b"})),
    "missing source": ([], dict(schema=2, workspaces=["w1"], copies={f"{W}/b": f"{W}/a"})),
    "target exists": ([["file", f"{W}/a", "1", "600"], ["file", f"{W}/b", "2", "600"]],
                      dict(schema=2, workspaces=["w1"], copies={f"{W}/b": f"{W}/a"})),
    "source dir": ([["dir", f"{W}/a", "700"]], dict(schema=2, workspaces=["w1"], copies={f"{W}/b": f"{W}/a"})),
    "source link": ([["file", f"{W}/real", "1", "600"], ["link", f"{W}/a", "real"]],
                    dict(schema=2, workspaces=["w1"], copies={f"{W}/b": f"{W}/a"})),
    "short path": ([["file", "workspaces/w1/a", "1", "600"]],
                   dict(schema=2, workspaces=["w1"], copies={"workspaces/w1/b": "workspaces/w1/a"})),
    "other workspace": ([["file", "workspaces/w2/t/a", "1", "600"]],
                        dict(schema=2, workspaces=["w1"], copies={"workspaces/w2/t/b": "workspaces/w2/t/a"})),
    "workspaces dict": ([["file", f"{W}/a", "1", "600"]],
                        dict(schema=2, workspaces={"w1": 1}, copies={f"{W}/b": f"{W}/a"})),
    "workspaces str": ([["file", f"{W}/a", "1", "600"]],
                       dict(schema=2, workspaces="w1", copies={f"{W}/b": f"{W}/a"})),
    "dotdot": ([["file", f"{W}/a", "1", "600"]], dict(schema=2, workspaces=["w1"], copies={f"{W}/../b": f"{W}/a"})),
    "git": ([["file", f"{W}/a", "1", "600"]], dict(schema=2, workspaces=["w1"], copies={f"{W}/.git/b": f"{W}/a"})),
    "unnormalized": ([["file", f"{W}/a", "1", "600"]], dict(schema=2, workspaces=["w1"], copies={f"{W}//b": f"{W}/a"})),
    "dot": ([["file", f"{W}/a", "1", "600"]], dict(schema=2, workspaces=["w1"], copies={f"{W}/./b": f"{W}/a"})),
    "absolute": ([["file", f"{W}/a", "1", "600"]], dict(schema=2, workspaces=["w1"], copies={f"/{W}/b": f"{W}/a"})),
    "source number": ([], dict(schema=2, workspaces=["w1"], copies={f"{W}/b": 5})),
    "no workspaces": ([["file", f"{W}/a", "1", "600"]], dict(schema=2, copies={f"{W}/b": f"{W}/a"})),
    "parent is file": ([["file", f"{W}/a", "1", "600"], ["file", f"{W}/p", "1", "600"]],
                       dict(schema=2, workspaces=["w1"], copies={f"{W}/p/b": f"{W}/a"})),
    "second fails": ([["file", f"{W}/a", "1", "600"]],
                     dict(schema=2, workspaces=["w1"], copies={f"{W}/b": f"{W}/a", f"{W}/c": f"{W}/zz"})),
}.items():
    tmp = scratch()
    try:
        setup(tmp, steps)
        result = outcome(lambda: b.expand(tmp, meta))
        cases.append(dict(name=f"expand {name}", fn="expand", args=[steps, meta], expect=result, after=listing(tmp)))
    finally:
        unlock(tmp)


# relocate_projects(c, home/stage, old_home, projects) on a home with project records
GIT = [["file", "HEAD", "ref", "600"], ["file", "packed-refs", "", "600"], ["dir", "objects", "700"]]


def git(root):
    return [[op, f"{root}/{rel}", *rest] for op, rel, *rest in GIT]


project = dict(id="p1", repos={"app": "/old/projects/p1/app"}, mirrors={"app": "/old/repos/p1/app.git"},
               dependencies=dict(sources={"app": {}}))
for name, (steps, rows, projects, old) in {
    "refs restored": ([*git("stage/intelligence/.git"), *git("stage/repos/p1/app.git"),
                       *git("stage/repos/.h/.git"), ["file", "stage/repos/p2/x.git/HEAD", "r", "600"]],
                      [["project", "p1", project]], [project], "/old"),
    "refs present": ([*git("stage/repos/p1/app.git"), ["dir", "stage/repos/p1/app.git/refs", "755"]], [], [], "/old"),
    "refs is file": ([*git("stage/repos/p1/app.git"), ["file", "stage/repos/p1/app.git/refs", "", "600"]],
                     [], [], "/old"),
    "linked project dir": ([*git("stage/real/app.git"), ["link", "stage/repos/p1", "../real"]], [], [], "/old"),
    "unchanged": ([], [["project", "p1", project]], [project], "/old"),
    "missing record": ([], [], [project], "/old"),
    "bad id": ([], [], [dict(project, id="../x")], "/old"),
    "changed": ([], [["project", "p1", dict(project, repos={"app": "/new/projects/p1/app"})]], [project], "/old"),
    "changed same home": ([], [["project", "p1", dict(project, rev=2)]], [project], "$home"),
    "changed external": ([], [["project", "p1", dict(project, rev=2)]],
                         [dict(project, repos={"app": "/elsewhere"})], "/old"),
    "changed no sources": ([], [["project", "p1", dict(project, rev=2)]], [dict(project, dependencies={})], "/old"),
    "changed keys differ": ([], [["project", "p1", dict(project, rev=2)]],
                            [dict(project, mirrors={"other": "x"})], "/old"),
    "changed repos list": ([], [["project", "p1", dict(project, rev=2)]], [dict(project, repos=[])], "/old"),
    "dependencies list": ([], [["project", "p1", dict(project, rev=2)]], [dict(project, dependencies=[])], "/old"),
}.items():
    tmp, c = make_home(rows)
    try:
        setup(c.home, steps)
        old_home = str(c.home) if old == "$home" else old
        saved = patch(PENDING)
        try:
            result = outcome(lambda: b.relocate_projects(c, c.home / "stage", old_home, projects))
        finally:
            unpatch(saved)
        records = [list(r) for r in c.db.execute("select rowid,kind,id,data from records order by rowid")]
        stage = c.home / "stage"
        cases.append(dict(name=f"relocate {name}", fn="relocate", args=[steps, projects, old],
                          records=records, expect=result, after=listing(stage) if stage.exists() else None))
    finally:
        c.close()
        unlock(tmp)

target = pathlib.Path(__file__).with_name("backup_snapshot.json")
target.write_text(json.dumps(dict(clock=CLOCK, cases=cases), indent=0) + "\n")
print(f"{target.name}: {len(cases)} cases")
assert core
