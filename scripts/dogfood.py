#!/usr/bin/env python3
"""Have an installed factory apply a reviewed local change, then build and test its exact tree."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def git(*args, cwd=ROOT):
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd
    ).decode()


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, help="independently trusted installed controller")
    parser.add_argument("--out", type=Path, help="new private directory for source, authority and evidence")
    parser.add_argument("--usage", type=Path, action="append", default=[],
                        help="private agent counter interval JSON bound to this exact SELF ticket")
    parser.add_argument("--staged", action="store_true", help="use reviewed index instead of last commit")
    parser.add_argument("--title", default="Rebuild Millwright from the reviewed change")
    parser.add_argument("--through", choices=("source", "build", "accept"), default="accept",
                        help="stop after source verification or a comparison build, or run full acceptance")
    args = parser.parse_args()
    if args.staged:
        base = git("rev-parse", "HEAD").strip()
        tree = git("write-tree").strip()
    else:
        require(not git("status", "--porcelain"), "use a clean checkout or --staged")
        base = git("rev-parse", "HEAD^").strip()
        tree = git("rev-parse", "HEAD^{tree}").strip()
    diff = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames"]
    patch = git(*diff, "--binary", base, tree, "--")
    paths = git(*diff, "--name-only", "-z", base, tree, "--").split("\0")[:-1]
    require(patch and paths, "empty change")
    if args.out:
        out = args.out.resolve()
        out.mkdir()
    else:
        (ROOT / "target").mkdir(exist_ok=True)
        out = Path(tempfile.mkdtemp(prefix="dogfood-", dir=ROOT / "target"))
    print("Self-development evidence", out, flush=True)
    py = [sys.executable, "-B"]
    if args.bin:
        exe = args.bin.resolve(strict=True)
    else:
        subprocess.run(["make", "build"], cwd=ROOT, check=True)
        subprocess.run(
            [*py, "scripts/release.py", "install", "--prefix", out / "bootstrap",
             "--feed", ROOT / "dist", "--trust", ROOT / "dist/trust.pem"], cwd=ROOT, check=True
        )
        exe = (out / "bootstrap/current/bin/millwright").resolve(strict=True)

    def rpc(op, **kw):
        reply = subprocess.run(
            [exe, "rpc"], cwd=out, env=dict(os.environ, MW_HOME=str(out / "authority")),
            input=json.dumps(dict(schema=1, op=op, args=kw)), text=True, capture_output=True, timeout=600,
        )
        with (out / "trace.jsonl").open("a") as log:
            log.write(reply.stdout.strip() + "\n")
        require(reply.returncode == 0, f"{op} failed. See {out}/trace.jsonl")
        return json.loads(reply.stdout)["result"]

    seed = out / "base.git"
    git("init", "--quiet", "--bare", "-b", "main", str(seed))
    git("fetch", "--quiet", "--no-tags", str(ROOT), base + ":refs/heads/main", cwd=seed)
    rpc("setup")
    require(rpc("commission")["qualified"], "controller failed commissioning")
    probe = """import sys
