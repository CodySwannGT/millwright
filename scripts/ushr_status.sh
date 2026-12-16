#!/bin/sh
# Root SSM entry point. No key, token or provider response goes into argv or logs.
set +x
set -eu
umask 077
cd /
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin
exec python3 -IB - "$@" <<'PY'
import base64
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time

BASE = Path("/etc/millwright-ushr")
APP = BASE / "activated"
PRIVATE = Path("/run/ushr-private")
OBSERVED = Path("/run/ushr-observe/session")
IMAGE = "ghcr.io/actions/actions-runner@sha256:f27b6b17cac3d21c17d5c04f785d5230fae2f5d728c1aecb2038bbcf2ad3eae7"
VERSION = "0.2.18"
BIN = Path("/usr/local/bin")
HASHES = {
    "ushr": "f1551c14c930d80927d1515ac8cb60ce69b44e9c4431f1ada8fc4aa2b419a98b",
    "ushr-controller": "dcffa343696e3a9d8d96411f46348f04f29540563116aba7ee720d4864bb4024",
    "ushr-agent": "e2fc864a9ed6b6b897f92db1c0208b47c4de608e4abaa00bd8e44e341d473f77",
}


def require(condition):
    if not condition:
        raise ValueError("invalid or unauthorized operation")


def run(*args, data=None, timeout=20):
    return subprocess.run(args, input=data, capture_output=True, check=True, timeout=timeout).stdout


def ok(*args):
    try:
        run(*args, timeout=6)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def write(path, data, group=None):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
        if group:
            import grp
            os.fchown(f.fileno(), 0, grp.getgrnam(group).gr_gid)
            os.fchmod(f.fileno(), 0o640)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def validate(c):
    require(re.fullmatch(r"[a-z][a-z0-9-]{0,62}", c["name"]))
    require(re.fullmatch(r"[a-z]{2}(-[a-z]+)+-[0-9]+", c["region"]))
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,49}", c["label"]))
    require(c["label"].lower() not in {"self-hosted", "linux", "windows", "macos", "x64", "arm64"})
    require(type(c["slots"]) is int and 1 <= c["slots"] <= 128)
    require(type(c["appId"]) is int and 0 <= c["appId"] < 2**63)
    require(re.fullmatch(r"(/[a-zA-Z0-9_.-]+)*", c["githubParameter"]))
    target, group, repos = c["target"], c["runnerGroupId"], c["trustedRepositories"]
    require(type(group) is int and isinstance(repos, list))
    org = target.split("/")[0]
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}", org))
    if "/" in target:
        require(group == 0 and not repos)
    else:
        require(group > 1 and 1 <= len(repos) <= 100 and len(set(x.lower() for x in repos)) == len(repos))
    for repo in repos or [target]:
        require(repo.startswith(org + "/") and re.fullmatch(r"[\w.-]{1,100}", repo.split("/", 1)[1], re.ASCII)
                and repo.split("/")[1] not in (".", ".."))


def choose(c, requested, previous):
    value = requested or previous or str(c["appId"])
    require(c["githubParameter"] and re.fullmatch(r"[1-9][0-9]{0,18}", value) and int(value) < 2**63)
    require((not c["appId"] or c["appId"] == int(value)) and (not previous or previous == value))
    return int(value)


def check_installation(c, app_id, installation):
    target = c["target"]
    repo = "/" in target
    require(installation["app_id"] == app_id and not installation.get("suspended_at")
            and installation["account"]["login"].lower() == target.split("/")[0].lower()
            and installation["repository_selection"] == "selected")
    permissions = installation["permissions"]
    grant = "administration" if repo else "organization_self_hosted_runners"
    require(permissions == {grant: "write", "actions": "read", "metadata": "read"})


def check_repositories(c, listing):
    approved = {name.lower() for name in c["trustedRepositories"] or [c["target"]]}
    require(listing["total_count"] == len(approved) == len(listing["repositories"])
            and all(r["private"] is True for r in listing["repositories"])
            and {r["full_name"].lower() for r in listing["repositories"]} == approved)


def check_group(c, group):
    require(group["id"] == c["runnerGroupId"] and group["visibility"] == "selected"
            and group["default"] is False and group["inherited"] is False
            and group["allows_public_repositories"] is False)


def authorize(c, app_id, api):
    repo = "/" in c["target"]
    path = ("/repos/" if repo else "/orgs/") + c["target"]
    installation = api(path + "/installation")
    check_installation(c, app_id, installation)
    access = api("/app/installations/" + str(int(installation["id"])) + "/access_tokens", create=True)["token"]
    check_repositories(c, api("/installation/repositories?per_page=100", access))
    if not repo:
        group_path = path + "/actions/runner-groups/" + str(c["runnerGroupId"])
        check_group(c, api(group_path, access))
        check_repositories(c, api(group_path + "/repositories?per_page=100", access))


