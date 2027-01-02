#!/usr/bin/env python3
"""Replace the launchd definition of a factory's service, from outside that service.

Unloading a service ends everything below it, also the request that asked for it. So provision.py only writes down what
should happen, and this does it as a launchd job of its own. It waits for a moment in which nothing runs here. launchd
starts it again after an interruption, also when the Mac restarts, and it goes on where it was. At the end it says what
came of it, where `health` reads it, and removes itself."""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

FOLDER = "service-renewal"  # In the installation, beside what the supervisor and the updater write there.
ENDED = ("renewed", "went_back", "stopped")
FREE = "interactive"  # What launchd calls a service without the limit.
FAULTS = {"controller_disconnected", "missing_scheduler_proof", "stale_scheduler_proof"}  # As in supervise.py.
LOOK, TRY, UNLOAD, SETTLE = 30, 5, 60, 180
HOLD = 120  # Seconds after which this is ended if it still keeps the factory from working.
CUTS = 3  # So often it may be cut off. Then it leaves a service that runs as it is.


class Later(Exception):
    """Not now. Nothing has been changed by this try."""


class Enough(Exception):
    """Not any more. The service runs, and it is left as it is."""


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write(path, data):
    """All of it or nothing, also when this is cut off."""
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix="." + path.name + ".", delete=False) as new:
        try:
            new.write(data)
            new.flush()
            os.fsync(new.fileno())
            os.replace(new.name, path)
        except BaseException:
            os.unlink(new.name)
            raise


def launchctl(*args):
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, timeout=60)


def spawn_type(label):
    """How macOS runs this service: `interactive` has no limit. None if it is not loaded."""
    seen = launchctl("print", f"gui/{os.getuid()}/{label}")
    found = re.search(r"^\s*spawn type = (\w+)", seen.stdout, re.M)
    return None if seen.returncode else found[1] if found else "unknown"


