"""Verify the actual encrypted S3 version in a pinned local container. Never mount the live authority."""

import base64
import hashlib
import json
import os
from pathlib import Path
import selectors
import shlex
import stat
import subprocess
import tempfile
import time

import factory_cloud as cloud
from factory_common import AGE_IDENTITY, AGE_RECIPIENT, Invalid, SCRIPTS, encode, read, require, run, save, valid

# A copy of the active writer marker can validate a drill but must never authorize live failover.
# Only its digest is required for the lock, never the controller's writer token.
MARKER = """
import base64,json,pathlib,re,subprocess,sys
base=pathlib.Path("/srv/millwright")
auth=pathlib.Path(json.loads((base/"home/writer.json").read_bytes())["path"])
if (auth.parent!=base/".mw-fences" or auth.resolve()!=auth or not re.fullmatch("[a-f0-9]{32}",auth.name)
        or auth.stat().st_size!=64 or not re.fullmatch("[a-f0-9]{64}",auth.read_text())):
    raise SystemExit(1)
data=json.dumps(dict(name=auth.name,marker=auth.read_text())).encode()
print(json.dumps(dict(marker=base64.b64encode(subprocess.check_output(["age","-r",sys.argv[1]],input=data)).decode())))
"""


def key(path, recipient):
    st = path.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077
            and st.st_nlink == 1 and st.st_size < 4096, "private_recovery_identity_required")
    lines = [s for s in path.read_text().splitlines() if s and not s.startswith("#")]
    require(len(lines) == 1 and valid(AGE_IDENTITY, lines[0]), "single_age_identity_required")
    data = lines[0] + "\n"
    public = run(["age-keygen", "-y"], "invalid_age_identity", input=data.encode()).decode().strip()
    require(valid(AGE_RECIPIENT, public) and public == recipient, "wrong_recovery_identity")
    return data


def container(image):
    require(valid("sha256:[0-9a-f]{64}", image), "trusted_local_image_id_required")
    endpoint = os.getenv("DOCKER_HOST") or run(
        ["docker", "context", "inspect", "--format", "{{ .Endpoints.docker.Host }}"],
        "local_docker_required").decode().strip()
    require(endpoint.startswith("unix:///") and stat.S_ISSOCK(Path(endpoint[7:]).stat().st_mode),
            "local_docker_required")
    cmd = ["docker", "--host", endpoint]
    info = json.loads(run([*cmd, "image", "inspect", image], "local_image_required"))[0]
    require(info["Id"] == image and info["Os"] == "linux" and not info["Config"].get("Volumes"),
            "untrusted_recovery_image")
    return isolated_command(cmd, image)


def isolated_command(cmd, image):
    return [*cmd, "run", "--rm", "-i", "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--log-driver=none", "--user=10001:10001",
            "--tmpfs=/tmp:mode=1777", "--tmpfs=/srv/millwright:mode=0700,uid=10001,gid=10001,size=1m",
            "--entrypoint=python3", image, "-IB", "-c", (SCRIPTS / "recovery_guest.py").read_text()]


def transfer(proc, source, request, timeout, *, handoff=None):
    """The restore deadline includes backpressure while sending a large archive."""
    end = time.monotonic() + timeout
    fd = proc.stdin.fileno()
    os.set_blocking(fd, False)
    chunk = encode(request) + b"\n"
    remaining = request.get("routine", {}).get("storage", {}).get("incoming")
    require((remaining is None and handoff is None) or
            (callable(handoff) and type(remaining) is int and remaining > 0), "invalid_trial_handoff")
    try:
        with selectors.DefaultSelector() as ready:
            ready.register(fd, selectors.EVENT_WRITE)
            while chunk:
                pending = memoryview(chunk)
                while pending:
                    left = end - time.monotonic()
                    require(left > 0 and ready.select(left), "isolated_restore_timeout")
                    try:
                        written = os.write(fd, pending)
                    except BlockingIOError:
                        continue
                    require(written > 0, "isolated_restore_failed")
                    pending = pending[written:]
                if remaining is None:
                    chunk = source.read(1024 * 1024)
                elif remaining == 0:
                    break
                else:
                    # Do not deliver the last block until the disposable host copy is gone.
                    block = min(1024 * 1024, remaining)
                    chunk = source.read(block)
                    require(len(chunk) == block, "trial_length_changed")
                    remaining -= block
                    if remaining == 0:
                        require(source.read(1) == b"", "trial_length_changed")
                        handoff(source)
                        require(source.closed, "trial_still_open")
        output = proc.communicate(timeout=max(0, end - time.monotonic()))[0]
    except BrokenPipeError:
        raise Invalid("isolated_restore_failed") from None
    except subprocess.TimeoutExpired:
        raise Invalid("isolated_restore_timeout") from None
    require(not proc.returncode, "isolated_restore_failed")
    return output


