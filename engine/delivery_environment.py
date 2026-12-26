"""Policy-owned environment adapters. Only verified, disposable inputs cross this boundary."""

import json
import re
import time

import delivery_checks as checks
from core import Error, canonical, digest, now, require, uid
from operations import DELIVERY_ENVIRONMENT as OPS


ORCHARD_COUNTS = {
    "visit.sqlite": {"stock": 256, "orders": 0, "booking": 0, "outbox": 0, "events": 0},
    "visit.sqlite.sink": {"notices": 0},
    "visit.sqlite.pay": {"charges": 0, "callbacks": 0, "log": 0},
}

# This code runs only inside the pinned image. The signed app does not supply its own verdict.
INSPECT = """
import hashlib,json,sqlite3,tarfile,os,sys
from pathlib import Path

def observe(spec, expected_processes):
    other=[p for p in os.listdir('/proc') if p.isdecimal() and int(p) not in (1,os.getpid())]
    if len(other)!=expected_processes:raise RuntimeError('unexpected processes')
    files=set()
    with tarfile.open('/input.tar') as tf:
        for m in tf:
            path=Path('/tmp/app')/m.name
            if not path.is_file() or path.is_symlink() or path.read_bytes()!=tf.extractfile(m).read():
                raise RuntimeError('source drift')
            files.add(path)
    for p in Path('/tmp/app').rglob('*'):
        if p.is_symlink() or (not p.is_dir() and p not in files):
            raise RuntimeError('unexpected source')
    expected={'app',*spec}
    if {p.name for p in Path('/tmp').iterdir()}!=expected:
        raise RuntimeError('unregistered state')
    out={}
    for filename,tables in spec.items():
        p=Path('/tmp')/filename
        if not p.is_file() or p.is_symlink():raise RuntimeError('missing database')
        db=sqlite3.connect('file:'+str(p)+'?mode=ro',uri=True)
        db.execute('PRAGMA trusted_schema=OFF')
        names={x[0] for x in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if names!=set(tables) or db.execute('PRAGMA quick_check').fetchone()[0]!='ok':
            raise RuntimeError('schema drift')
        counts={t:db.execute('SELECT count(*) FROM "' + t + '"').fetchone()[0] for t in tables}
        if filename=='visit.sqlite':
            rows=db.execute('SELECT sku,n,cents FROM stock ORDER BY sku').fetchall()
            if rows!=[(i,100,i+100) for i in range(256)]:raise RuntimeError('stock drift')
        db.close()
        out[filename]=dict(counts=counts,sha256=hashlib.sha256(p.read_bytes()).hexdigest())
    return dict(files=len(files),databases=out,artifact=hashlib.sha256(Path('/input.tar').read_bytes()).hexdigest(),
        interfaces=sorted(x.name for x in Path("/sys/class/net").iterdir() if x.is_dir() and int((x/"flags").read_text(),16)&1),uid=os.getuid(),sqlite=sqlite3.sqlite_version)
"""

PROBE = INSPECT + "\nprint(json.dumps(observe(json.load(sys.stdin), 1)))\n"

INIT = """
import sqlite3,sys,time
db=sqlite3.connect('/tmp/fixture.sqlite')
db.executescript(sys.argv[1])
db.close()
time.sleep(86400)
"""


# Explicit Python wall clock. Never adjust the host or interfere with
# monotonic time, controller deadlines, leases or transport timeouts.
CLOCK = """
import datetime as dt, os, sys, time, runpy
stamp = int(sys.argv.pop(1))
time.time = lambda: float(stamp)
time.time_ns = lambda: stamp * 10**9
class DateTime(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(stamp, tz)
    @classmethod
    def utcnow(cls):
        return cls.fromtimestamp(stamp, dt.timezone.utc).replace(tzinfo=None)
    @classmethod
    def today(cls):
        return cls.now()
class Date(dt.date):
    @classmethod
    def today(cls):
        return cls.fromtimestamp(stamp)
dt.datetime, dt.date = DateTime, Date
sys.argv.pop(0)
if sys.argv[0] == '-c':
    code = sys.argv.pop(1)
    exec(compile(code, '<clock-command>', 'exec'), {'__name__': '__main__'})
else:
    runpy.run_path(sys.argv[0], run_name='__main__')
"""


