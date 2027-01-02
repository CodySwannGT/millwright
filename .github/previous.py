"""Open durable work across a real upgrade and rollback, using only the two installed CLIs. Then have the published one
take in the candidate's source, as a release does when it has the published program build the next one."""

import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path.cwd().resolve()
SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
try:
    from factory_common import SIGNER
    import update_host
finally:
    sys.path.pop(0)


def require(test, context):
    if not test:
        raise AssertionError(context)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def download(what, get, *args):
    """A dropped connection says nothing about the candidate. Try again, then say plainly what could not be had."""
    for pause in (2, 5, 15, 30, None):
        try:
            if found := get(*args):
                return found
            problem = "GitHub named no release"
        except (OSError, http.client.HTTPException) as error:
            problem = f"{type(error).__name__}: {error}"
        if pause is None:
            print(f"::error::Could not obtain the published release ({what}): {problem}. The upgrade check did not run.", flush=True)
            sys.exit(1)
        print(f"Download of {what} failed ({problem}). Next try in {pause} s", flush=True)
        time.sleep(pause)


def fetch(url, limit):
    return download(url.rsplit("/", 1)[-1], update_host.fetch, url, limit)[1]


def selected():
    tag = download("its version", update_host.latest_tag)
    base = update_host.RELEASES + "download/" + tag + "/"
    key = fetch(base + "trust.pem", 4096)
    require(digest(key) == SIGNER, "unexpected release key")
    asset = {"Linux": "linux-x86_64-stable", "Darwin": "stable"}[platform.system()]
    body = fetch(base + asset + ".json", 16384)
    signature = fetch(base + asset + ".sig", 256)
    manifest = update_host.verify(dict(keys={SIGNER: key.decode()}, revoked=[]), body, signature)
    require(manifest["version"] == "millwright " + tag[1:] and manifest["dirty"] is False, tag)
    require(re.fullmatch("[0-9a-f]{40}", manifest["revision"]), "missing source commit")
    return base, manifest, {"trust.pem": key, "stable.json": body, "stable.sig": signature}


def run(*args, **kwargs):
    return subprocess.run(args, stdout=subprocess.PIPE, check=True, text=True, timeout=120, **kwargs).stdout.strip()


def installed(path):
    root = path.resolve(strict=True)
    install = json.loads((root.parent.parent / "install.json").read_bytes())
    active = install["active"]
    manifest = install["versions"][active]
    require(root.name == install["healthy"] == active == manifest["sha256"], "wrong active installation")
    require(manifest["dirty"] is False and manifest["expires"] > time.time(), "unusable installation")
    require(update_host.inventory(root) == manifest["files"], "installed files changed")
    binary = root / "bin/millwright"
    require(run(binary, "--version") == manifest["version"], "wrong binary")
    return binary, manifest


def previous(root, selection):
    base, manifest, files = selection
    tar = manifest["sha256"] + ".tar.gz"
    package = fetch(base + tar, update_host.LIMIT)
    require(digest(package) == manifest["sha256"], "package changed")
    feed = root / "feed"
    feed.mkdir()
    for name, body in {**files, tar: package}.items():
        (feed / name).write_bytes(body)
    prefix = root / "previous"
    run(sys.executable, "-IB", ROOT / "scripts/release.py", "install", "--prefix", prefix, "--feed", feed,
        "--trust", feed / "trust.pem")
    binary, active = installed(prefix / "current")
    require(active == manifest, "installation differs from signed release")
    return binary


def client(binary, home):
    def call(op, **args):
        request = json.dumps(dict(schema=1, op=op, args=args))
        result = subprocess.run([binary, "rpc"], input=request, text=True, cwd=home.parent,
                                env=dict(PATH=os.environ["PATH"], HOME=str(home.parent), MW_HOME=str(home)),
                                capture_output=True, timeout=90)
        try:
            reply = json.loads(result.stdout)
        except ValueError:
            raise AssertionError((home.name, op, "invalid reply", result.returncode, None)) from None
        require(result.returncode == 0 and reply["ok"] is True,
                (home.name, op, reply.get("reason"), result.returncode, reply.get("message")))
        return reply["result"]

    return call


def git(path, *args):
    return run("git", "-C", path, "-c", "user.name=Checks", "-c", "user.email=test@example.invalid",
               "-c", "commit.gpgsign=false", *args)


