"""Synthetic Lisa checkouts for engine-rs/shadow/ops/migrate-*.seed.py. Every repository, export
and control file lives under FILES, outside both twin homes. Requests only read the checkouts, so
Python and Rust observe the same bytes."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, canonical  # noqa: E402

FILES = Path("/tmp/mw-shadow-lisa").resolve()
TEMPLATES = Path(sys.argv[1]) / "examples/lisa/templates"
INITIAL = dict(writer="lisa", generation=1, checks=["lisa", "ci"], schedules=["lisa"], callbacks=[],
               leases=[], routes=[], pending_releases=[])
ENV = dict(os.environ, GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
           GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid",
           GIT_AUTHOR_DATE="2026-01-01T00:00:00Z", GIT_COMMITTER_DATE="2026-01-01T00:00:00Z",
           GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null")


def git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, env=ENV)


def put(root, rel, data, mode=0o644):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    path.chmod(mode)


def repo(name, files, *, untracked=(), branches=()):
    root = FILES / name
    root.mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    for rel, data in files.items():
        put(root, rel, *(data if isinstance(data, tuple) else (data,)))
    git(root, "add", "-A")
    git(root, "commit", "-qm", "fixture")
    for branch in branches:
        git(root, "branch", branch)
    for rel, data in dict(untracked).items():
        put(root, rel, data)
    return root


def template(name):
    return (TEMPLATES / name).read_bytes()


def control(name, state):
    path = FILES / "controls" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(state if isinstance(state, str) else canonical(state))
    return str(path)


def clean(name, **changes):
    files = {".husky/pre-push": (template("husky"), 0o755), ".husky/pre-push.local": "sh checks/push\n",
             "checks/push": "echo ok\n", "package.json": template("install")}
    files.update(changes)
    return repo(name, files, branches=["other"])


def fresh():
    shutil.rmtree(FILES, ignore_errors=True)
    FILES.mkdir(mode=0o700)


def context():
    c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
    c.instance = c.need("system", "instance")["uuid"]
    return c
