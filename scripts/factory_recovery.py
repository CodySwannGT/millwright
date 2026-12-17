"""Optional application recovery on an existing AWS factory. No controller replacement."""

import base64
from datetime import datetime
import gzip
import time

import factory_cloud as cloud
from factory_common import Invalid, SCRIPTS, encode, run, read, require, save, sha, valid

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


def scripts():
    return {"produce.py": (SCRIPTS / "aws_backup.py").read_bytes(), "upload.py": (SCRIPTS / "aws_archive.py").read_bytes()}


def command(files, cfg, mode):
    require(mode in ("apply", "status"), "invalid_recovery_command")
    script = ['set -eu', 'umask 077', 'd=$(mktemp -d /run/mw.XXXXXXXX)', """trap 'rm -rf "$d"' EXIT"""]
    for name, content in dict(files, **{"config.json": encode(cfg)}).items():
        require(name in ("config.json", "produce.py", "upload.py"), "invalid_recovery_script")
        encoded = base64.b64encode(gzip.compress(content, mtime=0)).decode()
        script.extend([f'echo {encoded} | base64 -d | gzip -d >"$d/{name}"',
                       f'echo "{sha(content)}  $d/{name}" | sha256sum --check --status -'])
    script.append(f'/usr/bin/python3 -IB "$d/upload.py" {mode}')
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


def check(path, c, receipt, entry, recipient, mode):
    files = scripts()
    cfg = dict(controller=receipt["controller"], bucket=entry["bucket"], key=KEY, local=bool(c["backupRecipient"]),
               region=c["region"], account=c["account"], recipient=recipient)
    upload = cloud.remote(c, receipt, command(files, cfg, mode))
    obj = cloud.aws(c, "s3api", "head-object", "--bucket", entry["bucket"], "--key", KEY,
                    "--expected-bucket-owner", c["account"], "--checksum-mode", "ENABLED")
    result = verify_object(cfg, upload, obj)
    save(path / "recovery-latest.json", result)
    return result


def schedule(path, c, receipt, recipient, approval):
    require(valid(r"age1[023456789acdefghjklmnpqrstuvwxyz]{58}", recipient), "public_age_recipient_required")
    run(["age", "-r", recipient], "invalid_age_recipient_or_age_missing", input=b"")
    require(c["backupRecipient"] in ("", recipient), "bootstrap_recipient_conflict")
    entry = storage_check(path, c, receipt)
    file = path / "recovery.json"
    previous = read(file) if file.exists() else {}
    require(previous.get("recipient", recipient) == recipient, "recovery_recipient_conflict")
    plan = dict(storage=entry["id"], bucket=entry["bucket"], controller=receipt["controller"],
                instance=receipt["instance"], recipient=recipient, replace_local_timer=bool(c["backupRecipient"]),
                files={k: sha(v) for k, v in scripts().items()},
                effect="Install a system timer and send an encrypted archive now and twice daily at 00 and 12 UTC.",
                retention="Four local exports. Previous S3 versions expire after 14 days.")
    digest = sha(encode(plan))
    if approval is None:
        return dict(proposal=plan, plan_sha256=digest, ready_after=entry["ready_after"])
    require(approval == digest, "approval_mismatch")
    require(time.time() >= entry["ready_after"], "wait_for_s3_versioning")
    save(file, dict(recipient=recipient, approval=digest, state="pending"))
    result = check(path, c, receipt, entry, recipient, "apply")
    save(file, dict(recipient=recipient, approval=digest, state="ready"))
    return dict(state="ready", latest=result, next="Save an independent receipt and rehearse recovery in isolation.")


def readiness(path, c, receipt):
    try:
        entry = storage_check(path, c, receipt)
        recipient = read(path / "recovery.json")["recipient"]
        check(path, c, receipt, entry, recipient, "status")
        return True
    except (Invalid, OSError, KeyError, TypeError, ValueError):
        return False


def last_drill(path, receipt):
    """Historical evidence for this schedule. New versions still need their own restore test."""
    if (path / "recovery-drill.json").exists() and (path / "recovery.json").exists():
        proof = read(path / "recovery-drill.json")
        if (proof["controller"] == receipt["controller"] and proof["paused"] is True and
                proof["approval"] == read(path / "recovery.json")["approval"] and 0 < proof["observed"] <= time.time()):
            return proof["observed"]
    return None


def recovery(path, c, args):
    require(bool(args.drill) == bool(args.identity) and not (args.drill and args.approve),
            "drill_requires_identity_and_image_only")
    receipt = target(path, c)
    if args.drill:
        from recovery_drill import drill
        return drill(path, c, receipt, args.drill, args.identity)
    if args.storage:
        return storage(path, c, receipt, args.approve)
    return schedule(path, c, receipt, args.recipient, args.approve)
