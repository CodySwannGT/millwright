"""Mirrors with embedded guidance in every state that #249 separates, adopted with an embedded mission.

Python's own `project.adopt` makes the mirrors and the index, and `mission.scan` proposes one ticket
per repository, so the requests in embedded.jsonl find tickets already open; refresh.jsonl scans
first instead. Ticket IDs are kept in the record `fixture/tickets`.

Projects:
- factory: one mirror per drift: current, behind, customized, unmanaged and each kind of unknown
  (an ambiguous or invalid receipt, a broken block, a missing or new path, unreadable guidance).
- upgrade: a behind mirror whose stored index came from another renderer (platform "0" * 64), so
  `embedded` rechecks the pinned commit (`source: pinned_preview`).
- moved: a mirror whose head moved after indexing, so the comparison is uncertain.
- gapped: a missing mirror (`gaps`), so the stale platform is not rechecked.
"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, str(root / "engine"))
from core import Context  # noqa: E402
import embedded  # noqa: E402

home = Path(os.environ["MW_HOME"]).resolve()
GIT = ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"]
ENV = dict(PATH=os.environ["PATH"], HOME="/nonexistent", GIT_CONFIG_NOSYSTEM="1",
           GIT_CONFIG_GLOBAL="/dev/null", GIT_AUTHOR_DATE="@1700000000 +0000",
           GIT_COMMITTER_DATE="@1700000000 +0000", LC_ALL="C")
MISSIONS = [dict(id="onboard", title="Onboard agents", needs=[dict(kind="embedded")])]
BEGIN, END = b"<!-- millwright:begin -->", b"<!-- millwright:end -->"


def git(path, *args):
    return subprocess.run(GIT + ["-C", str(path), *args], env=ENV, check=True,
                          capture_output=True).stdout.decode().strip()


def commit(path, message):
    git(path, "add", "-A")
    git(path, "commit", "-qm", message)


def repo(path, files):
    path.mkdir(parents=True)
    for name, data in files.items():
        f = path / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
    git(path, "init", "-q", "-b", "main")
    commit(path, "Fixture")


def embed(path):
    files = {n: d for n in embedded.PATHS if (d := embedded.read(path, n)) is not None}
    embedded.apply(path, files, embedded.project_files(files, root))
    commit(path, "Embed")


def receipt(path, change):
    f = path / ".agents/millwright.json"
    data = json.loads(f.read_bytes())
    change(data)
    f.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


def previous(path):
    """An earlier integration: the managed block holds an older mandate."""
    guide = path / "AGENTS.md"
    current = guide.read_bytes()
    old = BEGIN + b"\nEarlier mandate\n" + END
    guide.write_bytes(current.partition(BEGIN)[0] + old + current.partition(END)[2] + b"Trailing rules\n")

    def pin(data):
        data["managed"]["AGENTS.md"]["sha256"] = hashlib.sha256(old).hexdigest()
    receipt(path, pin)


fixture = home / "fixture"
made = {}


def make(name, files, *steps):
    path = fixture / name
    repo(path, files)
    for step in steps:
        step(path)
    if steps:
        commit(path, "Exercise one boundary")
    made[name] = str(path)
    return str(path)


def edit(name, old, new):
    def step(path):
        f = path / name
        f.write_bytes(f.read_bytes().replace(old, new))
    return step


def write(name, data):
    def step(path):
        f = path / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
    return step


def remove(name):
    return lambda path: (path / name).unlink()


def link(name, target):
    def step(path):
        (path / name).unlink()
        (path / name).symlink_to(target)
    return step


rules = {"AGENTS.md": b"Local rules\n"}
factory = dict(
    current=make("current", {"AGENTS.md": b"# My project\r\n"}, embed,
                 lambda p: (p / "AGENTS.md").write_bytes((p / "AGENTS.md").read_bytes() + b"\r\nLocal addition.\r\n")),
    behind=make("behind", {"AGENTS.md": b"Leading rules\n", "notes.md": b"Before\n"}, embed, previous),
    customized=make("customized", {"AGENTS.md": b"Rules\n"}, embed,
                    edit("AGENTS.md", b"millwright:begin -->", b"millwright:begin -->Local edit")),
    unmanaged=make("unmanaged", {"AGENTS.md": b"Unmanaged"}),
    ambiguous=make("ambiguous", rules, embed, edit(".agents/millwright.json", b"{", b'{"schema": 1,')),
    broken=make("broken", rules, embed, edit("AGENTS.md", END, b"")),
    endfirst=make("endfirst", rules, embed, edit("AGENTS.md", BEGIN, b"<!-- tmp -->"),
                  edit("AGENTS.md", END, BEGIN), edit("AGENTS.md", b"<!-- tmp -->", END)),
    extra=make("extra", rules, embed, write("AGENTS.override.md", b"Unmanaged override")),
    missing=make("missing", rules, embed, remove("AGENTS.md")),
    unreadable=make("unreadable", rules, embed, write("AGENTS.md", b"\x00")),
    latin=make("latin", rules, embed, write("CLAUDE.md", b"caf\xe9\n")),
    linked=make("linked", rules, embed, link("CLAUDE.md", "AGENTS.md")),
    parent=make("parent", {"AGENTS.md": b"Rules\n", ".claude": b"not a folder\n"}),
    blockskill=make("blockskill", rules, embed, lambda p: receipt(
        p, lambda d: d["managed"][".claude/skills/millwright/SKILL.md"].update(mode="block"))),
    shortsha=make("shortsha", rules, embed, lambda p: receipt(
        p, lambda d: d["managed"]["CLAUDE.md"].update(sha256=d["managed"]["CLAUDE.md"]["sha256"].upper()))),
    floatschema=make("floatschema", rules, embed, edit(".agents/millwright.json", b'"schema": 1', b'"schema": 1.0')),
    compact=make("compact", rules, embed, lambda p: (p / ".agents/millwright.json").write_text(
        json.dumps(json.loads((p / ".agents/millwright.json").read_bytes())))),
)
upgrade = make("upgrade", {"AGENTS.md": b"Leading rules\n"}, embed, previous)
moved = make("moved", {"AGENTS.md": b"Rules\n"}, embed,
             edit("AGENTS.md", b"millwright:begin -->", b"millwright:begin -->Local edit"))

c = Context(home, "seed")
c.call("project.adopt", dict(id="factory", repos=factory, missions=MISSIONS))
c.call("project.adopt", dict(id="upgrade", repos=dict(app=upgrade), missions=MISSIONS))
c.call("project.adopt", dict(id="moved", repos=dict(app=moved), missions=MISSIONS))
c.call("project.adopt", dict(id="gapped", repos=dict(app=moved, lost=str(fixture / "absent")),
                             missions=MISSIONS))
# refresh.seed.py leaves the first scans to the comparison (SCAN=False), so Rust creates the tickets.
for project in ("factory", "moved", "gapped") if globals().get("SCAN", True) else ():
    c.call("mission.scan", dict(project=project))
# By project and the last word of the title: a repository, or the reason of an unknown index.
tickets = {g["project"] + "/" + c.need("ticket", g["ticket"])["title"].rsplit(" ", 1)[-1]: g["ticket"]
           for g in c.all("mission_gap") if g.get("ticket")}
c.put("fixture", "tickets", tickets)
# The index of `upgrade` as an earlier renderer left it: unchanged pins, another platform.
idx = c.need("index", "upgrade")
index = json.loads(c.read(idx["readiness"]))
head = index["repositories"]["app"]["revision"]
index["repositories"]["app"] = dict(state="current", revision=head, paths=[])
c.put("index", "upgrade", dict(idx, readiness=c.blob(json.dumps(dict(index, platform="0" * 64)).encode())))
idx = c.need("index", "gapped")
index = json.loads(c.read(idx["readiness"]))
c.put("index", "gapped", dict(idx, readiness=c.blob(json.dumps(dict(index, platform="0" * 64)).encode())))
# The mirror of `moved` falls back one commit after its proposal.
mirror = c.need("project", "moved")["mirrors"]["app"]
git(mirror, "update-ref", "refs/heads/main", git(mirror, "rev-parse", "HEAD^"))
c.unlock()
c.close()
