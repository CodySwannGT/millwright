"""Lisa discovery, conservative file ownership and single-writer transfer."""

import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from core import canonical, digest, now, require
from delivery_checks import RUNTIME, tar
from ops import write
from quality_inventory import inventory

T = Path(__file__).resolve().parents[1] / "examples/lisa/templates"
TEMPLATES = {
    ".husky/pre-push": ("husky", b"#!/bin/sh\nset -eu\nsh .husky/pre-push.local\n"),
    "lefthook.yml": ("lefthook", b"extends:\n  - lefthook-local.yml\n"),
    "package.json": ("install", b'{"name":"portal","scripts":{},"devDependencies":{}}\n'),
    ".github/workflows/lisa.yml": ("workflow", b""),
}
NODE = "node@sha256:5ec23b7c622b00547753bc6ffd78085dd868a68aeb41c8e0a1418f033e13d96d"
RUBY = "ruby@sha256:65680693964528b522a38d85ec5065538c7ab9e75268802aab9770f39ee56de0"


def git(p, *args, data=None, index=None):
    env = dict(
        PATH=os.environ["PATH"],
        HOME="/dev/null",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="Millwright",
        GIT_AUTHOR_EMAIL="migration@example.invalid",
        GIT_COMMITTER_NAME="Millwright",
        GIT_COMMITTER_EMAIL="migration@example.invalid",
    )
    if index:
        env.update(GIT_INDEX_FILE=str(index))
    r = subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.untrackedCache=false",
            "-c",
            "core.pager=cat",
            "-c",
            "commit.gpgSign=false",
            "-C",
            p,
            *args,
        ],
        input=data,
        env=env,
        capture_output=True,
        timeout=20,
    )
    require(r.returncode == 0, "GIT_INSPECTION_FAILED", str(args[0]))
    return r.stdout.decode().strip()


def read(p):
    if p.exists() and not p.is_symlink() and p.stat().st_size < 1024**2:
        try:
            return json.loads(p.read_bytes())
        except (ValueError, UnicodeError):
            pass
    return {}


