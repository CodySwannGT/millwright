"""Real local encryption, packaging and failure checks for the optional AWS recovery component."""

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from helper import ROOT

sys.path.insert(0, str(ROOT / "scripts"))
import aws_archive
import factory_recovery as recovery
import recovery_drill
import recovery_guest
import rehearse
from factory_common import Invalid, save


class Recovery(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name).resolve()
        self.key = self.work / "age.key"
        self.cfg = dict(controller="a"*32, recipient="public-recipient")
        self.archive = self.work / ("mw-" + "b"*32 + ".age")
        self.data = b"age-encryption.org/v1\ninvalid"
        self.archive.write_bytes(self.data)
        self.archive.chmod(0o600)
        self.digest = hashlib.sha256(self.data).hexdigest()
        self.record = dict(version="uploaded", size=len(self.data), updated=int(time.time()), sha256=self.digest)

    def test_retention_permissions_and_transport(self):
        resources = recovery.template("HostRole", "forge")["Resources"]
        bucket = resources["Archive"]
        self.assertEqual(bucket["DeletionPolicy"], "Retain")
        props = bucket["Properties"]
        self.assertEqual(props["VersioningConfiguration"]["Status"], "Enabled")
        self.assertTrue(all(props["PublicAccessBlockConfiguration"].values()))
        rule, = props["LifecycleConfiguration"]["Rules"]
        self.assertNotIn("Expiration", rule)
        self.assertEqual(rule["NoncurrentVersionExpiration"]["NoncurrentDays"], 14)
        self.assertEqual(rule["AbortIncompleteMultipartUpload"], {"DaysAfterInitiation": 1})
        statement, = resources["Writer"]["Properties"]["PolicyDocument"]["Statement"]
        self.assertEqual(statement["Action"], ["s3:PutObject", "s3:AbortMultipartUpload"])
        self.assertNotIn("*", json.dumps(statement["Resource"]))
        self.assertIn(recovery.KEY, json.dumps(statement["Resource"]))
        self.assertEqual(statement["Condition"]["Bool"]["aws:SecureTransport"], "true")
        with self.assertRaises(Invalid):
            recovery.template("wrong/role", "forge")
        with self.assertRaises(Invalid):
            recovery.command({"../redirect": b""}, self.cfg, "apply")
        script = recovery.command(recovery.scripts(), self.cfg, "status")
        self.assertLess(len(script), recovery.COMMAND)
        self.assertNotIn("AGE-SECRET", script)
        subprocess.run(["sh", "-n"], check=True, input=script.encode())

    def test_match_version_metadata_integrity_and_time(self):
        cfg = dict(self.cfg, bucket="private")
        now = datetime.now(timezone.utc)
        obj = dict(Metadata=self.cfg, ChecksumSHA256=base64.b64encode(bytes.fromhex(self.digest)).decode(),
                   VersionId="uploaded", ContentLength=len(self.data), ServerSideEncryption="AES256",
                   LastModified=now.isoformat())
        proof = recovery.verify_object(cfg, self.record, obj)
        self.assertEqual(proof["sha256"], self.digest)
        for wrong in [dict(VersionId="earlier"), dict(ChecksumSHA256="mismatch"), dict(Metadata={}),
                      dict(ContentLength=0), dict(ServerSideEncryption=""), dict(LastModified=(now-timedelta(days=2)).isoformat())]:
            with self.assertRaises(Invalid):
                recovery.verify_object(cfg, self.record, dict(obj, **wrong))
        with self.assertRaises(Invalid):
            recovery.verify_object(cfg, dict(self.record, version="null"), dict(obj, VersionId="null"))

    @unittest.skipUnless(shutil.which("age-keygen"), "requires the optional operator age-keygen CLI")
    def test_custody_and_local_isolation(self):
        subprocess.run(["age-keygen", "-o", self.key], check=True, capture_output=True)
        self.cfg["recipient"] = subprocess.check_output(["age-keygen", "-y", self.key], text=True).strip()
        identity = recovery_drill.key(self.key, self.cfg["recipient"])
        derived = subprocess.check_output(["age-keygen", "-y"], input=identity, text=True)
        self.assertEqual(derived.strip(), self.cfg["recipient"])
        with self.assertRaises(Invalid):
            recovery_drill.key(self.key, "other")
        self.key.chmod(0o640)
        with self.assertRaises(Invalid):
            recovery_drill.key(self.key, self.cfg["recipient"])
        with self.assertRaises(Invalid):
            recovery_drill.container("ubuntu:latest")
        with self.assertRaises(Invalid):
            recovery_drill.rehearse([], dict(self.record, sha256="0"*64), identity, "", self.archive)

    def test_native_recovery_identity_and_schedule(self):
        # Exercise the default on every supported installation, plus the hybrid format on age 1.3.
        help_text = subprocess.run(["age-keygen", "-h"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout
        formats = [[], ["-pq"]] if b"-pq" in help_text else [[]]
        for flags in formats:
            with self.subTest(flags=flags):
                private = subprocess.check_output(["age-keygen", *flags], stderr=subprocess.DEVNULL)
                public = subprocess.check_output(["age-keygen", "-y"], input=private, stderr=subprocess.DEVNULL)
                recipient = public.decode().strip()
                if flags:
                    self.assertTrue(recipient.startswith("age1pq1"))
                self.key.write_bytes(private)
                self.key.chmod(0o600)
                actual = recovery_drill.key(self.key, recipient)
                with self.assertRaisesRegex(Invalid, "wrong_recovery_identity"):
                    recovery_drill.key(self.key, recipient + "x")
                self.assertEqual(len(actual.splitlines()), 1)
                encrypted = subprocess.run(["age", "-r", recipient], input=b"fixture",
                                           capture_output=True, check=True).stdout
                self.assertEqual(subprocess.run(["age", "-d", "-i", self.key], input=encrypted,
                                                capture_output=True, check=True).stdout, b"fixture")
                # Reject malformed identities locally, before passing anything to the CLI.
                header, separator, _ = actual.partition("1")
                for other in (actual + actual, "foreign\n" + actual, actual.replace("AGE-", "PLUGIN-"),
                              header + separator, actual.lower(), actual.replace("KEY-", "KEY-X-"),
                              actual.rstrip() + "!", actual.rstrip() + " "):
                    self.key.write_text(other)
                    with self.assertRaisesRegex(Invalid, "single_age_identity"):
                        recovery_drill.key(self.key, recipient)
                self.preview_recipient(recipient)

    def preview_recipient(self, recipient):
        c = dict(backupRecipient="", account="0"*12, region="us-east-1")
        receipt = dict(instance="fixture", controller="b"*32)
        entry = dict(id="stack", bucket="archive", ready_after=0, multipart=True)
        with patch.object(recovery, "storage_check", return_value=entry), patch.object(recovery.cloud, "remote") as remote:
            result = recovery.schedule(self.work, c, receipt, recipient, None)
            self.assertEqual(result["proposal"]["recipient"], recipient)
            remote.assert_not_called()
            self.assertFalse((self.work/"recovery.json").exists())
        cfg = recovery.configuration(c, receipt, entry, recipient)
        self.assertLessEqual(sum(len(k)+len(cfg[k]) for k in ("controller", "recipient")), 2048)
        script = recovery.command(recovery.scripts(), cfg, "apply")
        if recipient.startswith("age1pq1"):
            self.assertLess(script.index("age -r"), script.index('"$d/upload.py" apply'))
            self.assertNotIn(recipient, script)
            self.assertNotIn("AGE-SECRET", script)
            helper = (recovery.SCRIPTS / "aws_producer.py").read_bytes()
            upgrade = recovery.command(recovery.scripts(), cfg, "upgrade", "f"*64, helper)
            self.assertLess(upgrade.index("age -r"), upgrade.index('"$d/change.py" upgrade'))
            self.assertLess(len(upgrade), recovery.COMMAND)
        self.assertLess(len(script), recovery.COMMAND)

    def test_hybrid_preview_checks_command_size_and_preserves_previous_custody(self):
        recipient = "age1pq1" + "p"*1952
        receipt = dict(instance="fixture", controller="b"*32)
        entry = dict(id="stack", bucket="archive", ready_after=0, multipart=True)
        cfg = dict(backupRecipient="", account="0"*12, region="us-east-1")
        files = dict(recovery.scripts())
        files["produce.py"] = os.urandom(16000)
        with patch.object(recovery, "storage_check", return_value=entry), patch.object(recovery, "run"), \
                patch.object(recovery, "scripts", return_value=files), patch.object(recovery.cloud, "remote") as remote:
            with self.assertRaisesRegex(Invalid, "invalid_recovery_command"):
                recovery.schedule(self.work, cfg, receipt, recipient, None)
            self.assertFalse((self.work / "recovery.json").exists())
            with self.assertRaisesRegex(Invalid, "bootstrap_recipient_conflict"):
                recovery.schedule(self.work, dict(cfg, backupRecipient="age1"+"a"*58), receipt, recipient, None)
            save(self.work / "recovery.json", dict(recipient="age1"+"a"*58))
            with self.assertRaisesRegex(Invalid, "recovery_recipient_conflict"):
                recovery.schedule(self.work, cfg, receipt, recipient, None)
            remote.assert_not_called()

    def test_recipient_shape_stops_before_any_external_lookup(self):
        with patch.object(recovery, "storage_check") as lookup, patch.object(recovery, "run") as run:
            for bad in (None, "age1pq1" + "p"*1951, "age1pq1" + "p"*1953,
                        "age1pq1" + "b"*1952, "age1pq1" + "p"*1952 + "\n", "age1" + "p"*1952):
                with self.assertRaisesRegex(Invalid, "public_age_recipient_required"):
                    recovery.schedule(self.work, {}, {}, bad, None)
            lookup.assert_not_called()
            run.assert_not_called()

    def test_unattended_drill_is_isolated_and_pinned(self):
        image = "sha256:" + "a"*64
        with self.assertRaises(Invalid):
            recovery_drill.container("latest")
        base = recovery_drill.isolated_command(["docker", "--host", "unix:///var/run/docker.sock"], image)
        for disk in (False, True):
            cmd = rehearse.command(base, Path("/srv/millwright"), disk)
            self.assertEqual(cmd[-4:-1], [image, "-IB", "-c"])
            for flag in ("--rm", "--read-only", "--network=none", "--pull=never", "--log-driver=none",
                         "--cap-drop=ALL", "--user=10001:10001", "--ulimit=core=0", "--tmpfs=/tmp:mode=1777"):
                self.assertIn(flag, cmd)
            self.assertFalse(any("bind" in a for a in cmd[:-1]))
            volumes = [a for a in cmd if a.startswith("--mount")]
            self.assertEqual(volumes, ["--mount=type=volume,destination=/scratch"] if disk else [])
            self.assertEqual("--memory-swap=1g" in cmd, disk)
        with self.assertRaises(Invalid):
            rehearse.command(base, Path("/extra:flags"), True)

    def test_new_upload_uses_a_fresh_guard_even_if_the_sdk_redirects(self):
        session = Mock()
        session.client.side_effect = [Mock(), Mock()]
        config = Mock()
        with patch.dict(sys.modules, {"botocore.config": config}):
            for _ in range(2):
                client = aws_archive.writer(session)
                config.Config.assert_called_with(retries={"total_max_attempts": 1})
                session.client.assert_called_with("s3", config=config.Config.return_value)
                (put, first), (complete, other) = [c.args for c in client.meta.events.register_first.call_args_list]
                self.assertEqual((put, complete),
                                 ("before-send.s3.PutObject", "before-send.s3.CompleteMultipartUpload"))
                # A PUT and a completion share one budget.
                self.assertIs(first, other)
                first(request=object())
                for _ in range(2):
                    with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                        first(request=object())

    def test_lost_upload_receipt_preserves_last_confirmed_version(self):
        cfg = dict(self.cfg, region="us-east-1", bucket="fixture", account="0"*12, key=recovery.KEY)
        export = dict(output=str(self.archive), recipient=cfg["recipient"], bytes=len(self.data),
                      sha256=self.digest, updated=self.record["updated"])
        (self.work / "config.json").write_text(json.dumps(cfg))
        last = self.work / "last.json"
        last.write_bytes(b'{"version":"prior"}')
        sdk, config = Mock(), Mock()
        session = sdk.Session.return_value
        session.get_credentials.return_value.method = "iam-role"
        client = session.client.return_value
        stored = []

        def accept(**request):
            client.meta.events.register_first.call_args.args[1](request=request)
            stored.append(request["Body"].read())
            raise TimeoutError()

        client.put_object.side_effect = accept
        with patch.dict(sys.modules, {"boto3": sdk, "botocore.config": config}), \
                patch.multiple(aws_archive, BASE=self.work, LOCAL=self.work, LAST=last), \
                patch.object(aws_archive, "produce", return_value=export):
            with self.assertRaises(TimeoutError):
                aws_archive.upload(os.getuid())
        self.assertEqual(stored, [self.data])
        self.assertEqual(last.read_bytes(), b'{"version":"prior"}')

    def test_refuse_unsafe_upload_before_network_access(self):
        record = dict(output=str(self.archive), recipient=self.cfg["recipient"], bytes=len(self.data), sha256=self.digest)

        def denied(**changes):
            with self.assertRaises((RuntimeError, OSError)):
                aws_archive.send(None, self.cfg, dict(record, **changes), self.work, os.getuid())

        denied(sha256="1"*64)
        denied(output=str(self.key))
        denied(recipient="other")
        denied(bytes=0)
        self.archive.chmod(0o644)
        denied()
        self.archive.unlink()
        self.key.touch()
        self.archive.symlink_to(self.key)
        denied()

    def test_publication_counts_survive_the_guest_and_both_transports(self):
        # No ordinary effects are uncertain. A push and a tracker write still need reconciliation.
        result = dict(detached=[], uncertain=[], reference_conflicts=["private"],
                      publications=[dict(kind="git_effect", id="push"), dict(kind="github_effect", id="comment")])
        counts = dict(detached=0, uncertain=0, publications=2, reference_conflicts=1)
        prefix = dict(count=7, head="c"*64)
        message = dict(controller=self.cfg["controller"], paused=True, sha256=self.digest, events=10,
                       projects=3, mirrors=3, heads_sha256="b"*64, snapshot_audit=prefix)
        expected = dict(message, **counts)
        def run(payload, routine):
            # The guest consumes the actual framed header and encrypted fixture in a subprocess.
            program = "import sys; sys.stdin.buffer.read(); print(sys.argv[1])"
            cmd = [sys.executable, "-IB", "-c", program, json.dumps(payload)]
            return recovery_drill.rehearse(cmd, message, "fixture", "", self.archive, routine=routine)

        for mode in (None, {"disk": False}):
            got = run(dict(expected, private="do not copy"), mode)
            self.assertEqual({k: got.get(k) for k in counts}, counts)
            self.assertNotIn("private", got)
            for field in counts:
                for bad in (None, False, -1, 0.5, "0"):
                    with self.subTest(field=field, value=bad, routine=bool(mode)), self.assertRaises(Invalid):
                        recovery_drill.verify_proof(dict(expected, **{field: bad}), message, mode)
                with self.assertRaises(Invalid):
                    recovery_drill.verify_proof({k: v for k, v in expected.items() if k != field}, message, mode)
        self.assertEqual(recovery_guest.reconciliation(result), counts)
        del result["reference_conflicts"]
        self.assertEqual(recovery_guest.reconciliation(result), dict(counts, reference_conflicts=0))
        del result["publications"]
        with self.assertRaises(RuntimeError):
            recovery_guest.reconciliation(result)

    def test_drill_status_separates_restore_from_unfinished_work(self):
        proof = dict(controller=self.cfg["controller"], paused=True, approval="d"*64, observed=int(time.time()))
        save(self.work / "recovery.json", dict(approval=proof["approval"]))
        def status(**extra):
            save(self.work / "recovery-drill.json", dict(proof, **extra))
            actual = recovery.drill_status(self.work, self.cfg)
            self.assertEqual(actual["last_test"], proof["observed"])
            return actual
        clean = dict(detached=0, uncertain=0, publications=0, reference_conflicts=0)
        self.assertEqual(status()["reason"], "reconciliation_unknown")
        self.assertTrue(status(**clean)["ok"])
        old = status(uncertain=2, detached=0)
        self.assertEqual(old["reason"], "reconciliation_required")
        self.assertIsNone(old["reconciliation"]["publications"])
        self.assertEqual(old["reconciliation"]["uncertain"], 2)
        for kind in clean:
            counts = dict(clean, **{kind: 1})
            row = status(**counts)
            self.assertFalse(row["ok"])
            self.assertEqual(row["reason"], "reconciliation_required")
            self.assertEqual(row["reconciliation"], counts)
            self.assertEqual(status(**dict(clean, **{kind: False}))["reason"], "reconciliation_unknown")
        status(**dict(clean, publications=2))
        other = recovery.drill_status(self.work, dict(controller="b"*32))
        self.assertIsNone(other["last_test"])
        self.assertNotIn("reconciliation", other)

    def test_factory_reports_partial_until_the_drill_accounts_for_publications(self):
        import factory_control
        save(self.work / "deployment.json", dict(controller=self.cfg["controller"], boot="original"))
        save(self.work / "recovery-storage.json", {})
        save(self.work / "recovery.json", dict(approval="d"*64))
        observed = int(time.time())
        proof = dict(controller=self.cfg["controller"], paused=True, approval="d"*64, observed=observed,
                     uncertain=0, detached=0, reference_conflicts=0)
        ok = (True, "", "", "agent", "ready", {})
        data = dict(host=True, storage=True, service=True, worker=True, health=True, boot="new", backup=True,
                    agents={}, routes={}, projects=[], autonomous=False, updates={})
        self.enterContext(patch.object(factory_control, "probe", return_value=data))
        self.enterContext(patch.object(factory_control.cloud, "snapshots", return_value=True))
        self.enterContext(patch.object(recovery, "archive_report", return_value=(True, None, "")))
        self.enterContext(patch("factory_access.readiness", return_value={}))
        self.enterContext(patch("factory_console.readiness", return_value=[]))
        self.enterContext(patch("factory_updates.readiness", return_value=ok))
        self.enterContext(patch("factory_updates.starvation", return_value=ok))
        for count, state, reason in [(2, "partial", "reconciliation_required"),
                                     (0, "ready", "observed"), (None, "partial", "reconciliation_unknown")]:
            record = proof if count is None else dict(proof, publications=count)
            save(self.work / "recovery-drill.json", record)
            status = factory_control.observe(self.work, dict(provider="aws"))
            entry, = [check for check in status["checks"] if check["id"] == "restore"]
            self.assertEqual((entry["state"], entry["reason"], entry["last_test"]), (state, reason, observed))
            self.assertEqual(entry["reconciliation"]["publications"], count)

    def test_drill_history_bound_to_installation(self):
        self.assertIsNone(recovery.last_drill(self.work, self.cfg))
        proof = dict(controller=self.cfg["controller"], paused=True, approval="d"*64, observed=int(time.time()))
        save(self.work / "recovery-drill.json", proof)
        save(self.work / "recovery.json", dict(approval=proof["approval"]))
        self.assertEqual(recovery.last_drill(self.work, self.cfg), proof["observed"])
        self.assertIsNone(recovery.last_drill(self.work, dict(controller="c"*32)))
        save(self.work / "recovery.json", dict(approval="new"))
        self.assertIsNone(recovery.last_drill(self.work, self.cfg))


class RehearsalStorage(unittest.TestCase):
    """Existing approvals retain both host copies. A new handoff plan can release the trial earlier."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.home = root / "home"
        self.pool = root / "stage"
        self.dest = root / "exports"
        for path in (self.home, self.pool, self.dest, root / ".mw-fences"):
            path.mkdir(mode=0o700)
        self.marker = root / ".mw-fences" / ("c"*32)
        self.marker.write_text("e"*64)
        save(self.home / "writer.json", dict(path=str(self.marker)))
        (self.home / "state.db").write_bytes(b"db")
        self.path = root / "plan.json"
        self.spec = dict(request="rehearse-" + "a"*32, directory=str(self.pool), limit=10**7,
                         material=10**6, expanded=2*10**7, spare=10**8, data_spare=2*10**8)
        save(self.path, self.spec)
        self.output = self.dest / "backup.age"
        self.args = dict(controller="a"*32, image="sha256:" + "f"*64, recipient="age1abc",
                         output=self.output, disk=True, staging_plan=self.path)
        self.enterContext(patch.dict(os.environ, MW_HOME=str(self.home)))
        self.enterContext(patch.object(recovery_drill, "container", return_value=["--entrypoint=python3", "guest"]))
        self.runner = self.enterContext(patch.object(rehearse, "run", side_effect=self.respond))
        self.guest = self.enterContext(patch.object(recovery_drill, "rehearse", return_value={"paused": True}))
        self.after = self.before_free = self.data_free = 10**9
        self.submitted = []
        self.edit = lambda r: None
        self.device = 31
        self.probe_device = 31

    def volume(self, path):
        if path == self.home:
            return dict(device=30, filesystem=430, free=self.data_free)
        return dict(device=self.device, filesystem=431, free=self.after if self.submitted else self.before_free)

    def respond(self, cmd, error, **kw):
        version = "millwright " + rehearse.VERSION
        if cmd == ["millwright", "--version"]:
            return version.encode()
        if "--entrypoint=python3" in cmd:
            if cmd[-1] == "volume":
                return json.dumps(dict(version=version, device=self.probe_device, filesystem=431)).encode()
            return version.encode()
        if cmd[0] in ("age-keygen", "age"):
            return b"age1xyz"
        self.assertEqual(cmd, ["millwright", "rpc"])
        body = json.loads(kw["input"])
        self.submitted.append(body)
        a = body["args"]
        raw = b"cipher"
        Path(a["output"]).write_bytes(raw)
        Path(a["rehearsal"]["output"]).write_bytes(raw[::-1])
        trial = dict(sha256=hashlib.sha256(raw[::-1]).hexdigest(), bytes=len(raw))
        result = dict(output=a["output"], recipient=a["recipient"], sha256=hashlib.sha256(raw).hexdigest(),
                      bytes=len(raw), rehearsal=trial, snapshot_audit=dict(count=7, head="a"*64))
        if "scratch" in a:
            digest = hashlib.sha256(json.dumps(a["scratch"], sort_keys=True, separators=(",", ":")).encode())
            result["scratch"] = dict(plan=digest.hexdigest(), bytes=50000)
        if "material" in a:
            digest = hashlib.sha256(json.dumps(a["material"], sort_keys=True, separators=(",", ":")).encode())
            result["material"] = dict(plan=digest.hexdigest(), bytes=40000)
        if "expansion" in a:
            digest = hashlib.sha256(json.dumps(a["expansion"], sort_keys=True, separators=(",", ":")).encode())
            result["expansion"] = dict(plan=digest.hexdigest(), bytes=12*10**6)
        self.edit(result)
        return json.dumps(dict(ok=True, instance=body["target"], request=body["request"], result=result)).encode()

    def preview(self):
        self.enterContext(patch("rehearsal_storage.volume", side_effect=self.volume))
        return rehearse.exercise(**self.args)

    def handoff(self, staged=False):
        self.device = self.probe_device = self.dest.stat().st_dev
        self.args["handoff_plan"] = self.args.pop("staging_plan")
        if not staged:
            save(self.path, {k: v for k, v in self.spec.items() if k != "directory"})
        return self.preview()

    def transfer_trial(self, cmd, expected, identity, marker, trial, *, routine, handoff):
        self.assertEqual(routine["storage"]["incoming"], expected["bytes"])
        with trial.open("rb") as source:
            self.assertEqual(hashlib.file_digest(source, "sha256").hexdigest(), expected["sha256"])
            handoff(source)
            self.assertTrue(source.closed)
            self.assertFalse(trial.exists())
            self.assertEqual(self.output.read_bytes(), b"cipher")
        return dict(paused=True)

    def test_ordinary_disk_handoff_keeps_the_capture_and_earlier_copy(self):
        prior = self.dest / "earlier.age"
        prior.write_bytes(b"prior")
        r = self.handoff()
        p = r["plan"]
        self.assertFalse(self.runner.called)
        self.assertNotIn("scratch", p)
        self.assertEqual(p["data_required"], self.spec["material"] + self.spec["data_spare"] + self.spec["limit"])
        charge = p["handoff"]["per_stream"]
        self.assertGreaterEqual(charge, p["ciphertext_limit"])
        self.assertEqual(p["peak"], self.spec["spare"] + 3*charge + 2*self.spec["expanded"])
        self.guest.side_effect = self.transfer_trial
        self.data_free = p["data_required"]
        self.before_free = p["peak"]
        self.after = p["guest"]["required"]
        out = rehearse.exercise(**self.args, approve=r["approval"])
        self.assertEqual(out["storage"]["handoff"]["destination"], self.after)
        self.assertEqual(len(self.submitted), 1)
        self.assertEqual(self.submitted[0]["op"], "backup")
        self.assertEqual(set(self.submitted[0]["args"]), {"recipient", "output", "rehearsal"})
        self.assertEqual(prior.read_bytes(), b"prior")
        self.assertEqual(set(self.dest.iterdir()), {prior, self.output})

    def test_staged_handoff_needs_a_distinct_approval_and_keeps_the_capture_limits(self):
        self.device = self.probe_device = self.dest.stat().st_dev
        old = self.preview()
        r = self.handoff(staged=True)
        p = r["plan"]
        self.assertNotEqual(old["approval"], r["approval"])
        with self.assertRaisesRegex(Invalid, "approval_changed"):
            rehearse.exercise(**self.args, approve=old["approval"])
        with self.assertRaisesRegex(Invalid, "conflicting_storage"):
            rehearse.exercise(**self.args, staging_plan=self.path)
        self.assertFalse(self.submitted)
        self.assertEqual(p["op"], "backup.staged")
        self.assertEqual(p["data_required"], old["plan"]["data_required"])
        self.assertGreaterEqual(p["scratch"]["reserve"], old["plan"]["scratch"]["reserve"])
        self.assertGreaterEqual(p["peak"], p["scratch"]["limit"] + p["scratch"]["reserve"])
        self.guest.side_effect = self.transfer_trial
        result = rehearse.exercise(**self.args, approve=r["approval"])
        self.assertEqual(self.submitted[0]["op"], "backup.staged")
        self.assertEqual(self.submitted[0]["args"]["expansion"], p["expansion"])
        self.assertEqual(result["storage"]["plan"], p)

    def test_handoff_refuses_a_one_byte_shortfall_at_each_check(self):
        r = self.handoff()
        p = r["plan"]
        self.before_free = p["peak"] - 1
        with self.assertRaisesRegex(Invalid, "insufficient_capture"):
            rehearse.exercise(**self.args, approve=r["approval"])
        self.assertFalse(self.submitted)
        self.before_free += 1
        def lose_space(*args, **kw):
            self.after = p["guest"]["required"] - 1
            return self.transfer_trial(*args, **kw)
        self.guest.side_effect = lose_space
        with self.assertRaisesRegex(Invalid, "insufficient_handoff"):
            rehearse.exercise(**self.args, approve=r["approval"])
        self.assertEqual(len(self.submitted), 1)
        self.assertEqual(self.output.read_bytes(), b"cipher")

    def test_handoff_does_not_unlink_a_shared_trial(self):
        r = self.handoff()
        alias = self.dest / "link"
        def link(*args, **kw):
            os.link(args[4], alias)
            return self.transfer_trial(*args, **kw)
        self.guest.side_effect = link
        with self.assertRaisesRegex(Invalid, "trial_binding_changed"):
            rehearse.exercise(**self.args, approve=r["approval"])
        self.assertEqual(self.output.read_bytes(), b"cipher")
        self.assertEqual(alias.read_bytes(), b"rehpic")

    def test_same_size_replacement_before_the_handoff_blocks_release(self):
        r = self.handoff()

        def replace(*args, **kw):
            self.output.rename(self.dest / "retained")
            self.output.write_bytes(b"cipher")
            with args[4].open("rb") as source:
                try:
                    kw["handoff"](source)
                finally:
                    self.assertTrue(args[4].exists())

        self.guest.side_effect = replace
        with self.assertRaisesRegex(Invalid, "retained_archive_changed"):
            rehearse.exercise(**self.args, approve=r["approval"])
        self.assertEqual((self.dest / "retained").read_bytes(), b"cipher")

    def test_a_missing_retained_copy_after_handoff_cannot_pass(self):
        r = self.handoff()

        def move(*args, **kw):
            result = self.transfer_trial(*args, **kw)
            self.output.rename(self.dest / "retained")
            self.output.write_bytes(b"cipher")
            return result

        self.guest.side_effect = move
        with self.assertRaisesRegex(Invalid, "retained_archive_changed"):
            rehearse.exercise(**self.args, approve=r["approval"])
        self.assertEqual((self.dest / "retained").read_bytes(), b"cipher")
        self.assertEqual(len(self.submitted), 1)

    def test_success_without_a_handoff_cannot_pass(self):
        r = self.handoff()
        with self.assertRaisesRegex(Invalid, "incomplete_trial_handoff"):
            rehearse.exercise(**self.args, approve=r["approval"])
        self.assertTrue(self.output.exists())
        self.assertEqual(len(self.submitted), 1)

    def test_preview_binds_the_request_to_both_phases_without_an_rpc(self):
        r = self.preview()
        self.assertEqual(r["scope"], "preview")
        self.assertFalse(self.runner.called or self.guest.called or self.output.exists())
        plan = r["plan"]
        cipher = 10200000 + (16 << 20)
        self.assertEqual(plan["scratch"]["reserve"], 10**8 + 2*cipher)
        self.assertEqual(plan["guest"]["required"], 10**8 + 2*cipher + 4*10**7)
        self.assertEqual(plan["peak"], plan["guest"]["required"] + 2*cipher)
        self.assertEqual(plan["data_required"], 201000000)
        for field, value in (("image", "sha256:" + "1"*64), ("recipient", "age1foo"),
                             ("controller", "5"*32), ("output", self.dest / "other.age"), ("disk", False)):
            with self.subTest(field=field), self.assertRaises(Invalid):
                rehearse.exercise(**dict(self.args, **{field: value}), approve=r["approval"])
        save(self.path, dict(self.spec, limit=10**7 + 1))
        with self.assertRaises(Invalid):
            rehearse.exercise(**self.args, approve=r["approval"])
        self.assertFalse(self.runner.called or self.submitted)

    def test_a_new_guest_observation_is_required_after_close(self):
        p = self.preview()
        self.before_free = p["plan"]["peak"]
        self.after = p["plan"]["guest"]["required"] - 1
        with self.assertRaisesRegex(Invalid, "capacity"):
            rehearse.exercise(**self.args, approve=p["approval"])
        self.assertEqual(len(self.submitted), 1)
        self.assertEqual(self.submitted[0]["op"], "backup.staged")
        self.assertFalse(self.guest.called)
        self.assertEqual(self.output.read_bytes(), b"cipher")
        with self.assertRaises(Invalid):
            rehearse.exercise(**self.args, approve=p["approval"])
        self.assertEqual(len(self.submitted), 1)

    def test_rehearsal_without_staging_keeps_ordinary_backup(self):
        del self.args["staging_plan"]
        result = rehearse.exercise(**self.args)
        self.assertEqual(result["scope"], "same_snapshot_separate_identity")
        self.assertEqual(self.submitted[0]["op"], "backup")
        self.assertNotIn("storage", self.guest.call_args.kwargs["routine"])
        self.assertNotIn("scratch", self.submitted[0]["args"])
        self.assertNotIn("material", self.submitted[0]["args"])
        self.assertNotIn("expansion", self.submitted[0]["args"])

    def test_capture_and_guest_use_different_limits_and_one_approved_request(self):
        p = self.preview()
        plan = p["plan"]
        self.data_free = plan["data_required"]
        self.before_free = plan["peak"]
        self.after = plan["guest"]["required"]
        r = rehearse.exercise(**self.args, approve=p["approval"])
        self.assertEqual(r["storage"]["approval"], p["approval"])
        self.assertEqual(self.submitted[0]["args"]["scratch"], plan["scratch"])
        self.assertEqual(self.submitted[0]["args"]["material"], dict(limit=10**6, reserve=2*10**8))
        self.assertEqual(plan["material"], self.submitted[0]["args"]["material"])
        self.assertEqual(r["archive"]["material"]["bytes"], 40000)
        self.assertEqual(self.submitted[0]["args"]["expansion"], dict(limit=self.spec["expanded"]))
        self.assertEqual(r["archive"]["expansion"]["bytes"], 12*10**6)
        self.assertEqual(self.submitted[0]["request"], self.spec["request"])
        self.assertEqual(self.guest.call_args.kwargs["routine"]["storage"], plan["guest"])
        self.assertNotIn("snapshot_audit", self.guest.call_args.kwargs["routine"])
        self.assertEqual(self.guest.call_args.args[1]["snapshot_audit"], r["archive"]["snapshot_audit"])
        self.assertLess(self.after, self.before_free)
        self.assertEqual(r["storage"]["restore"]["scratch"], self.after)
        self.assertEqual(list(self.dest.iterdir()), [self.output])

    def test_volume_or_capacity_changed_before_capture(self):
        p = self.preview()
        for field, value in (("device", 30), ("device", 32), ("probe_device", 33),
                             ("data_free", p["plan"]["data_required"] - 1),
                             ("before_free", p["plan"]["peak"] - 1)):
            with self.subTest(field=field), patch.object(self, field, value), self.assertRaises(Invalid):
                rehearse.exercise(**self.args, approve=p["approval"])
        self.pool.rename(self.pool.with_suffix(".old"))
        self.pool.mkdir(mode=0o700)
        with self.assertRaisesRegex(Invalid, "approval"):
            rehearse.exercise(**self.args, approve=p["approval"])
        self.assertFalse(self.submitted or self.output.exists())

    def test_approval_cannot_fall_back_to_an_ordinary_export(self):
        p = self.preview()
        with self.assertRaises(Invalid):
            rehearse.exercise(**dict(self.args, staging_plan=None), approve=p["approval"])
        for item in (dict(spare=True), dict(material=0), dict(spare=-1), dict(limit=1.5),
                     dict(request="other"), dict(unknown=9), dict(directory=str(self.home))):
            save(self.path, dict(self.spec, **item))
            with self.subTest(fields=list(item)), self.assertRaises(Invalid):
                rehearse.exercise(**self.args)
        self.assertFalse(self.runner.called or self.output.exists())

    def test_validate_scratch_receipt_before_launching_the_restore(self):
        p = self.preview()
        for edit in (lambda v: v.pop("scratch"), lambda v: v["scratch"].update(plan="f"*64),
                     lambda v: v["scratch"].update(bytes=self.spec["limit"] + 1),
                     lambda v: v["scratch"].update(bytes=True)):
            self.edit = edit
            with self.assertRaisesRegex(Invalid, "staging_receipt"):
                rehearse.exercise(**self.args, approve=p["approval"])
            self.assertFalse(self.guest.called)
            self.assertEqual(self.output.read_bytes(), b"cipher")
            self.output.unlink()  # Remove the synthetic output between independent mock cases.

    def test_unaccounted_draft_copies_cannot_count_as_a_successful_rehearsal(self):
        p = self.preview()
        # An older controller could write both outputs without enforcing the requested bound.
        for edit in (lambda v: v.pop("material", None), lambda v: v.update(material=v["scratch"]),
                     lambda v: v.update(material=None), lambda v: v["material"].update(plan="b"*64),
                     lambda v: v["material"].update(bytes=self.spec["material"]+1),
                     lambda v: v["material"].update(bytes=0), lambda v: v["material"].update(bytes=True)):
            self.edit = edit
            with self.assertRaisesRegex(Invalid, "staging_receipt"):
                rehearse.exercise(**self.args, approve=p["approval"])
            self.assertFalse(self.guest.called)
            self.assertEqual(self.output.read_bytes(), b"cipher")
            self.output.unlink()

    def test_require_all_workspace_copies_before_restore(self):
        p = self.preview()
        for edit in (lambda v: v.pop("expansion", None), lambda v: v["expansion"].update(plan="f"*64),
                     lambda v: v["expansion"].update(bytes=self.spec["expanded"] + 1),
                     lambda v: v["expansion"].update(bytes=0), lambda v: v["expansion"].update(bytes=True)):
            self.edit = edit
            with self.assertRaisesRegex(Invalid, "staging_receipt"):
                rehearse.exercise(**self.args, approve=p["approval"])
            self.assertFalse(self.guest.called)
            self.output.unlink()

    def test_data_limit_and_spare_are_independently_pinned(self):
        p = self.preview()
        save(self.path, dict(self.spec, material=self.spec["material"]-1, data_spare=self.spec["data_spare"]+1))
        with self.assertRaisesRegex(Invalid, "staging_approval_changed"):
            rehearse.exercise(**self.args, approve=p["approval"])
        self.assertFalse(self.runner.called or self.submitted or self.output.exists())

    def test_disk_guest_checks_its_own_mount_before_consuming_data(self):
        plan = self.preview()["plan"]["guest"]
        self.enterContext(patch.object(recovery_guest.os, "stat")).return_value.st_dev = plan["device"]
        fs = self.enterContext(patch.object(recovery_guest.os, "statvfs")).return_value
        fs.f_fsid, fs.f_frsize, fs.f_bavail = plan["filesystem"], 1, plan["required"]
        self.assertEqual(recovery_guest.available(plan, "required"), plan["required"])
        fs.f_bavail -= 1
        with self.assertRaises(RuntimeError):
            recovery_guest.available(plan, "required")
        self.assertGreater(recovery_guest.available(plan, "reserve"), plan["reserve"])
        fs.f_fsid += 1
        with self.assertRaises(RuntimeError):
            recovery_guest.available(plan, "reserve")

    def test_guest_proof_must_correspond_to_the_same_volume_and_both_floors(self):
        plan = self.preview()["plan"]["guest"]
        routine = dict(disk=True, storage=plan)
        proof = dict(plan, start=plan["required"], finish=plan["reserve"])
        recovery_drill.validate_storage(routine, proof)
        for bad in (None, {}, dict(proof, start=proof["start"] - 1), dict(proof, finish=proof["finish"] - 1),
                    dict(proof, filesystem=433), dict(proof, device=31.0), dict(proof, finish=True)):
            with self.assertRaises(Invalid):
                recovery_drill.validate_storage(routine, bad)

    def test_space_loss_during_guest_keeps_the_archive_but_refuses_a_healthy_receipt(self):
        p = self.preview()
        self.guest.side_effect = lambda *a, **kw: setattr(self, "after", self.spec["spare"] - 1)
        with self.assertRaisesRegex(Invalid, "done_capacity"):
            rehearse.exercise(**self.args, approve=p["approval"])
        self.assertTrue(self.guest.called)
        self.assertEqual(self.output.read_bytes(), b"cipher")

    def test_guest_must_verify_the_original_audit_before_recovery_events(self):
        source = dict(count=7, head="a"*64)
        proof = dict(snapshot_audit=source, events=11)
        recovery_drill.validate_audit(source, proof)
        for bad in ({}, dict(proof, events=7), dict(proof, snapshot_audit=dict(source, count=7.0)),
                    dict(proof, snapshot_audit=dict(source, head="b"*64))):
            with self.assertRaises(Invalid):
                recovery_drill.validate_audit(source, bad)
        for bad in (None, {}, dict(source, head=""), dict(source, count=False)):
            with self.assertRaises(Invalid):
                recovery_drill.validate_audit(bad, dict(proof, snapshot_audit=bad))


class RehearsalTransport(unittest.TestCase):
    def test_last_block_waits_for_the_trial_to_close(self):
        import io
        # The child sees EOF only after the parent closes its copy. Forcing a
        # refusal checks that the last block was never even written to the pipe.
        program = ("import sys; s=sys.stdin.buffer; s.readline(); "
                   "print(len(s.read()),flush=True)")
        for size in (1, 1 << 20, (2 << 20) + 3):
            for refuse in (True, False):
                source = io.BytesIO(b"x"*size)
                request = dict(routine=dict(storage=dict(incoming=size)))
                def close_trial(f):
                    self.assertEqual(f.tell(), size)
                    f.close()
                    if refuse:
                        raise Invalid("insufficient_handoff_capacity")
                cmd = [sys.executable, "-IB", "-c", program]
                with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
                    if refuse:
                        with self.assertRaisesRegex(Invalid, "insufficient_handoff"):
                            recovery_drill.transfer(child, source, request, 10, handoff=close_trial)
                        self.assertEqual(int(child.communicate(timeout=10)[0]), ((size-1) >> 20) << 20)
                    else:
                        result = recovery_drill.transfer(child, source, request, 10, handoff=close_trial)
                        self.assertEqual(int(result), size)
                self.assertTrue(source.closed)

    def test_length_change_or_open_descriptor_blocks_completion(self):
        import io
        program = "import sys; s=sys.stdin.buffer; s.readline(); print(len(s.read()),flush=True)"
        for length, error in ((2, "length_changed"), (3, "still_open"), (4, "length_changed")):
            with subprocess.Popen([sys.executable, "-IB", "-c", program],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
                request = dict(routine=dict(storage=dict(incoming=length)))
                with self.assertRaisesRegex(Invalid, error):
                    recovery_drill.transfer(child, io.BytesIO(b"abc"), request, 10, handoff=lambda source: None)
                self.assertEqual(int(child.communicate(timeout=10)[0]), 0)

    def test_guest_rechecks_after_the_last_write_and_host_requires_the_proof(self):
        import io
        storage = dict(device=1, filesystem=2, required=200, reserve=50, incoming=3)
        routine = dict(storage=storage, disk=True)
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp)/"trial"
            for data in (b"ab", b"abcd"):
                with self.assertRaises(RuntimeError), patch.object(recovery_guest, "available") as meter:
                    recovery_guest.receive(io.BytesIO(data), archive, storage)
                meter.assert_not_called()
                archive.unlink()
            with patch.object(recovery_guest, "available", side_effect=RuntimeError) as meter:
                with self.assertRaises(RuntimeError):
                    recovery_guest.receive(io.BytesIO(b"abc"), archive, storage)
                meter.assert_called_once_with(storage, "required")
                self.assertEqual(archive.read_bytes(), b"abc")
        proof = dict(storage, start=200, finish=50)
        for bad in (proof, dict(proof, ready=199), dict(proof, ready=True), dict(proof, ready=200, incoming=2)):
            with self.assertRaisesRegex(Invalid, "invalid_guest_storage_proof"):
                recovery_drill.validate_storage(routine, bad)
        recovery_drill.validate_storage(routine, dict(proof, ready=200))

    def stream(self, program, timeout):
        import io
        archive = io.BytesIO(b"x" * (3 << 20))
        cmd = [sys.executable, "-IB", "-c", program]
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as guest:
            try:
                return recovery_drill.transfer(guest, archive, dict(controller="test"), timeout)
            finally:
                if guest.poll() is None:
                    guest.kill()

    def test_stalled_reader_cannot_hold_the_input_pipe_indefinitely(self):
        with self.assertRaisesRegex(Invalid, "restore_timeout"):
            self.stream("import time; time.sleep(15)", 0.2)

    def test_a_guest_stopping_before_archive_read_is_a_failed_restore(self):
        with self.assertRaisesRegex(Invalid, "restore_failed"):
            self.stream("import sys; sys.exit(2)", 5)

    def test_partial_writes_include_the_exact_header_and_archive(self):
        reply = self.stream("import sys,hashlib; print(hashlib.file_digest(sys.stdin.buffer,'sha256').hexdigest())", 5)
        self.assertEqual(reply.strip(), hashlib.sha256(b'{"controller":"test"}\n' + b"x"*(3 << 20)).hexdigest().encode())
