"""Git CAS, protected build/verification, progressive release and recovery."""

import base64
import datetime
import fnmatch
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import delivery_cases
import delivery_checks as checks
import delivery_environment
import delivery_inputs
import delivery_readiness
import delivery_review
import delivery_rollout as rollout
import code_review
import faults
import delivery_scope
import delivery_stack
import ticket_refinement
import project_extend
import quality
import quality_assets
import delivery_transport as transport
import reach
import assurance
import upstream
from core import Error, canonical, digest, now, require, uid
from operations import DELIVERY as OPS


GIT = [
    "git",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "user.name=Millwright",
    "-c",
    "user.email=worker@localhost",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "protocol.allow=never",
]


def safe(s):
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", s) and ".." not in s, "bad_name", s)
    return s


def git(repo, *args, binary=False, data=None):
    env = dict(
        PATH=os.environ["PATH"],
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        LC_ALL="C",
    )
    r = subprocess.run([*GIT, "--no-replace-objects", "-C", repo, *args], env=env, input=data,
                       capture_output=True, timeout=45)
    require(not r.returncode, "git_failed", r.stderr.decode(errors="replace")[-500:])
    return r.stdout if binary else r.stdout.decode().strip()


def within(repo, commit, tip):
    """Whether this commit is part of the history of the other one."""
    try:
        return git(repo, "merge-base", commit, tip) == commit
    except Error:
        return False


def joined(repo, tip, pin):
    """What a merge of `pin` would do there: `in` when all of it is there already, `clean` or `conflict`. It changes no branch.

    None when nobody can say, for example because this Git is older than 2.38."""
    env = dict(PATH=os.environ["PATH"], GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, LC_ALL="C")
    try:
        r = subprocess.run([*GIT, "--no-replace-objects", "-C", repo, "merge-tree", "--write-tree", "--no-messages", tip, pin],
                           env=env, capture_output=True, timeout=45)
    except subprocess.TimeoutExpired:
        return None
    if not re.match(rb"[0-9a-f]{40,64}\n", r.stdout):
        return None
    if r.returncode:
        return "conflict"
    return "in" if r.stdout.decode().strip() == git(repo, "rev-parse", tip + "^{tree}") else "clean"


def mirrors(project):
    return project["mirrors"]


def heads(project):
    return {
        n: git(path, "rev-parse", "refs/heads/" + project["branch"]) for n, path in mirrors(project).items()
    }


def source(project, pins):
    return delivery_inputs.source(project, pins, git)


def guard(c, ticket, attempt, *, waiting=False):
    """`waiting`: a finished change that only has to be sent or merged needs no run any more."""
    from work import current

    t = c.need("ticket", ticket)
    require(t["role"] != "evaluation", "protected_evaluation")
    if waiting and upstream.waiting(t) and not t.get("attempt"):
        return upstream.fits(c, t, attempt)
    require(t.get("attempt") == attempt, "stale_attempt")
    current(c, ticket)
    return t


