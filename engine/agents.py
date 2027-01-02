"""Bounded child clients. Project code and untrusted agents never get a mount of controller state."""

import base64
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import agent_limit
import cut_off
import delivery_checks as checks
import delivery_inputs
import economy
import guidance_delivery
import known
import worker_io
import reach
import response_edits
import scopes
import ticket_notice
import ticket_start
from core import Error, canonical, digest, now, require, safe, uid
from operations import AGENTS as OPS


def workspace_tree(workspace, *, c=None):
    return tree(workspace["paths"], c is not None, c, workspace.get("source_limit", 96 << 20))


def tree(paths, blobs=False, c=None, limit=96 << 20):
    out = {}
    total = 0
    for name, folder in paths.items():
        root = Path(folder)
        for path in root.rglob("*"):
            rel = delivery_inputs.path_text(os.fsencode(path.relative_to(root)))
            if rel == ".git":
                continue
            require(not path.is_symlink() and not checks.PRIVATE.search(rel), "private_file", rel)
            if path.is_dir():
                continue
            require(path.is_file() and path.stat().st_nlink == 1, "unsafe_file", rel)
            total += path.stat().st_size
            require(total <= limit and len(out) < 20000, "workspace_limit")
            data = path.read_bytes()
            require(not checks.SECRET.search(data), "private_file", rel)
            out[name + "/" + rel] = [
                c.blob(data) if blobs else digest(data),
                bool(path.stat().st_mode & 0o111),
            ]
    return out


def snapshot(c, t, x):
    from delivery import validate

    w = c.need("workspace", x["id"])
    require(all(Path(path).resolve() == c.home / "workspaces" / w["id"] / repo
                for repo, path in w["paths"].items()), "workspace_changed")
    validate(w)
    files = workspace_tree(w, c=c)
    require(files == workspace_tree(w), "changing_workspace")
    validate(w)
    return c.put(
        "checkpoint",
        uid(),
        dict(
            attempt=x["id"],
            ticket=t["id"],
            files=files,
            digest=digest(files),
            bases=w["bases"],
            intent=x["intent"],
            recipe=c.need("project", t["project"])["policy"],
            context=x["context"],
            budget=x["route"]["limits"],
            candidate=w.get("candidate"),
            evidence=t.get("evidence", []),
            next="revalidate before publishing",
        ),
    )["id"]


def sync_files(dst, files, reader, prior, limit=96 << 20):
    for name in prior.keys() - files.keys():
        repo, rel = name.split("/", 1)
        (Path(dst[repo]) / rel).unlink()
    for name, (h, executable) in files.items():
        if prior.get(name) == [h, executable]:
            continue
        repo, rel = name.split("/", 1)
        target = Path(dst[repo]) / rel
        require(
            not Path(rel).is_absolute() and ".." not in Path(rel).parts and not checks.PRIVATE.search(rel),
            "unsafe_file",
        )
        data = reader(name, h)
        require(digest(data) == h, "changed")
        target.parent.mkdir(parents=True, exist_ok=True)
        require(not target.is_symlink(), "changing_workspace", rel)
        if target.is_dir():
            # A tracked directory can become a file. Remove only empty directories left
            # after the file deletions above. Never discard a concurrent addition.
            try:
                for root, _, _ in os.walk(target, topdown=False):
                    os.rmdir(root)
            except OSError as e:
                raise Error("changing_workspace", rel) from e
        target.write_bytes(data)
        target.chmod(0o755 if executable else 0o644)
    require(files == tree(dst, limit=limit), "restore_failed")


def restore(c, t, w):
    started = time.monotonic()
    cp = c.need("checkpoint", t["checkpoint"])
    require(cp["ticket"] == t["id"] and cp["digest"] == digest(cp["files"]), "invalid_checkpoint")
    current = workspace_tree(w)
    target = cp["files"]
    if cp["bases"] != w["bases"]:
        import delivery

        prior = {
            k: [digest(data), bool(mode & 0o111)]
            for k, (mode, data) in delivery.source(c.need("project", t["project"]), cp["bases"]).items()
        }
        target = current.copy()
        for k in set(prior) | set(cp["files"]):
            value = cp["files"].get(k)
            if value == prior.get(k):
                continue
            require(current.get(k) in (prior.get(k), value), "rebase_required", k)
            if value is None:
                target.pop(k, None)
            else:
                target[k] = value
        # Independent changes can agree at every individual path yet require a file
        # and a directory at the same location. Stop before touching the new checkout.
        for name in target:
            for parent in Path(name).parents:
                require(parent.as_posix() not in target, "rebase_required", name)
    sync_files(w["paths"], target, lambda n, h: c.read(h), current, w.get("source_limit", 96 << 20))
    c.event("checkpoint_restored", w["id"], dict(project=t["project"], seconds=time.monotonic() - started))


