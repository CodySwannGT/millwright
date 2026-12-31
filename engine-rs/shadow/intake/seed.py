"""Synthetic history, an adopted project, tickets and session files for engine-rs/shadow/intake.

The source repositories live inside the home (`fixture/app`, `fixture/docs`), so both twins read
the same commits through the mirrors Python's own `project.adopt` makes. Commit times are fixed,
so every commit ID is the same on each run; the request files quote them. Session reports and
spreadsheets are written under `fixture/files`, which requests name as `<<HOME>>/fixture/files/...`.
A fixture's own `NAME.seed.py` may import this file and add state no request can create.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402
import knowledge  # noqa: E402

home = Path(os.environ["MW_HOME"]).resolve()
fixture = home / "fixture"
GIT = ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"]
ENV = dict(PATH=os.environ["PATH"], HOME="/nonexistent", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
           LC_ALL="C")
SEED_CLOCK = os.environ["MW_SHADOW_CLOCK"]
tick = [1766000000]


def git(repo, *args):
    # python_entry dates each commit from the clock; move it so commits differ in time.
    tick[0] += 1000
    os.environ["MW_SHADOW_CLOCK"] = str(tick[0])
    out = subprocess.run(GIT + ["-C", str(repo), *args], env=ENV, check=True, capture_output=True)
    return out.stdout.decode().strip()


def write(repo, files):
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def commit(repo, message, files=None, *extra):
    write(repo, files or {})
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message, *extra)
    return git(repo, "rev-parse", "HEAD")


app = fixture / "app"
app.mkdir(parents=True)
git(app, "init", "-q", "-b", "main")
GUIDE = "# Guide\n\nDeploys run from main.\nTests run with make test.\n"
C = {}
write(app, {
    "README.md": "# App\nThe order service.\n", "src/app.py": "x = 1\n", "docs/guide.md": GUIDE,
    ".env": "SECRET=1\n", "bin/run.sh": "#!/bin/sh\necho run\n", "tools/ünïcode.md": "# Ünïcode\n",
    "notes/CHANGELOG.md": "# Changes\n",
})
(app / "bin/run.sh").chmod(0o755)
os.symlink("README.md", app / "link.md")
C["start"] = commit(app, "Start")
C["login"] = commit(app, "Fix login", {"src/app.py": "x = 2\n"})
C["cache"] = commit(app, "Add cache", {"src/cache.py": "CACHE = 10\n"})
C["guide"] = commit(app, "Describe releases", {"docs/guide.md": GUIDE + "Releases are tagged on Fridays.\n"})
git(app, "checkout", "-q", "-b", "feat")
C["feature"] = commit(app, "Add feature", {"src/feature.py": "ON = True\n"})
git(app, "checkout", "-q", "main")
C["readme"] = commit(app, "Readme", {"README.md": "# App\nThe order service.\nIt ships weekly.\n"})
tick[0] += 1000
os.environ["MW_SHADOW_CLOCK"] = str(tick[0])
subprocess.run(GIT + ["-C", str(app), "merge", "--no-ff", "-q", "-m", "Merge feat", "feat"], env=ENV, check=True)
C["merge"] = git(app, "rev-parse", "HEAD")
C["revert"] = commit(app, "Revert login", {"src/app.py": "x = 1\n"})
C["again"] = commit(app, "Fix login again", {"src/app.py": "x = 2\n"})
C["empty"] = commit(app, "Nothing", None, "--allow-empty")
C["notes"] = commit(app, "Notes", {"notes/CHANGELOG.md": "# Changes\n\n- Cache.\n", "src/cache.py": "CACHE = 20\n"})

docs = fixture / "docs"
docs.mkdir(parents=True)
git(docs, "init", "-q", "-b", "main")
C["handbook"] = commit(docs, "Handbook", {"handbook.md": "# Handbook\nOn call rotates weekly.\n"})
os.environ["MW_SHADOW_CLOCK"] = SEED_CLOCK

c = Context(home, "seed")
knowledge.handle(c, "project.adopt", dict(id="demo", repos={"app": str(app), "docs": str(docs)}))
c.put("project", "other", dict(project="other", schema=1, repos={}, branch="main", policy={}, mirrors={},
                               inventory={}, gaps={}, managed=False, issue_ownership="factory", dependencies={}))
c.put("candidate", "cand-docs", dict(changed={"app": ["docs/guide.md", "src/app.py"]}))
c.put("candidate", "cand-log", dict(changed={"app": ["notes/CHANGELOG.md", "src/cache.py"]}))
for tid, project, state, extra in (
    ("t-done", "demo", "completed", {}),
    ("t-watch", "demo", "observing", dict(candidate="cand-log")),
    ("t-docs", "demo", "completed", dict(candidate="cand-docs")),
    ("t-open", "demo", "ready", {}),
    ("t-other", "other", "completed", {}),
):
    c.put("ticket", tid, dict(project=project, title=f"Ticket {tid}", state=state, **extra))

files = fixture / "files"
files.mkdir()
(files / "commits.json").write_text(json.dumps(C, indent=1))


def report(name, data):
    (files / name).write_text(data if isinstance(data, str) else json.dumps(data))


report("attempt-cache.json", dict(summary="Added a cache module with a size limit.", guesses=["The limit is 10."],
                                  notes="kept for myself", patch="--- a/src/cache.py\n+++ b/src/cache.py\n"))
report("attempt-extra.json", dict(summary="Tried.", guesses=[], task="t-cache"))
report("grade.json", [dict(task="t-login", result="done", wrong=[], note="Matched the team.", score=5),
                      dict(task="t-cache", result="done", wrong=[], extra={"a": 1})])
report("finish.json", dict(
    ready=True, mood="fine",
    files=[dict(repo="app", path="docs/intake.md", why="New sessions did not know how deploys run.",
                text="# Intake\n\nDeploys run from main.\n", draft=True,
                sources=[dict(kind="source", repo="app", path="docs/guide.md", line=3, note="x"),
                         dict(kind="link", ref="https://example.com/runbook")])],
    questions=[dict(id="owner", ask="Who owns billing?", matters="Refunds stall without an owner.",
                    importance="low", guess="The payments team.", looked="docs/guide.md", extra=1)]))
report("not-json.json", "{nope")
report("list.json", [1, 2])
report("sets-round.json", dict(round="r", summary="x", guesses=[]))
report("big-int.json", dict(summary="x", guesses=[], n=10 ** 30))
(files / "latin1.json").write_bytes(b'{"summary": "caf\xe9", "guesses": []}')
(files / "link.json").symlink_to(files / "grade.json")
HEAD = ("Id,Version,How much it matters,Question,What goes wrong if nobody answers,Our best guess (may be wrong),"
        "Where we looked,\"What someone said before, and why we ask again\",Your answer (or: nobody knows),Answered by")
(files / "sheet.csv").write_text(
    "\ufeff" + HEAD + "\r\n"
    + "owner,1l,high,Who owns billing?,,,,,The payments team owns billing.,Ana\r\n"
    + "deploy-window,1h,high,,,,,,I don't know,Bob\r\n"
    + "ghost,1h,,,,,,,Something,Cy\r\n"
    + ",1h,,,,,,,orphan,\r\n")
(files / "sheet-semicolon.csv").write_text(HEAD.replace(",", ";") + "\nowner;2l;;;;;;;Nobody knows;Dee\n")
(files / "sheet-bad.csv").write_bytes(b"Id,Version\n\xff\n")
(files / "sheet-head.csv").write_text("Id,Version\nowner,1l\n")
c.unlock()
c.close()