def check_transfer_size(sizes):
    """Count canonical file-map bytes without reading or encoding the Git blobs."""
    size = 2  # braces
    for index, (name, length) in enumerate(sizes):
        # Quoted, escaped path, colon and two quotes around the base64 value.
        size += (index > 0) + len(canonical(name)) + 3 + 4 * ((length + 2) // 3)
    require(size < 12 << 20, "transfer_limit")


def prepare(c, a):
    attempt = safe(a["attempt"])
    t = guard(c, a["ticket"], attempt)
    require(not t.get("release_request"), "pinned_release")
    p = c.need("project", t["project"])
    existing = c.get("workspace", attempt)
    if existing:
        require(existing["ticket"] == t["id"] and not existing.get("removed"), "wrong_workspace")
        return existing
    started = time.monotonic()
    below = delivery_stack.base(c, t, attempt)
    bases = c.need("candidate", below)["pins"] if below else heads(p)
    if c.role == "worker" and not t.get("checkpoint"):
        # A rejected pull rolls back SQLite, but cannot roll back a Git worktree.
        # Use the checkout's exact pins and exclusions. A restored draft may
        # replace any file, so it still relies on the final worker payload check.
        entries = delivery_inputs.entries(p, bases, git)
        if "chunk_limit" in a:
            import worker_chunks

            storage = c.need("reservation", attempt)["limits"]["storage"]
            worker_chunks.preflight(entries, a["chunk_limit"], storage)
        else:
            check_transfer_size((name, size) for _, name, _, _, size in entries)
    else:
        # Local and restored workspaces skip transfer preflight. Check every
        # repository before creating the first worktree, including on macOS.
        for name, root in mirrors(p).items():
            delivery_inputs.paths(root, bases[name], git)
    root = c.home / "workspaces" / attempt
    root.mkdir(parents=True, exist_ok=True)
    paths, metadata = {}, {}
    branch = "agent/" + safe(t["id"]) + "-" + attempt
    limit = delivery_inputs.limits(p["policy"])[0]
    if c.role == "worker" and "chunk_limit" in a:
        # Preserve the intersection on return, including the controller's
        # independent application of a patch from any compatible client.
        limit = min(limit, a["chunk_limit"])
    folders = {name: root / safe(name) for name in mirrors(p)}
    for folder in folders.values():
        require(not folder.exists(), "recover_workspace", str(folder))
    delivery_inputs.checkout(p, bases, branch, folders, git)
    for name, folder in folders.items():
        paths[name] = str(folder)
        metadata[name] = digest((folder / ".git").read_bytes())
    import economy
    economy.check_storage(c, attempt, paths)
    return c.put(
        "workspace",
        attempt,
        dict(
            paths=paths,
            source_limit=limit,
            prepare_seconds=time.monotonic() - started,
            ticket=t["id"],
            project=p["id"],
            branch=branch,
            bases=bases,
            **({"on": below} if below else {}),
            metadata=metadata,
            created=now(),
        ),
    )


def prune_plan(c, w):
    """Preflight all repositories, including a branch left after checkout removal."""
    import workspace_storage

    present = {n: path for n, path in w["paths"].items() if os.path.lexists(path)}
    require(present == w["paths"] or w.get("pruning"), "workspace_changed")
    validate(dict(w, paths=present))
    candidate = w.get("candidate")
    require(candidate and c.get("pr", candidate, {}).get("state") == "landed", "unmerged")
    workspace_storage.settled(c, w)
    project = c.need("project", w["project"])
    pins = c.need("candidate", candidate)["pins"]
    require(set(pins) == set(w["paths"]) == set(delivery_inputs.spoken(project, pins)), "workspace_changed")
    # A restored controller relocates the checkout links. Validate those afresh above.
    intent = digest([w["id"], w["project"], candidate, pins, w["branch"]])
    require(w.get("pruning", intent) == intent, "workspace_changed")
    trunks = heads(project)
    plan = []
    for n, path in w["paths"].items():
        mirror = mirrors(project)[n]
        listing = git(mirror, "worktree", "list", "--porcelain", "-z", binary=True)
        records = [r.split(b"\0") for r in listing.split(b"\0\0") if r]
        target = b"worktree " + os.fsencode(path)
        ref = b"branch refs/heads/" + w["branch"].encode()
        linked = [r for r in records if target in r or ref in r]
        tip = git(mirror, "branch", "--list", "--format=%(objectname)", w["branch"])
        if n in present:
            require(len(linked) == 1 and target in linked[0] and ref in linked[0], "workspace_changed")
            require(not any(field.startswith(b"locked") for field in linked[0]), "workspace_busy")
            require(not git(path, "status", "--porcelain", "--ignored"), "at_risk")
        else:
            # Only a recorded prune may have already retired this exact worktree.
            require(not linked, "workspace_changed")
            if not tip:
                continue
        require(not git(mirror, "for-each-ref", "--format=%(refname)", "refs/stash"), "at_risk")
        require(tip == pins[n] and git(mirror, "merge-base", trunks[n], tip) == tip, "at_risk")
        plan.append((mirror, present.get(n)))
    return intent, plan


def prune(c, attempt):
    while True:
        w = c.need("workspace", attempt)
        if w.get("removed"):
            return w
        intent, plan = prune_plan(c, w)
        if w.get("pruning"):
            break
        # Record intent before the first removal and recheck after releasing the writer lock.
        c.put("workspace", attempt, dict(w, pruning=intent), w["rev"])
        c.commit()
    for mirror, path in plan:
        if path:
            git(mirror, "worktree", "remove", path)
        git(mirror, "branch", "-d", w["branch"])
    w.pop("pruning")
    return c.put("workspace", attempt, dict(w, removed=True), w["rev"])


def changed_paths(base, root):
    raw = git(root, "diff", "--cached", "--name-only", "--no-renames", "-z", base, "--", binary=True)
    return delivery_inputs.path_text(raw).split("\0")[:-1]


def validate(w, pins=None):
    require(not w.get("storage"), "workspace_compact")
    for n, path in w["paths"].items():
        gitfile = Path(path) / ".git"
        require(
            not Path(path).is_symlink()
            and gitfile.is_file()
            and not gitfile.is_symlink()
            and digest(gitfile.read_bytes()) == w["metadata"][n],
            "workspace_changed",
        )
        # Backup also validates workspaces. A status refresh can write the
        # linked index after backup has recorded its file generations.
        if pins is None:
            require(git(path, "branch", "--show-current") == w["branch"], "branch_changed")
            continue
        raw = git(path, "--no-optional-locks", "status", "--porcelain=v2", "--branch",
                  "--no-ahead-behind", "-z", "--untracked-files=normal", binary=True)
        rows = raw.split(b"\0")
        require(b"# branch.head " + w["branch"].encode() in rows[:2], "branch_changed")
        require(rows[-1] == b"" and b"# branch.oid " + pins[n].encode() in rows
                and all(row.startswith(b"# ") for row in rows[:-1]), "uncommitted_changes", n)


def commit(c, a):
    import economy
    import github_app
    import scopes

    w = c.need("workspace", a["attempt"])
    require(w["ticket"] == a["ticket"], "wrong_workspace")
    t = guard(c, w["ticket"], w["id"])
    validate(w)
    # Check every component before staging any of them. Automatic staging
    # can erase an index-only path that the filesystem cannot represent.
    for path in w["paths"].values():
        names = git(path, "ls-files", "-z", "--cached", "--others", "--exclude-standard", binary=True)
        delivery_inputs.path_text(names)
    changed, pins, trees = {}, dict(w["bases"]), {}
    assets = c.need("project", t["project"]).get("preserved_assets", {})
    for n, path in w["paths"].items():
        git(path, "add", "-A", "--", ".")
        base = w["bases"][n]
        names = set(changed_paths(base, path))
        current_head, trees[n] = git(path, "rev-parse", "HEAD", "HEAD^{tree}").splitlines()
        if current_head != base:
            # Net tree differences alone lose a staged revert of an earlier checkpoint.
            # Keep its ancestry and check scope across all intermediate changes.
            # Include changes made by merges themselves, even if a later merge undoes them.
            history = git(path, "log", "--format=", "--diff-merges=first-parent", "--name-only", "--no-renames", "-z",
                          base + "..HEAD", "--", binary=True)
            names.update(filter(None, delivery_inputs.path_text(history).split(chr(0))))
            names.update(changed_paths("HEAD", path))
        require(names.isdisjoint(assets.get(n, {})), "preserved_asset_changed")
        names = sorted(names)
        for filename in names:
            require(
                scopes.matches(n + "/" + filename, t["scope"]),
                "scope",
                n + "/" + filename,
            )
            item = Path(path) / filename
            require(not checks.PRIVATE.search(filename), "private_file", filename)
            require(not item.is_symlink(), "private_file", filename)
            if item.is_dir():
                # A deleted file can now be a directory. New children have their own
                # scope and content checks. Do not admit a tracked directory entry.
                staged = git(path, "ls-files", "-z", "--", ":(literal)" + filename, binary=True)
                require(filename.encode() not in staged.split(b"\0"), "private_file", filename)
            elif item.exists():
                require(item.is_file() and not checks.SECRET.search(item.read_bytes()), "private_file", filename)
        if names:
            changed[n] = names
    require(changed, "no_change")
    for n in changed:
        path = w["paths"][n]
        head = git(path, "rev-parse", "HEAD")
        require(git(path, "merge-base", head, w["bases"][n]) == w["bases"][n], "base_changed")
        for subject in git(path, "log", "--format=%s", w["bases"][n] + "..HEAD").splitlines():
            require(
                re.search(r"(?<![\w.-])" + re.escape(t["id"]) + r"(?![\w.-])", subject),
                "missing_ticket",
            )
        if head != w["bases"][n]:
            # Publication sends ancestry too. A final deletion cannot sanitize a
            # secret that remains readable in an earlier local checkpoint.
            revision = w["bases"][n] + "..HEAD"
            history = git(path, "log", "--format=%B", revision, binary=True)
            require(not checks.SECRET.search(history), "private_history", n)
            ids = git(path, "rev-list", "--objects", "--no-object-names", revision).splitlines()
            total = 0
            for oid in ids:
                if git(path, "cat-file", "-t", oid) == "blob":
                    total += int(git(path, "cat-file", "-s", oid))
                    require(total <= 96 * 1024 * 1024, "source_budget")
                    require(not checks.SECRET.search(git(path, "cat-file", "blob", oid, binary=True)),
                            "private_history", n)
        require(not checks.SECRET.search(t["title"].encode()), "private_history", n)
        if git(path, "diff", "--cached", "--name-only", "HEAD"):
            trailer = github_app.work_item(c, t, n)
            subject = t["id"] + " " + " ".join(t["title"].split())[:120]
            git(path, "commit", "-m", subject, *(["-m", trailer] if trailer else []))
        pins[n], trees[n] = git(path, "rev-parse", "HEAD", "HEAD^{tree}").splitlines()
    cid = digest([w["id"], pins])[:32]
    candidate = c.put(
        "candidate",
        cid,
        dict(
            project=t["project"],
            ticket=t["id"],
            attempt=w["id"],
            bases=w["bases"],
            **({"on": w["on"]} if w.get("on") else {}),
            pins=pins,
            changed=changed,
            # A diagnostic for repeated trees. Never substitute it for a signed proof.
            source_tree=digest(trees),
            created=now(),
        ),
    )
    economy.check_storage(c, w["id"], w["paths"])
    c.put("workspace", w["id"], dict(w, candidate=cid))
    return candidate


def command_plan(policy):
    """Resolve local and remote command sources without probing a worker or runtime."""
    tests = list(policy.get("checks", []))
    if policy.get("product"):
        tests.append(
            dict(
                id="product",
                argv=["python3", "-m", "unittest", "-v"],
                cwd="app",
                minimum=2,
                cases=["test_slot", "test_order"],
            )
        )
    return dict(commands=tests, remote=policy.get("remote_checks", []),
                environment=delivery_readiness.contract(policy))


def plan(p, t=None):
    policy = p.get("policy", {})
    commands = command_plan(policy)
    controls, conflicts = [], []
    for repo, root in mirrors(p).items():
        for hook in sorted((Path(root) / "hooks").glob("*")):
            if not hook.name.endswith(".sample") and os.access(hook, os.X_OK):
                controls.append([repo, hook.name, digest(hook.read_bytes()), "disabled in controller"])
                if hook.name not in policy.get("known_hooks", []):
                    conflicts.append("unregistered hook " + hook.name)
        for hook in p.get("inventory", {}).get(repo, {}).get("hooks", []):
            controls.append([repo, hook, "source inventory", "not invoked"])
            if hook not in policy.get("known_hooks", []):
                conflicts.append("unregistered source hook " + hook)
    ids = [s["id"] for s in [*commands["commands"], *commands["remote"]]]
    review = code_review.policy(policy)
    if review:
        ids.append(code_review.OPERATION)
    if rollout.enabled(policy):
        ids.append(rollout.CONTROL)
    if len(set(ids)) != len(ids):
        conflicts.append("duplicate check")
    if delivery_readiness.CONTROL in ids:
        conflicts.append("reserved environment control")
    elif commands["environment"]["active"]:
        ids.append(delivery_readiness.CONTROL)
    for rule in policy.get("required", []):
        if rule not in ids:
            conflicts.append("missing executor " + rule)
    assets = p.get("preserved_assets", {})
    return dict(
        **({"preserved_assets": quality_assets.summary(assets)} if assets else {}),
        **commands,
        quality=quality.plan(p),
        **({"code_review": review} if review else {}),
        **({"lane": dict(target=p["delivery_lane"], decision=t.get("lane_grant", {}).get("approval") if t else None)}
           if p.get("delivery_lane") else {}),
        **({"lane_review": p["lane_review"]["approval"]} if p.get("lane_review") else {}),
        controls=controls,
        conflicts=conflicts,
        browser=policy.get("product", False),
        image=checks.image(policy),
        authority="controller",
        ticket=t["id"] if t else None,
        edit="static",
        stages={
            "edit": "check.edit • current worktree",
            "staged": "check.edit stage=staged • Git index",
            "push": "check.edit stage=push • committed HEAD, local only",
            "candidate": "check.run • isolated pinned commands, attested services and product checks",
            "promotion": "Git review only • preserved assets" if assets else "release.run • signed artifact readback",
        },
        push="local only",
        scope="pinned components excluding preserved assets" if assets else "all pinned components",
        claims=t["acceptance"] if t else [],
        exclusions=t.get("exclusions", []) if t else [],
        inputs={
            f.name: digest(f.read_bytes())
            for f in [*checks.ROOT.glob("delivery*.*"), *checks.ROOT.glob("quality*.*"),
                      *checks.ROOT.glob("execution*.*"),
                      *(checks.ROOT.glob("lane*.py") if p.get("delivery_lane") or p.get("lane_review") else []),
                      *([checks.ROOT / name for name in ("code_review.py", "review_protocol.py", "capabilities.py")]
                        if review else []),
                      checks.ROOT / "core.py", checks.ROOT / "operations.py", checks.ROOT / "ops_writer.py",
                      checks.ROOT / "knowledge.py", checks.ROOT / "economy_verify.py",
                      checks.ROOT / "intent.py", checks.ROOT / "scopes.py", checks.ROOT / "ticket_refinement.py",
                      checks.ROOT / "ticket_investigation.py", checks.ROOT / "assurance.py"]
        },
    )


def validate_note(note):
    require(isinstance(note, dict) and isinstance(note.get("es", {}), dict), "unsafe_note")
    for data in (note, note.get("es", note)):
        for k in ("title", "body", *[key for key in ("action", "restriction", "migration", "deadline")
                                     if key in data]):
            v = data.get(k, "")
            require(
                isinstance(v, str)
                and 0 < len(v.strip()) <= 700
                and v == v.strip()
                and not re.search(
                    r"[<>@]|https?://|\b[A-Z]{2,}-\d+|\b(private|secret|confidential|password|token|CVE|guarantee|faster|speedup|instant|100%)\b|\d+%",
                    v,
                    re.I,
                )
                and not re.search(
                    r"\b(?:twice|times as|as fast|quicker|speedier|within|in|under|less than|up to)\s+"
                    r"(?:as fast|(?:an?|one|two|three|\d+(?:\.\d+)?)\s*(?:milliseconds?|ms|seconds?|minutes?|hours?|days?|x))\b"
                    r"|\b\d+(?:\.\d+)?\s*(?:ms|seconds?|minutes?|hours?|days?|x)\b",
                    v, re.I,
                )
                and not re.search(r"\b(?:faster|quicker|speedup|speedier|accelerat\w+|instantly|"
                                  r"half the time|no waiting|without delay|in seconds|milliseconds|"
                                  r"más rápid[oa]s?|instantáne[oa]s?|sin demora|en segundos)\b", v, re.I)
                and not checks.SECRET.search(v.encode()),
                "unsafe_note",
                k,
            )
    fields = ("title", "body", "action", "restriction", "migration", "deadline")
    out = {k: note[k] for k in fields if k in note}
    if "es" in note:
        require(set(out) <= note["es"].keys(), "incomplete_translation")
        out["es"] = {k: note["es"][k] for k in out}
    return out


def serving_policy(policy):
    # Editing copy approvals does not change a previously signed deployment.
    return digest({key: value for key, value in policy.items()
                   if key not in ("note_contracts", "require_note_contracts")})


def note_contract(policy, change):
    contracts = policy.get("note_contracts", {})
    require(isinstance(contracts, dict), "unapproved_claim", change)
    if change not in contracts:
        return None
    contract = contracts[change]
    require(isinstance(contract, dict) and isinstance(contract.get("checks"), list)
            and contract["checks"] and all(isinstance(rule, str) and rule.strip() for rule in contract["checks"])
            and isinstance(contract.get("corrections", []), list), "unapproved_claim", change)
    audience = safe(contract.get("audience", "public"))
    for copy in [contract.get("note"), *contract.get("corrections", [])]:
        require(isinstance(copy, dict) and copy.get("audience", audience) == audience,
                "unapproved_claim", change)
    return contract


def changes(t, policy):
    key = t.get("prd") or t.get("parent") or t["id"]
    contract = note_contract(policy, key)
    note = t.get("note")
    audience = "public"
    journey = None
    if note is not None or contract:
        # A ticket may suggest text or add evidence, never authorize its own claims.
        if note is None:
            note = contract.get("note")
        public = validate_note(note)
        require(contract and public == validate_note(contract.get("note")), "unapproved_claim", key)
        audience = safe(contract.get("audience", "public"))
        require(note.get("audience", audience) == audience, "unapproved_claim", key)
    elif t.get("scenario") == "waitlist":
        journey = "waitlist"
        public = dict(
            title="Join the waitlist for an earlier visit",
            body="Choose Join waitlist in Appointments. Keep your visit until you accept another time. Declining an offer keeps your booking.",
            es=dict(
                title="Lista de espera",
                body="Elige la lista de espera en Citas. Tu reserva se mantiene hasta que aceptes otro horario.",
            ),
        )
    elif t.get("scenario") == "checkout":
        journey = "checkout"
        public = dict(title="Checkout update", body="This version includes changes to order processing.")
    else:
        public = dict(
            title="Maintenance",
            body="No customer-facing changes announced in this version.",
            es=dict(title="Mantenimiento", body="No se anuncian novedades en esta versión."),
        )
    metadata = note or {}
    evidence = metadata.get("evidence", [])
    require(isinstance(evidence, list) and all(isinstance(v, str) for v in evidence), "note_evidence")
    return dict(
        id=key,
        category=safe(metadata.get("category", "change" if note or journey else "maintenance")),
        surface=safe(metadata.get("surface", "product")),
        checks=sorted(set(evidence + (contract["checks"] if contract else []))),
        journey=journey,
        audience=audience,
        note=public,
        tickets=[t["id"]],
        before=t.get("before"),
        after=t["acceptance"],
    )


def feed(c, project, audience="public", release=None):
    state = c.get("deployment", project, {})
    rid = release or state.get("active")
    result = []
    seen = set()
    while rid:
        require(rid not in seen, "release_cycle")
        seen.add(rid)
        r = c.need("release", rid)
        require(
            r["project"] == project and r["state"] in ("active", "retired", "withdrawn", "canary", "paused"),
            "not_serving",
        )
        m = r["manifest"]
        correction = c.get("correction", rid)
        if r["state"] == "withdrawn":
            notes = [{"title": "Withdrawn", "body": "An earlier version has been restored."}]
        else:
            edits = (correction or {}).get("entries", {})
            notes = [
                edits.get(digest(change), change["note"])
                for change in m["changes"]
                if change["audience"] in ("public", audience)
            ]
        result.append(history_entry(m, notes))
        rid = m.get("previous")
    return result


def history_entry(manifest, notes):
    entry = dict(version=manifest["version"], date=manifest["date"], notes=notes)
    if manifest.get("client_version"):
        entry["client_version"] = manifest["client_version"]
    return entry


def surviving_paths(project, prior, material, contributions):
    """Cancel complete file reversions, even when a later change touches the file again."""
    touches = {}
    result = {}
    for work, paths in contributions:
        result[work["id"]] = material.intersection(paths)
        for path in result[work["id"]]:
            touches.setdefault(path, []).append(work)
    # Only overlapping edits need history. Share reads within this reconciliation
    # by immutable tree and repository, never across independent preflights.
    groups = {}
    histories = {}
    for path, works in touches.items():
        if len(works) < 2:
            continue
        repo, name = path.split("/", 1)
        pins = [prior[repo], *(work["pins"][repo] for work in works)]
        histories[path] = pins
        for pin in pins:
            groups.setdefault((repo, pin), set()).add(name)
    entries = {(repo, pin): delivery_inputs.identities(mirrors(project)[repo], pin, names, git)
               for (repo, pin), names in groups.items()}
    for path, pins in histories.items():
        repo, name = path.split("/", 1)
        stack = [(entries[repo, pins[0]][name], None)]
        for work, pin in zip(touches[path], pins[1:]):
            current = entries[repo, pin][name]
            match = next((i for i, item in enumerate(stack) if item[0] == current), None)
            if match is None:
                stack.append((current, work["id"]))
            else:
                for _, key in stack[match+1:]:
                    result[key].discard(path)
                result[work["id"]].discard(path)
                del stack[match+1:]
    return result


def since(c, p, previous):
    """Where the serving release stands in each repository, and which repositories it did not have yet.

    One that joined the project later counts from the state it came with.
    """
    if not previous:
        return {n: i["head"] for n, i in p["inventory"].items()}, []
    prior = c.need("release", previous)["manifest"]["pins"]
    first = sorted(p["mirrors"].keys() - delivery_inputs.spoken(p, prior).keys())
    return dict(prior, **{n: p["joined"][n]["head"] for n in first}), first


def reconcile(c, p, candidate, previous, *, review=False):
    """Account for commits since the serving release, including intervening landings."""
    import knowledge

    prior, first = since(c, p, previous)
    material = set()
    unlinked = {}
    for n, path in mirrors(p).items():
        base, tip = prior[n], candidate["pins"][n]
        require(git(path, "merge-base", base, tip) == base, "nonlinear_release", n)
        # Equal pins have no intervening commits. Still read both trees below:
        # a present commit can refer to a missing tree.
        unlinked[n] = set() if base == tip else set(git(path, "rev-list", base + ".." + tip).splitlines())
        paths = git(path, "diff", "--no-renames", "--name-only", "-z", base, tip, "--", binary=True)
        material.update(n + "/" + s for s in delivery_inputs.path_text(paths).split(chr(0)) if s)
    landed = [
        r
        for r in c.all("pr")
        if r["state"] == "landed" and r["project"] == p["id"] and r["id"] != candidate["id"]
    ]
    records, cancelled, grouped = {}, [], {}
    contributions = []
    for work in [*(c.need("candidate", x["id"]) for x in landed), candidate]:
        applicable = False
        for n in work["changed"]:
            tip = work["pins"][n]
            if tip not in unlinked[n]:
                continue
            applicable = True
            included = git(mirrors(p)[n], "rev-list", work["bases"][n] + ".." + tip).splitlines()
            unlinked[n].difference_update(included)
        if not applicable:
            continue
        paths = {n + "/" + s for n, names in work["changed"].items() for s in names}
        contributions.append((work, paths))
    surviving = surviving_paths(p, prior, material, contributions)
    for work, _ in contributions:
        if not surviving[work["id"]]:
            cancelled.append(work["ticket"])
            continue
        task = c.need("ticket", work["ticket"])
        intent = c.need("attempt", work["attempt"])["intent"]
        require(
            intent == knowledge.pins(c, task)
            and not task["hold"]
            and (task["state"] not in ("cancelled", "rejected", "suspended")
                 or (work["id"] == candidate["id"]
                     and (upstream.waiting(task) or task["state"] == "suspended" and task.get("cause") == "deployment_uncertain"))),
            "stale_companion",
            task["id"],
        )
        if work["id"] != candidate["id"]:
            from work import blockers
            proof = c.need("proof", work["id"])
            require(task["project"] == p["id"] and not blockers(c, task, False), "stale_companion", task["id"])
            fingerprint = ticket_refinement.fingerprint(task)
            # A deferred pre-upgrade landing must earn fresh proof on the combined files below.
            require(
                proof["passed"] and c.need("pr", work["id"])["verified_run"] == proof["run"]
                and proof["manifest"].get("acceptance", fingerprint) == fingerprint,
                "companion_proof",
            )
            for ref in proof["evidence"]:
                c.read(ref)
            records[work["id"]] = dict(run=proof["run"], evidence=proof["evidence"], intent=intent,
                                       ticket=task["id"], acceptance=fingerprint)
        entry = changes(task, p["policy"])
        entry["paths"] = sorted(surviving[work["id"]])
        identity = (entry["id"], entry["audience"], digest(entry["note"]))
        if identity not in grouped:
            grouped[identity] = entry
        else:
            require(grouped[identity]["surface"] == entry["surface"]
                    and grouped[identity]["category"] == entry["category"], "conflicting_change")
            for field in ("checks", "paths"):
                grouped[identity][field] = sorted(set(grouped[identity][field] + entry[field]))
            grouped[identity]["tickets"].append(task["id"])
            grouped[identity]["after"].extend(task["acceptance"])
    result = dict(material=sorted(material), cancelled=cancelled, companions=records)
    if first:
        # The serving release has nothing of these. What they came with goes out for the first time too.
        result["first_release"] = {n: prior[n] for n in first}
    if not candidate["changed"] and candidate.get("ticket"):
        request = c.get("ticket", candidate["ticket"], {}).get("release_request", {})
        if "history" in request:
            import delivery_baseline

            receipt = delivery_baseline.approved_archive(c, p, request["history"])
            require(receipt["previous"] == previous and request["revision"] == p["rev"]
                    and candidate["bases"] == candidate["pins"] == receipt["pins"] == request["pins"]
                    and all(values == set(receipt["commits"][name]) for name, values in unlinked.items()),
                    "history_changed")
            result["archive"] = receipt
            return list(grouped.values()), result
    if any(unlinked.values()):
        # A verified PR can start on someone else's upstream work. It cannot
        # attest those commits for delivery. An external merge needs its own base evidence.
        from publication import observed_base

        require(review and candidate["changed"], "untracked_commit",
                str({k: sorted(v)[:2] for k, v in unlinked.items() if v}))
        outside, waits = {}, upstream.waiting(c.need("ticket", candidate["ticket"]))
        for repo, unknown in unlinked.items():
            if not unknown:
                continue
            base = candidate["bases"][repo]
            seen = observed_base(c, p, repo, base, behind=waits)
            ancestors = git(mirrors(p)[repo], "rev-list", prior[repo] + ".." + base).splitlines()
            require(unknown.issubset(ancestors), "untracked_commit")
            outside[repo] = dict(seen, commits=len(unknown), digest=digest(sorted(unknown)))
        result["upstream"] = outside
    return list(grouped.values()), result


def bind_commands(c, p, t, candidate, spec):
    import knowledge

    knowledge.bind_checks(c, t, spec, p["policy"])
    delivery_readiness.attach_commands(spec, p["policy"])
    if spec["outside_scope"]:
        delivery_scope.check_documents(spec, t, candidate)


def resolved_plan(c, p, t, candidate=None):
    import sys

    if candidate is None:
        workspace = c.get("workspace", t.get("attempt") or "", {})
        cid = workspace.get("candidate") or t.get("candidate")
        candidate = c.need("candidate", cid) if cid else {"pins": heads(p)}
    require(candidate.get("ticket", t["id"]) == t["id"], "wrong_candidate")
    spec = plan(p, t)
    spec.update(drivers=checks.driver_digest(), pins=candidate["pins"], version_clients=[], python=sys.version,
                staged="scope and private file checks", release="signed readback",
                target=p["policy"].get("remote_target", {}).get("origin", "local"))
    if spec.get("preserved_assets") or t.get("review_target"):
        spec.update(release="disabled", target="Git review only", review_only=True)
    spec["acceptance"] = ticket_refinement.plan(c, p, t)
    rows = spec["acceptance"]["criteria"]
    linked = [r for r in rows if "link" in r]
    mixed = linked and any("path" in r for r in rows)
    if not t.get("release_request") and (mixed or any(r.get("must_change") for r in linked)):
        spec["change_baseline"] = delivery_cases.latest_base(c, p, candidate.get("bases", candidate["pins"]))
    bind_commands(c, p, t, candidate, spec)
    if spec["browser"]:
        spec["runtime"] = checks.browser_identity()
    import execution
    assurance.apply(c, p, t, candidate, spec)
    return inventory_controls(p, execution.attach(c, spec, p, t))


def inventory_controls(p, spec):
    # A nested HTML input may drive a tool rather than a shipped UI. Keep it
    # in the checked sources. Bind the owner's classification to its siblings too.
    reviews = dict(p["policy"].get("non_client_entries", {}))
    for repo, pin in spec["pins"].items():
        files = delivery_inputs.paths(mirrors(p)[repo], pin, git)
        for name in files:
            copilot_hook = name.startswith(".github/hooks/") and name.endswith(".json") and name.count("/") == 2
            if copilot_hook or name.startswith((
                ".github/workflows/", ".husky/", ".githooks/", ".claude/hooks/",
                ".circleci/", ".codex/hooks/", ".buildkite/",
            )) or name in (
                ".pre-commit-config.yaml",
                "lefthook.yml",
                "Jenkinsfile",
                ".gitlab-ci.yml",
                ".agents/hooks.json",
                ".claude/settings.json",
                ".codex/config.toml",
                ".codex/hooks.json",
                ".cursor/hooks.json",
                ".pre-commit-config.yml",
                "lefthook.yaml",
            ):
                spec["controls"].append([repo, name, "pinned", "not invoked"])
                if p["policy"].get("strict_controls") and name not in p["policy"].get("known_controls", []):
                    spec["conflicts"].append("unregistered control " + name)
            key = repo + "/" + name
            explicit = key in p["policy"].get("client_entries", [])
            if review := reviews.pop(key, None):
                folder = name.rsplit("/", 1)[0]
                if git(mirrors(p)[repo], "rev-parse", pin + ":" + folder) == review["tree"]:
                    spec["controls"].append([repo, name, review["tree"], review["reason"]])
                    if not explicit:
                        continue
                else:
                    spec["conflicts"].append("changed non-client entry " + key)
            if (name.lower().split("/")[-1] == "index.html" and not name.startswith(("examples/", "tests/"))
                    or name.endswith((".swift", "Activity.kt", "Activity.java", ".xaml", ".storyboard"))
                    or explicit):
                spec["version_clients"].append(key)
    spec["conflicts"].extend("missing non-client entry " + key for key in sorted(reviews))
    if spec["version_clients"] and not spec["browser"]:
        # Non-Orchard clients must supply an independent installed-client verdict.
        for component in sorted({path.split("/")[0] for path in spec["version_clients"]}):
            required = {"version:" + component, "history:" + component}
            if not any(required <= set(x["cases"]) for x in spec["remote"]):
                spec["conflicts"].append("missing rendered version/history verifier for " + component)
    return spec


def inspection_plan(c, t, cid=None):
    p = c.need("project", t["project"])
    workspace = c.get("workspace", t.get("attempt") or "", {})
    cid = cid or workspace.get("candidate") or t.get("candidate")
    if cid:
        return recipe(c, c.need("candidate", cid), p, t, review=True)[0]
    plan = resolved_plan(c, p, t)
    plan["prd_checks"] = delivery_review.resolve(
        c, p, t, None, {"companions": {}}, c.get("deployment", p["id"], {}).get("active"))
    return plan


def recipe(c, candidate, p, t, *, review=False):
    ttl = p["policy"].get("canary_seconds", 86400)
    require(type(ttl) is int and 1 <= ttl <= 30 * 86400, "invalid_canary_period")
    require(not (t.get("canary") and p["policy"].get("remote_target"))
            or rollout.enabled(p["policy"]), "unsupported_remote_canary")
    spec = resolved_plan(c, p, t, candidate)
    d = c.get("deployment", p["id"], {})
    previous = d.get("active")
    history = feed(c, p["id"])
    entries, reconciliation = reconcile(c, p, candidate, previous, review=review)
    if "upstream" in reconciliation:
        spec["review_only"] = True
    groups = delivery_review.resolve(c, p, t, candidate, reconciliation, previous)
    spec["prd_checks"] = groups
    spec["companions"] = {r["ticket"]: ticket_refinement.plan(c, p, c.need("ticket", r["ticket"]))
                          for r in reconciliation["companions"].values()}
    if "assurance" in spec:
        # Place checks over everything this release ships, including earlier unreleased landings,
        # and keep a surviving companion's acceptance observed before release.
        assurance.widen(c, p, t, candidate, spec, reconciliation)
    record = dict(
        version="1." + str(d.get("sequence", 0) + 1) + ".0",
        date=datetime.date.fromtimestamp(candidate["created"]).isoformat(),
        notes=[item["note"] for item in entries if item["audience"] == "public"],
    )
    manifest = dict(
        schema=1,
        project=p["id"],
        ticket=t["id"],
        candidate=candidate["id"],
        pins=candidate["pins"],
        version=record["version"],
        date=record["date"],
        changes=entries,
        reconciliation=reconciliation,
        acceptance=ticket_refinement.fingerprint(t),
        conformance={k: dict(revision=v["revision"], digest=v["digest"], children=v["children"],
                             pending=v["pending"], plan=digest(v["suite"])) for k, v in groups.items()},
        previous=previous,
        intent=c.need("attempt", candidate["attempt"])["intent"],
        policy=digest(p["policy"]),
        serving_policy=serving_policy(p["policy"]),
        deployment=d.get("sequence", 0),
        config=p["policy"].get("configuration", {}),
        migrations=[dict(id=m["id"], phase=m["phase"], revision=m["rev"], read=m["read"])
                    for m in c.all("schema") if m["project"] == p["id"]],
    )
    if "preserved_assets" in spec:
        manifest.update(preserved_assets=spec["preserved_assets"], git_only=True)
    if "assurance" in spec:
        # Only the placement and settings: the manifest is part of the proof key.
        manifest["assurance"] = {k: spec["assurance"][k] for k in ("tier", "settings", "deferred", "blocking")}
    if exposure := rollout.plan(c, p, t, spec, previous):
        manifest["rollout"] = exposure
    from economy_replay import gate

    manifest["reproductions"] = gate(c, candidate)
    if previous and entries and all(v["surface"] == "service" for v in entries) and "first_release" not in reconciliation:
        # Preserve client identity only for a service-only deployment. A changed
        # client must earn a fresh rendered-verification result as a new build.
        paths = reconciliation["material"]
        require(not any(s.lower().endswith((".html", ".js", ".css", ".swift", ".kt", ".tsx", ".jsx"))
                        for s in paths), "client_changed")
        prior = c.need("release", previous)["manifest"]
        record["client_version"] = manifest["client_version"] = prior.get("client_version", prior["version"])
    return spec, manifest, [record, *history]


def inherited(p, files, scan, bases, policy):
    """Take what was there before out of the findings of this scan, and return it."""
    found = scan["findings"]
    if not found:
        return []
    before = delivery_inputs.source(p, bases, git, include={f["path"] for f in found})
    scan["findings"] = checks.stops(files, found, before, checks.scan(before, policy)["findings"], policy)
    new = {id(f) for f in scan["findings"]}
    return [f for f in found if id(f) not in new]


def request_release(c, a):
    """Only the owner can request promotion without a source edit."""
    import work

    require(c.role == "owner" and a.get("authorized") is True, "denied")
    require(set(a) <= set("project expected pins authorized id title acceptance verification budget rules dependencies "
                          "risk max_attempts history".split()), "invalid_release_request")
    p = c.need("project", a["project"])
    require(type(a.get("expected")) is int and p["rev"] == a["expected"], "stale_revision")
    require(not p.get("preserved_assets"), "git_review_only")
    require(not project_extend.unread(p) and p["mirrors"] and a.get("pins") == heads(p), "stale_base")
    release = dict(pins=a["pins"], revision=p["rev"])
    if "history" in a:
        import delivery_baseline

        review = delivery_baseline.approved_archive(c, p, a["history"])
        require(review["pins"] == a["pins"], "stale_base")
        delivery_baseline.confirm_heads(c, review)
        release["history"] = review["history"]
    fields = {k: v for k, v in a.items() if k not in ("expected", "pins", "history")}
    fields.setdefault("title", "Release current verified sources")
    fields.setdefault("acceptance", [ticket_refinement.RELEASE])
    fields["scope"] = [name + "/**" for name in sorted(p["mirrors"])]
    return work.submit(c, fields, release=release)


def pin_current(c, t, slot):
    """Use the mirrors directly. No worktree, generated patch or branch is needed."""
    guard(c, t["id"], slot["id"])
    pins = t["release_request"]["pins"]
    require(pins == heads(c.need("project", t["project"])), "stale_base")
    return c.put("candidate", digest([slot["id"], pins])[:32], dict(
        project=t["project"], ticket=t["id"], attempt=slot["id"],
        bases=pins, pins=pins, changed={}, created=now()), 0)


def validate_source(c, cand, t, p):
    if request := t.get("release_request"):
        require(t.get("candidate") == cand["id"] and not cand["changed"] and
                cand["bases"] == cand["pins"] == request["pins"] == heads(p), "stale_base")
        return
    w = c.need("workspace", cand["attempt"])
    require(w.get("candidate") == cand["id"] and not w.get("removed"), "superseded")
    validate(w, cand["pins"])


def preflight(c, cand, *, review=False):
    t = guard(c, cand["ticket"], cand["attempt"], waiting=review)
    p = c.need("project", t["project"])
    require(review or not (p.get("preserved_assets") or t.get("review_target")), "git_review_only")
    validate_source(c, cand, t, p)
    if p.get("delivery_lane"):
        import lanes
        require(t["role"] == "implementation", "lane_grant_required")
        lanes.validate(c, p, t, cand)
    elif p.get("lane_review"):
        import lane_policy
        lane_policy.check_boundary(c, p, cand["pins"])
    with delivery_stack.assumed(c, cand if review else {}):  # A landing goes by what is really there.
        spec, manifest, history = recipe(c, cand, p, t, review=review)
    return t, p, spec, manifest, history, delivery_stack.key(t, spec, manifest, history)


def report(c, candidate, key, landed=False):
    """The proof, if it still counts. What has `landed` goes on, even when the machine that checked it may not any more."""
    run = c.need("proof", candidate)
    require(run["passed"] and run["key"] == key and run["verifier"] == c.instance
            and (landed or reach.trusted(c, reach.results(run))), "proof_required")
    for ref in run["evidence"]:
        c.read(ref)
    project = c.need("project", run["project"])
    require(not delivery_readiness.failed(c, project), delivery_readiness.FAILURE)
    delivery_readiness.confirm(c, run, delivery_readiness.contract(project["policy"]))
    return run


def verify_batch(c, p, candidate, run):
    """Probe unsafe prefixes before CAS and isolate interaction failures."""
    policy = p["policy"]
    order = [n for n in dict.fromkeys([*policy.get("landing_order", []), *candidate["changed"]])
             if n in candidate["changed"]]
    if len(order) < 2:
        return
    commands = run["plan"]["commands"]
    failed = {x["rule"] for x in run["tests"] if x["state"] == "failed"}
    if not failed and not policy.get("landing_order"):
        return
    if failed:
        # Hold all unchanged consumers constant. A failure confined to the
        # combination is different from a failure in one arm.
        commands = [x for x in commands if x["id"] in failed]
        subsets = [[name] for name in order]
    else:
        commands = [x for x in commands if x.get("compatibility", True)]
        subsets = [order[:i] for i in range(1, len(order))]
    require(commands and len(subsets) <= 16, "batch_review_required")
    outcomes = run["intermediate"] = []
    def probe(subset):
        pins = dict(candidate["bases"])
        pins.update({name: candidate["pins"][name] for name in subset})
        files = source(p, pins)
        checks_run = []
        for command in commands:
            components = command.get("components", pins)
            artifact = c.blob(checks.tar({k:v for k,v in files.items() if k.partition("/")[0] in components}))
            run["evidence"].append(artifact)
            run.setdefault("private_evidence", []).append(artifact)
            import execution
            check = execution.run(c, run["plan"], c.home / "artifacts" / artifact, policy, command, place=run.get("place"))
            check["artifact"] = artifact
            check["log_ref"] = c.blob(check.pop("log").encode())
            run["evidence"].append(check["log_ref"])
            checks_run.append(check)
        passed = all(t["state"] == "passed" for t in checks_run)
        outcomes.append(dict(components=subset, pins=pins, artifact=artifact,
                             passed=passed, checks=checks_run))
        return passed
    for subset in subsets:
        passed = probe(subset)
        if not failed:
            require(passed, "unsafe_landing_order", ", ".join(subset))
    if failed:
        run["isolation"] = ("interaction" if all(x["passed"] for x in outcomes)
                            else "individual failure or inconclusive")
        if run["isolation"] == "interaction" and len(outcomes)<16 and probe([]):
            # Bisect, then try single removals when neither half fails alone.
            # Never accept a broken instrument as evidence of a smaller cause.
            suspect = list(order)
            seen = {tuple(x["components"]) for x in outcomes}
            while len(suspect)>2 and len(outcomes)<16:
                half = len(suspect)//2
                options = [suspect[:half], suspect[half:]]
                options.extend(suspect[:i] + suspect[i+1:] for i in range(len(suspect)))
                for subset in options:
                    if tuple(subset) in seen or len(outcomes)>=16:
                        continue
                    seen.add(tuple(subset))
                    probe(subset)
                    if {v["rule"] for v in outcomes[-1]["checks"] if v["state"]=="failed"} == failed:
                        suspect = subset
                        break
                else:
                    break
            run["suspect"] = dict(components=suspect, failed=sorted(failed), base=candidate["bases"],
                                  bounded=len(outcomes)>=16, action="repair before integration")


def verify(c, a):
    cid = a["candidate"]
    cand = c.need("candidate", cid)
    t, p, spec, manifest, history, key = preflight(c, cand, review=True)
    policy = p["policy"]
    if "execution" in spec:
        require(spec["execution"]["selected"], "execution_requirements")
    old = c.get("proof", cid, {})
    if (not a.get("fresh") and old.get("key") == key and old["passed"]
            and not delivery_readiness.failed(c, p) and reach.trusted(c, reach.results(old))):
        return dict(report(c, cid, key), cached=True)
    require(old.get("state") != "running" or old["updated"] + 600 < now(), "busy")
    import work

    where = work.check_where(c, t, now(), c.admitted[1] if c.admitted and c.admitted[0] == cid else None)
    require(where, "ci_capacity")
    started = time.monotonic()
    run = dict(
        state="running",
        passed=False,
        verifier=c.instance,
        key=key,
        plan=spec,
        candidate=cid,
        project=p["id"],
        ticket=t["id"],
        ticket_version=t.get("version", 0),
        start=now(),
        run=uid(),
        cached=False,
        evidence=[],
        **({} if where == "local" else {"place": where}),
    )
    slot = c.need("attempt", cand["attempt"])
    if old.get("state") == "running":
        from work import pending_check

        require(pending_check(c, t, slot, cid) == old, "busy")
        stopped = dict(old, state="interrupted", passed=False, reason="superseded", interrupted_at=now())
        c.put("verification", old["run"], stopped, 0)
    if t.get("candidate") != cid or cid in slot.get("direct_checks", {}):
        # A direct caller can check several candidates without promoting
        # any of them to the ticket. Bind these runs to the active lease.
        checks_by_candidate = dict(slot.get("direct_checks", {}))
        checks_by_candidate[cid] = run["run"]
        c.put("attempt", slot["id"], dict(slot, direct_checks=checks_by_candidate), slot["rev"])
    import check_placement
    check_placement.bind(c, run, old)
    started_proof = c.put("proof", cid, run, old.get("rev", 0))
    c.commit()
    try:
        require(not spec["environment"]["missing"], delivery_readiness.FAILURE,
                canonical(spec["environment"]["missing"]))
        require(not spec["conflicts"], "control_conflict", str(spec["conflicts"]))
        files = source(p, cand["pins"])
        assertions = spec["acceptance"]["criteria"]
        paths = {row["path"] for row in assertions if "path" in row}
        authored = {path: files.get(path) for path in paths}
        if spec["quality"]["packs"]:
            result = quality.scan(c, p, files, cand["pins"], cand["bases"], candidate=cid)
            run["quality"] = result["id"]
            run["evidence"].append(result["report"])
            if result["blocking"]:
                run["findings"] = result["blocking"][:40]
                raise Error("quality_failure", str(run["findings"][0]))
        scan = checks.scan(files, policy)
        scan["inherited"] = inherited(p, files, scan, cand["bases"], policy)
        run["evidence"].append(c.blob(canonical(scan).encode()))
        run.update(findings=scan["findings"][:40], inherited=scan["inherited"][:40], inherited_count=len(scan["inherited"]))
        if scan["findings"]:
            raise Error("static_failure", str(run["findings"][0]))
        # Source comparisons must never see candidate-only release history or generated assets.
        compare = any("compare_paths" in cmd for cmd in spec["commands"])
        sources = files.copy() if compare else None
        if spec["browser"]:
            script = (
                (checks.ROOT / "delivery_history.js")
                .read_text()
                .replace("__MW_HISTORY__", canonical(history))
                .encode()
            )
            files["app/millwright.js"] = (0o644, script)
            manifest["script"] = digest(script)
        files["MILLWRIGHT-RELEASE.json"] = (0o644, canonical(history).encode())
        artifact = c.blob(checks.tar(files))
        manifest.update(artifact=artifact, inventory=scan["inventory"])
        run.update(manifest=manifest, evidence=[*run["evidence"], artifact], tests=[])
        # Accepting external history needs a new candidate run, even for unchanged components.
        fresh = a.get("fresh") or "archive" in manifest["reconciliation"] or spec["environment"]["active"]
        planned = delivery_scope.authorize(c, run, files, policy, fresh, sources)
        require(
            spec["commands"] or spec["remote"] or policy.get("static_only") is True
            or any(not group["pending"] for group in spec["prd_checks"].values()),
            "missing_check",
            "register protected checks",
        )
        c.unlock()
        try:
            before = None
            if paths and not t.get("release_request"):
                # Read only the selected base blobs outside the writer transaction.
                before = delivery_inputs.source(p, cand["bases"], git, include=paths)
            path = c.home / "artifacts" / artifact
            delivery_scope.execute(c, run, policy, planned, sources)
            verify_batch(c, p, cand, run)
            if spec["browser"] and all(r["state"] == "passed" for r in run["tests"]):
                run["integrated"] = checks.integrated(path, policy, t, history, manifest["script"])
            if all(r["state"] == "passed" for r in run["tests"]):
                delivery_review.evaluate(c, path, p, run, spec["prd_checks"])
        finally:
            c.lock()
        t2, _, spec2, manifest2, history2, latest = preflight(c, cand, review=True)
        # A ticket below may have landed in the meantime, as foreseen.
        require(key in (latest, delivery_stack.foreseen(c, cand, t2, spec2, manifest2, history2)), "superseded")
        delivery_review.record(c, p, t, run)
        if all(x["state"] == "passed" for x in run["tests"]):
            delivery_readiness.seal(c, run)
        for remote in spec["remote"]:
            if all(x["state"] == "passed" for x in run["tests"]):
                run["tests"].append(transport.attest(c, p, remote, manifest))
        review = policy.get("review", {})
        claims = t["acceptance"] + t.get("requirements", []) + t.get("exclusions", [])
        required = []
        for claim in claims:
            bound = review.get("bindings", {}).get(claim)
            require(bound or not review.get("require_bindings"), "unbound_claim", claim)
            required.extend(bound or [])
        observed = [r["rule"] for r in run["tests"] if r["state"] == "passed"]
        if run.get("integrated"):
            observed += ["browser", run["integrated"]["scenario"]]
        changed = [repo + "/" + path for repo, names in cand["changed"].items() for path in names]
        excluded = [
            path
            for path in changed
            for pattern in review.get("protected", [])
            if fnmatch.fnmatchcase(path, pattern)
        ]
        run["review"] = dict(
            accepted=observed,
            unverified=sorted(set(required) - set(observed)),
            excluded=excluded,
            changes=changed,
            scope=t["scope"],
            claims=claims,
        )
        if "deferred" in spec:
            # Placement normally keeps bound checks blocking. Count any remaining one as deferred debt.
            deferred = {x["id"] for x in spec["deferred"]}
            run["review"]["deferred"] = sorted(set(required) & deferred)
            run["review"]["unverified"] = sorted(set(run["review"]["unverified"]) - deferred)
        ticket_refinement.review(c, run, files, t, observed, before, authored)
        for change in manifest["changes"]:
            require(set(change["checks"]) <= set(observed)
                    and (not change["journey"] or run.get("integrated", {}).get("scenario") == change["journey"]),
                    "unverified_note", change["id"])
        require(not excluded, "protected_change", str(excluded))
        require(not run["review"]["unverified"], "incomplete_coverage", str(run["review"]["unverified"]))
        run["state"] = next((r["state"] for r in run["tests"] if r["state"] != "passed"), "passed")
        run["passed"] = run["state"] == "passed"
    except (Error, OSError, ValueError) as e:
        reason = getattr(e, "code", "verification_error")
        # A changed verifier or intent invalidates evidence. Never ask a worker to fix the product for it.
        unavailable = ("service_unavailable", "executor_unavailable", "pack_unavailable",
                       "superseded", "stale_intent", "stale_policy", "unconfirmed_guest",
                       "execution_requirements", "private_docker_required", "budget_exhausted",
                       "artifact_changed", "artifact_corrupt", "missing_artifact", "untrusted_cache",
                       "evidence_unavailable", "worker_lost", delivery_readiness.FAILURE)
        state = "unavailable" if reason in unavailable else "failed"
        run.update(state=state, reason=reason, message=str(e)[:1200])
    lost = run.get("reason") == "worker_lost"
    if run.get("place") and (lost or any(x.get("place") and not x.get("cached") for x in reach.results(run))):
        reach.settle(c, run["place"], *((run["reason"], run["message"]) if lost else ()), project=p["id"])
    require(c.need("proof", cid)["rev"] == started_proof["rev"], "superseded")
    delivery_scope.retain(c, run)
    run["seconds"] = time.monotonic() - started
    c.put("verification", run["run"], run)
    delivery_readiness.record(c, run, policy)
    return c.put("proof", cid, run)


def disclosure(t, p, cand, proof):
    result = dict(ticket=t["id"], claims=t["acceptance"], scope=t["scope"], risk=t["risk"],
                  dependencies=t["dependencies"], rollback=t["recovery"], evidence=proof["run"],
                  pins=cand["pins"])
    if p.get("preserved_assets"):
        result.update(preserved_assets=quality_assets.summary(p["preserved_assets"]), git_only=True)
    if proof.get("plan", {}).get("review_only"):
        pins = {k: v["pin"] for k, v in proof["manifest"]["reconciliation"].get("upstream", {}).items()}
        return dict(result, review_only=True, upstream=pins)
    order = list(dict.fromkeys([*p["policy"].get("landing_order", []), *cand["changed"]]))
    exposure = proof["manifest"].get("rollout")
    return dict(result, rollout=dict(canary=bool(t.get("canary") or exposure), order=order, **(exposure or {}),
                    requires=["verified combination", "signed staging", "target readback"]))


def land(c, a):
    cand = c.need("candidate", a["candidate"])
    t, p, _, _, _, key = preflight(c, cand)
    require(not (t.get("experiment") and a.get("defer_release")), "exposure_denied")
    waiver = None
    current = heads(p)
    require(not (p.get("delivery_lane") and a.get("exception")), "lane_checks")
    if a.get("exception"):
        waiver = c.need("exception", cand["id"])
        proof = c.need("proof", cand["id"])
        require(
            c.role == "owner" and a["exception"] == waiver["run"] == proof["run"]
            and waiver["expires"] > now() and proof["key"] == key
            and not proof["passed"] and not proof.get("reason")
            and proof["state"] in ("failed", "skipped", "inconclusive", "unavailable")
            and not a.get("defer_release") and not c.get("pr", cand["id"]),
            "invalid_exception",
        )
        for ref in proof["evidence"]:
            c.read(ref)
    else:
        # An interrupted landing goes on with the proof it began with. Its record comes before the first move, so the
        # record alone does not show that anything has landed.
        began = c.get("pr", cand["id"], {}).get("verified_run") == c.need("proof", cand["id"])["run"]
        proof = report(c, cand["id"], key, landed=began and any(current[n] == cand["pins"][n] for n in cand["changed"]))
    require(not proof.get("pending_prd") or a.get("defer_release") is True, "incomplete_prd")
    if p.get("delivery_lane"):
        required = set(t["lane_grant"]["target"]["checks"])
        require(required <= {x["rule"] for x in proof["tests"] if x["state"] == "passed"}, "lane_checks")
    unresolved = [x["id"] for x in c.all("pr") if x["project"] == p["id"]
                  and x["state"] == "exception" and x["id"] != cand["id"]]
    require(not unresolved, "outstanding_exception", str(unresolved))
    for n, base in cand["bases"].items():
        require(current[n] in (base, cand["pins"][n]), "stale_base", n)
    order = list(dict.fromkeys([*p["policy"].get("landing_order", []), *cand["changed"]]))
    pr = dict(
        disclosure(t, p, cand, proof),
        **code_review.gate(c, p, cand),
        project=p["id"],
        evidence=proof["evidence"],
        verified_run=None if waiver else proof["run"],
        exception=waiver,
        state="landing",
    )
    if p.get("delivery_lane"):
        import lanes
        destinations = lanes.prepare(c, t, p, cand, proof)
        prior = c.get("pr", cand["id"])
        if prior:
            require(prior.get("ports") == destinations and prior.get("verified_run") == proof["run"],
                    "lane_changed")
        pr["ports"] = destinations
    c.put("pr", cand["id"], pr)
    c.commit()
    for n in order:
        if n in cand["changed"] and current[n] != cand["pins"][n]:
            guard(c, cand["ticket"], cand["attempt"])
            code_review.confirm(c, p, pr)
            git(
                mirrors(p)[n],
                "update-ref",
                "-m",
                "Integrate " + t["id"],
                "refs/heads/" + p["branch"],
                cand["pins"][n],
                cand["bases"][n],
            )
            c.event("land", cand["id"], dict(component=n, sha=cand["pins"][n]))
            c.commit()
    require(heads(p) == cand["pins"], "integration_race")
    code_review.confirm(c, p, pr)
    # Rebind the integrated Git refs and evidence to the exact checked
    # combination after interruption or a partially resumed landing.
    if not waiver:
        integrated = report(c, cand["id"], preflight(c, cand)[-1], landed=True)
        require(integrated["run"] == proof["run"] and integrated["manifest"]["pins"] == heads(p),
                "integration_race")
    if waiver:
        return c.put("pr", cand["id"], dict(pr, state="exception", promotion=False))
    if p.get("delivery_lane"):
        lanes.record(c, t, p, cand, proof, pr["ports"])
    if not proof.get("pending_prd"):
        c.put("verified", p["id"], dict(candidate=cand["id"], pins=cand["pins"], verification=proof["run"]))
    result = c.put("pr", cand["id"], dict(pr, state="landed"))
    if a.get("defer_release"):
        from work import finish

        finish(
            c,
            c.need("attempt", cand["attempt"]),
            "integrated",
            "awaiting combined release",
            candidate=cand["id"],
            evidence=proof["evidence"],
        )
    return result


def sign(c, manifest):
    key, pub = c.home / "keys" / "release.pem", c.home / "release.pub"
    if not key.exists():
        checks.cmd("openssl", "genpkey", "-algorithm", "ED25519", "-out", key)
        key.chmod(0o600)
    checks.cmd("openssl", "pkey", "-in", key, "-pubout", "-out", pub)
    fingerprint = c.blob(pub.read_bytes())
    c.put("release_trust", fingerprint, dict(enabled=True))
    with tempfile.TemporaryDirectory() as tmp:
        msg, sig = Path(tmp) / "msg", Path(tmp) / "sig"
        msg.write_text(canonical(manifest))
        checks.cmd("openssl", "pkeyutl", "-sign", "-rawin", "-inkey", key, "-in", msg, "-out", sig)
        return dict(signer=fingerprint, signature=c.blob(sig.read_bytes()))


def authenticate(c, r):
    m = r["manifest"]
    require(c.need("release_trust", r["signer"])["enabled"] and digest(m) == r["id"], "untrusted_release")
    for ref in [r["signer"], r["signature"], m["artifact"], *m["evidence"]]:
        c.read(ref)
    with tempfile.TemporaryDirectory() as tmp:
        msg = Path(tmp) / "msg"
        msg.write_text(canonical(m))
        root = c.home / "artifacts"
        checks.cmd(
            "openssl",
            "pkeyutl",
            "-verify",
            "-rawin",
            "-pubin",
            "-inkey",
            root / r["signer"],
            "-in",
            msg,
            "-sigfile",
            root / r["signature"],
        )
    return c.home / "artifacts" / m["artifact"]


def remote(c, r, target, send=False, recovery=None, promotion=None, before_write=None):
    import hmac
    import urllib.error
    import urllib.request

    import ops

    ref = target["credential"]
    origin = target["origin"].rstrip("/")
    require(origin == c.need("grant", ref).get("url"), "unapproved_target")
    token = ops.secret(c, ref, "deploy", r["project"])
    spec = r["manifest"].get("rollout")
    canary = spec and r["state"] in ("installing", "canary", "paused") and not (recovery or promotion)
    effect = (recovery or promotion or r)["id"]
    endpoint = "rollbacks" if recovery else "promotions" if promotion else "canaries" if canary else "releases"
    path = "/" + endpoint + "/" + effect

    def request(method, data=b""):
        mac = hmac.new(
            token.encode(), (method + "\n" + path + "\n" + digest(data)).encode(), "sha256"
        ).hexdigest()
        req = urllib.request.Request(
            origin + path,
            method=method,
            headers={"X-Signature": mac, "Idempotency-Key": effect, "Content-Type": "application/json"},
            data=data or None,
        )
        try:
            with urllib.request.build_opener(ops.NoRedirect, urllib.request.ProxyHandler({})).open(
                req, timeout=10
            ) as reply:
                body = reply.read(100000)
                if method == "PUT" and not body:
                    return None
                if spec or target.get("progressive") is True:
                    signature = hmac.new(token.encode(), ("RECEIPT\n" + path + "\n" + digest(body)).encode(),
                                         "sha256").hexdigest()
                    require(hmac.compare_digest(reply.headers.get("X-Signature", ""), signature),
                            "deployment_uncertain")
                data = json.loads(body)
                require(isinstance(data, dict), "deployment_uncertain")
                return data
        except urllib.error.HTTPError as e:
            e.close()
            if e.code == 404 and method == "GET":
                return None
            raise Error("deployment_uncertain", str(e.code))
        except (OSError, ValueError):
            raise Error("deployment_uncertain")

    receipt = request("GET")
    if promotion:
        if send and receipt is None:
            require(now() < promotion["payload"]["expires"], "stale_release")
            require(callable(before_write), "promotion_pending")
            before_write()
            request("PUT", canonical(promotion["payload"]).encode())
            receipt = request("GET")
        expected = dict(promotion["payload"], effect=effect, applied=True)
        require(receipt and receipt.keys() == expected.keys() and all(
            type(receipt[k]) is type(v) and receipt[k] == v for k, v in expected.items()), "deployment_uncertain")
        return receipt
    if recovery is not None:
        if send and receipt is None:
            require(callable(before_write), "rollback_uncertain")
            before_write()
            request("PUT", canonical(recovery["payload"]).encode())
            receipt = request("GET")
        require(
            receipt
            and {"active", "artifact"} <= receipt.keys()
            and receipt.get("expected") == r["id"]
            and receipt.get("active") == recovery["payload"]["restore"]
            and receipt.get("artifact") == recovery["payload"]["artifact"]
            and receipt.get("applied") is True,
            "rollback_uncertain",
        )
        return {k: receipt[k] for k in ("expected", "active", "artifact", "applied")}
    if send and receipt is None:
        envelope = dict(
            manifest=r["manifest"],
            signer=r["signer"],
            signature=base64.b64encode(c.read(r["signature"])).decode(),
            artifact=base64.b64encode(c.read(r["manifest"]["artifact"])).decode(),
        )
        if canary:
            require(now() < r["canary_until"], "stale_release")
            envelope["expires"] = r["canary_until"]
        request("PUT", canonical(envelope).encode())
        receipt = request("GET")
    require(
        receipt
        and receipt.get("release") == r["id"]
        and receipt.get("artifact") == r["manifest"]["artifact"]
        and type(receipt.get("healthy")) is bool,
        "deployment_uncertain",
    )
    result = {k: receipt[k] for k in ("release", "artifact", "healthy")}
    if canary:
        expected = dict(expires=r["canary_until"], previous=r["manifest"]["previous"],
                        exposure=spec["first_exposure_percent"])
        require(all(type(receipt.get(k)) is type(v) and receipt[k] == v for k, v in expected.items()),
                "deployment_uncertain")
        result.update(expected)
    elif spec:
        require(type(receipt.get("exposure")) is int and receipt["exposure"] == 100, "deployment_uncertain")
    if not canary and not result["healthy"]:
        # Act on an explicit negative only after authenticating this exact target and exposure.
        observed = target.get("progressive") is True and r["state"] in ("active", "retired")
        raise Error("target_unhealthy" if observed else "deployment_uncertain")
    return result


def production(c, r, install=False):
    p = c.need("project", r["project"])
    policy = p["policy"]
    artifact = authenticate(c, r)
    require(digest(policy) == r["manifest"]["policy"]
            or (r["state"] in ("active", "retired")
                and rollout.compatible(policy, r["manifest"].get("serving_policy"))), "policy_changed")
    if "remote_target" in policy:
        require(not r.get("canary") or r["manifest"].get("rollout"), "unsupported_remote_canary")
        return remote(c, r, policy["remote_target"], install)
    if not policy.get("product"):
        root = c.home / "targets" / safe(p["id"]) / r["id"]
        if install and not (root / "application.tar").exists():
            root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=root) as tmp:
                staged = Path(tmp) / "application.tar"
                shutil.copyfile(artifact, staged)
                require(digest(staged.read_bytes()) == r["manifest"]["artifact"], "target_mismatch")
                staged.replace(root / "application.tar")
        installed = root / "application.tar"
        require(
            installed.is_file() and not installed.is_symlink()
            and digest(installed.read_bytes()) == r["manifest"]["artifact"], "target_mismatch"
        )
        return dict(path=str(root), artifact=r["manifest"]["artifact"])
    name = r["container"]
    if install and not checks.container_exists(name):
        checks.launch(artifact, policy, ["python3", "server.py"], "app", True, name, r["id"])
    require(isinstance(r["manifest"]["script"], str), "serving_version")
    instance = checks.readback(name, r["id"], r["manifest"]["artifact"], script=r["manifest"]["script"])
    return dict(container=name, instance=instance, artifact=r["manifest"]["artifact"])


