#!/usr/bin/env python3
"""Keep a factory on the newest published Millwright release. Runs as the controller owner from a systemd user timer.

The installer in recovery.py stays the only program that verifies and activates a package. The supervisor switches
the controller and goes back to the last healthy release when the new one fails. This program pauses new work
around both and can always tell its own pause from a person's, so an interrupted update never leaves the factory
paused. It is copied beside them, so it keeps working after a rollback and does not depend on the controller.

The installer and the supervisor are copied beside the releases too. A copy that never changes would keep every
existing factory on the recovery code of its first installation, so this program replaces both with the copies of the
release that runs healthy here, and restarts the supervisor while new work is paused and nothing runs."""

from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

SOURCE = Path(__file__).resolve()
RELEASES = "https://github.com/CodySwannGT/millwright/releases/"
UNITS = {
    "service": "[Unit]\nDescription=Update Millwright\n[Service]\nType=oneshot\nUMask=0077\n"
        "Environment=PATH={path}\nEnvironment=MW_HOME={home}\nExecStart={python} -IB {prefix}/update.py run\n"
        "TimeoutStartSec=5400\n",
    "timer": "[Unit]\nDescription=Check for a new Millwright release\n[Timer]\nOnActiveSec=10min\n"
        "OnUnitInactiveSec=15min\nRandomizedDelaySec=5min\n[Install]\nWantedBy=timers.target\n",
}
# A light look every minute starts the full check as soon as a new release is latest: discovery in about a minute, then the full check decides.
WATCHES = "def watch(prefix):"
WATCH = {
    "service": "[Unit]\nDescription=Notice a new Millwright release\n[Service]\nType=oneshot\nUMask=0077\n"
        # After a rollback an older update.py without the watch may be in place. Skip cleanly until a newer one returns.
        "Environment=PATH={path}\nEnvironment=MW_HOME={home}\nExecCondition=/usr/bin/grep -qxF \"" + WATCHES + "\" {prefix}/update.py\n"
        "ExecStart={python} -IB {prefix}/update.py watch\nTimeoutStartSec=60\n",
    "timer": "[Unit]\nDescription=Look for a new Millwright release every minute\n[Timer]\nOnActiveSec=1min\n"
        "OnUnitInactiveSec=1min\nRandomizedDelaySec=10s\nAccuracySec=5s\n[Install]\nWantedBy=timers.target\n",
}
LOOK = 1 << 16
MACHINES = ("x86_64",)
PATIENCE = 12 * 3600
RETURN_WINDOW = 30 * 60  # Allow one ordinary 15–20 minute poll plus a short connection delay.
OVERDUE = 2 * 86400
STARVED_RECENT = 3600  # A starved host stays visible in status for an hour after the supervisor last saw it.
SILENCE = 1800
DRAIN = 600
RETRY = 86400
STEADY = 20
KEEP = 14 * 86400
SPARE = 3  # At most this many unused release copies younger than KEEP are kept, newest first.
LONGEST = 2 * 3600
BACKUP_AGE = 26 * 3600
FREE = 2 * 1024**3
LIMIT = 256 * 1024**2
PROC = Path("/proc")
ABANDONED = set()
# Pause, resume and worker checks need the instance revision and pause flag only.
INSTANCE = ("record", "--kind", "system", "--id", "instance")
FAILED = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)


class Held(Exception):
    """The factory stays on its release for a reason the operator can read."""


class Refused(ValueError):
    """Someone else changed the factory first, so the controller did not do it."""


def find():
    """The managed installation this file belongs to, or None for a checkout, workstation or other host."""
    prefix = SOURCE.parent if SOURCE.name == "update.py" else SOURCE.parents[3]
    if SOURCE.name != "update.py" and SOURCE.parents[2].name != "versions":
        return None
    managed = all((prefix / name).is_file() for name in ("install.json", "recovery.py", "supervise.py"))
    supported = platform.system() == "Linux" and platform.machine() in MACHINES
    return prefix if managed and supported and registered(prefix) else None


def registered(prefix):
    """Whether the controller service runs this installation. Another one can be started with the same home."""
    text = controller_unit().read_text() if controller_unit().is_file() else ""
    for line in text.splitlines():
        words = line.removeprefix("ExecStart=").split()
        if line.startswith("ExecStart=") and len(words) == 3 and Path(words[1]).name == "supervise.py":
            return Path(words[1]).parent.resolve() == Path(words[2]).resolve() == prefix
    return False


def folder():
    return Path.home() / ".config/systemd/user"


def controller_unit():
    home = str(Path(os.environ.get("MW_HOME", "/")).resolve())
    return folder() / ("org.millwright." + hashlib.sha256(home.encode()).hexdigest()[:16] + ".service")


def unit(kind="timer"):
    """Named like the controller, because one account can own several factories."""
    return "millwright-updates-" + controller_unit().name.split(".")[2] + "." + kind


def watch_unit(kind="timer"):
    """Outside millwright-updates-*: tools that read any active unit of that name as an update in progress must not
    see the minute look as one."""
    return "millwright-watch-" + controller_unit().name.split(".")[2] + "." + kind


def load(path, default):
    return json.loads(path.read_bytes()) if path.is_file() else default


