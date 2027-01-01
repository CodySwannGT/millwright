"""Repositories with Git names that are not UTF-8 (1.40.49, #257), shared by the `opaque` fixtures.

Git names are bytes. The legacy names are written with `update-index --index-info`, so the host
filesystem never has to store them. Repositories live outside the home at a fixed path, so both
twins (run at one home path, see `opaque.twins`) adopt the same sources:

- legacy: count.txt, a readable `caf\\ufffd.py` and two legacy names that hold `omittedmarker`.
- plain: count.txt only.
- late: count.txt now; `late_names()` adds a legacy name, for a change after a claim.

Usage from a fixture seed: `runpy.run_path(".../opaque.py", init_globals={"MODULE": "quality"})`.
"""
import os
import shutil
import subprocess
from pathlib import Path

FILES = Path("/tmp/mw-shadow-opaque") / globals().get("MODULE", "any")
GIT = ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"]
ENV = dict(PATH=os.environ["PATH"], HOME="/nonexistent", GIT_CONFIG_NOSYSTEM="1",
           GIT_CONFIG_GLOBAL="/dev/null", GIT_AUTHOR_DATE="@1700000000 +0000",
           GIT_COMMITTER_DATE="@1700000000 +0000", LC_ALL="C")
LEGACY = (b"caf\xe9.py", b"caf\xff.py")


def git(path, *args, data=None):
    return subprocess.run(GIT + ["-C", str(path), *args], env=ENV, check=True, capture_output=True,
                          input=data).stdout


def stage(path, files):
    data = bytearray()
    for name, content in files.items():
        oid = git(path, "hash-object", "-w", "--stdin", data=content).strip()
        data.extend(b"100644 " + oid + b"\t" + name + b"\0")
    git(path, "update-index", "--add", "-z", "--index-info", data=bytes(data))


def repo(name, files, index=None):
    path = FILES / name
    path.mkdir(parents=True)
    for f, data in files.items():
        (path / f).write_bytes(data)
    git(path, "init", "-q", "-b", "main")
    git(path, "add", "-A")
    if index:
        stage(path, index)
    git(path, "commit", "-qm", "Fixture")
    return str(path)


shutil.rmtree(FILES, ignore_errors=True)
FILES.mkdir(parents=True, mode=0o700)
os.chmod(FILES.parent, 0o700)
legacy = repo("legacy", {"count.txt": b"1\n", "caf\ufffd.py": b"# visiblemarker\n"},
              dict.fromkeys(LEGACY, b"# omittedmarker\n"))
plain = repo("plain", {"count.txt": b"1\n"})
late = repo("late", {"count.txt": b"1\n"})


def late_names():
    stage(FILES / "late", {LEGACY[0]: b"legacy\n"})
    git(FILES / "late", "commit", "-qm", "Add a legacy name")
