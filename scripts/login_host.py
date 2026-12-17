"""Run a pinned, unmodified provider CLI on a Linux factory. Only the CLI accesses its credentials."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

# Same client releases as aws_bootstrap.sh. Both clients run inside Linux containers.
CLIENTS = {
    "codex": (["login", "--device-auth"], ["login", "status"]),
    "claude": (["auth", "login", "--claudeai"], ["auth", "status", "--json"]),
}
DIGESTS = {
    ("codex", "amd64"): "fd1a66f8a2b9da897fab5da8918ed8fa34c821e16ab15c1ecf3dc82dce89d3f4",
    ("claude", "amd64"): "4b9d91c439fe61367d06c797a894a59838b82b8b381425660361cf04cfcc5257",
    ("codex", "arm64"): "fc56ff3620a5b77ec2514f989311e9fcfd5ecef297d2bd8586fa88fa39ee3511",
    ("claude", "arm64"): "e39ac5dcb574a0bb2055c2e1b192f9ec81e4a2b9d42fd07e7fa119d04f06f8ee",
}
IMAGE = "python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"
BOX = ["run", "--rm", "--pull=never", "--log-driver=none", "--read-only", "--cap-drop=ALL",
       "--security-opt=no-new-privileges", "--pids-limit=120", "--memory=512m",
       "--tmpfs", "/tmp:mode=1777,size=64m", "-w", "/tmp", "-e", "HOME=/tmp/home"]
ERRORS = {41: "changed_controller", 42: "verify_agent_installation", 43: "unexpected_login_volume",
          44: "login_readback_failed", 45: "private_terminal_required", 46: "provider_login_incomplete",
          47: "check_host_installation_and_docker", 48: "login_in_progress", 49: "local_docker_socket_required"}


def expect(condition, error):
    if not condition:
        raise SystemExit(error)


def run(args):
    return subprocess.run(args, capture_output=True, timeout=45, check=True).stdout


def client(agent, arch, install):
    digest = DIGESTS[agent, arch]
    cache = Path.home() / ".cache/millwright/clients"
    dest = cache / digest
    for binary in (Path("/usr/local/bin", agent).resolve(), dest):
        if (binary.is_file() and not binary.is_symlink() and os.access(binary, os.X_OK)
                and binary.stat().st_uid in (0, os.getuid()) and not binary.stat().st_mode & 0o022):
            with binary.open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() == digest:
                    return binary
    expect(install, 42)
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    expect(not cache.is_symlink() and cache.stat().st_uid == os.getuid() and not cache.stat().st_mode & 0o077, 42)
    cpu, target = ("x64", "x86_64") if arch == "amd64" else ("arm64", "aarch64")
    if agent == "codex":
        archive = f"@openai/codex/-/codex-0.178.0-linux-{cpu}.tgz"
        member = f"package/vendor/{target}-unknown-linux-musl/bin/codex"
    else:
        package = f"claude-code-linux-{cpu}"
        archive = f"@anthropic-ai/{package}/-/{package}-2.1.348.tgz"
        member = "package/claude"
    # No npm hooks, package installation or extraction of archive paths.
    with tempfile.TemporaryDirectory(dir=cache) as tmp:
        tgz, output = Path(tmp) / "download", Path(tmp) / "client"
        subprocess.run(["curl", "-q", "--proto", "=https", "-fsS", "--max-time", "240", "-o", tgz,
                        "https://registry.npmjs.org/" + archive], check=True, capture_output=True)
        with tarfile.open(tgz, "r:gz") as tar, output.open("xb") as out:
            entry = tar.getmember(member)
            expect(entry.isfile() and 0 < entry.size < (512 << 20), 42)
            shutil.copyfileobj(tar.extractfile(entry), out)
        with output.open("rb") as f:
            expect(hashlib.file_digest(f, "sha256").hexdigest() == digest, 42)
        output.chmod(0o700)
        output.replace(dest)
    return dest


def verify_volume(info, label, controller):
    expect(info["Driver"] == "local" and not info["Options"] and
           (info["Labels"] or {}).get(label) == controller, 43)


def state(agent, p):
    if agent == "codex":
        lines = (p.stdout + p.stderr).lower().splitlines()
        if p.returncode == 0 and any(line.startswith(b"logged in using chatgpt") for line in lines):
            return "stored"
        if p.returncode == 1 and b"not logged in" in lines:
            return "missing"
    elif agent == "claude":
        info = json.loads(p.stdout)
        if p.returncode == 0 and info.get("loggedIn") is True and info.get("authMethod") == "claude.ai":
            return "stored"
        if p.returncode == 1 and info.get("loggedIn") is False and info.get("authMethod") == "none":
            return "missing"
    raise SystemExit(44)


def select_volume(agent, controller, matches):
    # An operator alias may change. Find the same controller's labeled volume on this daemon only.
    expect(len(matches) <= 1, 43)
    name = matches[0] if matches else f"mw-{controller}-{agent}"
    expect(re.fullmatch(r"mw-[a-z0-9-]{1,64}-" + agent, name), 43)
    return name


def main(mode, agent, controller, cli, home):
    os.umask(0o077)
    uid, gid = os.getuid(), os.getgid()
    expect(uid and gid and mode in ("check", "login"), 41)
    if mode == "login":
        expect(all(os.isatty(i) for i in (0, 1, 2)), 45)
        lock = (Path.home() / f".mw-{agent}-login.lock").open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(48) from None
    endpoint = run(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"]).decode().strip()
    expect(endpoint.startswith("unix:///") and Path(endpoint[7:]).is_socket(), 49)
    docker = ["docker", "--host", endpoint]
    os.environ.pop("DOCKER_CONTEXT", None)
    os.environ.pop("DOCKER_HOST", None)
    box = [*docker, *BOX]
    os.environ["MW_HOME"] = home
    status = json.loads(run([cli, "status"]))
    expect(status["ok"] and status["result"]["instance"]["uuid"] == controller, 41)
    start, probe = CLIENTS[agent]
    label = f"io.millwright.{agent}.controller"
    matches = run([*docker, "volume", "ls", "-q", "--filter", f"label={label}={controller}"]).decode().splitlines()
    volume = select_volume(agent, controller, matches)
    exists = volume.encode() in run([*docker, "volume", "ls", "-q"]).splitlines()
    if mode == "check" and not exists:
        return "missing", volume
    arch = run([*docker, "image", "inspect", "--format", "{{.Architecture}}", IMAGE]).decode().strip()
    binary = client(agent, arch, mode == "login")
    expect("," not in str(binary), 42)
    mount = f"type=volume,src={volume},dst=/tmp/home,volume-nocopy"
    invocation = [*box, "--user", f"{uid}:{gid}", "--mount", f"type=bind,src={binary},dst=/usr/local/bin/{agent},readonly"]
    if not exists:
        run([*invocation, "--network=none", IMAGE, agent, "--version"])
        run([*docker, "volume", "create", "--driver", "local", "--label", f"{label}={controller}", volume])
    verify_volume(json.loads(run([*docker, "volume", "inspect", volume]))[0], label, controller)
    if exists:
        result = subprocess.run([*invocation, "--network=none", "--mount", mount + ",readonly", IMAGE, agent, *probe],
                                capture_output=True, timeout=30)
        current = state(agent, result)
        if mode == "check" or current == "stored":
            return current, volume
    # Claim only a new empty volume. Retry an interrupted setup without changing existing file ownership.
    run([*box, "--cap-add=CHOWN", "--network=none", "--mount", mount, IMAGE, "python3", "-IB", "-c", """
import os, pathlib, sys
folder = pathlib.Path("/tmp/home")
uid, gid = int(sys.argv[1]), int(sys.argv[2])
if folder.stat().st_uid == 0:
    if any(folder.iterdir()):
        sys.exit(1)
    folder.chmod(0o700)
    os.chown(folder, uid, gid)
s = folder.stat()
if (s.st_uid, s.st_gid, s.st_mode & 0o777) != (uid, gid, 0o700):
    sys.exit(1)
""", str(uid), str(gid)])
    # No repository, worker, inherited API keys or persistent logs. Only the native sign-in needs egress.
    result = subprocess.run([*invocation, "--name", volume + "-login", "-it", "--network=bridge", "--mount", mount,
                             IMAGE, agent, *start])
    expect(result.returncode == 0, 46)
    return "pending", volume


if __name__ == "__main__":
    try:
        outcome = main(*sys.argv[1:])
        if sys.argv[1] == "check":
            print(*outcome)
    except Exception:
        sys.exit(47)