def write(path, data):
    new = path.with_name("." + path.name + ".new")
    with new.open("wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    new.chmod(0o600)
    new.replace(path)


def store(path, value):
    write(path, json.dumps(value, sort_keys=True).encode())


# millwright-update-hold-v1
def hold_revision(previous, action):
    """Validate the same request at the operator and at the standalone updater."""
    if previous is not None and not (isinstance(previous, str) and re.fullmatch("[0-9a-f]{64}", previous)):
        raise ValueError("invalid hold revision")
    if not isinstance(action, dict) or set(action) != {"controller", "operator", "reason", "until", "healthy"}:
        raise ValueError("invalid hold action")
    for name in ("controller", "operator"):
        if not isinstance(action[name], str) or not re.fullmatch(r"[a-zA-Z0-9_.@:-]{1,128}", action[name]):
            raise ValueError("invalid hold identity")
    reason, until, healthy = action["reason"], action["until"], action["healthy"]
    if (reason is not None and (not isinstance(reason, str) or not reason.isprintable()
                                or not 0 < len(reason) <= 240 or reason != reason.strip())
            or type(healthy) is not bool or reason is None and (healthy or until is not None)
            or until is not None and (healthy or type(until) is not int or not 0 < until < 253402300800)):
        raise ValueError("invalid hold condition")
    return checksum(json.dumps([previous, action], sort_keys=True).encode())


def sealed_choice(row):
    return checksum(json.dumps(row, sort_keys=True).encode())


@contextmanager
def choice_lock(prefix, mode):
    # A directory lock lets even the first preview read without creating anything.
    fd = os.open(prefix, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, mode)
        yield fd
    finally:
        os.close(fd)


def read_choice(prefix):
    """The last decision is retained after release so an old approval cannot create the same hold again."""
    path = prefix / "eligibility.json"
    try:
        private(path)
    except FileNotFoundError:
        try:
            private(prefix / ".eligibility-used")
        except FileNotFoundError:
            return dict(revision=None)
        raise ValueError("missing eligibility decision") from None
    row = json.loads(path.read_bytes())
    if not isinstance(row, dict) or row.pop("digest", None) != sealed_choice(row):
        raise ValueError("unreadable eligibility decision")
    if set(row) != {"previous", "revision", "action", "at", "ended"}:
        raise ValueError("invalid eligibility decision")
    validate_decision(row)
    return row


def validate_decision(row):
    if (row["revision"] != hold_revision(row["previous"], row["action"])
            or type(row["at"]) is not int or row["at"] <= 0):
        raise ValueError("invalid eligibility decision")
    action, ended = row["action"], row["ended"]
    if action["until"] is not None and action["until"] <= row["at"]:
        raise ValueError("invalid hold deadline")
    if ended is not None and (type(ended) is not int or ended < row["at"]):
        raise ValueError("invalid release of hold")
    if action["reason"] is None:
        if not row["previous"] or ended != row["at"]:
            raise ValueError("invalid explicit release")
    elif ended is not None and not action["healthy"]:
        if action["until"] is None or ended < action["until"]:
            raise ValueError("invalid timed release")


def eligibility(prefix):
    """Neither an approval nor a release is confirmed by a rename alone, including after a crash."""
    with choice_lock(prefix, fcntl.LOCK_SH) as fd:
        row = read_choice(prefix)
        if row["revision"] is not None:
            private(prefix / ".eligibility-used")
            os.fsync(fd)
        return row


def holding(row):
    return row["revision"] is not None and row["ended"] is None


def set_eligibility(prefix, previous, action, *, complete=False):
    """Serialize choices without waiting for an admitted installer. Only a full check may complete a condition."""
    revision = hold_revision(previous, action)
    # The updater can be downloading or switching. Never acquire its locks while holding this one.
    with choice_lock(prefix, fcntl.LOCK_EX) as fd:
        row = read_choice(prefix)
        now = int(time.time())
        path = prefix / "eligibility.json"
        if complete:
            if row["revision"] != revision or not holding(row):
                return row  # An operator made a newer decision during the health read.
            if now < row["at"] or not (action["healthy"] or action["until"] and now >= action["until"]):
                return row
            row["ended"] = now
            store(path, dict(row, digest=sealed_choice(row)))
        elif row["revision"] != revision:
            if previous != row["revision"] or holding(row) != (action["reason"] is None):
                raise ValueError("hold changed")
            if holding(row) and row["action"]["controller"] != action["controller"]:
                raise ValueError("controller changed")
            if action["until"] is not None and action["until"] <= now:
                raise ValueError("hold deadline passed")
            row = dict(previous=previous, revision=revision, action=action, at=now,
                       ended=now if action["reason"] is None else None)
            store(path, dict(row, digest=sealed_choice(row)))
        if holding(row):
            # Read-only status must not have to create its own lock files.
            for name in (".updates.lock", ".lock"):
                (prefix / name).open("a").close()
        # A lost acknowledgement can follow a successful rename but precede the directory sync.
        try:
            private(prefix / ".eligibility-used")
        except FileNotFoundError:
            write(prefix / ".eligibility-used", b"1")
        os.fsync(fd)
        if read_choice(prefix) != row:
            raise ValueError("hold not confirmed")
        return row


def settled_release(prefix):
    install = load(prefix / "install.json", {})
    active = install.get("active")
    if (not isinstance(active, str) or not re.fullmatch("[0-9a-f]{64}", active)
            or install.get("switch") or install.get("healthy") != active
            or (prefix / "current").resolve(strict=True) != prefix / "versions" / active
            or serving(prefix) != active or load(prefix / "install.json", {}) != install):
        return None
    return active


def settlement(prefix, *, confirm=False):
    active = settled_release(prefix)
    if not active:
        return None, "serving"
    seen = history(prefix)
    if owes(seen, active) or seen.get("supervisor", {}).get("starting"):
        return None, "settlement"
    if not confirm:
        return active, None
    # On restart even a rollback controller can replace the updater beside the releases.
    install = load(prefix / "install.json", {})
    sources = [(prefix / "update.py", "updater_copy"),
               (prefix / "current/scripts/update_host.py", "current_updater")]
    if not install.get("pinned") and install.get("previous"):
        if not re.fullmatch("[a-f0-9]{64}", install["previous"]):
            return None, "rollback_updater"
        sources.append((prefix / "versions" / install["previous"] / "scripts/update_host.py", "rollback_updater"))
    copies = []
    for path, why in sources:
        if path.is_symlink() or not path.is_file():
            return None, why
        copies.append(path.read_bytes())
        if b"# millwright-update-hold-v1" not in copies[-1].splitlines():
            return None, why
    if copies[0] != copies[1]:
        return None, "updater_copy"
    return active, None


def eligible_again(prefix, row):
    """Called under both locks. Never clear a rollback pin, request a resume or refresh health."""
    a = row["action"]
    # A healthy installer receipt by itself says nothing about the controller's current alerts.
    try:
        active, _ = settlement(prefix)
        if not active:
            return False
        if not a["healthy"]:
            return True
        start = int(time.time())
        instance = ask(prefix, *INSTANCE)
        if instance["uuid"] != a["controller"] or instance["paused"]:
            return False
        report = ask(prefix, "health", "--controller")
        return (report["alerts"] == [] and report["storage"]["paused"] is False
                and type(report["time"]) is int
                and row["at"] <= start <= report["time"] <= int(time.time())
                and ask(prefix, *INSTANCE) == instance and settled_release(prefix) == active)
    except FAILED:
        return False


def check_condition(prefix):
    try:
        row = eligibility(prefix)
        if not holding(row):
            return
        action = row["action"]
        if not action["healthy"] and (action["until"] is None or time.time() < action["until"]):
            return
        with (prefix / ".lock").open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            if eligible_again(prefix, row):
                set_eligibility(prefix, row["previous"], action, complete=True)
    except FAILED:
        raise Held("unreadable_hold") from None


def hold_readback(prefix, row=None):
    """A choice is pending until the updater and installer are both idle on one known, serving release."""
    try:
        current = eligibility(prefix)
    except FAILED:
        # A loss between the first decision and its marker needs the original approval for replay.
        # Expose the decision, never a confirmation, while sync or marker completion is outstanding.
        try:
            with choice_lock(prefix, fcntl.LOCK_SH):
                current = read_choice(prefix)
            if current["revision"] is not None:
                return dict(current, state="pending", waiting="confirmation")
        except FAILED:
            pass
        return dict(state="pending", waiting="unreadable")
    if row is not None and current != row:
        return dict(state="pending", waiting="changed")
    row = current
    result = dict(row, state="released")
    if not holding(row):
        return result
    try:
        with ExitStack() as held:
            for name, reason in ((".updates.lock", "updater"), (".lock", "installer")):
                lock = held.enter_context((prefix / name).open("rb"))
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return dict(result, state="pending", waiting=reason)
            active, why = settlement(prefix, confirm=True)
            if not active:
                return dict(result, state="pending", waiting=why)
            if ask(prefix, *INSTANCE, timeout=5)["uuid"] != row["action"]["controller"]:
                return dict(result, state="pending", waiting="controller")
            if settled_release(prefix) != active:
                return dict(result, state="pending", waiting="serving")
            if eligibility(prefix) != row:
                return dict(state="pending", waiting="changed")
            result.update(state="held", active=active)
            declined = history(prefix).get("declined", {})
            if declined.get("revision") == row["revision"]:
                result["declined"] = declined
            return result
    except FAILED:
        return dict(result, state="pending", waiting="unknown")


def declined(prefix, seen, install, m):
    """Record signed offers only, separately from failures and from an unverified tag look."""
    try:
        row = eligibility(prefix)
    except FAILED:
        raise Held("unreadable_hold") from None
    if not holding(row):
        return False
    for key in ("waiting_for", "behind", "interruption"):
        seen.pop(key, None)  # Time on a deliberate hold must not count toward a forced drain.
    old = seen.get("declined", {})
    if (m["sequence"] > install["versions"][install["active"]].get("sequence", 0)
            and m["sha256"] != install["active"] and m["expires"] > time.time()
            and (old.get("revision") != row["revision"] or m["sequence"] >= old["sequence"])
            and m.get("version") == "millwright " + seen["latest"]):
        seen["declined"] = dict(at=int(time.time()), revision=row["revision"], release=m["sha256"],
                                sequence=m["sequence"], version=seen["latest"])
    return True

# millwright-update-windows-v1
def validate_windows(jobs):
    """UTC weekdays use Monday=1. A schedule can name a job, never a command or a path."""
    if type(jobs) is not list or len(jobs) > 16 or len(json.dumps(jobs).encode()) > 4096:
        raise ValueError("invalid update windows")
    names = set()
    for job in jobs:
        if type(job) is not dict or set(job) != {"name", "days", "times", "lead_seconds"}:
            raise ValueError("invalid priority job")
        name = job["name"]
        days, times, lead = job["days"], job["times"], job["lead_seconds"]
        if not (isinstance(name, str) and re.fullmatch("[a-z][a-z0-9-]{0,47}", name) and name not in names
                and type(lead) is int and 0 <= lead < 86400
                and type(days) is list and days and all(type(i) is int and 1 <= i <= 7 for i in days)
                and days == sorted(set(days)) and type(times) is list and times
                and all(isinstance(t, str) and re.fullmatch("(?:[01][0-9]|2[0-3]):[0-5][0-9]", t) for t in times)
                and times == sorted(set(times))):
            raise ValueError("invalid priority schedule")
        names.add(name)
    return jobs


def window_revision(previous, jobs):
    if previous is not None and not (isinstance(previous, str) and re.fullmatch("[a-f0-9]{64}", previous)):
        raise ValueError("invalid prior revision")
    return checksum(json.dumps([previous, validate_windows(jobs)], sort_keys=True).encode())


def private(path, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022
            or not directory and (info.st_nlink != 1 or info.st_size > 8192)):
        raise ValueError("unsafe priority job record")
    return info


def windows(prefix):
    folder = prefix / "priority"
    try:
        private(folder, directory=True)
    except FileNotFoundError:
        if history(prefix).get("windows_set"):
            raise ValueError("missing priority directory") from None
        return dict(revision=None, jobs=[])
    path = folder / "windows.json"
    private(path)
    policy = load(path, {})
    if (not isinstance(policy, dict) or set(policy) != {"previous", "revision", "jobs"}
            or policy["revision"] != window_revision(policy["previous"], policy["jobs"])):
        raise ValueError("invalid update window revision")
    return policy


def configure_windows(prefix, previous, jobs):
    """Serialize with the full check. A replay finishes any interrupted directory sync."""
    proposal = dict(previous=previous, jobs=jobs, revision=window_revision(previous, jobs))
    with (prefix / ".updates.lock").open("a") as lock, (prefix / ".lock").open("a") as installer, ExitStack() as held:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(installer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = windows(prefix)
        folder = prefix / "priority"
        if current != proposal:
            if previous != current["revision"]:
                raise ValueError("update windows changed")
            if previous is None:
                with tempfile.TemporaryDirectory(dir=prefix) as tmp:
                    store(Path(tmp) / "windows.json", proposal)
                    Path(tmp).rename(folder)
            else:
                # A replacement must not remove a reservation out from under a running job.
                fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                held.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                store(folder / "windows.json", proposal)
        if not history(prefix).get("windows_set"):
            record(prefix, dict(history(prefix), windows_set=True))
        for directory in (folder, prefix):
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        return windows(prefix)


def slots(job, now):
    """Last due time and next reservation, including a lead that crosses midnight."""
    today = now // 86400
    # The Unix epoch was a Thursday.
    starts = [d * 86400 + int(t[:2]) * 3600 + int(t[3:]) * 60
              for d in range(today - 7, today + 8) if (d + 3) % 7 + 1 in job["days"] for t in job["times"]]
    return max(s for s in starts if s <= now), min(s for s in starts if s > now) - job["lead_seconds"]


class Deferred(Exception):
    def __init__(self, why, job=None, due=None):
        self.detail = dict(reason=why, job=job, due=due)
        super().__init__(why)


class Windows(ExitStack):
    """The job owns its journal exclusively from before work through durable readback.

    The updater never waits while holding other jobs' locks. A quiet file alone
    cannot discharge a missed, late, failed or interrupted scheduled job.
    """
    def __init__(self, prefix):
        super().__init__()
        self.prefix = prefix
        self.locks = {}
        self.revision = None
        self.deadline = None
        self.admitted = False

    def journal(self, name, due, now):
        path = self.prefix / "priority" / name
        fd = self.locks.get(path)
        busy = False
        if fd is None:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            self.callback(os.close, fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                busy = True
            else:
                self.locks[path] = fd
        if not os.path.samestat(os.fstat(fd), private(path, directory=True)):
            raise Deferred("journal_changed", name, due)
        # During a job, names can flag an unresolved earlier start. Never read a receipt
        # or grant admission without the lock. The current job's own start is expected.
        pending = []
        for entry in os.listdir(fd):
            if entry.startswith("pending-"):
                slot = entry.removeprefix("pending-")
                if not re.fullmatch("[1-9][0-9]*", slot) or int(slot) % 60:
                    raise ValueError("invalid pending slot")
                if not busy or int(slot) != due:
                    pending.append(int(slot))
        if pending:
            raise Deferred("pending", name, min(pending))
        if busy:
            return False
        private(path / "last.json")
        row = load(path / "last.json", {})
        if not (isinstance(row, dict) and set(row) == {"name", "due", "started", "finished", "receipt"}
                and row["name"] == name and all(type(row[k]) is int for k in ("due", "started", "finished"))
                and row["due"] == due <= row["started"] <= row["finished"] <= now
                and isinstance(row["receipt"], str) and re.fullmatch("[0-9a-f]{64}", row["receipt"])):
            raise Deferred("unconfirmed", name, due)
        return True

    def check(self):
        job = due = None
        try:
            policy = windows(self.prefix)
            if (self.admitted or self.revision is not None) and self.revision != policy["revision"]:
                raise Deferred("policy_changed")
            self.revision = policy["revision"]
            if not policy["jobs"]:
                self.admitted = True
                return
            now = int(time.time())
            waiting = None
            for entry in policy["jobs"]:
                job = entry["name"]
                due, limit = slots(entry, now)
                # A routine wait must not hide a problem in this or any other journal.
                if not self.journal(job, due, now):
                    waiting = waiting or Deferred("busy", job, due)
                elif now >= limit:
                    waiting = waiting or Deferred("reserved", job, limit + entry["lead_seconds"])
                self.deadline = min(self.deadline, limit) if self.deadline is not None else limit
            if waiting is not None:
                raise waiting
            if self.deadline is not None and time.time() >= self.deadline:
                raise Deferred("reserved")
            self.admitted = True
        except FileNotFoundError:
            raise Deferred("missing", job, due) from None
        except (OSError, ValueError, TypeError):
            raise Deferred("unreadable", job, due) from None

    def installer(self):
        self.check()
        if not self.locks:
            return [], ()
        fds = tuple(self.locks.values())
        locks = [[fd, checksum((path / "last.json").read_bytes())] for path, fd in self.locks.items()]
        return ["--window", json.dumps(dict(since=int(time.time()), before=self.deadline,
                                            revision=self.revision, locks=locks))], fds


def settings(prefix):
    try:
        return dict(dict(enabled=True), **load(prefix / "updates.json", {}))
    except (ValueError, TypeError):
        return dict(enabled=False, unreadable=True)  # It can have said off.


def history(prefix):
    try:
        return dict(load(prefix / "updates-seen.json", {}))
    except (ValueError, TypeError):
        return dict(paused=None)  # It can have named a pause, so look for one.


def record(prefix, seen):
    store(prefix / "updates-seen.json", seen)


def systemctl(*args):
    try:
        done = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=45)
        return done.stdout.strip() or "done" if done.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def ensure(prefix):
    """Schedule updates unless the operator turned them off. Each controller start calls this."""
    if not settings(prefix)["enabled"]:
        return False
    copy = prefix / "update.py"
    if not copy.is_file() or copy.read_bytes() != SOURCE.read_bytes():
        write(prefix / "update.py", SOURCE.read_bytes())
    values = dict(path=os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), python=sys.executable,
                  home=Path(os.environ["MW_HOME"]).resolve(), prefix=prefix)
    if any(re.search(r"[^a-zA-Z0-9:._+/,-]", str(value)) for value in values.values()):
        raise ValueError("unsafe_service_argument")
    changed = False
    for units, name_of in ((UNITS, unit), (WATCH, watch_unit)):
        for kind, text in units.items():
            name, data = name_of(kind), text.format(**values).encode()
            if not (folder() / name).is_file() or (folder() / name).read_bytes() != data:
                write(folder() / name, data)
                changed = True
    if changed and not systemctl("daemon-reload"):
        raise ValueError("user_service_failed")
    if not systemctl("enable", "--now", unit()) or not systemctl("enable", "--now", watch_unit()):
        raise ValueError("user_service_failed")
    return True


# The programs beside the releases and their source in a release.
PROGRAMS = (("recovery.py", "scripts/release.py"), ("supervise.py", "scripts/supervise.py"))


def checksum(data):
    return hashlib.sha256(data).hexdigest()


def inventory(root):
    """The digest of a release tree, computed as the installer does. A link anywhere refuses the release."""
    rows = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("link_in_release")
        if path.is_file():
            rows[str(path.relative_to(root))] = [checksum(path.read_bytes()), bool(path.stat().st_mode & 0o111)]
    return checksum(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode())


def known(prefix, name, source, data, seen):
    """Whether a copy beside the releases came from a release or from this program, so replacing it loses no edit."""
    digest = checksum(data)
    if digest == seen.get("programs", {}).get(name):
        return True
    for release in (prefix / "versions").iterdir():
        try:
            if not (release / source).is_symlink() and checksum((release / source).read_bytes()) == digest:
                return True
        except OSError:
            pass
    return False


def refresh(prefix, install, seen, window, installer_only=False):
    """Place the installer and supervisor of the healthy running release beside the releases. Return what changed.

    Both copies come from a release tree that still matches its signed inventory, both are checked before either is
    written, and an edited copy is never replaced. Each step can be repeated, so an interrupted refresh finishes on the
    next check. Never from a release that a rollback left pinned, and never a supervisor that failed to start here."""
    active = install.get("active")
    if not active or active != install.get("healthy") or install.get("pinned") or install.get("switch"):
        return []
    refused = set(seen.get("supervisor", {}).get("refused", []))
    root = prefix / "versions" / active
    planned = []
    for name, source in PROGRAMS:
        if installer_only and name == "supervise.py":
            continue
        new, old = root / source, prefix / name
        data = new.read_bytes() if new.is_file() and not new.is_symlink() else None
        if old.is_symlink() or old.exists() and not old.is_file():
            raise Held("programs_edited")  # Someone chose another copy or file for it. Keep their choice.
        current = old.read_bytes() if old.is_file() else None
        if name == "supervise.py" and current is not None and checksum(current) in refused:
            # Do not save a refused copy as the next release's fallback.
            raise Held("supervisor_changed")
        if data is None or data == current or checksum(data) in refused:
            continue
        try:
            compile(data, str(old), "exec")
        except (SyntaxError, ValueError):
            raise Held("release_drift") from None
        if current is not None and not known(prefix, name, source, current, seen):
            raise Held("programs_edited")
        planned.append((name, data, current))
    if not planned:
        return []
    try:
        signed = not root.is_symlink() and inventory(root) == install["versions"][active]["files"]
    except (OSError, ValueError, KeyError, TypeError):
        signed = False
    if not signed:
        raise Held("release_drift")
    window.check()
    for name, data, _ in planned:
        write(prefix / (name + ".next"), data)
    for name, data, current in planned:
        window.check()
        if current is not None:
            write(prefix / (name + ".previous"), current)
            if name == "supervise.py":
                intend(prefix, seen, active, checksum(data), checksum(current))
        (prefix / (name + ".next")).replace(prefix / name)
        seen.setdefault("programs", {})[name] = checksum(data)
    record(prefix, seen)
    return [name for name, _, _ in planned]


def started(pid):
    """When a process started, in seconds since the epoch, or None."""
    try:
        ticks = int((PROC / pid / "stat").read_text().rpartition(")")[2].split()[19])
        boot = next(int(line.split()[1]) for line in (PROC / "stat").read_text().splitlines()
                    if line.startswith("btime "))
        return boot + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def main_process():
    pid = systemctl("show", "-p", "MainPID", "--value", controller_unit().name) or ""
    if pid.isdigit() and int(pid) > 0:
        since = started(pid)
        if since is not None:
            return pid, since


def placed(copy):
    # The staged file can predate the process. On Linux a rename changes ctime but keeps mtime.
    info = copy.stat()
    return max(info.st_ctime, info.st_mtime)


def supervisor(prefix, process=None):
    """Whether the supervisor process that runs now loaded the copy beside the releases.

    A newer supervisor names its code, process and start. An older one cannot, so it counts only if it started after
    the copy was placed. A marker or PID alone can be left over from a process that has ended."""
    try:
        process = process or main_process()
        if not process:
            return False
        pid, since = process
        copy = prefix / "supervise.py"
        marker = json.loads((prefix / ".supervisor.json").read_bytes()) if (prefix / ".supervisor.json").is_file() \
            else {}
        if marker.get("pid") == int(pid) and marker.get("started") == round(since, 2):
            return marker.get("sha256") == checksum(copy.read_bytes())
        return since > placed(copy)
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def confirmed(prefix, active, limit=300, steady=None):
    """The supervisor runs the copy beside the releases and serves the active release, in the same process at two
    checks some time apart. One that started and then ended, or restarts again and again, does not count."""
    deadline, first, steady = time.monotonic() + limit, None, STEADY if steady is None else steady
    while time.monotonic() <= deadline:
        process = main_process()
        if (process and supervisor(prefix, process) and serving(prefix, process[0]) == active
                and main_process() == process):
            if first and first[0] == process and time.monotonic() - first[1] >= steady:
                return True
            if not first or first[0] != process:
                first = (process, time.monotonic())
        else:
            first = None
        time.sleep(5)
    return False


def idle(prefix):
    """Whether the controller says that nothing runs. Any missing answer means no."""
    attempts, suites = (ask(prefix, "list", "--kind", kind) for kind in ("attempt", "suite"))
    return not (any(x.get("state") == "active" for x in attempts)
                or any(x.get("state") == "running" and x.get("expires", 0) > time.time() for x in suites)
                or occupied(prefix))


def held_for_restart(prefix, seen):
    """Pause new work and see the pause take effect. Unlike an update, a restart of the same release repairs nothing,
    so a controller that does not answer is never treated as quiet here. A pause made by someone else is kept."""
    instance = ask(prefix, *INSTANCE)
    if not instance["paused"]:
        seen["paused"] = instance["rev"] + 1
        record(prefix, seen)
        try:
            ask(prefix, *pausing(instance["rev"]))
        except Refused:
            del seen["paused"]
            record(prefix, seen)
            return False
    instance = ask(prefix, *INSTANCE)
    return instance["rev"] if instance["paused"] and instance["rev"] == seen.get("paused", instance["rev"]) else None


def still_held(prefix, rev):
    """The pause seen before is still the latest change. Read again right before an effect."""
    instance = ask(prefix, *INSTANCE)
    return instance["paused"] and instance["rev"] == rev


def supervisor_copy(path):
    if path.is_symlink() or not path.is_file():
        raise Held("programs_edited")
    return path.read_bytes()


def stopped(prefix):
    """A failed unit with no process can take its previous program even when there is no controller to ask."""
    unit = controller_unit().name
    return (systemctl("show", "-p", "ActiveState", "--value", unit) == "failed"
            and systemctl("show", "-p", "MainPID", "--value", unit) == "0" and not requests(prefix))


def fallback(prefix, seen):
    state = seen["supervisor"]
    if state.get("phase") == "restart" and state["starting"] != state["previous"]:
        state["refused"] = sorted(set(state.get("refused", [])) | {state["starting"]})
    state["phase"] = "fallback"
    record(prefix, seen)


def intend(prefix, seen, active, target, previous):
    state = seen.setdefault("supervisor", {})
    state.update(starting=target, previous=previous, release=active, phase="place", at=int(time.time()))
    record(prefix, seen)


def completed(prefix, seen, ok):
    state = seen["supervisor"]
    target, phase = state.pop("starting"), state.pop("phase", None)
    if not ok:
        state["failed"] = dict(sha256=state["previous"], at=int(time.time()))
    record(prefix, seen)
    if not ok:
        raise Held("supervisor_failed")
    if phase == "fallback" and target != state["previous"]:
        if target in state.get("refused", []):
            raise Held("supervisor_refused")
        return "waiting"  # The prior unit failed before this copy was tried.
    return "current"


def restart_action(prefix, install, revision, restoring):
    failed = restoring and stopped(prefix)
    try:
        if not failed and (revision is None or not idle(prefix) or not still_held(prefix, revision)):
            return None
    except FAILED:
        return None
    if not settings(prefix)["enabled"] or load(prefix / "install.json", {}) != install:
        return None
    # Starting a failed unit must not stop a process that has just come back.
    return ("start", "--job-mode=fail") if failed else ("restart",)


def renew(prefix, seen, install, window):
    """Keep the intended supervisor, previous bytes and refusal across interrupted restarts."""
    window.check()
    state = seen.get("supervisor", {})
    backup, copy = prefix / "supervise.py.previous", prefix / "supervise.py"
    active, name = install["active"], controller_unit().name
    pending = state.get("starting")
    if pending and state.get("release") != active:
        # A repair or rollback superseded the old restart. Never replay it against another installation.
        raise Held("supervisor_changed")
    if (pending and state.get("phase") == "place" and pending != state.get("previous")
            and checksum(supervisor_copy(copy)) == state.get("previous")
            and checksum(supervisor_copy(backup)) == state["previous"]
            and checksum(supervisor_copy(prefix / "supervise.py.next")) == pending):
        # The recorded placement stopped before the atomic rename. Verify the source again.
        state["interrupted"] = state.pop("starting")
        pending = None
    if not pending:
        refresh(prefix, install, seen, window)
        state = seen.get("supervisor", {})
        pending = state.get("starting")
        if not pending and (not backup.is_file() or supervisor(prefix)):
            return "current"
    if install.get("healthy") != active or install.get("pinned"):
        raise Held("supervisor_changed")
    current = checksum(supervisor_copy(copy))
    previous = checksum(supervisor_copy(backup))
    restoring = bool(pending and state.get("phase") == "fallback")
    if previous in state.get("refused", []):
        raise Held("programs_edited")
    if pending:
        if previous != state["previous"] or not (current == pending or restoring and current == previous):
            raise Held("programs_edited")
        # The check can die with the restart, before recording the failed unit.
        # A missing answer alone never establishes this.
        if not restoring and stopped(prefix):
            fallback(prefix, seen)
            restoring = True
        if (not restoring or current == previous) and supervisor(prefix):
            # An interrupted restart may have succeeded. Require the same steady readback as the first run.
            if not confirmed(prefix, active):
                return "waiting"
            if checksum(supervisor_copy(copy)) != current or load(prefix / "install.json", {}) != install:
                raise Held("supervisor_changed")
            return completed(prefix, seen, True)
    failed = state.get("failed", {})
    cooling = failed.get("sha256") if failed.get("at", 0) > time.time() - RETRY else None
    if cooling == (previous if restoring else current):
        raise Held("supervisor_failed")
    rev = None
    if not (restoring and stopped(prefix)):
        try:
            if not idle(prefix):
                return "waiting"
            window.check()
            rev = held_for_restart(prefix, seen)
        except FAILED:
            return "waiting"
        if rev is None:
            return "waiting"
    if not pending:
        intend(prefix, seen, active, current, previous)
        state = seen["supervisor"]
    while True:
        if restoring and cooling == previous:
            raise Held("supervisor_failed")
        if not restoring or current == previous:
            # Linux rounds boot time down to seconds and process start to ticks. Give even a
            # markerless supervisor a strictly later start, then run all dispatch guards.
            age = time.time() - placed(copy)
            if age < 0:
                return "waiting"
            gap = 1 + 1 / os.sysconf("SC_CLK_TCK") - age
            if gap > 0:
                time.sleep(gap)
        fresh = not restoring and state.get("phase") != "restart"
        if fresh:
            state["phase"] = "restart"
            record(prefix, seen)
        action = None
        try:
            allowed = restart_action(prefix, install, rev, restoring)
            if not allowed:
                return "waiting"
            prior = supervisor_copy(backup)
            if checksum(supervisor_copy(copy)) != current or checksum(prior) != previous:
                raise Held("programs_edited")
            if not restoring:
                window.check()
            action = allowed
        finally:
            if fresh and not action:
                # The final guards prevented dispatch. Do not blame a subsequent failure on this copy.
                state["phase"] = "place"
                record(prefix, seen)
        if restoring and current != previous:
            write(copy, prior)
            current = seen.setdefault("programs", {})["supervise.py"] = previous
            record(prefix, seen)
            continue  # Recheck activity, the pause and both files after replacement.
        systemctl(*action, name)
        ok = confirmed(prefix, active)
        if ok or restoring or current == previous:
            break
        # Refuse the failed bytes before replacing them or attempting another restart.
        fallback(prefix, seen)
        restoring = True
    if checksum(supervisor_copy(copy)) != current or load(prefix / "install.json", {}) != install:
        raise Held("supervisor_changed")
    return completed(prefix, seen, ok)


def withdraw():
    # An update already being installed finishes. Stopping it halfway would only add a recovery.
    for name in (watch_unit(), unit()):
        if (folder() / name).exists() and not systemctl("disable", "--now", name):
            raise ValueError("user_service_failed")


class Secure(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, url):
        if not url.startswith("https://"):
            raise OSError("insecure redirect")
        return super().redirect_request(request, file, code, message, headers, url)


class Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, url):
        return None  # Read where it points without following it.