def readback(c, r):
    """Observe the active target without advancing the release or deployment revision."""
    import readiness_operations as readiness

    require(c.role == c.actor == "owner", "denied")
    require(r["state"] != "withdrawing", "pending_release")
    d = c.get("deployment", r["project"], {})
    if r["state"] != "active" or d.get("active") != r["id"] or d.get("pending"):
        return production(c, r)

    p = c.need("project", r["project"])
    scope = readiness.readback_scope(c, p, d, r)
    verified = False
    try:
        receipt = production(c, r)
        require(receipt == r.get("receipt"), "target_mismatch")
        verified = True
    finally:
        if not verified:
            # Keep the failure even when the RPC rolls back. It supersedes a recent success.
            c.put("release_readback", r["id"], dict(project=p["id"], scope=scope, verified=False))
            c.commit()
    # A historic artifact can still be intact after a project or authority change.
    # Such a check returns its receipt but cannot refresh current delivery evidence.
    basis = readiness.delivery(c, p, include_readback=False)
    if basis["reason"] in ("delivery_observed", "delivery_stale"):
        c.put("release_readback", r["id"], dict(project=p["id"], scope=scope, verified=True))
    return receipt


def activate(c, r):
    require(rollout.complete(c, r) and not r.get("restoring"), "post_deploy_pending")
    d = c.need("deployment", r["project"])
    require(d.get("pending") == r["id"] and d.get("active") == r["manifest"]["previous"], "stale_activation")
    if d.get("active"):
        prior = c.need("release", d["active"])
        if r["manifest"].get("rollout") and "remote_target" not in c.need("project", r["project"])["policy"]:
            rollout.check_predecessor(c, r)
        c.put("release", prior["id"], dict(prior, state="retired"))
    c.put("deployment", r["project"], dict(d, active=r["id"], pending=None))
    from work import transition

    reconciliation = r["manifest"]["reconciliation"]
    for key, binding in r["manifest"].get("conformance", {}).items():
        require(digest(c.need("prd", key)) == binding["digest"] and not binding["pending"], "stale_prd")
    delivery_review.close(c, r)
    for cid in reconciliation["companions"]:
        ticket = c.need("ticket", c.need("candidate", cid)["ticket"])
        if ticket["state"] == "integrated":
            transition(c, ticket, "completed", "combined release", release=r["id"])
    for tid in reconciliation["cancelled"]:
        ticket = c.need("ticket", tid)
        if ticket["state"] == "integrated":
            transition(c, ticket, "superseded", "reverted before delivery")
    return c.put("release", r["id"], dict(r, state="active", exposure=100, flag=None))


