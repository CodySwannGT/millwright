"""Optional application recovery on an existing AWS factory. No controller replacement."""

import base64
from datetime import datetime
import hashlib
import io
import json
import lzma
import os
from pathlib import Path
import tarfile
import time

from aws_archive import PART, PARTS, SINGLE
import factory_cloud as cloud
from factory_common import AGE_RECIPIENT, Invalid, SCRIPTS, encode, run, read, require, save, sha, valid

KEY = "controller/state.age"
RETENTION = 14
DONE = ("CREATE_COMPLETE", "UPDATE_COMPLETE")
COMMAND = 15000
# The largest export one PUT can carry, for uploaders approved without multipart.
LIMIT = 5 * 1024**3
# A stop describes a run. The agent may already have set a file aside.
RETENTION_STOP = "The producer stopped after counting more than four managed names. "
RETENTION_GUIDE = "See docs/factory-recovery.md#retention-blocked."
# Named stops an uploader can report for its latest failed run.
STEPS = dict(
    retention_blocked=(RETENTION_STOP + "Preserve pending exports and verify the producer before inspection. "
                       + RETENTION_GUIDE),
    archive_exceeds_upload_limit="The export exceeds the multipart upload limit. Reduce retained data before retry.",
    archive_unconfirmed="No S3 version matches the unconfirmed multipart export. Inspect the bucket before retry.")


def template(role, name):
    """Keep a last good version even when a host disappears. The host can only append."""
    require(valid(r"[a-zA-Z0-9+=,.@_-]{1,64}", role), "invalid_factory_role")
    bucket = dict(
        PublicAccessBlockConfiguration=dict(BlockPublicAcls=True, IgnorePublicAcls=True, BlockPublicPolicy=True,
                                            RestrictPublicBuckets=True),
        OwnershipControls=dict(Rules=[dict(ObjectOwnership="BucketOwnerEnforced")]),
        BucketEncryption=dict(ServerSideEncryptionConfiguration=[
            dict(ServerSideEncryptionByDefault=dict(SSEAlgorithm="AES256"))]),
        VersioningConfiguration=dict(Status="Enabled"),
        LifecycleConfiguration=dict(Rules=[dict(Id="PreviousExports", Status="Enabled", Prefix=KEY,
                                                 NoncurrentVersionExpiration=dict(NoncurrentDays=RETENTION),
                                                 AbortIncompleteMultipartUpload=dict(DaysAfterInitiation=1))]))
    # Multipart uploads use PutObject. Only the abort needs its own grant.
    statement = dict(Effect="Allow", Action=["s3:PutObject", "s3:AbortMultipartUpload"],
                     Resource={"Fn::Join": ["", [{"Fn::GetAtt": ["Archive", "Arn"]}, "/" + KEY]]},
                     Condition=dict(Bool={"aws:SecureTransport": "true"}))
    policy = dict(PolicyName="MillwrightExport-" + name, Roles=[role],
                  PolicyDocument=dict(Version="2012-10-17", Statement=[statement]))
    return dict(Resources=dict(Archive=dict(Type="AWS::S3::Bucket", DeletionPolicy="Retain",
                                            UpdateReplacePolicy="Retain", Properties=bucket),
                               Writer=dict(Type="AWS::IAM::Policy", Properties=policy)),
                Outputs=dict(Bucket=dict(Value=dict(Ref="Archive"))))


def target(path, c):
    require(c["provider"] == "aws", "aws_only")
    receipt = read(path / "deployment.json")
    require(receipt["name"] == path.name and receipt["config"] == sha(encode(c))
            and valid(r"[a-f0-9]{32}", receipt.get("controller")), "run_factory_status")
    cloud.confirm(c, receipt)
    return receipt


def proposal(path, c, receipt, existing):
    role = cloud.aws(c, "cloudformation", "describe-stack-resource", "--stack-name", receipt["id"],
                     "--logical-resource-id", "HostRole")["StackResourceDetail"]
    require(role["StackId"] == receipt["id"] and role["ResourceType"] == "AWS::IAM::Role",
            "unexpected_factory_role")
    body = template(role["PhysicalResourceId"], path.name)
    save(path / "recovery-template.json", body)
    plan = dict(stack="millwright-recovery-" + path.name, deployment=receipt["id"], region=c["region"],
                account=c["account"], controller=receipt["controller"], role=role["PhysicalResourceId"],
                template=sha(encode(body)), object=KEY, retain_previous_days=RETENTION, abort_incomplete_days=1,
                effect="Private retained S3 bucket. Grant the factory role only PutObject and AbortMultipartUpload "
                       "on one key over TLS.",
                cost="S3 usage including each full version and requests. Current version retained until removed.")
    previous = None
    if existing.get("bucket") and existing.get("template") != plan["template"]:
        # A stack created before multipart support. Update it in place, keeping the bucket.
        previous = existing["approval"]
    elif existing.get("bucket") and "updated_from" in existing:
        # A confirmed update keeps its identity, so a replay shows the same proposal and digest.
        previous = existing["updated_from"]
    if previous:
        plan.update(previous=previous, stack=existing["id"], bucket=existing["bucket"],
                    effect="Update the recovery stack in place. Allow aborting an incomplete upload of one key and "
                           "remove incomplete uploads after one day. Bucket, versions and retention stay.")
    return plan, body


