"""Controller verification providers. Policy filters before preference, independently of inference."""
from contextlib import contextmanager
import fcntl
import math
import os
from pathlib import Path
import tempfile
import time

from core import Error, canonical, digest, now, require, uid
from operations import EXECUTION as OPS

CAPABILITIES = {
    "docker": ("offline", "clean_workspace"),
    "firecracker": ("offline", "clean_workspace", "private_daemon", "separate_kernel", "fresh_vm"),
}
KNOWN = set().union(*CAPABILITIES.values())
DEFAULT = {"providers": ["docker"]}
ROOT = Path(__file__).resolve().parent


def validate(settings, *, ticket=False):
    valid = {"requires"} if ticket else {"providers", "requires", "max_seconds", "max_memory_mib"}
    require(isinstance(settings, dict) and settings and not settings.keys() - valid, "invalid_execution")
    for key, allowed in (("providers", CAPABILITIES), ("requires", KNOWN)):
        if key in settings:
            names = settings[key]
            require(isinstance(names, list) and names and all(isinstance(n, str) and n in allowed for n in names)
                    and len(names) == len(set(names)), "invalid_execution", key)
    for key, floor, maximum in (("max_seconds", 1, 300), ("max_memory_mib", 6, 3072)):
        if key in settings:
            require(type(settings[key]) is int and floor <= settings[key] <= maximum,
                    "invalid_execution", key)


def protect(c):
    # Old readers would silently ignore mandatory isolation on new work.
    if c.db.execute("pragma user_version").fetchone()[0] < 3:
        c.db.execute("pragma user_version=3")


def require_configured(c):
    """Only factory approval can raise the reader version needed for rollback and recovery."""
    require(config(c).get("approval") and c.db.execute("pragma user_version").fetchone()[0] >= 3,
            "execution_not_configured", "approve execution.configure on this factory first")


def local(c):
    worker = c.need("worker", "local")
    return digest([c.instance, worker["generation"], worker.get("qualified"), worker.get("fingerprint"), worker["slots"],
                   c.need("system", "instance")["slots"]])


def implementation():
    return digest({p.name: digest(p.read_bytes()) for p in [*ROOT.glob("execution*.*"),
                   ROOT / "delivery_checks.py", ROOT / "delivery_inputs.py", ROOT / "core.py", ROOT / "quality_assets.py"]})


def config(c):
    return c.get("execution", "local", dict(rev=0, settings=DEFAULT))


def requested(c, a):
    require(set(a) <= {"settings", "expected", "approve"} and type(a.get("expected")) is int
            and a["expected"] == config(c)["rev"], "stale_revision")
    settings = a.get("settings")
    validate(settings)
    return settings


def preview(c, a):
    settings = requested(c, a)
    scope = dict(instance=c.instance, settings=settings, expected=a["expected"], worker=local(c),
                 implementation=implementation(),
                 minimum_reader=max(3, c.db.execute("pragma user_version").fetchone()[0]))
    if "firecracker" in settings.get("providers", []):
        import execution_firecracker as fc

        try:
            scope["kit"] = fc.seal()
        except OSError as exc:
            raise Error("executor_unavailable", "install the offline kit on a qualified Linux host") from exc
        scope.update(qualification_seconds=90, guest_memory_mib=1536, guest_vcpus=1)
    return scope


def busy(c):
    return c.db.execute("select 1 from records where kind in ('attempt','proof') "
                        "and json_extract(data, '$.state') in ('active','running') limit 1").fetchone() is not None


