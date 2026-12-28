"""Unattended local backup rehearsal. The custodian's private identity stays offline."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import resource
import stat
import subprocess
import sys
import tempfile
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import recovery_drill
import rehearsal_storage
from factory_common import Invalid, VERSION, encode, private, read, require, run, sha, valid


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
import json, os, subprocess, sys
if os.getuid()!=10001 or not any(' /tmp tmpfs ' in row for row in open('/proc/mounts')):
    sys.exit(1)
if sys.argv[1]=='disk' and (os.stat('/scratch').st_uid!=10001 or not os.access('/scratch', os.W_OK)):
    sys.exit(1)
for name in ('git','age'):
    subprocess.run([name,'--version'],check=True,stdout=subprocess.DEVNULL)
version = subprocess.check_output(['millwright','--version']).decode().strip()
if sys.argv[2:]==['volume']:
    print(json.dumps(dict(version=version, device=os.stat('/scratch').st_dev,
                          filesystem=os.statvfs('/scratch').f_fsid)))
else:
    print(version)
"""


def preflight(image, parent, disk, version, plan):
    cmd = command(recovery_drill.container(image), parent, disk)
    flags = ["volume"] if plan else []
    probe = run([*cmd[:-1], PROBE, "disk" if disk else "memory", *flags], "unusable_drill_image")
    if plan:
        guest = plan["guest"]
        expected = dict(version=version, device=guest["device"], filesystem=guest["filesystem"])
        require(encode(json.loads(probe)) == encode(expected), "guest_volume_changed")
    else:
        require(probe.decode().strip() == version, "drill_version_changed")
    return cmd


def check_retained(output, before):
    current = output.lstat()
    require(stat.S_ISREG(current.st_mode) and current.st_nlink == before.st_nlink == 1
            and os.path.samestat(before, current) and before.st_size == current.st_size
            and before.st_mtime_ns == current.st_mtime_ns and before.st_ctime_ns == current.st_ctime_ns,
            "retained_archive_changed")