def validate_key(c, app_id, version):
    # A systemd ExecStartPre with + can inherit the worker HOME.
    secret = json.loads(run("env", "-i", "HOME=/root", "PATH=" + os.environ["PATH"],
                            "AWS_CONFIG_FILE=/dev/null", "AWS_SHARED_CREDENTIALS_FILE=/dev/null", "aws", "ssm",
                            "get-parameter", "--name", c["githubParameter"] + ":" + str(version),
                            "--region", c["region"], "--with-decryption", "--output", "json",
                            "--no-cli-pager", timeout=45))["Parameter"]
    require(secret["Type"] == "SecureString" and secret["Name"] == c["githubParameter"]
            and secret["Version"] == version)
    key = secret["Value"].encode()
    run("openssl", "rsa", "-check", "-noout", "-passin", "pass:", data=key)

    def b64(value):
        return base64.urlsafe_b64encode(value).rstrip(b"=")

    now = int(time.time())
    message = b64(b'{"alg":"RS256","typ":"JWT"}') + b"." + b64(json.dumps(
        dict(iat=now - 60, exp=now + 300, iss=str(app_id))).encode())
    with tempfile.NamedTemporaryFile(dir="/run") as f:
        f.write(key)
        f.flush()
        sig = run("openssl", "dgst", "-sha256", "-sign", f.name, "-passin", "pass:", data=message)
    jwt = (message + b"." + b64(sig)).decode()

    def api(path, token=jwt, create=False):
        conn = http.client.HTTPSConnection("api.github.com", timeout=10)
        try:
            conn.request("POST" if create else "GET", path, b"{}" if create else None,
                         {"Authorization": "Bearer " + token, "User-Agent": "millwright-ushr",
                          "Accept": "application/vnd.github+json"})
            response = conn.getresponse()
            require(response.status == (201 if create else 200))
            return json.loads(response.read(4 << 20))
        finally:
            conn.close()

    authorize(c, app_id, api)
    return key


def config(c, app_id, token):
    target = c["target"]
    scope = dict(app_id=app_id, private_key_path=str(PRIVATE / "app.pem"),
                 scale_sets=[dict(name=c["label"], max_runners=c["slots"])])
    if "/" in target:
        owner, repo = target.split("/")
        targets = dict(repos=[dict(scope, owner=owner, repo=repo)])
    else:
        targets = dict(orgs=[dict(scope, name=target, runner_group_id=c["runnerGroupId"])])
    return dict(version="1", name=c["name"], controller_url="http://127.0.0.1:7080", token=token,
                metrics_listen="127.0.0.1:7081", labels=[c["label"]], source=dict(type="scaleset"),
                driver=dict(type="docker", runtime="docker", network="ushr-jobs", image=IMAGE,
                            capacity=c["slots"], build_cache=False, volumes=[], group_add=[], devices=[]),
                **targets)


def observation(raw, session, at):
    event = raw.decode(errors="replace").split(" ", 3)[-1].strip()
    if event.startswith("Getting next message lastMessageID="):
        return dict(session, last=at)
    if event.startswith("scale set listener exited, restarting "):
        return dict(session, last=0)
    if event.startswith("job completed scope="):
        return dict(session, completed=event.lower().endswith((" result=succeeded", " result=success")))


