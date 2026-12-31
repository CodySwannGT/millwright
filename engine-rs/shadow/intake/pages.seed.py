"""Written pages in every state, two clean rounds and a graded one, on top of seed.py.

After the pages were written, people changed the repository: one page landed as written, one was
edited after landing, one was removed, one was replaced by another version, one is still only a
draft, one asks to remove a file, and one belongs to a repository the factory cannot read.
"""
import os
import runpy
import subprocess
from pathlib import Path

C = runpy.run_path(str(Path(__file__).parent / "seed.py"), run_name="__main__")["C"]
from core import Context, digest  # noqa: E402
import guardrail_answers as evidence  # noqa: E402
import intake  # noqa: E402

home = Path(os.environ["MW_HOME"]).resolve()
app = home / "fixture" / "app"
GIT = ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"]
ENV = dict(PATH=os.environ["PATH"], HOME="/nonexistent", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
           LC_ALL="C")
SEED_CLOCK = os.environ["MW_SHADOW_CLOCK"]
T0 = int(SEED_CLOCK)
tick = [1766500000]


def git(repo, *args, data=None):
    tick[0] += 1000
    os.environ["MW_SHADOW_CLOCK"] = str(tick[0])
    out = subprocess.run(GIT + ["-C", str(repo), *args], env=ENV, check=True, capture_output=True, input=data)
    os.environ["MW_SHADOW_CLOCK"] = SEED_CLOCK
    return out.stdout.decode().strip()


def commit(message, files):
    for name, text in files.items():
        path = app / name
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    git(app, "add", "-A")
    git(app, "commit", "-qm", message)
    return git(app, "rev-parse", "HEAD")


def oid(text):
    return git(app, "hash-object", "--stdin", data=text.encode())


c = Context(home, "seed")
p = c.get("project", "demo")
mirror = p["mirrors"]["app"]
intake.choose_tasks(c, p, dict(session="s-seed", tasks=[
    dict(id=name, repo="app", done=C[key], ask=f"Do what {name} did.")
    for name, key in (("t-login", "login"), ("t-cache", "cache"), ("t-guide", "guide"), ("t-merge", "merge"),
                      ("t-revert", "revert"), ("t-notes", "notes"))]))
TEXT = dict(landed="# Landed\nAs written.\n", edited="# Edited\nFirst words.\n", edited2="# Edited\nBetter words.\n",
            removed="# Removed\nOnce here.\n", theirs0="# Theirs\nOriginal.\n", ours="# Theirs\nOur draft.\n",
            theirs2="# Theirs\nTheir rewrite.\n", draft="# Draft\nOnly in the factory.\n",
            handbook="# Handbook\nOn call rotates weekly.\nPages go to the lead.\n", lost="# Lost\nUnreadable.\n")
since = git(app, "rev-parse", "HEAD")
commit("Theirs", {"docs/theirs.md": TEXT["theirs0"]})
written = git(app, "rev-parse", "HEAD")
commit("Land pages", {"docs/landed.md": TEXT["landed"], "docs/edited.md": TEXT["edited"],
                      "docs/removed.md": TEXT["removed"]})
cited = commit("Readme", {"README.md": "# App\nThe order service.\nIt ships weekly from main.\n"})
git(mirror, "fetch", "-q", str(app), "+main:main")
pins = evidence._pins(p)
source = evidence._evidence(c, p, pins, [dict(kind="source", repo="app", path="README.md", line=3, revision=cited)])
guide = evidence._evidence(c, p, pins, [dict(kind="source", repo="app", path="docs/guide.md", line=3,
                                             revision=cited)])
commit("People edit", {"docs/edited.md": TEXT["edited2"], "docs/removed.md": None, "docs/theirs.md": TEXT["theirs2"],
                       "README.md": "# App\nThe order service, rewritten.\n"})
git(mirror, "fetch", "-q", str(app), "+main:main")

c.put("intake_question", intake._key("demo", "owner"), dict(
    project="demo", key="owner", state="answered", round="r-a", importance="low", asked=T0 - 5000,
    ask="Who owns billing?", matters="Refunds stall.", version=1, answer="The payments team.", by="Ana",
    answered=T0 - 4000, weight="low"))
c.put("intake_question", intake._key("demo", "night"), dict(
    project="demo", key="night", state="open", round="r-b", importance="medium", asked=T0 - 3000,
    ask="What runs at night?", matters="Jobs collide.", version=2, answer="Backups.", by="Bob",
    answered=T0 - 2500, weight="high", reopen="New jobs were added."))

c.put("intake_question", intake._key("demo", "rated"), dict(
    project="demo", key="rated", state="open", round="r-b", importance="high", asked=T0 - 2900,
    ask="Which region hosts the data?", matters="Residency.", version=1, rated="Ana", weight="high"))
c.put("intake_question", intake._key("demo", "vendor"), dict(
    project="demo", key="vendor", state="open", round="r-b", importance="high", asked=T0 - 2800,
    ask="Which vendor sends invoices?", matters="Billing.", version=1))
c.put("intake_question", intake._key("demo", "font"), dict(
    project="demo", key="font", state="open", round="r-b", importance="low", asked=T0 - 2700,
    ask="Which font do emails use?", matters="Branding.", version=1))


def row(text, base, why, sources=(), at=since, **extra):
    return dict(dict(why=why, at=T0 - 3000, round="r-b", base=base, since=at,
                     text=c.blob(text.encode()) if text else None, sources=list(sources), earlier=[]), **extra)


changed = dict(kind="answer", id="owner", mark=digest("Someone else."))
files = {
    "app/docs/landed.md": row(TEXT["landed"], None, "Deploys.", source),
    "app/docs/edited.md": row(TEXT["edited"], None, "Edits.", guide + [changed]),
    "app/docs/removed.md": row(TEXT["removed"], None, "Gone."),
    "app/docs/theirs.md": row(TEXT["ours"], oid(TEXT["theirs0"]), "Conflict.", source, at=written,
                              earlier=[c.blob(b"# Theirs\nAn older draft.\n")]),
    "app/docs/draft.md": row(TEXT["draft"], None, "Only here.", [dict(kind="link", ref="https://x.example/a")]),
    "app/docs/guide.md": row(None, oid((app / "docs/guide.md").read_text()), "Folded into intake.md."),
    "docs/handbook.md": row(TEXT["handbook"], oid("# Handbook\nOn call rotates weekly.\n"), "Pages.",
                            at=C["handbook"]),
    "lost/notes.md": row(TEXT["lost"], None, "Lost.", source),
}
record = intake._record(c, "demo")
c.put("intake", "demo", dict(record, files=files), record["rev"])


def done(task):
    return dict(results=[dict(task=task, result="done", wrong=[])], clean=True, by="g-" + task, at=T0 - 100)


heard = {"owner": digest("The payments team."), "night": digest("Backups.")}
base = dict(project="demo", heard=heard, new_work=[], pins=pins, instructions="x", files=[], questions=[],
            claimed_ready=True)
for rid, number, tasks, state, began in (("r-a", 1, ["t-login", "t-cache"], "finished", T0 - 9000),
                                         ("r-b", 2, ["t-guide"], "finished", T0 - 7000),
                                         ("r-c", 3, ["t-merge"], "graded", T0 - 5000)):
    extra = dict(ended=began + 500, read=pins) if state == "finished" else {}
    c.put("intake_round", rid, dict(base, number=number, session="s-" + rid, state=state, began=began, tasks=tasks,
                                    attempts=[dict(task=t, summary="Did it.", guesses=[]) for t in tasks],
                                    grade=done(tasks[0]), seen=pins, **extra))
c.unlock()
c.close()
