"""Optional application recovery on an existing AWS factory. No controller replacement."""

import base64
from datetime import datetime
import gzip
import json
import os
from pathlib import Path
import time

import factory_cloud as cloud
from factory_common import AGE_RECIPIENT, Invalid, SCRIPTS, encode, run, read, require, save, sha, valid

KEY = "controller/state.age"
RETENTION = 14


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
                                                 NoncurrentVersionExpiration=dict(NoncurrentDays=RETENTION))]))
    statement = dict(Effect="Allow", Action="s3:PutObject",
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


def proposal(path, c, receipt):
    role = cloud.aws(c, "cloudformation", "describe-stack-resource", "--stack-name", receipt["id"],
                     "--logical-resource-id", "HostRole")["StackResourceDetail"]
    require(role["StackId"] == receipt["id"] and role["ResourceType"] == "AWS::IAM::Role",
            "unexpected_factory_role")
    body = template(role["PhysicalResourceId"], path.name)
    save(path / "recovery-template.json", body)
    plan = dict(stack="millwright-recovery-" + path.name, deployment=receipt["id"], region=c["region"],
                account=c["account"], controller=receipt["controller"], role=role["PhysicalResourceId"],
                template=sha(encode(body)), object=KEY, retain_previous_days=RETENTION,
                effect="Private retained S3 bucket. Grant the factory role only PutObject on one key over TLS.",
                cost="S3 usage including each full version and requests. Current version retained until removed.")
    return plan, body


def storage(path, c, receipt, approval):
    plan, body = proposal(path, c, receipt)
    digest = sha(encode(plan))
    if approval is None:
        return dict(proposal=plan, plan_sha256=digest)
    require(approval == digest, "approval_mismatch")
    file = path / "recovery-storage.json"
    existing = read(file) if file.exists() else {}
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
    entry.update(bucket=bucket, ready_after=int(datetime.fromisoformat(row["CreationTime"]).timestamp()) + 960)
    save(file, entry)
    return dict(entry, state="created", next="Allow S3 versioning to propagate before scheduling exports.")


def storage_check(path, c, receipt):
    entry = read(path / "recovery-storage.json")
    require(entry.get("bucket") and entry["deployment"] == receipt["id"], "finish_storage_first")
    row = cloud.stack(c, entry["id"])
    require(row and cloud.owned(row, entry["approval"]) == entry["id"] and row["StackStatus"] == "CREATE_COMPLETE"
            and any(o["OutputKey"] == "Bucket" and o["OutputValue"] == entry["bucket"] for o in row["Outputs"]),
            "recovery_stack_changed")
    for action, check in (
        ("get-bucket-versioning", lambda r: r.get("Status") == "Enabled"),
        ("get-public-access-block", lambda r: len(r["PublicAccessBlockConfiguration"]) == 4
         and all(r["PublicAccessBlockConfiguration"].values())),
        ("get-bucket-lifecycle-configuration", lambda r: len(r["Rules"]) == 1 and r["Rules"][0]["Status"] == "Enabled"
         and r["Rules"][0].get("NoncurrentVersionExpiration", {}).get("NoncurrentDays") == RETENTION
         and "Expiration" not in r["Rules"][0] and
         r["Rules"][0].get("Filter", r["Rules"][0]).get("Prefix") == KEY),
    ):
        response = cloud.aws(c, "s3api", action, "--bucket", entry["bucket"], "--expected-bucket-owner", c["account"])
        require(check(response), "recovery_bucket_changed")
    return entry


def staging_policy(policy):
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
            and policy["data_reserve"] + 5 * 1024**3 < 2**63
            and bound + (bound + 49) // 50 + (16 << 20) <= 5 * 1024**3, "invalid_archive_staging")
    return policy


def scripts(staging=None):
    producer = (SCRIPTS / "aws_backup.py").read_bytes()
    if staging is not None:
        # Only hexadecimal digits cross into the standalone producer program.
        data = encode(staging_policy(staging)).hex().encode("ascii")
        marker = b"\nSTAGING = None\n"
        require(producer.count(marker) == 1, "producer_template_changed")
        producer = producer.replace(marker, b'\nSTAGING = json.loads(bytes.fromhex("' + data + b'"))\n')
    return {"produce.py": producer, "upload.py": (SCRIPTS / "aws_archive.py").read_bytes()}


def command(files, cfg, mode, installed=None, helper=None):
    invocation = f'/usr/bin/python3 -IB "$d/upload.py" {mode}'
    names = {"upload.py", "produce.py"}
    require(set(files) == names, "invalid_recovery_script")
    if installed is not None:
        require(mode in ("status", "upgrade", "confirm") and valid("[0-9a-f]{64}", installed), "invalid_recovery_command")
        candidate = files["produce.py"]
        files = {"upload.py": files["upload.py"], "change.py": helper}
        if mode == "upgrade":
            files["next.py"] = candidate
        invocation = f'/usr/bin/python3 -IB "$d/change.py" {mode} {installed}'
    else:
        require(mode in ("apply", "status"), "invalid_recovery_command")
    script = ['set -eu', 'umask 077', 'd=$(mktemp -d /run/mw.XXXXXXXX)', """trap 'rm -rf "$d"' EXIT"""]
    for name, content in dict(files, **{"config.json": encode(cfg)}).items():
        encoded = base64.b64encode(gzip.compress(content, mtime=0)).decode()
        script.extend([f'echo {encoded} | base64 -d | gzip -d >"$d/{name}"',
                       f'echo "{sha(content)}  $d/{name}" | sha256sum --check --status -'])
    if mode in ("apply", "upgrade") and cfg["recipient"].startswith("age1pq1"):
        # The operator and the scheduled writer may have different versions of age.
        # Probe as the writer, before executing either installation program.
        script.append('runuser -u millwright -- age -r "$(jq -er .recipient "$d/config.json")" </dev/null >/dev/null')
    script.append(invocation)
    result = "\n".join(script)
    require(len(result) < 15000, "invalid_recovery_command")
    return result


def verify_object(cfg, upload, obj):
    require(obj.get("VersionId") == upload.get("version") and upload.get("version") not in (None, "", "null")
            and obj.get("ServerSideEncryption") == "AES256" and obj["ContentLength"] == upload["size"] > 0
            and obj["Metadata"] == {k: cfg[k] for k in ("recipient", "controller")}
            and valid(r"[0-9a-f]{64}", upload["sha256"]) and obj.get("ChecksumSHA256")
            == base64.b64encode(bytes.fromhex(upload["sha256"])).decode(), "archive_readback_mismatch")
    stamp = datetime.fromisoformat(obj["LastModified"]).timestamp()
    require(0 <= time.time() - stamp < 86400 and abs(stamp - upload["updated"]) < 3600, "archive_stale")
    return dict(upload, observed=int(time.time()), controller=cfg["controller"], bucket=cfg["bucket"],
                key=KEY, recipient=cfg["recipient"])


def schedule_plan(c, receipt, entry, recipient, pins, change=None):
    plan = dict(storage=entry["id"], bucket=entry["bucket"], controller=receipt["controller"],
                instance=receipt["instance"], recipient=recipient, replace_local_timer=bool(c["backupRecipient"]),
                files=pins,
                effect="Install a system timer and send an encrypted archive now and twice daily at 00 and 12 UTC.",
                retention="Four local exports. Previous S3 versions expire after 14 days.")
    if pins["upload.py"] != ORIGINAL_UPLOADER:
        plan["put_attempts_per_export"] = 1
    if change is not None:
        plan.update(change=change, effect="Replace only the approved producer. No timer, upload or custody change.")
    return plan


# Before producers could be upgraded the schedule receipt stored only the plan digest.
# This is the sole producer shipped with that receipt format.
ORIGINAL = "209363348e906d96d221ca0ae3e7d07888bc687bbd7ec418692a947d73914c11"


# Status and producer-only upgrades must still stage the exact approved uploader.
ORIGINAL_UPLOADER = "9e74b7898e213fcaddf8e8887edb4ffdeaf7aebb57e0e69049b47ed6765d82d4"


def original_uploader(source):
    prefix, _, rest = source.partition(b"def writer(session):")
    _, start, tail = rest.partition(b"def upload(uid):")
    original = prefix + start + tail.replace(b'client = writer(session)', b'client = session.client("s3")')
    require(sha(original) == ORIGINAL_UPLOADER, "uploader_template_changed")
    return original


def approved(settings, c, receipt, entry, recipient, files):
    prior = settings.get("producer", ORIGINAL)

    def matches(uploader):
        pins = {"produce.py": prior, "upload.py": uploader}
        plan = schedule_plan(c, receipt, entry, recipient, pins, settings.get("change"))
        return settings["approval"] == sha(encode(plan))

    require(settings["recipient"] == recipient, "recovery_schedule_changed")
    if not matches(sha(files["upload.py"])):
        require(matches(ORIGINAL_UPLOADER), "recovery_schedule_changed")
        files = {**files, "upload.py": original_uploader(files["upload.py"])}
    return prior, files


def configuration(c, receipt, entry, recipient):
    return dict(controller=receipt["controller"], bucket=entry["bucket"], key=KEY, local=bool(c["backupRecipient"]),
                region=c["region"], account=c["account"], recipient=recipient)


def check(path, c, receipt, entry, recipient, mode, *, files=None, settings=None, helper=None, withdraw=False):
    files = files or scripts()
    if settings is None:
        settings = read(path / "recovery.json")
        require("pending_change" not in settings, "reconcile_producer_change")
    prior, files = approved(settings, c, receipt, entry, recipient, files)
    if mode != "confirm" and prior == sha(files["produce.py"]):
        prior = None
    elif mode == "status" and helper is None:
        helper = (SCRIPTS / "aws_producer.py").read_bytes()
    cfg = configuration(c, receipt, entry, recipient)
    upload = cloud.remote(c, receipt, command(files, cfg, mode, prior, helper))
    if mode == "confirm":
        cutover, upload = upload["confirmed"], upload["last"]
        require(type(cutover) is int and cutover > 0, "invalid_cutover")
    obj = cloud.aws(c, "s3api", "head-object", "--bucket", entry["bucket"], "--key", KEY,
                    "--expected-bucket-owner", c["account"], "--checksum-mode", "ENABLED")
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


def replace_producer(path, c, receipt, entry, previous, ready, files, helper):
    file = path / "recovery.json"
    recipient = ready["recipient"]
    change = ready["change"]
    pending = previous.get("pending_change")

    def original():
        return check(path, c, receipt, entry, recipient, "status", files=files, settings=previous,
                     helper=helper, withdraw=change.get("withdraw_staging", False))

    if pending is None:
        before = original()
        cfg = configuration(c, receipt, entry, recipient)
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
        require(result["state"] in ("busy", "unavailable", "replaced") and result["prior"] == change["producer"] and
                result["target"] == ready["producer"], "unexpected_producer_response")
        pending["result"] = result
        persist(file, dict(previous, pending_change=pending))
        if result["state"] in ("busy", "unavailable"):
            # Terminal refusal plus a separate read of the original schedule and object.
            original()
            restored = dict(previous, refusal=pending)
            restored.pop("pending_change", None)
            persist(file, restored)
            if result["state"] == "unavailable":
                if "staging" not in change:
                    return dict(state="unchanged", reason="producer_unavailable",
                                next="Check the controller and local backup retention before a new preview.")
                return dict(state="unchanged", reason="staging_unavailable",
                            next="Check the storage configuration and preview a new change.")
            return dict(state="unchanged", reason="archive_busy", next="Preview a new change after the service exits.")
    latest, cutover = check(path, c, receipt, entry, recipient, "confirm", files=files, settings=ready, helper=helper)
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
    files = scripts(staging)
    producer = sha(files["produce.py"])
    change = None
    if previous:
        prior, files = approved(previous, c, receipt, entry, recipient, files)
        if prior != producer:
            withdraw = previous["state"] == "installed" and active is not None and staging is None
            require(previous["state"] == "ready" or withdraw, "finish_previous_schedule")
            helper = (SCRIPTS / "aws_producer.py").read_bytes()
            change = dict(previous=previous["approval"], producer=prior, helper=sha(helper))
            if staging is None:
                change["max_existing_exports"] = 4
            if active is not None or staging is not None:
                change["staging"] = staging
            if withdraw:
                change["withdraw_staging"] = True
            if "refusal" in previous:
                change["after_refusal"] = sha(encode(previous["refusal"]))
        else:
            change = previous.get("change")
    pins = {k: sha(v) for k, v in files.items()}
    plan = schedule_plan(c, receipt, entry, recipient, pins, change)
    digest = sha(encode(plan))
    pending = previous.get("pending_change")
    if pending is not None:
        require(pending["approval"] == digest and prior != producer, "reconcile_producer_change")
    elif recipient.startswith("age1pq1"):
        # Reject an oversized message during preview, before recording an intent.
        cfg = configuration(c, receipt, entry, recipient)
        if previous and prior != producer:
            command(files, cfg, "upgrade", prior, helper)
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
    if previous and prior != producer:
        return replace_producer(path, c, receipt, entry, previous, ready, files, helper)
    elif previous.get("state") in ("installed", "ready"):
        return dict(state="ready", latest=check(path, c, receipt, entry, recipient, "status", files=files))
    else:
        save(file, dict(ready, state="pending"))
        result = check(path, c, receipt, entry, recipient, "apply", files=files)
    save(file, ready)
    return dict(state="ready", latest=result, next="Save an independent receipt and rehearse recovery in isolation.")


def readiness(path, c, receipt):
    try:
        entry = storage_check(path, c, receipt)
        recipient = read(path / "recovery.json")["recipient"]
        check(path, c, receipt, entry, recipient, "status")
        return True
    except (Invalid, OSError, KeyError, TypeError, ValueError):
        return False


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
    policy = staging_policy(read(source)) if source is not None else None
    receipt = target(path, c)
    if args.drill:
        from recovery_drill import drill
        return drill(path, c, receipt, args.drill, args.identity)
    if args.storage:
        return storage(path, c, receipt, args.approve)
    return schedule(path, c, receipt, args.recipient, args.approve, staging=policy, reset_staging=reset)