def repository(path):
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    commits = []
    for name, text in [("text.md", "old"), ("one.md", "Monday"), ("two.md", "Friday")]:
        (path / name).write_text(text + "\n")
        git(path, "add", name)
        git(path, "commit", "-qm", "Add " + name)
        commits.append(git(path, "rev-parse", "HEAD"))
    return commits[1:]


def pair(home, binaries, source):
    old, new = [client(binary, home) for binary in binaries]
    old("setup")
    old("project.adopt", id="guide", repos={"app": str(source)}, policy={"static_only": True})
    return old, new


STATES = ("submitted", "refined", "planning", "implementing", "verifying", "integrating", "staging",
          "integrated", "observing", "waiting", "ready", "suspended", "repair")


def prepare(old, state):
    goal = "Update the guide"
    rule = dict(path="app/text.md", equals="other\n" if state == "repair" else "new\n")
    patch = "--- a/text.md\n+++ b/text.md\n@@ -1 +1 @@\n-old\n+new\n"
    ticket = old("ticket.submit", project="guide", title=goal, scope=["app/**"], authorized=True,
                 acceptance=[goal], verification={goal: rule}, canary=state == "observing", edits=[{"app": patch}])
    key = ticket["id"]
    if state == "refined":
        old("ticket.revise", ticket=key, expected=ticket["rev"], changes={"priority": 3})
    elif state == "planning":
        old("claim", ticket=key)
    elif state in ("waiting", "ready", "suspended"):
        attempt = old("run", ticket=key, until="commit")["attempt"]
        path = old("record", kind="workspace", id=attempt)["paths"]["app"]
        wait = dict(project="guide", repo="app", commit=git(path, "rev-parse", "HEAD"), run="7", number=1, check="test")
        fence = old("record", kind="attempt", id=attempt)["fence"]
        old("suspend", attempt=attempt, fence=fence, wait=wait)
        if state != "waiting":
            old("callback", **wait, result="success" if state == "ready" else "failure")
    elif state == "integrated":
        candidate = old("run", ticket=key, until="verify")["candidate"]
        old("git.land", candidate=candidate, defer_release=True)
    elif state in ("repair", "observing"):
        old("run", ticket=key)
    elif state != "submitted":
        stop = dict(implementing="planning", verifying="commit", integrating="verify", staging="land")
        old("run", ticket=key, until=stop[state])
    before = old("status", ticket=key)
    require(before["state"] == state and before["hold"] is False, (state, before.get("state"), before.get("cause")))
    return before


def same(before, after, context):
    # Permit new fields but no losses or type changes in the existing record.
    require(json.dumps({k: after[k] for k in before}, sort_keys=True) == json.dumps(before, sort_keys=True), context)


def ticket(old, new, state):
    saved = prepare(old, state)
    key = saved["id"]

    def history(read):
        page = read("ticket.timeline", ticket=key)
        require(page["ticket"] == key and page["next"] is None, ("incomplete history", state))
        return page["entries"]

    previous = history(old)
    require(previous and previous[-1]["rev"] == saved["rev"], ("stale history", state))
    same(saved, new("status", ticket=key), ("upgrade", state))
    changed = new("ticket.hold", ticket=key, expected=saved["rev"], hold=True)
    expected = dict(saved, rev=saved["rev"] + 1, hold=True, updated=changed["updated"])
    same(expected, changed, ("hold", state))
    for which, read in [("new", new), ("rollback", old)]:
        same(expected, read("status", ticket=key), (which, state))
        events = history(read)
        require(len(events) == len(previous) + 1, (which, state, "event count"))
        for earlier, current in zip(previous, events[:-1], strict=True):
            same(earlier, current, (which, state, "history"))
        same(dict(hold=True, state=state, rev=expected["rev"]), events[-1], (which, state, "last change"))
    print("Ticket held and read back on both versions", state, flush=True)


def project(old, new):
    before = old("record", kind="project", id="guide")
    same(before, new("record", kind="project", id="guide"), "project upgrade")
    policy = dict(before["policy"], timeout=71)
    changed = new("project.policy", project="guide", expected=before["rev"], policy=policy)
    require(changed["rev"] == before["rev"] + 1 and changed["policy"]["timeout"] == 71, "project policy")
    for read in (new, old):
        same(changed, read("record", kind="project", id="guide"), "project policy readback")