def latest_tag():
    """Name the release GitHub calls latest, from one small request that downloads nothing."""
    try:
        with urllib.request.build_opener(Stay).open(RELEASES + "latest", timeout=20) as reply:
            reply.read(LOOK)
            return None
    except urllib.error.HTTPError as e:
        location = e.headers.get("Location", "") if e.code in (301, 302, 303, 307, 308) else ""
        e.close()
    if location.startswith("/"):
        location = "https://github.com" + location
    tag = location.rsplit("/", 1)[-1]
    if location == RELEASES + "tag/" + tag and re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        return tag
    return None


def watch(prefix):
    """Start the full check once for each new latest release instead of waiting up to 20 minutes for it."""
    if not settings(prefix)["enabled"]:
        return dict(started=False)
    note = prefix / ".watched.json"
    try:
        row = dict(load(note, {}))
    except (ValueError, TypeError):
        row = {}
    seen = history(prefix)
    deferred = seen.get("deferred")
    retry = deferred.get("id") if isinstance(deferred, dict) else None
    try:
        tag = latest_tag()
    except (OSError, ValueError):
        tag, result = None, "outage"  # The full check reports outages. A look every minute only records it.
    else:
        if tag and retry and row.get("cleared") != retry:
            result = "cleared"
        elif tag is None or tag[1:] == seen.get("latest") and not retry:
            result = "none" if tag is None else "current"
        elif tag != row.get("started"):
            result = "new"
        # A start that joined a check already under way may end before it saw this tag. Retry once if no
        # check has finished since. After that, a release this factory holds back waits for the normal schedule.
        elif not row.get("retried") and seen.get("checked", 0) <= row.get("started_at", 0):
            result = "unchecked"
        else:
            result = "repeat"
    now = int(time.time())
    row.update(looked=now, latest=tag, result=result)
    if result in ("new", "unchecked", "cleared"):
        if checking():
            row["result"] = "busy"  # Nothing recorded, so the next look tries again once this check ends.
        else:
            # Check before queuing even the first start. A queue decision is not an admission.
            try:
                with Windows(prefix) as check:
                    check.check()
                row.pop("deferred", None)
            except Deferred as e:
                row.update(result="deferred", deferred=dict(e.detail, at=now))
        if row["result"] in ("busy", "deferred"):
            store(note, row)
            return dict(started=False)
        if not systemctl("start", "--no-block", unit("service")):
            row["result"] = "start_failed"
        elif result in ("new", "cleared"):
            row.update(started=tag, started_at=now, retried=False, result="started")
            if retry:
                row["cleared"] = retry
        else:
            row.update(retried=True, result="retried")
    store(note, row)
    return dict(started=row["result"] in ("started", "retried"))