def observe(p, control):
    require((p / ".git").exists(), "NOT_GIT_ROOT")
    common = Path(git(p, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    head = git(p, "rev-parse", "HEAD")
    index = git(p, "ls-files", "-s", "-z")
    tracked = {s.split("\t", 1)[1]: s.split()[1] for s in index.split("\0") if "\t" in s}
    config = git(p, "config", "--local", "--no-includes", "--list")
    dangerous = re.search("(?im)^(filter\\.|include|core\\.sshcommand|diff\\.|merge\\.)", config)
    hooks = next(
        (s.split("=", 1)[1] for s in config.splitlines() if s.startswith("core.hookspath=")), ".git/hooks"
    )
    files = {}
    snapshot = {}
    unknown = ["inherited configuration"] if dangerous else []
    calls = {}
    workflows = {}
    records = []
    for root, dirs, names in os.walk(p):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "vendor", ".bundle")]
        for name in names:
            f = Path(root) / name
            rel = str(f.relative_to(p))
            if rel == ".git":
                continue
            if f.is_symlink() or not f.is_file():
                unknown.append(rel)
                continue
            data = f.read_bytes()
            d = digest(data)
            snapshot[rel] = data
            cls = "project"
            if rel in TEMPLATES:
                template = (T / TEMPLATES[rel][0]).read_bytes()
                cls = "managed" if template == data else "modified"
                if cls == "managed" and (
                    rel not in tracked
                    or tracked[rel] != git(p, "hash-object", "--no-filters", rel)
                    or git(p, "rev-parse", "HEAD:" + rel) != tracked[rel]
                ):
                    unknown.append("dirty:" + rel)
                if cls == "modified" and b"lisa" in data.lower():
                    unknown.append("edited:" + rel)
            elif "lisa" in rel.lower():
                cls = "unknown"
            if rel.endswith(".local") or "-local." in rel:
                cls = "overlay"
            if any(
                x in rel
                for x in (
                    "hook",
                    "husky",
                    "workflow",
                    "package.json",
                    "settings",
                    "plugin",
                    "schedule",
                    "checks/",
                )
            ):
                calls[rel] = [
                    x
                    for x in [
                        "lisa",
                        "pre-push.local",
                        "lefthook-local.yml",
                        "postinstall",
                        "push",
                        "boot.ts",
                        "dist/main.js",
                        "checks/push",
                        "checks/secret.rb",
                        "checks/db.rb",
                        "test.rb",
                        "global-lisa",
                    ]
                    if x.encode() in data
                ]
                if cls not in ("managed",) and "lisa" in calls[rel] and rel != ".lisa/plugins.json":
                    unknown.append("caller:" + rel)
                if "workflow" in rel:
                    workflows[rel] = re.findall(r"uses:\s+([\w./-]+@[\w.-]+)", data.decode(errors="replace"))
            files[rel] = dict(
                sha256=d,
                ownership=cls,
                tracked=rel in tracked,
                mode=f.stat().st_mode & 0o777,
                action="replace" if cls == "managed" else "retain",
            )
    controls = read(control) if control else {}
    if not isinstance(controls, dict) or not set(controls).issubset(
        {
            "writer",
            "generation",
            "checks",
            "schedules",
            "callbacks",
            "leases",
            "routes",
            "pending_releases",
            "plan",
        }
    ):
        controls = {}
    if (
        not controls
        or controls.get("writer") != "lisa"
        or not set(controls).issuperset(
            {
                "writer",
                "generation",
                "checks",
                "schedules",
                "callbacks",
                "leases",
                "routes",
                "pending_releases",
            }
        )
    ):
        unknown.append("unverifiable writer")
    if not any(k in files for k in (".husky/pre-push", "lefthook.yml")):
        unknown.append("no supported layer")
    for r in read(p / ".lisa/records.json"):
        if isinstance(r, dict):
            records.append({k: r[k] for k in ("id", "state", "channel", "links") if k in r})
    package = read(p / "package.json")
    return dict(
        root=str(p),
        common=str(common),
        head=head,
        files=files,
        quality=inventory(snapshot),
        index=digest(index),
        hooks=hooks,
        config=digest(config),
        calls=calls,
        workflows=workflows,
        records=records,
        worktrees=git(p, "worktree", "list", "--porcelain").splitlines(),
        stashes=git(p, "stash", "list", "--format=%H").splitlines(),
        branches=git(p, "branch", "--format=%(refname) %(objectname)").splitlines(),
        declared=package.get("devDependencies", {}).get("lisa"),
        installed=read(p / "node_modules/lisa/package.json").get("version"),
        receipt=read(p / ".lisa/receipt.json").get("version"),
        pinned=read(p / "package-lock.json").get("packages", {}).get("node_modules/lisa", {}).get("version"),
        control=str(control) if control else None,
        controls=controls,
        unknown=unknown,
    )


def compare(files):
    rails = "lefthook.yml" in files
    if rails:
        image = RUBY
        require(
            b"lefthook-local.yml" in files["lefthook.yml"][1]
            and b"run: sh checks/push" in files["lefthook-local.yml"][1],
            "UNWIRED",
        )
        command = "sh checks/push"
        failures = [
            ("app.rb", "TEST_PRIVATE=1", "leaked-test-token"),
            ("db/schema.rb", "", "bad-schema"),
            ("app.rb", "def active; false; end", "wrong-state"),
        ]
    else:
        image = NODE
        command = "sh .husky/pre-push"
        failures = [
            ("dist/main.js", "", "missing-asset"),
            ("boot.ts", 'throw Error("boot-failed")', "boot-failed"),
        ]
    result = []
    for key, value, reason in [(None, None, None), *failures]:
        changed = files.copy()
        if key:
            changed[key] = (0o644, value.encode())
        start = time.monotonic()
        r = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "-i",
                *RUNTIME,
                image,
                "sh",
                "-ec",
                "cd /tmp && tar xf - && " + command,
            ],
            input=tar(changed),
            capture_output=True,
            timeout=45,
        )
        require(
            (not reason and r.returncode == 0)
            or (reason and r.returncode not in (0, 125, 126, 127) and reason.encode() in r.stdout + r.stderr),
            "CONTROL_LOST",
            str(key),
        )
        result.append(
            dict(
                case=key or "good",
                expected=reason,
                status=r.returncode,
                elapsed=round(time.monotonic() - start, 4),
                output=digest(r.stdout + r.stderr),
            )
        )
    return dict(image=image, command=command, cases=result, external_jobs=0)