def stack_template(c, stack):
    body = cloud.aws(c, "cloudformation", "get-template", "--stack-name", stack,
                     "--template-stage", "Original")["TemplateBody"]
    return sha(encode(json.loads(body) if isinstance(body, str) else body))


def update(file, c, existing, plan, body, digest):
    require(existing["deployment"] == plan["deployment"], "recovery_stack_mismatch")
    # Already recorded: recheck read only. The stack's tag then equals the record, so never update again.
    confirmed = existing["approval"] == digest
    row = cloud.stack(c, existing["id"])
    require(row and row["StackId"] == existing["id"], "recovery_stack_missing")

    def tag():
        return {t["Key"]: t["Value"] for t in row.get("Tags", [])}.get("MillwrightPlan")

    if not confirmed and tag() == plan["previous"] and row["StackStatus"] in DONE:
        # A repeated token cannot start a second update.
        cloud.aws(c, "cloudformation", "update-stack", "--stack-name", existing["id"],
                  "--template-body", encode(body).decode(), "--capabilities", "CAPABILITY_IAM",
                  "--client-request-token", digest, "--tags", "Key=MillwrightPlan,Value=" + digest)
        row = cloud.stack(c, existing["id"])
    if row["StackStatus"] in ("UPDATE_IN_PROGRESS", "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS"):
        return dict(state="updating", next="Repeat this storage approval to confirm the update.")
    require(tag() == digest and row["StackStatus"] == "UPDATE_COMPLETE"
            and any(o["OutputKey"] == "Bucket" and o["OutputValue"] == existing["bucket"] for o in row["Outputs"])
            and stack_template(c, existing["id"]) == plan["template"], "inspect_recovery_stack")
    entry = dict(existing, approval=digest, template=plan["template"], multipart=True, updated_from=plan["previous"])
    if entry != existing:
        save(file, entry)
    return dict(entry, state="updated", next="Preview a new schedule to send exports above 4 GiB in parts.")


def storage(path, c, receipt, approval):
    file = path / "recovery-storage.json"
    existing = read(file) if file.exists() else {}
    plan, body = proposal(path, c, receipt, existing)
    digest = sha(encode(plan))
    if approval is None:
        return dict(proposal=plan, plan_sha256=digest)
    require(approval == digest, "approval_mismatch")
    if "previous" in plan:
        return update(file, c, existing, plan, body, digest)
    require(existing.get("approval", digest) == digest, "storage_plan_changed")
    row = cloud.stack(c, existing.get("id", plan["stack"]))
    if not row:
        require("id" not in existing, "recovery_stack_missing")
        result = cloud.aws(c, "cloudformation", "create-stack", "--stack-name", plan["stack"],
                           "--template-body", encode(body).decode(), "--capabilities", "CAPABILITY_IAM",
                           "--client-request-token", digest, "--tags", "Key=MillwrightPlan,Value=" + digest)
        save(file, dict(id=result["StackId"], approval=digest))
        row = cloud.stack(c, result["StackId"])
    require(row and cloud.owned(row, digest) == existing.get("id", row["StackId"]), "recovery_stack_mismatch")
    entry = dict(id=row["StackId"], approval=digest, deployment=receipt["id"])
    if row["StackStatus"] == "CREATE_IN_PROGRESS":
        save(file, entry)
        return dict(state="creating", next="Repeat this storage approval to confirm the stack.")
    require(row["StackStatus"] == "CREATE_COMPLETE", "inspect_recovery_stack")
    bucket = next(o["OutputValue"] for o in row["Outputs"] if o["OutputKey"] == "Bucket")
    entry.update(bucket=bucket, ready_after=int(datetime.fromisoformat(row["CreationTime"]).timestamp()) + 960,
                 template=plan["template"], multipart=True)
    save(file, entry)
    return dict(entry, state="created", next="Allow S3 versioning to propagate before scheduling exports.")