def checking():
    state = systemctl("show", "--property=ActiveState", "--value", unit("service"))
    return state in ("activating", "active", "deactivating", "reloading")


def fetch(url, limit):
    with urllib.request.build_opener(Secure).open(url, timeout=60) as reply:
        data = reply.read(limit + 1)
        if len(data) > limit:
            raise Held("invalid_download")
        if reply.length:
            raise OSError("incomplete download")
        return reply.geturl(), data


def verify(install, meta, signature):
    """Check the manifest against the keys this factory already trusts before acting on what it says."""
    m = json.loads(meta)
    key = m.get("signer")
    if key not in install["keys"] or key in install["revoked"]:
        raise Held("untrusted_signer")
    with tempfile.TemporaryDirectory() as tmp:
        files = {name: Path(tmp) / name for name in ("key", "meta", "sig")}
        for name, data in (("key", install["keys"][key].encode()), ("meta", meta), ("sig", signature)):
            files[name].write_bytes(data)
        if subprocess.run(["openssl", "pkeyutl", "-verify", "-rawin", "-pubin", "-inkey", files["key"], "-in",
                           files["meta"], "-sigfile", files["sig"]], capture_output=True, timeout=60).returncode:
            raise Held("untrusted_signer")
    if not re.fullmatch("[a-f0-9]{64}", str(m["sha256"])):
        raise Held("untrusted_signer")
    return m