def with_clock(command, stamp):
    if stamp is None:
        return command
    require(len(command) >= 2 and command[0] in ("python", "python3")
            and (not command[1].startswith("-") or (command[1] == "-c" and len(command) >= 3)),
            "unsupported_clock_command")
    return ["python3", "-Bc", CLOCK, str(stamp), *command[1:]]


def capabilities(adapter, cfg, baseline):
    """Fixture capabilities shared by experimental environments and protected starts."""
    supplied = ["source", "reset", "attest"]
    if adapter == "orchard":
        supplied += ["sqlite", "seed", "http", "queue", "sink"]
    elif adapter == "sqlite":
        supplied += ["sqlite", "empty"]
        if cfg.get("seed") and baseline != "empty":
            supplied.append("seed")
    return supplied


def plan(c, args, previous=None):
    candidate = args.get("candidate") or (previous or {}).get("candidate")
    run = c.need("proof", candidate) if candidate else None
    project = c.need("project", run["project"] if run else args["project"])
    require(args.get("project", project["id"]) == project["id"], "wrong_project")
    policy = project["policy"]
    cfg = policy.get("environment", {})
    adapter = "orchard" if policy.get("product") else cfg.get("adapter", "archive")
    baseline = args.get("baseline", (previous or {}).get("baseline", "ready"))
    requires = args.get("requires", cfg.get("requires", []))
    require(isinstance(requires, list) and all(isinstance(x, str) for x in requires), "invalid_capability")
    if args.get("empty") or args.get("empty_intermediate"):
        requires = [*requires, "empty"]
    if baseline == "empty" or "empty" in requires:
        baseline = "empty"
        requires = [*requires, "empty"]
    require(baseline in ("ready", "empty"), "invalid_baseline")
    target = args.get("target", "sandbox")
    require(target == "sandbox" and not args.get("release"), "sandbox_only")
    available = [*capabilities(adapter, cfg, baseline), "native", "clock"]
    stamp = args.get("clock", (previous or {}).get("plan", {}).get("clock"))
    if stamp is None and "clock" in requires:
        stamp = 1704067200
    require(stamp is None or (type(stamp) is int and 0 <= stamp <= 253402214399), "invalid_clock")
    counts, cwd, steps = {}, ".", ["extract verified archive"]
    supported = checks.image(policy) == checks.PYTHON
    command = ["sleep", "86400"]
    if adapter == "orchard":
        cwd, command = "app", with_clock(["python3", "server.py"], stamp)
        counts = ORCHARD_COUNTS
        steps.append("start HTTP server with inseparable reset and seed")
    elif adapter == "sqlite":
        sql = cfg["schema"]
        expected = cfg["counts"]
        require(isinstance(expected, dict) and expected and all(
            re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", name) and type(count) is int and count >= 0
            for name, count in expected.items()
        ), "invalid_fixture")
        steps.append("create SQLite schema")
        if cfg.get("seed"):
            if baseline != "empty":
                steps.append("seed fixture")
                sql += "\n" + cfg["seed"]
        counts["fixture.sqlite"] = expected if baseline != "empty" else dict.fromkeys(expected, 0)
        command = ["python3", "-ISc", INIT, sql]
    elif adapter != "archive":
        supported = False
    if baseline == "empty":
        available = [x for x in available if x != "seed"]
    missing = sorted(set(requires) - set(available))
    outcome = "unsupported" if not supported else "unmet_requirements" if missing else "planned"
    import execution
    tid = run["ticket"] if run else args.get("ticket")
    require(args.get("ticket", tid) == tid, "wrong_ticket")
    ticket = c.need("ticket", tid) if tid else None
    require(not ticket or ticket["project"] == project["id"], "wrong_project")
    route = execution.resolve(c, project, ticket)
    if route and route["selected"] != "docker":
        outcome = "unsupported"
    if run and (run.get("plan", {}).get("execution") != route or not run["passed"] or run["manifest"]["policy"] != digest(policy)):
        outcome = "proof_required"
    import delivery_readiness
    return dict(
        readiness=delivery_readiness.contract(policy),
        project=project["id"], project_revision=project["rev"], candidate=candidate,
        artifact=run.get("manifest", {}).get("artifact") if run else None,
        **({"execution":route} if route else {}),
        policy=digest(policy), adapter=adapter, target=target, image=checks.image(policy),
        baseline=baseline, capabilities=available if supported else [], missing=missing,
        steps=[*steps, "verify isolation, archive and fixture"], argv=command, cwd=cwd,
        expected=counts, outcome=outcome, executed=False, clock=stamp,
        clock_scope="Python time.time/time_ns, datetime and date. OS, SQL and monotonic clocks remain real.",
    )


