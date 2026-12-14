"""Bounded child clients. Project code and untrusted agents never get a mount of controller state."""

import base64
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import delivery_checks as checks
import economy
import guidance_delivery
import scopes
from core import Error, canonical, digest, now, require, safe, uid

OPS = {
    "profile.probe": "Check native login status in authorized Docker account {id}",
    "profile.inspect": "Discover installed clients {provider:codex|claude|offline|external}",
    "profile.put": "Enroll approved profile {id,provider,image,argv?,model?,expires,authorized,network?,volume?}",
    "workspace.list": "Inspect attempt locations {ticket?}",
    "logs": "Read scoped journal {attempt}",
    "shell.clone": "Copy a diagnostic tree {attempt}",
    "preview": "Temporary private preview of {environment,generation,ttl?}",
    "worker.pull": "Lease authorized remote work",
    "worker.return": "Submit fenced remote patch",
    "worker.heartbeat": "Inspect generation and lease",
}


def tree(paths, blobs=False, c=None):
    out = {}
    total = 0
    for name, folder in paths.items():
        root = Path(folder)
        for path in root.rglob("*"):
            rel = path.relative_to(root).as_posix()
            if rel == ".git":
                continue
            require(not path.is_symlink() and not checks.PRIVATE.search(rel), "private_file", rel)
            if path.is_dir():
                continue
            require(path.is_file() and path.stat().st_nlink == 1, "unsafe_file", rel)
            total += path.stat().st_size
            require(total <= 96 * 1024 * 1024 and len(out) < 20000, "workspace_limit")
            data = path.read_bytes()
            require(not checks.SECRET.search(data), "private_file", rel)
            out[name + "/" + rel] = [
                c.blob(data) if blobs else digest(data),
                bool(path.stat().st_mode & 0o111),
            ]
    return out


def snapshot(c, t, x):
    w = c.need("workspace", x["id"])
    files = tree(w["paths"], True, c)
    require(files == tree(w["paths"]), "changing_workspace")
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


def sync_files(dst, files, reader, prior):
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
        target.write_bytes(data)
        target.chmod(0o755 if executable else 0o644)
    require(files == tree(dst), "restore_failed")


def restore(c, t, w):
    cp = c.need("checkpoint", t["checkpoint"])
    require(cp["ticket"] == t["id"] and cp["digest"] == digest(cp["files"]), "invalid_checkpoint")
    current = tree(w["paths"])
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
    sync_files(w["paths"], target, lambda n, h: c.read(h), current)


def patches(c, t, w):
    if t.get("checkpoint") and t.get("wait"):
        import knowledge
        cp = c.need("checkpoint", t["checkpoint"])
        prior = c.need("attempt", cp["attempt"])
        if (cp["ticket"] == t["id"] and cp.get("candidate") and prior["state"] == "waiting"
                and prior["version"] == t.get("version", 0) and prior["intent"] == knowledge.pins(c, t)):
            # The saved tree already includes this edit and any newer uncommitted draft.
            return {}
    choices = t.get("edits", [])
    choice = choices[min(len(choices), t["tries"]) - 1] if choices else {}
    if isinstance(choice, str):
        choice = {next(iter(w["paths"])): choice}
    out = {}
    for name, patch in choice.items():
        require(name in w["paths"], "repo")
        if patch and "\n" not in patch:
            patch = (c.root / "examples/edits" / safe(patch)).read_text()
        out[name] = patch
    return out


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


def native(c, p, spec, tmp):
    provider = p["provider"]
    args = []
    if provider == "codex":
        args = ["codex", "exec", "--json", "--skip-git-repo-check", "--sandbox", "workspace-write"]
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
            "Read,Write,Edit,Glob,Grep",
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
        "--tmpfs=/tmp:size=256m,mode=1777",
        "-e",
        "HOME=/tmp/home",
        "--mount",
        f"type=bind,src={tmp},dst=/work",
        "-w",
        "/work",
    ]
    if p.get("volume"):
        cmd += ["--mount", "type=volume,src=" + safe(p["volume"]) + ",dst=/tmp/home"]
    if p.get("metered"):
        require(
            provider in ("codex", "claude") and p.get("hard_cap_reference") and p["enforced_cash"] > 0,
            "unbounded_meter",
        )
        cmd += ["-e", "ANTHROPIC_API_KEY" if provider == "claude" else "CODEX_API_KEY"]
    return cmd + [checks.image(p), *args], name