def patches(c, t, w):
    if t.get("checkpoint") and t.get("wait"):
        import knowledge
        cp = c.need("checkpoint", t["checkpoint"])
        prior = c.need("attempt", cp["attempt"])
        if (cp["ticket"] == t["id"] and cp.get("candidate") and prior["state"] == "waiting"
                and prior["version"] == t.get("version", 0) and prior["intent"] == knowledge.pins(c, t)):
            # The saved tree already includes this edit and any newer uncommitted draft.
            return {}
    if t.get("lane_source"):
        import lanes
        return lanes.patches(c, t, w)
    choices = t.get("edits", [])
    choice = choices[min(len(choices), t["tries"]) - 1] if choices else {}
    if isinstance(choice, str):
        choice = {next(iter(w["paths"])): choice}
    out = {}
    for name, patch in choice.items():
        require(name in w["paths"], "repo")
        if isinstance(patch, dict):
            patch = edit_file(patch)
        elif patch and "\n" not in patch:
            patch = (c.root / "examples/edits" / safe(patch)).read_text()
        out[name] = patch
    return out


EDIT_FILE = 128 << 20


def edit_file(ref):
    """A patch too large for one request, handed over as a file with its digest: `{"file": "/absolute/path", "sha256": hex}`.

    The owner names the file when the ticket is submitted. It is read when the ticket runs and must still be the same bytes."""
    require(isinstance(ref, dict) and ref.keys() == {"file", "sha256"} and isinstance(ref["file"], str)
            and os.path.isabs(ref["file"]) and "\0" not in ref["file"] and isinstance(ref["sha256"], str)
            and len(ref["sha256"]) == 64 and set(ref["sha256"]) <= set("0123456789abcdef"), "invalid_edit_file")
    try:
        fd = os.open(ref["file"], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        raise Error("invalid_edit_file", "The file of an edit cannot be read: " + ref["file"]) from None
    # Checked on the descriptor before Python wraps it: open() refuses a folder with its own error.
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise Error("invalid_edit_file", "The file of an edit is no regular file")
    with os.fdopen(fd, "rb") as f:
        data = f.read(EDIT_FILE + 1)
    require(len(data) <= EDIT_FILE, "invalid_edit_file", f"The file of an edit is over {EDIT_FILE >> 20} MiB")
    require(digest(data) == ref["sha256"], "edit_file_changed", "The file of an edit is not the one that was named")
    try:
        return data.decode()
    except UnicodeDecodeError:
        raise Error("invalid_edit_file", "The file of an edit is not UTF-8") from None


def inspect(provider):
    if provider == "offline":
        return dict(
            available=True, version=platform.python_version(), usage=True, resume=False, model="patch"
        )
    require(provider in ("codex", "claude", "external"), "provider")
    exe = shutil.which(provider) if provider != "external" else None
    if not exe:
        return dict(available=False, resume=False, identity="not checked")
    help = subprocess.check_output(
        [exe, *(["exec"] if provider == "codex" else []), "--help"], timeout=15
    ).decode()
    return dict(
        available=True,
        version=subprocess.check_output([exe, "--version"], timeout=15).decode().strip(),
        resume="resume" in help,
        model="--model" in help,
        effort="effort" in help,
        json="json" in help,
        tools="tools" in help,
        cancel="process group",
        identity="not checked",
        entitlement="operator grant required",
        usage="where reported",
    )


def native(c, p, spec, tmp, limit=None, keeps=False):
    provider = p["provider"]
    args = []
    if provider == "codex":
        args = ["codex", "exec", "--json", "--skip-git-repo-check", "--sandbox", "workspace-write"]
        if p.get("response_edits"):
            args[-1] = "read-only"
        if p.get("effort"):
            args.extend(["-c", "model_reasoning_effort=" + json.dumps(p["effort"])])
    elif provider == "claude":
        args = [
            "claude",
            "-p",
            "--output-format",
            "json",
            "--permission-mode",
            "acceptEdits",
            "--tools",
            "" if p.get("response_edits") else "Read,Write,Edit,Glob,Grep",
            "--setting-sources",
            "user",
        ]
        if p.get("effort"):
            args.extend(["--effort", p["effort"]])
        if p.get("metered"):
            args.extend(["--max-budget-usd", str(p["enforced_cash"])])
    else:
        args = list(p["argv"])
    if provider != "external" and p.get("model"):
        args.extend(["--model", p["model"]])
    if p.get("resume"):
        if provider == "codex":
            args.extend(["resume", safe(p["resume"])])
        elif provider == "claude":
            args.extend(["--resume", safe(p["resume"])])
        else:
            raise Error("unsupported_resume")
    network = safe(p.get("network", "none"))
    require(network not in ("host", "bridge", "default"), "network")
    name = "mw-" + uid()
    size = 256 << 20 if limit is None else int(limit) // 4096 * 4096
    require(size > 0, "storage_budget")
    cmd = [
        "docker",
        "run",
        "--rm",
        "-i",
        "--pull=never",
        "--name",
        name,
        "--network",
        network,
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--memory=1g",
        "--pids-limit=120",
        "--cpus=1",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--ipc=none",
        "--log-driver=none",
        f"--tmpfs=/tmp:size={size},mode=1777,nr_inodes=60000",
        "-e",
        "HOME=/tmp/home",
        "--mount",
        f"type=bind,src={tmp},dst=/seed,readonly",
        "-w",
        "/tmp",
    ]
    if p.get("volume"):
        cmd += ["--mount", "type=volume,src=" + safe(p["volume"]) + ",dst=/tmp/home"]
    if p.get("metered"):
        require(
            provider in ("codex", "claude") and p.get("hard_cap_reference") and p["enforced_cash"] > 0,
            "unbounded_meter",
        )
        cmd += ["-e", "ANTHROPIC_API_KEY" if provider == "claude" else "CODEX_API_KEY"]
    if limit is not None:
        cmd.extend(["--entrypoint", "/bin/sh"])
        args = ["-c", worker_io.wrapper(name if keeps else ""), "millwright", *args]
    return cmd + [checks.image(p), *args], name


def reported_error(provider, raw):
    """Some clients put the final failure in their structured stream instead of stderr."""
    if provider not in ("codex", "claude"):
        return None
    try:
        if provider == "codex":
            outcome = next(x for x in reversed([json.loads(s) for s in raw.splitlines() if s.strip()])
                           if x.get("type") in ("turn.completed", "turn.failed", "error"))
            if outcome.get("type") == "turn.completed":
                return None
        else:
            outcome = json.loads(raw)
            if outcome.get("type") != "result" or not outcome.get("is_error"):
                return None
        diagnostic = json.dumps(outcome).lower()
        if any(key in diagnostic for key in ("quota", "rate limit", "usage limit", "rate_limit")):
            return "quota"
        if any(key in diagnostic for key in ("authentication", "unauthorized", "login", "not logged in")):
            return "reauthenticate"
        return "agent_error"
    except (ValueError, TypeError, AttributeError, StopIteration, RecursionError):
        return None


def parse(provider, stdout):
    try:
        if provider == "codex":
            lines = [json.loads(s) for s in stdout.splitlines() if s.strip()]
            done = next(x for x in reversed(lines) if x["type"] in ("turn.completed", "turn.failed"))
            require(done["type"] == "turn.completed", "agent_error")
            session = next((x.get("thread_id") for x in lines if x["type"] == "thread.started"), None)
            result = dict(
                outcome="edited", session=session, usage=done.get("usage", {}), model=done.get("model")
            )
        else:
            result = json.loads(stdout)
            if provider == "claude":
                require(result["type"] == "result" and not result["is_error"], "agent_error")
                result = dict(
                    outcome="edited",
                    session=result.get("session_id"),
                    model=next(iter(result.get("modelUsage", {})), None),
                    usage=result.get("usage", {}),
                )
        require(result["outcome"] == "edited" and isinstance(result.get("usage", {}), dict), "invalid_output")
        require(all(result.get(k) is None or isinstance(result[k], str) and len(result[k]) <= 300
                    for k in ("session", "model", "effort")), "invalid_output")
        if "guidance_used" in result:
            require(isinstance(result["guidance_used"], list)
                    and all(isinstance(x, str) and len(x) == 64 for x in result["guidance_used"]), "invalid_output")
        u = result.get("usage", {})
        usage = {k: u[k] for k in ("input", "output", "read", "write") if k in u}
        for raw, k in [
            ("input_tokens", "input"),
            ("output_tokens", "output"),
            ("cache_creation_input_tokens", "write"),
            ("cached_input_tokens", "read"),
            ("cache_read_input_tokens", "read"),
        ]:
            if raw in u:
                usage[k] = u[raw]
        require(all(type(x) == int and x >= 0 for x in usage.values()), "invalid_usage")
        if provider == "codex":
            require(usage.get("read", 0) <= usage.get("input", 0), "invalid_usage")
            usage["includes_read"] = True
        if provider == "offline":
            usage["cash"] = 0
        return dict(
            session=result.get("session"), usage=usage, model=result.get("model"), effort=result.get("effort"),
            guidance_used=result.get("guidance_used", [])
        )
    except (TypeError, KeyError, ValueError, StopIteration, AttributeError, RecursionError):
        raise Error("invalid_output")


def launch_budget(c, x, spec):
    """Expose the actual admitted reservation, without leaking route or credential details."""
    route = x["route"]
    booked = c.need("reservation", x["id"])
    require(booked["status"] == "reserved" and booked["limits"] == route["limits"], "stale_reservation")
    profile = c.need("profile", route["profile"])
    require(profile["rev"] == route["profile_revision"], "profile_changed")
    # Include attempts persisted by earlier versions, whose leases did not account for profile expiry.
    expires = min(x["expires"], profile.get("expires", x["expires"]))
    stamp = time.time()
    require(stamp >= x["started"], "clock_regressed")
    require(expires > stamp, "agent_timeout")
    return dict(
        requested=spec["work"]["budget"],
        limits=booked["limits"],
        started_at=x["started"],
        as_of=stamp,
        expires=expires,
        remaining_seconds=expires - stamp,
        profile_expires=profile.get("expires"),
        attempt=x["id"],
        policy=route["policy"],
    )


def take(c, t, x):
    """Bring what an agent had done into the folder of its run, when it did not get to the end.

    It keeps to the rules for finished work, or nothing of it is taken. Once the agent has ended by itself, what is saved
    is how it left everything (`launch`). So an earlier state never slips in where the last one breaks a rule.
    """
    path, w = cut_off.saved(c, x["id"]), c.get("workspace", x["id"])
    if not w or not path.is_file():
        return
    limit = w.get("source_limit", 96 << 20)
    try:
        require(c.need("profile", x["route"]["profile"])["rev"] == x["route"]["profile_revision"], "profile_changed")
        with tempfile.TemporaryDirectory() as tmp:
            paths = {n: str(Path(tmp) / n) for n in w["paths"]}
            for folder in paths.values():
                Path(folder).mkdir()
            worker_io.receive(path.read_bytes(), paths, x["route"]["limits"]["storage"], source_limit=limit)
            prior, files = workspace_tree(w), tree(paths, limit=limit)
            changed = sorted(k for k in set(prior) | set(files) if prior.get(k) != files.get(k))
            require(all(scopes.matches(k, t["scope"]) for k in changed), "scope")
            sync_files(w["paths"], files, lambda n, h: (Path(tmp) / n).read_bytes(), prior, limit)
        c.put("attempt", x["id"], dict(c.need("attempt", x["id"]), unfinished=changed[:cut_off.NAMES]))
    except (Error, OSError, ValueError) as e:
        code = getattr(e, "code", "unreadable")
        c.put("attempt", x["id"], dict(c.need("attempt", x["id"]), draft_refused=code))
        c.event("draft_refused", x["id"], dict(project=t["project"], ticket=t["id"], code=code))
    path.unlink(missing_ok=True)


def launch(c, t, w, x, *, returned=None, expected_tree=None):
    from work import current

    route = x["route"]
    p = c.need("profile", route["profile"])
    require(p["rev"] == route["profile_revision"], "profile_changed")
    provider = p["provider"]
    spec = json.loads(c.read(x["context"]))
    sent, proposed, selection = guidance_delivery.select(c, t, spec["work"])
    spec.update(
        guidance=[lesson["instruction"] for lesson in sent],
        bases=w["bases"],
        instructions=t.get("instructions", ""),
        request=x["id"],
    )
    env = dict(
        PATH=os.environ["PATH"], HOME="/nonexistent", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1"
    )
    economy.check_storage(c, x["id"], w["paths"])
    source_limit = w.get("source_limit", 96 << 20)
    prior, keep = workspace_tree(w), None
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as output:
        paths = {n: str(Path(tmp) / n) for n in w["paths"]}
        for n, path in w["paths"].items():
            shutil.copytree(path, paths[n], ignore=shutil.ignore_patterns(".git"))
        if provider == "offline":
            # The enrolled worker computed a delta from the restored checkout. Only
            # scheduled transformations are eligible for checkpoint deduplication.
            if returned is not None:
                require(returned and set(returned) <= set(w["paths"]), "invalid_patch")
                spec["patches"] = returned
            else:
                spec["patches"] = patches(c, t, w)
            cmd = [sys.executable, "-IB", str(c.root / "engine/offline.py")]
            name = None
        else:
            require(p["authorized"] and p["expires"] > now(), "reauthenticate")
            limit = route["limits"]["storage"]
            if p.get("response_edits"):
                spec["response"] = response_edits.offer(t["scope"], paths, prior)
            elif beside := known.put(c, t["project"], tmp):
                spec["known"] = beside
            spec.update(ticket_notice.offer(c, t, edits=bool(p.get("response_edits"))), **cut_off.notes(c, x))
            # Only what may be taken over half done is saved on the way. An agent that answers with its edits leaves no files,
            # and which model worked is only known at the end.
            if t["role"] == "implementation" and not p.get("response_edits") and not t.get("mandatory"):
                keep = cut_off.saved(c, x["id"])
            cmd, name = native(c, p, spec, tmp, limit, bool(keep))
            if x.get("place"):
                command = cmd[cmd.index(checks.image(p)) + 1:]
                cmd, env = reach.connection(c, x["place"])
            else:
                env["DOCKER_HOST"] = checks.private_docker()
            if p.get("metered"):
                import ops

                env["ANTHROPIC_API_KEY" if provider == "claude" else "CODEX_API_KEY"] = ops.secret(
                    c, p["credential"], "inference", t["project"]
                )
        require(not x.get("launching") and not x.get("launched"), "launch_reconcile")
        spec["budget"] = launch_budget(c, x, spec)
        payload = canonical(spec).encode()
        x = c.put("attempt", x["id"], dict(x, launching=True, goes_on=True, container=None if x.get("place") else name, guidance_selection=selection,
                                           launch_budget=spec["budget"], assignment=digest(payload)))
        c.unlock()
        started = time.monotonic()
        try:
            sent_over = reach.job(provider, command, spec["budget"], limit, tmp, payload) if x.get("place") else payload
            try:
                raw, failure = worker_io.exchange(cmd, name, env, tmp, sent_over, spec["budget"],
                                                   source_limit=source_limit, away=bool(x.get("place")), keep=keep)
            except Error as e:
                if keep and e.code in ("invalid_output", "storage_budget"):  # It took more room than it may.
                    keep.unlink(missing_ok=True)
                raise
            if keep:
                worker_io.store(keep, raw)
            if name:
                tmp = output
                paths = {n: str(Path(tmp) / n) for n in w["paths"]}
                for path in paths.values():
                    Path(path).mkdir()
                raw = worker_io.receive(raw, paths, limit, source_limit=source_limit)
            reason = reported_error(provider, raw) or failure
            exhausted = reason == "quota"
            if reason and not exhausted:
                raise Error("agent_failed" if reason == "failed" else reason)
            r = dict(outcome="quota", usage={}) if exhausted else parse(provider, raw)
        finally:
            elapsed = time.monotonic() - started
            c.lock()
            # Includes failed and rejected launches. Never capture the payload or the response.
            c.event("worker_span", x["id"], dict(project=t["project"], ticket=t["id"], seconds=elapsed,
                                                  assignment_bytes=len(payload), replay=returned is not None))
        active = current(c, t["id"])
        require(active["id"] == x["id"] and active["fence"] == x["fence"], "stale_attempt")
        require(c.need("profile", p["id"])["rev"] == p["rev"], "profile_changed")
        if not exhausted and not x.get("place"):  # Another machine has a login of its own.
            agent_limit.worked(c, x)
        # A rejected edit still consumed resources. Preserve observations before validation.
        x = c.put("attempt", x["id"], dict(active, launching=False, session=r.get("session"),
                  observed=r, usage=dict(r["usage"], model=r.get("model"), effort=r.get("effort"))))
        if not exhausted and t.get("mandatory"):
            require(
                all(not t.get(k) or t[k] == r.get(k) for k in ("model", "effort")), "unconfirmed_settings"
            )
        if not exhausted and p.get("response_edits"):
            require(tree(paths, limit=source_limit) == prior, "unexpected_workspace_edits")
            response_edits.apply(provider, raw, spec["response"], paths)
        files = tree(paths, limit=source_limit)
        if returned is not None:
            require(digest(files) == expected_tree, "returned_tree_mismatch")
        changed = set(k for k in set(prior) | set(files) if prior.get(k) != files.get(k))
        require(all(scopes.matches(k, t["scope"]) for k in changed), "scope")
        economy.check_storage(c, x["id"], paths)
        sync_files(w["paths"], files, lambda n, h: (Path(tmp) / n).read_bytes(), prior, source_limit)
        if keep:
            keep.unlink(missing_ok=True)  # It is in the folder now.
        if exhausted:
            c.put("attempt", x["id"], dict(x, unfinished=sorted(changed)[:cut_off.NAMES]))
            raise Error("quota")
        if provider != "offline":
            guidance_delivery.confirm(c, t, sent, proposed, r.get("guidance_used", []))
            ticket_notice.take(c, t, provider, raw)
        c.put("attempt", x["id"], dict(x, launched=True))


def fingerprint(c, w):
    tools = {}
    for tool, argv in {
        "git": ["git", "--version"],
        "docker": ["docker", "version", "--format", "{{.Server.Version}}"],
        "image": ["docker", "image", "inspect", "--format", "{{.Id}}", checks.PYTHON],
        "python": [sys.executable, "--version"],
    }.items():
        try:
            tools[tool] = subprocess.check_output(argv, stderr=subprocess.DEVNULL, timeout=15).decode().strip()
        except (OSError, subprocess.SubprocessError):
            raise Error("commission_prerequisite", "Check " + " ".join(argv)) from None
    return digest(
        dict(
            host=platform.node(),
            identity=os.getuid(),
            instance=c.instance,
            tools=tools,
            worker=w["id"],
            remote=w.get("remote"),
            generation=w["generation"],
            slots=w["slots"],
            roles=w.get("roles"),
            capacity=c.need("system", "instance")["slots"],
            verification=digest((c.root / "engine/delivery.py").read_bytes()),
            runtime=digest(Path(__file__).read_bytes()),
            checks=digest(Path(checks.__file__).read_bytes()),
        )
    )


def qualified(c, worker):
    w = c.need("worker", worker)
    require(
        w.get("enabled") and w.get("qualified") and w["fingerprint"] == fingerprint(c, w),
        "commission_required",
    )


def commission(c, a):
    worker = a.get("worker", "local")
    w = c.need("worker", worker)
    require(w["enabled"], "revoked")
    require(worker == "local" or w.get("remote"), "worker_heartbeat_required")
    fp = fingerprint(c, w)
    if w.get("qualified") and fp == w["fingerprint"] and not a.get("fresh"):
        return w
    # Qualification follows the same production claim, Git and CI routes under a synthetic namespace.
    p = "probe-" + uid()[:10]
    c.call("project.create", {"id": p})
    ticket = c.call(
        "ticket.submit",
        dict(
            project=p,
            title="Commission disposable worker",
            scope=["app/**"],
            acceptance=["reject invalid syntax", "detect failing assertion", "pass repaired suite"],
            verification={k: ["product"] for k in
                          ("reject invalid syntax", "detect failing assertion", "pass repaired suite")},
            authorized=True,
        ),
    )
    q = c.call(
        "decision.ask",
        dict(
            project=p,
            rule=p,
            scope="disposable",
            audience=["owner"],
            question="Permit isolated test?",
            fields=["isolated"],
            options=[True, False],
            recommendation="isolated only",
            tickets=[ticket["id"]],
            evidence=["commission"],
        ),
    )
    blockers = c.call("explain", {"ticket": ticket["id"]})["reasons"]
    require("question:" + q["id"] in blockers, "unsafe_probe")
    c.call("decision.answer", dict(question=q["id"], expected=q["rev"], answer={"isolated": True}))
    c.qualifying_ticket = ticket["id"]
    slot = c.call("claim", dict(ticket=ticket["id"], worker=worker))
    params = dict(ticket=ticket["id"], attempt=slot["id"])
    ws = c.call("git.prepare", params)
    path = Path(ws["paths"]["app"]) / "test_readiness.py"
    results = []
    try:
        c.call("git.commit", dict(params, attempt=uid()))
        raise Error("unfenced")
    except Error as e:
        require(e.code in ("missing", "stale_attempt"), "fence")
        denial = e.code
    for content in (
        "def invalid(:",
        'import unittest\nclass Probe(unittest.TestCase):\n    def test_failure(self): self.fail("seeded")',
        'import unittest\nclass Probe(unittest.TestCase):\n    def test_isolation(self): self.assertFalse(__import__("os").environ.get("MW_HOME"))',
    ):
        path.write_text(content + "\n")
        cand = c.call("git.commit", params)
        result = c.call("check.run", dict(candidate=cand["id"]))
        results.append(
            dict(
                candidate=cand["id"],
                state=result["state"],
                reason=result.get("reason"),
                evidence=result["evidence"],
            )
        )
    import work

    # Reopen the durable verification from an independent, clean interpreter.
    # Scope this read to the synthetic proof and never export client state.
    c.unlock()
    try:
        check = subprocess.run(
            [sys.executable, "-IB", c.root / "engine/controller.py"],
            input=canonical(dict(schema=1, op="record", target=c.instance,
                                 args=dict(kind="proof", id=cand["id"]))),
            env=dict(PATH=os.environ["PATH"], MW_HOME=str(c.home)),
            capture_output=True, text=True, timeout=45, check=True,
        )
        readback = json.loads(check.stdout).get("result")
    finally:
        c.lock()
    work.current(c, ticket["id"])
    review = result.get("review", {})
    good = (
        readback == result and review.get("accepted")
        and not review["unverified"] and not review["excluded"]
        and results[0]["reason"] == "static_failure"
        and results[1]["state"] == "failed"
        and results[2]["state"] == "passed"
    )
    work.finish(c, slot, "completed" if good else "suspended", "qualification", proofs=results)
    w = c.put(
        "worker",
        worker,
        dict(w, qualified=bool(good), fingerprint=fp, proofs=results, probe=ticket["id"],
             qualification=dict(question=q["id"], blocked=blockers, denied=denial,
                                readback=digest(readback), review=review, generation=w["generation"])),
        w["rev"],
    )
    c.commit()
    require(good, "qualification_failed", canonical(results))
    return w


def remote(c, op, a):
    import work

    require(c.role == "worker", "worker_token_required")
    w = c.need("worker", c.actor)
    if op == "worker.heartbeat":
        fp = safe(a["fingerprint"])
        if w.get("remote") != fp:
            c.put("worker", w["id"], dict(w, remote=fp, qualified=False))
        return {"generation": w["generation"], "now": now()}
    qualified(c, c.actor)
    if op == "worker.pull":
        t = c.need("ticket", a["ticket"])
        project = c.need("project", t["project"])
        require(
            c.actor in project["policy"].get("workers", [])
            and t["role"] in w["roles"]
            and ticket_start.portable(c, project, t),
            "denied",
        )
        x = work.claim(c, dict(ticket=t["id"], expected=a["expected"], worker=c.actor))
        ws = c.call("git.prepare", dict(ticket=t["id"], attempt=x["id"]))
        if t.get("checkpoint"):
            work.goes_on(c, t, ws)
        workspace_tree(ws)
        files = {
            n + "/" + str(f.relative_to(path)): base64.b64encode(f.read_bytes()).decode()
            for n, path in ws["paths"].items()
            for f in Path(path).rglob("*")
            if f.is_file() and f.name != ".git"
        }
        require(len(canonical(files)) < 12 << 20, "transfer_limit")
        work.transition(c, c.need("ticket", t["id"]), "implementing", "remote worker acquired")
        modes = {name: v[1] for name, v in workspace_tree(ws).items()}
        economy.check_storage(c, x["id"], ws["paths"])
        brief = json.loads(c.read(x["context"]))
        brief["budget"] = launch_budget(c, x, brief)
        c.put("attempt", x["id"], dict(x, transfer_budget=brief["budget"]))
        return dict(
            attempt=x["id"],
            fence=x["fence"],
            expires=brief["budget"]["expires"],
            context=brief,
            files=files,
            modes=modes,
            bases=ws["bases"],
        )
    x = c.need("attempt", a["attempt"])
    require(
        x["worker"] == c.actor and x["fence"] == a["fence"] and work.current(c, x["ticket"])["id"] == x["id"],
        "stale_attempt",
    )
    t = c.need("ticket", x["ticket"])
    require(t["state"] == "implementing" and not x.get("launched"), "stale_attempt")
    ws = c.need("workspace", x["id"])
    require(all(isinstance(v, str) and "\n" in v for v in a["patches"].values()), "invalid_patch")
    require(c.need("profile", x["route"]["profile"])["provider"] == "offline", "denied")
    require(isinstance(a.get("tree"), str) and len(a["tree"]) == 64, "missing_returned_tree")
    launch(c, t, ws, x, returned=a["patches"], expected_tree=a["tree"])
    cand = c.call("git.commit", dict(ticket=t["id"], attempt=x["id"]))
    work.transition(c, t, "verifying", "remote patch awaiting independent verification", candidate=cand["id"])
    return dict(candidate=cand["id"], state="submitted")


def handle(c, op, a):
    if op == "profile.inspect":
        return inspect(a["provider"])
    if op == "profile.probe":
        p = c.need("profile", a["id"])
        require(p.get("authorized") and p["expires"] > now(), "reauthenticate")
        require(
            p["provider"] in ("codex", "claude") and p.get("volume") and not p.get("metered"),
            "native_volume_required",
        )
        with tempfile.TemporaryDirectory() as tmp:
            cmd, name = native(c, p, {}, tmp)
            argv = cmd[: cmd.index(checks.image(p)) + 1]
            login = (
                ["codex", "login", "status"]
                if p["provider"] == "codex"
                else ["claude", "auth", "status", "--json"]
            )
            rc, version = checks.cmd(*argv, p["provider"], "--version", timeout=15, check=False)
            require(rc == 0, "missing_client")
            status, raw = checks.cmd(*argv, *login, timeout=30, check=False)
            signed = status == 0 and (
                "logged in" in raw.lower()
                if p["provider"] == "codex"
                else json.loads(raw).get("loggedIn") is True
            )
            return c.put(
                "login",
                p["id"],
                dict(revision=p["rev"], version=version[:100].strip(), available=signed, checked=now()),
            )
    if op == "profile.put":
        require(
            a["provider"] in ("codex", "claude", "external")
            and a["authorized"] is True
            and a["expires"] > now(),
            "unauthorized",
        )
        require(a["id"] != "offline" and a.get("image"), "protected")
        checks.image(a)
        if a.get("metered"):
            require(
                a["provider"] in ("codex", "claude")
                and a.get("enforced_cash", 0) > 0
                and not a.get("volume")
                and a.get("hard_cap_reference")
                and a.get("credential"),
                "unbounded_meter",
            )
        if a["provider"] == "external":
            require(isinstance(a.get("argv"), list) and a["argv"] and all(
                isinstance(arg, str) and "\0" not in arg for arg in a["argv"]) and a["argv"][0], "argv")
        import math

        if "response_edits" in a:
            require(type(a["response_edits"]) is bool and a["provider"] in ("codex", "claude"), "invalid_profile")
        if "concurrency" in a:
            require(type(a["concurrency"]) is int and 0 < a["concurrency"] <= 128, "invalid_profile")
        if a.get("resume"):
            prior = c.need("attempt", safe(a["resume_attempt"])) if a.get("resume_attempt") else {}
            old = c.get("profile", a["id"], {})
            require(a["provider"] in ("claude", "codex") and prior.get("session") == safe(a["resume"])
                    and prior["route"]["profile"] == a["id"] and prior["state"] != "active"
                    and prior["route"]["profile_revision"] == old.get("rev")
                    and all(old.get(k) == a.get(k) for k in ("provider", "identity", "volume", "credential")),
                    "unsupported_resume")
        for key in ("acceptance", "expected_seconds", "expected_cost", "quality", "quota", "timeout"):
            if key in a:
                value = a[key]
                require(type(value) in (int, float) and math.isfinite(value) and value >= 0, "invalid_profile")
                if key == "acceptance":
                    require(0 < value <= 1, "invalid_profile")
        meta = {
            k: v
            for k, v in a.items()
            if k
            in (
                "provider",
                "expires",
                "authorized",
                "model",
                "roles",
                "effort",
                "metered",
                "enforced_cash",
                "image",
                "volume",
                "network",
                "credential",
                "projects",
                "quota_start",
                "acceptance",
                "expected_cost",
                "expected_seconds",
                "hard_cap_reference",
                "argv",
                "resume",
                "resume_attempt",
                "concurrency",
                "response_edits",
                "timeout",
                "quota",
                "quality",
                "price",
                "identity",
                "tools",
                "enabled",
            )
        }
        meta.setdefault("enabled", True)
        profile = c.put("profile", safe(a["id"]), meta, a.get("expected", 0))
        # A comparison for a previous model cannot suppress advice on its successor.
        if profile["rev"] > 1:
            for lesson in c.all("lesson"):
                if lesson["profile"] == profile["id"]:
                    c.put("lesson", lesson["id"], dict(lesson, due=now(), active=True,
                          decision="profile_changed", assessment={}), lesson["rev"])
        return profile
    if op.startswith("worker."):
        return remote(c, op, a)
    if op == "workspace.storage":
        import workspace_storage
        return workspace_storage.change(c, a)
    if op == "workspace.recover":
        import workspace_recovery
        return workspace_recovery.rebuild(c, a)
    if op == "workspace.list":
        return [w for w in c.all("workspace") if not a.get("ticket") or a["ticket"] == w["ticket"]]
    if op == "preview":
        require(a.get("service", "web") == "web", "unsupported")
        envs = []
        for e in c.all("environment"):
            if e["state"] != "ready" or a.get("environment", e["id"]) != e["id"]:
                continue
            x = c.need("attempt", c.need("candidate", e["candidate"])["attempt"])
            if a.get("ticket", x["ticket"]) == x["ticket"] and a.get("attempt", x["id"]) == x["id"]:
                envs.append(e)
        require(len(envs) == 1, "ambiguous_environment")
        e = envs[0]
        require(e["generation"] == a["generation"], "wrong_generation")
        ttl = a.get("ttl", 120)
        require(1 <= ttl <= 900, "ttl")
        token = uid()
        expiry = now() + ttl
        p = subprocess.Popen(
            [
                sys.executable,
                "-IB",
                str(c.root / "engine/preview.py"),
                e["id"],
                str(e["generation"]),
                str(expiry),
                getattr(c, "grant", {}).get("id", ""),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            text=True,
        )
        p.stdin.write(token + "\n")
        p.stdin.close()
        port = int(p.stdout.readline())
        c.event("preview", e["id"], dict(pid=p.pid, generation=e["generation"], expires=expiry))
        return dict(url=f"http://127.0.0.1:{port}/{token}", expires=expiry)
    w = c.need("workspace", a["attempt"])
    if op == "logs":
        return dict(attempt=c.need("attempt", w["id"]), proof=c.get("proof", w.get("candidate")))
    require(not w.get("removed"), "removed")
    root = c.home / "diagnostics" / uid()
    workspace_tree(w)
    for name, path in w["paths"].items():
        shutil.copytree(path, root / name, ignore=shutil.ignore_patterns(".git"))
    c.event("diagnostic", w["id"], dict(path=str(root)))
    return dict(path=str(root), mode="disposable")