def inspect_runtime(env):
    info = json.loads(checks.cmd("docker", "inspect", "--type=container", env["container"])[1])[0]
    cfg, host = info["Config"], info["HostConfig"]
    require(
        info["Id"] == env["instance"] and cfg["Labels"].get("millwright") == env["id"]
        and cfg["Image"] == env["plan"]["image"] and info["State"]["Running"]
        and cfg["User"] == "65534:65534" and host["NetworkMode"] == "none"
        and host["ReadonlyRootfs"] and not host["Privileged"] and "ALL" in host["CapDrop"]
        and "/tmp" in host["Tmpfs"] and not host.get("PortBindings")
        and len(info["Mounts"]) == 1 and info["Mounts"][0]["Destination"] == "/input.tar"
        and not info["Mounts"][0]["RW"], "isolation_drift",
    )
    return info


def observe(env, *, service_checked=False):
    spec = env["plan"]
    inspect_runtime(env)
    if spec["adapter"] == "orchard" and not service_checked:
        checks.readback(env["container"], env["id"])
    rc, output = checks.cmd(
        "docker", "exec", "-i", env["container"], "/usr/local/bin/python3", "-ISc", PROBE,
        stdin=canonical(spec["expected"]).encode(), timeout=12, check=False,
    )
    require(not rc, "dirty_baseline", "independent probe rejected source or state")
    actual = json.loads(output)
    if spec.get("clock") is not None:
        probe = with_clock(["python3", "-c", "import time; print(time.time_ns())"], spec["clock"])
        _, value = checks.cmd("docker", "exec", env["container"], *probe, timeout=5)
        require(value.strip() == str(spec["clock"] * 10**9), "dirty_baseline")
        actual["clock"] = spec["clock"]
    counts = {name: item["counts"] for name, item in actual["databases"].items()}
    require(
        actual["artifact"] == env["artifact"] and actual["interfaces"] == ["lo"]
        and actual["uid"] == 65534 and counts == spec["expected"], "dirty_baseline",
    )
    return actual


def attest(c, env):
    start = time.monotonic()
    spec = env["plan"]
    c.read(env["artifact"])
    actual = observe(env)
    if env.get("attestation"):
        require(actual == env["attestation"]["actual"], "dirty_baseline")
    receipt = dict(
        actual=actual, environment=env["id"], instance=env["instance"], generation=env["generation"],
        plan=digest(spec), probe=digest(PROBE), verifier=c.instance, at=now(),
        elapsed=time.monotonic()-start, verdict="clean",
    )
    receipt["hash"] = c.blob(canonical(receipt).encode())
    c.event("attestation", env["id"], receipt)
    return receipt


def quarantine(c, e, err):
    # A logical flag alone leaves a polluting background job running. Address
    # this disposable worker by immutable instance ID, never by a reusable name.
    isolated = False
    instance = e["instance"]
    if re.fullmatch("[a-f0-9]{64}", instance):
        try:
            checks.cmd("docker", "rm", "-f", instance, check=False)
            rows = checks.cmd("docker", "ps", "-aq", "--no-trunc")[1].splitlines()
            isolated = instance not in rows
        except Error:
            pass
    if not isolated:
        c.put("isolation_fault", instance, dict(environment=e["id"], project=e["project"],
              generation=e["generation"], reason=err.code, operator_action="isolate runtime"))
    c.put("environment", e["id"], dict(e, state="quarantined", reason=err.code, destroyed=isolated))
    c.commit()
    raise err