def parse(provider, stdout):
    try:
        if provider == "codex":
            lines = [json.loads(s) for s in stdout.splitlines() if s.strip()]
            done = next(x for x in reversed(lines) if x["type"] == "turn.completed")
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
            usage["includes_read"] = True
        if provider == "offline":
            usage["cash"] = 0
        return dict(
            session=result.get("session"), usage=usage, model=result.get("model"), effort=result.get("effort"),
            guidance_used=result.get("guidance_used", [])
        )
    except (TypeError, KeyError, ValueError, StopIteration, AttributeError):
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


def execute(cmd, name, env, cwd, spec):
    payload = canonical(spec).encode()
    deadline = spec["budget"]["expires"]
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        remaining = min(spec["budget"]["remaining_seconds"], deadline - time.time())
        require(remaining > 0, "agent_timeout")
        end = time.monotonic() + remaining
        p = subprocess.Popen(
            cmd, env=env, cwd=cwd, stdout=stdout, stderr=stderr, stdin=subprocess.PIPE, start_new_session=True
        )
        try:
            timeout = min(end - time.monotonic(), deadline - time.time())
            if timeout <= 0:
                raise subprocess.TimeoutExpired(cmd, 0)
            p.communicate(payload, timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
            if name:
                checks.remove(name)
            raise Error("agent_timeout")
        if p.returncode:
            stderr.seek(0)
            reason = stderr.read(12000).lower()
            if any(x in reason for x in [b"rate limit", b"quota", b"usage limit"]):
                raise Error("quota")
            if any(x in reason for x in [b"login", b"authentication", b"unauthorized"]):
                raise Error("reauthenticate")
            raise Error("agent_failed", f"exit {p.returncode}")
        require(stdout.tell() < 4 << 20, "invalid_output")
        stdout.seek(0)
        return stdout.read()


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
    prior = tree(w["paths"])
    with tempfile.TemporaryDirectory() as tmp:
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
            cmd, name = native(c, p, spec, tmp)
            endpoint = subprocess.check_output(
                ["docker", "context", "inspect", "--format", "{{ .Endpoints.docker.Host }}"],
                text=True,
                timeout=10,
            ).strip()
            require(endpoint.startswith("unix:///"), "private_docker_required")
            env["DOCKER_HOST"] = endpoint
            if p.get("metered"):
                import ops

                env["ANTHROPIC_API_KEY" if provider == "claude" else "CODEX_API_KEY"] = ops.secret(
                    c, p["credential"], "inference", t["project"]
                )
        require(not x.get("launching") and not x.get("launched"), "launch_reconcile")
        spec["budget"] = launch_budget(c, x, spec)
        x = c.put("attempt", x["id"], dict(x, launching=True, container=name, guidance_selection=selection,
                                           launch_budget=spec["budget"], assignment=digest(spec)))
        c.unlock()
        try:
            raw = execute(cmd, name, env, tmp, spec)
            r = parse(provider, raw)
        finally:
            c.lock()
        current(c, t["id"])
        require(c.need("profile", p["id"])["rev"] == p["rev"], "profile_changed")
        if t.get("mandatory"):
            require(
                all(not t.get(k) or t[k] == r.get(k) for k in ("model", "effort")), "unconfirmed_settings"
            )
        files = tree(paths)
        if returned is not None:
            require(digest(files) == expected_tree, "returned_tree_mismatch")
        changed = set(k for k in set(prior) | set(files) if prior.get(k) != files.get(k))
        require(all(scopes.matches(k, t["scope"]) for k in changed), "scope")
        economy.check_storage(c, x["id"], paths)
        sync_files(w["paths"], files, lambda n, h: (Path(tmp) / n).read_bytes(), prior)
        if provider != "offline":
            guidance_delivery.confirm(c, t, sent, proposed, r.get("guidance_used", []))
        c.put(
            "attempt",
            x["id"],
            dict(
                x,
                launching=False,
                launched=True,
                session=r.get("session"),
                observed=r,
                usage=dict(r["usage"], model=r.get("model"), effort=r.get("effort")),
            ),
        )


def fingerprint(c, w):
    tools = {
        tool: subprocess.check_output(argv, timeout=15).decode().strip()
        for tool, argv in {
            "git": ["git", "--version"],
            "docker": ["docker", "version", "--format", "{{.Server.Version}}"],
            "image": ["docker", "image", "inspect", "--format", "{{.Id}}", checks.PYTHON],
            "python": [sys.executable, "--version"],
        }.items()
    }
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
    require(not c.call("explain", {"ticket": ticket["id"]})["eligible"], "unsafe_probe")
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

    good = (
        results[0]["reason"] == "static_failure"
        and results[1]["state"] == "failed"
        and results[2]["state"] == "passed"
    )
    work.finish(c, slot, "completed" if good else "suspended", "qualification", proofs=results)
    w = c.put(
        "worker",
        worker,
        dict(w, qualified=good, fingerprint=fp, proofs=results, probe=ticket["id"]),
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
        c.put("worker", w["id"], dict(w, remote=fp, qualified=w["qualified"] and w.get("remote") == fp))
        return {"generation": w["generation"], "now": now()}
    qualified(c, c.actor)
    if op == "worker.pull":
        t = c.need("ticket", a["ticket"])
        project = c.need("project", t["project"])
        require(
            c.actor in project["policy"].get("workers", [])
            and t["role"] in w["roles"]
            and t["profile"] == "offline",
            "denied",
        )
        x = work.claim(c, dict(ticket=t["id"], expected=a["expected"], worker=c.actor))
        ws = c.call("git.prepare", dict(ticket=t["id"], attempt=x["id"]))
        if t.get("checkpoint"):
            restore(c, t, ws)
        tree(ws["paths"])
        files = {
            n + "/" + str(f.relative_to(path)): base64.b64encode(f.read_bytes()).decode()
            for n, path in ws["paths"].items()
            for f in Path(path).rglob("*")
            if f.is_file() and f.name != ".git"
        }
        require(len(canonical(files)) < 12 << 20, "transfer_limit")
        work.transition(c, c.need("ticket", t["id"]), "implementing", "remote worker acquired")
        modes = {name: v[1] for name, v in tree(ws["paths"]).items()}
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
            require(isinstance(a.get("argv"), list) and a["argv"], "argv")
        import math

        for key in ("acceptance", "expected_seconds", "expected_cost"):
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
    if op == "workspace.list":
        return [w for w in c.all("workspace") if not a.get("ticket") or a["ticket"] == w["ticket"]]
    if op == "preview":
        envs = [
            e
            for e in c.all("environment")
            if e["state"] == "ready" and (not a.get("environment") or e["id"] == a["environment"])
        ]
        require(len(envs) == 1, "ambiguous_environment")
        e = envs[0]
        require(e["generation"] == a["generation"], "wrong_generation")
        ttl = a.get("ttl", 120)
        require(1 <= ttl <= 900, "ttl")
        token = uid()
        p = subprocess.Popen(
            [
                sys.executable,
                "-IB",
                str(c.root / "engine/preview.py"),
                e["id"],
                str(e["generation"]),
                str(now() + ttl),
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
        c.event("preview", e["id"], dict(pid=p.pid, generation=e["generation"], expires=now() + ttl))
        return dict(url=f"http://127.0.0.1:{port}/{token}", expires=now() + ttl)
    w = c.need("workspace", a["attempt"])
    if op == "logs":
        return dict(attempt=c.need("attempt", w["id"]), proof=c.get("proof", w.get("candidate")))
    require(not w.get("removed"), "removed")
    root = c.home / "diagnostics" / uid()
    tree(w["paths"])
    for name, path in w["paths"].items():
        shutil.copytree(path, root / name, ignore=shutil.ignore_patterns(".git"))
    c.event("diagnostic", w["id"], dict(path=str(root)))
    return dict(path=str(root), mode="disposable")
