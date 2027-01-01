"""What people said about answers (1.40.49, #264), for engine-rs/shadow/guardrails/people.jsonl.

Python's own `project.adopt` makes the mirror and a current index, so `guardrail.assess` and
`guardrail.correct` take their full path. The seed then leaves answers in the shapes that releases
before 1.40.49 wrote, which `recall` must hold against the event history on every read:

- running.recovery: an agent answer, a person's correction, then an older version's write over it
  (no `said`, no `recalled`). The person's word must come back.
- security.entry (new in 1.40.49): a person's direct answer from 1.40.46, which kept no `said`.
- code.unused: shared names from another project (`look_for`), a private name that must not leak,
  and a check that missed a planted fault.
- review.peer replaces review.independent, and the person spoke to the starting question.

The ci workflow runs `cargo +nightly udeps` and `uv run vulture`, which 1.40.49 counts as unused-code
tools. Clock: request N of people.jsonl runs at 1767000000 + 10 * N.
"""
import os
import subprocess
import sys
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, str(root / "engine"))
from core import Context  # noqa: E402
import guardrail_answers as answers  # noqa: E402

home = Path(os.environ["MW_HOME"]).resolve()
T0 = int(os.environ["MW_SHADOW_CLOCK"])
GIT = ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"]
ENV = dict(PATH=os.environ["PATH"], HOME="/nonexistent", GIT_CONFIG_NOSYSTEM="1",
           GIT_CONFIG_GLOBAL="/dev/null", GIT_AUTHOR_DATE="@1700000000 +0000",
           GIT_COMMITTER_DATE="@1700000000 +0000", LC_ALL="C")
FILES = {
    ".github/workflows/ci.yml": b"name: checks\non: push\njobs:\n  unused:\n    runs-on: ubuntu-24.04\n"
                                b"    steps:\n      - run: cargo +nightly udeps --all-targets\n"
                                b"      - run: uv run vulture src\n      - run: go tool deadcode ./...\n",
    "docs/restore.md": b"Restore the nightly backup into staging every month and record the result.\n",
    "src/app.py": b"def main():\n    return 1\n",
}

app = home / "fixture" / "app"
for name, data in FILES.items():
    f = app / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(data)
for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "Fixture"]):
    subprocess.run(GIT + ["-C", str(app), *args], env=ENV, check=True, capture_output=True)

c = Context(home, "seed")
policy = dict(checks=[dict(id="unit", cwd="app", argv=["python3", "-ISc", "print(1)"], cases=["a", "b"])])
c.call("project.adopt", dict(id="kept", repos=dict(app=str(app)), policy=policy,
                             missions=[dict(id="pay", title="Take card payment online",
                                           needs=[dict(kind="guardrail", id="running")])]))
p = c.need("project", "kept")
pins = answers._pins(p)
# A check that missed a planted fault: `unit` survived case b.
c.put("check_baseline", "b-1", dict(project="kept", tests=[dict(
    rule="unit", expected=["a", "b"], case_results={"a": "passed", "b": "passed"}, passed_cases=["a", "b"],
    state="passed", controls=[dict(case="a", outcome="detected", hits=1), dict(case="b", outcome="survived")])]))


def assess(**a):
    return c.call("guardrail.assess", dict(project="kept", **a))


def correct(**a):
    return c.call("guardrail.correct", dict(project="kept", **a))


def key(question, project="kept"):
    return answers.key(project, question)


# running.recovery: agent, then a person, then an older version that knew nothing of `said`.
first = assess(question="running.recovery", state="unknown", why="Backups exist. Nobody showed a restore.",
               respondent_kind="agent", ask_client="Has anyone restored a backup?")
told = correct(question="running.recovery", state="covered", said="We restore into staging every month.",
               look_for=["restore drill"], expected=first["rev"])
legacy = {k: v for k, v in told.items()
          if k not in ("said", "recalled", "own", "checks", "heard", "seen", "seen_risks", "id", "rev", "updated")}
c.put(answers.KIND, key("running.recovery"),
      dict(legacy, state="missing", why="An older version found nothing.", respondent_kind="agent"))

# security.entry: a person's own answer, as 1.40.46 stored it.
c.put(answers.KIND, key("security.entry"), dict(
    project="kept", area="security", question="security.entry", state="covered",
    why="Every engineer signs in with a named account that expires daily.", importance="high", evidence=[],
    respondent_kind="human", pins=pins, risks=[], signals=[]))

# code.unused: an agent answer citing the missed check, then a person's correction with a private name.
seen = assess(question="code.unused", state="covered", why="The workflow runs udeps and vulture.",
              respondent_kind="agent", evidence=[dict(kind="check", id="unit")])
correct(question="code.unused", state="partial", said="Only the Rust crates are checked.",
        look_for=["internal-sweeper"], expected=seen["rev"])
# Another project shares one name and keeps another to itself.
for name, shared in (("sharp-knife", True), ("secret-sauce", False)):
    c.put(answers.KIND, key("code.unused", "elsewhere-" + name), dict(
        project="elsewhere-" + name, area="code", question="code.unused", state="covered", why="Seeded.",
        importance="medium", evidence=[], respondent_kind="human", pins={}, risks=[], signals=[],
        recalled=True, said={"state": "covered", "note": "Seeded.", "at": T0 - 100, "until": T0 + 86400,
                             "risks": [], "known": [], "shared" if shared else "private": [name],
                             "private" if shared else "shared": [], "unrelated": []}))

# review.independent: a person spoke to the starting question before a custom one replaced it.
start = correct(question="review.independent", state="missing", said="Nobody reviews hotfixes.")
c.put("fixture", "revisions", dict(recovery=c.need(answers.KIND, key("running.recovery"))["rev"],
                                   unused=c.need(answers.KIND, key("code.unused"))["rev"],
                                   independent=start["rev"]))
c.unlock()
c.close()