def operation_plan(c, args):
    import delivery

    task = c.need("ticket", args["ticket"])
    project = c.need("project", task["project"])
    operation = args["operation"]
    request = dict(operation=operation, ticket=task["id"], ticket_revision=task["rev"],
                   project=project["id"], policy=digest(project["policy"]), executed=False, outcome="planned")
    if operation == "environment":
        return {**request, **plan(c, dict(args, project=project["id"]))}
    if operation in ("check", "test", "verification"):
        spec = delivery.inspection_plan(c, task)
        request["executor"] = spec
        request["command"] = "check.run"
        if spec["environment"]["missing"] or spec["conflicts"] or (not (spec["commands"] or spec["remote"]) and
                                  not project["policy"].get("static_only")):
            request["outcome"] = "unmet_requirements"
    elif operation == "reproduction":
        records = [v["id"] for v in c.all("diagnostic") if v["ticket"] == task["id"]]
        request.update(command="reproduce", image=checks.PYTHON, diagnostics=records,
                       probe=digest((checks.ROOT / "economy_probe.py").read_bytes()))
        if not records:
            request["outcome"] = "unmet_requirements"
    elif operation == "delivery":
        verified = c.get("verified", project["id"], {})
        policy = project["policy"]
        request.update(command="release.run", stages=["development", "staging", "production-equivalent"],
                       target=policy.get("remote_target", {}).get("origin",
                              "local-container" if policy.get("product") else "local-archive"),
                       candidate=task.get("candidate"))
        if not request["candidate"] or verified.get("candidate") != request["candidate"]:
            request["outcome"] = "unmet_requirements"
    else:
        request["outcome"] = "unsupported"
    return request


def handle(c, op, args):
    if op == "operation.plan":
        return operation_plan(c, args)
    if op == "environment.plan":
        return plan(c, args)
    old = None
    if op != "environment.prepare":
        old = c.need("environment", args["environment"])
        require(args.get("candidate", old["candidate"]) == old["candidate"], "wrong_candidate")
        if op != "environment.stop" or "generation" in args:
            require(args.get("generation") == old["generation"], "wrong_generation")
        if op == "environment.stop":
            if old["state"] == "stopped":
                return dict(old, outcome="no_op")
            try:
                checks.remove(old["container"])
            except Error as err:
                quarantine(c, old, err)
            return c.put("environment", old["id"], dict(old, state="stopped"))
        require(old["state"] in ("ready", "experimental", "quarantined"), "wrong_generation")
        if op == "environment.attest":
            require(old["state"] != "quarantined", "quarantined")
            try:
                receipt = attest(c, old)
            except Error as err:
                quarantine(c, old, err)
            return receipt
        if op == "environment.native":
            require(old["state"] != "quarantined" and c.role == "owner", "denied")
            outcome = plan(c, {}, old)["outcome"]
            require(outcome == "planned", "proof_required" if outcome == "proof_required" else "execution_requirements")
            try:
                inspect_runtime(old)
            except Error as err:
                quarantine(c, old, err)
            argv = args["argv"]
            require(isinstance(argv, list) and argv and all(isinstance(x, str) for x in argv), "invalid_argv")
            argv = with_clock(argv, old["plan"].get("clock"))
            c.put("environment", old["id"], dict(old, state="experimental"))
            c.commit()
            start = time.monotonic()
            rc, text = checks.cmd(
                "docker", "exec", "-w", "/tmp/app", old["container"], *argv,
                timeout=30, check=False,
            )
            return dict(
                outcome="unsupported" if rc in (126,127) else "failed" if rc else "succeeded",
                exit=rc, output=text[-4000:], elapsed=time.monotonic()-start, evidence=[c.blob(text.encode())],
            )
    spec = plan(c, args, old)
    require(spec["outcome"] == "planned", spec["outcome"], canonical(spec["missing"]))
    require(spec["candidate"], "proof_required")
    c.read(spec["artifact"])
    env = dict(
        candidate=spec["candidate"], artifact=spec["artifact"], project=spec["project"], plan=spec,
        id=old["id"] if old else uid(), generation=old["generation"] + 1 if old else 1,
        baseline=spec["baseline"], container="mw-"+uid(), state="ready",
    )
    start = time.monotonic()
    try:
        _, instance = checks.launch(
            c.home / "artifacts" / spec["artifact"], c.need("project", spec["project"])["policy"],
            spec["argv"], spec["cwd"], True, env["container"], env["id"],
        )
        env["instance"] = instance.strip()
        env["attestation"] = attest(c, env)
        if old:
            try:
                checks.remove(old["container"])
            except Error as err:
                quarantine(c, old, err)
    except Exception:
        try:
            checks.remove(env["container"])
        except Error as err:
            c.put("isolation_fault", env["container"], dict(env, reason=err.code))
            c.commit()
        raise
    env["elapsed"] = time.monotonic()-start
    return c.put("environment", env["id"], env)