def rehearse(cmd, latest, identity, marker, archive, *, routine=None, handoff=None):
    with archive.open("rb") as source:
        require(hashlib.file_digest(source, "sha256").hexdigest() == latest["sha256"], "download_mismatch")
        source.seek(0)
        # No keys in argv, logs, environment, volumes, image layers or host-side temporary files.
        request = dict(identity=identity, marker=marker, controller=latest["controller"], sha256=latest["sha256"])
        if routine:
            request["routine"] = routine
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                output = transfer(proc, source, request, 1800, handoff=handoff)
            finally:
                if proc.poll() is None:
                    proc.kill()
    return verify_proof(json.loads(output), latest, routine)


def reconciliation_counts(proof):
    """Preserve known unresolved work even in an older, incomplete receipt."""
    counts = {}
    for name in ("uncertain", "detached", "publications", "reference_conflicts"):
        value = proof.get(name)
        counts[name] = value if type(value) is int and value >= 0 else None
    return counts


def verify_proof(proof, latest, routine):
    require(isinstance(proof, dict) and proof.get("paused") is True and proof.get("controller") == latest["controller"]
            and proof.get("sha256") == latest["sha256"] and type(proof.get("events")) is int and proof["events"] > 0,
            "invalid_restore_proof")
    counts = reconciliation_counts(proof)
    require(None not in counts.values(), "invalid_restore_proof")
    keys = ["paused", "sha256", "controller", "events", *counts]
    if routine:
        keys += ["projects", "mirrors"]
        require(all(type(proof.get(k)) is int and proof[k] >= 0 for k in keys[-2:]), "invalid_restore_proof")
        require(valid("[a-f0-9]{64}", proof["heads_sha256"]), "invalid_restore_proof")
        keys.append("heads_sha256")
        validate_audit(latest.get("snapshot_audit"), proof)
        keys.append("snapshot_audit")
        if "storage" in routine:
            validate_storage(routine, proof.get("storage"))
            keys.append("storage")
    return {k: proof[k] for k in keys}


def validate_audit(source, proof):
    require(isinstance(source, dict) and set(source) == {"count", "head"}
            and type(source["count"]) is int and 0 < source["count"] < proof.get("events", 0)
            and valid("[0-9a-f]{64}", source["head"])
            and encode(proof.get("snapshot_audit")) == encode(source), "snapshot_audit_mismatch")


def validate_storage(routine, observed):
    expected = routine["storage"]
    if "incoming" in expected:
        require(isinstance(observed, dict) and type(observed.get("ready")) is int
                and observed["ready"] >= expected["required"], "invalid_guest_storage_proof")
        expected = dict(expected, ready=observed["ready"])
    require(routine.get("disk") is True and isinstance(observed, dict)
            and type(observed.get("start")) is int and observed["start"] >= expected["required"]
            and type(observed.get("finish")) is int and observed["finish"] >= expected["reserve"]
            and encode(observed) == encode(dict(expected, start=observed["start"], finish=observed["finish"])),
            "invalid_guest_storage_proof")


def drill(path, c, receipt, image, identity):
    from factory_recovery import check, storage_check
    cmd = container(image)
    settings = read(path / "recovery.json")
    latest = check(path, c, receipt, storage_check(path, c, receipt), settings["recipient"], "status")
    secret = key(identity, latest["recipient"])
    extract = shlex.join(["runuser", "-u", "millwright", "--", "/usr/bin/python3", "-IB", "-c",
                          MARKER, latest["recipient"]])
    sealed = cloud.remote(c, receipt, extract)["marker"]
    require(0 < len(base64.b64decode(sealed, validate=True)) < 2048, "invalid_authority_copy")
    with tempfile.TemporaryDirectory(dir=path) as tmp:
        archive = Path(tmp) / "source.age"
        cloud.aws(c, "s3api", "get-object", "--bucket", latest["bucket"], "--key", latest["key"],
                  "--expected-bucket-owner", c["account"], "--version-id=" + latest["version"], str(archive))
        proof = rehearse(cmd, latest, secret, sealed, archive)
    proof.update(observed=int(time.time()), image=image, approval=settings["approval"], version=latest["version"])
    save(path / "recovery-drill.json", proof)
    return proof
