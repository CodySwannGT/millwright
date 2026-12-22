"""Keep the operator's own copy of each agent current for the direct sessions. Run before an agent opens.

Workers and ask keep the release's pinned and verified versions. This copy follows its publisher instead."""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tarfile
import tempfile
import time
import urllib.request

REGISTRY = "https://registry.npmjs.org/"
LIMIT = 1 << 30
PATIENCE = 180


def fetch(path, deadline, limit=1 << 22):
    body = bytearray()
    with urllib.request.urlopen(REGISTRY + path, timeout=20) as reply:
        while part := reply.read1(1 << 20):  # Returns what has arrived, so a trickle cannot outlast the deadline.
            body += part
            if len(body) > limit or time.monotonic() > deadline:
                raise ValueError("too_large_or_slow")
    return bytes(body)


def works(program):
    try:
        return subprocess.run([program, "--version"], stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def built(folder):
    """The program in one unpacked version, if it runs. An interrupted copy does not."""
    program = next(folder.glob("vendor/*/bin/codex"), None)
    return program if program and works(program) else None


def codex(share):
    """Install the published build after checking its registry digest. No package scripts run."""
    deadline = time.monotonic() + PATIENCE
    version = json.loads(fetch("@openai/codex/latest", deadline))["version"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("unexpected_version")
    dest, own = share / version, share / "codex"
    if not built(dest):
        build = f"{version}-linux-{'x64' if os.uname().machine == 'x86_64' else 'arm64'}"
        algorithm, expected = json.loads(fetch("@openai/codex/" + build, deadline))["dist"]["integrity"].split("-", 1)
        archive = fetch(f"@openai/codex/-/codex-{build}.tgz", deadline, LIMIT)
        if algorithm != "sha512" or hashlib.sha512(archive).digest() != base64.b64decode(expected):
            raise ValueError("integrity_mismatch")
        share.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=share) as td:
            package = Path(td) / "codex.tgz"
            package.write_bytes(archive)
            del archive
            with tarfile.open(package) as tar:
                tar.extractall(td, filter="data")
            if not built(Path(td) / "package"):
                raise ValueError("does_not_run")
            shutil.rmtree(dest, ignore_errors=True)
            (Path(td) / "package").rename(dest)
    program = next(dest.glob("vendor/*/bin/codex"))
    if own.resolve() != program.resolve():
        previous = own.resolve()
        link = share / ".codex.new"
        link.unlink(missing_ok=True)
        link.symlink_to(program)
        link.replace(own)
        # Keep the version just replaced. Another session can still be running it.
        for old in share.iterdir():
            if not old.is_symlink() and old != dest and old.resolve() not in previous.parents:
                shutil.rmtree(old, ignore_errors=True)


def update(agent, environment, scoped=()):
    """Return the program to open. A failed or skipped update opens a version that works here already."""
    # Claude Code installs itself in this place. Codex has no such place, so leave a copy the operator put there alone.
    own = Path.home() / (".local/share/millwright-codex/codex" if agent == "codex" else ".local/bin/claude")
    print(f"Checking for a newer {agent}. Press Ctrl-C to skip.", flush=True)
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        if agent == "codex":
            codex(own.parent)
        else:
            step = [own, "update"] if works(own) else [agent, "install", "latest"]
            subprocess.run([*scoped, *step], timeout=PATIENCE, stdin=subprocess.DEVNULL, capture_output=True,
                           env=environment, check=True)
    except KeyboardInterrupt:
        signal.signal(signal.SIGINT, previous)  # The key is often pressed more than once.
        print("\nSkipped. Opening the installed version.", flush=True)
    except (OSError, ValueError, KeyError, StopIteration, tarfile.TarError, subprocess.SubprocessError):
        print("The update did not finish. Opening the installed version.", flush=True)
    finally:
        signal.signal(signal.SIGINT, previous)
    return str(own) if works(own) else agent