def monitor():
    # Only retain fixed markers from pinned ushr and actions/scaleset logs.
    # Never forward job names, repository information, JIT data or errors.
    OBSERVED.unlink(missing_ok=True)
    with subprocess.Popen([BIN / "ushr-agent", "--worker", "--config", PRIVATE / "agent.yaml"],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as child:
        session = dict(last=0, completed=False)
        for raw in child.stdout:
            update = observation(raw, session, int(time.time()))
            if update:
                session = update
                write(OBSERVED, json.dumps(session).encode())
    return 1


def metrics(port, token=""):
    con = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        con.request("GET", "/metrics", headers={"Authorization": "Bearer " + token})
        response = con.getresponse()
        if response.status == 200:
            return dict(line.split() for line in response.read(1048576).decode().splitlines()
                        if line.startswith("ushr_") and "{" not in line)
    except (OSError, http.client.HTTPException, ValueError):
        pass
    finally:
        con.close()
    return {}


def isolated():
    try:
        net, = json.loads(run("docker", "network", "inspect", "ushr-jobs"))
        return (net["Driver"] == "bridge" and net["Options"]["com.docker.network.bridge.name"] == "ushr-jobs"
                and net["Options"]["com.docker.network.bridge.enable_icc"] == "false"
                and run("docker", "info", "--format", "{{.LoggingDriver}}").strip() == b"none")
    except (ValueError, KeyError, subprocess.SubprocessError, OSError):
        return False


def guarded():
    if not ok("systemctl", "is-active", "--quiet", "ushr-guard.service"):
        return False
    try:
        table = run("nft", "list", "table", "inet", "ushr")
        return all(table.count(addr) >= 2 for addr in (b"169.254.169.254", b"fd00:ec2::254", b"ushr-jobs"))
    except (OSError, subprocess.SubprocessError):
        return False


def status(c, app):
    controller = ok("systemctl", "is-active", "--quiet", "ushr-controller.service") and ok(
        "curl", "--noproxy", "*", "-fsS", "http://127.0.0.1:7080/healthz")
    checks = {"controller": controller, "integrity": all(
        (BIN / name).is_file() and hashlib.sha256((BIN / name).read_bytes()).hexdigest() == digest
        for name, digest in HASHES.items()),
        "docker": ok("docker", "image", "inspect", IMAGE) and isolated(),
        "guard": guarded()}
    ready = all(checks.values())
    session = {}
    active = bool(app) and ok("systemctl", "is-active", "--quiet", "ushr-agent.service")
    if active:
        try:
            session = json.loads(OBSERVED.read_bytes())
        except (OSError, ValueError):
            pass
    agent = metrics(7081) if active else {}
    local = metrics(7080, json.loads((BASE / "controller.yaml").read_bytes())["token"]) if controller else {}
    listening = 0 <= time.time() - session.get("last", 0) < 180
    healthy = (active and listening and local.get("ushr_controller_agents_active") == "1"
               and agent.get("ushr_agent_slots_total") == str(c["slots"])
               and agent.get("ushr_agent_disk_blocked") == "0")
    return dict(**checks, version=VERSION, target=c["target"], label=c["label"], slots=c["slots"],
                appId=app.get("appId", c["appId"]), parameterVersion=app.get("version", 0),
                activated=bool(app), host_ready=ready, agent=active,
                job_ready=ready and healthy, completed=active and session.get("completed") is True)


def main(args):
    op = args[0] if args else "status"
    if op == "worker" and len(args) == 1 and os.getuid() != 0:
        return monitor()
    require(os.getuid() == 0)
    c = json.loads((BASE / "host.json").read_bytes())
    validate(c)
    app = json.loads(APP.read_bytes()) if APP.exists() else {}
    if op == "initialize" and len(args) == 1:
        require(not app)
        if not (BASE / "controller.yaml").exists():
            doc = dict(version="1", listen="127.0.0.1:7080", token=secrets.token_hex(32),
                       policy=dict(type="priority", aging=dict(boost_per_minute=1)),
                       dispatch_ledger_path="/var/lib/ushr-controller/dispatch.jsonl")
            write(BASE / "controller.yaml", json.dumps(doc).encode(), "ushr-controller")
        return 0
    if op == "prepare" and len(args) == 1:
        require(app and isolated() and guarded())
        uid = choose(c, "", str(app["appId"]))
        key = validate_key(c, uid, app["version"])
        require(hashlib.sha256(key).hexdigest() == app["fingerprint"])
        token = json.loads((BASE / "controller.yaml").read_bytes())["token"]
        write(PRIVATE / "app.pem", key, "ushr-agent")
        write(PRIVATE / "agent.yaml", json.dumps(config(c, uid, token)).encode(), "ushr-agent")
        return 0
    if op == "activate" and len(args) == 3:
        lock = open("/run/ushr-activate.lock", "a")
        fcntl.flock(lock, fcntl.LOCK_EX)
        app = json.loads(APP.read_bytes()) if APP.exists() else {}
        uid = choose(c, args[1], str(app.get("appId", "")))
        require(re.fullmatch(r"[1-9][0-9]{0,18}", args[2]))
        version = int(args[2])
        require(status(c, app)["host_ready"])
        key = validate_key(c, uid, version)
        proposed = dict(appId=uid, version=version, fingerprint=hashlib.sha256(key).hexdigest())
        if app and app != proposed:
            # Rekeying is a separate approved activation after a deliberate drain.
            require(version > app["version"]
                    and not ok("systemctl", "is-enabled", "--quiet", "ushr-agent.service")
                    and run("systemctl", "show", "ushr-agent.service",
                            "-p", "ActiveState", "--value").strip() == b"inactive"
                    and not run("docker", "ps", "-q", "--filter", "label=ushr=runner").strip())
        if app != proposed:
            write(APP, json.dumps(proposed).encode())
            app = proposed
        run("systemctl", "enable", "--now", "ushr-agent.service", timeout=95)
        for _ in range(20):
            if status(c, app)["job_ready"]:
                break
            time.sleep(1)
    else:
        require(op == "status" and len(args) <= 1)
    print(json.dumps(status(c, app), separators=(",", ":")))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception:
        sys.exit("ushr operation failed. Check the approved target, App permissions, host and parameter.")
PY
