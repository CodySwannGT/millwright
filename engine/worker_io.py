"""One bounded writable workspace for native and external workers."""

import contextlib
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
from known import NAME as KNOWN


# Keep stderr separate so that client diagnostics cannot become product files.
# Pass argv verbatim. Neither commands nor paths are built from source text.
# While the agent works, a second loop hands over what is there, each time with the mark behind it. Only the factory knows
# when a run ends, and little is lost then. Without a mark nobody takes it, so there is none. A command in the background
# would read nothing, so the agent gets its task by another number.
SCRIPT = """
set -eu
mkdir /tmp/work
cp -R /seed/. /tmp/work/
cd /tmp/work
rc=0
: >/tmp/handed
exec 3<&0
"$@" <&3 3<&- >/tmp/answer &
agent=$!
exec 3<&-
(
  [ -n "MARK" ] || exit 0
  set +e
  cd /tmp
  over= pause=EVERY
  trap 'over=1' TERM
  while :; do
    sleep "$pause" >/dev/null 2>&1 &
    nap=$!
    [ -n "$over" ] || wait "$nap"
    if [ -n "$over" ]; then kill "$nap"; exit 0; fi
    [ -n "$(find work -newer handed | head -n 1)" ] || continue
    from=$(date +%s)
    : >next
    tar -cf - answer work
    printf '\\n%s\\n' MARK
    mv next handed
    took=$(($(date +%s) - from)) pause=EVERY
    [ "$took" -lt 2 ] || pause=$((EVERY + 9 * took))
  done
) 2>/dev/null &
saver=$!
wait "$agent" || rc=$?
kill "$saver" 2>/dev/null || :
wait "$saver" || :
cd /tmp
rm -rf work/_known.md
tar -cf - answer work
exit "$rc"
"""
EVERY = 20  # Seconds between two looks for something new. Handing it over takes about a tenth of the time at most.


def wrapper(mark=""):
    """What runs in the container. The mark is the container's name: no file of the project can hold it by chance."""
    return SCRIPT.replace("MARK", mark).replace("EVERY", str(EVERY))


WRAPPER = wrapper()


ASLEEP = 30  # Seconds. Less than this is a clock that was set right.


def whole(data):
    """Whether an archive reaches its end. In one that was cut off, the missing files would look deleted."""
    return bytes(data[-1024:]) == bytes(1024)


def store(path, data):
    """Keep what an agent has done so far. Whoever reads it finds the whole of it or the one before.

    With no room on the disk, nothing is kept and the agent works on. An older one would not be what it has done."""
    if not whole(data):
        return
    new = path.with_suffix(".new")
    try:
        path.parent.mkdir(mode=0o700, exist_ok=True)
        with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
            f.write(data)
        new.replace(path)
    except OSError:
        for old in (new, path):
            with contextlib.suppress(OSError):
                old.unlink()


def exchange(cmd, name, env, cwd, payload, budget, *, source_limit=96 << 20, away=False, keep=None):
    """Drain both pipes while writing stdin. Bound logs even if the worker never exits.

    What the agent hands over on its way goes to the file `keep`, so it outlives the agent, this process and the machine.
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
    data, mark = memoryview(payload), f"\n{name}\n".encode() if name and keep else None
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
                                # The mark can come in two parts, and after a stall several marks come at once.
                                start = max(0, len(out) - len(chunk) - len(mark)) if mark else 0
                                while mark and (at := out.find(mark, start)) >= 0:
                                    store(keep, bytes(memoryview(out)[:at]))
                                    del out[:at + len(mark)]
                                    start = 0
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
    require(whole(payload), "invalid_output")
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
                if parts == ("work", KNOWN):
                    continue  # Ours. Only what is handed over at the end comes without it.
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
