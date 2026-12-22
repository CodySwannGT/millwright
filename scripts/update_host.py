#!/usr/bin/env python3
"""Keep a factory on the newest published Millwright release. Runs as the controller owner from a systemd user timer.

The installer in recovery.py stays the only program that verifies and activates a package. The supervisor switches
the controller and goes back to the last healthy release when the new one fails. This program pauses new work
around both and can always tell its own pause from a person's, so an interrupted update never leaves the factory
paused. It is copied beside them, so it keeps working after a rollback and does not depend on the controller."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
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
MACHINES = ("x86_64",)
PATIENCE = 12 * 3600
OVERDUE = 2 * 86400
SILENCE = 1800
DRAIN = 600
RETRY = 86400
KEEP = 14 * 86400
LONGEST = 2 * 3600
BACKUP_AGE = 26 * 3600
FREE = 2 * 1024**3
LIMIT = 256 * 1024**2
PROC = Path("/proc")
ABANDONED = set()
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
    for kind, text in UNITS.items():
        name, data = unit(kind), text.format(**values).encode()
        if not (folder() / name).is_file() or (folder() / name).read_bytes() != data:
            write(folder() / name, data)
            changed = True
    if changed and not systemctl("daemon-reload"):
        raise ValueError("user_service_failed")
    if not systemctl("enable", "--now", unit()):
        raise ValueError("user_service_failed")
    return True


def withdraw():
    # An update already being installed finishes. Stopping it halfway would only add a recovery.
    if (folder() / unit()).exists() and not systemctl("disable", "--now", unit()):
        raise ValueError("user_service_failed")


class Secure(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, url):
        if not url.startswith("https://"):
            raise OSError("insecure redirect")
        return super().redirect_request(request, file, code, message, headers, url)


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
    return data["result"]


def reach(prefix, seen, *args, default=None):
    """Ask before an update. Hold while the answer is unknown, but not forever, so a broken controller gets a fix.

    Each question has its own clock, and an answer to it ends that clock. So a busy controller that misses one answer
    now and then never counts as broken, and one that answers everything except a single question does."""
    question = args[2] if args[0] == "list" else args[0]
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


def serving(prefix):
    """The release the supervisor is running now. It can differ from the installed one until work has finished."""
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


def quiet(prefix, seen, limit):
    """Wait until no work is running. Not knowing counts as running."""
    deadline = time.monotonic() + limit
    while True:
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
    instance = reach(prefix, seen, "status", default={}).get("instance")
    if instance and not instance["paused"]:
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
    instance = ask(prefix, "status")["instance"]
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


def qualify(prefix, seen, active):
    """Check each worker on the release that runs now, as an upgrade by hand does. Autonomous work waits for it.

    The same applies after a rollback. A check on the newer release does not count on the older one."""
    if seen.get("workers") == active and "qualify" not in seen:
        return True
    if ask(prefix, "status")["instance"]["paused"]:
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


def judge(prefix, install, m, seen):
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


def advance(prefix, seen):
    """Bring this factory to the newest release. Return what happened, or raise Held."""
    install = load(prefix / "install.json", {})
    if install.get("switch"):
        raise Held("switch_in_progress")
    if serving(prefix) not in (None, install["active"]):
        return "switching"
    released(prefix, install, seen)
    base, m, meta, signature = newest(install, seen)
    if not judge(prefix, install, m, seen):
        seen.pop("behind", None)
        return "current"
    digest = m["sha256"]
    # One clock for being behind. Neither a newer release nor a failed check starts it again.
    since = seen.setdefault("behind", int(time.time()))
    patient = since > time.time() - PATIENCE
    if patient and busy(prefix, seen):
        return "waiting"
    package = fetch(base + digest + ".tar.gz", LIMIT)[1]
    if hashlib.sha256(package).hexdigest() != digest:
        raise OSError("incomplete download")
    if not pause(prefix, seen):
        return "waiting"
    if not quiet(prefix, seen, 0 if patient else DRAIN):
        return "waiting" if patient else "draining"
    # The operator can have turned updates off or rolled back during the download.
    if not settings(prefix)["enabled"]:
        return "off"
    if load(prefix / "install.json", {}) != install:
        return "waiting"
    with tempfile.TemporaryDirectory(dir=prefix, prefix="update-") as tmp:
        feed = Path(tmp)
        for name, data in (("stable.json", meta), ("stable.sig", signature), (digest + ".tar.gz", package)):
            (feed / name).write_bytes(data)
        seen.setdefault("workers", "")
        # Record the attempt first. A release that hangs the installer must not be tried again every few minutes.
        seen["refused"] = dict(release=digest, at=int(time.time()), tries=tried(seen, digest) + 1)
        record(prefix, seen)
        done = subprocess.run([sys.executable, "-IB", prefix / "recovery.py", "install", "--prefix", prefix,
                               "--feed", feed], capture_output=True, timeout=2000)
    if done.returncode or load(prefix / "install.json", {}).get("active") != digest:
        sys.stderr.write(done.stderr.decode(errors="replace")[-2000:])
        seen["refused"]["tries"] = 2
        raise Held("release_refused")
    del seen["refused"]
    seen["updated"] = dict(version=seen["latest"], at=int(time.time()), release=digest, previous=install["active"])
    released(prefix, load(prefix / "install.json", {}), seen)
    if not settle(prefix, digest):
        return "switching"
    seen.pop("behind", None)
    return "updated"


def prune(prefix):
    """Remove old copies of releases that nothing refers to. The installer can download any of them again."""
    with (prefix / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        install = load(prefix / "install.json", {})
        used = {install.get(key) for key in ("active", "healthy", "previous", "desired", "installed", "validated")}
        for old in (prefix / "versions").iterdir():
            if (re.fullmatch("[a-f0-9]{64}", old.name) and old.name not in used | {serving(prefix)}
                    and old.lstat().st_mtime < time.time() - KEEP):
                shutil.rmtree(old, ignore_errors=True)


def run(prefix):
    with (prefix / ".updates.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        seen = dict(history(prefix), asked={})
        ABANDONED.clear()
        ABANDONED.update(map(tuple, seen.get("abandoned", [])))
        for left in prefix.glob("update-*"):  # From a run that was killed.
            shutil.rmtree(left, ignore_errors=True)
        try:
            result = dict(state=advance(prefix, seen) if settings(prefix)["enabled"] else "off", reason="")
        except Held as e:
            result = dict(state="held", reason=str(e))
        except Exception as e:  # Anything unexpected must show in the status instead of an old good result.
            print(type(e).__name__, str(e)[:500], file=sys.stderr)
            result = dict(state="held", reason="check_failed")
        # Only checks that miss the same answer one after another show a broken controller.
        asked = seen.pop("asked", {})
        seen["silent"] = {question: since for question, since in seen.get("silent", {}).items() if question in asked}
        finish(prefix, seen, result, work=True)
        if result["state"] == "current":
            prune(prefix)
        return result


def finish(prefix, seen, result, work=False):
    """Let work start again unless this update still needs the pause, and record the outcome."""
    active = load(prefix / "install.json", {}).get("active")
    switching = serving(prefix) not in (None, active)
    if not switching and not (result["state"] == "draining" and settings(prefix)["enabled"]):
        try:
            if not resume(prefix, seen):
                result.update(state="held", reason="paused_during_update")
            elif work and not qualify(prefix, seen, active):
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


def status(prefix):
    if prefix is None:
        return dict(state="unsupported", enabled=False)
    choice = settings(prefix)
    return dict(observe(prefix, choice, history(prefix)), enabled=choice["enabled"])


def observe(prefix, choice, seen):
    if choice.get("unreadable"):
        return dict(state="held", reason="settings_unreadable")
    row = {k: seen[k] for k in ("state", "reason", "latest", "checked", "updated") if k in seen}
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
    return {"run": run, "on": lambda p: choose(p, True), "off": lambda p: choose(p, False),
            "ensure": lambda p: dict(scheduled=ensure(p))}[action](here)


if __name__ == "__main__":
    os.umask(0o077)
    print(json.dumps(main(sys.argv[1] if len(sys.argv) > 1 else "ensure")))