def configure(c, a):
    requested(c, a)
    if "approve" in a:
        require(not busy(c), "busy")
    # Avoid retaining the controller writer while hashing the guest image or booting.
    c.unlock()
    try:
        scope = preview(c, a)
        if "approve" not in a:
            return dict(scope=scope, approve=digest(scope), applied=False)
        require(a["approve"] == digest(scope), "approval_changed")
        probe = {}
        if "kit" in scope:
            import execution_firecracker as fc
            import delivery_checks as checks

            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "input.tar"
                challenge = uid()
                path.write_bytes(checks.tar({"probe": (0o444, challenge.encode())}))
                argv = ["python3", "-ISc",
                        "import os,pathlib,socket\n"
                        "assert os.getuid()==65534 and os.statvfs('/').f_flag & os.ST_RDONLY\n"
                        "assert [n for _,n in socket.if_nameindex()]==['lo']\n"
                        "assert not pathlib.Path('/var/run/docker.sock').exists()\n"
                        "root = pathlib.Path('/sys/fs/cgroup')\n"
                        "assert (root/'pids.max').read_text().strip()=='64'\n"
                        "assert (root/'memory.max').read_text().strip()=='536870912'\n"
                        "quota,period=map(int,(root/'cpu.max').read_text().split())\n"
                        "assert quota==period and quota>0\n"
                        "print('MW_OK ' + open('probe').read())"]
                def guard(artifact):
                    require(not busy(c) and scope["worker"] == local(c)
                            and scope["expected"] == config(c)["rev"]
                            and scope["implementation"] == implementation(), "superseded")

                rc, text, probe = fc.launch(scope["kit"], path, {}, argv, ".", b"",
                                            time.monotonic() + 90, guard=guard)
                require(rc == 0 and text.splitlines()[-1:] == ["MW_OK " + challenge], "qualification_failed")
    finally:
        c.lock()
    require(scope["worker"] == local(c) and scope["implementation"] == implementation()
            and scope["expected"] == config(c)["rev"], "superseded")
    require(not busy(c), "busy")
    if "kit" in scope:
        require(fc.host() == scope["kit"]["host"], "superseded")
    protect(c)
    return c.put("execution", "local", dict(scope, approval=a["approve"], probe=probe), a["expected"])


def plan(c, project, ticket=None):
    """Return a stable decision suitable for proof keys. Never start a process here."""
    from delivery_inputs import limits
    import delivery_checks as checks

    require(not ticket or ticket["project"] == project["id"], "wrong_project")
    registration = config(c)
    factory = registration["settings"]
    policy = project["policy"]
    choices = policy.get("execution", {})
    request = (ticket or {}).get("execution", {})
    validate(factory)
    if "execution" in policy:
        validate(choices)
    if "execution" in (ticket or {}):
        validate(request, ticket=True)
    needed = sorted(set().union(*(s.get("requires", []) for s in (factory, choices, request))))
    enabled = factory.get("providers", DEFAULT["providers"])
    allowed = choices.get("providers", enabled)
    order = list(dict.fromkeys(allowed + enabled + list(CAPABILITIES)))
    timeout = policy.get("timeout", 90)
    # Match the check runner, which has always accepted a fractional project timeout.
    require((type(timeout) is int or type(timeout) is float and math.isfinite(timeout)) and timeout > 0,
            "invalid_resource_limit")
    seconds = min(timeout, 300, factory.get("max_seconds", 300), choices.get("max_seconds", 300))
    size, memory, scratch = limits(policy)
    ceiling = min(factory.get("max_memory_mib", 3072), choices.get("max_memory_mib", 3072))
    reasons, eligible = {}, []
    for name in order:
        why = []
        if not c.need("worker", "local")["enabled"]:
            why.append("worker_disabled")
        if name not in enabled:
            why.append("disabled")
        if name not in allowed:
            why.append("project_policy")
        if memory > ceiling:
            why.append("memory")
        why.extend("missing:" + key for key in needed if key not in CAPABILITIES[name])
        if name == "firecracker" and not why:
            if (policy.get("product") or checks.image(policy) != checks.PYTHON or memory > 512
                    or size > 128 << 20 or scratch > 196):
                why.append("unsupported_workload")
            if not available(c, registration):
                why.append("requalify")
        if why:
            reasons[name] = why
        else:
            eligible.append(name)
    return dict(scope="local_checks", selected=eligible[0] if eligible else None, eligible=eligible,
                blocked=reasons, requires=needed, capabilities={k: list(v) for k, v in CAPABILITIES.items()}, revision=registration["rev"],
                seconds=seconds, memory_mib=memory, policy=digest(policy), worker=local(c),
                registration=digest(registration), project=project["id"], project_revision=project["rev"],
                ticket=(ticket or {}).get("id"), ticket_version=(ticket or {}).get("version", 0),
                ticket_requirements=digest(request))