def prepare(c, m):
    p = Path(m["root"])
    require(observe(p, Path(m["control"])) == m["observed"], "PLAN_DRIFT")
    prior = m["observed"]["head"]
    selected = {
        k: (p / k).read_bytes() for k, v in m["observed"]["files"].items() if v["action"] == "replace"
    }
    require(
        "package.json" in selected and (".husky/pre-push" in selected or "lefthook.yml" in selected),
        "OWNERSHIP_UNKNOWN",
    )
    # Replay real local controls with only allowed inputs and no egress.
    files = {
        k: (v["mode"], (p / k).read_bytes())
        for k, v in m["observed"]["files"].items()
        if k.startswith(("checks/", "db/", ".husky/", "dist/"))
        or k in ("app.rb", "test.rb", "lefthook-local.yml", "lefthook.yml", "boot.ts", "package.json")
    }
    for k in files:
        require(
            git(p, "hash-object", "--no-filters", k) == git(p, "rev-parse", "HEAD:" + k),
            "UNCOMMITTED_CONTROL",
            k,
        )
    before = compare(files)
    after = {**files, **{k: (files[k][0], TEMPLATES[k][1]) for k in selected if k in files}}
    target = compare(after)
    root = c.home / "migrations"
    root.mkdir(exist_ok=True)
    identity = c.home / "keys" / "migration.age"
    if not identity.exists():
        subprocess.run(["age-keygen", "-o", identity], check=True, capture_output=True)
    recipient = subprocess.check_output(["age-keygen", "-y", identity]).decode().strip()
    snapshot = canonical(
        dict(files={k: v.decode() for k, v in selected.items()}, controls=m["observed"]["controls"])
    ).encode()
    sealed = subprocess.check_output(["age", "-r", recipient], input=snapshot)
    write(root / m["id"], sealed)
    require(
        subprocess.check_output(["age", "-d", "-i", identity], input=sealed) == snapshot, "REHEARSAL_FAILED"
    )
    with tempfile.TemporaryDirectory() as tmp:
        idx = Path(tmp) / "index"
        git(p, "read-tree", prior, index=idx)
        for k in selected:
            value = TEMPLATES[k][1]
            if value:
                oid = git(p, "hash-object", "-w", "--stdin", data=value)
                mode = "100755" if files[k][0] & 0o111 else "100644"
                git(p, "update-index", "--add", "--cacheinfo", mode, oid, k, index=idx)
            else:
                git(p, "update-index", "--force-remove", "--", k, index=idx)
        tree = git(p, "write-tree", index=idx)
        commit = git(p, "commit-tree", tree, "-p", prior, "-m", m["ticket"] + " transfer project checks")
    return dict(
        m,
        shadow=dict(source=before, replacement=target),
        commit=commit,
        controls={k: digest(v) for k, (_, v) in files.items() if k not in selected},
        changes=list(selected),
        phase="prepared",
        snapshot=digest(sealed),
    )


