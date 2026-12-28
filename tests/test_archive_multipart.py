"""Multipart off-host exports, their readback and the named stops status reports. No network."""

import base64
from contextlib import redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
import lzma
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from helper import ROOT, unpack

sys.path.insert(0, str(ROOT / "scripts"))
import aws_archive
import factory_recovery as recovery
from factory_common import Invalid, encode, read, save, sha

HEADER = b"age-encryption.org/v1\n"


def b64(raw):
    return base64.b64encode(raw).decode()


def composite(data, part):
    # S3's documented composite: SHA-256 of the concatenated raw part digests, then "-N".
    digests = [hashlib.sha256(data[i:i + part]).digest() for i in range(0, len(data), part)]
    return b64(hashlib.sha256(b"".join(digests)).digest()) + "-" + str(len(digests))


class Events:
    def __init__(self):
        self.handlers = {}

    def register_first(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    def emit(self, operation):
        for handler in self.handlers.get("before-send.s3." + operation, []):
            handler(request=None)


class FakeS3:
    """Records every request. Faults are queued per operation."""

    def __init__(self):
        self.meta = Mock(events=Events())
        self.calls = []
        self.faults = {}
        self.parts = {}

    def fail(self, operation, *errors):
        self.faults.setdefault(operation, []).extend(errors)

    def call(self, operation, kwargs):
        self.calls.append((operation, kwargs))
        self.meta.events.emit(operation)
        if self.faults.get(operation):
            raise self.faults[operation].pop(0)

    def ops(self):
        return [name for name, _ in self.calls]

    def put_object(self, **kw):
        body = kw["Body"].read()
        self.call("PutObject", dict(kw, Body=body))
        return dict(VersionId="single", ChecksumSHA256=b64(hashlib.sha256(body).digest()))

    def create_multipart_upload(self, **kw):
        self.call("CreateMultipartUpload", kw)
        return dict(UploadId="upload-1")

    def upload_part(self, **kw):
        # Read the body the way an HTTP client does, in small blocks.
        body = b"".join(iter(lambda: kw["Body"].read(5), b""))
        self.call("UploadPart", dict(kw, Body=body))
        self.parts[kw["PartNumber"]] = body
        return dict(ETag='"e%d"' % kw["PartNumber"], ChecksumSHA256=b64(hashlib.sha256(body).digest()))

    def complete_multipart_upload(self, **kw):
        self.call("CompleteMultipartUpload", kw)
        digests = [base64.b64decode(p["ChecksumSHA256"]) for p in kw["MultipartUpload"]["Parts"]]
        reply = dict(VersionId="multi", ChecksumSHA256=b64(hashlib.sha256(b"".join(digests)).digest())
                     + "-" + str(len(digests)))
        return self.reply(reply) if hasattr(self, "reply") else reply

    def abort_multipart_upload(self, **kw):
        self.call("AbortMultipartUpload", kw)


class Upload(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        # Shrink S3's sizes so that real files exercise every branch quickly.
        self.enterContext(patch.multiple(aws_archive, PART=16, SINGLE=32, PARTS=10, CHUNK=5, BASE=self.work,
                                         LAST=self.work / "last.json", FAILURE=self.work / "failure.json"))
        self.cfg = dict(controller="a" * 32, recipient="age1recipient", bucket="archive", key=recovery.KEY,
                        account="0" * 12, region="us-east-1")
        self.s3 = FakeS3()

    def export(self, size):
        data = HEADER + bytes(i % 251 for i in range(size - len(HEADER)))
        path = self.work / ("mw-" + "b" * 32 + ".age")
        path.write_bytes(data)
        path.chmod(0o600)
        self.data = data
        return dict(output=str(path), recipient=self.cfg["recipient"], bytes=size,
                    sha256=hashlib.sha256(data).hexdigest(), updated=int(time.time()))

    def send(self, size, cfg=None):
        return aws_archive.send(self.s3, cfg or self.cfg, self.export(size), self.work, os.getuid())

    def guarded(self):
        session = Mock()
        session.client.return_value = self.s3
        with patch.dict(sys.modules, {"botocore.config": Mock()}):
            return aws_archive.writer(session)

    def test_an_export_up_to_the_threshold_keeps_the_single_put(self):
        for _ in range(1):
            receipt = self.send(32)
            (operation, request), = self.s3.calls
            self.assertEqual(operation, "PutObject")
            self.assertEqual(request, dict(Bucket="archive", Key=recovery.KEY, ExpectedBucketOwner="0" * 12,
                                           Body=self.data, ChecksumSHA256=b64(hashlib.sha256(self.data).digest()),
                                           ServerSideEncryption="AES256",
                                           Metadata=dict(controller="a" * 32, recipient="age1recipient")))
            self.assertEqual(receipt, dict(version="single", sha256=hashlib.sha256(self.data).hexdigest(), size=32,
                                           updated=receipt["updated"], mode="single"))

    def test_one_byte_above_the_threshold_sends_checked_parts_and_one_completion(self):
        receipt = self.send(33)
        self.assertEqual(self.s3.ops(), ["CreateMultipartUpload"] + ["UploadPart"] * 3 + ["CompleteMultipartUpload"])
        create = self.s3.calls[0][1]
        self.assertEqual((create["ChecksumAlgorithm"], create["ServerSideEncryption"]), ("SHA256", "AES256"))
        self.assertEqual(create["Metadata"], dict(controller="a" * 32, recipient="age1recipient"))
        self.assertEqual(b"".join(self.s3.parts[n] for n in (1, 2, 3)), self.data)
        self.assertEqual([len(self.s3.parts[n]) for n in (1, 2, 3)], [16, 16, 1])
        for _, request in self.s3.calls[1:4]:
            self.assertEqual(request["ChecksumSHA256"], b64(hashlib.sha256(request["Body"]).digest()))
        parts = self.s3.calls[-1][1]["MultipartUpload"]["Parts"]
        self.assertEqual([p["PartNumber"] for p in parts], [1, 2, 3])
        self.assertEqual(receipt["version"], "multi")
        self.assertEqual((receipt["mode"], receipt["part_size"], receipt["parts"]), ("multipart", 16, 3))
        self.assertEqual(receipt["part_sha256"],
                         [hashlib.sha256(self.data[i:i + 16]).hexdigest() for i in range(0, 33, 16)])
        self.assertEqual(aws_archive.composite(receipt["part_sha256"]), composite(self.data, 16))

    def test_a_failed_part_is_retried_without_a_second_upload(self):
        self.s3.fail("UploadPart", TimeoutError())
        receipt = self.send(40)
        self.assertEqual(self.s3.ops().count("UploadPart"), 4)
        self.assertEqual(self.s3.ops().count("CreateMultipartUpload"), 1)
        self.assertEqual(self.s3.ops().count("CompleteMultipartUpload"), 1)
        self.assertEqual(receipt["parts"], 3)

    def test_an_exhausted_part_budget_aborts_once_and_never_completes(self):
        self.s3.fail("UploadPart", TimeoutError(), TimeoutError(), TimeoutError())
        with self.assertRaises(TimeoutError):
            self.send(40)
        self.assertEqual(self.s3.ops(), ["CreateMultipartUpload"] + ["UploadPart"] * 3 + ["AbortMultipartUpload"])
        self.assertEqual(self.s3.calls[-1][1]["UploadId"], "upload-1")

    def test_a_mismatched_part_reply_aborts(self):
        self.s3.upload_part = lambda **kw: (self.s3.call("UploadPart", kw), dict(ETag="x", ChecksumSHA256="bad"))[1]
        with self.assertRaisesRegex(RuntimeError, "validation"):
            self.send(40)
        self.assertEqual(self.s3.ops(), ["CreateMultipartUpload", "UploadPart", "AbortMultipartUpload"])

    def test_a_failed_abort_keeps_the_original_error(self):
        self.s3.fail("UploadPart", *[ConnectionError()] * 3)
        self.s3.fail("AbortMultipartUpload", PermissionError())
        with redirect_stdout(io.StringIO()), patch.object(sys, "stderr", io.StringIO()) as err, \
                self.assertRaises(ConnectionError):
            self.send(40)
        self.assertIn("lifecycle", err.getvalue())

    def test_a_lost_completion_is_recorded_for_readback_and_never_resent(self):
        self.s3.fail("CompleteMultipartUpload", TimeoutError())
        last = self.work / "last.json"
        last.write_text('{"version":"prior"}')
        (self.work / "config.json").write_text(json.dumps(self.cfg))
        export = self.export(40)
        sdk = Mock()
        sdk.Session.return_value.get_credentials.return_value.method = "iam-role"
        sdk.Session.return_value.client.return_value = self.s3
        with patch.dict(sys.modules, {"boto3": sdk, "botocore.config": Mock()}), \
                patch.multiple(aws_archive, LOCAL=self.work), patch.object(aws_archive, "produce", return_value=export):
            with self.assertRaises(aws_archive.Stop):
                aws_archive.upload(os.getuid())
        self.assertEqual(self.s3.ops().count("CompleteMultipartUpload"), 1)
        self.assertNotIn("AbortMultipartUpload", self.s3.ops())
        self.assertEqual(last.read_text(), '{"version":"prior"}')
        failure = read(self.work / "failure.json")
        self.assertEqual(failure["reason"], "archive_unconfirmed")
        self.assertNotIn("version", failure["pending"])
        self.assertEqual(failure["pending"]["part_sha256"],
                         [hashlib.sha256(self.data[i:i + 16]).hexdigest() for i in range(0, 40, 16)])
        # Status names the stop and still fails the run.
        with redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
            aws_archive.report("exit-code")
        self.assertEqual(json.loads(out.getvalue()), failure)

    def test_an_unproven_completion_reply_is_recorded_for_readback_and_never_resent(self):
        replies = dict(missing_version=lambda r: dict(r, VersionId=None), null_version=lambda r: dict(r, VersionId="null"),
                       long_version=lambda r: dict(r, VersionId="v" * 1025),
                       missing_checksum=lambda r: {k: v for k, v in r.items() if k != "ChecksumSHA256"},
                       wrong_checksum=lambda r: dict(r, ChecksumSHA256=r["ChecksumSHA256"].replace("-3", "-2")))
        for name, reply in replies.items():
            with self.subTest(reply=name):
                self.s3 = FakeS3()
                self.s3.reply = reply
                with self.assertRaises(aws_archive.Stop) as stop:
                    self.send(40)
                self.assertEqual(stop.exception.reason, "archive_unconfirmed")
                self.assertEqual(self.s3.ops().count("CompleteMultipartUpload"), 1)
                self.assertNotIn("AbortMultipartUpload", self.s3.ops())
                pending = stop.exception.pending
                self.assertEqual(pending["part_sha256"],
                                 [hashlib.sha256(self.data[i:i + 16]).hexdigest() for i in range(0, 40, 16)])
                self.assertEqual((pending["size"], pending["part_size"], pending["parts"], pending["upload_id"]),
                                 (40, 16, 3, "upload-1"))
                self.assertNotIn("version", pending)

    def test_an_overlong_upload_id_aborts_before_any_part(self):
        self.s3.create_multipart_upload = lambda **kw: (self.s3.call("CreateMultipartUpload", kw),
                                                        dict(UploadId="u" * 1025))[1]
        with self.assertRaises(RuntimeError):
            self.send(40)
        self.assertEqual(self.s3.ops(), ["CreateMultipartUpload", "AbortMultipartUpload"])

    def test_a_second_commit_is_refused_before_sending(self):
        client = self.guarded()
        self.send(40)
        before = self.s3.ops()
        with self.assertRaises(aws_archive.Stop):
            aws_archive.send(client, self.cfg, self.export(40), self.work, os.getuid())
        # The client guard refuses the second completion. No abort follows a completion attempt.
        self.assertEqual(self.s3.ops()[len(before):][-1], "CompleteMultipartUpload")
        self.assertNotIn("AbortMultipartUpload", self.s3.ops())
        for size in (32, 40):
            with self.assertRaises((RuntimeError, aws_archive.Stop)):
                aws_archive.send(client, self.cfg, self.export(size), self.work, os.getuid())

    def test_an_export_beyond_the_part_cap_stops_before_any_request(self):
        self.send(160)
        self.assertEqual(self.s3.ops().count("UploadPart"), 10)
        self.s3 = FakeS3()
        with self.assertRaises(aws_archive.Stop) as stop:
            self.send(161)
        self.assertEqual((stop.exception.reason, self.s3.ops()), ("archive_exceeds_upload_limit", []))

    def test_a_part_reader_stays_inside_its_slice_and_rereads_the_same_bytes(self):
        self.export(40)
        with open(self.work / ("mw-" + "b" * 32 + ".age"), "rb") as f:
            part = aws_archive.Slice(f.fileno(), 16, 16)
            self.assertEqual(part.read(10), self.data[16:26])
            self.assertEqual(part.read(100), self.data[26:32])
            self.assertEqual((part.read(), part.read(5), part.tell()), (b"", b"", 16))
            self.assertEqual(part.seek(0, os.SEEK_END), 16)
            self.assertEqual(part.seek(-4, os.SEEK_END), 12)
            self.assertEqual(part.read(), self.data[28:32])
            self.assertEqual(part.seek(500), 16)
            self.assertEqual(part.read(1), b"")
            with self.assertRaises(RuntimeError):
                part.seek(-1)
            for _ in range(2):
                part.seek(0)
                self.assertEqual(part.read(), self.data[16:32])
            last = aws_archive.Slice(f.fileno(), 32, 8)
            self.assertEqual(last.read(-1), self.data[32:40])

    def test_a_retried_part_sends_the_same_bytes_and_memory_stays_bounded(self):
        seen = []

        def flaky(**kw):
            body = kw["Body"]
            seen.append((kw["PartNumber"], body.read(7)))
            body.read(3)
            if len(seen) == 2:
                raise ConnectionError()
            body.seek(0)
            return FakeS3.upload_part(self.s3, **kw)

        self.s3.upload_part = flaky
        reads = []
        real = os.pread
        with patch.object(aws_archive.os, "pread", lambda fd, n, at: (reads.append(n), real(fd, n, at))[1]):
            receipt = self.send(40)
        self.assertEqual(seen[1], seen[2])
        self.assertEqual(seen[1], (2, self.data[16:23]))
        self.assertEqual(b"".join(self.s3.parts[n] for n in (1, 2, 3)), self.data)
        self.assertEqual(receipt["parts"], 3)
        # Hashing reads one chunk at a time. Sending reads what the client asks for.
        self.assertLessEqual(max(reads), 16)
        self.assertTrue(all(n <= aws_archive.CHUNK for n in reads[:4]))

    def test_the_producer_retention_stop_is_named_without_reading_backups(self):
        def run(cmd, **kw):
            self.assertEqual(cmd[:3], ["runuser", "-u", "millwright"])
            return subprocess.CompletedProcess(cmd, 1, b"", b"rotation note\ninspect backup retention before retry\n")

        with patch.object(aws_archive.subprocess, "run", run), patch.object(sys, "stderr", Mock()) as err, \
                self.assertRaises(aws_archive.Stop) as stop:
            aws_archive.produce(self.cfg)
        self.assertEqual(stop.exception.reason, "retention_blocked")
        err.buffer.write.assert_called_with(b"rotation note\ninspect backup retention before retry\n")
        for code, tail in ((1, b"other failure\n"), (0, b"inspect backup retention before retry\n")):
            reply = subprocess.CompletedProcess([], code, b"{}" if not code else b"", tail)
            with patch.object(aws_archive.subprocess, "run", return_value=reply), \
                    patch.object(sys, "stderr", Mock()):
                if code:
                    with self.assertRaises(subprocess.CalledProcessError):
                        aws_archive.produce(self.cfg)
                else:
                    self.assertEqual(aws_archive.produce(self.cfg), {})

    def test_status_reports_only_a_named_stop_for_a_failed_run(self):
        (self.work / "last.json").write_text('{"version":"one"}')
        with redirect_stdout(io.StringIO()) as out:
            aws_archive.report("success")
        self.assertEqual(out.getvalue().strip(), '{"version":"one"}')
        with self.assertRaisesRegex(RuntimeError, "validation"):
            aws_archive.report("exit-code")
        save(self.work / "failure.json", dict(reason="retention_blocked"))
        with redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as code:
            aws_archive.report("exit-code")
        self.assertEqual((code.exception.code, json.loads(out.getvalue())), (1, dict(reason="retention_blocked")))


class Verify(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(controller="a" * 32, recipient="age1recipient", bucket="archive")
        size = 4 * 1024**3 + 1
        self.digests = [hashlib.sha256(bytes([n])).hexdigest() for n in range(17)]
        self.upload = dict(version="v1", sha256="c" * 64, size=size, updated=int(time.time()), mode="multipart",
                           part_size=256 * 1024**2, parts=17, part_sha256=self.digests)
        joined = b"".join(bytes.fromhex(d) for d in self.digests)
        self.obj = dict(VersionId="v1", ServerSideEncryption="AES256", ContentLength=size,
                        Metadata=dict(controller="a" * 32, recipient="age1recipient"),
                        ChecksumSHA256=b64(hashlib.sha256(joined).digest()) + "-17",
                        LastModified=datetime.now(timezone.utc).isoformat())

    def test_composite_checksum_matches_the_recorded_parts(self):
        self.assertEqual(recovery.verify_object(self.cfg, self.upload, self.obj)["parts"], 17)

    def test_wrong_part_count_digest_or_shape_is_rejected(self):
        whole = b64(bytes.fromhex("c" * 64))
        for upload, obj in (
            ({}, dict(ChecksumSHA256=self.obj["ChecksumSHA256"][:-3] + "-16")),
            ({}, dict(ChecksumSHA256=whole)),
            (dict(part_sha256=["0" * 64] + self.digests[1:]), {}),
            (dict(part_sha256=self.digests[:-1], parts=16), {}),
            (dict(parts=18), {}),
            (dict(part_size=128 * 1024**2), {}),
            (dict(size=4 * 1024**3, parts=16, part_sha256=self.digests[:-1]), dict(ContentLength=4 * 1024**3)),
            (dict(part_sha256=self.digests[:-1] + ["C" * 64]), {}),
            (dict(mode="single"), {}),
            (dict(mode="other"), {}),
            (dict(version="v0"), {}),
        ):
            with self.subTest(upload=list(upload), obj=list(obj)), self.assertRaises((Invalid, KeyError)):
                recovery.verify_object(self.cfg, dict(self.upload, **upload), dict(self.obj, **obj))

    def test_single_uploads_verify_as_before(self):
        single = dict(version="v1", sha256="c" * 64, size=10, updated=int(time.time()))
        obj = dict(self.obj, ContentLength=10, ChecksumSHA256=b64(bytes.fromhex("c" * 64)))
        for upload in (single, dict(single, mode="single")):
            recovery.verify_object(self.cfg, upload, obj)
        with self.assertRaises(Invalid):
            recovery.verify_object(self.cfg, dict(single, mode="single", parts=1), obj)


class Storage(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "forge"
        self.path.mkdir()
        self.c = dict(provider="aws", region="us-east-1", account="0" * 12)
        self.receipt = dict(id="deployment", controller="a" * 32, instance="i-1")
        self.status = "UPDATE_COMPLETE"
        self.body = recovery.template("HostRole", "forge")
        self.rule = dict(ID="PreviousExports", Status="Enabled", Filter=dict(Prefix=recovery.KEY),
                         NoncurrentVersionExpiration=dict(NoncurrentDays=14),
                         AbortIncompleteMultipartUpload=dict(DaysAfterInitiation=1))
        self.calls = []
        self.tag = None
        self.enterContext(patch.object(recovery.cloud, "aws", self.aws))

    def aws(self, c, service, verb, *args, **kw):
        self.calls.append(verb)
        if verb == "describe-stack-resource":
            return dict(StackResourceDetail=dict(StackId="deployment", ResourceType="AWS::IAM::Role",
                                                 PhysicalResourceId="HostRole"))
        if verb == "describe-stacks":
            return dict(Stacks=[dict(StackId="stack", StackStatus=self.status, Tags=[
                dict(Key="MillwrightPlan", Value=self.tag)], Outputs=[dict(OutputKey="Bucket", OutputValue="archive")],
                CreationTime="2026-12-01T00:00:00+00:00")])
        if verb == "update-stack":
            self.assertIn("--client-request-token", args)
            self.tag, self.status = args[args.index("--client-request-token") + 1], "UPDATE_IN_PROGRESS"
            return dict(StackId="stack")
        if verb == "get-template":
            return dict(TemplateBody=json.dumps(self.body))
        if verb == "get-bucket-versioning":
            return dict(Status="Enabled")
        if verb == "get-public-access-block":
            return dict(PublicAccessBlockConfiguration=dict(a=True, b=True, c=True, d=True))
        if verb == "get-bucket-lifecycle-configuration":
            return dict(Rules=[self.rule])
        raise AssertionError(verb)

    def entry(self, **extra):
        value = dict(id="stack", approval="old", deployment="deployment", bucket="archive", ready_after=1, **extra)
        save(self.path / "recovery-storage.json", value)
        return value

    def test_a_stack_created_before_multipart_is_updated_in_place_once(self):
        self.tag, self.status = "old", "CREATE_COMPLETE"
        self.entry()
        preview = recovery.storage(self.path, self.c, self.receipt, None)
        plan = preview["proposal"]
        self.assertEqual((plan["previous"], plan["stack"], plan["bucket"]), ("old", "stack", "archive"))
        self.assertEqual(plan["template"], sha(encode(self.body)))
        digest = preview["plan_sha256"]
        self.assertEqual(recovery.storage(self.path, self.c, self.receipt, digest)["state"], "updating")
        self.assertEqual(self.calls.count("update-stack"), 1)
        # Still in progress: the same approval only observes.
        self.assertEqual(recovery.storage(self.path, self.c, self.receipt, digest)["state"], "updating")
        self.status = "UPDATE_COMPLETE"
        result = recovery.storage(self.path, self.c, self.receipt, digest)
        self.assertEqual((result["state"], result["approval"], result["multipart"]), ("updated", digest, True))
        self.assertEqual(self.calls.count("update-stack"), 1)
        entry = recovery.storage_check(self.path, self.c, self.receipt)
        self.assertTrue(entry["multipart"])
        # The confirmed update keeps its identity. Its preview is the same proposal.
        self.assertEqual(recovery.storage(self.path, self.c, self.receipt, None), preview)

    def updated(self):
        """An update confirmed and saved locally, whose reply to the caller was lost."""
        self.tag, self.status = "old", "CREATE_COMPLETE"
        self.entry()
        preview = recovery.storage(self.path, self.c, self.receipt, None)
        digest = preview["plan_sha256"]
        recovery.storage(self.path, self.c, self.receipt, digest)
        self.status = "UPDATE_COMPLETE"
        recovery.storage(self.path, self.c, self.receipt, digest)
        return preview, read(self.path / "recovery-storage.json")

    def test_a_lost_reply_after_saving_replays_the_same_update_read_only(self):
        preview, saved = self.updated()
        self.assertEqual((saved["approval"], saved["updated_from"]), (preview["plan_sha256"], "old"))
        self.calls.clear()
        self.assertEqual(recovery.storage(self.path, self.c, self.receipt, None), preview)
        result = recovery.storage(self.path, self.c, self.receipt, preview["plan_sha256"])
        self.assertEqual((result["state"], result["approval"]), ("updated", preview["plan_sha256"]))
        self.assertNotIn("update-stack", self.calls)
        self.assertIn("get-template", self.calls)
        self.assertEqual(read(self.path / "recovery-storage.json"), saved)

    def test_a_replay_rechecks_the_stack_and_never_updates_it_again(self):
        preview, saved = self.updated()
        digest = preview["plan_sha256"]
        self.calls.clear()
        for change in (dict(body=dict(self.body, Outputs={})), dict(status="UPDATE_ROLLBACK_COMPLETE"),
                       dict(tag="old"), dict(tag="other")):
            with self.subTest(change=list(change)), patch.multiple(self, **change):
                with self.assertRaisesRegex(Invalid, "inspect_recovery_stack"):
                    recovery.storage(self.path, self.c, self.receipt, digest)
        with patch.object(self, "status", "UPDATE_IN_PROGRESS"):
            self.assertEqual(recovery.storage(self.path, self.c, self.receipt, digest)["state"], "updating")
        self.assertNotIn("update-stack", self.calls)
        self.assertEqual(read(self.path / "recovery-storage.json"), saved)
        save(self.path / "recovery-storage.json", dict(saved, deployment="other"))
        with self.assertRaisesRegex(Invalid, "recovery_stack_mismatch"):
            recovery.storage(self.path, self.c, self.receipt, digest)

    def test_a_different_later_proposal_needs_its_own_approval(self):
        preview, saved = self.updated()
        changed = dict(self.body, Description="changed")
        with patch.object(recovery, "template", return_value=changed):
            later = recovery.storage(self.path, self.c, self.receipt, None)
            self.assertEqual(later["proposal"]["previous"], preview["plan_sha256"])
            self.assertNotEqual(later["plan_sha256"], preview["plan_sha256"])
            with self.assertRaisesRegex(Invalid, "approval_mismatch"):
                recovery.storage(self.path, self.c, self.receipt, preview["plan_sha256"])
            self.calls.clear()
            self.assertEqual(recovery.storage(self.path, self.c, self.receipt, later["plan_sha256"])["state"],
                             "updating")
        self.assertEqual(self.calls.count("update-stack"), 1)

    def test_a_first_creation_keeps_the_create_plan(self):
        preview = recovery.storage(self.path, self.c, self.receipt, None)
        self.assertNotIn("previous", preview["proposal"])
        self.assertEqual(preview["proposal"]["stack"], "millwright-recovery-forge")

    def test_a_rolled_back_or_foreign_update_is_not_accepted(self):
        self.tag, self.status = "old", "CREATE_COMPLETE"
        self.entry()
        digest = recovery.storage(self.path, self.c, self.receipt, None)["plan_sha256"]
        recovery.storage(self.path, self.c, self.receipt, digest)
        self.tag, self.status = "old", "UPDATE_ROLLBACK_COMPLETE"
        with self.assertRaisesRegex(Invalid, "inspect_recovery_stack"):
            recovery.storage(self.path, self.c, self.receipt, digest)
        self.tag, self.status = digest, "UPDATE_COMPLETE"
        self.body = dict(self.body, Outputs={})
        with self.assertRaisesRegex(Invalid, "inspect_recovery_stack"):
            recovery.storage(self.path, self.c, self.receipt, digest)
        self.assertNotIn("multipart", read(self.path / "recovery-storage.json"))

    def test_storage_check_accepts_a_reviewed_update_and_keeps_every_other_check(self):
        self.tag = "old"
        self.entry(template=sha(encode(self.body)), multipart=True)
        recovery.storage_check(self.path, self.c, self.receipt)
        for status in ("UPDATE_ROLLBACK_COMPLETE", "UPDATE_IN_PROGRESS", "DELETE_COMPLETE"):
            self.status = status
            with self.subTest(status=status), self.assertRaisesRegex(Invalid, "recovery_stack_changed"):
                recovery.storage_check(self.path, self.c, self.receipt)
        self.status = "UPDATE_COMPLETE"
        drift = dict(self.body, Resources=dict(self.body["Resources"], Extra={}))
        with patch.object(self, "body", drift), self.assertRaisesRegex(Invalid, "recovery_stack_changed"):
            recovery.storage_check(self.path, self.c, self.receipt)
        # The lifecycle rule must keep its cleanup once multipart depends on it.
        for rule in ({k: v for k, v in self.rule.items() if k != "AbortIncompleteMultipartUpload"},
                     dict(self.rule, AbortIncompleteMultipartUpload=dict(DaysAfterInitiation=7)),
                     dict(self.rule, Expiration=dict(Days=1))):
            with self.subTest(rule=rule), patch.object(self, "rule", rule), \
                    self.assertRaisesRegex(Invalid, "recovery_bucket_changed"):
                recovery.storage_check(self.path, self.c, self.receipt)

    def test_a_legacy_stack_keeps_its_original_checks(self):
        self.tag, self.status = "old", "CREATE_COMPLETE"
        self.entry()
        self.rule = {k: v for k, v in self.rule.items() if k != "AbortIncompleteMultipartUpload"}
        recovery.storage_check(self.path, self.c, self.receipt)
        self.assertNotIn("get-template", self.calls)
        self.status = "UPDATE_COMPLETE"
        with self.assertRaisesRegex(Invalid, "recovery_stack_changed"):
            recovery.storage_check(self.path, self.c, self.receipt)


class Schedule(unittest.TestCase):
    """Multipart needs a reviewed stack and a schedule approved with it. Earlier approvals never switch."""

    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.c = dict(backupRecipient="", region="us-east-1", account="0" * 12)
        self.receipt = dict(controller="a" * 32, instance="i-1")
        self.recipient = "age1" + "a" * 58
        self.entry = dict(id="stack", bucket="archive", ready_after=0)
        self.enterContext(patch.object(recovery, "run"))
        self.storage = self.enterContext(patch.object(recovery, "storage_check", return_value=self.entry))
        self.staged = []
        self.enterContext(patch.object(recovery.cloud, "remote", self.remote))

    def remote(self, c, receipt, script, *, dispatched=None):
        self.staged.append(script)
        raise Invalid("stop_here")

    def preview(self):
        return recovery.schedule(self.path, self.c, self.receipt, self.recipient, None)

    def test_a_new_schedule_needs_the_reviewed_stack(self):
        with self.assertRaisesRegex(Invalid, "update_recovery_storage"):
            self.preview()
        self.assertEqual(self.staged, [])

    def test_a_reviewed_stack_lets_a_new_schedule_send_parts(self):
        self.entry["multipart"] = True
        plan = self.preview()["proposal"]
        self.assertEqual(plan["multipart"], dict(above_bytes=4 * 1024**3, part_bytes=256 * 1024**2, max_parts=200,
                                                 attempts_per_part=3, complete_attempts_per_export=1))
        self.assertEqual(plan["files"]["upload.py"], sha(recovery.scripts()["upload.py"]))
        self.assertNotIn("change", plan)
        # Configuration is identical for every uploader, so a change replaces exactly one file.
        self.assertNotIn("multipart", recovery.configuration(self.c, self.receipt, self.entry, self.recipient))

    def approve(self, uploader, multipart=False):
        files = {**recovery.scripts(), "upload.py": uploader}
        pins = {k: sha(v) for k, v in files.items()}
        plan = recovery.schedule_plan(self.c, self.receipt, self.entry, self.recipient, pins, None, multipart)
        save(self.path / "recovery.json", dict(state="ready", approval=sha(encode(plan)), recipient=self.recipient,
                                               producer=pins["produce.py"]))

    def test_existing_approvals_check_their_exact_uploader(self):
        current = recovery.scripts()["upload.py"]
        for name in sorted(recovery.UPLOADERS.glob("*.py")):
            earlier = name.read_bytes()
            self.assertEqual(sha(earlier), name.stem)
            for reviewed in (False, True):
                with self.subTest(uploader=name.stem[:8], reviewed=reviewed):
                    self.entry.pop("multipart", None)
                    self.approve(earlier)
                    if reviewed:
                        self.entry["multipart"] = True
                    settings = read(self.path / "recovery.json")
                    _, files, multipart = recovery.approved(settings, self.c, self.receipt, self.entry,
                                                            self.recipient, recovery.scripts())
                    self.assertEqual((files["upload.py"], multipart), (earlier, False))
                    preview = self.preview()
                    if reviewed:
                        # Only a reviewed stack offers the uploader change. Nothing switches until it is approved.
                        self.assertEqual(preview["proposal"]["change"]["uploader"], name.stem)
                        self.assertNotEqual(preview["plan_sha256"], settings["approval"])
                    else:
                        self.assertEqual(preview["plan_sha256"], settings["approval"])
                    self.assertEqual(read(self.path / "recovery.json"), settings)
                    with self.assertRaisesRegex(Invalid, "stop_here"):
                        recovery.check(self.path, self.c, self.receipt, self.entry, self.recipient, "status")
                    # Status sends only the digest. The helper runs the installed uploader if it matches.
                    self.assertTrue(self.staged[-1].endswith(f"status {settings['producer']} {name.stem}"))
                    staged = unpack(self.staged[-1], self.enterContext(tempfile.TemporaryDirectory()))
                    self.assertEqual(set(staged), {"change.py", "config.json"})
        # The current uploader is accepted only with a multipart approval on a reviewed stack.
        self.approve(current)
        with self.assertRaisesRegex(Invalid, "recovery_schedule_changed"):
            recovery.approved(read(self.path / "recovery.json"), self.c, self.receipt, self.entry, self.recipient,
                              recovery.scripts())
        self.approve(current, True)
        self.assertTrue(recovery.approved(read(self.path / "recovery.json"), self.c, self.receipt, self.entry,
                                          self.recipient, recovery.scripts())[2])
        del self.entry["multipart"]
        with self.assertRaisesRegex(Invalid, "recovery_schedule_changed"):
            recovery.approved(read(self.path / "recovery.json"), self.c, self.receipt, self.entry, self.recipient,
                              recovery.scripts())

    def test_a_larger_staging_plan_needs_a_multipart_schedule(self):
        policy = dict(material=1, data_reserve=1, data_device=1, output_inode=1, data_filesystem=1,
                      scratch_filesystem=2, scratch=dict(device=2, inode=1, reserve=1, limit=6 * 1024**3,
                                                         directory="/srv/stage"))
        with self.assertRaisesRegex(Invalid, "invalid_archive_staging"):
            recovery.staging_policy(policy)
        recovery.staging_policy(policy, 256 * 1024**2 * 200)
        self.approve((recovery.UPLOADERS / (recovery.ORIGINAL_UPLOADER + ".py")).read_bytes())
        with self.assertRaisesRegex(Invalid, "invalid_archive_staging"):
            recovery.schedule(self.path, self.c, self.receipt, self.recipient, None, staging=policy)


class Status(unittest.TestCase):
    """A failed run's named stop reaches the backups row. A lost completion is settled only by readback."""

    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.c = dict(backupRecipient="", region="us-east-1", account="0" * 12, provider="aws")
        self.receipt = dict(controller="a" * 32, instance="i-1")
        self.recipient = "age1" + "a" * 58
        self.entry = dict(id="stack", bucket="archive", ready_after=0, multipart=True)
        self.enterContext(patch.object(recovery, "storage_check", return_value=self.entry))
        files = recovery.scripts()
        pins = {k: sha(v) for k, v in files.items()}
        plan = recovery.schedule_plan(self.c, self.receipt, self.entry, self.recipient, pins, None, True)
        save(self.path / "recovery.json", dict(state="ready", approval=sha(encode(plan)), recipient=self.recipient,
                                               producer=pins["produce.py"]))
        self.output = ""
        self.enterContext(patch.object(recovery.cloud, "remote", self.remote))
        self.enterContext(patch.object(recovery.cloud, "remote_invocation", lambda c, r, run: dict(
            Status="Failed", StandardOutputContent=self.output)))
        self.obj = None
        self.enterContext(patch.object(recovery.cloud, "aws", lambda *a: self.obj))

    def remote(self, c, receipt, script, *, dispatched=None):
        dispatched("command-1")
        raise Invalid("ssm_operation_failed")

    def test_a_retention_stop_is_named_in_the_backups_row(self):
        import factory_control
        self.output = '{"reason": "retention_blocked"}\n'
        self.assertEqual(recovery.archive_status(self.path, self.c, self.receipt), (False, "retention_blocked"))
        for text in ("", "not json", '{"reason": "anything"}', '["retention_blocked"]'):
            self.output = text
            self.assertEqual(recovery.archive_status(self.path, self.c, self.receipt), (False, None))
        self.output = '{"reason": "retention_blocked"}\n'
        save(self.path / "deployment.json", dict(self.receipt, boot="original"))
        save(self.path / "recovery-storage.json", {})
        ok = (True, "", "", "agent", "ready", {})
        data = dict(host=True, storage=True, service=True, worker=True, health=True, boot="new", backup=True,
                    agents={}, routes={}, projects=[], autonomous=False, updates={})
        self.enterContext(patch.object(factory_control, "probe", return_value=data))
        self.enterContext(patch.object(factory_control.cloud, "snapshots", return_value=True))
        self.enterContext(patch("factory_access.readiness", return_value={}))
        self.enterContext(patch("factory_console.readiness", return_value=[]))
        self.enterContext(patch("factory_updates.readiness", return_value=ok))
        self.enterContext(patch("factory_updates.starvation", return_value=ok))
        rows = factory_control.observe(self.path, dict(self.c))["checks"]
        row, = [r for r in rows if r["id"] == "backups" and r.get("kind") == "s3"]
        self.assertEqual((row["state"], row["reason"]), ("partial", "retention_blocked"))
        # The row names the separate read-only check. Status itself never scans local exports.
        self.assertIn("--inspect-retention", row["next"])
        self.assertIn("docs/factory-recovery.md#retention-blocked", row["next"])
        self.assertIn("\n### Retention blocked\n", (ROOT / "docs/factory-recovery.md").read_text())
        self.output = "{}"
        rows = factory_control.observe(self.path, dict(self.c))["checks"]
        row, = [r for r in rows if r["id"] == "backups" and r.get("kind") == "s3"]
        self.assertEqual(row["reason"], "offsite_archive_unverified")

    def pending(self):
        digests = [hashlib.sha256(bytes([n])).hexdigest() for n in range(17)]
        joined = b"".join(bytes.fromhex(d) for d in digests)
        size = 4 * 1024**3 + 1
        pending = dict(sha256="c" * 64, size=size, updated=int(time.time()), mode="multipart",
                       part_size=256 * 1024**2, parts=17, part_sha256=digests, upload_id="upload-1")
        self.obj = dict(VersionId="landed", ServerSideEncryption="AES256", ContentLength=size,
                        Metadata=dict(controller="a" * 32, recipient=self.recipient),
                        ChecksumSHA256=b64(hashlib.sha256(joined).digest()) + "-17",
                        LastModified=datetime.now(timezone.utc).isoformat())
        return pending

    def test_a_lost_completion_is_settled_by_the_matching_composite_only(self):
        pending = self.pending()
        self.output = json.dumps(dict(reason="archive_unconfirmed", pending=pending))
        result = recovery.check(self.path, self.c, self.receipt, self.entry, self.recipient, "status")
        self.assertEqual((result["version"], result["parts"]), ("landed", 17))
        self.assertEqual(read(self.path / "recovery-latest.json")["version"], "landed")
        self.assertEqual(recovery.archive_status(self.path, self.c, self.receipt), (True, None))
        for change in (dict(ChecksumSHA256=self.obj["ChecksumSHA256"].replace("-17", "-16")),
                       dict(ContentLength=pending["size"] - 1), dict(Metadata={})):
            self.obj = dict(self.obj, **change)
            with self.subTest(change=list(change)):
                self.assertEqual(recovery.archive_status(self.path, self.c, self.receipt),
                                 (False, "archive_unconfirmed"))
            self.pending()
        for bad in (dict(pending, version="landed"), dict(pending, mode="single")):
            self.output = json.dumps(dict(reason="archive_unconfirmed", pending=bad))
            self.assertEqual(recovery.archive_status(self.path, self.c, self.receipt), (False, "archive_unconfirmed"))


    def test_an_unproven_completion_reply_resolves_only_by_exact_readback(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.multiple(aws_archive, PART=16, SINGLE=32, PARTS=10, CHUNK=5))
        self.enterContext(patch.multiple(recovery, PART=16, SINGLE=32, PARTS=10))
        pins = {k: sha(v) for k, v in recovery.scripts().items()}
        plan = recovery.schedule_plan(self.c, self.receipt, self.entry, self.recipient, pins, None, True)
        save(self.path / "recovery.json", dict(read(self.path / "recovery.json"), approval=sha(encode(plan))))
        data = HEADER + bytes(range(18))
        path = work / ("mw-" + "d" * 32 + ".age")
        path.write_bytes(data)
        path.chmod(0o600)
        cfg = dict(controller="a" * 32, recipient=self.recipient, bucket="archive", key=recovery.KEY,
                   account="0" * 12)
        for name, reply in (("missing_version", lambda r: dict(r, VersionId=None)),
                            ("missing_checksum", lambda r: dict(r, ChecksumSHA256=None)),
                            ("wrong_checksum", lambda r: dict(r, ChecksumSHA256=b64(b"x" * 32) + "-3"))):
            with self.subTest(reply=name):
                s3 = FakeS3()
                s3.reply = reply
                export = dict(output=str(path), recipient=self.recipient, bytes=40,
                              sha256=hashlib.sha256(data).hexdigest(), updated=int(time.time()))
                with self.assertRaises(aws_archive.Stop) as stop:
                    aws_archive.send(s3, cfg, export, work, os.getuid())
                self.assertEqual(s3.ops().count("CompleteMultipartUpload"), 1)
                self.assertNotIn("AbortMultipartUpload", s3.ops())
                self.output = json.dumps(dict(reason=stop.exception.reason, pending=stop.exception.pending))
                exact = dict(VersionId="landed", ServerSideEncryption="AES256", ContentLength=40,
                             Metadata=dict(controller="a" * 32, recipient=self.recipient),
                             ChecksumSHA256=composite(data, 16), LastModified=datetime.now(timezone.utc).isoformat())
                old = (datetime.now(timezone.utc).timestamp() - 7200)
                for change in (dict(ChecksumSHA256=b64(b"x" * 32) + "-3"), dict(ChecksumSHA256=None),
                               dict(ContentLength=41), dict(Metadata={}), dict(VersionId=None),
                               dict(ServerSideEncryption=None),
                               dict(LastModified=datetime.fromtimestamp(old, timezone.utc).isoformat())):
                    self.obj = dict(exact, **change)
                    with self.assertRaisesRegex(Invalid, "archive_unconfirmed"):
                        recovery.check(self.path, self.c, self.receipt, self.entry, self.recipient, "status")
                self.assertFalse((self.path / "recovery-latest.json").exists())
                # Evidence without the upload it came from is not accepted either.
                self.obj = exact
                pending = {k: v for k, v in stop.exception.pending.items() if k != "upload_id"}
                self.output = json.dumps(dict(reason="archive_unconfirmed", pending=pending))
                self.assertEqual(recovery.archive_status(self.path, self.c, self.receipt), (False, "archive_unconfirmed"))
                self.output = json.dumps(dict(reason="archive_unconfirmed", pending=stop.exception.pending))
                result = recovery.check(self.path, self.c, self.receipt, self.entry, self.recipient, "status")
                self.assertEqual((result["version"], result["parts"], result["size"]), ("landed", 3, 40))
                self.assertNotIn("upload_id", read(self.path / "recovery-latest.json"))
                (self.path / "recovery-latest.json").unlink()


class CommandSize(unittest.TestCase):
    """Every command path keeps 1,000 characters below the bound, with the longest values each field allows."""

    MARGIN = 1000

    def worst(self, seed):
        rng = random.Random(seed)

        def text(n, pool):
            return "".join(rng.choices(pool, k=n))

        recipient = "age1pq1" + text(1952, "023456789acdefghjklmnpqrstuvwxyz")
        cfg = recovery.configuration(
            dict(backupRecipient="", region="ap-southeast-5", account=text(12, "0123456789")),
            dict(controller=text(32, "0123456789abcdef")),
            dict(bucket=text(63, "abcdefghijklmnopqrstuvwxyz0123456789")), recipient)
        ceiling = aws_archive.PART * aws_archive.PARTS
        staging = dict(material=2**63 - 1, data_reserve=2**63 - 1 - ceiling, data_device=2**63 - 1,
                       output_inode=2**63 - 1, data_filesystem=2**64 - 1, scratch_filesystem=2**64 - 2,
                       scratch=dict(device=2**63 - 2, inode=2**63 - 1, reserve=2**63 - 1, limit=49 * 1024**3,
                                    directory="/" + text(511, "abcdefghijklmnopqrstuvwxyz0123456789-_.")))
        return cfg, staging

    def paths(self, cfg, staging):
        current = (recovery.SCRIPTS / "aws_producer.py").read_bytes()
        helpers = list(recovery.earlier_helpers())
        uploaders = [recovery.scripts()["upload.py"], *recovery.earlier_uploaders()]
        old = "f" * 64
        for policy in (None, staging):
            files = recovery.scripts(policy, aws_archive.PART * aws_archive.PARTS)
            if policy is None:
                yield "apply", recovery.command(files, cfg, "apply")
            for uploader in uploaders:
                programs = dict(files, **{"upload.py": uploader})
                yield "status", recovery.command(programs, cfg, "status", old, current)
                yield "upgrade", recovery.command(programs, cfg, "upgrade", old, current)
                for helper in helpers:
                    yield "earlier confirm", recovery.command(programs, cfg, "confirm", old, helper)
            yield "uploader", recovery.command(files, cfg, "uploader", old, current, sha(uploaders[1]))

    def test_every_path_keeps_its_margin(self):
        self.assertEqual(recovery.COMMAND, 15000)
        widths = {}
        for seed in range(16):
            for name, script in self.paths(*self.worst(seed)):
                widths[name] = max(widths.get(name, 0), len(script))
        self.assertEqual(set(widths), {"apply", "status", "upgrade", "earlier confirm", "uploader"})
        for name, width in widths.items():
            with self.subTest(path=name, width=width):
                self.assertLessEqual(width, recovery.COMMAND - self.MARGIN)

    def test_the_bundle_holds_exactly_the_checked_files(self):
        cfg, staging = self.worst(0)
        files = recovery.scripts(staging, aws_archive.PART * aws_archive.PARTS)
        script = recovery.command(files, cfg, "upgrade", "f" * 64, (recovery.SCRIPTS / "aws_producer.py").read_bytes())
        payload = re.search(r"^echo (\S+) \| base64 -d \| /usr/bin/python3 -IBc ", script, re.M)[1]
        with tarfile.open(fileobj=io.BytesIO(lzma.decompress(base64.b64decode(payload)))) as archive:
            members = {m.name: archive.extractfile(m).read() for m in archive.getmembers()}
            self.assertTrue(all(m.isreg() and m.mode == 0o600 for m in archive.getmembers()))
        self.assertEqual(set(members), {"change.py", "next.py", "config.json"})
        self.assertEqual(members["next.py"], files["produce.py"])
        self.assertEqual(json.loads(members["config.json"]), cfg)
        checks = script.split("\nsha256sum --check --status <<E\n", 1)[1].split("\nE\n", 1)[0].splitlines()
        self.assertEqual(sorted(checks), sorted(f"{sha(content)}  $d/{name}" for name, content in members.items()))
        # The host unpacks with its own Python into the temporary directory only.
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        unpack = script.splitlines()[4].replace("/usr/bin/python3", sys.executable).replace('"$d"', str(work))
        subprocess.run(["sh", "-c", unpack], check=True)
        self.assertEqual({p.name: p.read_bytes() for p in work.iterdir()}, members)


@unittest.skipUnless(__import__("importlib").util.find_spec("botocore"), "optional botocore request validation")
class Requests(unittest.TestCase):
    """The real S3 model accepts every request shape the uploader sends."""

    def test_multipart_request_shapes(self):
        import botocore.session
        from botocore.stub import Stubber
        work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.multiple(aws_archive, PART=16, SINGLE=32, PARTS=10))
        data = HEADER + b"x" * 18
        path = work / ("mw-" + "c" * 32 + ".age")
        path.write_bytes(data)
        path.chmod(0o600)
        export = dict(output=str(path), recipient="r", bytes=40, sha256=hashlib.sha256(data).hexdigest(), updated=1)
        cfg = dict(controller="a" * 32, recipient="r", bucket="archive", key=recovery.KEY, account="0" * 12)

        class Reads:
            """Matches a body that reads, from its start, exactly these bytes."""
            def __init__(self, data):
                self.data = data

            def __eq__(self, body):
                body.seek(0)
                return body.read() == self.data

        client = botocore.session.get_session().create_client(
            "s3", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
        target = dict(Bucket="archive", Key=recovery.KEY, ExpectedBucketOwner="0" * 12)
        chunks = [data[i:i + 16] for i in range(0, 40, 16)]
        sums = [b64(hashlib.sha256(c).digest()) for c in chunks]
        with Stubber(client) as stub:
            stub.add_response("create_multipart_upload", dict(UploadId="u"), dict(
                target, ChecksumAlgorithm="SHA256", ServerSideEncryption="AES256",
                Metadata=dict(controller="a" * 32, recipient="r")))
            stub.add_response("upload_part", dict(ETag="e1", ChecksumSHA256=sums[0]), dict(
                target, UploadId="u", PartNumber=1, Body=Reads(chunks[0]), ChecksumSHA256=sums[0]))
            stub.add_client_error("upload_part", "SlowDown", http_status_code=503)
            for n in (2, 3):
                stub.add_response("upload_part", dict(ETag="e%d" % n, ChecksumSHA256=sums[n - 1]), dict(
                    target, UploadId="u", PartNumber=n, Body=Reads(chunks[n - 1]), ChecksumSHA256=sums[n - 1]))
            parts = [dict(PartNumber=n, ETag="e%d" % n, ChecksumSHA256=sums[n - 1]) for n in (1, 2, 3)]
            stub.add_response("complete_multipart_upload",
                              dict(VersionId="v", ChecksumSHA256=composite(data, 16)),
                              dict(target, UploadId="u", MultipartUpload=dict(Parts=parts)))
            receipt = aws_archive.send(client, cfg, export, work, os.getuid())
            stub.assert_no_pending_responses()
        self.assertEqual((receipt["version"], receipt["parts"]), ("v", 3))
        with Stubber(client) as stub:
            stub.add_response("create_multipart_upload", dict(UploadId="u"))
            stub.add_client_error("upload_part", "InternalError", http_status_code=500)
            stub.add_client_error("upload_part", "InternalError", http_status_code=500)
            stub.add_client_error("upload_part", "InternalError", http_status_code=500)
            stub.add_response("abort_multipart_upload", {}, dict(target, UploadId="u"))
            with self.assertRaises(Exception):
                aws_archive.send(client, cfg, export, work, os.getuid())
            stub.assert_no_pending_responses()


if __name__ == "__main__":
    unittest.main()