sys.path.insert(0, "engine")
import core
ops = core.registry()
assert {"claim", "check.run", "git.commit", "release.run", "project.create"} <= ops.keys()
assert core.canonical({"b": 1, "a": 2}) == '{"a":2,"b":1}'
print("controller operations and canonical ordering verified")
"""
    eligibility = "Verify the reviewed merge and successful release step"
    policy = dict(checks=[
        dict(id="controller", cwd="factory", argv=["python3", "-ISc", probe],
             cases=["controller operations and canonical ordering verified"]),
        dict(id="promotion", cwd="factory", argv=["python3", "-m", "unittest", "-v"],
             cases=["test_trusted_run", "test_merge_identity"]),
    ])
    described = rpc("help")
    operations = described["operations"]
    if "quality.scan" in operations:
        policy["quality"] = dict(packs=["python", "react"], protected=["py.dynamic-shell", "py.sql-value"])
    project = rpc("project.adopt", id="millwright", repos=dict(factory=str(seed)), policy=policy)
    # One request holds 16 MiB at most. A controller that says, typed, that it takes a change from a file gets it so.
    change = patch
    if feature := described.get("features", {}).get("edit_file"):
        if len(patch.encode()) > feature["max_bytes"]:
            raise SystemExit(f"The change is {len(patch.encode())} bytes; the controller takes {feature['max_bytes']} from a file")
        handed = out / "change.patch"
        handed.write_text(patch)
        change = dict(file=str(handed), sha256=hashlib.sha256(patch.encode()).hexdigest())
    ticket = rpc("ticket.submit", id="SELF-" + tree[:12], title=args.title, project="millwright",
                 authorized=True, scope=["factory/" + path for path in paths], edits=[dict(factory=change)],
                 acceptance=["Load controller operations", "Preserve canonical ordering", eligibility],
                 verification={"Load controller operations": ["controller"], "Preserve canonical ordering": ["controller"],
                               eligibility: ["promotion"]})
    for path in args.usage:
        interval = json.loads(path.read_bytes())
        require("feedback.usage" in operations and interval["ticket"] == ticket["id"], "usage scope")
        rpc("feedback.usage", **interval)
    done = rpc("run", ticket=ticket["id"])
    if args.usage:
        costs = rpc("cost.results", ticket=ticket["id"])
        (out / "costs.json").write_text(json.dumps(costs, indent=2) + "\n")
    require(done["state"] == "completed", f"ticket {done['state']}, inspect trace")
    proof = rpc("record", kind="proof", id=done["candidate"])
    receipt = rpc("release.readback", release=done["release"])
    require(proof["passed"] and receipt["artifact"] == proof["manifest"]["artifact"], "unverified delivery")
    mirror = project["mirrors"]["factory"]
    checkout = out / "source"
    git("clone", "--quiet", "--no-local", "--single-branch", mirror, str(checkout))
    commit = git("rev-parse", "HEAD", cwd=checkout).strip()
    require(git("rev-parse", "HEAD^", cwd=checkout).strip() == base, "unexpected parent")
    require(git("rev-parse", "HEAD^{tree}", cwd=checkout).strip() == tree, "unreviewed source tree")
    require(commit == proof["manifest"]["pins"]["factory"], "candidate moved")
    require(not git("status", "--porcelain", cwd=checkout), "dirty source")
    if "mission.set" in operations:
        rpc("mission.set", project="millwright", id="self-delivery", title="Verify Millwright's own source delivery",
            needs=[dict(kind="worker", id="local"), dict(kind="delivery"), dict(kind="check", id="controller"),
                   dict(kind="check", id="promotion"), dict(kind="factory")]
            + ([dict(kind="embedded")] if "capability.inventory" in operations else []))
        report = rpc("mission.status", project="millwright")
        (out / "mission.json").write_text(json.dumps(report, indent=2) + "\n")
    record = dict(ticket=ticket["id"], base=base, tree=tree, commit=commit, controller=str(exe),
                  source_release=done["release"], artifact=receipt["artifact"], audit=rpc("audit.verify"))

    def save(state):
        (out / "result.json").write_text(json.dumps(dict(record, state=state), indent=2) + "\n")
        print(state, commit, flush=True)

    save("source_verified")
    if args.through == "source":
        return
    # Only the locally reviewed tree can reach the native compiler. Never use on unreviewed input.
    subprocess.run(["make", "build"], cwd=checkout, check=True)
    release = json.loads((checkout / "dist/stable.json").read_text())
    require(release["revision"] == commit and not release["dirty"], "build provenance mismatch")
    record["platform"] = release["sha256"]
    save("built")
    if args.through == "build":
        return
    subprocess.run(["cargo", "test", "--frozen"], cwd=checkout, check=True)
    subprocess.run([*py, "scripts/accept.py", "accept", "--prefix", out / "installed",
                    "--evidence", out / "accept"], cwd=checkout, check=True)
    run = json.loads((out / "accept/run.json").read_text())
    require(run["exit_code"] == 0 and run["package"] == release, "untested platform")
    with (out / "quality.json").open("wb") as output:
        subprocess.run([*py, out / "installed/current/scripts/quality_gate.py", checkout],
                       cwd=checkout, stdout=output, check=True)
    require(json.loads((out / "quality.json").read_text())["revision"] == commit, "wrong quality input")
    record["trace"] = run["trace_sha256"]
    save("verified")


if __name__ == "__main__":
    main()