def storage_check(path, c, receipt):
    entry = read(path / "recovery-storage.json")
    require(entry.get("bucket") and entry["deployment"] == receipt["id"], "finish_storage_first")
    row = cloud.stack(c, entry["id"])
    require(row and cloud.owned(row, entry["approval"]) == entry["id"] and row["StackStatus"] in DONE
            and any(o["OutputKey"] == "Bucket" and o["OutputValue"] == entry["bucket"] for o in row["Outputs"]),
            "recovery_stack_changed")
    # An update is only accepted when the stack still has the reviewed template.
    require(row["StackStatus"] == "CREATE_COMPLETE" or stack_template(c, entry["id"]) == entry.get("template"),
            "recovery_stack_changed")
    multipart = entry.get("multipart") is True
    for action, check in (
        ("get-bucket-versioning", lambda r: r.get("Status") == "Enabled"),
        ("get-public-access-block", lambda r: len(r["PublicAccessBlockConfiguration"]) == 4
         and all(r["PublicAccessBlockConfiguration"].values())),
        ("get-bucket-lifecycle-configuration", lambda r: len(r["Rules"]) == 1 and r["Rules"][0]["Status"] == "Enabled"
         and r["Rules"][0].get("NoncurrentVersionExpiration", {}).get("NoncurrentDays") == RETENTION
         and "Expiration" not in r["Rules"][0] and
         r["Rules"][0].get("Filter", r["Rules"][0]).get("Prefix") == KEY and
         (not multipart or r["Rules"][0].get("AbortIncompleteMultipartUpload", {}).get("DaysAfterInitiation") == 1)),
    ):
        response = cloud.aws(c, "s3api", action, "--bucket", entry["bucket"], "--expected-bucket-owner", c["account"])
        require(check(response), "recovery_bucket_changed")
    return entry