def readiness(old, new):
    def question(read):
        view = read("quality.guardrails", project="guide")
        return next(item for item in view["areas"]["security"]["questions"] if item["id"] == "security.attack")

    old("ontology.index", project="guide")
    first = old("guardrail.assess", project="guide", question="security.attack", why="No test in this source.",
                state="missing")
    previous = old("guardrail.correct", project="guide", question="security.attack", expected=first["rev"],
                   state="covered", said="The exercise runs externally.", look_for=["exercise"])
    same(previous, new("record", kind="guardrail_answer", id=previous["id"]), "stored correction")
    for read in (old, new):
        q = question(read)
        require(q["revision"] == previous["rev"] and q["recorded"] == "missing", "assessment")
        require(q["said"]["state"] == "covered" and q["said"]["note"] == "The exercise runs externally.", "correction")
    revised = new("guardrail.correct", project="guide", question="security.attack", expected=previous["rev"],
                  state="missing", said="The external run stopped.")
    require(revised["rev"] == previous["rev"] + 1 and revised["said"]["private"] == ["exercise"],
            "correction revision and search hints")
    for read in (new, old):
        q = question(read)
        require(q["revision"] == revised["rev"] and q["said"]["state"] == "missing", "correction readback")
        require(q["said"]["note"] == "The external run stopped.", "changed statement")
        same(revised, read("record", kind="guardrail_answer", id=previous["id"]), "revised correction")
    withdrawn = new("guardrail.correct", project="guide", question="security.attack", expected=revised["rev"],
                    state="unknown", said="Withdraw that statement.")
    require(withdrawn["rev"] == revised["rev"] + 1, "withdrawal revision")
    for read in (new, old):
        q = question(read)
        require(q["revision"] == withdrawn["rev"] and not q.get("said"), "withdrawal readback")
        same(withdrawn, read("record", kind="guardrail_answer", id=previous["id"]), "stored withdrawal")


def intake(old, new, commits, folder):
    tasks = [dict(id=f"change{i}", repo="app", done=ref, ask=f"Write note {i}.") for i, ref in enumerate(commits)]
    old("intake.tasks", project="guide", session="picker", tasks=tasks, expected=0)

    def attempt(read, question, note):
        return read("intake.attempt", round=question["id"], expected=question["rev"],
                    task=question["task"], summary=note, guesses=[])

    one = old("intake.begin", project="guide", session="writer", output=str(folder / "one"))
    saved = attempt(old, one, "First note written.")
    require(saved["tasks_left"] == 1, "incomplete round")
    before = old("record", kind="intake_round", id=one["id"])
    same(before, new("record", kind="intake_round", id=one["id"]), "round in progress")
    two = new("intake.begin", project="guide", session="writer", output=str(folder / "two"))
    same({k: v for k, v in saved.items() if k != "tasks_left"}, two, "continue previous round")
    require({one["task"], two["task"]} == {row["id"] for row in tasks}, "next assignment")
    done = attempt(new, two, "Second note written.")
    require(done["tasks_left"] == 0 and done["state"] == "tried", "complete round")
    row = new("record", kind="intake_round", id=one["id"])
    require([v["summary"] for v in row["attempts"]] == ["First note written.", "Second note written."], "attempts")
    same(row, old("record", kind="intake_round", id=one["id"]), "round on rollback")
    results = [dict(task=q["task"], result="done", wrong=[]) for q in (one, two)]
    grade = old("intake.grade", round=done["id"], expected=done["rev"], session="grader", results=results)
    checked = new("record", kind="intake_round", id=one["id"])
    require(checked["rev"] == grade["rev"] and checked["grade"]["clean"] is True, "rollback grade")


# Each version's own engine reads a made-up tracker. The two commands cannot be given one.
TRACKER = """
import json, sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import core, signals
c, again = core.Context(Path(sys.argv[2]), core.uid(), True), sys.argv[3] == "again"
if not again:
    c.call("integrations.configure", dict(project="guide", id="tracker", provider="linear", origin="https://example.invalid",
                                          consent=True, hosted=True, target="team", actions=["sync"]))
    setting = dict(project="guide", tickets="ask", hold=["Later"], expected=0)
    c.call("start.set", dict(setting, approve=c.call("start.set", setting)["approve"]))
rows = [dict(id=key, title="Update " + key, description="", updatedAt="2026-01-0%dT00:00:00Z" % (1 + again), priority=1, externalUserCreator=None,
             state=dict(name=status, type="unstarted")) for key, status in (("kept", "Later"), ("both", "Later"), ("free", "Todo"))]
reply = dict(data=dict(team=dict(defaultIssueState=dict(name="Todo"),
                                 issues=dict(nodes=rows, pageInfo=dict(hasNextPage=False, endCursor=None)))))
with patch.object(signals, "http", return_value=reply):
    assert c.call("integrations.sync", dict(id="tracker"))["complete"]
found = {}
for t in c.all("ticket") if not again else ():
    goal = t["title"]
    t = c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(
        scope=["app/**"], acceptance=[goal], verification={goal: dict(path="app/text.md", equals="new\\n")}, authorized=True)))
    found[goal.split()[1]] = t["id"]
c.unlock()
c.close()
print(json.dumps(found))
"""


