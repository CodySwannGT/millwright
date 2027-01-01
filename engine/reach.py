"""Machines the factory reaches out to. Only the closed session runs there. All that surrounds it stays in the factory."""

import io
import json
import os
import re
import subprocess
import tarfile
from pathlib import Path

from core import Error, now, require, safe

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
    allowed = p["policy"].get("workers", [])
    if t["role"] != "implementation":
        return None
    return next((x for x in _open(c, active) if x["id"] in allowed and any(takes(c, x, name) for name in profiles)), None)


def waiting(c, active):
    """Whether any machine could take something now."""
    return bool(_open(c, active))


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
    require(set(a) <= {"id", "host", "slots", "enabled", "expected"}, "protected")
    old = c.get("reach", id, {})
    if a.get("enabled") is False:
        require(old, "missing", id)
        return c.put("reach", id, dict(old, enabled=False), a.get("expected", old["rev"]))
    host = a.get("host", old.get("host"))
    require(isinstance(host, str) and re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9._@-]*", host), "invalid_host")
    c.unlock()
    try:
        r = subprocess.run(_command(dict(host=host)), input=b'{"version":1,"op":"hello"}\n', env=_environment(),
                           capture_output=True, timeout=40)
        can = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        can = None
    finally:
        c.lock()
    require(isinstance(can, dict) and can.get("version") == 1, "worker_unreachable", host)
    providers, limit = can.get("providers"), can.get("slots")
    require(isinstance(providers, list) and set(providers) <= {"claude", "codex"}
            and type(limit) is int and 1 <= limit <= 128, "invalid_worker_answer")
    require(providers, "no_agent", f"{host} has no agent that is ready")
    slots = a.get("slots", limit)
    require(type(slots) is int and 1 <= slots <= limit, "capacity")
    return c.put("reach", id, dict(host=host, slots=slots, providers=sorted(providers), enabled=True, failed=0, away=0,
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
        row = c.need("reach", slot["place"])
        times = row.get("failed", 0) + 1
        c.put("reach", row["id"], dict(row, failed=times, away=now() + min(3600, 30 << min(times, 7)), reason=e.code))
        c.commit()
        raise Error("worker_lost", f"{row['id']}: {e.code}") from e
    row = c.need("reach", slot["place"])
    if row.get("failed"):
        c.put("reach", row["id"], dict(row, failed=0, away=0, reason=None))
    return result
