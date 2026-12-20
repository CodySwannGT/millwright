"""Helpers for operator-owned promotion drivers. Copy alongside the independent supervisor."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

from promotion import atomic, encode, require, sha


def files_digest(*files):
    return sha(encode({str(p): hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in files}))


def respond(job, status, **fields):
    return dict(request=job["request"], status=status, **fields)


def serve(apply, inspect):
    """Write the result before replying. Only the protected adapter can resolve unknown effects."""
    job = json.load(sys.stdin)
    req = job["request"]
    require(req == sha(encode({k: v for k, v in job.items() if k != "request"})), "invalid_request")
    store = Path("receipts")
    store.mkdir(mode=0o700, exist_ok=True)
    path = store / (req + ".json")
    if path.exists():
        response = json.loads(path.read_bytes())
    else:
        action = {"apply": apply, "inspect": inspect}[sys.argv[1]]
        response = action(job)
        require(response["request"] == req, "wrong_request")
        if response["status"] in ("passed", "failed"):
            atomic(path, response)
    print(encode(response).decode())


def recover(prefix, previous, candidate):
    """Recover or roll back only the exact interrupted promotion. Never undo a newer operator change."""
    prefix = Path(prefix).resolve()
    require(previous != candidate, "unchanged_release")

    def read():
        return json.loads((prefix / "install.json").read_bytes())

    def call(action, *args):
        subprocess.run([sys.executable, "-IB", prefix / "recovery.py", action, "--prefix", prefix, *args],
                       timeout=240, check=True, stdout=subprocess.DEVNULL)

    before = read()
    if before.get("switch"):
        require(before["switch"]["target"] in (candidate, previous), "different_switch")
        call("recover")
    state = read()
    if state["active"] == candidate:
        require(state["previous"] == previous, "wrong_previous")
        call("rollback", "--failed", candidate)
    result = read()
    require(result["healthy"] == result["active"] == previous and not result.get("switch")
            and (prefix / "current").resolve() == prefix / "versions" / previous, "recovery_unconfirmed")
    return files_digest(prefix / "install.json")
