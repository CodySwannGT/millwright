"""Machines the factory reaches out to. Only closed sessions and closed checks run there. What they mean is decided here."""

import io
import json
import os
import re
import subprocess
import tarfile
import time
from collections import Counter
from pathlib import Path

from core import Error, digest, now, require, safe, uid

SSH = ["ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oClearAllForwardings=yes", "-oForwardAgent=no",
       "-oConnectTimeout=15", "-oServerAliveInterval=15", "-oServerAliveCountMax=4"]
GONE = (75, 255)  # The machine takes no job right now, or the connection ended.
MACHINE = ("worker_lost", "quota", "reauthenticate")  # Failures of the machine and its login, not of the work.


def out(a):
    """Whether the session of this attempt runs elsewhere. Afterwards the work goes on here."""
    return bool(a.get("place") and not a.get("launched"))


def _open(c, active):
    """Machines with a free slot, the emptiest first."""
    used = {}
    for a in active:
        if out(a):
            used[a["place"]] = used.get(a["place"], 0) + 1
    rows = [x for x in c.all("reach") if x["enabled"] and x.get("away", 0) <= now() and used.get(x["id"], 0) < x["slots"]]
    return sorted(rows, key=lambda x: (used.get(x["id"], 0) / x["slots"], x["id"]))


def takes(c, place, profile):
    """Whether the login of that machine can do what this agent does here. A paid key never leaves the factory."""
    p = c.get("profile", profile, {})
    return bool(p.get("enabled") and p.get("authorized") and p.get("provider") in place["providers"]
                and not p.get("metered") and not p.get("resume") and not p.get("argv")
                and p.get("expires", 0) > now() and p.get("blocked_until", 0) <= now())


def free(c, p, t, profiles, active):
    """The machine that takes this ticket now. Only an owner says whose code a machine may see: `policy.workers`."""
    return next((x for x in _open(c, active) if _may(c, x, p, t, profiles)), None)


def _may(c, place, p, t, profiles):
    return (t["role"] == "implementation" and place["id"] in p["policy"].get("workers", [])
            and any(takes(c, place, name) for name in profiles))


def again(c, p, t, profiles):
    """When the first pause ends of a machine that could take this ticket. None when there is no such pause."""
    return min((x["away"] for x in c.all("reach")
                if x["enabled"] and x.get("away", 0) > now() and _may(c, x, p, t, profiles)), default=None)


def waiting(c, active):
    """Whether any machine could take something now."""
    return bool(_open(c, active))


def checker(c, p, t, running):
    """The machine that checks this ticket when there is no room here. Checking is a permission of its own."""
    import delivery_readiness
    import execution

    policy = p["policy"]
    # A browser, a prepared environment and a named provider need more than one command and one answer.
    if (policy.get("product") or delivery_readiness.contract(policy)["active"] or "execution" in policy or "execution" in t
            or execution.config(c)["rev"]):
        return None
    used = Counter(x.get("place") for x in running)
    rows = [x for x in c.all("reach") if x["enabled"] and x["id"] in policy.get("workers", [])
            and x.get("resting", {}).get(p["id"], {}).get("away", 0) <= now() and used[x["id"]] < x.get("checks", 0)]
    return min(rows, key=lambda x: (used[x["id"]] / x["checks"], x["id"]))["id"] if rows else None


def results(run):
    """Every result of a check, also of the steps in between when a change touches several repositories."""
    return [*run.get("tests", []), *(x for step in run.get("intermediate", []) for x in step["checks"])]


def trusted(c, tests):
    """Whether these results still count. Those of another machine do only while it may check, without a break since then."""
    rows = [(x, c.get("reach", x["place"], {})) for x in tests if x.get("place")]
    return all(row.get("enabled") and row.get("checks") and row["grant"] == x["grant"] for x, row in rows)


def check(c, place, artifact, *, image, command, seconds, **limits):
    """Run one command of a check there. Any doubt about the machine or its answer is no result at all."""
    import worker_io

    source = Path(artifact).read_bytes()
    head = dict(limits, version=1, op="check", image=image, command=command, seconds=seconds, source=len(source),
                artifact=digest(source))
    cmd, env = connection(c, place)
    limit = seconds + 60  # For the connection, the source and the start of the container.
    try:
        raw, _ = worker_io.exchange(cmd, None, env, c.home, json.dumps(head).encode() + b"\n" + source,
                                    dict(expires=time.time() + limit, remaining_seconds=limit), away=True)
        line, _, output = raw.partition(b"\n")
        answer = json.loads(line)
        require(answer["version"] == 1 and answer["artifact"] == head["artifact"] and answer["size"] == len(output)
                and type(answer["rc"]) is int and 0 <= answer["rc"] <= 255 and type(answer["timeout"]) is bool,
                "worker_lost", "invalid answer")
    except (Error, OSError, ValueError, KeyError, TypeError) as e:
        raise Error("worker_lost", f"{place}: {e}") from e
    return answer["rc"], answer["timeout"], output