def review_remote(c, project, proof):
    for check in proof["plan"]["remote"]:
        verdict = transport.attest(c, project, check, proof["manifest"], readback=True)
        require(verdict["state"] == "passed"
                and any(old.get("effect") == verdict["effect"] and old["state"] == "passed"
                        for old in proof["tests"]), "remote_verdict_changed")


def promote(c, a):
    cid = a["candidate"]
    existing = next((r for r in c.all("release") if r["manifest"]["candidate"] == cid), None)
    require(not existing or not existing.get("restoring"), "pending_release")
    if existing and existing["state"] != "installing":
        if existing["state"] in ("active", "canary", "paused"):
            require(production(c, existing) == existing["receipt"], "target_mismatch")
        return existing
    cand = c.need("candidate", cid)
    t, p, _, _, _, key = preflight(c, cand)
    proof = report(c, cid, key, landed=True)
    require(not proof.get("pending_prd"), "incomplete_prd")
    verified = c.get("verified", p["id"], {})
    require(verified.get("candidate") == cid and heads(p) == cand["pins"]
            and verified["verification"] == proof["run"]
            and c.need("pr", cid).get("verified_run") == proof["run"], "stale_candidate")
    review = code_review.gate(c, p, cand)
    require(c.need("pr", cid).get("code_review") == review.get("code_review"), "review_changed")
    d = c.get("deployment", p["id"], dict(sequence=0))
    review_remote(c, p, proof)
    if archive := proof["manifest"]["reconciliation"].get("archive"):
        import delivery_baseline

        delivery_baseline.confirm_heads(c, archive)
    if not existing:
        require(not d.get("pending"), "pending_canary")
        if d.get("active"):
            require(not c.need("release", d["active"]).get("restoring"), "pending_release")
        manifest = dict(
            proof["manifest"], evidence=proof["evidence"], verifier=proof["verifier"], run=proof["run"], **review
        )
        if "rollout" in manifest:
            # Only a controller aware of this contract can find the acceptance binding.
            # Earlier readers stop at acceptance_reverification_required on a healthy sample.
            manifest["rollout"] = dict(manifest["rollout"], acceptance=manifest.pop("acceptance"))
        rid = digest(manifest)
        r = c.put(
            "release",
            rid,
            dict(
                project=p["id"],
                manifest=manifest,
                created=now(),
                canary=bool(t.get("canary") or manifest.get("rollout")),
                state="installing",
                stages=["development"],
                container="mw-" + uid() if p["policy"].get("product") else None,
                **sign(c, manifest),
            ),
        )
        c.put("deployment", p["id"], dict(d, pending=rid))
        if "assurance" in manifest:
            # Record debt with the release, so whichever reader activates it leaves a trace.
            assurance.record(c, r)
        c.commit()
    else:
        r, rid = existing, existing["id"]
        require(d.get("pending") == rid and r["manifest"]["run"] == proof["run"], "stale_candidate")
    artifact = authenticate(c, r)
    if "staging" not in r["stages"]:
        if r.get("container"):
            history = recipe(c, cand, p, t)[2]
            c.unlock()
            try:
                stage = checks.integrated(artifact, p["policy"], t, history, r["manifest"]["script"])
            finally:
                c.lock()
        else:
            stage = {"artifact": digest(artifact.read_bytes())}
        r = c.put("release", rid, dict(r, stages=["development", "staging"], staging=stage), r["rev"])
        c.commit()
    require(
        preflight(c, cand)[-1] == key
        and heads(p) == cand["pins"]
        and c.need("deployment", p["id"]).get("pending") == rid
        and c.need("release", rid)["rev"] == r["rev"],
        "stale_candidate",
    )
    delivery_readiness.confirm_staging(proof, r["staging"])
    if r.get("container"):
        review_remote(c, p, proof)
    if exposure := r["manifest"].get("rollout"):
        try:
            rollout.before_install(c, r)
        except Error as exc:
            if (not existing and exc.code == "deployment_uncertain" and "remote_target" in p["policy"]
                    and "canary_until" not in r and c.need("release", rid)["rev"] == r["rev"]):
                # Only this initial writer knows the receiver was never asked to install.
                # A failed withdrawal may have changed both releases during before_install.
                import delivery_recovery as recovery

                marker = recovery.unsent(c, p, r, cand, suspending=True)
                # work.finish commits the refusal together with the suspended attempt.
                c.put("release", rid, dict(r, install_refusal=marker), r["rev"])
                raise Error("predecessor_unconfirmed") from exc
            raise
        if "canary_until" not in r:
            r.pop("install_refusal", None)
            r = c.put("release", rid, dict(r, canary_until=now()+exposure["ttl_seconds"]), r["rev"])
            c.commit()
            require(preflight(c, cand)[-1] == key and c.need("release", rid)["rev"] == r["rev"],
                    "stale_candidate")
        rollout.check_observer(c, p)
    receipt = production(c, r, True)
    return installed(c, p, t, d, r, receipt)