def available(c, registration):
    import execution_firecracker as fc

    try:
        return (registration.get("kit") and registration.get("probe", {}).get("clean") is True
                and registration["worker"] == local(c) and registration["implementation"] == implementation()
                and fc.host() == registration["kit"]["host"])
    except (Error, OSError):
        return False


def resolve(c, project, ticket=None):
    if "execution" in project["policy"] or "execution" in (ticket or {}) or config(c)["rev"]:
        return plan(c, project, ticket)


def attach(c, spec, project, ticket=None):
    choice = resolve(c, project, ticket)
    if choice:
        spec["execution"] = choice
        if not choice["selected"]:
            spec["conflicts"].append("execution_requirements")
    return spec


def current(c, decision):
    p = c.need("project", decision["project"])
    t = c.need("ticket", decision["ticket"]) if decision["ticket"] else None
    require(plan(c, p, t) == decision and decision["selected"] and not (t or {}).get("hold")
            and (t or {}).get("state") not in ("cancelled", "rejected"), "superseded")
    return p, t


def adapter(name):
    # Installed code only. Policy cannot name a plugin, path or shell.
    if name == "docker":
        import execution_docker
        return execution_docker
    if name == "firecracker":
        import execution_firecracker
        return execution_firecracker
    raise Error("execution_requirements")


def dispatch(c, choice, path, policy, argv, cwd, stdin=b"", *, study=None):
    """Common boundary for registered commands, JSON observations and disposable experiments."""
    project, ticket = current(c, choice)
    provider = choice["selected"] if study is None else study["provider"]
    require(provider in choice["eligible"] and policy == project["policy"], "execution_requirements")
    started = time.monotonic()
    until = started + choice["seconds"]
    if study is not None:
        until = min(until, study["deadline"])
    elif ticket and ticket.get("attempt"):
        import work
        slot = work.current(c, ticket["id"])
        until = min(until, time.monotonic() + slot["expires"] - time.time())
    require(until > started, "budget_exhausted")
    # Stored artifacts already have a trusted content ID. Never derive a new
    # authority from a reread of possibly changed bytes. Transient baselines
    # are built in a private directory and pinned before copying.
    if path.parent == c.home / "artifacts":
        require(not path.is_symlink(), "artifact_changed")
        expected = path.name
        c.read(expected)
    else:
        expected = digest(path.read_bytes())
    receipt = dict(provider=provider, decision=digest(choice), artifact=expected, request=uid(), at=now())

    def guard(artifact):
        require(artifact == receipt["artifact"], "artifact_changed")
        current(c, choice)
        if study is not None:
            require(not busy(c) and not c.need("system", "instance")["paused"], "busy")
        elif ticket and ticket.get("attempt"):
            require(work.current(c, ticket["id"])["id"] == slot["id"], "stale_attempt")
        require(time.monotonic() < until, "budget_exhausted")

    guard(receipt["artifact"])
    registration = config(c)
    require(digest(registration) == choice["registration"], "superseded")
    kit = registration["kit"] if provider == "firecracker" else None
    rc, log, details = adapter(provider).launch(kit, path, policy, argv, cwd, stdin, until, guard=guard)
    if "stderr" in details:
        receipt["stderr"] = details.pop("stderr")
    if provider == "firecracker":
        receipt["guest"] = details
    else:
        receipt["engine"] = details["engine"]
    guard(receipt["artifact"])
    receipt.update(elapsed=time.monotonic()-started, clean=True)
    return rc, log, receipt


