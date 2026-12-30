"""Synthetic projects, releases, notes and targets for engine-rs/shadow/delivery.

Every request either answers from these rows or is refused before an effect outside the home.
The one Git mirror lives beside the home (both twins read the same path) and no request writes it.
Releases under "signed" carry real Ed25519 signatures by a key made here, so both twins hold the
same key; nothing names a container, so no request starts or stops one.
"""
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, digest  # noqa: E402
import delivery  # noqa: E402

home = Path(os.environ["MW_HOME"]).resolve()
c = Context(home, "seed")
NOW = 1767000000
LATER = NOW + 10**6

# A Git mirror beside the home: the twins share it, read-only.
mirror = home.parent / "mirrors" / "app"
mirror.mkdir(parents=True, exist_ok=True)
env = dict(PATH=os.environ["PATH"], GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
           GIT_AUTHOR_DATE="@1767000000 +0000", GIT_COMMITTER_DATE="@1767000000 +0000",
           GIT_AUTHOR_NAME="Seed", GIT_AUTHOR_EMAIL="seed@localhost",
           GIT_COMMITTER_NAME="Seed", GIT_COMMITTER_EMAIL="seed@localhost")
for args in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "start"]):
    subprocess.run(["git", "-C", str(mirror), *args], check=True, env=env)
head = subprocess.run(["git", "-C", str(mirror), "rev-parse", "HEAD"], check=True, env=env,
                      capture_output=True, text=True).stdout.strip()

base = dict(branch="main", repos={}, mirrors={}, dependencies={}, gaps=[], inventory={}, managed=False)
contracts = {
    "T-1": dict(checks=["unit"], note=dict(title="Search update", body="Search covers archived orders."),
                corrections=[dict(title="Archived search", body="Search now covers archived orders.")]),
    "T-2": dict(checks=["unit"], note=dict(title="Export", body="Exports include totals.", action="Review exports."),
                corrections=[dict(title="Export", body="Exports include order totals.")]),
    "T-3": dict(checks=["unit", "browser"], note=dict(title="Receipts", body="Receipts list taxes."),
                corrections=[dict(title="Receipts", body="Receipts list each tax.")]),
}
projects = {
    "shop": {},
    "canary": {},
    "mixed": {},
    "loop": {},
    "signed": {"note_contracts": contracts},
    "signed2": {"note_contracts": contracts},
    "signed3": {"note_contracts": contracts},
    "lab": {"product": True, "synthetic_waitlist": True, "pilot_subjects": ["pilot-1"]},
    "plain": {},
    "db": {"sqlite_migrations": True, "recovery_window": 0},
    "dbwait": {"sqlite_migrations": True},
    "nodb": {"sqlite_migrations": True},
    "remote": {"remote_target": {"origin": "https://example.invalid", "credential": "cred-1"}},
}
for name, policy in projects.items():
    c.put("project", name, dict(base, project=name, policy=policy, managed=name == "lab"))
c.put("project", "git", dict(base, project="git", policy={}, mirrors={"app": str(mirror)}))
c.put("project", "assets", dict(base, project="assets", policy={}, mirrors={"app": str(mirror)},
                                preserved_assets={"app": {"logo.png": "0" * 64}}))
c.put("project", "gappy", dict(base, project="gappy", policy={}, mirrors={"app": str(mirror)}, gaps=["x"]))

for tid, project, extra in [("t-shop", "shop", {}), ("t-canary", "canary", {}), ("t-lab", "lab", {"scenario": "waitlist"}),
                            ("t-signed", "signed", {}), ("t-eval", "shop", {"role": "evaluation"}),
                            ("t-git", "git", {"attempt": "a-1"})]:
    c.put("ticket", tid, dict(dict(project=project, state="observing", acceptance=["works"], role="worker"), **extra))


def change(cid, audience, title, body, es=True):
    note = dict(title=title, body=body)
    if es:
        note["es"] = dict(title=title + " (es)", body=body + " (es)")
    return dict(id=cid, category="change", surface="product", checks=["unit"], journey=None,
                audience=audience, note=note, tickets=[cid], before=None, after=["works"])


a0 = change("T-0", "public", "Old note", "An early change.", es=False)
a1 = change("T-a", "public", "Search", "Search covers archived orders.")
b1 = change("T-b", "public", "Exports", "Exports include totals.")
b2 = change("T-c", "beta", "Preview", "Beta preview of reports.")


