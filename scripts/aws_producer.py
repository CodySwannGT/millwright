"""Check installed programs as data. A reviewed change replaces only the producer or only the uploader."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time


OWNER = 0
BASE = Path("/opt/millwright-recovery")


def require(ok):
    if not ok:
        raise RuntimeError("unexpected recovery installation")


def original(path, expected):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as source:
        s = os.fstat(source.fileno())
        require(stat.S_ISREG(s.st_mode) and s.st_uid == OWNER and s.st_nlink == 1 and
                stat.S_IMODE(s.st_mode) == 0o644 and 0 < s.st_size < 1048576)
        data = source.read(1048576)
        require(hashlib.sha256(data).hexdigest() == expected)
        return data


def uploader(path, *args):
    return [sys.executable, "-IB", str(path), *args]


def stage_uploader(stage, expected):
    # Run the exact approved uploader without sending it again.
    (stage / "upload.py").write_bytes(original(BASE / "upload.py", expected))


def idle():
    return subprocess.check_output(["systemctl", "show", "millwright-archive.service",
                                    "--property=ActiveState", "--value"]).strip() == b"inactive"


def usable(program, config, *, return_plan=None):
    """Probe only the proposed producer, as the ordinary account, before atomic replacement."""
    cmd = ["runuser", "-u", "millwright", "--", "env", "PATH=/usr/local/bin:/usr/bin:/bin",
           "/usr/bin/python3", "-IB", "-", config["recipient"], config["controller"], "--probe"]
    if return_plan is not None:
        cmd.append(json.dumps(return_plan, separators=(",", ":"), sort_keys=True))
    try:
        p = subprocess.run(cmd, input=program, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return p.returncode == 0 and p.stdout == b"ready\n"


def replace_uploader(stage, directory, old):
    target = BASE / "upload.py"
    prior = original(target, old)
    desired = (stage / "upload.py").read_bytes()

    def answer(state):
        print(json.dumps(dict(state=state, prior=old, target=hashlib.sha256(desired).hexdigest())))

    if not idle():
        return answer("busy")
    # The new uploader must accept every other installed file before it replaces the old one.
    check = uploader(stage / "upload.py", "status", "--replacing", old)
    if subprocess.run(check, stdout=subprocess.DEVNULL).returncode:
        return answer("unavailable")
    with tempfile.NamedTemporaryFile(dir=BASE, delete=False) as output:
        temp = Path(output.name)
        try:
            output.write(desired)
            output.flush()
            os.fchmod(output.fileno(), 0o644)
            os.fsync(output.fileno())
            if not idle():
                return answer("busy")
            require(original(target, old) == prior)
            os.replace(temp, target)
            os.fsync(directory)
        finally:
            temp.unlink(missing_ok=True)
    answer("replaced")


def run(stage, mode, expected, installed):
    """Every mode checks the installed uploader's digest. Only an uploader change brings new bytes."""
    require(mode in ("status", "upgrade", "confirm", "uploader") and BASE.resolve() == BASE and os.geteuid() == OWNER
            and re.fullmatch("[0-9a-f]{64}", installed))
    directory = os.open(BASE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        meta = os.fstat(directory)
        require(meta.st_uid == OWNER and not meta.st_mode & 0o022)
        target = BASE / "produce.py"
        prior = original(target, expected)
        # The status command compares all staged files, units and configuration. It executes only
        # an uploader whose bytes match the approved digest, never the installed producer.
        (stage / "produce.py").write_bytes(prior)
        if mode == "uploader":
            return replace_uploader(stage, directory, installed)
        stage_uploader(stage, installed)
        status = uploader(stage / "upload.py", "status")
        if mode == "status":
            subprocess.run(status, check=True)
            return
        if mode == "confirm":
            # An invocation could have started just before the atomic rename. Establish a
            # boundary with no older producer still running, even after losing the reply.
            require(idle())
            last = json.loads(subprocess.check_output(status))
            require(idle() and original(target, expected) == prior)
            # The command may have stopped after rename and before its directory sync.
            os.fsync(directory)
            print(json.dumps(dict(last=last, confirmed=int(time.time()))))
            return
        subprocess.run(status, check=True, stdout=subprocess.DEVNULL)
        desired = (stage / "next.py").read_bytes()
        marker = b"\nSTAGING = json.loads(bytes.fromhex("
        require(b'"--probe"' in desired)
        previous = None
        if marker in prior and marker not in desired:
            # Only the literal policy on the already verified producer is data.
            # Do not assume the original filesystem can still hold a full tar.
            encoded = re.findall(rb'^STAGING = json.loads\(bytes.fromhex\("([0-9a-f]+)"\)\)$', prior, re.M)
            require(len(encoded) == 1)
            previous = json.loads(bytes.fromhex(encoded[0].decode("ascii")))
            require(isinstance(previous, dict))
        if not usable(desired, json.loads((stage / "config.json").read_bytes()), return_plan=previous):
            print(json.dumps(dict(state="unavailable", prior=expected, target=hashlib.sha256(desired).hexdigest())))
            return
        with tempfile.NamedTemporaryFile(dir=BASE, delete=False) as output:
            temp = Path(output.name)
            try:
                output.write(desired)
                output.flush()
                os.fchmod(output.fileno(), 0o644)
                os.fsync(output.fileno())
                if not idle():
                    print(json.dumps(dict(state="busy", prior=expected, target=hashlib.sha256(desired).hexdigest())))
                    return
                require(original(target, expected) == prior)
                os.replace(temp, target)
                os.fsync(directory)
            finally:
                temp.unlink(missing_ok=True)
        print(json.dumps(dict(state="replaced", prior=expected, target=hashlib.sha256(desired).hexdigest())))
    finally:
        os.close(directory)


if __name__ == "__main__":
    run(Path(__file__).parent, *sys.argv[1:])