def preserve_quality(m, p, control):
    """Recheck all declarations and opaque files, including untracked overlays."""
    original = m["observed"].get("quality")
    require(original is not None, "REPLAN_QUALITY")
    # Only exact known wrappers may change. Their replacements are separately
    # compared on passing and failing controls. Every other byte stays pinned.
    changed = set(m["changes"])
    require(changed <= TEMPLATES.keys(), "UNOWNED_QUALITY_CHANGE")
    current = observe(p, control)["quality"]
    retained = {path: h for path, h in original["files"].items() if path not in changed}
    actual = {path: h for path, h in current["files"].items() if path not in changed}
    require(retained == actual, "QUALITY_DRIFT", "replan changed quality declarations or overrides")
    return dict(
        retained=retained,
        wrappers=sorted(changed),
        rules=sum(row["path"] in retained for row in original["rules"]),
        before=digest(original),
        after=digest(current),
        gaps=len(current["gaps"]),
    )


def transfer(c, m, rollback):
    p = Path(m["root"])
    control = Path(m["control"])
    observed = m["observed"]
    old = observed["head"]
    new = m["commit"]
    base, goal = (new, old) if rollback else (old, new)
    ctrl = read(control)
    require(ctrl.get("writer") == "none" and ctrl["plan"] == m["id"], "FENCE_REQUIRED")
    require(git(p, "rev-parse", "HEAD") in (base, goal), "HEAD_MOVED")
    for k, h in m["controls"].items():
        src = p / k
        require(
            src.resolve().is_relative_to(p) and src.is_file() and digest(src.read_bytes()) == h,
            "CONTROL_DRIFT",
            k,
        )
    preserve_quality(m, p, control)
    sealed = (c.home / "migrations" / m["id"]).read_bytes()
    require(m["snapshot"] == digest(sealed), "SNAPSHOT_CHANGED")
    snapshot = json.loads(
        subprocess.check_output(["age", "-d", "-i", c.home / "keys" / "migration.age"], input=sealed)
    )
    for k in m["changes"]:
        idx = git(p, "ls-files", "-s", "--", k).split()
        state = idx[1] if idx else None
        allowed = []
        for commit in (old, new):
            info = git(p, "ls-tree", commit, "--", k).split()
            allowed.append(info[2] if info else None)
        require(state in allowed, "CONCURRENT_INDEX", k)
        path = p / k
        a = snapshot["files"][k].encode()
        b = TEMPLATES[k][1]
        require(
            path.resolve().is_relative_to(p)
            and not path.is_symlink()
            and (path.read_bytes() if path.exists() else b"") in (a, b),
            "CONCURRENT_EDIT",
            k,
        )
        data = a if rollback else b
        if data:
            write(path, data)
            path.chmod(observed["files"][k]["mode"])
        else:
            path.unlink(missing_ok=True)
    if git(p, "rev-parse", "HEAD") == base:
        git(p, "update-ref", "HEAD", goal, base)
    git(p, "reset", "-q", goal, "--", *m["changes"])
    require(git(p, "rev-parse", "HEAD") == goal, "READBACK_FAILED")
    if not rollback:
        require(
            "postinstall" not in json.loads(git(p, "show", "HEAD:package.json"))["scripts"],
            "REACTIVATION_RISK",
        )
    preservation = preserve_quality(m, p, control)
    require(read(control) == ctrl, "EXTERNAL_DRIFT")
    owner = "lisa" if rollback else "millwright"
    nextstate = dict(
        snapshot["controls"],
        writer=owner,
        generation=ctrl["generation"] + 1,
        checks=[owner],
        schedules=[owner],
        plan=m["id"],
    )
    write(control, canonical(nextstate))
    require(read(control) == nextstate, "READBACK_FAILED")
    return dict(
        m,
        phase="rolled_back" if rollback else "active",
        generation=nextstate["generation"],
        quality_preservation=preservation,
    )