def _environment():
    return {k: os.environ[k] for k in ("PATH", "HOME", "SSH_AUTH_SOCK") if k in os.environ}


def connection(c, place):
    return _command(c.need("reach", place)), _environment()


def _command(row):
    return [*SSH, row["host"], "millwright-session"]  # The forced command of this key decides what really runs.


def configure(c, a):
    """Add a machine, change it or stop using it. Asks the machine what it can do."""
    id = safe(a["id"])
    require(id not in ("local", "owner"), "RESERVED_ID")
    require(set(a) <= {"id", "host", "slots", "checks", "enabled", "expected"}, "protected")
    old = c.get("reach", id, {})
    if a.get("enabled") is False:
        require(old, "missing", id)
        return c.put("reach", id, dict(old, enabled=False), a.get("expected", old["rev"]))
    host = a.get("host", old.get("host"))
    require(isinstance(host, str) and re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9._@-]*", host), "invalid_host")
    c.unlock()
    why = ""
    try:
        r = subprocess.run(_command(dict(host=host)), input=b'{"version":1,"op":"hello"}\n', env=_environment(),
                           capture_output=True, timeout=40)
        why = r.stderr.decode(errors="replace").strip()[-300:]  # Whoever sets this up has to know what to repair.
        can = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        can, why = None, why or type(e).__name__
    finally:
        c.lock()
    require(isinstance(can, dict) and can.get("version") == 1, "worker_unreachable", f"{host}: {why}")
    providers, limit, most = can.get("providers"), can.get("slots"), can.get("checks")
    require(isinstance(providers, list) and set(providers) <= {"claude", "codex"}
            and type(limit) is int and 1 <= limit <= 128 and type(most) is int and 0 <= most <= 128, "invalid_worker_answer")
    slots = a.get("slots", limit)
    # Who checks decides what lands. So nobody gets that permission without being named for it.
    checks = a.get("checks", min(old.get("checks", 0), most))
    require(type(slots) is int and 1 <= slots <= limit and type(checks) is int and 0 <= checks <= most, "capacity")
    require(providers or checks, "no_agent", f"{host} has no agent that is ready")
    lasts = old.get("enabled") and old.get("checks") and old["host"] == host
    return c.put("reach", id, dict(host=host, slots=slots, checks=checks, grant=old["grant"] if lasts else uid(),
                                   providers=sorted(providers), enabled=True, failed=0, away=0,
                                   system=str(can.get("system", ""))[:40], machine=str(can.get("machine", ""))[:40]),
                 a.get("expected", old.get("rev", 0)))


def job(provider, command, budget, limit, source, payload):
    """One line that describes the job, then the source, then the task. That machine decides how the container runs."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for f in sorted(Path(source).rglob("*")):
            require(not f.is_symlink() and (f.is_dir() or f.is_file()), "unsafe_file")
            entry = tarfile.TarInfo(f.relative_to(source).as_posix())
            entry.mode = f.stat().st_mode & 0o777
            if f.is_dir():
                entry.type = tarfile.DIRTYPE
                archive.addfile(entry)
            else:
                entry.size = f.stat().st_size
                with f.open("rb") as content:
                    archive.addfile(entry, content)
    seed = buffer.getvalue()
    head = dict(version=1, op="run", provider=provider, command=command, seconds=int(budget["remaining_seconds"]),
                storage=int(limit), source=len(seed), task=len(payload))
    return json.dumps(head).encode() + b"\n" + seed + payload


def launch(c, t, workspace, slot):
    """Run the session where the attempt was placed. A machine that fails is left alone for a while."""
    import agents

    if not slot.get("place"):
        return agents.launch(c, t, workspace, slot)
    try:
        result = agents.launch(c, t, workspace, slot)
    except Error as e:
        if e.code not in MACHINE:
            raise
        c.lock()
        settle(c, slot["place"], e.code, str(e))
        c.commit()
        raise Error("worker_lost", f"{slot['place']}: {e.code}") from e
    settle(c, slot["place"])
    return result


def settle(c, place, reason=None, detail="", project=None):
    """Leave a machine that failed alone for a while, longer each time. One that worked starts anew.

    With `project` only its checks rest there: they need an image of their own, and no login."""
    row = c.need("reach", place)
    resting = row.get("resting", {})
    last = resting.get(project, {}) if project else row
    if reason:
        times = last.get("failed", 0) + 1
        news = dict(failed=times, away=now() + min(3600, 30 << min(times, 7)), reason=reason, detail=detail[:300])
    elif last.get("failed"):
        news = dict(failed=0, away=0, reason=None, detail=None)
    else:
        return
    c.put("reach", place, dict(row, resting=dict(resting, **{project: news})) if project else dict(row, **news))