def installed(c, p, t, d, r, receipt):
    rid = r["id"]
    r = dict(r, receipt=receipt, stages=[*r["stages"], "production-equivalent"])
    c.put("deployment", p["id"], dict(d, pending=rid, sequence=d["sequence"] + 1))
    if r["canary"]:
        ttl = p["policy"].get("canary_seconds", 86400)
        limit = r["manifest"].get("rollout", {}).get("first_exposure_percent", 5)
        r = dict(
            r, state="canary", exposure=limit, exposed_at=now(),
            flag=dict(owner=t["id"], expires=r.get("canary_until", now() + ttl), goal=t["acceptance"]),
        )
        if "rollout" in r["manifest"] and receipt.get("healthy") is False:
            rollback(c, c.put("release", rid, r), "unhealthy target")
            raise Error("target_unhealthy")
        if t.get("experiment") and c.get("experiment", t["experiment"]):
            import economy_learn
            return economy_learn.bind_canary(c, r, t)
        return c.put("release", rid, r)
    return activate(c, r)


def reconcile_delivery(c, a):
    """Only complete a previously authorized install proven by independent GET.

    Neither replay PUT nor resurrect the worker whose launch lost the reply.
    """
    import work
    r = c.need("release", a["release"])
    require(c.role == c.actor == "owner" and (not r["canary"] or r["manifest"].get("rollout")), "denied")
    require(r["state"] != "withdrawing", "pending_release")
    require(not r.get("install_refusal"), "installation_uncertain")
    if r["state"] == "active":
        require(production(c, r) == r["receipt"], "target_mismatch")
        return r
    m = r["manifest"]
    d = c.need("deployment", r["project"])
    t = c.need("ticket", m["ticket"])
    cand = c.need("candidate", m["candidate"])
    p = c.need("project", r["project"])
    if r.get("activating") and r["state"] in ("canary", "paused"):
        active = rollout.activate_remote(c, r, reconcile=True)
        if active["state"] == "active":
            work.transition(c, t, "completed", "promotion reconciled", release=r["id"])
        return active
    if r["state"] in ("canary", "paused") and not r.get("restoring"):
        rollout.current(c, r)
        return r
    require(r["state"] == "installing" and "staging" in r["stages"]
            and d.get("pending") == r["id"] and d["sequence"] == m["deployment"]
            and t["state"] == "suspended" and t.get("cause") == "deployment_uncertain"
            and t.get("last_attempt") == cand["attempt"]
            and not work.blockers(c, t, False) and heads(p) == cand["pins"]
            and c.need("verified", p["id"])["verification"] == m["run"], "stale_candidate")
    slot = c.need("attempt", cand["attempt"])
    require(slot["project_revision"] == p["rev"] and slot["version"] == t.get("version", 0),
            "stale_policy")
    import knowledge
    require(knowledge.pins(c, t) == m["intent"], "stale_intent")
    spec, manifest, history = recipe(c, cand, p, t)
    key = digest([assurance.keyed(spec), manifest, history, t.get("design"), t.get("scenario"),
                  t.get("dependencies")])
    proof = report(c, cand["id"], key, landed=True)
    require(proof["run"] == m["run"], "proof_required")
    review_remote(c, p, proof)
    require(code_review.gate(c, p, cand).get("code_review") == m.get("code_review"), "review_changed")
    if "rollout" in m:
        rollout.before_install(c, r)
        require("canary_until" in r, "installation_uncertain")
    receipt = production(c, r)
    result = installed(c, p, t, d, r, receipt)
    work.transition(c, t, "observing" if r["canary"] else "completed", "delivery reconciled", release=r["id"])
    if r["canary"] and result["flag"]["expires"] <= now():
        return rollback(c, result, "expired canary")
    return result