def release(rid, project, state, previous, changes, **fields):
    manifest = dict(version=fields.pop("version", "1.0." + rid[-1]), date="2026-01-0" + rid[-1], changes=changes,
                    previous=previous, ticket=fields.pop("ticket", "t-shop"), artifact="0" * 64, evidence=[],
                    policy=digest({}), **fields.pop("manifest", {}))
    c.put("release", rid, dict(project=project, state=state, manifest=manifest, created=NOW, canary=False,
                               stages=["development"], container=None, **fields))


release("rel-0", "shop", "withdrawn", None, [a0])
release("rel-1", "shop", "retired", "rel-0", [a1])
release("rel-2", "shop", "active", "rel-1", [b1, b2], manifest=dict(client_version="7"), receipt={"artifact": "0" * 64})
release("rel-3", "shop", "installing", "rel-2", [], manifest=dict(candidate="cand-3", deployment=1),
        receipt={"artifact": "0" * 64})
release("rel-4", "shop", "withdrawing", "rel-2", [])
release("rel-5", "shop", "installing", "rel-2", [], manifest=dict(candidate="cand-5", deployment=1),
        install_refusal={"reason": "unsent"})
release("rel-6", "shop", "withdrawn", "rel-2", [], cancelled_before_install=True)
c.put("deployment", "shop", dict(active="rel-2", pending=None, sequence=2))
c.put("correction", "rel-1", dict(entries={digest(a1): dict(title="Search", body="Search covers older orders.",
                                                             es=dict(title="Buscar", body="Busca pedidos antiguos."))},
                                  project="shop", approvals={}, run="run-x"))
c.put("deployment", "mixed", dict(active="rel-2", sequence=1))
release("rel-8", "loop", "active", "rel-8", [a1])
c.put("deployment", "loop", dict(active="rel-8", sequence=1))
c.put("candidate", "cand-3", dict(project="shop", ticket="t-shop", attempt="a-3", pins={}, bases={}, changed={}))
c.put("candidate", "cand-5", dict(project="shop", ticket="t-shop", attempt="a-5", pins={}, bases={}, changed={}))

# Canary releases: insufficient telemetry, no acceptance binding, and a stale intent.
flag = dict(owner="t-canary", expires=LATER, goal=["works"])
release("rel-c1", "canary", "canary", None, [a1], ticket="t-canary", flag=flag, exposure=5)
release("rel-c2", "canary", "canary", None, [a1], ticket="t-canary", flag=flag, exposure=5)
release("rel-c3", "canary", "canary", None, [a1], ticket="t-canary", flag=flag, exposure=5,
        manifest=dict(acceptance="fingerprint", intent="not-the-current-intent"))
c.put("deployment", "canary", dict(active=None, pending="rel-c1", sequence=1))

# The synthetic waitlist product.
release("rel-w1", "lab", "active", None, [a1], ticket="t-lab")
release("rel-w2", "lab", "active", None, [a1], ticket="t-lab")
c.put("deployment", "lab", dict(active="rel-w1", sequence=1))
c.put("pilot_outcome", "po-1", dict(release="rel-w2", decision="accept", correct=True, duplicates=0, latency_ms=120))
c.put("pilot_outcome", "po-2", dict(release="rel-w2", decision="decline", correct=True, duplicates=0, latency_ms=340))
c.put("pilot_outcome", "po-3", dict(release="rel-w1", decision="accept", correct=True, duplicates=0, latency_ms=90))

# Signed releases with approved note contracts, their verifications and deployment.
artifact = c.blob(b"synthetic application archive")


def signed(rid_hint, project, state, changes, run, extra=None):
    manifest = dict(version="2.0." + rid_hint, date="2026-03-0" + rid_hint, changes=changes, previous=None,
                    ticket="t-signed", artifact=artifact, evidence=[], policy=digest({"note_contracts": contracts}),
                    run=run, **(extra or {}))
    rid = digest(manifest)
    c.put("release", rid, dict(project=project, state=state, manifest=manifest, created=NOW, canary=False,
                               stages=["development"], container=None, **delivery.sign(c, manifest)))
    return rid


s1 = change("T-1", "public", "Search update", "Search covers archived orders.", es=False)
s1["checks"] = ["unit"]
s2 = change("T-2", "public", "Export", "Exports include totals.", es=False)
s2["note"]["action"] = "Review exports."
s3 = change("T-3", "public", "Receipts", "Receipts list taxes.", es=False)
r1 = signed("1", "signed", "active", [s1, s2], "run-1")
r2 = signed("2", "signed2", "retired", [s3], "run-2")
r3 = signed("3", "signed3", "withdrawn", [s1], "run-3")
c.put("verification", "run-1", dict(candidate="cand-s1", passed=True, run="run-1",
                                    manifest=dict(artifact=artifact, changes=[s1, s2]), review=dict(accepted=["unit"])))