def handle(c, op, a):
    if op == "migration.callback":
        m = c.need("migration", a["id"])
        s = read(Path(m["control"]))
        require(s["generation"] == a["generation"] and s["writer"] == a["source"] != "none", "STALE_CALLBACK")
        key = digest([m["id"], a["key"]])
        return c.get("callback", key) or c.put("callback", key, dict(source=a["source"], plan=m["id"]))
    actions = [k for k in ("status", "apply", "resume", "rollback") if k in a]
    if not actions:
        paths = a.get("paths", a.get("roots"))
        require(a.get("from") == "lisa" and paths, "MISSING_ROOTS")
        result = []
        for path in paths:
            p = Path(path).resolve()
            control = a.get("controls", {}).get(str(p), a.get("controls", {}).get(path))
            observed = observe(p, Path(control).resolve() if control else None)
            mid = digest([c.instance, observed])
            result.append(
                c.get("migration", mid)
                or c.put(
                    "migration",
                    mid,
                    dict(root=str(p), control=observed["control"], observed=observed, phase="planned"),
                )
            )
        return result
    require(len(actions) == 1, "AMBIGUOUS_ACTION")
    action = actions[0]
    mid = a[action]
    m = c.need("migration", mid)
    if action == "status" or m["phase"] == "rolled_back" or (action != "rollback" and m["phase"] == "active"):
        return m
    require(not m["observed"]["unknown"], "UNRESOLVED_CONTROLS")
    if m["phase"] == "planned":
        require(action == "apply", "APPLY_FIRST")
        project = "lisa-" + mid[:10]
        if not c.get("project", project):
            c.call("project.adopt", dict(id=project, repos={"app": m["root"]}, policy={}))
        for record in m["observed"]["records"]:
            key = digest([mid, record])
            c.put(
                "legacy",
                key,
                dict(
                    source=m["root"],
                    observed=now(),
                    project=project,
                    record=record,
                    visibility="private",
                    confidence="imported",
                    active=False,
                ),
            )
        ticket = "MIG-" + mid[:10]
        if not c.get("ticket", ticket):
            c.call(
                "ticket.submit",
                dict(
                    id=ticket,
                    project=project,
                    title="Transfer Lisa writer",
                    scope=list(TEMPLATES),
                    acceptance=["Control parity and single writer"],
                    risk="high",
                    dependencies=[],
                    budget=dict(seconds=600, cash=0),
                    authorized=True,
                    source="migration",
                ),
            )
            t = c.need("ticket", ticket)
            c.put("ticket", ticket, dict(t, hold=True, state="planning", cause="managed by plan " + mid))
        m = prepare(c, dict(m, ticket=ticket, project=project))
        c.put("migration", mid, m)
        c.commit()
    reverse = action == "rollback" or m["phase"] == "reversing"
    file = Path(m["control"])
    state = read(file)
    require(not any(state.get(k) for k in ("leases", "callbacks", "pending_releases")), "DRAIN_WRITERS")
    if state["writer"] != "none":
        if state.get("plan") == mid and state["writer"] == ("lisa" if reverse else "millwright"):
            preservation = preserve_quality(m, Path(m["root"]), file)
            return c.put(
                "migration",
                mid,
                dict(
                    m,
                    phase="rolled_back" if reverse else "active",
                    generation=state["generation"],
                    quality_preservation=preservation,
                ),
            )
        require(
            (reverse and state.get("plan") == mid and state["writer"] == "millwright")
            or (not reverse and state == m["observed"]["controls"]),
            "WRITER_DRIFT",
        )
        write(
            file,
            canonical(
                dict(
                    state,
                    writer="none",
                    generation=state["generation"] + 1,
                    plan=mid,
                    schedules=[],
                    checks=["lisa", "millwright"],
                )
            ),
        )
    m = c.put("migration", mid, dict(m, phase="reversing" if reverse else "fenced"))
    c.commit()
    if a.get("stop_after_fence"):
        return m
    result = transfer(c, m, reverse)
    t = c.need("ticket", m["ticket"])
    c.put(
        "ticket",
        m["ticket"],
        dict(
            t,
            hold=False,
            state="cancelled" if reverse else "completed",
            cause="migration " + result["phase"],
            evidence=[c.blob(canonical(m["shadow"]).encode())],
        ),
    )
    return c.put("migration", mid, result)