def run(c, spec, path, policy, check, *, study=None, place=None):
    import delivery_checks as checks

    choice = spec.get("execution")
    if place:
        from functools import partial
        import reach

        require(not choice and study is None, "execution_requirements")
        grant = c.need("reach", place)["grant"]
        there = partial(reach.check, c, place, path)
        return dict(checks.test_command(path, policy, check, executor=lambda argv, cwd: checks.launch(
            path, policy, argv, cwd, there=there)), place=place, grant=grant)
    if not choice:
        require(study is None and not config(c)["rev"] and "execution" not in policy, "superseded")
        return checks.test_command(path, policy, check)
    receipt = {}

    def execute(argv, cwd):
        rc, log, evidence = dispatch(c, choice, path, policy, argv, cwd, study=study)
        receipt.update(evidence)
        return rc, log

    result = checks.test_command(path, policy, check, executor=execute)
    return dict(result, execution=receipt)


def sandbox(c, a):
    """One cold command against a verified candidate. No writes returned to the workspace."""
    from execution_study import idle
    from core import safe

    cmd = a.get("argv")
    require(set(a) <= {"candidate", "argv", "approve"} and isinstance(cmd, list) and 0 < len(cmd) <= 128
            and all(isinstance(x, str) and "\0" not in x for x in cmd) and cmd[0]
            and len(canonical(cmd)) < 32768, "invalid_argv")
    run = c.need("proof", safe(a.get("candidate")))
    choice = run["plan"].get("execution")
    require(choice and run.get("passed") is True and run["verifier"] == c.instance
            and run["state"] == "passed", "proof_required")
    project, ticket = current(c, choice)
    require(run["project"] == project["id"] and ticket and ticket["id"] == run["ticket"], "superseded")
    artifact = run["manifest"]["artifact"]
    require(artifact in run["evidence"], "proof_required")
    scope = dict(instance=c.instance, verification=run["run"], project=project["id"], artifact=artifact,
                 execution=choice, command=digest(cmd), disposable=True)
    if "approve" not in a:
        return dict(scope=scope, approve=digest(scope), executed=False)
    require(a["approve"] == digest(scope), "approval_changed")
    idle(c)
    path = c.home / "artifacts" / artifact
    c.unlock()
    try:
        rc, log, receipt = dispatch(c, choice, path, project["policy"], cmd, ".",
                                    study=dict(provider=choice["selected"], deadline=time.monotonic() + choice["seconds"]))
    finally:
        c.lock()
    current(c, choice)
    require(c.need("proof", run["id"])["rev"] == run["rev"] and receipt["artifact"] == artifact, "superseded")
    observation = c.put("execution_experiment", receipt["request"], dict(scope, receipt=receipt, rc=rc))
    return dict(experiment=observation, executed=True, output=log[-4000:], evidence_for_release=False)


@contextmanager
def owner_slot(c):
    # The controller releases its SQLite writer for slow operations. Serialize
    # owner experiments and qualification across that interval without
    # blocking a health read, pause, or an ordinary controller transaction.
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
    fd = os.open(c.home / ".execution.lock", flags, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Error("busy") from None
        yield
    finally:
        os.close(fd)


def handle(c, op, a):
    require(c.role == c.actor == "owner", "denied")
    if "approve" in a:
        with owner_slot(c):
            return invoke(c, op, a)
    return invoke(c, op, a)


def invoke(c, op, a):
    if op == "execution.configure":
        return configure(c, a)
    if op == "execution.plan":
        require(set(a) in ({"project"}, {"ticket"}), "invalid_execution")
        t = c.need("ticket", a["ticket"]) if "ticket" in a else None
        return plan(c, c.need("project", t["project"] if t else a["project"]), t)
    if op == "execution.sandbox":
        return sandbox(c, a)
    if op == "execution.compare":
        import execution_study
        return execution_study.compare(c, a)
    raise Error("unknown_operation")