def tracker_hold(home, engine, old, new):
    """An approved ticket that its status keeps back must stay back on the published version, which may not read any."""
    found = json.loads(run(sys.executable, "-IB", "-c", TRACKER, ROOT / "engine", home, "first"))
    kept = {"held", "on_hold"}
    held = new("ticket.hold", ticket=found["both"], expected=new("status", ticket=found["both"])["rev"], hold=True)
    require(held["hold"] is True, ("owner hold", held["hold"]))
    for which, read in [("new", new), ("rollback", old)]:
        reasons = {key: set(read("explain", ticket=found[key])["reasons"]) for key in found}
        require(reasons["kept"] & kept and not reasons["free"] & kept, (which, "tracker hold", reasons))

    def refused(key):
        try:
            old("claim", ticket=found[key])
        except AssertionError as error:
            require(error.args[0][1] == "claim", error.args)
        else:
            raise AssertionError("the published version started a ticket that its status keeps back: " + key)

    refused("kept")
    # The other approved ticket starts there, so nothing but the status held the first one.
    require(old("claim", ticket=found["free"])["ticket"] == found["free"], "the free ticket did not start")
    # Back on the candidate, before it has read anything itself. The published version has just read the ticket anew.
    run(sys.executable, "-IB", "-c", TRACKER, engine, home, "again")
    kept_back = new("explain", ticket=found["kept"])["reasons"]
    require("on_hold" in kept_back, ("return", "tracker hold", kept_back))
    # The owner lifts only their own hold. That holds here and after one more rollback.
    new("ticket.hold", ticket=found["both"], expected=new("status", ticket=found["both"])["rev"], hold=False)
    kept_back = new("explain", ticket=found["both"])["reasons"]
    require("on_hold" in kept_back, ("lifted", "tracker hold", kept_back))
    refused("both")
    print("A ticket on hold in the tracker stayed back on both versions and on the way back", flush=True)


def exercise(root, old, new):
    repo = root / "guide"
    commits = repository(repo)
    for state in STATES:
        ticket(*pair(root / state, (old, new), repo), state)
    a, b = pair(root / "project", (old, new), repo)
    project(a, b)
    readiness(a, b)
    intake(a, b, commits, root)
    a, b = pair(root / "tracker", (old, new), repo)
    tracker_hold(root / "tracker", old.parents[1] / "engine", a, b)

    # A candidate misreading an in-flight ticket as ready must fail the same comparison.
    a, b = pair(root / "control", (old, new), repo)

    def broken(op, **args):
        result = b(op, **args)
        return dict(result, state="ready") if op == "status" else result

    try:
        ticket(a, broken, "verifying")
    except AssertionError as error:
        if error.args != (("upgrade", "verifying"),):
            raise
    else:
        raise AssertionError("a misread ticket passed the upgrade check")
    print("Rejected a candidate that read verifying as ready", flush=True)


