"""Synthetic sources, an adopted project and tickets for engine-rs/shadow/knowledge/*.jsonl.

The source repository lives inside the home (`fixture/app`), so both twins read the same commits;
Python's own `project.adopt` makes the mirror, the index and the curated project page. A fixture's
own `NAME.seed.py` may import this file and then change the curated pages.
"""
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402
import knowledge  # noqa: E402

home = Path(os.environ["MW_HOME"]).resolve()
FILES = {
    "app/main.py": (
        "import json\nfrom os import path as p\n\n\nclass Order:\n    \"\"\"A purchase.\"\"\"\n\n"
        "    def total(self, items):\n        return sum(items) + 42\n\n\nasync def refund_window(days=30):\n"
        "    token = 'not-a-secret'\n    return days\n"
    ),
    "app/broken.py": "def broken(:\n    pass\n",
    "app/Ünïcode_Straße.py": "# Straße ﬃ\nVALUE = 7\n",
    "docs/millwright/notes.md": "# Notes\n\nRefund window is thirty days.\n\n   \nOrders ship weekly.\n",
    "README.md": "# Demo\nThe order service. Schema version 2.\npassword: hunter2\n",
    "package.json": '{"name": "demo", "version": "1.0.0"}\n',
    "Gemfile.lock": "GEM\n  specs:\n",
    "migrations/001_init.sql": "CREATE TABLE orders (id integer);\n",
    ".github/workflows/ci.yml": "on: push\njobs:\n  test:\n    runs-on: ubuntu-latest\n",
    "Jenkinsfile": "pipeline {}\n",
    "web/index.html": "<html><body>Order 1</body></html>\n",
    "web/release.html": "<html>release-history v3</html>\n",
    "config.toml": "[server]\nport = 8080\n",
    ".env": "SECRET=1\n",
    "data/big.json": "[" + ",".join(["1"] * 300000) + "]\n",
    "src/lib.rs": "pub enum Kind { A }\nconst LIMIT: u32 = 3;\n",
    "schema.graphql": "type Order { id: ID }\n",
}
GIT = ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"]
ENV = dict(PATH=os.environ["PATH"], HOME="/nonexistent", GIT_CONFIG_NOSYSTEM="1",
           GIT_CONFIG_GLOBAL="/dev/null", GIT_AUTHOR_DATE="@1700000000 +0000",
           GIT_COMMITTER_DATE="@1700000000 +0000", LC_ALL="C")


def make_repo(path, files):
    path.mkdir(parents=True)
    for name, text in files.items():
        f = path / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "Fixture"]):
        subprocess.run(GIT + ["-C", str(path)] + args, env=ENV, check=True)


fixture = home / "fixture"
make_repo(fixture / "app", FILES)
make_repo(fixture / "docs", {"guide.md": "# Guide\nRead the order guide.\n"})
(fixture / "plain").mkdir()
for hook in ("pre-commit", "post-merge", ".hidden"):
    (fixture / "app" / ".git" / "hooks" / hook).write_text("#!/bin/sh\n")

c = Context(home, "seed")
knowledge.handle(c, "project.adopt", dict(
    id="demo", repos={"app": str(fixture / "app"), "docs": str(fixture / "docs"),
                      "lost": str(fixture / "missing")}))
c.put("project", "other", dict(project="other", schema=1, repos={}, branch="main", policy={}, mirrors={},
                               inventory={}, gaps={}, managed=False, issue_ownership="factory",
                               dependencies={}))
for tid, project, extra in (
    ("t1", "demo", {}),
    ("t2", "demo", {}),
    ("t3", "other", {}),
    ("t4", "demo", dict(prd="prd-1", prd_revision=1, scope=["app/main.py"], requirements=["r1"])),
    ("t5", "demo", dict(prd="prd-1", prd_revision=1, scope=["app/main.py"], requirements=["r2"],
                        state="cancelled")),
    ("t6", "demo", dict(prd="prd-1", prd_revision=1, scope=["web/**"], requirements=["r2"])),
    ("t7", "demo", dict(rules=["order"])),
):
    c.put("ticket", tid, dict(dict(project=project, title=f"Ticket {tid}", state="ready", rules=[]), **extra))
for cid, value, scope in (("seed-c1", 30, ["app/**"]), ("seed-c2", 60, ["app/**"]), ("seed-c3", 30, ["web/**"])):
    knowledge.handle(c, "claim.record", dict(project="demo", id=cid, rule="refund-window", scope=scope,
                                             value=value, source="seed", confidence="medium"))
c.put("candidate", "cand-1", dict(ticket="t7"))
c.put("release", "rel-1", dict(project="demo", manifest=dict(ticket="t7")))
c.unlock()
c.close()
