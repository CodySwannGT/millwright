"""Test the build of each landing stage (engine-rs/LANDING.md), the configurations the releases of the series ship.

Usage:
  python3 -I -B engine-rs/tools/stages.py list
      The stages this tree carries, as JSON: every group of engine-rs/landing.json up to engine-rs/stage.
  python3 -I -B engine-rs/tools/stages.py matrix BRANCH
      The stage jobs for a branch or pull request, as JSON. On a landing branch the tree is a release, so each
      stage runs on it. Elsewhere each stage runs on its release's tree as landing.py cuts it, which is what
      ships, and the last stage runs on the branch's own tree as well.
  python3 -I -B engine-rs/tools/stages.py published FOLDER
      Install the published release into FOLDER, as .github/previous.py does, and print its binary. FOLDER/revision
      is the commit it was built from.
  python3 -I -B engine-rs/tools/stages.py cut STAGE PUBLISHED FOLDER
      Check out into FOLDER the tree of STAGE's release over the commit PUBLISHED, as landing.py cuts it, with main
      as HEAD last merged it (origin/main), and print FOLDER.
  python3 -I -B engine-rs/tools/stages.py run STAGE [--published BINARY]
      Build STAGE (MW_LANDING_STAGE) and run, against that build: every shadow fixture (engine-rs/shadow), the
      binary's engine_switch and preview_tunnel tests, and the Python differentials of the commands it has. With
      --published, each entry point that the stage leaves off must hand Python exactly what the published binary
      hands it. In the stage that switches on the operations group, an archive of each of that stage and the stage
      before must restore with the other (needs `age`).

Prints, for each shadow fixture, what Rust served and why it declined the rest. Exits 1 if anything failed.
"""
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
PLAN = json.loads((ROOT / "engine-rs/landing.json").read_text())
STAGE_FILE = "engine-rs/stage"
GROUPS = [g["name"] for g in PLAN["groups"]]


def stages():
    last = (ROOT / STAGE_FILE).read_text().strip()
    return GROUPS[:GROUPS.index(last) + 1]


def matrix(branch):
    found = stages()
    if branch.startswith("landing/"):
        return [dict(stage=s, tree="release") for s in found]
    return [dict(stage=s, tree="cut") for s in found] + [dict(stage=found[-1], tree="branch")]


