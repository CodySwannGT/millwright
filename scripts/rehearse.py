"""Unattended local backup rehearsal. The custodian's private identity stays offline."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
import tempfile
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import recovery_drill
from factory_common import Invalid, VERSION, encode, private, read, require, run, valid


def command(cmd, parent, disk):
    flags = ["--ulimit=core=0", "--pids-limit=128", "--cpus=1"]
    if disk:
        flags += ["--mount=type=volume,destination=/scratch", "--memory=1g", "--memory-swap=1g"]
    if parent != Path("/srv/millwright") and not parent.is_relative_to("/tmp"):
        require(":" not in str(parent) and "," not in str(parent), "unsupported_authority_path")
        flags += [f"--tmpfs={parent}/.mw-fences:mode=0700,uid=10001,gid=10001,size=1m"]
    pos = cmd.index("--entrypoint=python3")
    return [*cmd[:pos], *flags, *cmd[pos:]]


PROBE = """
import os, subprocess, sys
if os.getuid()!=10001 or not any(' /tmp tmpfs ' in row for row in open('/proc/mounts')):
    sys.exit(1)
if sys.argv[1]=='disk' and (os.stat('/scratch').st_uid!=10001 or not os.access('/scratch', os.W_OK)):
    sys.exit(1)
for name in ('git','age'):
    subprocess.run([name,'--version'],check=True,stdout=subprocess.DEVNULL)
print(subprocess.check_output(['millwright','--version']).decode().strip())
"""


def exercise(controller, image, output, recipient, disk):
    home = Path(os.environ["MW_HOME"]).resolve()
    private(home)
    require(valid("[a-f0-9]{32}", controller) and valid("age1[a-z0-9]+", recipient), "invalid_binding")
    require(output.is_absolute() and output == output.resolve() and not output.is_relative_to(home)
            and not output.exists(), "new_private_output_required")
    private(output.parent)
    version = "millwright " + VERSION
    require(run(["millwright", "--version"], "missing_controller").decode().strip() == version,
            "controller_version_changed")
    cmd = command(recovery_drill.container(image), home.parent, disk)
    probe = run([*cmd[:-1], PROBE, "disk" if disk else "memory"], "unusable_drill_image")
    require(probe.decode().strip() == version, "drill_version_changed")

    # Read a copy of the authority marker. The isolated guest never receives writer.json.
    authority = Path(read(home / "writer.json")["path"])
    require(authority.parent == home.parent / ".mw-fences" and authority.resolve() == authority
            and valid("[a-f0-9]{32}", authority.name), "invalid_writer")
    marker = authority.read_text()
    require(valid("[a-f0-9]{64}", marker), "invalid_writer")
    key = run(["age-keygen"], "generate_identity")
    once = run(["age-keygen", "-y"], "invalid_identity", input=key).decode().strip()
    sealed = run(["age", "-r", once], "seal_marker", input=encode(dict(name=authority.name, marker=marker)))
    request = "rehearse-" + uuid.uuid4().hex
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        sibling = Path(temp) / "drill.age"
        args = dict(output=str(output), recipient=recipient, rehearsal=dict(output=str(sibling), recipient=once))
        body = encode(dict(schema=1, op="backup", target=controller, request=request, args=args))
        response = json.loads(run(["millwright", "rpc"], "backup_failed", timeout=3600, input=body))
        require(response["ok"] and response["instance"] == controller and response["request"] == request,
                "backup_binding_changed")
        archive = response["result"]
        trial = archive["rehearsal"]
        with output.open("rb") as f:
            require(archive["output"] == str(output) and archive["recipient"] == recipient
                    and hashlib.file_digest(f, "sha256").hexdigest() == archive["sha256"] != trial["sha256"]
                    and output.stat().st_size == archive["bytes"] and sibling.stat().st_size == trial["bytes"],
                    "archive_readback_failed")
        routine = dict(version=version, disk=disk, parent=str(home.parent))
        proof = recovery_drill.rehearse(cmd, dict(trial, controller=controller), key.decode(),
                                        base64.b64encode(sealed).decode(), sibling, routine=routine)
    require(authority.read_text() == marker, "live_authority_changed")
    return dict(ok=True, scope="same_snapshot_separate_identity", image=image, version=version,
                request=request, archive=archive, drill=proof, observed=int(time.time()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("controller", "image", "recipient"):
        parser.add_argument("--" + field, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--disk", action="store_true", help="use an anonymous Docker volume for the bulk data")
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        print(json.dumps(exercise(**vars(parser.parse_args()))))
    except (Invalid, OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        print(json.dumps(dict(ok=False, reason=str(exc) if isinstance(exc, Invalid) else "rehearsal_failed")))
        raise SystemExit(1)