def ask(prefix, *args, timeout=90):
    before = requests(prefix)
    try:
        p = subprocess.run([prefix / "current/bin/millwright", *args], capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        # The controller still works on the question that this program gave up on. That must not count as work.
        ABANDONED.update(requests(prefix) - before)
        raise
    data = json.loads(p.stdout)
    if not data["ok"]:
        # Any other failure leaves open what happened, for example while another operation holds the records.
        raise (Refused if data.get("reason") == "stale_revision" else ValueError)(data.get("reason"))
    result = data["result"]
    if args == INSTANCE and (not isinstance(result, dict) or type(result.get("paused")) is not bool
                             or type(result.get("rev")) is not int or result["rev"] < 1):
        raise ValueError("invalid_instance")
    return result


def reach(prefix, seen, *args, default=None):
    """Ask before an update. Hold while the answer is unknown, but not forever, so a broken controller gets a fix.

    Each question has its own clock, and an answer to it ends that clock. So a busy controller that misses one answer
    now and then never counts as broken, and one that answers everything except a single question does."""
    # Preserve the existing silence clock across an upgrade from a full status read.
    question = "status" if args == INSTANCE else args[2] if args[0] == "list" else args[0]
    asked, silent, answered = seen.setdefault("asked", {}), seen.setdefault("silent", {}), True
    try:
        return ask(prefix, *args)
    except Refused:  # That is an answer too.
        raise
    except FAILED:
        now, answered = int(time.time()), False
        # A controller that has answered nothing in this check has been silent since the first missed answer.
        since = silent.setdefault(question, now if any(asked.values()) else min(silent.values(), default=now))
        asked.setdefault(question, False)
        if since > now - SILENCE:
            raise Held("controller_silent") from None
        return default
    finally:
        if answered:
            asked[question] = True
            silent.pop(question, None)


def serving(prefix, pid=None):
    """The release the supervisor is running now. It can differ from the installed one until work has finished."""
    if pid is None:
        pid = systemctl("show", "-p", "MainPID", "--value", controller_unit().name) or ""
    try:
        for child in Path(f"/proc/{int(pid)}/task/{int(pid)}/children").read_text().split():
            found = re.fullmatch(re.escape(str(prefix)) + "/versions/([a-f0-9]{64})/bin/millwright",
                                 os.readlink(f"/proc/{child}/exe"))
            if found:
                return found[1]
    except (OSError, ValueError):
        pass
    return None


def requests(prefix):
    """The requests and recovery drills of this installation that are running now."""
    program = re.compile(re.escape(str(prefix)) + "/(current|versions/[a-f0-9]{64})/"
                         "(engine/controller|scripts/rehearse)[.]py")
    found = set()
    for process in PROC.glob("[0-9]*"):
        try:
            if any(program.fullmatch(x) for x in (process / "cmdline").read_text(errors="replace").split("\0")):
                started = int((process / "stat").read_text().rpartition(")")[2].split()[19]) / os.sysconf("SC_CLK_TCK")
                if float((PROC / "uptime").read_text().split()[0]) - started < LONGEST:  # An older one hangs.
                    found.add((process.name, started))
        except (OSError, ValueError, IndexError):
            pass  # It has just ended.
    return found


def occupied(prefix):
    """Whether a backup, a recovery drill or another long request is running. Switching would cut it off.

    A tick or a question ends within seconds, so only what is still there after a while counts."""
    left = requests(prefix) - ABANDONED
    for _ in range(10):
        if not left:
            break
        time.sleep(2)
        left &= requests(prefix)
    return bool(left)


def busy(prefix, seen):
    """Whether work is running."""
    attempts, suites = (reach(prefix, seen, "list", "--kind", kind, default=[]) for kind in ("attempt", "suite"))
    return (any(x.get("state") == "active" for x in attempts)
            or any(x.get("state") == "running" and x.get("expires", 0) > time.time() for x in suites)
            # The requests of a controller that answers nothing hang as well. They must not keep the repair away, and
            # neither may requests that follow each other without end.
            or any(seen["asked"].values()) and seen.get("behind", time.time()) > time.time() - PATIENCE - LONGEST
            and occupied(prefix))


def quiet(prefix, seen, limit, window):
    """Wait until no work is running. Not knowing counts as running."""
    deadline = time.monotonic() + limit
    while True:
        window.check()
        try:
            if not busy(prefix, seen):
                return True
        except Held:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(10)


def pausing(rev):
    """One pause per revision. Repeating the request returns its first result and changes nothing."""
    return ("pause", "--expected", str(rev), "--reason", "maintenance", "--request", f"update-pause-{rev}")


def made(prefix, rev):
    """Whether an update, and not a person, made the pause that produced this revision."""
    try:
        return ask(prefix, *pausing(rev - 1))["rev"] == rev
    except Refused:
        return False


def pause(prefix, seen):
    """Stop new work, unless the operator already did. Return False if the factory changed at that moment."""
    instance = reach(prefix, seen, *INSTANCE)
    if instance is not None and not instance["paused"]:
        seen["paused"] = instance["rev"] + 1
        record(prefix, seen)
        try:
            reach(prefix, seen, *pausing(instance["rev"]))
        except Refused:
            del seen["paused"]
            record(prefix, seen)
            return False
    return True


def resume(prefix, seen):
    """End our own pause. Return False if someone changed the factory in the meantime and must decide."""
    if "paused" not in seen:
        return True
    instance = ask(prefix, *INSTANCE)
    if not instance["paused"] and seen["paused"] == instance["rev"] + 1:
        # The pause got no answer and could still arrive. Repeating it settles that, because the late copy then
        # only gets the first result.
        try:
            if made(prefix, seen["paused"]):
                instance = dict(rev=seen["paused"], paused=True)
        except FAILED:
            return True  # Nothing is paused yet. The note stays for the next check.
    if instance["paused"]:
        if made(prefix, instance["rev"]):
            ask(prefix, "resume", "--expected", str(instance["rev"]))
        elif seen["paused"] and seen["paused"] < instance["rev"] and made(prefix, seen["paused"]):
            return False
    del seen["paused"]
    record(prefix, seen)
    return True


def owes(seen, active):
    """Whether an update or a rollback still has something to finish."""
    return "paused" in seen or "qualify" in seen or seen.get("workers", active) != active


def qualify(prefix, seen, active, window):
    """Check each worker on the release that runs now, as an upgrade by hand does. Autonomous work waits for it.

    The same applies after a rollback. A check on the newer release does not count on the older one."""
    if seen.get("workers") == active and "qualify" not in seen:
        return True
    if ask(prefix, *INSTANCE)["paused"]:
        return True
    now = int(time.time())
    workers = {w["id"]: w for w in ask(prefix, "list", "--kind", "worker") if w["enabled"]}
    # A worker that was changed or enrolled again since then is a new decision for its owner.
    known = {name: [w.get("generation"), w.get("remote")] for name, w in workers.items()}
    owed = seen.get("qualify", {})
    left = {name: old for name, old in owed.get("workers", {}).items() if known.get(name) == old["worker"]}
    if owed.get("release") != active:
        left = {name: dict(worker=known[name], fingerprint=w.get("fingerprint"), since=now, tries=0, at=0)
                for name, w in sorted(workers.items()) if name in left or w.get("qualified")}
    # A new fingerprint on a qualified worker means that someone has done it by hand.
    left = {name: old for name, old in left.items()
            if not (workers[name].get("qualified") and workers[name].get("fingerprint") != old["fingerprint"])}
    seen["qualify"] = dict(release=active, workers=left)
    passed = True
    for name, old in list(left.items()):  # One that fails or is busy must not keep the others waiting.
        recent = old["at"] > now - RETRY
        if recent and old["tries"] > 1:
            passed = False
            continue
        if window is not None:
            window.check()
        old.update(at=now, tries=old["tries"] + 1 if recent else 1)
        record(prefix, seen)
        try:
            ask(prefix, "commission", "--worker", name, timeout=900)
            del left[name]
        except FAILED as e:
            if str(e) == "ineligible" and old["since"] > now - RETRY:
                old["tries"] -= 1  # Other work has the worker's place. That says nothing about the release.
                continue
            print(name, type(e).__name__, str(e)[:500], file=sys.stderr)
            passed = False
    if not left:
        del seen["qualify"]
        seen["workers"] = active
    record(prefix, seen)
    return passed


def protected(prefix, seen):
    """A factory with backups needs a current one first. One without them is reported by its own check."""
    rows = reach(prefix, seen, "list", "--kind", "backup", default=[])
    return not rows or max(x["updated"] for x in rows) > time.time() - BACKUP_AGE


def place(install):
    return [install.get(key) for key in ("active", "previous")]


def released(prefix, install, seen):
    """Whether the operator turned updates on again after exactly this rollback. A later one holds again."""
    choice = settings(prefix)
    if "after" in choice and choice["after"] != place(install):
        seen["spent"] = choice["at"]
    return "after" in choice and choice["at"] != seen.get("spent")


def newest(install, seen):
    """Look up the newest release. Return its address, manifest and signature after checking who signed it."""
    asset = f"linux-{platform.machine()}-stable"
    # Name one release for all downloads, so a publication between them cannot mix two.
    page, _ = fetch(RELEASES + "latest", 1 << 24)
    tag = page.rsplit("/", 1)[-1]
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise Held("no_release_found")
    base = RELEASES + "download/" + tag + "/"
    meta, signature = fetch(base + asset + ".json", 16384)[1], fetch(base + asset + ".sig", 256)[1]
    m = verify(install, meta, signature)
    seen["latest"] = tag[1:]
    return base, m, meta, signature


def tried(seen, digest):
    """Count installations of this release within a day. A refusal counts as two, so only a cut-off one is repeated."""
    last = seen.get("refused", {})
    return last["tries"] if last.get("release") == digest and last["at"] > time.time() - RETRY else 0


def refusal(output):
    """Why the installer kept the running release. Empty for an installer that does not say so yet."""
    try:
        why = json.loads(output)["held"]
        return {k: why[k][:600] for k in ("cause", "detail", "next")}
    except (KeyError, TypeError, ValueError):
        return {}


def judge(prefix, install, m, seen, *, on_hold=False):
    """Return whether this factory should take the release. Raise Held when it should and may not."""
    digest, failure = m["sha256"], install.get("failure", {})
    if failure.get("release") == install["active"]:
        # It was installed again and works, so the old record no longer explains a rollback.
        seen["survived"] = failure["when"]
    failed = failure.get("release") if failure.get("when") != seen.get("survived") else None
    mine = install["versions"].get(install["active"], {}).get("sequence", 0)
    if digest == install["active"] or m["sequence"] < mine:
        return False
    if digest == failed:
        raise Held("release_failed_here")
    if m["sequence"] < install["sequence"]:
        raise Held("release_withdrawn")
    if m["expires"] <= time.time():
        raise Held("expired_release")
    if install.get("pinned") and install.get("previous") != failed and not released(prefix, install, seen):
        raise Held("pinned_by_rollback")
    if tried(seen, digest) > 1:
        raise Held("release_refused")
    if on_hold:
        return False
    if shutil.disk_usage(prefix).free < FREE:
        raise Held("disk_low")
    if not protected(prefix, seen):
        raise Held("backup_overdue")
    return True


def settle(prefix, digest, limit=300):
    """Wait until the supervisor runs this release, so that new work starts on it."""
    deadline = time.monotonic() + limit
    while serving(prefix) != digest:
        if time.monotonic() > deadline:
            return False
        time.sleep(5)
    return True


def registered_supervisor(prefix, install, prior):
    for digest, info in install["versions"].items():
        if not re.fullmatch("[a-f0-9]{64}", digest) or not info.get("files"):
            continue
        root = prefix / "versions" / digest
        try:
            if (not root.is_symlink() and supervisor_copy(root / "scripts/supervise.py") == prior
                    and inventory(root) == info["files"]):
                return True
        except (OSError, Held, ValueError):
            continue
    return False


def before_repair(prefix, seen, install):
    """An eligible repair can supersede an unconfirmed restart after the ordinary drain.

    Keep the previous program for the switch. Never promote an unconfirmed copy to a fallback or infer failure.
    """
    state = seen["supervisor"]
    current, prior = prefix / "supervise.py", supervisor_copy(prefix / "supervise.py.previous")
    previous = checksum(prior)
    digest = checksum(supervisor_copy(current))
    if digest != previous and (state.get("release") != install["active"] or install.get("pinned")):
        raise Held("supervisor_changed")
    if previous in state.get("refused", []) or digest not in (state["starting"], previous):
        raise Held("programs_edited")
    if "previous" not in state:
        # An older intent cannot authorize a replacement. Only accept a known copy already restored by the owner.
        if digest != previous or previous == state["starting"] or not registered_supervisor(prefix, install, prior):
            raise Held("programs_edited")
    elif previous != state["previous"]:
        raise Held("programs_edited")
    if digest != previous:
        write(current, prior)
    seen.setdefault("programs", {})["supervise.py"] = previous
    state["interrupted"] = state.pop("starting")
    state.pop("phase", None)
    record(prefix, seen)


def update_wait(prefix, seen, install, target):
    """Preserve elapsed waiting through one inconsistent reply. Memory never authorizes a download."""
    now = int(time.time())
    decision = dict(installation=place(install), choice=settings(prefix).get("at"))
    previous = seen.pop("waiting_for", None)
    gap = seen.pop("interruption", None)
    # A hold can start and end entirely during a feed outage. Never charge that time to running work.
    choice = eligibility(prefix)
    if choice["revision"] is not None:
        decision["eligibility"] = [choice["revision"], choice["ended"]]
        if not previous or previous["decision"].get("eligibility") != decision["eligibility"]:
            seen.pop("behind", None)
    if target is None:
        since = seen.pop("behind", None)
        if previous and previous["decision"] == decision and since is not None and since <= now:
            seen["interruption"] = dict(wait=previous, at=now, elapsed=now - since)
        return
    # While behind, another eligible release or a failed check does not restart the clock.
    wait = seen["waiting_for"] = dict(decision=decision, release=target)
    if gap and gap["wait"] == wait and 0 <= now - gap["at"] <= RETURN_WINDOW:
        seen["behind"] = now - gap["elapsed"]
    return seen.setdefault("behind", now)


def advance(prefix, seen, window, lock):
    """Bring this factory to the newest release. Return what happened, or raise Held."""
    install = load(prefix / "install.json", {})
    if install.get("switch"):
        raise Held("switch_in_progress")
    if serving(prefix) not in (None, install["active"]):
        return "switching"
    check_condition(prefix)
    # Restore a known-good program before a feed outage or another release can
    # strand a refused one on disk. The feed still gets its own check and result.
    state = seen.get("supervisor", {})
    local = None
    if state.get("starting") and (state.get("phase") == "fallback" or stopped(prefix)):
        try:
            local = renew(prefix, seen, install, window)
        except Held as e:
            local = e
    released(prefix, install, seen)
    base, m, meta, signature = newest(install, seen)
    on_hold = declined(prefix, seen, install, m)
    eligible = judge(prefix, install, m, seen, on_hold=on_hold)
    if on_hold and not state.get("starting"):
        if isinstance(local, Held):
            raise local
        return "waiting"
    if not eligible or (local and checksum(supervisor_copy(prefix / "supervise.py")) in state.get("refused", [])):
        if isinstance(local, Held):
            raise local
        if local:
            return local
        update_wait(prefix, seen, install, None)
        return renew(prefix, seen, install, window)
    digest = m["sha256"]
    since = update_wait(prefix, seen, install, digest)
    patient = since > time.time() - PATIENCE
    if patient and busy(prefix, seen):
        return "waiting"
    package = fetch(base + digest + ".tar.gz", LIMIT)[1]
    if hashlib.sha256(package).hexdigest() != digest:
        raise OSError("incomplete download")
    # A choice during a slow download need not cause even a momentary pause.
    if declined(prefix, seen, install, m):
        return "waiting"
    window.check()
    if not pause(prefix, seen):
        return "waiting"
    if not quiet(prefix, seen, 0 if patient else DRAIN, window):
        window.check()
        return "waiting" if patient else "draining"
    # The operator can have turned updates off or rolled back during the download.
    if not settings(prefix)["enabled"]:
        return "off"
    if load(prefix / "install.json", {}) != install:
        return "waiting"
    if declined(prefix, seen, install, m):
        return "waiting"
    window.check()
    if state.get("starting"):
        before_repair(prefix, seen, install)
    else:
        try:
            refresh(prefix, install, seen, window, installer_only=True)
        except (Held, OSError, ValueError) as e:
            print("programs kept:", e, file=sys.stderr)  # The installed copies still install the release.
    with tempfile.TemporaryDirectory(dir=prefix, prefix="update-") as tmp:
        feed = Path(tmp)
        for name, data in (("stable.json", meta), ("stable.sig", signature), (digest + ".tar.gz", package)):
            (feed / name).write_bytes(data)
        seen.setdefault("workers", "")
        options, fds = window.installer()
        if options and b"# millwright-update-windows-v1" not in (prefix / "recovery.py").read_bytes().splitlines():
            raise Held("programs_edited")
        # An operator request after admission stays pending through the installer and settlement.
        if declined(prefix, seen, install, m):
            return "waiting"
        previous = seen.get("refused")
        # Record the attempt first. A release that hangs the installer must not be tried again every few minutes.
        seen["refused"] = dict(release=digest, at=int(time.time()), tries=tried(seen, digest) + 1)
        record(prefix, seen)
        done = subprocess.run([sys.executable, "-IB", prefix / "recovery.py", "install", "--prefix", prefix,
                               "--feed", feed, *options], capture_output=True, timeout=2000,
                              pass_fds=(*fds, lock.fileno()))
        if options and done.returncode == 75 and done.stdout == b"window closed\n":
            current = load(prefix / "install.json", {})
            if (current.get("active") == current.get("healthy") == install["active"] and not current.get("switch")
                    and current.get("desired") == current.get("installed") == digest
                    and current.get("sequence") == m["sequence"]
                    and (prefix / "current").resolve() == prefix / "versions" / install["active"]):
                # An explicit refusal to switch is not a failed installation. An uncertain exit still counts.
                del seen["refused"]
                if previous is not None:
                    seen["refused"] = previous
                raise Deferred("window_closed")
    if done.returncode or load(prefix / "install.json", {}).get("active") != digest:
        sys.stderr.write(done.stderr.decode(errors="replace")[-2000:])
        why = refusal(done.stdout)
        if why:
            seen["refused"]["why"] = why
        # A check that was cut off says nothing about the release. It gets its second attempt at the next check.
        if why.get("cause") != "practice_check_cut_off":
            seen["refused"]["tries"] = 2
        raise Held("release_refused")
    del seen["refused"]
    seen["updated"] = dict(version=seen["latest"], at=int(time.time()), release=digest, previous=install["active"])
    released(prefix, load(prefix / "install.json", {}), seen)
    if not settle(prefix, digest):
        return "switching"
    seen.pop("behind", None)
    seen.pop("waiting_for", None)
    return "updated"


def prune(prefix):
    """Remove copies of releases that nothing refers to.

    An unused copy goes after KEEP, or sooner once SPARE newer unused copies exist, so frequent
    releases do not keep adding copies until the age limit. Copies in use are never removed, and
    cleanup stops if the supervisor can no longer confirm the same running release."""
    with (prefix / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        install = load(prefix / "install.json", {})
        if not install.get("active") or install.get("switch"):
            return
        running = serving(prefix)
        if running is None:
            return
        used = {install.get(key) for key in ("active", "healthy", "previous", "desired", "installed", "validated")}
        used.add(running)
        unused = []
        for old in (prefix / "versions").iterdir():
            if re.fullmatch("[a-f0-9]{64}", old.name) and old.name not in used:
                info = old.lstat()
                if stat.S_ISDIR(info.st_mode):  # A stray file or link never displaces a real copy.
                    unused.append((info.st_mtime, old.name, old))
        unused.sort(reverse=True)
        for rank, (mtime, _, old) in enumerate(unused):
            if rank >= SPARE or mtime < time.time() - KEEP:
                if serving(prefix) != running:
                    return
                shutil.rmtree(old, ignore_errors=True)


def run(prefix):
    with (prefix / ".updates.lock").open("a") as lock, Windows(prefix) as window:
        fcntl.flock(lock, fcntl.LOCK_EX)
        seen = dict(history(prefix), asked={})
        ABANDONED.clear()
        ABANDONED.update(map(tuple, seen.get("abandoned", [])))
        for left in prefix.glob("update-*"):  # From a run that was killed.
            shutil.rmtree(left, ignore_errors=True)
        enabled = settings(prefix)["enabled"]
        try:
            if enabled:
                # Do not occupy a priority job's lock through a slow download.
                with Windows(prefix) as initial:
                    initial.check()
                    window.revision = initial.revision
            delayed = seen.pop("deferred", None)
            try:
                result = dict(state=advance(prefix, seen, window, lock) if enabled else "off", reason="")
            except Deferred:
                raise
            except Held as e:
                result = dict(state="held", reason=str(e))
            except Exception as e:  # An unexpected failure must show instead of an old good result.
                print(type(e).__name__, str(e)[:500], file=sys.stderr)
                result = dict(state="held", reason="check_failed")
            if enabled and not window.admitted:
                window.check()
            if isinstance(delayed, dict):
                seen["last_deferral"] = dict(delayed, cleared=int(time.time()))
            # Only checks that miss the same answer one after another show a broken controller.
            asked = seen.pop("asked", {})
            seen["silent"] = {q: since for q, since in seen.get("silent", {}).items() if q in asked}
            # A passive hold creates no work. An earlier update or rollback must still finish its own.
            try:
                held = holding(eligibility(prefix))
            except FAILED:
                held = True
            work = not held or owes(seen, load(prefix / "install.json", {}).get("active"))
            finish(prefix, seen, result, work=work, window=window)
        except Deferred as e:
            seen.pop("asked", None)
            seen["deferred"] = dict(e.detail, at=int(time.time()), id=os.urandom(16).hex())
            if window.admitted and "paused" in seen:
                try:
                    if not resume(prefix, seen):
                        seen.update(state="held", reason="paused_during_update")
                except FAILED:
                    seen.update(state="held", reason="still_paused")
            record(prefix, seen)
            return dict(state="held", reason="update_window", deferred=seen["deferred"])
        if result["state"] == "current":
            prune(prefix)
        return result


def finish(prefix, seen, result, work=False, window=None):
    """Let work start again unless this update still needs the pause, and record the outcome."""
    active = load(prefix / "install.json", {}).get("active")
    switching = serving(prefix) not in (None, active)
    if not switching and not (result["state"] == "draining" and settings(prefix)["enabled"]):
        try:
            if not resume(prefix, seen):
                result.update(state="held", reason="paused_during_update")
            elif work and not qualify(prefix, seen, active, window):
                result.update(state="held", reason="worker_unqualified")
        except FAILED as e:
            print(type(e).__name__, str(e)[:500], file=sys.stderr)
            if owes(seen, active):  # Otherwise the outcome above says more than a question that got no answer.
                result.update(state="held", reason="still_paused" if "paused" in seen else "worker_unqualified")
    if seen.get("updated", {}).get("release") != load(prefix / "install.json", {}).get("active"):
        seen.pop("updated", None)
        if result["state"] == "updated":  # The supervisor has already gone back.
            result.update(state="held", reason="release_failed_here")
    if result["reason"] != "check_failed":
        seen["checked"] = int(time.time())
    seen["abandoned"] = sorted(ABANDONED & requests(prefix))
    seen.update(result)
    record(prefix, seen)
    if not settings(prefix)["enabled"] and not owes(seen, active):
        withdraw()  # Until then the timer keeps trying to end the pause and to check the worker.


def report_deferral(prefix, row, seen, look):
    """Discovery can fail independently of local work. Observe admission without starting anything."""
    if not row["enabled"] or "windows" not in row:
        return
    try:
        with Windows(prefix) as window:
            window.check()
    except Deferred as error:
        now = int(time.time())
        # An observation is not an update attempt. Attribute only a matching attempt after the last check.
        attempts = [event["at"] for event in (seen.get("deferred"), look.get("deferred"))
                    if isinstance(event, dict) and type(event.get("at")) is int
                    and seen.get("checked", 0) <= event["at"] <= now
                    and all(event.get(k) == v for k, v in error.detail.items())]
        row["deferred"] = dict(error.detail, observed=now, at=max(attempts, default=None))
        if row["state"] not in ("held", "stopped", "stale", "switching"):
            waiting = error.detail["reason"] in ("reserved", "busy")
            row.update(state="waiting" if waiting else "held", reason="update_window")
    else:
        if "deferred" in seen:
            row["last_deferral"] = seen["deferred"]
            if row["state"] in ("scheduled", "current", "updated"):
                row["state"] = "waiting"


def status(prefix):
    if prefix is None:
        return dict(state="unsupported", enabled=False)
    choice = settings(prefix)
    seen = history(prefix)
    row = dict(observe(prefix, choice, seen), enabled=choice["enabled"])
    decision = hold_readback(prefix)
    if decision.get("revision") or decision["state"] == "pending":
        row["eligibility"] = decision
    if os.path.lexists(prefix / "priority") or seen.get("windows_set"):
        try:
            row["windows"] = windows(prefix)
        except (ValueError, OSError, TypeError):
            row["windows"] = dict(unreadable=True)
            if choice["enabled"] and row["state"] not in ("held", "stopped", "stale", "switching"):
                row.update(state="held", reason="update_window")
        if "last_deferral" in seen:
            row["last_deferral"] = seen["last_deferral"]
        try:
            install = load(prefix / "install.json", {})
            row["activation"] = dict(active=install["active"], healthy=install["healthy"], serving=serving(prefix),
                                     previous=install.get("previous"), pinned=bool(install.get("pinned")),
                                     switching=bool(install.get("switch")), failed=install.get("failure"))
            if load(prefix / "install.json", {}) != install:
                row["activation"] = dict(changed=True)
        except FAILED:
            row["activation"] = dict(unreadable=True)
    look = {}
    if (prefix / ".watched.json").exists():
        try:
            look = dict(load(prefix / ".watched.json", {}))
        except (ValueError, TypeError):
            look = dict(result="unreadable")
        row["watch"] = dict({k: look.get(k) for k in ("looked", "latest", "result", "started", "started_at")},
                            timer=systemctl("is-active", watch_unit()) or "inactive")
        if "windows" in row and isinstance(look.get("looked"), int) and row["watch"]["timer"] == "active":
            row["watch"]["next_look_no_earlier_than"] = look["looked"] + 60
    report_deferral(prefix, row, seen, look)
    if starved := starvation(prefix):
        row["starved"] = starved
    return row


def starvation(prefix, recent=STARVED_RECENT):
    """Since when and for how many failed health checks the supervisor found this host starved of CPU, if recently."""
    try:
        note = json.loads((prefix / ".starved.json").read_bytes())
        if (isinstance(note, dict) and all(type(note.get(k)) is int for k in ("since", "last", "checks"))
                and note["last"] >= time.time() - recent):
            return dict(since=note["since"], last=note["last"], checks=note["checks"])
    except (OSError, ValueError):
        pass
    return None


def observe(prefix, choice, seen):
    if choice.get("unreadable"):
        return dict(state="held", reason="settings_unreadable")
    row = {k: seen[k] for k in ("state", "reason", "latest", "checked", "updated") if k in seen}
    if row.get("reason") == "release_refused" and (why := seen.get("refused", {}).get("why")):
        row["why"] = why
    try:
        install = load(prefix / "install.json", {})
        active = install["active"]
        if version := install["versions"][active].get("version"):
            row["installed"] = version.removeprefix("millwright ")
    except (ValueError, KeyError, TypeError):
        return dict(row, state="held", reason="check_failed")
    if not choice["enabled"]:
        # What an update left behind stays visible, because nothing else would explain it.
        return dict(row, state="held") if owes(seen, active) and row.get("reason") else dict(state="off")
    if not systemctl("is-active", unit()):
        return dict(row, state="stopped")
    # One missed check is normal. A day without one means that new releases no longer arrive.
    copy = prefix / "update.py"
    started = max(choice.get("at", 0), copy.stat().st_mtime if copy.is_file() else 0)
    if max(seen.get("checked", 0), started) < time.time() - RETRY:
        return dict(row, state="stale")
    if row.get("updated", {}).get("release", active) != active:
        gone = row.pop("updated")["release"]
        if row.get("state") in ("updated", "switching", "current"):
            # It went back after the last check.
            if install.get("failure", {}).get("release") == gone:
                return dict(row, state="held", reason="release_failed_here")
            row["state"] = "off"
    if row.get("state", "off") == "off":
        row.pop("state", None)
        return dict(row, state="scheduled")
    if row["state"] != "held":
        if serving(prefix) not in (None, active):
            row["state"] = "switching"
        elif seen.get("paused"):
            row["state"] = "draining"
        if seen.get("behind", time.time()) < time.time() - OVERDUE:
            return dict(row, state="held", reason="update_overdue")
    # Lets the health check tell this pause from one that needs attention.
    return dict(row, pause=seen["paused"]) if seen.get("paused") and row["state"] != "held" else row


def choose(prefix, enabled):
    """Apply the operator's approved choice. Turning updates on also ends the hold of an earlier rollback."""
    if prefix is None:
        raise ValueError("unsupported")
    choice, install = dict(enabled=enabled, at=time.time()), load(prefix / "install.json", {})
    if enabled and install.get("pinned"):
        choice["after"] = place(install)
    store(prefix / "updates.json", choice)
    if enabled:
        ensure(prefix)
    with (prefix / ".updates.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return status(prefix)  # The run in progress reads the choice again before it installs, and cleans up.
        seen = history(prefix)
        if enabled:
            # The next check decides again. An old result would name a problem that this choice can have solved.
            record(prefix, {k: v for k, v in seen.items() if k not in ("state", "reason", "checked")})
        else:
            finish(prefix, seen, dict(state="off", reason=""))
    return status(prefix)


def main(action):
    here = find()
    if action == "status":
        return status(here)
    if here is None and action == "ensure":
        return dict(scheduled=False)  # Every installed controller asks at its start, also outside a managed factory.
    if here is None:
        sys.exit("This is not a managed Linux factory.")
    if action == "windows":
        return windows(here)
    if action == "eligibility":
        return hold_readback(here)
    if action == "set-eligibility":
        data = json.loads(bytes.fromhex(sys.argv[2]))
        return hold_readback(here, set_eligibility(here, data["previous"], data["action"]))
    if action == "set-windows":
        data = json.loads(bytes.fromhex(sys.argv[2]))
        return configure_windows(here, data["previous"], data["jobs"])
    return {"run": run, "watch": watch, "on": lambda p: choose(p, True), "off": lambda p: choose(p, False),
            "ensure": lambda p: dict(scheduled=ensure(p))}[action](here)


if __name__ == "__main__":
    os.umask(0o077)
    print(json.dumps(main(sys.argv[1] if len(sys.argv) > 1 else "ensure")))