def cut(stage, published, folder):
    def git(*args):
        return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True).stdout.strip()

    if git("rev-parse", "--is-shallow-repository") == "true":
        raise SystemExit("A cut needs the branch's whole history: this checkout is shallow")
    # A checkout of one branch has no origin/main, even with its full history: fetch it then.
    if subprocess.run(["git", "-C", str(ROOT), "rev-parse", "-q", "--verify", "origin/main^{commit}"],
                      capture_output=True).returncode:
        git("fetch", "-q", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
    merged = git("merge-base", "HEAD", "origin/main")
    with tempfile.TemporaryDirectory() as tmp:
        table = Path(tmp) / "releases.json"
        step("Cut the releases", [sys.executable, "-I", "-B", str(ROOT / "engine-rs/tools/landing.py"), published,
                                  merged, "HEAD", "--json", str(table)], check=True)
        commit = next(row["commit"] for row in json.loads(table.read_text()) if row["group"] == stage)
    git("worktree", "add", "--detach", str(folder), commit)
    print(folder)


def entries(stage):
    on = GROUPS[:GROUPS.index(stage) + 1]
    return {e for g in PLAN["groups"] if g["name"] in on for e in g.get("entries", [])}


def all_entries():
    return {e for g in PLAN["groups"] for e in g.get("entries", [])}


def step(title, args, env=None, cwd=ROOT, check=False):
    print(f"::group::{title}", flush=True)
    done = subprocess.run(args, cwd=cwd, env=env)
    print("::endgroup::", flush=True)
    if done.returncode and check:
        raise SystemExit(f"{title}: exit {done.returncode}")
    return done.returncode == 0


def build(stage, target=None):
    env = dict(os.environ, MW_LANDING_STAGE=stage)
    if target:
        env["CARGO_TARGET_DIR"] = str(target)
    step(f"Build stage {stage}", ["cargo", "build", "--locked", "-q", "-p", "millwright", "-p", "mw-shadow"], env, check=True)
    return env


def shadows(env):
    """Every fixture, with the module it belongs to as --owned. The tool fails an owned operation that this stage
    serves but Rust handed to Python, or one it served before its stage. MW_STAGE_JOBS modules run at once."""
    from concurrent.futures import ThreadPoolExecutor
    modules = sorted(p.name for p in (ROOT / "engine-rs/shadow").iterdir() if p.is_dir() and any(p.glob("*.jsonl")))
    # Built once here, so that the runs do not wait for each other's build.
    subprocess.run(["cargo", "build", "--locked", "-q", "-p", "mw-shadow"], cwd=ROOT / "engine-rs", env=env, check=True)

    def one(module):
        started = time.monotonic()
        done = subprocess.run(["sh", str(ROOT / "engine-rs/shadow/run.sh"), module], cwd=ROOT, env=env,
                              capture_output=True, text=True)
        print(f"shadow {module}: {'failed' if done.returncode else 'passed'} in {time.monotonic() - started:.0f} s",
              flush=True)
        return module, done

    failed, rows = [], []
    with ThreadPoolExecutor(max_workers=int(os.environ.get("MW_STAGE_JOBS", "1"))) as pool:
        results = list(pool.map(one, modules))
    for module, done in results:
        for line in done.stdout.splitlines():
            name, _, report = line.partition(" ")
            try:
                rows.append(dict(module=module, fixture=name, **json.loads(report)))
            except ValueError:
                print(line)
        if done.returncode:
            failed.append(module)
            print(f"shadow {module} failed:\n{done.stdout[-4000:]}{done.stderr[-4000:]}", flush=True)
    served = sum(r.get("served_by_rust", 0) for r in rows)
    declined = {}
    for r in rows:
        for code, n in r.get("declined", {}).items():
            declined[code] = declined.get(code, 0) + n
    print(f"Shadows: {len(rows)} fixtures, {served} requests served by Rust, declined {json.dumps(declined, sort_keys=True)}")
    for r in rows:
        if r.get("fell_back"):
            print(f"  {r['module']}/{r['fixture']}: to Python {json.dumps(r['fell_back'], sort_keys=True)}, "
                  f"declined {json.dumps(r.get('declined', {}), sort_keys=True)}")
    return failed


# Each Python differential and the entry point whose Rust it compares with the script.
DIFFERENTIALS = {
    "test_ci_engines": "ci", "checkout_ci_collect_engines": "ci", "test_enroll_engines": "enroll",
    "test_session_engines": "session", "test_gateway_engines": "gateway", "test_gateway_remote_engines": "gateway",
    "test_operator_engines": "operator", "test_evidence_engines": "metrics_page", "test_review_engines": "review",
    "test_quality_gate_engines": "quality_gate",
}
# New commands: before their stage they run the scripts they replace, which is what their differentials compare the
# binary with. So those run in every stage. An older command that is off hands the script its arguments, as the
# published binary does (published_check), and there is no Rust to compare.
NEW = {"metrics_page", "review", "quality_gate"}


def differentials(stage, env, binary):
    """The differentials of the entry points this stage switches on, and those of the new commands."""
    tests = ROOT / "tests"
    found = sorted(p.stem for p in [*tests.glob("test_*_engines.py"), *tests.glob("checkout_ci_collect_engines.py")])
    unknown = [n for n in found if n not in DIFFERENTIALS]
    if unknown:
        raise SystemExit(f"Differentials with no entry point in stages.py DIFFERENTIALS: {unknown}")
    names = [n for n in found if DIFFERENTIALS[n] in entries(stage) | NEW]
    # A release's own tree carries only the differentials of what it switches on: the others assert what the Rust does,
    # and would fail in the installed suite. An earlier stage's build of a later release's tree leaves some out.
    early = [n for n in found if n not in names]
    if early and (ROOT / STAGE_FILE).read_text().strip() == stage:
        raise SystemExit(f"Differentials in the tree of stage {stage} before their entry point: {early}")
    print(f"Differentials of stage {stage}: {' '.join(names)}", flush=True)
    # Scripts that call the controller look for bin/millwright in their checkout (scripts/ci_outcomes.py), as in an
    # installed copy. Give them this stage's binary for the run, unless the checkout has its own.
    link = ROOT / "bin/millwright"
    made = not os.path.lexists(link) and not (ROOT / "bin").exists()
    if made:
        link.parent.mkdir()
        link.symlink_to(binary)
    try:
        return step("Differentials", ["python3", "-B", "-m", "unittest", *names],
                    dict(env, MW_BIN=str(binary), MW_DEBUG_BIN=str(binary), PYTHONPATH=str(tests)), cwd=tests)
    finally:
        if made:
            link.unlink()
            link.parent.rmdir()


# ---- What an entry point that is off hands Python, against the published binary ----------------------------------

STUB = r'''#!{python} -I
import json, os, sys
data = sys.stdin.buffer.read() if not os.isatty(0) else b""
umask = os.umask(0); os.umask(umask)
row = dict(program={program!r}, argv=sys.argv[1:], cwd=os.getcwd(), umask=umask, stdin=data.decode(errors="replace"),
           env={{k: os.environ.get(k) for k in ("MW_HOME", "MW_ENGINE")}})
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps(row) + "\n")
words = " ".join(sys.argv)
if {program!r} == "ssh" or "controller.py" in words or "embedded.py" in words:
    print(json.dumps(dict(ok=True, schema=1, result=dict(url="http://127.0.0.1:4567/t", expires=1, stub=True))))
elif "ops_tunnel.py" in words:
    print(json.dumps(dict(url="http://127.0.0.1:1/", stub=True)))
else:
    print("stub")
sys.exit({code} if {program!r} == "python3" else 0)
'''

# Each invocation: the entry point that decides it, its arguments, and its standard input. `metrics page`, `review` and
# `quality-gate` are new: before their stage they run the scripts they replace (tests/test_*_engines.py). A fourth item
# is the stub python3's exit status, so that a changed exit status shows too.
INVOCATIONS = [
    ("controller", ["rpc"], {"schema": 1, "op": "status", "args": {}}),
    ("controller", ["rpc"], {"schema": 1, "op": "record", "args": {"kind": "ticket", "id": "x"}, "request": "r-1"}),
    ("controller", ["rpc"], {"schema": 1, "op": "ticket.submit", "args": {"project": "p", "title": "t"}}),
    ("controller", ["rpc"], {"schema": 1, "op": "health", "args": {}}),
    ("controller", ["status"], None),
    ("controller", ["--pretty", "status"], None),
    ("embed", ["embed", "status"], None),
    ("embed", ["embed", "plan"], None),
    ("tunnel", ["--host", "box", "preview", "--environment", "e", "--generation", "1"], None),
    ("ci", ["ci", "baseline", "--help"], None),
    ("ci", ["ci", "observe", "Sample/Garden", "--project", "garden", "--objective", "speed", "--record"], None),
    ("ci", ["ci", "collect", "--project", "garden", "--repository-id", "37"], None),
    ("enroll", ["enroll", "--help"], None),
    ("enroll", ["enroll", "--local", "Builder/Garden"], None),
    ("session", ["session", "--help"], None),
    ("session", ["session", "start", "--ticket", "T-1"], None),
    ("gateway", ["gateway", "--help"], None),
    ("gateway", ["gateway", "identity", "--home", "client"], None),
    ("operator", ["factory", "agent", "--help"], None),
    ("operator", ["factory", "agent", "install"], None),
    ("controller", ["status"], None, 2),
    ("ci", ["ci", "collect", "--project", "garden", "--repository-id", "37"], None, 2),
    ("ci", ["ci", "observe", "Sample/Garden", "--project", "garden", "--objective", "speed", "--record"], None, 1),
    ("enroll", ["enroll", "--local", "Builder/Garden"], None, 2),
    ("enroll", ["enroll", "--bogus"], None, 1),
    ("session", ["session", "start", "--ticket", "T-1"], None, 2),
    ("gateway", ["gateway", "identity", "--home", "client"], None, 2),
    ("operator", ["factory", "agent", "install"], None, 2),
]


def handed(binary, invocation, scratch):
    """What `binary` does for one invocation with stubs for python3 and ssh: its output, and what the stubs saw."""
    entry, args, stdin, code = (*invocation, 0)[:4]
    shutil.rmtree(scratch, ignore_errors=True)
    stubs, home, work = scratch / "stubs", scratch / "h/.millwright", scratch / "work"
    for d in (stubs, home, work):
        d.mkdir(parents=True)
    for d in (scratch, scratch / "h", home):
        d.chmod(0o700)
    subprocess.run(["git", "init", "-q"], cwd=work, check=True)
    for program in ("python3", "ssh"):
        path = stubs / program
        path.write_text(STUB.format(python=sys.executable, program=program, code=code))
        path.chmod(0o755)
    env = dict(PATH=f"{stubs}:{os.environ['PATH']}", HOME=str(scratch / "h"), MW_HOME=str(home),
               STUB_LOG=str(scratch / "log"))
    done = subprocess.run([str(binary), *args], cwd=work, env=env, capture_output=True, timeout=60,
                          input=json.dumps(stdin).encode() if stdin is not None else b"")
    root = str(Path(binary).resolve().parents[1])
    if Path(root).name == "target":
        root = str(Path(root).parent)
    log = (scratch / "log").read_text() if (scratch / "log").exists() else ""
    files = sorted((str(p.relative_to(scratch)), stat.S_IMODE(p.lstat().st_mode)) for p in scratch.rglob("*")
                   if "/.git" not in str(p) and p.name != "log")

    def plain(text):
        return text.replace(root, "<root>").replace(str(scratch), "<scratch>")

    return dict(code=done.returncode, stdout=plain(done.stdout.decode(errors="replace")),
                stderr=plain(done.stderr.decode(errors="replace")), handed=plain(log), files=files)


def published_check(stage, candidate, published):
    off = all_entries() - entries(stage)
    failed = []
    with tempfile.TemporaryDirectory() as tmp:
        for n, invocation in enumerate(INVOCATIONS):
            if invocation[0] not in off:
                continue
            old = handed(published, invocation, Path(tmp) / f"{n}-published")
            new = handed(candidate, invocation, Path(tmp) / f"{n}-candidate")
            records = [f for f, _ in new["files"] if "engine-fallbacks" in f]
            if old != new or records:
                failed.append(" ".join(invocation[1]) + (f" (python3 exits {invocation[3]})" if invocation[3:] else ""))
                print(f"Differs from the published binary: {invocation[1]}\n published {json.dumps(old)}\n "
                      f"candidate {json.dumps(new)}", flush=True)
    checked = sum(1 for i in INVOCATIONS if i[0] in off)
    print(f"Published comparison: {checked} invocations of entry points this stage leaves off, {len(failed)} differ")
    return failed


# ---- Backups across the stage that switches on the operations group ----------------------------------------------

def rpc(binary, home, op, **args):
    done = subprocess.run([str(binary), "rpc"], input=json.dumps(dict(schema=1, op=op, args=args)), text=True,
                          capture_output=True, env=dict(PATH=os.environ["PATH"], HOME=str(home.parent), MW_HOME=str(home)),
                          cwd=home.parent, timeout=300)
    reply = json.loads(done.stdout)
    if reply.get("ok") is not True:
        raise AssertionError((op, reply))
    return reply["result"]


def rows(home):
    import sqlite3
    db = sqlite3.connect(f"file:{home / 'state.db'}?mode=ro", uri=True)
    try:
        return sorted(db.execute("select kind, id from records").fetchall())
    finally:
        db.close()


def home_at(folder):
    folder.mkdir(parents=True)
    folder.chmod(0o700)
    return folder / "home"


def backups(stage, current):
    """An archive of this stage restored by the stage before, and the reverse, into fresh homes."""
    before = GROUPS[GROUPS.index(stage) - 1]
    target = ROOT / "target/stage-before"
    build(before, target)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        # The binary finds its engine beside it: bin/millwright in an installed copy, target/debug in the checkout.
        # Give the earlier stage's binary an installed copy of this checkout.
        install = tmp / "before-install"
        (install / "bin").mkdir(parents=True)
        for entry in ROOT.iterdir():
            if entry.name not in ("target", "bin", ".git"):
                (install / entry.name).symlink_to(entry)
        shutil.copy2(target / "debug/millwright", install / "bin/millwright")
        binaries = {stage: current, before: install / "bin/millwright"}
        key = tmp / "key.txt"
        subprocess.run(["age-keygen", "-o", key], check=True, capture_output=True)
        key.chmod(0o600)
        recipient = subprocess.run(["age-keygen", "-y", key], check=True, capture_output=True, text=True).stdout.strip()
        for maker, reader in ((stage, before), (before, stage)):
            source = home_at(tmp / f"{maker}-source")
            rpc(binaries[maker], source, "setup")
            rpc(binaries[maker], source, "profile.put", id="kept", provider="external", authorized=True,
                model="m", expected_cost=0.002, argv=["true"], expires=int(time.time()) + 3600,
                image="python@sha256:" + "5" * 64)
            archive = tmp / f"{maker}.age"
            made = rpc(binaries[maker], source, "backup", recipient=recipient, output=str(archive))
            fresh = home_at(tmp / f"{maker}-by-{reader}")
            rpc(binaries[reader], fresh, "setup")
            rpc(binaries[reader], fresh, "restore", file=str(archive), identity=str(key), sha256=made["sha256"])
            # The backup's own receipt is stored after the archive is sealed, so no archive holds it.
            missing = set(rows(source)) - set(rows(fresh)) - {("backup", made["id"])}
            if missing or ("profile", "kept") not in rows(fresh):
                raise AssertionError(f"{maker}'s archive restored by {reader} lacks {sorted(missing)}")
            print(f"An archive of stage {maker} restored with stage {reader}", flush=True)


def run(stage, published=None):
    env = build(stage)
    binary = ROOT / "target/debug/millwright"
    failed = [f"shadow {m}" for m in shadows(env)]
    # preview_tunnel compares the tunnel's Rust with Python: before the tunnel's stage there is none.
    tests = [t for t in ("engine_switch", "preview_tunnel") if (ROOT / "tests" / f"{t}.rs").exists()
             and (t != "preview_tunnel" or "tunnel" in entries(stage))]
    if not step("Binary tests", ["cargo", "test", "--locked", "-q", "-p", "millwright",
                                 *[a for t in tests for a in ("--test", t)]], env):
        failed.append("binary tests")
    if not differentials(stage, env, binary):
        failed.append("differentials")
    if published:
        failed += [f"published {w}" for w in published_check(stage, binary, Path(published))]
    ops_group = next(g["name"] for g in PLAN["groups"] if "ops" in g["modules"])
    if stage == ops_group:
        try:
            backups(stage, binary)
        except (AssertionError, subprocess.SubprocessError, ValueError) as error:
            print(f"Backup across stages: {error}", flush=True)
            failed.append("backups")
    print(f"Stage {stage}: {'failed: ' + ', '.join(failed) if failed else 'passed'}", flush=True)
    return not failed


def install_published(folder):
    sys.path.insert(0, str(ROOT / ".github"))
    try:
        import previous
    finally:
        sys.path.pop(0)
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    selection = previous.selected()
    binary = previous.previous(folder, selection)
    (folder / "revision").write_text(selection[1]["revision"] + "\n")
    print(binary)


def main(args):
    if args == ["list"]:
        print(json.dumps(stages()))
    elif len(args) == 2 and args[0] == "matrix":
        print(json.dumps(matrix(args[1])))
    elif len(args) == 4 and args[0] == "cut" and args[1] in GROUPS:
        cut(args[1], args[2], Path(args[3]))
    elif len(args) == 2 and args[0] == "published":
        install_published(args[1])
    elif len(args) in (2, 4) and args[0] == "run" and args[1] in GROUPS:
        published = args[3] if len(args) == 4 and args[2] == "--published" else None
        if len(args) == 4 and not published:
            sys.exit(__doc__)
        sys.exit(0 if run(args[1], published) else 1)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
