"""Trusted, operator-only release coordinator. Run a fixed copy outside the target prefix."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

PHASES = ("qualify", "build", "verify", "draft", "publish", "readback",
          "canary", "observe", "deploy", "health", "finish")
ROLLOUT = {"canary", "observe", "deploy", "health"}
OID = r"[0-9a-f]{40}"
DIGEST = r"[0-9a-f]{64}"


class Stop(Exception):
    pass


def require(ok, reason):
    if not ok:
        raise Stop(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(encode(data) + b"\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def identity(repo, version, tree):
    require(re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repo)
            and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
            and re.fullmatch(OID, tree), "invalid_candidate")
    return dict(repository=repo, version=version, tree=tree)


def candidate(args):
    def git(ref):
        return subprocess.check_output(["git", "rev-parse", "--verify", ref], text=True).strip()

    require(args.commit == git("HEAD") and re.fullmatch(OID, args.commit), "wrong_checkout")
    return dict(identity(args.repository, args.version, git("HEAD^{tree}")), commit=args.commit)


def plan(root):
    # Only operator-provisioned files enter the grant. No commands are read from a candidate.
    cfg = json.loads((root / "promotion.json").read_bytes())
    require(set(cfg) == {"repository", "version", "tree", "parent", "targets", "until", "inputs"},
            "invalid_plan")
    identity(cfg["repository"], cfg["version"], cfg["tree"])
    require(re.fullmatch(OID, cfg["parent"]) and type(cfg["until"]) is int, "invalid_scope")
    names = cfg["targets"]
    require(isinstance(names, list) and 0 < len(names) <= 64 and len(set(names)) == len(names)
            and all(re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", n) for n in names), "invalid_targets")
    files = cfg["inputs"]
    require(isinstance(files, list) and "driver.py" in files and len(files) <= 256, "invalid_inputs")
    hashes = {}
    for name in files:
        p = root / name
        require(not Path(name).is_absolute() and ".." not in Path(name).parts
                and p.resolve() == p and p.is_file() and p.stat().st_uid == os.getuid()
                and not p.stat().st_mode & 0o022, "unsafe_input")
        hashes[name] = sha(p.read_bytes())
    spec = dict(config=cfg, files=hashes, supervisor=sha(Path(__file__).read_bytes()), root=str(root))
    return dict(spec, digest=sha(encode(spec)))


def request(state):
    key = state["phase"]
    info = dict(plan=state["digest"], phase=key, commit=state.get("commit"),
                artifact=state.get("artifact"), failed=state.get("failed"))
    return dict(info, request=sha(encode(info)))


def invoke(root, job, mode, lock):
    # The driver inherits the fence if the supervisor dies mid-call.
    env = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "LANG", "USER") if k in os.environ}
    env["GH_PROMPT_DISABLED"] = "1"
    with (root / "promotion.log").open("ab") as log:
        result = subprocess.run(
            [sys.executable, "-IB", str(root / "driver.py"), mode], cwd=root,
            input=encode(job), env=env, stdout=subprocess.PIPE, stderr=log, pass_fds=(lock,),
        )
    require(not result.returncode and len(result.stdout) <= 16384, "driver_unconfirmed")
    answer = json.loads(result.stdout)
    require(answer["request"] == job["request"], "wrong_receipt")
    return answer


def record(state, answer, mode):
    phase = state["phase"]
    status = answer["status"]
    if status == "absent":
        require(mode == "inspect", "unexpected_absence")
        state["pending"] = False
        return
    if status in ("wait", "unknown"):
        require(status != "wait" or mode == "apply", "uncertain_action")
        # 'wait' certifies the action has not started. An unknown effect is read back only.
        state.update(pending=status == "unknown", state="waiting" if status == "wait" else "uncertain")
        return
    require(status in ("passed", "failed") and re.fullmatch(DIGEST, answer["evidence"]), "invalid_receipt")
    if status == "passed":
        if phase == "qualify":
            require(re.fullmatch(OID, answer["commit"]), "missing_commit")
            state["commit"] = answer["commit"]
        else:
            require(answer["commit"] == state["commit"], "commit_mismatch")
        if phase == "verify":
            require(re.fullmatch(DIGEST, answer["artifact"]), "missing_artifact")
            state["artifact"] = answer["artifact"]
        elif "artifact" in state:
            require(answer["artifact"] == state["artifact"], "artifact_mismatch")
    state["history"].append(dict(phase=phase, at=int(time.time()), mode=mode,
                                 request=answer["request"], status=status, evidence=answer["evidence"]))
    state.update(pending=False, state="ready")
    if status == "failed":
        if phase in ROLLOUT:
            state.update(phase="rollback", failed=phase)
        else:
            state["state"] = "failed"
    elif phase in ("rollback", "finish"):
        state["state"] = "recovered" if phase == "rollback" else "complete"
    else:
        state["phase"] = PHASES[PHASES.index(phase) + 1]


def advance(root, state, lock):
    path = root / "promotion-state.json"
    spec = plan(root)
    require(spec["digest"] == state["digest"], "plan_changed")
    mode = "inspect" if state["pending"] else "apply"
    if mode == "apply" and state["phase"] != "rollback":
        require(spec["config"]["until"] > time.time(), "expired")
        if (root / "HOLD").exists():
            state["state"] = "held"
            atomic(path, state)
            return
    job = request(state)
    state.update(state="running", pending=True)
    atomic(path, state)
    response = invoke(root, job, mode, lock)
    require(plan(root)["digest"] == state["digest"], "plan_changed")
    record(state, response, mode)
    atomic(path, state)


def control(args):
    root = args.directory.resolve(strict=True)
    require(root.is_dir() and root.stat().st_uid == os.getuid()
            and not root.stat().st_mode & 0o077, "private_directory_required")
    path = root / "promotion-state.json"
    if args.action == "plan":
        return plan(root)
    if args.action == "status":
        return json.loads(path.read_bytes())
    if args.action == "hold":
        atomic(root / "HOLD", {"at": int(time.time())})
        return dict(hold=True)
    with (root / ".promotion.lock").open("a") as guard:
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop("busy") from None
        if args.action == "approve":
            spec = plan(root)
            require(args.digest == spec["digest"] and spec["config"]["until"] > time.time(), "invalid_grant")
            require(not path.exists(), "already_registered")
            state = dict(digest=args.digest, phase=PHASES[0], state="ready", pending=False, history=[])
            atomic(path, state)
            return state
        state = json.loads(path.read_bytes())
        if args.action == "resume":
            require(args.digest == state["digest"] == plan(root)["digest"], "plan_changed")
            (root / "HOLD").unlink(missing_ok=True)
            return dict(hold=False)
        for _ in range(1 if args.action == "tick" else 2 * len(PHASES) + 2):
            if state["state"] in ("complete", "recovered", "failed"):
                break
            advance(root, state, guard.fileno())
            if state["state"] != "ready":
                break
        return state


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    ci = commands.add_parser("candidate", help="identify the checked-out commit without granting promotion")
    for name in ("repository", "version", "commit"):
        ci.add_argument("--" + name, required=True)
    for name in ("plan", "approve", "tick", "run", "status", "hold", "resume"):
        sub = commands.add_parser(name)
        sub.add_argument("--directory", type=Path, required=True)
        if name in ("approve", "resume"):
            sub.add_argument("--digest", required=True)
    args = parser.parse_args()
    try:
        result = candidate(args) if args.action == "candidate" else control(args)
        print(encode(result).decode())
        return int(result.get("state") in ("failed", "recovered", "uncertain"))
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, Stop) as e:
        print(json.dumps(dict(error=str(e) if isinstance(e, Stop) else "invalid_input_or_unconfirmed_action")))
        return 1


if __name__ == "__main__":
    sys.exit(main())
