"""Check the installed producer as data. Only a separate upgrade may replace it."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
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


def idle():
    return subprocess.check_output(["systemctl", "show", "millwright-archive.service",
                                    "--property=ActiveState", "--value"]).strip() == b"inactive"


def run(stage, mode, expected):
    require(mode in ("status", "upgrade", "confirm") and BASE.resolve() == BASE and os.geteuid() == OWNER)
    directory = os.open(BASE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        meta = os.fstat(directory)
        require(meta.st_uid == OWNER and not meta.st_mode & 0o022)
        target = BASE / "produce.py"
        prior = original(target, expected)
        # The existing status command compares all staged files, units and configuration.
        # It executes only the trusted staged uploader, never the installed producer.
        (stage / "produce.py").write_bytes(prior)
        status = [sys.executable, "-IB", str(stage / "upload.py"), "status"]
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