def exercise(controller, image, output, recipient, disk, staging_plan=None, approve=None, *, handoff_plan=None):
    home = Path(os.environ["MW_HOME"]).resolve()
    private(home)
    require(valid("[a-f0-9]{32}", controller) and valid("age1[a-z0-9]+", recipient), "invalid_binding")
    require(output.is_absolute() and output == output.resolve() and not output.is_relative_to(home)
            and not output.exists(), "new_private_output_required")
    private(output.parent)
    require(staging_plan is None or handoff_plan is None, "conflicting_storage_plans")
    path = handoff_plan if handoff_plan is not None else staging_plan
    require(path is not None or approve is None, "missing_staging_plan")
    plan = None
    storage = {}
    if path is not None:
        plan = rehearsal_storage.propose(path, home, controller, image, output, recipient, disk,
                                         handoff=handoff_plan is not None)
        approval = sha(encode(plan))
        if approve is None:
            return dict(scope="preview", plan=plan, approval=approval)
        require(approval == approve, "staging_approval_changed")
        storage = dict(approval=approval, plan=plan)
        storage["before"] = rehearsal_storage.check(plan, "capture")
    version = "millwright " + VERSION
    require(run(["millwright", "--version"], "missing_controller").decode().strip() == version,
            "controller_version_changed")
    cmd = preflight(image, home.parent, disk, version, plan)

    # Read a copy of the authority marker. The isolated guest never receives writer.json.
    authority = Path(read(home / "writer.json")["path"])
    require(authority.parent == home.parent / ".mw-fences" and authority.resolve() == authority
            and valid("[a-f0-9]{32}", authority.name), "invalid_writer")
    marker = authority.read_text()
    require(valid("[a-f0-9]{64}", marker), "invalid_writer")
    key = run(["age-keygen"], "generate_identity")
    once = run(["age-keygen", "-y"], "invalid_identity", input=key).decode().strip()
    sealed = run(["age", "-r", once], "seal_marker", input=encode(dict(name=authority.name, marker=marker)))
    request = plan["spec"]["request"] if plan else "rehearse-" + uuid.uuid4().hex
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        sibling = Path(temp) / "drill.age"
        args = dict(output=str(output), recipient=recipient, rehearsal=dict(output=str(sibling), recipient=once))
        if plan:
            if plan["op"] == "backup.staged":
                args.update(scratch=plan["scratch"], material=plan["material"], expansion=plan["expansion"])
            storage["capture"] = rehearsal_storage.check(plan, "capture")
        body = encode(dict(schema=1, op=plan["op"] if plan else "backup", target=controller, request=request, args=args))
        response = json.loads(run(["millwright", "rpc"], "backup_failed", timeout=3600, input=body))
        require(response["ok"] is True and response["instance"] == controller and response["request"] == request,
                "backup_binding_changed")
        archive = response["result"]
        trial = archive["rehearsal"]
        with output.open("rb") as f:
            if handoff_plan is not None:
                retained = os.fstat(f.fileno())
            require(archive["output"] == str(output) and archive["recipient"] == recipient
                    and hashlib.file_digest(f, "sha256").hexdigest() == archive["sha256"] != trial["sha256"]
                    and output.stat().st_size == archive["bytes"] and sibling.stat().st_size == trial["bytes"],
                    "archive_readback_failed")
        routine = dict(version=version, disk=disk, parent=str(home.parent))
        # Compare outside the guest. Do not give it the expected audit result.
        expected = dict(trial, controller=controller, snapshot_audit=archive["snapshot_audit"])
        if plan:
            rehearsal_storage.captured(plan, archive)
            storage["restore"] = rehearsal_storage.check(plan, "restore")
            routine["storage"] = plan["guest"]
        handoff = None
        if handoff_plan is not None:
            routine["storage"] = dict(plan["guest"], incoming=trial["bytes"])

            def handoff(source):
                # Only the sibling in this invocation's private temporary directory.
                # Never remove the retained archive or a caller-selected recovery source.
                check_retained(output, retained)
                info = os.fstat(source.fileno())
                require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == trial["bytes"]
                        and info.st_dev == plan["guest"]["device"] and os.path.samestat(info, sibling.lstat())
                        and not os.path.samestat(info, retained), "trial_binding_changed")
                sibling.unlink()
                require(os.fstat(source.fileno()).st_nlink == 0, "trial_still_linked")
                source.close()
                storage["handoff"] = rehearsal_storage.check(plan, "handoff")

        proof = recovery_drill.rehearse(cmd, expected, key.decode(), base64.b64encode(sealed).decode(),
                                        sibling, routine=routine, handoff=handoff)
        if handoff is not None:
            require("handoff" in storage and not sibling.exists(), "incomplete_trial_handoff")
            check_retained(output, retained)
    if plan:
        storage["done"] = rehearsal_storage.check(plan, "done")
    require(authority.read_text() == marker, "live_authority_changed")
    return dict(ok=True, scope="same_snapshot_separate_identity", image=image, version=version,
                request=request, archive=archive, drill=proof, observed=int(time.time()),
                **({"storage": storage} if plan else {}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("controller", "image", "recipient"):
        parser.add_argument("--" + field, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--disk", action="store_true", help="use an anonymous Docker volume for the bulk data")
    parser.add_argument("--staging-plan", type=Path, help="preview one Linux disk rehearsal using a separate volume")
    parser.add_argument("--handoff-plan", type=Path, help="preview a disk rehearsal that closes its trial copy before restore")
    parser.add_argument("--approve", help="apply the reviewed storage plan digest")
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        print(json.dumps(exercise(**vars(parser.parse_args()))))
    except (Invalid, OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        print(json.dumps(dict(ok=False, reason=str(exc) if isinstance(exc, Invalid) else "rehearsal_failed")))
        raise SystemExit(1)
