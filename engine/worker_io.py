"""One bounded writable workspace for native and external workers."""

import io
import os
from pathlib import Path, PurePosixPath
import select
import selectors
import signal
import subprocess
import tarfile
import time

from core import Error, require
import delivery_checks as checks


# Keep stderr separate so that client diagnostics cannot become product files.
# Pass argv verbatim. Neither commands nor paths are built from source text.
WRAPPER = """
set -eu
mkdir /tmp/work
cp -R /seed/. /tmp/work/
cd /tmp/work
rc=0
"$@" >/tmp/answer || rc=$?
cd /tmp
rm -rf work/_known.md
tar -cf - answer work
exit "$rc"
"""


ASLEEP = 30  # Seconds. Less than this is a clock that was set right.


def exchange(cmd, name, env, cwd, payload, budget, *, source_limit=96 << 20, away=False):
    """Drain both pipes while writing stdin. Bound logs even if the worker never exits.

    With `away` the container is on another machine. It ends when stdin does, so that stays open until the end.
    """
    deadline = budget["expires"]
    began, woke = time.time(), time.monotonic()
    end = woke + budget["remaining_seconds"]

    def over():
        # This clock stands still while the machine sleeps. Then the run was cut off, and did not take too long.
        at = time.monotonic()
        if time.time() - began - (at - woke) < ASLEEP or at >= end:
            return Error("agent_timeout")
        return Error("worker_lost" if away else "stale_attempt")
    out, err = bytearray(), bytearray()
    data = memoryview(payload)
    with subprocess.Popen(cmd, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          stdin=subprocess.PIPE, start_new_session=True) as p, selectors.DefaultSelector() as sel:
        try:
            sel.register(p.stdin, selectors.EVENT_WRITE)
            sel.register(p.stdout, selectors.EVENT_READ)
            sel.register(p.stderr, selectors.EVENT_READ)
            while sel.get_map():
                left = min(end - time.monotonic(), deadline - time.time())
                if left <= 0:
                    raise over()
                for key, _ in sel.select(left):
                    f = key.fileobj
                    if f is p.stdin:
                        try:
                            data = data[os.write(f.fileno(), data[:select.PIPE_BUF]):]
                        except BrokenPipeError:
                            data = b""
                        if data:
                            continue
                        if away:
                            sel.unregister(f)
                            continue
                    else:
                        chunk = os.read(f.fileno(), 65536)
                        if chunk:
                            if f is p.stdout:
                                out.extend(chunk)
                                require(len(out) < (source_limit + (32 << 20) if name else 4 << 20),
                                        "invalid_output")
                            elif len(err) < 12000:
                                err.extend(chunk[:12000-len(err)])
                            continue
                    sel.unregister(f)
                    f.close()
            try:
                rc = p.wait(timeout=min(end - time.monotonic(), deadline - time.time()))
            except subprocess.TimeoutExpired:
                raise over()
        except BaseException:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()
            if name and not away:
                checks.remove(name)
            raise
    if away:
        import reach

        require(rc not in reach.GONE and rc >= 0, "worker_lost", err[:300].decode(errors="replace"))
    if rc:
        reason = err.lower()
        if b"no space left on device" in reason or b"disk quota exceeded" in reason:
            raise Error("storage_budget")
        if any(x in reason for x in [b"rate limit", b"quota", b"usage limit"]):
            if name and out:
                return bytes(out), "quota"
            raise Error("quota")
        if any(x in reason for x in [b"login", b"authentication", b"unauthorized"]):
            raise Error("reauthenticate")
        if name and out:
            return bytes(out), "failed"
        raise Error("agent_failed", f"exit {rc}")
    return bytes(out), None


def receive(payload, paths, limit, *, source_limit=96 << 20):
    """Copy only plain files to a new private tree. Never unpack archive metadata."""
    answer = None
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:") as archive:
            for index, entry in enumerate(archive):
                parts = PurePosixPath(entry.name).parts
                require(index < 50000 and parts and ".." not in parts and 0 <= entry.size <= limit,
                        "unsafe_file")
                if entry.name == "answer":
                    require(answer is None and entry.isfile() and entry.size < 4 << 20 and not entry.issparse(),
                            "invalid_output")
                    answer = archive.extractfile(entry).read()
                    continue
                require(parts[0] == "work" and (len(parts) == 1 or parts[1] in paths), "scope")
                if entry.isdir():
                    continue
                require(entry.isfile() and not entry.issparse() and len(parts) > 2
                        and not checks.PRIVATE.search("/".join(parts[2:])), "unsafe_file")
                total += entry.size
                require(total <= limit, "storage_budget")
                require(total <= source_limit, "workspace_limit")
                dst = Path(paths[parts[1]]).joinpath(*parts[2:])
                dst.parent.mkdir(parents=True, exist_ok=True)
                with dst.open("xb") as f:
                    f.write(archive.extractfile(entry).read())
                dst.chmod(0o755 if entry.mode & 0o111 else 0o644)
        require(answer is not None, "invalid_output")
        return answer
    except (OSError, tarfile.TarError, ValueError, OverflowError, RecursionError) as exc:
        raise Error("invalid_output") from exc
