"""Verify the actual encrypted S3 version in a pinned local container. Never mount the live authority."""

import base64
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import tempfile
import time

import factory_cloud as cloud
from factory_common import SCRIPTS, encode, read, require, run, save, valid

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
    require(len(lines) == 1 and lines[0].startswith("AGE-SECRET-KEY-1"), "single_age_identity_required")
    data = lines[0] + "\n"
    public = run(["age-keygen", "-y"], "invalid_age_identity", input=data.encode()).decode().strip()
    require(public == recipient, "wrong_recovery_identity")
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


def rehearse(cmd, latest, identity, marker, archive, *, routine=None):
    with archive.open("rb") as source:
        require(hashlib.file_digest(source, "sha256").hexdigest() == latest["sha256"], "download_mismatch")
        source.seek(0)
        # No keys in argv, logs, environment, volumes, image layers or host-side temporary files.
        request = dict(identity=identity, marker=marker, controller=latest["controller"], sha256=latest["sha256"])
        if routine:
            request["routine"] = routine
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                proc.stdin.write(encode(request) + b"\n")
                for data in iter(lambda: source.read(1024 * 1024), b""):
                    proc.stdin.write(data)
                output = proc.communicate(timeout=1800)[0]
            finally:
                if proc.poll() is None:
                    proc.kill()
            require(not proc.returncode, "isolated_restore_failed")
    proof = json.loads(output)
    require(proof["paused"] is True and proof["controller"] == latest["controller"]
            and proof["sha256"] == latest["sha256"] and all(type(proof[k]) is int and proof[k] >= 0
            for k in ("events", "detached", "uncertain")) and proof["events"] > 0, "invalid_restore_proof")
    keys = ["paused", "sha256", "controller", "events", "detached", "uncertain"]
    if routine:
        keys += ["projects", "mirrors", "reference_conflicts"]
        require(all(type(proof[k]) is int and proof[k] >= 0 for k in keys[-3:]), "invalid_restore_proof")
        require(valid("[a-f0-9]{64}", proof["heads_sha256"]), "invalid_restore_proof")
        keys.append("heads_sha256")
    return {k: proof[k] for k in keys}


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