def cancel_stale_install(c, r, reason):
    """Release a local reservation. No remote calls, target edits or change of landing authority."""
    import knowledge

    require(c.actor == c.role == "owner", "denied")
    if r["state"] == "withdrawn" and r.get("cancelled_before_install") is True:
        return r
    m = r["manifest"]
    p = c.need("project", r["project"])
    d = c.need("deployment", p["id"])
    require(r["state"] == "installing" and "receipt" not in r and not r.get("container")
            and r["stages"] in (["development"], ["development", "staging"])
            and d.get("pending") == r["id"] and d.get("active") == m["previous"]
            and d["sequence"] == m["deployment"] and digest(p["policy"]) == m["policy"]
            and "remote_target" not in p["policy"] and not p["policy"].get("product"),
            "installation_uncertain")
    t = c.need("ticket", m["ticket"])
    cand = c.need("candidate", m["candidate"])
    slot = c.need("attempt", cand["attempt"])
    require(cand["ticket"] == t["id"] and t["project"] == p["id"]
            and t.get("candidate") == cand["id"] and slot["ticket"] == t["id"]
            and not t.get("attempt") and t.get("last_attempt") == slot["id"]
            and t["state"] == slot["state"] == "suspended"
            and t.get("cause") == slot.get("reason") == "stale_intent"
            and slot["intent"] == m["intent"] and knowledge.pins(c, t) != m["intent"],
            "installation_uncertain")
    authenticate(c, r)
    # Even a partial directory is evidence of possible installation. Only absence is conclusive.
    try:
        (c.home / "targets" / safe(p["id"]) / r["id"]).lstat()
    except FileNotFoundError:
        pass
    except OSError:
        raise Error("installation_uncertain") from None
    else:
        raise Error("installation_uncertain")
    if m["previous"]:
        prior = c.need("release", m["previous"])
        require(prior["state"] == "active" and prior["project"] == p["id"]
                and production(c, prior) == prior["receipt"], "target_mismatch")
    c.put("deployment", p["id"], dict(d, pending=None), d["rev"])
    return c.put("release", r["id"], dict(r, state="withdrawn", exposure=0,
                 cancelled_before_install=True, reason=reason), r["rev"])