def source(root, old, published):
    """The published program commits everything that changed since its own version, or names the file that it refuses."""
    repo = root / "source.git"
    run("git", "init", "-q", "--bare", "-b", "main", repo)

    def get():
        try:
            run("git", "-C", repo, "fetch", "-q", "--depth", "1", update_host.RELEASES.removesuffix("/releases/"),
                published + ":refs/heads/main")
            return True
        except subprocess.SubprocessError as error:
            raise OSError(f"git fetch: {error}") from None

    download("its source", get)
    run("git", "-C", repo, "fetch", "-q", "--depth", "1", SOURCE.as_uri(), "HEAD:refs/heads/candidate")
    diff = ("git", "-C", repo, "diff", "--no-ext-diff", "--no-textconv", "--no-renames")
    paths = run(*diff, "--name-only", "-z", "main", "candidate", "--").split("\0")[:-1]
    if not paths:
        print("Nothing changed since the published version, so there is nothing to take in", flush=True)
        return
    patch = subprocess.run([*diff, "--binary", "main", "candidate", "--"], stdout=subprocess.PIPE, check=True, timeout=120)
    try:
        patch = patch.stdout.decode()
    except UnicodeDecodeError as error:
        before = patch.stdout[:error.start].rpartition(b"\ndiff --git ")[2].partition(b"\n")[0].decode(errors="replace")
        raise AssertionError("not UTF-8, so a release could not hand it over: " + before) from None
    take = client(old, root / "source")
    take("setup")
    take("project.adopt", id="source", repos={"app": str(repo)}, policy={"static_only": True})

    def commit(title, paths, patch):
        ticket = take("ticket.submit", project="source", title=title, scope=["app/" + path for path in paths], authorized=True,
                      acceptance=[title], verification={title: dict(path="app/" + paths[0], equals="")}, edits=[{"app": patch}])
        return take("run", ticket=ticket["id"], until="commit")

    # A published program that says, typed, that it takes a change from a file gets it so: one request holds 16 MiB at
    # most. One that does not say so gets it inline, as before (1.40.76 and earlier), whatever its descriptions say.
    feature = take("help").get("features", {}).get("edit_file")
    if files := feature is not None:
        require(type(feature.get("max_bytes")) is int, ("edit_file", feature))
        require(len(patch.encode()) <= feature["max_bytes"], ("a change larger than the published program takes",
                                                             len(patch.encode()), feature["max_bytes"]))
        handed = root / "change.patch"
        handed.write_text(patch)
        change = dict(file=str(handed), sha256=digest(patch.encode()))
        try:
            commit("Take in a file that is not the one named", paths, dict(change, sha256=digest(b"another")))
        except AssertionError as error:
            require(error.args[0][1:3] == ("ticket.submit", "edit_file_changed"), error.args)
        else:
            raise AssertionError("the published program took in a file that is not the one named")
        print("The published program refused a file that is not the one named", flush=True)
    else:
        change = patch

    # Built here, so that this file does not hold what the published program refuses.
    planted = "ghp" + "_" + digest(b"planted")[:36]
    try:
        commit("Plant a credential", ["planted.txt"], "diff --git a/planted.txt b/planted.txt\nnew file mode 100644\n"
               "--- /dev/null\n+++ b/planted.txt\n@@ -0,0 +1 @@\n+" + planted + "\n")
    except AssertionError as error:
        require(error.args[0][1:] == ("run", "private_file", 1, "planted.txt"), error.args)
    else:
        raise AssertionError("the published program took in a planted credential")
    print("The published program refused a planted credential", flush=True)
    try:
        commit("Take in this source", paths, change)
    except AssertionError as error:
        _, _, reason, _, message = error.args[0]
        print(f"::error::The published program refuses this source ({reason}): {message}. A release would stop here. Change what "
              "it refuses. A new rule in this source does not help, because the published program does not have it yet.", flush=True)
        raise
    print("The published program took in the", len(paths), "files that changed since its version",
          f"from a file of {len(patch.encode()) / (1 << 20):.2f} MiB" if files else "inline", flush=True)


def main():
    started = time.monotonic()
    candidate, current = installed(ROOT)
    if "GITHUB_SHA" in os.environ:
        require(current["revision"] == os.environ["GITHUB_SHA"], "wrong candidate commit")
    selection = selected()
    prior = selection[1]
    if prior["revision"] == current["revision"]:
        print("This is the source of the published release", prior["version"], "itself. There is no change to check.", flush=True)
        return
    require(prior["sha256"] != current["sha256"], "same build twice")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        old = previous(root, selection)
        print("Published writer", prior["version"], prior["revision"], prior["sha256"], flush=True)
        print("Candidate", current["version"], current["revision"], current["sha256"], flush=True)
        prepared = time.monotonic()
        exercise(root, old, candidate)
        source(root, old, prior["revision"])
        finished = time.monotonic()
        require(installed(old.parents[1]) == (old, prior), "previous installation changed")
        require(installed(ROOT) == (candidate, current), "candidate installation changed")
        require(selected() == selection, "published release changed during checks")
        print("Both versions read the project, readiness answer, intake round and", len(STATES), "unfinished states")
        print("Setup %.2fs, scenarios %.2fs, confirmation %.2fs" %
              (prepared - started, finished - prepared, time.monotonic() - finished))


if __name__ == "__main__":
    main()
