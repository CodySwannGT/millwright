#!/usr/bin/env python3
"""Runs closed sessions for a factory on another machine. Use it as the forced command of the factory's SSH key:

    restrict,command="/path/worker_host.py /path/sessions.json" ssh-ed25519 ...

One job per connection. It arrives on stdin, runs in one container and leaves nothing behind. This machine decides how
the container runs and which login it uses. When the connection ends, the container ends.

sessions.json, readable by nobody else:

    {"slots": 2, "seconds": 3600, "memory": "1g", "directory": "/home/worker/sessions",
     "providers": {"claude": {"image": "NAME@sha256:...", "network": "NAME", "volume": "NAME",
                              "login": [".claude/.credentials.json"]}}}

`volume` holds only the files named in `login`. Each session gets a copy of them in memory. Exit codes: 0 done, 1 the
session failed, 2 the job is invalid, 75 this machine takes no job now.
"""

import fcntl
import hashlib
import io
import json
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import threading
from pathlib import Path, PurePosixPath

NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,100}")
# The client keeps what it did in its home directory. That one is in memory and ends with the session. Only the login
# goes back, if the client renewed it.
SESSION = """
set -eu
umask 077
mkdir -p /tmp/home /tmp/was
keep=$1; shift
for f in $keep; do if [ -f "/login/$f" ]; then
  mkdir -p "/tmp/home/$(dirname "$f")" "/tmp/was/$(dirname "$f")"; cp "/login/$f" "/tmp/home/$f"; cp "/login/$f" "/tmp/was/$f"
fi; done
umask 022
rc=0
/bin/sh "$@" || rc=$?
for f in $keep; do if [ -s "/tmp/home/$f" ] && [ "$(cat "/tmp/home/$f")" != "$(cat "/tmp/was/$f" 2>/dev/null)" ]; then
  umask 077; mkdir -p "/login/$(dirname "$f")"; cp "/tmp/home/$f" "/login/$f.new" && mv "/login/$f.new" "/login/$f"
fi; done
# Any other code means that the container was ended from outside.
[ "$rc" = 0 ] || exit 1
"""


def stop(code, why):
    print(why, file=sys.stderr, flush=True)
    raise SystemExit(code)


def settings(path):
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        stop(75, "settings are not private")
    s = json.loads(path.read_text())
    for name, p in s["providers"].items():
        if (name not in ("claude", "codex") or not re.fullmatch(r"[a-z0-9./:_-]+@sha256:[a-f0-9]{64}", p["image"])
                or not NAME.fullmatch(p["volume"]) or not NAME.fullmatch(p["network"])
                or p["network"] in ("host", "bridge", "default")
                or not p["login"] or not all(re.fullmatch(r"[a-zA-Z0-9_./-]+", f) and ".." not in f and f[0] != "/" for f in p["login"])):
            stop(75, "invalid settings")
    if not 1 <= s["slots"] <= 128 or not 1 <= s["seconds"] <= 86400 or not re.fullmatch("[0-9]+[mg]", s["memory"]):
        stop(75, "invalid settings")
    return s