def rollback(c, r, reason, *, regression=False):
    import delivery_recovery as recovery

    if r["state"] == "installing" or r.get("cancelled_before_install"):
        return cancel_stale_install(c, r, reason)
    d = c.need("deployment", r["project"])
    if r["state"] == "withdrawing":
        return recovery.resume(c, d, r)
    if regression and r["id"] == d.get("active") and d.get("pending"):
        pending = c.need("release", d["pending"])
        if pending["manifest"].get("rollout"):
            return recovery.both(c, d, r, pending, reason)
    require(
        r["state"] in ("active", "paused", "canary") and r["id"] == (d.get("pending") or d.get("active")),
        "stale_release",
    )
    previous = r["manifest"]["previous"]
    if r["manifest"].get("rollout"):
        r = rollout.begin_restore(c, r, reason)
        reason = r["restoring"]["reason"]
        require(c.need("deployment", r["project"])["rev"] == d["rev"], "stale_release")
    try:
        recovery.restore(c, d, r, previous)
    except Error as exc:
        if (exc.code != "target_unhealthy" or not r["manifest"].get("rollout")
                or d.get("pending") != r["id"] or d.get("active") != previous):
            raise
        recovery.both(c, d, c.need("release", previous), r, "unhealthy predecessor on readback")
        return c.need("release", r["id"])
    result = withdrawn(c, r, previous, reason)
    c.commit()
    checks.remove(r.get("container"))
    return result


def withdrawn(c, r, previous, reason):
    r = rollout.restored(r)
    if not previous and r.get("restoration"):
        r["restoration"].update(met=False, available=False)
    c.put(
        "incident",
        r["id"],
        dict(project=r["project"], ticket=r["manifest"]["ticket"], cause=reason, restored=previous,
             **({"restoration": r["restoration"]} if "restoration" in r else {}),
             announcements=[item["id"] for item in c.all("announcement") if item["release"] == r["id"]]),
    )
    result = c.put("release", r["id"], dict(r, state="withdrawn", exposure=0, flag=None, reason=reason))
    from work import transition

    affected = {
        r["manifest"]["ticket"],
        *(tid for change in r["manifest"]["changes"] for tid in change["tickets"]),
    }
    for tid in affected:
        ticket = c.need("ticket", tid)
        if ticket.get("release") == r["id"] and ticket["state"] in ("completed", "observing", "sync_pending"):
            transition(c, ticket, "suspended", "withdrawn: " + reason)
    return result


def expire_flags(c, *, progressive_only=False):
    """Expiration and an interrupted restoration do not depend on worker admission."""
    for rid in rollout.watching(c):
        with faults.apart(c, "release", rid):
            release = c.need("release", rid)
            if progressive_only and "rollout" not in release["manifest"]:
                continue
            if not release.get("restoring") and (release["state"] not in ("paused", "canary")
                    or release["flag"]["expires"] > now()):
                continue
            try:
                rollback(c, release, "expired canary")
            except Error as exc:
                c.db.rollback()
                c.lock()
                c.event("recovery.error", release["id"], dict(reason=exc.code))


def observe(c, a):
    import math

    require(c.role == "owner", "denied")
    require(isinstance(a.get("event"), str) and 0 < len(a["event"].strip()) <= 160, "invalid_event")
    r = c.need("release", a["release"])
    key = digest([r["id"], a["event"]])
    prior = c.get("observation", key)
    if prior:
        require(canonical(prior.get("request_data", prior["sample"])) == canonical(a), "event_conflict")
        return r
    require(r["state"] in ("paused", "canary", "active"), "stale_release")
    t = c.need("ticket", r["manifest"]["ticket"])
    p = c.need("project", r["project"])
    minimum = 100
    original = a
    if p["managed"] and p["policy"].get("synthetic_waitlist") and t.get("scenario") == "waitlist":
        # Only the local synthetic product can use the two-outcome acceptance
        # cohort. Never credit operator-supplied counts for this experiment.
        require(set(a) == {"release", "event", "from_gateway"} and a["from_gateway"] is True,
                "gateway_observation_required")
        cohort = [item for item in c.all("pilot_outcome") if item["release"] == r["id"]]
        require({v["decision"] for v in cohort} == {"accept", "decline"}, "missing_outcomes")
        minimum = 2
        a = dict(a, samples=len(cohort), errors=sum(not v["correct"] for v in cohort),
                 duplicates=sum(v["duplicates"] for v in cohort),
                 healthy=all(v["correct"] for v in cohort), p95=max(v["latency_ms"] for v in cohort))
    else:
        fields = {"release", "event", "samples", "errors", "p95", "duplicates", "healthy"}
        if r["manifest"].get("reproductions"):
            fields.add("checkout")
        if "telemetry" in p["policy"]:
            fields.update(("source", "at", "sequence", "cohort", "signature"))
            transport.authenticate_sample(c, p, r, a)
        require(set(a) <= fields, "invalid_telemetry", "unregistered fields")
    for field in ("samples", "errors", "duplicates"):
        if field in a:
            require(type(a[field]) is int and 0 <= a[field] <= 2**53 - 1, "invalid_telemetry", field)
    if "samples" in a:
        require(a.get("errors", 0) <= a["samples"] and a.get("duplicates", 0) <= a["samples"],
                "invalid_telemetry", "counts exceed samples")
    if "healthy" in a:
        require(type(a["healthy"]) is bool, "invalid_telemetry", "healthy")
    if "p95" in a:
        value = a["p95"]
        require(type(value) in (int, float) and 0 <= value <= 2**53 - 1 and math.isfinite(value),
                "invalid_telemetry", "p95")
    c.put("observation", key, dict(project=r["project"], release=r["id"], sample=a, request_data=original, observer=c.actor))
    import economy_replay
    outcome = economy_replay.observe(c, r, a)
    complete = all(k in a for k in ("samples", "errors", "p95", "duplicates", "healthy"))
    if r.get("flag") and now() >= r["flag"]["expires"]:
        return rollback(c, r, "expired canary")
    if outcome == "regression":
        return rollback(c, r, "checkout regression", regression=True)
    if (
        a.get("healthy") is False
        or a.get("duplicates", 0) > 0
        or (complete and a["samples"] > 0 and (a["errors"] / a["samples"] > 0.02 or a["p95"] > 1000))
        or (("rollout" in r["manifest"] or rollout.CONTROL in p["policy"].get("required", []))
            and (a.get("p95", 0) > 1000 or
            a.get("samples", 0) > 0 and a.get("errors", 0) * 100 > 2 * a["samples"]))
    ):
        return rollback(c, r, "health regression", regression=True)
    if r["state"] == "active":
        return r
    if "remote_target" in p["policy"] and "rollout" in r["manifest"] and (
            outcome is False or not complete or a["samples"] < minimum):
        # The local gateway can pause exposure. A remote target must explicitly restore it.
        return rollback(c, r, "insufficient remote telemetry")
    if outcome is False:
        return c.put("release", r["id"], dict(r, state="paused", reason="insufficient exposure"))
    if not complete or a["samples"] < minimum:
        return c.put("release", r["id"], dict(r, state="paused", reason="insufficient telemetry"))
    import knowledge
    import work

    t = c.need("ticket", r["manifest"]["ticket"])
    scope = r["manifest"].get("rollout", r["manifest"])
    require("acceptance" in scope, "acceptance_reverification_required")
    if "rollout" in r["manifest"]:
        try:
            rollout.current(c, r)
        except Error as exc:
            if exc.code == "target_unhealthy":
                return rollback(c, r, "unhealthy target")
            raise
        if not rollout.complete(c, r):
            return dict(r, reason="post-deploy checks pending")
        if "telemetry" in p["policy"]:
            rollout.after_checks(c, r, a)
    require(
        r["manifest"]["intent"] == knowledge.pins(c, t) and not work.blockers(c, t, False)
        and scope["acceptance"] == ticket_refinement.fingerprint(t), "stale_intent"
    )
    require(r["manifest"]["pins"] == heads(c.need("project", r["project"])), "stale_candidate")
    cand = c.need("candidate", r["manifest"]["candidate"])
    _, reconciliation = reconcile(c, c.need("project", r["project"]), cand, r["manifest"]["previous"])
    require(reconciliation == r["manifest"]["reconciliation"], "stale_companion")
    review_remote(c, p, c.need("proof", cand["id"]))
    if "rollout" not in r["manifest"]:
        require(code_review.gate(c, p, cand).get("code_review") == r["manifest"].get("code_review"),
                "review_changed")
        require(production(c, r) == r["receipt"], "target_mismatch")
    if t.get("experiment") and c.get("experiment", t["experiment"]):
        import economy_learn
        return economy_learn.healthy(c, r, t, a)
    if "rollout" in r["manifest"] and "remote_target" in p["policy"]:
        result = rollout.activate_remote(c, r, observation=key)
        if result["state"] != "active":
            return result
    else:
        result = activate(c, dict(r, reason="healthy cohort"))
    if t.get("state") == "observing" and t.get("release") == r["id"]:
        work.transition(c, t, "completed", "healthy cohort")
    return result