c.put("verification", "run-2", dict(candidate="cand-s2", passed=True, run="run-2",
                                    manifest=dict(artifact=artifact, changes=[s3]), review=dict(accepted=["unit"])))
c.put("deployment", "signed", dict(active=r1, sequence=1))

# A reserved local install whose intent went stale: release.rollback cancels it before install.
for name in ("local", "local2"):
    c.put("project", name, dict(base, project=name, policy={}))
    manifest = dict(version="3.0.0", date="2026-04-01", changes=[], previous=None, ticket="t-" + name,
                    candidate="cand-" + name, intent="old-intent", deployment=1, artifact=artifact, evidence=[],
                    policy=digest({}), run="run-" + name)
    rid = digest(manifest)
    c.put("release", rid, dict(project=name, state="installing", manifest=manifest, created=NOW, canary=False,
                               stages=["development"], container=None, **delivery.sign(c, manifest)))
    c.put("deployment", name, dict(active=None, pending=rid, sequence=1))
    c.put("ticket", "t-" + name, dict(project=name, state="suspended", cause="stale_intent", candidate="cand-" + name,
                                      last_attempt="a-" + name, acceptance=["works"], role="worker"))
    c.put("candidate", "cand-" + name, dict(project=name, ticket="t-" + name, attempt="a-" + name, pins={}, bases={},
                                            changed={}))
    c.put("attempt", "a-" + name, dict(ticket="t-" + name, state="suspended", reason="stale_intent", intent="old-intent"))
    if name == "local2":
        (home / "targets" / name / rid).mkdir(parents=True)

# Proofs, exceptions, PRs and checks.
c.put("proof", "cand-1", dict(project="shop", ticket="t-shop", run="run-p1", passed=False, state="failed"))
c.put("proof", "cand-2", dict(project="shop", ticket="t-shop", run="run-p2", passed=True, state="passed"))
c.put("verification", "run-p1", dict(candidate="cand-1", passed=False, run="run-p1"))
c.put("verification", "run-p2", dict(candidate="cand-2", passed=True, run="run-p2"))
c.put("verification", "run-p3", dict(candidate="cand-1", passed=False, run="run-p3"))
c.put("pr", "cand-2", dict(project="shop", state="landed"))

# Workspaces for git.prune, git.commit and check.edit refusals.
c.put("workspace", "w-removed", dict(project="shop", ticket="t-shop", paths={}, removed=True, branch="mw/w"))
c.put("workspace", "w-gone", dict(project="shop", ticket="t-shop", paths={"app": str(home.parent / "absent")},
                                  branch="mw/w", metadata={}))
c.put("workspace", "w-unmerged", dict(project="shop", ticket="t-shop", paths={}, branch="mw/w", metadata={}))
c.put("workspace", "w-compact", dict(project="shop", ticket="t-shop", paths={}, branch="mw/w", storage={"a": 1}))
c.put("workspace", "w-empty", dict(project="shop", ticket="t-shop", paths={}, branch="mw/w", metadata={}, bases={}))
c.put("candidate", "cand-g", dict(project="git", ticket="t-git", attempt="a-other", pins={}, bases={}, changed={}))
c.put("candidate", "cand-e", dict(project="shop", ticket="t-eval", attempt="a-1", pins={}, bases={}, changed={}))

# Post-deploy rows.
release("rel-p1", "shop", "active", None, [], manifest=dict(rollout={"post_deploy": ["smoke"]}))
release("rel-p2", "shop", "active", None, [], manifest=dict(rollout={"post_deploy": ["smoke"]}))
c.put("post_deploy", "rel-p1", dict(project="shop", artifact="0" * 64, runs=[], state="passed"))
c.put("post_deploy", "rel-p2", dict(project="shop", artifact="0" * 64, runs=[], expires=LATER))

# Gateways.
c.put("gateway", "g-1", dict(project="lab", enabled=True, subject="pilot-1"))
c.put("gateway", "g-2", dict(project="lab", enabled=False, subject="pilot-2"))
c.put("gateway", "g-3", dict(project="plain", enabled=True, subject="pilot-3"))

# A local SQLite target for schema.evolve.
for name in ("db", "dbwait"):
    target = home / "targets" / name
    target.mkdir(parents=True)
    with sqlite3.connect(target / "data.sqlite") as db:
        db.execute("create table items(id integer primary key, label varchar(20), price real)")
        db.executemany("insert into items(label, price) values (?, ?)", [(f"item {i}", i * 1.5) for i in range(5)])
        db.execute("create table pairs(a integer, b integer, label text, primary key (a, b))")
    db.close()

c.unlock()
c.close()