def docker(*args, **more):
    return subprocess.run(["docker", *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, **more).returncode == 0


def exactly(n):
    data = bytearray()
    while len(data) < n:
        part = os.read(0, min(1 << 20, n - len(data)))
        if not part:
            stop(2, "incomplete job")
        data += part
    return bytes(data)


def header():
    line = bytearray()
    while not line.endswith(b"\n"):
        line += exactly(1)
        if len(line) > 1 << 20:
            stop(2, "invalid job")
    try:
        head = json.loads(line)
        assert isinstance(head, dict) and head["version"] == 1
        return head
    except (ValueError, KeyError, AssertionError):
        stop(2, "invalid job")


def unpack(data, target):
    """Plain files and directories below `target` only. Never what an archive says about owners or links."""
    target = target.resolve()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        for index, entry in enumerate(archive):
            parts = PurePosixPath(entry.name).parts
            # The name itself, not its parts: two slashes at the beginning are a root of their own there.
            if (index > 100000 or not parts or ".." in parts or entry.name.startswith("/")
                    or not (entry.isdir() or entry.isfile())):
                stop(2, "invalid source")
            path = target.joinpath(*parts)
            if not path.resolve().is_relative_to(target):  # Wherever it leads, whatever the name looks like.
                stop(2, "invalid source")
            if entry.isdir():
                path.mkdir(parents=True, exist_ok=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as f:
                shutil.copyfileobj(archive.extractfile(entry), f)
            path.chmod(0o755 if entry.mode & 0o111 else 0o644)


def slot(s, root):
    """One lock file for each slot. The lock ends with this process, whatever ends it."""
    for n in range(s["slots"]):
        f = open(root / f"slot-{n}.lock", "w")
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return n, f
        except BlockingIOError:
            f.close()
    stop(75, "busy")


def run(s, head):
    p = s["providers"].get(head.get("provider"))
    command = head.get("command")
    if not p:
        stop(75, "no such agent here")
    if (not isinstance(command, list) or not command or not all(isinstance(x, str) and "\0" not in x for x in command)
            or not all(type(head.get(k)) is int and head[k] > 0 for k in ("seconds", "storage", "source", "task"))
            or head["source"] > 128 << 20 or head["task"] > 64 << 20 or head["storage"] > 8 << 30):
        stop(2, "invalid job")
    root = Path(s["directory"])
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    n, lock = slot(s, root)
    # The lock is in this directory, so the name belongs to this directory too. Another factory may use the same account.
    work = root / f"slot-{n}"
    name = f"millwright-session-{hashlib.sha256(os.fsencode(root.resolve())).hexdigest()[:12]}-{n}"
    # What a killed process left in this slot. Nobody else uses it: the lock is ours.
    docker("rm", "-f", name)
    shutil.rmtree(work, ignore_errors=True)
    for sign in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(sign, lambda *_: stop(75, "stopped on this machine"))
    gone = threading.Event()
    try:
        work.mkdir(mode=0o700)
        source = exactly(head["source"])
        task = exactly(head["task"])
        (work / "seed").mkdir()
        try:
            unpack(source, work / "seed")
        except (tarfile.TarError, FileExistsError, NotADirectoryError):
            stop(2, "invalid source")
        (work / "task").write_bytes(task)
        size = head["storage"] // 4096 * 4096

        def watch():
            while os.read(0, 4096):
                pass
            gone.set()
            docker("rm", "-f", name)

        with (work / "task").open("rb") as stdin:
            box = subprocess.Popen(
                ["docker", "run", "--rm", "-i", "--pull=never", "--name", name, "--network", p["network"], "--read-only",
                 "--cap-drop=ALL", "--security-opt=no-new-privileges", "--memory=" + s["memory"], "--pids-limit=120", "--cpus=1",
                 "--user", f"{os.getuid()}:{os.getgid()}", "--ipc=none", "--log-driver=none",
                 f"--tmpfs=/tmp:size={size},mode=1777,nr_inodes=60000", "-e", "HOME=/tmp/home",
                 "--mount", f"type=bind,src={work / 'seed'},dst=/seed,readonly",
                 "--mount", f"type=volume,src={p['volume']},dst=/login", "-w", "/tmp", "--entrypoint", "/bin/sh", p["image"],
                 "-c", SESSION, "session", " ".join(p["login"]), *command], stdin=stdin)
        threading.Thread(target=watch, daemon=True).start()
        try:
            rc = box.wait(timeout=min(head["seconds"], s["seconds"]))
        except subprocess.TimeoutExpired:
            stop(1, "timeout")
        if gone.is_set():
            stop(75, "the connection ended")
        if rc not in (0, 1):
            stop(75, "the container did not start or was ended on this machine")
        return rc
    finally:
        # A container that had no name yet when the connection ended may have one now.
        for _ in range(3):
            docker("rm", "-f", name)
            if not docker("container", "inspect", name):
                break
        shutil.rmtree(work, ignore_errors=True)
        lock.close()


def main():
    s = settings(Path(sys.argv[1]))
    head = header()
    if head.get("op") == "hello":
        ready = [name for name, p in sorted(s["providers"].items())
                 if docker("image", "inspect", p["image"]) and docker("volume", "inspect", p["volume"])
                 and docker("network", "inspect", p["network"])]
        print(json.dumps(dict(version=1, providers=ready, slots=s["slots"], system=platform.system(), machine=platform.machine())))
        return 0
    if head.get("op") != "run":
        stop(2, "invalid job")
    try:
        return run(s, head)
    except OSError as e:  # A full disk, for example. Python would end with 1, which means that the session failed.
        stop(75, f"this machine cannot take the job: {e.strerror}")
    except subprocess.TimeoutExpired:
        stop(75, "the container service does not answer")


if __name__ == "__main__":
    sys.exit(main())