def evolve(c, a):
    """Explicit local SQLite target only. Column copy is reversible until retirement."""
    import sqlite3

    p = c.need("project", a["project"])
    path = c.home / "targets" / safe(p["id"]) / "data.sqlite"
    require(
        path.is_file() and not path.is_symlink() and p["policy"].get("sqlite_migrations"), "schema_authority"
    )
    table, key, old, new = (safe(a[k]) for k in ("table", "key", "old", "new"))
    require(
        all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", v) for v in [table, key, old, new]), "invalid_identifier"
    )
    ident = digest([p["id"], table, key, old, new])
    action = a["action"]
    with sqlite3.connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS _mw_schema(id TEXT PRIMARY KEY,phase TEXT,switched INTEGER)")
        phase, at = db.execute("SELECT phase,switched FROM _mw_schema WHERE id=?", (ident,)).fetchone() or (
            "initial",
            0,
        )
        if action == "expand" and phase == "initial":
            columns = {v[1]: v for v in db.execute(f"PRAGMA table_info({table})")}
            require(
                key != old and old in columns and new not in columns
                and [name for name, col in columns.items() if col[5]] == [key],
                "incompatible_schema",
            )
            # Match the original SQLite affinity. Never splice a user-supplied type into DDL.
            kind = columns[old][2].upper()
            affinity = next((aff for token, aff in (
                ("INT", "INTEGER"), ("CHAR", "TEXT"), ("CLOB", "TEXT"), ("TEXT", "TEXT"),
                ("BLOB", "BLOB"), ("REAL", "REAL"), ("FLOA", "REAL"), ("DOUB", "REAL")
            ) if token in kind), "NUMERIC" if kind else "BLOB")
            db.execute(f"ALTER TABLE {table} ADD COLUMN {new} {affinity}")
            # Either client can supply the value. Two different non-null values on
            # insert, or conflicting edits on both sides, must abort the write.
            db.execute(f"""
                CREATE TRIGGER mw{ident}i AFTER INSERT ON {table}
                WHEN NEW.{old} IS NOT NEW.{new} BEGIN
                SELECT RAISE(ABORT,'conflicting migration values')
                    WHERE NEW.{old} IS NOT NULL AND NEW.{new} IS NOT NULL;
                UPDATE {table} SET {old}=coalesce(NEW.{old},NEW.{new}),
                                   {new}=coalesce(NEW.{old},NEW.{new})
                    WHERE {key}=NEW.{key};
                END""")
            db.execute(f"""
                CREATE TRIGGER mw{ident}u AFTER UPDATE OF {old},{new} ON {table}
                WHEN NEW.{old} IS NOT NEW.{new} BEGIN
                SELECT RAISE(ABORT,'conflicting migration edits')
                    WHERE NEW.{old} IS NOT OLD.{old} AND NEW.{new} IS NOT OLD.{new};
                UPDATE {table} SET
                    {old}=CASE WHEN NEW.{new} IS NOT OLD.{new} THEN NEW.{new} ELSE NEW.{old} END,
                    {new}=CASE WHEN NEW.{new} IS NOT OLD.{new} THEN NEW.{new} ELSE NEW.{old} END
                    WHERE {key}=NEW.{key};
                END""")
            phase = "copy"
        elif action == "backfill" and phase == "copy":
            db.execute(
                f"UPDATE {table} SET {new}={old} WHERE {key} IN (SELECT {key} FROM {table} WHERE {old} IS NOT {new} LIMIT ?)",
                (max(1, min(a.get("batch", 100), 1000)),),
            )
        elif action == "switch" and phase == "copy":
            require(
                not db.execute(f"SELECT 1 FROM {table} WHERE {old} IS NOT {new}").fetchone(), "unreconciled"
            )
            phase, at = "switched", now()
        elif action == "rollback" and phase == "switched":
            require(
                not db.execute(f"SELECT 1 FROM {table} WHERE {old} IS NOT {new}").fetchone(), "unreconciled"
            )
            phase, at = "copy", 0
        elif action == "retire" and phase == "switched":
            require(
                now() - at >= p["policy"].get("recovery_window", 86400) and a.get("irreversible") is True,
                "recovery_window",
            )
            require(
                not db.execute(f"SELECT 1 FROM {table} WHERE {old} IS NOT {new}").fetchone(), "unreconciled"
            )
            for suffix in ("i", "u"):
                db.execute(f"DROP TRIGGER mw{ident}{suffix}")
            db.execute(f"ALTER TABLE {table} DROP COLUMN {old}")
            phase = "retired"
        else:
            raise Error("invalid_transition")
        db.execute("INSERT OR REPLACE INTO _mw_schema VALUES (?,?,?)", (ident, phase, at))
        remain = (
            0
            if phase == "retired"
            else db.execute(f"SELECT COUNT(*) FROM {table} WHERE {old} IS NOT {new}").fetchone()[0]
        )
    return c.put(
        "schema",
        ident,
        dict(
            project=p["id"],
            phase=phase,
            remaining=remain,
            read=new if phase in ("switched", "retired") else old,
        ),
    )


def handle(c, op, a):
    if op == "release.history":
        import delivery_baseline

        require(c.role == "owner" and set(a) - {"accept"} == {"project", "baseline"}, "denied")
        review = delivery_baseline.archive(c, c.need("project", a["project"]), a["baseline"],
                                           delivery_baseline.names(a.get("accept", [])))
        delivery_baseline.confirm_heads(c, review)
        return review
    if op == "release.request":
        return request_release(c, a)
    if op == "git.prepare":
        return prepare(c, a)
    if op == "git.commit":
        return commit(c, a)
    if op == "git.land":
        return land(c, a)
    if op == "git.pr":
        return c.need("pr", a["candidate"])
    if op == "git.prune":
        return prune(c, a["attempt"])
    if op == "check.baseline":
        import delivery_baseline
        return delivery_baseline.measure(c, a)
    if op == "check.plan":
        t = c.need("ticket", a["ticket"])
        return inspection_plan(c, t, a.get("candidate"))
    if op == "check.edit":
        started = time.monotonic()
        w = c.need("workspace", a["attempt"])
        validate(w)
        stage = a.get("stage", "edit")
        require(stage in ("edit", "staged", "push"), "invalid_stage")
        p = c.need("project", w["project"])
        if stage == "edit":
            files = {}
            for n, path in w["paths"].items():
                for item in Path(path).rglob("*"):
                    if item.is_file() and not item.is_symlink() and item.name != ".git":
                        rel = delivery_inputs.path_text(os.fsencode(item.relative_to(path)))
                        files[n + "/" + rel] = (0o644, item.read_bytes())
        else:
            pins = {n: git(path, "write-tree") if stage == "staged" else git(path, "rev-parse", "HEAD")
                    for n, path in w["paths"].items()}
            files = source(dict(p, mirrors=w["paths"]), pins)
        result = checks.scan(files, p["policy"])
        old = inherited(p, files, result, w["bases"], p["policy"])
        result.update(inherited=old[:40], inherited_count=len(old))
        if quality.plan(p)["packs"]:
            result["quality"] = quality.scan(c, p, files, {}, w["bases"], edit=True)
        return dict(result, stage=stage, elapsed=time.monotonic() - started, authority="feedback",
                    remote_submissions=0)
    if op == "check.exception":
        proof = c.need("proof", a["candidate"])
        require(
            c.role == "owner"
            and not proof["passed"]
            and a["reason"]
            and now() < a["expires"] <= now() + 86400,
            "invalid_exception",
        )
        return c.put(
            "exception",
            proof["id"],
            dict(
                ticket=proof["ticket"],
                run=proof["run"],
                reason=a["reason"],
                owner=c.actor,
                expires=a["expires"],
                promotion=False,
            ),
        )
    if op == "check.run":
        return verify(c, a)
    if op == "check.show":
        return [r for r in c.all("verification") if r["candidate"] == a["candidate"]]
    if op == "check.post_deploy":
        return rollout.run(c, a)
    if op == "release.run":
        return promote(c, a)
    if op == "release.reconcile":
        return reconcile_delivery(c, a)
    if op == "release.observe":
        return observe(c, a)
    if op == "release.rollback":
        return rollback(c, c.need("release", a["release"]), a.get("reason", "operator rollback"))
    if op == "release.cancel_unsent":
        import delivery_recovery

        return delivery_recovery.cancel_unsent(c, a)
    if op == "release.list":
        return [r for r in c.all("release") if r["project"] == a["project"]]
    if op == "release.readback":
        return readback(c, c.need("release", a["release"]))
    if op == "release.preview":
        r = c.need("release", a["release"])
        require(r["state"] in ("active", "canary", "paused") and r["container"], "not_serving")
        production(c, r)
        return checks.response(r["container"], a.get("path", "/"))
    if op == "release.gateway":
        import secrets
        import sys

        import ops

        p = c.need("project", a["project"])
        require(
            c.role == "owner"
            and p["managed"]
            and p["policy"].get("product")
            and not p["policy"].get("remote_target"),
            "local_product_only",
        )
        sid = uid()
        expires = now() + min(900, max(5, int(a.get("ttl", 120))))
        subject = safe(a["subject"])
        booking = a.get("synthetic_booking") is True
        require(not booking or (p["policy"].get("synthetic_waitlist") is True
                                and subject in p["policy"].get("pilot_subjects", [])), "denied")
        endpoint = checks.private_docker()
        token = secrets.token_urlsafe(32)
        ops.write(Path(a["output"]), token, exclusive=True)
        process = subprocess.Popen(
            [sys.executable, "-IB", checks.ROOT / "delivery_gateway.py", sid, str(expires)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=dict(PATH=os.environ["PATH"], MW_HOME=str(c.home), HOME=os.environ["HOME"], DOCKER_HOST=endpoint),
            text=True,
            start_new_session=True,
        )
        process.stdin.write(token + chr(10))
        process.stdin.close()
        port = int(process.stdout.readline().strip())
        process.stdout.close()
        return c.put(
            "gateway",
            sid,
            dict(
                project=p["id"],
                token_hash=digest(token),
                subject=subject,
                synthetic_booking=booking,
                url="http://127.0.0.1:" + str(port),
                enabled=True,
                expires=expires,
            ),
        )
    if op == "release.revoke":
        row = c.need("gateway", a["gateway"])
        return c.put("gateway", row["id"], dict(row, enabled=False))
    if op == "release.entitle":
        r = c.need("release", a["release"])
        subject, audience = safe(a["subject"]), safe(a["audience"])
        require(c.role == "owner" and r["state"] == "active"
                and c.need("deployment", r["project"]).get("active") == r["id"], "not_serving")
        require(audience == "public" or any(v["audience"] == audience for v in r["manifest"]["changes"]),
                "audience")
        key = digest([r["id"], subject])
        old = c.get("entitlement", key)
        if old and old["audience"] == audience and old["rev"] in (a["expected"], a["expected"]+1):
            return old
        return c.put("entitlement", key, dict(project=r["project"], release=r["id"],
                     audience=audience, subject=subject, actor=c.actor), a["expected"])
    if op == "release.stop":
        stopped = []
        for row in c.all("gateway"):
            if row["project"] == a["project"] and row["enabled"]:
                c.put("gateway", row["id"], dict(row, enabled=False))
        for r in c.all("release"):
            if r["project"] == a["project"] and r.get("container"):
                checks.remove(r["container"])
                stopped.append(r["container"])
        return {"stopped": stopped}
    if op == "release.correct":
        r = c.need("release", a["release"])
        require(c.role == "owner" and r["state"] in ("active", "retired"), "not_serving")
        changes = r["manifest"]["changes"]
        match = [
            v
            for v in changes
            if v["id"] == a.get("change", v["id"]) and v["audience"] == a.get("audience", v["audience"])
        ]
        require(len(match) == 1, "ambiguous_change")
        change = match[0]
        key = digest(change)
        record = c.get("correction", r["id"], {})
        edits = record.get("entries", {})
        edit = validate_note(a["note"])
        prior = change["note"]
        mandatory = {"action", "restriction", "deadline", "migration", "es"}
        require((prior.keys() | edits.get(key, {}).keys()) & mandatory <= edit.keys(), "incomplete_correction")
        policy = c.need("project", r["project"])["policy"]
        contract = note_contract(policy, change["id"])
        require(contract and contract.get("audience", "public") == change["audience"]
                and a["note"].get("audience", change["audience"]) == change["audience"]
                and validate_note(contract.get("note")) == prior
                and edit in [prior, *(validate_note(v) for v in contract.get("corrections", []))],
                "unapproved_claim", change["id"])
        # An editorial amendment cannot borrow evidence from a newer version.
        authenticate(c, r)
        proof = c.need("verification", r["manifest"]["run"])
        required = set(contract["checks"]) | set(change["checks"])
        require(proof["passed"] and proof["manifest"]["artifact"] == r["manifest"]["artifact"]
                and change in proof["manifest"]["changes"] and required <= set(proof["review"]["accepted"]),
                "unverified_note", change["id"])
        edits[key] = edit
        approvals = record.get("approvals", {})
        approvals[key] = dict(contract=digest(contract), checks=sorted(required))
        return c.put("correction", r["id"], dict(entries=edits, project=r["project"],
                     approvals=approvals, run=proof["run"]), a["expected"])
    if op == "notes.publish":
        return transport.publish(c, a, handle(c, "notes.draft", a))
    if op == "notes.compensate":
        return transport.compensate(c, a)
    if op in ("notes.feed", "notes.draft"):
        audience = a.get("audience", "public")
        require(audience == "public" or c.role == "owner", "audience")
        entries = feed(c, a["project"], audience, a.get("release") if op == "notes.feed" else None)
        if op == "notes.feed":
            return dict(schema=1, history=entries)
        fmt = a.get("format", "digest")
        require(fmt in ("digest", "blog", "notification", "email"), "format")
        # News and notifications concern only the current serving release.
        # Never replay prior announcements just because the version advanced.
        selected = entries if fmt == "digest" else entries[:1]
        language = a.get("language", "en")
        require(language in ("en", "es"), "language")
        lines = []
        for entry in selected:
            heading = ("Versión " if language == "es" else "Version ") + entry["version"] + " · " + entry["date"]
            for note in entry["notes"]:
                if language == "es":
                    require("es" in note, "missing_translation")
                    note = note["es"]
                body = "\n".join(note[k] for k in ("body","action","restriction","migration","deadline") if k in note)
                if fmt == "notification":
                    lines.append("v" + entry["version"] + " · " + note["title"])
                elif fmt == "blog":
                    lines.append(note["title"] + "\n" + heading + "\n\n" + body)
                elif fmt == "email":
                    lines.append(note["title"] + "\n" + body)
                else:
                    lines.append(heading + "\n" + note["title"] + "\n" + body)
        if fmt == "email" and lines:
            lines.insert(0, ("Novedades de " if language=="es" else "What’s new in ") + entries[0]["version"])
        body = "\n\n".join(lines)
        return dict(format=fmt, language=language, body=body,
                    id=digest([fmt, language, audience, selected, body]), sent=False)
    if op in delivery_environment.OPS:
        return delivery_environment.handle(c, op, a)
    if op == "schema.evolve":
        return evolve(c, a)
    raise Error("unknown_operation")
