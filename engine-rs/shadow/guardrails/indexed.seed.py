"""A project adopted from real mirrors, so its index is current and `guardrail.assess` records
answers: source lines, registered checks, runs, statements and the host's kept settings.
Python's own `project.adopt` makes the mirrors' index. Clock: request N runs at 1767000000 + 10 * N.

- app: code with a credential check, a test and a workflow; the host was read an hour ago.
- lib: no connection to its host, so its settings cannot be read.
"""
import os
import subprocess
import sys
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, str(root / "engine"))
from core import Context  # noqa: E402
import host_settings  # noqa: E402

T0 = 1767000000
home = Path(os.environ["MW_HOME"]).resolve()
GIT = ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"]
ENV = dict(PATH=os.environ["PATH"], HOME="/nonexistent", GIT_CONFIG_NOSYSTEM="1",
           GIT_CONFIG_GLOBAL="/dev/null", GIT_AUTHOR_DATE="@1700000000 +0000",
           GIT_COMMITTER_DATE="@1700000000 +0000", LC_ALL="C")


def git(path, *args):
    return subprocess.run(GIT + ["-C", str(path), *args], env=ENV, check=True,
                          capture_output=True).stdout.decode().strip()


def repo(name, files):
    path = home / "fixture" / name
    path.mkdir(parents=True)
    for rel, data in files.items():
        f = path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
    git(path, "init", "-q", "-b", "main")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "Fixture")
    return str(path)


app = repo("app", {
    "app/pay.py": b"def charge(amount):\n    if amount <= 0:\n        raise ValueError('amount must be positive')\n"
                  b"    return round(amount * 100)\n    }\n",
    "tests/test_pay.py": b"import unittest\nfrom app.pay import charge\n\n\nclass Pay(unittest.TestCase):\n"
                         b"    def test_charge(self):\n        self.assertEqual(charge(1), 100)\n",
    ".github/workflows/ci.yml": b"on: [push]\njobs:\n  test:\n    runs-on: ubuntu-latest\n"
                                b"    steps:\n      - run: python -m unittest\n",
    "README.md": b"# App\n",
})
lib = repo("lib", {"lib/util.py": b"def same(a, b):\n    return a == b\n"})
c = Context(home, "seed")
c.call("project.adopt", dict(id="shop", repos=dict(app=app, lib=lib)))
p = c.need("project", "shop")
c.put("project", "shop", dict(p, policy=dict(p["policy"], checks=[dict(id="unit", cases=["a", "b"]), dict(id="lint")])))
saved = c.put("github_app", "gh-app", dict(project="shop", repo="app", enabled=True,
                                           github=dict(permissions={"contents": "read"})))
c.put(host_settings.KIND, host_settings.key("shop", "app"),
      dict(project="shop", repo="app", tried=T0 - 3600, read=T0 - 3600, problem=None, connection=["gh-app", saved["rev"]],
           settings={"merge.checks": dict(readable=True, value=["test"]), "merge.skip": dict(readable=True, value=[]),
                     "merge.approvals": dict(readable=True, value=1), "secrets.scan": dict(readable=True, value=True),
                     "secrets.push": dict(readable=False, why="The host does not show this connection")}))
c.unlock()
c.close()