def staging_policy(policy, ceiling=LIMIT):
    fields = {"material", "data_reserve", "data_device", "output_inode"}
    volumes = {"data_filesystem", "scratch_filesystem"}
    require(isinstance(policy, dict) and set(policy) == fields | volumes | {"scratch"}
            and all(type(policy[k]) is int and 0 < policy[k] < 2**64 for k in volumes)
            and policy["data_filesystem"] != policy["scratch_filesystem"], "invalid_archive_staging")
    scratch = policy["scratch"]
    numbers = {"device", "inode", "reserve", "limit"}
    require(isinstance(scratch, dict) and set(scratch) == numbers | {"directory"}
            and isinstance(scratch["directory"], str) and 0 < len(scratch["directory"].encode()) <= 512
            and "\x00" not in scratch["directory"] and all(type(n) is int and 0 < n < 2**63 for n in
            [*(policy[k] for k in fields), *(scratch[k] for k in numbers)]), "invalid_archive_staging")
    folder = Path(scratch["directory"])
    bound = scratch["limit"]
    require(folder.anchor == "/" and len(folder.parts) > 1 and ".." not in folder.parts
            and str(folder) == scratch["directory"] and scratch["device"] != policy["data_device"]
            and policy["data_reserve"] + ceiling < 2**63
            and bound + (bound + 49) // 50 + (16 << 20) <= ceiling, "invalid_archive_staging")
    return policy


def scripts(staging=None, ceiling=LIMIT):
    producer = (SCRIPTS / "aws_backup.py").read_bytes()
    if staging is not None:
        # Only hexadecimal digits cross into the standalone producer program.
        data = encode(staging_policy(staging, ceiling)).hex().encode("ascii")
        marker = b"\nSTAGING = None\n"
        require(producer.count(marker) == 1, "producer_template_changed")
        producer = producer.replace(marker, b'\nSTAGING = json.loads(bytes.fromhex("' + data + b'"))\n')
    return {"produce.py": producer, "upload.py": (SCRIPTS / "aws_archive.py").read_bytes()}


def command(files, cfg, mode, installed=None, helper=None, replacing=None):
    invocation = f'/usr/bin/python3 -IB "$d/upload.py" {mode}'
    names = {"upload.py", "produce.py"}
    require(set(files) == names, "invalid_recovery_script")
    if installed is not None:
        require(mode in ("status", "upgrade", "confirm", "uploader") and valid("[0-9a-f]{64}", installed)
                and (mode == "uploader") == (replacing is not None), "invalid_recovery_command")
        if helper != (SCRIPTS / "aws_producer.py").read_bytes():
            # An earlier helper can only check or confirm a change approved with it. It needs the uploader sent.
            require(mode in ("status", "confirm"), "invalid_recovery_command")
            files, args = {"upload.py": files["upload.py"], "change.py": helper}, [installed]
        elif mode == "uploader":
            require(valid("[0-9a-f]{64}", replacing), "invalid_recovery_command")
            files, args = {"upload.py": files["upload.py"], "change.py": helper}, [installed, replacing]
        else:
            # The helper runs the installed uploader only if it has the approved digest.
            # Not sending it again keeps every command well under the size bound.
            staged = {"change.py": helper}
            if mode == "upgrade":
                staged["next.py"] = files["produce.py"]
            files, args = staged, [installed, sha(files["upload.py"])]
        invocation = f'/usr/bin/python3 -IB "$d/change.py" {mode} {" ".join(args)}'
    else:
        require(mode in ("apply", "status"), "invalid_recovery_command")
    files = dict(files, **{"config.json": encode(cfg)})
    script = ['set -eu', 'umask 077', 'd=$(mktemp -d /run/mw.XXXXXXXX)', """trap 'rm -rf "$d"' EXIT""",
              # One xz stream shares vocabulary across files. Every file is still checked by digest.
              f'echo {bundle(files)} | base64 -d | /usr/bin/python3 -IBc {UNPACK} "$d"',
              'sha256sum --check --status <<E', *(f'{sha(content)}  $d/{name}' for name, content in files.items()), 'E']
    if mode in ("apply", "upgrade") and cfg["recipient"].startswith("age1pq1"):
        # The operator and the scheduled writer may have different versions of age.
        # Probe as the writer, before executing either installation program.
        script.append('runuser -u millwright -- age -r "$(jq -er .recipient "$d/config.json")" </dev/null >/dev/null')
    script.append(invocation)
    result = "\n".join(script)
    require(len(result) < COMMAND, "invalid_recovery_command")
    return result


# Only the Python already required on the host. The data filter refuses links, devices and paths outside.
UNPACK = """'import sys,tarfile;tarfile.open(fileobj=sys.stdin.buffer,mode="r|xz").extractall(sys.argv[1],filter="data")'"""


def bundle(files):
    """A deterministic tar of exactly these files, compressed with xz and encoded for one shell line."""
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name, content in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(content), 0o600
            archive.addfile(info, io.BytesIO(content))
    # Settings measured smallest for these programs. Each file's digest is checked after unpacking.
    # A 64 KiB dictionary holds every bundle whole, so output is unchanged, and keeps both the
    # operator and the factory host from reserving the 64 MiB that preset 9 would.
    filters = [dict(id=lzma.FILTER_LZMA2, preset=9 | lzma.PRESET_EXTREME, dict_size=1 << 16, lc=3, lp=0, pb=0)]
    return base64.b64encode(lzma.compress(output.getvalue(), check=lzma.CHECK_NONE, filters=filters)).decode()


def expected_checksum(upload):
    if upload.get("mode", "single") == "single":
        require(not {"part_size", "parts", "part_sha256"} & set(upload), "archive_readback_mismatch")
        return base64.b64encode(bytes.fromhex(upload["sha256"])).decode()
    # S3 reports SHA-256 of the concatenated part digests, suffixed with the part count.
    digests = upload.get("part_sha256")
    require(upload["mode"] == "multipart" and upload.get("part_size") == PART and type(upload["size"]) is int
            and SINGLE < upload["size"] <= PART * PARTS and isinstance(digests, list)
            and upload.get("parts") == len(digests) == -(-upload["size"] // PART)
            and all(isinstance(d, str) and valid(r"[0-9a-f]{64}", d) for d in digests), "archive_readback_mismatch")
    joined = b"".join(bytes.fromhex(d) for d in digests)
    return base64.b64encode(hashlib.sha256(joined).digest()).decode() + "-" + str(len(digests))


def verify_object(cfg, upload, obj):
    require(obj.get("VersionId") == upload.get("version") and upload.get("version") not in (None, "", "null")
            and obj.get("ServerSideEncryption") == "AES256" and obj["ContentLength"] == upload["size"] > 0
            and obj["Metadata"] == {k: cfg[k] for k in ("recipient", "controller")}
            and valid(r"[0-9a-f]{64}", upload["sha256"]) and obj.get("ChecksumSHA256")
            == expected_checksum(upload), "archive_readback_mismatch")
    stamp = datetime.fromisoformat(obj["LastModified"]).timestamp()
    require(0 <= time.time() - stamp < 86400 and abs(stamp - upload["updated"]) < 3600, "archive_stale")
    return dict(upload, observed=int(time.time()), controller=cfg["controller"], bucket=cfg["bucket"],
                key=KEY, recipient=cfg["recipient"])


def schedule_plan(c, receipt, entry, recipient, pins, change=None, multipart=False):
    plan = dict(storage=entry["id"], bucket=entry["bucket"], controller=receipt["controller"],
                instance=receipt["instance"], recipient=recipient, replace_local_timer=bool(c["backupRecipient"]),
                files=pins,
                effect="Install a system timer and send an encrypted archive now and twice daily at 00 and 12 UTC.",
                retention="Four local exports. Previous S3 versions expire after 14 days.")
    if pins["upload.py"] != ORIGINAL_UPLOADER:
        plan["put_attempts_per_export"] = 1
    if multipart:
        plan["multipart"] = dict(above_bytes=SINGLE, part_bytes=PART, max_parts=PARTS, attempts_per_part=3,
                                 complete_attempts_per_export=1)
    if change is not None and "uploader" in change:
        # The proposal a person approves must name the file it replaces.
        plan.update(change=change, effect="Replace only the approved uploader. The producer, timer and custody stay"
                                          " as approved, and no upload starts now.")
    elif change is not None:
        # Exact wording of every earlier producer-only approval.
        plan.update(change=change, effect="Replace only the approved producer. No timer, upload or custody change.")
    return plan


# Before producers could be upgraded the schedule receipt stored only the plan digest.
# This is the sole producer shipped with that receipt format.
ORIGINAL = "209363348e906d96d221ca0ae3e7d07888bc687bbd7ec418692a947d73914c11"


# Status and producer-only upgrades must still stage the exact approved uploader.
ORIGINAL_UPLOADER = "9e74b7898e213fcaddf8e8887edb4ffdeaf7aebb57e0e69049b47ed6765d82d4"
# Exact bytes of every uploader an earlier release could have scheduled, named by digest.
UPLOADERS = SCRIPTS / "recovery_uploaders"


def earlier_uploaders():
    for file in sorted(UPLOADERS.glob("*.py")):
        data = file.read_bytes()
        require(sha(data) == file.stem, "uploader_template_changed")
        yield data


# Exact bytes of every change helper an earlier release could have approved, named by digest.
HELPERS = SCRIPTS / "recovery_helpers"


def earlier_helpers():
    for file in sorted(HELPERS.glob("*.py")):
        data = file.read_bytes()
        require(sha(data) == file.stem, "helper_template_changed")
        yield data


def approved(settings, c, receipt, entry, recipient, files):
    """Return the producer, the exact staged files and whether the approved uploader sends parts."""
    prior = settings.get("producer", ORIGINAL)

    def matches(uploader, multipart):
        pins = {"produce.py": prior, "upload.py": sha(uploader)}
        plan = schedule_plan(c, receipt, entry, recipient, pins, settings.get("change"), multipart)
        return settings["approval"] == sha(encode(plan))

    require(settings["recipient"] == recipient, "recovery_schedule_changed")
    # The current uploader sends parts. Only a stack reviewed with the abort grant and cleanup rule can run it.
    candidates = [(files["upload.py"], True)] if entry.get("multipart") is True else []
    for uploader, multipart in [*candidates, *((u, False) for u in earlier_uploaders())]:
        if matches(uploader, multipart):
            return prior, {**files, "upload.py": uploader}, multipart
    raise Invalid("recovery_schedule_changed")


def configuration(c, receipt, entry, recipient):
    return dict(controller=receipt["controller"], bucket=entry["bucket"], key=KEY, local=bool(c["backupRecipient"]),
                region=c["region"], account=c["account"], recipient=recipient)


def observed(c, receipt, action):
    """Run a status command. A failed run can name its stop or leave an unconfirmed completion."""
    sent = []
    try:
        return cloud.remote(c, receipt, action, dispatched=sent.append)
    except Invalid as error:
        if not sent or error.args != ("ssm_operation_failed",):
            raise
        try:
            failure = json.loads(cloud.remote_invocation(c, receipt, sent[-1]).get("StandardOutputContent", ""))
        except ValueError:
            raise error from None
        if not isinstance(failure, dict) or failure.get("reason") not in STEPS:
            raise error from None
        if failure["reason"] != "archive_unconfirmed" or not isinstance(failure.get("pending"), dict):
            raise Invalid(failure["reason"]) from None
        return failure


def confirmed_schedule(path):
    settings = read(path / "recovery.json")
    require(isinstance(settings, dict), "recovery_schedule_changed")
    require("pending_change" not in settings, "reconcile_producer_change")
    return settings


def check(path, c, receipt, entry, recipient, mode, *, files=None, settings=None, helper=None, withdraw=False):
    files = files or scripts()
    if settings is None:
        settings = confirmed_schedule(path)
    prior, files, _ = approved(settings, c, receipt, entry, recipient, files)
    if mode == "apply":
        prior = None
    elif helper is None:
        # Status always goes through the helper, which checks installed programs by digest.
        helper = (SCRIPTS / "aws_producer.py").read_bytes()
    cfg = configuration(c, receipt, entry, recipient)
    action = command(files, cfg, mode, prior, helper)
    upload = observed(c, receipt, action) if mode == "status" else cloud.remote(c, receipt, action)
    if mode == "confirm":
        cutover, upload = upload["confirmed"], upload["last"]
        require(type(cutover) is int and cutover > 0, "invalid_cutover")
    obj = cloud.aws(c, "s3api", "head-object", "--bucket", entry["bucket"], "--key", KEY,
                    "--expected-bucket-owner", c["account"], "--checksum-mode", "ENABLED")
    if "pending" in upload:
        # A lost completion reply. Accept only the exact composite of these parts, never a resend.
        pending = dict(upload["pending"])
        evidence = pending.pop("upload_id", None)
        require(pending.get("mode") == "multipart" and "version" not in pending and isinstance(evidence, str)
                and 0 < len(evidence) <= 1024, "archive_unconfirmed")
        try:
            result = verify_object(cfg, dict(pending, version=obj.get("VersionId")), obj)
        except Invalid:
            raise Invalid("archive_unconfirmed") from None
    else:
        result = verify_object(cfg, upload, obj)
    if mode == "confirm":
        return result, cutover
    if withdraw:
        # Withdrawing an unproven change needs the existing trusted object.
        # This observation must never establish a successful new backup.
        require(mode == "status" and settings.get("state") == "installed"
                and settings["change"].get("staging") and "cutover" in settings, "unexpected_withdrawal")
        require(result["version"] in settings["prior_versions"] or result["updated"] > settings["cutover"],
                "unrecognized_previous_export")
        return result
    if "cutover" in settings:
        require(result["updated"] > settings["cutover"] and result["version"] not in settings["prior_versions"],
                "awaiting_producer_export")
        if settings["state"] == "installed":
            save(path / "recovery.json", dict(settings, state="ready"))
    save(path / "recovery-latest.json", result)
    return result


def persist(file, settings):
    save(file, settings)
    fd = os.open(file.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def replace(path, c, receipt, entry, previous, ready, files, helper):
    """Replace exactly one approved program: the producer, or the uploader."""
    file = path / "recovery.json"
    recipient = ready["recipient"]
    change = ready["change"]
    pending = previous.get("pending_change")
    uploader = "uploader" in change
    expected = (change["uploader"], sha(files["upload.py"])) if uploader else (change["producer"], ready["producer"])

    def original():
        return check(path, c, receipt, entry, recipient, "status", files=files, settings=previous,
                     helper=helper, withdraw=change.get("withdraw_staging", False))

    if pending is None:
        before = original()
        cfg = configuration(c, receipt, entry, recipient)
        if uploader:
            action = command(files, cfg, "uploader", change["producer"], helper, change["uploader"])
        else:
            action = command(files, cfg, "upgrade", change["producer"], helper)
        pending = dict(approval=ready["approval"], before=before["version"], script=sha(action.encode()))
        if "staging" in change:
            pending["staging"] = change["staging"]
        persist(file, dict(previous, pending_change=pending))

        def dispatched(command_id):
            pending["command"] = command_id
            persist(file, dict(previous, pending_change=pending))

        result = cloud.remote(c, receipt, action, dispatched=dispatched)
    elif "result" in pending:
        result = pending["result"]
    elif "command" in pending and "terminal" not in pending:
        cloud.confirm(c, receipt)
        response = cloud.remote_invocation(c, receipt, pending["command"])
        status = response["Status"]
        require(status in ("Success", "Failed", "TimedOut", "Cancelled"), "ssm_outcome_unknown")
        result = None
        if status == "Success":
            try:
                reply = json.loads(response.get("StandardOutputContent", ""))
                if isinstance(reply, dict) and set(reply) == {"state", "prior", "target"}:
                    result = reply
            except (ValueError, TypeError):
                result = None
        if result is None:
            # Preserve terminal transport failure separately from any installed bytes.
            pending["terminal"] = status if status != "Success" else "invalid_output"
            persist(file, dict(previous, pending_change=pending))
    else:
        # Missing invocation ID or a terminal failure. Only exact new bytes can settle it.
        result = None
    if result is not None:
        require(result["state"] in ("busy", "unavailable", "replaced")
                and (result["prior"], result["target"]) == expected, "unexpected_producer_response")
        pending["result"] = result
        persist(file, dict(previous, pending_change=pending))
        if result["state"] in ("busy", "unavailable"):
            # Terminal refusal plus a separate read of the original schedule and object.
            original()
            restored = dict(previous, refusal=pending)
            restored.pop("pending_change", None)
            persist(file, restored)
            if result["state"] == "unavailable" and uploader:
                return dict(state="unchanged", reason="uploader_status_failed",
                            next="Check the archive service and status, then preview a new change.")
            if result["state"] == "unavailable":
                if "staging" not in change:
                    return dict(state="unchanged", reason="producer_unavailable",
                                next="Check the controller and local backup retention before a new preview.")
                return dict(state="unchanged", reason="staging_unavailable",
                            next="Check the storage configuration and preview a new change.")
            return dict(state="unchanged", reason="archive_busy", next="Preview a new change after the service exits.")
    try:
        latest, cutover = check(path, c, receipt, entry, recipient, "confirm", files=files, settings=ready,
                                helper=helper)
    except (Invalid, RuntimeError, OSError):
        if not (uploader and result is None and pending.get("terminal") and "command" in pending):
            raise
        # The command has ended without the new uploader in place. The rename is atomic, so only the exact
        # old installation can settle this. Never send the replacement again.
        original()
        restored = dict(previous, refusal=pending)
        restored.pop("pending_change", None)
        persist(file, restored)
        return dict(state="unchanged", reason="replacement_not_applied",
                    next="Preview a new change after checking the archive service.")
    persist(file, dict(ready, state="installed", cutover=cutover, prior_versions=[pending["before"], latest["version"]],
                       transition=pending))
    return dict(state="installed", next="Check the next scheduled export and rehearse a new restore.")


def schedule(path, c, receipt, recipient, approval, *, staging=None, reset_staging=False):
    require(valid(AGE_RECIPIENT, recipient), "public_age_recipient_required")
    run(["age", "-r", recipient], "invalid_age_recipient_or_age_missing", input=b"")
    require(c["backupRecipient"] in ("", recipient), "bootstrap_recipient_conflict")
    entry = storage_check(path, c, receipt)
    file = path / "recovery.json"
    previous = read(file) if file.exists() else {}
    require(previous.get("recipient", recipient) == recipient, "recovery_recipient_conflict")
    require(staging is None or not reset_staging, "conflicting_archive_storage")
    active = previous.get("change", {}).get("staging")
    if staging is None and not reset_staging:
        # An ordinary status or retry cannot silently drop an approved volume.
        staging = previous.get("pending_change", {}).get("staging", active)
    require(previous or (staging is None and not reset_staging), "confirmed_schedule_required")
    files = scripts(staging, PART * PARTS)
    producer = sha(files["produce.py"])
    current = files["upload.py"]
    change = kind = helper = None
    multipart = entry.get("multipart") is True
    if not previous:
        # A new schedule always gets the current uploader, which needs the reviewed stack.
        require(multipart, "update_recovery_storage")
    pending = previous.get("pending_change")
    if previous:
        prior, files, multipart = approved(previous, c, receipt, entry, recipient, files)
        if prior != producer:
            kind = "producer"
        elif files["upload.py"] != current and entry.get("multipart") is True and previous["state"] == "ready":
            # One program per change. A producer change keeps the approved uploader and goes first.
            kind = "uploader"
        if kind:
            withdraw = (kind == "producer" and previous["state"] == "installed" and active is not None
                        and staging is None)
            require(previous["state"] == "ready" or withdraw, "finish_previous_schedule")
        else:
            change = previous.get("change")
    if kind:
        approved_uploader = files["upload.py"]
        if kind == "uploader":
            files, multipart = {**files, "upload.py": current}, True
        # A pending change keeps the helper it was approved with.
        for helper in [(SCRIPTS / "aws_producer.py").read_bytes(), *(earlier_helpers() if pending else ())]:
            change = dict(previous=previous["approval"], producer=prior, helper=sha(helper))
            if kind == "uploader":
                change["uploader"] = sha(approved_uploader)
            elif staging is None:
                # The producer's retention bound, as 1.40.27 writes it.
                change["max_existing_exports"] = 4
            if active is not None or staging is not None:
                change["staging"] = staging
            if withdraw:
                change["withdraw_staging"] = True
            if "refusal" in previous:
                change["after_refusal"] = sha(encode(previous["refusal"]))
            plan = schedule_plan(c, receipt, entry, recipient, {k: sha(v) for k, v in files.items()}, change,
                                 multipart)
            if pending is None or pending["approval"] == sha(encode(plan)):
                break
    if staging is not None and not multipart:
        # A single PUT cannot carry a larger export.
        staging_policy(staging)
    pins = {k: sha(v) for k, v in files.items()}
    plan = schedule_plan(c, receipt, entry, recipient, pins, change, multipart)
    digest = sha(encode(plan))
    if pending is not None:
        require(pending["approval"] == digest and kind, "reconcile_producer_change")
    elif recipient.startswith("age1pq1"):
        # Reject an oversized message during preview, before recording an intent.
        cfg = configuration(c, receipt, entry, recipient)
        if kind == "producer":
            command(files, cfg, "upgrade", prior, helper)
        elif kind == "uploader":
            command(files, cfg, "uploader", prior, helper, change["uploader"])
        elif previous.get("state") not in ("installed", "ready"):
            command(files, cfg, "apply")
    if approval is None:
        return dict(proposal=plan, plan_sha256=digest, ready_after=entry["ready_after"],
                    pending_readback=pending is not None)
    require(approval == digest, "approval_mismatch")
    require(time.time() >= entry["ready_after"], "wait_for_s3_versioning")
    ready = dict(recipient=recipient, approval=digest, producer=producer, state="ready")
    if change is not None:
        ready["change"] = change
    if kind:
        return replace(path, c, receipt, entry, previous, ready, files, helper)
    elif previous.get("state") in ("installed", "ready"):
        return dict(state="ready", latest=check(path, c, receipt, entry, recipient, "status", files=files))
    else:
        save(file, dict(ready, state="pending"))
        result = check(path, c, receipt, entry, recipient, "apply", files=files)
    save(file, ready)
    return dict(state="ready", latest=result, next="Save an independent receipt and rehearse recovery in isolation.")


def archive_report(path, c, receipt):
    """Choose guidance from the same schedule and producer bytes as the status check."""
    current_ordinary = False
    reason = None
    try:
        entry = storage_check(path, c, receipt)
        settings = confirmed_schedule(path)
        files = scripts()
        current_ordinary = settings.get("producer") == sha(files["produce.py"])
        check(path, c, receipt, entry, settings["recipient"], "status", files=files, settings=settings)
        return True, None, ""
    except Invalid as error:
        if error.args and error.args[0] in STEPS:
            reason = error.args[0]
    except (OSError, KeyError, TypeError, ValueError):
        pass
    if reason == "retention_blocked" and current_ordinary:
        step = (RETENTION_STOP + "Use --inspect-retention only with the verified ordinary producer. "
                "If four or fewer remain, leave them in place. " + RETENTION_GUIDE)
    else:
        step = STEPS.get(reason, "Check the recovery timer, role and latest S3 version. Rehearse restoration separately.")
    return False, reason, step


def archive_status(path, c, receipt):
    """Off-host readiness and, for a failed run, the uploader's named stop."""
    return archive_report(path, c, receipt)[:2]


def readiness(path, c, receipt):
    return archive_status(path, c, receipt)[0]


def matching_drill(path, receipt):
    """Historical evidence for this schedule. New versions still need their own restore test."""
    if (path / "recovery-drill.json").exists() and (path / "recovery.json").exists():
        proof = read(path / "recovery-drill.json")
        settings = read(path / "recovery.json")
        if settings.get("pending_change") or settings.get("state") == "installed":
            return None
        if "cutover" in settings and (not proof.get("version") or proof["version"] in settings["prior_versions"] or
                                       proof["observed"] <= settings["cutover"]):
            return None
        if (proof["controller"] == receipt["controller"] and proof["paused"] is True and
                proof["approval"] == settings["approval"] and 0 < proof["observed"] <= time.time()):
            return proof
    return None


def last_drill(path, receipt):
    proof = matching_drill(path, receipt)
    return proof["observed"] if proof else None


def drill_status(path, receipt):
    from recovery_drill import reconciliation_counts
    proof = matching_drill(path, receipt)
    if proof is None:
        return dict(ok=False, reason="no_matching_drill", state="unknown", last_test=None,
                    step="Run an isolated recovery drill for this deployment.")
    counts = reconciliation_counts(proof)
    history = dict(last_test=proof["observed"], reconciliation=counts)
    if any(counts.values()):
        return dict(ok=False, reason="reconciliation_required", state="partial", **history,
                    step="Review unresolved effects, publications, environments and references before resuming work.")
    if None in counts.values():
        return dict(ok=False, reason="reconciliation_unknown", state="partial", **history,
                    step="The drill lacks complete counts. Review the restore records before resuming work.")
    return dict(ok=True, reason="observed", step="", **history)


def recovery(path, c, args):
    require(bool(args.drill) == bool(args.identity) and not (args.drill and args.approve),
            "drill_requires_identity_and_image_only")
    source = getattr(args, "staging_plan", None)
    reset = getattr(args, "reset_staging", False)
    require((source is None and not reset) or args.recipient, "staging_requires_schedule")
    # The schedule checks the single-request ceiling once it knows the approved upload.
    policy = staging_policy(read(source), PART * PARTS) if source is not None else None
    receipt = target(path, c)
    if args.drill:
        from recovery_drill import drill
        return drill(path, c, receipt, args.drill, args.identity)
    if args.storage:
        return storage(path, c, receipt, args.approve)
    return schedule(path, c, receipt, args.recipient, args.approve, staging=policy, reset_staging=reset)