class Renewal:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.record = json.loads((self.folder / "state.json").read_bytes())
        self.label, self.home, self.file = self.record["label"], Path(self.record["home"]), Path(self.record["file"])

    def note(self, state, **more):
        kept = {k: self.record[k] for k in ("label", "home", "file", "before", "after", "since", "loaded", "reason", "cut_off") if k in self.record}
        new = {k: v for k, v in dict(kept, state=state, **more).items() if v is not None}
        if new != {k: v for k, v in self.record.items() if k != "at"}:
            self.record = dict(new, at=round(time.time()))
            write(self.folder / "state.json", json.dumps(self.record).encode())

    def kept(self, which):
        data = (self.folder / (which + ".plist")).read_bytes()
        if sha(data) != self.record[which]:
            raise RuntimeError("the kept definition has changed")
        return data

    # What has to hold before the service may end.

    @contextlib.contextmanager
    def alone(self):
        """Every request of a factory shares this lock for as long as it runs. Who has it alone knows that nothing runs
        here, and nothing can start: a request that comes now waits for the lock before it does anything.

        That must not last. The signal ends this process, whatever it hangs in, and with it the lock."""
        path = Path(json.loads((self.home / "writer.json").read_bytes())["path"])
        with path.open("rb") as lock:
            until = time.monotonic() + TRY
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= until:
                        raise Later("a request of the factory runs") from None
                    time.sleep(0.1)
            if not os.path.samestat(path.stat(), os.fstat(lock.fileno())):
                raise Later("the factory is being moved")
            signal.alarm(HOLD)
            try:
                yield
            finally:
                signal.alarm(0)

    def busy(self):
        """What would be cut off. Asked while nothing can start, so the factory itself cannot answer."""
        with contextlib.closing(sqlite3.connect(f"{(self.home / 'state.db').as_uri()}?mode=rw", uri=True, timeout=5)) as db:
            db.execute("PRAGMA query_only=ON")
            records = {kind: [json.loads(row[0]) for row in db.execute("select data from records where kind=?", (kind,))]
                       for kind in ("system", "attempt", "suite")}
        state = next(x for x in records["system"] if x["id"] == "instance")
        # The supervisor pauses for an update and only it knows that it has to resume. So its pause must have ended.
        if state["paused"] and state.get("pause_reason") != "maintenance":
            return "the factory is paused"
        if any(x.get("state") == "active" for x in records["attempt"]):
            return "a ticket is being worked on"
        if any(x.get("state") == "running" and x.get("expires", 0) > time.time() for x in records["suite"]):
            return "checks run"
        return None

    def healthy(self, since=0):
        """Whether the controller answers and, after a start, has been through a whole cycle since."""
        try:
            with socket.socket(socket.AF_UNIX) as s:
                s.settimeout(5)
                s.connect(str(self.home / "mw.sock"))
            exe = self.folder.parent / "current/bin/millwright"
            out = subprocess.run([exe, "health", "--controller"], capture_output=True, timeout=45, check=True,
                                 env=dict(os.environ, MW_HOME=str(self.home)))
            report = json.loads(out.stdout)["result"]
            cycle = report.get("last_scheduler_cycle")
            return not FAULTS & {a[0] for a in report["alerts"]} and (not cycle or cycle["time"] >= since)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            return False

    def settled(self):
        until = time.monotonic() + SETTLE
        while not self.healthy(self.record.get("loaded", 0)):
            if time.monotonic() >= until:
                return False
            time.sleep(2)
        return True

    # What changes the service.

    def unload(self):
        launchctl("bootout", f"gui/{os.getuid()}/{self.label}")
        until = time.monotonic() + UNLOAD
        while spawn_type(self.label) is not None:  # The supervisor stops the controller first.
            if time.monotonic() >= until:
                raise RuntimeError("the service does not end")
            time.sleep(0.5)

    def load(self):
        self.note(self.record["state"], loaded=round(time.time()))
        for _ in range(5):
            done = launchctl("bootstrap", f"gui/{os.getuid()}", str(self.file))
            if spawn_type(self.label) is not None:
                return
            time.sleep(2)
        raise RuntimeError("launchctl could not start the service: " + done.stderr.strip()[-200:])

    def exchange(self, state, which, **more):
        """Exchange the definition while nothing runs, and start the service with it. The file is written only after the
        service has ended, so at any time it says with which definition the service was started."""
        if spawn_type(self.label) and self.record.get("cut_off", 0) >= CUTS:
            raise Enough(f"cut off {CUTS} times")
        with self.alone() if spawn_type(self.label) else contextlib.nullcontext():
            if spawn_type(self.label):
                if reason := self.busy():
                    raise Later(reason)
                self.note(state, **more)
                self.unload()
            write(self.file, self.kept(which))
        self.load()

    def step(self):
        """One try. It can begin at any point at which an earlier one was cut off."""
        state, kind = self.record["state"], spawn_type(self.label)
        found = sha(self.file.read_bytes()) if self.file.exists() else None
        if found not in (self.record["before"], self.record["after"]):
            raise Enough("somebody else changed or removed the definition of the service")
        new = found == self.record["after"]
        if state == "waiting":
            if not kind:
                raise Later("the service is not loaded")
            if not new and not self.healthy():
                raise Later("the factory does not answer as usual")
        if state != "returning":
            try:
                if not new:
                    self.exchange("renewing", "after", reason=None)
                elif not kind:
                    self.load()
                if spawn_type(self.label) != FREE:
                    reason = "macOS limits the service with the new definition as well"
                elif self.settled():
                    return self.note("renewed", reason=None, spawn=FREE)
                else:
                    reason = "the factory did not answer as usual afterwards"
            except RuntimeError as e:
                reason = str(e)
            self.note("returning", reason=reason)
            return None
        if new and kind == FREE and self.healthy(self.record.get("loaded", 0)):
            return self.note("renewed", reason=None, spawn=FREE)  # It only took longer.
        if new:
            self.exchange("returning", "before")
        elif not kind:
            self.load()
        if not self.settled():
            raise Later(self.record["reason"])
        return self.note("went_back", spawn=spawn_type(self.label))

    def run(self):
        while self.record["state"] not in ENDED:
            try:
                self.step()
            except Enough as e:
                self.note("stopped", reason=str(e), spawn=spawn_type(self.label))
            except Later as e:
                # While it goes back, the reason for that matters more.
                self.note(self.record["state"], **({} if self.record["state"] == "returning" else dict(reason=str(e))))
                time.sleep(LOOK)


def main(folder):
    renewal = Renewal(folder)
    if renewal.record["state"] in ("renewing", "returning"):
        renewal.note(renewal.record["state"], cut_off=renewal.record.get("cut_off", 0) + 1)
    renewal.run()
    (renewal.file.parent / (renewal.label + ".renew.plist")).unlink(missing_ok=True)
    os.execvp("launchctl", ["launchctl", "bootout", f"gui/{os.getuid()}/{renewal.label}.renew"])


if __name__ == "__main__":
    os.umask(0o077)
    main(sys.argv[1])
