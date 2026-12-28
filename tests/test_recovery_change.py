"""Exercise recovery proposals and staged commands without a host, role or cloud."""
import base64
from datetime import datetime, timezone
import io
import json
from contextlib import redirect_stdout
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import types
import unittest
from uuid import uuid4
from unittest.mock import patch

from helper import ROOT, unpack

sys.path.insert(0, str(ROOT / "scripts"))
import aws_producer as host
import factory_recovery as recovery
from factory_common import Invalid, read, save, sha


class Change(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.install = self.path / "installed"
        self.install.mkdir(mode=0o755)
        self.target = self.install / "produce.py"
        self.old = b'raise AssertionError("never execute the installed producer")'
        self.target.write_bytes(self.old)
        self.target.chmod(0o644)
        self.file = self.path / "recovery.json"
        self.recipient = "age1" + "a" * 58
        self.cfg = dict(backupRecipient="", region="region", account="123456789012")
        self.receipt = dict(controller="a" * 32, instance="instance")
        self.entry = dict(id="stack", bucket="private", ready_after=0, multipart=True)
        self.commands = []
        self.fault = None
        self.results = {}
        self.version = "one"
        self.enterContext(patch.object(recovery.cloud, "confirm"))
        self.lookup = self.enterContext(patch.object(recovery.cloud, "remote_invocation",
            side_effect=lambda c, r, request: dict(Status="Success", StandardOutputContent=json.dumps(self.results[request]))))
        self.enterContext(patch.object(host, "BASE", self.install))
        self.enterContext(patch.object(host, "OWNER", os.geteuid()))
        self.idle = self.enterContext(patch.object(host, "idle", return_value=True))
        self.local_probe = host.usable
        self.probe = self.enterContext(patch.object(host, "usable", return_value=True))
        self.enterContext(patch.object(recovery, "ORIGINAL", sha(self.old)))
        self.enterContext(patch.object(recovery, "run"))
        self.enterContext(patch.object(recovery, "storage_check", return_value=self.entry))
        self.enterContext(patch.object(recovery.cloud, "remote", self.remote))
        self.enterContext(patch.object(recovery.cloud, "aws", self.object))
        self.upload = dict(version="one", size=17, sha256="c"*64, updated=int(time.time()))
        self.producer = recovery.scripts()["produce.py"]
        self.uploader = self.current = recovery.scripts()["upload.py"]
        self.installed = self.install / "upload.py"
        self.installed.write_bytes(self.uploader)
        self.installed.chmod(0o644)
        self.replacing_fails = False
        self.helpers = []
        # The helper runs whatever uploader it staged. Substitute only its systemd and AWS dependent status.
        self.enterContext(patch.object(host, "uploader", self.status_program))
        # Recreate the schedule receipt shape from before upgrades existed.
        with patch.object(recovery, "scripts", return_value={**recovery.scripts(), "produce.py": self.old}):
            digest = self.schedule()["plan_sha256"]
        self.initial = dict(state="ready", approval=digest, recipient=self.recipient)
        save(self.file, self.initial)

    def schedule(self, approval=None):
        return recovery.schedule(self.path, self.cfg, self.receipt, self.recipient, approval)

    def object(self, c, service, action, *args):
        self.assertEqual((service, action), ("s3api", "head-object"))
        return dict(VersionId=self.version, ContentLength=17, ServerSideEncryption="AES256",
                    Metadata=dict(controller=self.receipt["controller"], recipient=self.recipient),
                    ChecksumSHA256=base64.b64encode(bytes.fromhex("c"*64)).decode(),
                    LastModified=datetime.now(timezone.utc).isoformat())

    def status_program(self, path, *args):
        """The installed status compares every file. This one compares the two programs and the result."""
        program = self.path / "status.py"
        program.write_text(
            "from pathlib import Path\nimport hashlib, sys\n"
            "stage, args = Path(sys.argv[1]), sys.argv[2:]\n"
            f"installed = Path({str(self.installed)!r}).read_bytes()\n"
            f"assert stage.with_name('produce.py').read_bytes() == Path({str(self.target)!r}).read_bytes()\n"
            "if args == ['status']:\n    assert stage.read_bytes() == installed\n"
            "else:\n    assert args[:2] == ['status', '--replacing']\n"
            "    assert hashlib.sha256(installed).hexdigest() == args[2]\n"
            f"assert not ({self.replacing_fails!r} and '--replacing' in args)\n"
            f"print({json.dumps(self.upload)!r})")
        return [sys.executable, "-IB", str(program), str(path), *args]

    def remote(self, c, receipt, script, *, dispatched=None):
        self.assertLess(len(script), recovery.COMMAND)
        subprocess.run(["sh", "-n"], check=True, input=script.encode())
        with tempfile.TemporaryDirectory(dir=self.path) as tmp:
            stage = Path(tmp)
            unpack(script, stage)
            self.assertEqual(read(stage / "config.json")["recipient"], self.recipient)
            _, _, tool, mode, *args = script.splitlines()[-1].split()
            self.commands.append(mode)
            if tool == '"$d/change.py"' and (stage / "change.py").read_bytes() != recovery.SCRIPTS.joinpath(
                    "aws_producer.py").read_bytes():
                return self.earlier_helper(stage, mode, args)
            if tool == '"$d/change.py"':
                self.assertEqual((stage / "change.py").read_bytes(), (ROOT / "scripts/aws_producer.py").read_bytes())
                if mode == "uploader":
                    self.assertEqual((stage / "upload.py").read_bytes(), self.current)
                else:
                    # The helper stages the installed uploader by its approved digest.
                    self.assertFalse((stage / "upload.py").exists())
                    # A confirm may name an uploader that is not installed. The helper refuses it.
                    self.assertIn(args[1], (sha(self.uploader), sha(self.current)))
                if mode in ("upgrade", "uploader"):
                    self.assertEqual(read(self.file)["pending_change"]["approval"], self.schedule()["plan_sha256"])
                    if mode == "upgrade":
                        self.assertEqual((stage / "next.py").read_bytes(), self.producer)
                    if self.fault == "before":
                        raise Invalid("unknown")
                    request = str(uuid4())
                    dispatched(request)
                    if self.fault == "stopped":
                        raise Invalid("ssm_operation_failed")
                with redirect_stdout(io.StringIO()) as output:
                    try:
                        host.run(stage, mode, *args)
                    except (RuntimeError, OSError, subprocess.CalledProcessError):
                        # A failed program is a failed command.
                        raise Invalid("ssm_operation_failed") from None
                if mode in ("upgrade", "uploader", "confirm"):
                    result = json.loads(output.getvalue())
                    if mode == "uploader" and result["state"] == "replaced":
                        self.uploader = self.current
                    if mode != "confirm":
                        self.results[request] = result
                        if self.fault == "after":
                            raise Invalid("unknown")
                    return result
            else:
                self.assertEqual((tool, mode), ('"$d/upload.py"', "apply"))
                self.assertEqual((stage / "upload.py").read_bytes(), self.uploader)
                self.assertFalse(self.target.exists())
                for name, target in (("produce.py", self.target), ("upload.py", self.installed)):
                    target.write_bytes((stage / name).read_bytes())
                    target.chmod(0o644)
            return self.upload

    def earlier_helper(self, stage, mode, args):
        """Run a pinned earlier helper as the host would. It may only check or confirm."""
        helper = (stage / "change.py").read_bytes()
        self.assertIn(sha(helper), {p.stem for p in recovery.HELPERS.glob("*.py")})
        self.assertIn(mode, ("status", "confirm"))
        self.assertEqual((stage / "upload.py").read_bytes(), self.uploader)
        self.helpers.append(sha(helper))
        module = types.ModuleType("earlier_helper")
        exec(compile(helper, "earlier_helper", "exec"), module.__dict__)
        module.BASE, module.OWNER, module.idle = self.install, os.geteuid(), self.idle
        # Earlier helpers run the staged uploader directly. Substitute only its systemd and AWS dependent status.
        (stage / "upload.py").write_text(
            "from pathlib import Path\nimport sys\nassert sys.argv[1:] == ['status']\n"
            f"assert Path(__file__).with_name('produce.py').read_bytes() == Path({str(self.target)!r}).read_bytes()\n"
            f"assert Path({str(self.installed)!r}).read_bytes() == {self.uploader!r}\n"
            f"print({json.dumps(self.upload)!r})")
        with redirect_stdout(io.StringIO()) as output:
            try:
                module.run(stage, mode, *args)
            except (RuntimeError, OSError, subprocess.CalledProcessError):
                raise Invalid("ssm_operation_failed") from None
        return json.loads(output.getvalue()) if mode == "confirm" else self.upload

    def original_installation(self, producer=None):
        """A schedule approved before multipart, with the original uploader installed."""
        self.uploader = (recovery.UPLOADERS / (recovery.ORIGINAL_UPLOADER + ".py")).read_bytes()
        self.assertEqual(sha(self.uploader), "9e74b7898e213fcaddf8e8887edb4ffdeaf7aebb57e0e69049b47ed6765d82d4")
        self.installed.write_bytes(self.uploader)
        pins = {"produce.py": sha(producer or self.old), "upload.py": sha(self.uploader)}
        plan = recovery.schedule_plan(self.cfg, self.receipt, self.entry, self.recipient, pins)
        self.initial["approval"] = sha(recovery.encode(plan))
        if producer:
            self.target.write_bytes(producer)
            self.initial["producer"] = sha(producer)
        save(self.file, self.initial)

    def test_approved_legacy_installation_and_upgrade(self):
        self.original_installation()
        self.assertTrue(recovery.readiness(self.path, self.cfg, self.receipt))
        self.assertEqual(read(self.file), self.initial)
        request = self.schedule()
        self.assertEqual(request["proposal"]["change"]["producer"], sha(self.old))
        self.assertNotIn("put_attempts_per_export", request["proposal"])
        self.assertEqual(self.commands, ["status"])
        with self.assertRaises(Invalid):
            self.schedule(self.initial["approval"])
        self.assertEqual(self.schedule(request["plan_sha256"])["state"], "installed")
        self.assertEqual(self.commands, ["status", "status", "upgrade", "confirm"])
        self.assertEqual(self.target.read_bytes(), self.producer)
        self.assertEqual(self.target.stat().st_mode & 0o7777, 0o644)
        self.assertEqual(self.schedule(), request)
        self.assertFalse(recovery.readiness(self.path, self.cfg, self.receipt))
        self.version = self.upload["version"] = "two"
        self.upload["updated"] = read(self.file)["cutover"] + 1
        self.schedule(request["plan_sha256"])
        self.assertTrue(recovery.readiness(self.path, self.cfg, self.receipt))
        self.assertEqual(self.commands[4:], ["status", "status", "status"])

    def test_old_uploader_requires_identical_bytes_and_approval(self):
        self.original_installation()
        # The current uploader can change freely. The pinned copy cannot.
        files = recovery.scripts()
        files["upload.py"] += b" "
        with patch.object(recovery, "scripts", return_value=files):
            self.assertEqual(self.schedule()["proposal"]["files"]["upload.py"], recovery.ORIGINAL_UPLOADER)
        pinned = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (pinned / (recovery.ORIGINAL_UPLOADER + ".py")).write_bytes(self.uploader + b" ")
        with patch.object(recovery, "UPLOADERS", pinned), self.assertRaisesRegex(Invalid, "uploader_template_changed"):
            self.schedule()
        save(self.file, dict(self.initial, approval="0"*64))
        with self.assertRaisesRegex(Invalid, "recovery_schedule_changed"):
            self.schedule()
        self.assertEqual(self.commands, [])

    def test_lost_response_only_reconciles(self):
        self.original_installation()
        digest = self.schedule()["plan_sha256"]
        self.fault = "after"
        with self.assertRaisesRegex(Invalid, "unknown"):
            self.schedule(digest)
        self.assertTrue(self.schedule()["pending_readback"])
        self.assertFalse(recovery.readiness(self.path, self.cfg, self.receipt))
        self.assertEqual(self.schedule(digest)["state"], "installed")
        self.assertEqual(self.commands, ["status", "upgrade", "confirm"])

    def test_interruption_before_replace_never_replays(self):
        digest = self.schedule()["plan_sha256"]
        self.fault = "before"
        with self.assertRaisesRegex(Invalid, "unknown"):
            self.schedule(digest)
        self.fault = None
        with self.assertRaises(Invalid):
            self.schedule(digest)
        self.assertEqual(self.commands, ["status", "upgrade", "confirm"])
        self.assertEqual(self.target.read_bytes(), self.old)

    def test_existing_target_drift_refuses_before_intent(self):
        digest = self.schedule()["plan_sha256"]
        self.target.write_bytes(self.old + b" ")
        with self.assertRaises(Invalid):
            self.schedule(digest)
        self.assertEqual(read(self.file), self.initial)
        self.assertEqual(self.commands, ["status"])

    def test_changing_instance_or_uploader_refuses_before_contact(self):
        with patch.dict(self.receipt, instance="other"):
            self.assertFalse(recovery.readiness(self.path, self.cfg, self.receipt))
        with patch.object(recovery, "scripts", return_value={**recovery.scripts(), "upload.py": b"wrong"}):
            with self.assertRaises(Invalid):
                self.schedule()
        self.assertEqual(self.commands, [])

    def test_ordinary_probe_refusal_survives_lost_reply_and_requires_new_review(self):
        request = self.schedule()
        digest = request["plan_sha256"]
        self.probe.return_value = False
        self.fault = "after"
        with self.assertRaisesRegex(Invalid, "unknown"):
            self.schedule(digest)
        self.assertEqual(self.target.read_bytes(), self.old)
        self.assertTrue(self.schedule()["pending_readback"])
        result = self.schedule(digest)
        self.assertEqual(result["state"], "unchanged")
        self.assertEqual(result["reason"], "producer_unavailable")
        self.assertEqual(self.commands.count("upgrade"), 1)
        self.probe.assert_called_once()
        self.assertEqual(self.probe.call_args.args[0], self.producer)
        self.assertIsNone(self.probe.call_args.kwargs["return_plan"])
        self.assertEqual(request["proposal"]["change"]["max_existing_exports"], 4)
        self.assertEqual(read(self.file)["refusal"]["result"]["state"], "unavailable")
        self.assertTrue(recovery.readiness(self.path, self.cfg, self.receipt))
        self.assertNotEqual(self.schedule()["plan_sha256"], digest)
        with self.assertRaisesRegex(Invalid, "approval_mismatch"):
            self.schedule(digest)

    def test_service_busy_preserves_target(self):
        self.idle.return_value = False
        digest = self.schedule()["plan_sha256"]
        self.assertEqual(self.schedule(digest)["state"], "unchanged")
        self.assertEqual(read(self.file)["refusal"]["result"]["state"], "busy")
        self.assertEqual(sorted(self.install.iterdir()), [self.target, self.installed])
        self.assertEqual(self.target.read_bytes(), self.old)

        self.idle.return_value = True
        self.assertTrue(recovery.readiness(self.path, self.cfg, self.receipt))
        with self.assertRaisesRegex(Invalid, "approval_mismatch"):
            self.schedule(digest)
        new = self.schedule()["plan_sha256"]
        self.assertNotEqual(digest, new)
        self.assertEqual(self.schedule(new)["state"], "installed")

    def test_other_link_or_public_write_denied(self):
        digest = self.schedule()["plan_sha256"]
        self.target.chmod(0o666)
        with self.assertRaises(Invalid):
            self.schedule(digest)
        self.target.chmod(0o644)
        other = self.path / "other"
        os.link(self.target, other)
        with self.assertRaises(Invalid):
            self.schedule(digest)
        self.target.unlink()
        self.target.symlink_to(other)
        with self.assertRaises(Invalid):
            self.schedule(digest)
        self.assertEqual(other.read_bytes(), self.old)
        self.assertEqual(self.commands, ["status"] * 3)

    def test_first_use_has_no_replacement(self):
        self.file.unlink()
        self.target.unlink()
        request = self.schedule()
        self.assertNotIn("change", request["proposal"])
        self.assertEqual(request["proposal"]["put_attempts_per_export"], 1)
        self.assertNotEqual(sha(self.uploader), recovery.ORIGINAL_UPLOADER)
        self.assertEqual(request["proposal"]["files"]["upload.py"], sha(self.uploader))
        self.schedule(request["plan_sha256"])
        self.assertEqual(self.target.read_bytes(), self.producer)
        self.assertTrue(recovery.readiness(self.path, self.cfg, self.receipt))
        self.assertEqual(self.commands, ["apply", "status"])

    def test_newest_object_must_match_before_replacement(self):
        self.upload["version"] = "later"
        with self.assertRaisesRegex(Invalid, "archive_readback_mismatch"):
            self.schedule(self.schedule()["plan_sha256"])
        self.assertEqual(self.commands, ["status"])
        self.assertEqual(read(self.file), self.initial)

    def test_changed_prior_at_last_idle_check_stops_replacement(self):
        def alter():
            self.target.write_bytes(b"intervening")
            return True
        self.idle.side_effect = alter
        with self.assertRaises(Invalid):
            self.schedule(self.schedule()["plan_sha256"])
        self.assertEqual(self.target.read_bytes(), b"intervening")
        self.assertIn("pending_change", read(self.file))

    def test_changed_producer_after_proposal_needs_its_own_approval(self):
        digest = self.schedule()["plan_sha256"]
        with patch.object(recovery, "scripts", return_value={**recovery.scripts(), "produce.py": b"new"}):
            with self.assertRaisesRegex(Invalid, "approval_mismatch"):
                self.schedule(digest)
        self.assertEqual(self.commands, [])

    def test_busy_lost_reply_retrieves_original_command(self):
        digest = self.schedule()["plan_sha256"]
        self.idle.return_value = False
        self.fault = "after"
        with self.assertRaises(Invalid):
            self.schedule(digest)
        self.idle.return_value = True
        command_id = read(self.file)["pending_change"]["command"]
        self.assertEqual(self.schedule(digest)["reason"], "archive_busy")
        self.lookup.assert_called_once_with(self.cfg, self.receipt, command_id)
        self.assertEqual(self.commands, ["status", "upgrade", "status"])
        self.assertEqual(self.target.read_bytes(), self.old)

    def test_overlapping_old_producer_requires_later_export(self):
        digest = self.schedule()["plan_sha256"]
        self.idle.side_effect = [True, False, True, True]
        with self.assertRaises(Invalid):
            self.schedule(digest)
        self.assertEqual(self.target.read_bytes(), self.producer)
        self.upload["version"] = self.version = "overlap"
        self.assertEqual(self.schedule(digest)["state"], "installed")
        self.assertEqual(self.commands.count("upgrade"), 1)
        settings = read(self.file)
        self.assertEqual(settings["prior_versions"], ["one", "overlap"])
        self.assertFalse(recovery.readiness(self.path, self.cfg, self.receipt))
        self.upload["version"] = self.version = "other"
        self.upload["updated"] = settings["cutover"]
        self.assertFalse(recovery.readiness(self.path, self.cfg, self.receipt))
        self.upload["updated"] += 1
        self.assertTrue(recovery.readiness(self.path, self.cfg, self.receipt))
        observed = settings["cutover"] + 5
        with patch.object(recovery.time, "time", return_value=observed + 1):
            for v in ("one", "overlap", "other"):
                save(self.path / "recovery-drill.json", dict(controller=self.receipt["controller"], paused=True,
                     approval=digest, observed=observed, version=v))
                self.assertEqual(recovery.last_drill(self.path, self.receipt), observed if v == "other" else None)


    def test_known_command_failure_after_swap_recovered_from_exact_install(self):
        self.fault = "after"
        digest = self.schedule()["plan_sha256"]
        with self.assertRaises(Invalid):
            self.schedule(digest)
        self.lookup.side_effect = None
        self.lookup.return_value = dict(Status="Failed")
        self.assertEqual(self.schedule(digest)["state"], "installed")
        evidence = read(self.file)["transition"]
        self.assertEqual(evidence["terminal"], "Failed")
        self.assertNotIn("result", evidence)
        self.assertFalse(recovery.readiness(self.path, self.cfg, self.receipt))
        self.assertEqual(self.commands.count("upgrade"), 1)

    def test_known_timeout_before_swap_keeps_prior_and_does_not_resubmit(self):
        self.fault = "stopped"
        digest = self.schedule()["plan_sha256"]
        with self.assertRaises(Invalid):
            self.schedule(digest)
        self.lookup.side_effect = None
        self.lookup.return_value = dict(Status="TimedOut")
        for _ in range(2):
            with self.assertRaises(Invalid):
                self.schedule(digest)
        self.assertEqual(read(self.file)["pending_change"]["terminal"], "TimedOut")
        self.assertEqual(self.target.read_bytes(), self.old)
        self.assertEqual(self.commands.count("upgrade"), 1)
        self.assertEqual(self.lookup.call_count, 1)

    def test_terminal_truncation_still_requires_independent_confirmation(self):
        self.fault = "after"
        digest = self.schedule()["plan_sha256"]
        with self.assertRaises(Invalid):
            self.schedule(digest)
        self.lookup.side_effect = None
        self.lookup.return_value = dict(Status="Success", StandardOutputContent='{"')
        self.idle.return_value = False
        with self.assertRaises(Invalid):
            self.schedule(digest)
        self.idle.return_value = True
        self.assertEqual(self.schedule(digest)["state"], "installed")
        self.assertEqual(read(self.file)["transition"]["terminal"], "invalid_output")
        self.assertEqual(self.commands.count("upgrade"), 1)


    def uploader_change(self):
        """An approved original uploader with the current producer, after the stack update."""
        self.original_installation(self.producer)
        self.assertTrue(recovery.readiness(self.path, self.cfg, self.receipt))
        self.commands.clear()
        request = self.schedule()
        change = request["proposal"]["change"]
        self.assertEqual(change, dict(previous=self.initial["approval"], producer=sha(self.producer),
                                      helper=sha((ROOT / "scripts/aws_producer.py").read_bytes()),
                                      uploader=recovery.ORIGINAL_UPLOADER))
        self.assertEqual(request["proposal"]["files"],
                         {"produce.py": sha(self.producer), "upload.py": sha(self.current)})
        self.assertEqual(request["proposal"]["multipart"]["part_bytes"], 256 * 1024**2)
        return request["plan_sha256"]

    def test_uploader_change_replaces_only_the_uploader_and_confirms_it(self):
        digest = self.uploader_change()
        self.assertEqual(self.schedule(digest)["state"], "installed")
        self.assertEqual(self.commands, ["status", "uploader", "confirm"])
        self.assertEqual(self.installed.read_bytes(), self.current)
        self.assertEqual(self.installed.stat().st_mode & 0o7777, 0o644)
        self.assertEqual(self.target.read_bytes(), self.producer)
        self.assertEqual(sorted(self.install.iterdir()), [self.target, self.installed])
        settings = read(self.file)
        self.assertEqual((settings["state"], settings["approval"]), ("installed", digest))
        # Only a later export made by the new uploader earns readiness.
        self.assertFalse(recovery.readiness(self.path, self.cfg, self.receipt))
        self.version = self.upload["version"] = "two"
        self.upload["updated"] = settings["cutover"] + 1
        self.assertTrue(recovery.readiness(self.path, self.cfg, self.receipt))
        self.assertEqual(read(self.file)["state"], "ready")
        # Nothing further to replace.
        self.assertEqual(self.schedule()["plan_sha256"], digest)
        self.assertEqual(self.commands.count("uploader"), 1)

    def test_uploader_change_refuses_a_different_installed_uploader(self):
        digest = self.uploader_change()
        self.installed.write_bytes(self.uploader + b"\n")
        with self.assertRaisesRegex(Invalid, "ssm_operation_failed"):
            self.schedule(digest)
        self.assertEqual(self.commands, ["status"])
        self.assertEqual(read(self.file), self.initial)
        # The helper itself refuses before running anything.
        stage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (stage / "upload.py").write_bytes(self.current)
        with self.assertRaises(RuntimeError):
            host.run(stage, "uploader", sha(self.producer), recovery.ORIGINAL_UPLOADER)
        self.assertEqual(self.installed.read_bytes(), self.uploader + b"\n")

    def test_uploader_change_waits_for_an_idle_service(self):
        digest = self.uploader_change()
        self.idle.return_value = False
        result = self.schedule(digest)
        self.assertEqual((result["state"], result["reason"]), ("unchanged", "archive_busy"))
        self.assertEqual(self.installed.read_bytes(), self.uploader)
        self.assertEqual(read(self.file)["refusal"]["result"]["state"], "busy")
        self.assertEqual(read(self.file)["approval"], self.initial["approval"])

    def test_a_failing_new_status_leaves_the_old_uploader(self):
        digest = self.uploader_change()
        # The new uploader rejects the installation. The old one's status still passes.
        self.replacing_fails = True
        result = self.schedule(digest)
        self.assertEqual((result["state"], result["reason"]), ("unchanged", "uploader_status_failed"))
        self.assertEqual(self.installed.read_bytes(), self.uploader)
        self.assertEqual(self.commands, ["status", "uploader", "status"])
        self.assertEqual(list(self.install.glob("tmp*")), [])

    def test_a_lost_reply_after_rename_is_settled_by_readback(self):
        digest = self.uploader_change()
        self.fault = "after"
        with self.assertRaisesRegex(Invalid, "unknown"):
            self.schedule(digest)
        self.assertEqual(self.installed.read_bytes(), self.current)
        self.assertTrue(self.schedule()["pending_readback"])
        self.lookup.side_effect = None
        self.lookup.return_value = dict(Status="Failed")
        self.assertEqual(self.schedule(digest)["state"], "installed")
        self.assertEqual(self.commands.count("uploader"), 1)
        self.assertEqual(read(self.file)["transition"]["terminal"], "Failed")

    def test_a_command_that_ended_before_rename_is_settled_by_the_old_installation(self):
        digest = self.uploader_change()
        self.fault = "stopped"
        with self.assertRaisesRegex(Invalid, "ssm_operation_failed"):
            self.schedule(digest)
        self.lookup.side_effect = None
        self.lookup.return_value = dict(Status="TimedOut")
        result = self.schedule(digest)
        self.assertEqual((result["state"], result["reason"]), ("unchanged", "replacement_not_applied"))
        self.assertEqual(self.installed.read_bytes(), self.uploader)
        self.assertEqual(self.commands.count("uploader"), 1)
        settings = read(self.file)
        self.assertNotIn("pending_change", settings)
        self.assertEqual(settings["refusal"]["terminal"], "TimedOut")
        # A fresh review names the refusal. The old approval never resends.
        with self.assertRaisesRegex(Invalid, "approval_mismatch"):
            self.schedule(digest)
        self.assertIn("after_refusal", self.schedule()["proposal"]["change"])

    def test_an_unknown_dispatch_is_never_settled_as_unchanged(self):
        digest = self.uploader_change()
        self.fault = "before"
        with self.assertRaisesRegex(Invalid, "unknown"):
            self.schedule(digest)
        self.fault = None
        # Without a command ID the old file proves nothing. Only the new uploader can settle it.
        with self.assertRaises(Invalid):
            self.schedule(digest)
        self.assertIn("pending_change", read(self.file))
        self.assertEqual(self.commands.count("uploader"), 1)

    def test_a_producer_change_goes_first_and_keeps_the_approved_uploader(self):
        self.original_installation()
        request = self.schedule()
        self.assertNotIn("uploader", request["proposal"]["change"])
        self.assertNotIn("multipart", request["proposal"])
        self.assertEqual(request["proposal"]["files"]["upload.py"], recovery.ORIGINAL_UPLOADER)
        # Earlier producer-only approvals keep their exact wording, so their digests still verify.
        self.assertEqual(request["proposal"]["effect"],
                         "Replace only the approved producer. No timer, upload or custody change.")
        self.assertEqual(self.schedule(request["plan_sha256"])["state"], "installed")
        self.assertEqual(self.installed.read_bytes(), self.uploader)
        self.assertEqual(self.commands, ["status", "upgrade", "confirm"])
        # An installed change finishes before the next. Then the uploader follows.
        self.assertEqual(self.schedule(), request)
        self.version = self.upload["version"] = "two"
        self.upload["updated"] = read(self.file)["cutover"] + 1
        self.assertTrue(recovery.readiness(self.path, self.cfg, self.receipt))
        following = self.schedule()["proposal"]
        self.assertEqual(following["change"]["uploader"], recovery.ORIGINAL_UPLOADER)
        # The person approving an uploader change is told what it replaces and what stays.
        self.assertIn("approved uploader", following["effect"])
        self.assertIn("producer, timer and custody stay", following["effect"])
        self.assertIn("no upload starts now", following["effect"])
        self.assertNotIn("producer.", following["effect"].split(".")[0])

    def test_without_the_reviewed_stack_nothing_proposes_the_new_uploader(self):
        self.original_installation(self.producer)
        del self.entry["multipart"]
        request = self.schedule()
        self.assertNotIn("change", request["proposal"])
        self.assertEqual(request["plan_sha256"], self.initial["approval"])

    def test_a_change_pending_from_1_40_27_confirms_with_its_own_helper(self):
        helper = recovery.HELPERS / "b92c79074e7a58636ccaa83263e176e3306f897746c39624c766a563ae0e4e16.py"
        self.assertEqual(sha(helper.read_bytes()), helper.stem)
        # A 1.40.27 schedule: the original producer and the #169 uploader, single PUT.
        legacy = recovery.UPLOADERS / "823a98a587d2dc709e7d0cef6684a25b7c46b9878c3a498f37553a166a46cd04.py"
        legacy = legacy.read_bytes()
        self.uploader = legacy
        self.installed.write_bytes(legacy)
        pins = {"produce.py": sha(self.old), "upload.py": sha(legacy)}
        self.initial["approval"] = sha(recovery.encode(recovery.schedule_plan(
            self.cfg, self.receipt, self.entry, self.recipient, pins)))
        # The producer change 1.40.27 approved, with its helper and retention bound.
        change = dict(previous=self.initial["approval"], producer=sha(self.old), helper=helper.stem,
                      max_existing_exports=4)
        approval = sha(recovery.encode(recovery.schedule_plan(
            self.cfg, self.receipt, self.entry, self.recipient, dict(pins, **{"produce.py": sha(self.producer)}),
            change)))
        # 1.40.27 replaced the producer, then its reply was lost.
        self.target.write_bytes(self.producer)
        self.results["request-27"] = dict(state="replaced", prior=sha(self.old), target=sha(self.producer))
        save(self.file, dict(self.initial, pending_change=dict(approval=approval, before="one", script="0" * 64,
                                                               command="request-27")))
        preview = self.schedule()
        self.assertEqual((preview["plan_sha256"], preview["pending_readback"]), (approval, True))
        self.assertEqual(preview["proposal"]["change"], change)
        self.version = self.upload["version"] = "two"
        self.assertEqual(self.schedule(approval)["state"], "installed")
        self.assertEqual((self.commands, self.helpers), (["confirm"], [helper.stem]))
        settings = read(self.file)
        self.assertEqual((settings["approval"], settings["state"]), (approval, "installed"))
        self.assertEqual(self.installed.read_bytes(), legacy)
        # Only then does a preview offer the current helper and, separately, the uploader change.
        self.assertEqual(self.schedule()["plan_sha256"], approval)

    def test_a_pending_change_keeps_the_helper_it_was_approved_with(self):
        earlier = recovery.HELPERS / "5447a512c0701f824ca7bac7c130d3182a7900b4371cd0ffdd0c18d85167825a.py"
        digest = self.schedule()["plan_sha256"]
        with patch.object(recovery, "SCRIPTS", self.path / "scripts"):
            (self.path / "scripts").mkdir()
            for name in ("aws_backup.py", "aws_archive.py"):
                (self.path / "scripts" / name).write_bytes((ROOT / "scripts" / name).read_bytes())
            (self.path / "scripts" / "aws_producer.py").write_bytes(earlier.read_bytes())
            old = self.schedule()
        self.assertEqual(old["proposal"]["change"]["helper"], earlier.stem)
        self.assertNotEqual(old["plan_sha256"], digest)
        save(self.file, dict(self.initial, pending_change=dict(approval=old["plan_sha256"], before="one", script="x")))
        again = self.schedule()
        self.assertEqual((again["plan_sha256"], again["pending_readback"]), (old["plan_sha256"], True))
        # An earlier helper may only check or confirm, with the uploader sent alongside.
        cfg = recovery.configuration(self.cfg, self.receipt, self.entry, self.recipient)
        files = recovery.scripts()
        script = recovery.command(files, cfg, "confirm", sha(self.old), earlier.read_bytes())
        self.assertIn(f"\n{sha(files['upload.py'])}  $d/upload.py\n", script)
        self.assertTrue(script.endswith(f'change.py" confirm {sha(self.old)}'))
        for mode in ("upgrade", "uploader"):
            with self.assertRaisesRegex(Invalid, "invalid_recovery_command"):
                recovery.command(files, cfg, mode, sha(self.old), earlier.read_bytes(),
                                 "e" * 64 if mode == "uploader" else None)

    def staging(self):
        return dict(scratch=dict(directory="/mnt/spare/frozen", device=901, inode=78, limit=1 << 26, reserve=1 << 29),
                    data_device=902, output_inode=87, material=1 << 25, data_reserve=1 << 30,
                    data_filesystem=1001, scratch_filesystem=1002)

    def staged(self, spec, digest=None, *, reset=False):
        return recovery.schedule(self.path, self.cfg, self.receipt, self.recipient, digest,
                                 staging=spec, reset_staging=reset)

    def test_storage_proposal_binds_bounds_and_requires_a_working_schedule(self):
        spec = self.staging()
        req = self.staged(spec)
        self.assertEqual(req["proposal"]["change"]["staging"], spec)
        self.assertNotEqual(self.schedule()["plan_sha256"], req["plan_sha256"])
        with self.assertRaisesRegex(Invalid, "approval_mismatch"):
            self.staged(dict(spec, material=spec["material"] + 1), req["plan_sha256"])
        with self.assertRaises(Invalid):
            self.staged(spec, reset=True)
        for bad in (dict(data_device=True), dict(unknown=1), dict(output_inode=-1), dict(material=0),
                    dict(data_device=901), dict(scratch_filesystem=1001), dict(data_filesystem=False),
                    dict(scratch_filesystem=2**64), dict(data_reserve=2**63-1), dict(scratch=dict(spec["scratch"], directory="/mnt/../home")),
                    dict(scratch=dict(spec["scratch"], limit=50*1024**3))):
            with self.subTest(bad=bad), self.assertRaises(Invalid):
                self.staged({**spec, **bad})
        self.file.unlink()
        with self.assertRaises(Invalid):
            self.staged(spec)
        self.assertEqual(self.commands, [])

    def test_check_storage_before_replacement_and_retain_the_original_on_refusal(self):
        spec = self.staging()
        req = self.staged(spec)
        self.producer = recovery.scripts(spec)["produce.py"]
        with patch.object(host, "usable", return_value=False) as probe:
            result = self.staged(spec, req["plan_sha256"])
        self.assertEqual(result, dict(state="unchanged", reason="staging_unavailable",
                                      next="Check the storage configuration and preview a new change."))
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(self.target.read_bytes(), self.old)
        self.assertNotIn("pending_change", read(self.file))
        self.assertNotEqual(req["plan_sha256"], self.staged(spec)["plan_sha256"])

    def test_staging_lost_reply_reconciles_without_removing_the_policy(self):
        spec = self.staging()
        req = self.staged(spec)
        self.producer = recovery.scripts(spec)["produce.py"]
        self.fault = "after"
        with patch.object(host, "usable", return_value=True) as probe:
            with self.assertRaisesRegex(Invalid, "unknown"):
                self.staged(spec, req["plan_sha256"])
            self.assertTrue(self.schedule()["pending_readback"])
            with self.assertRaises(Invalid):
                self.staged(None, reset=True)
            self.assertEqual(self.schedule(req["plan_sha256"])["state"], "installed")
            self.assertEqual(probe.call_count, 1)
        self.assertEqual(req, self.schedule())
        self.assertEqual(self.commands.count("upgrade"), 1)
        self.assertEqual(self.target.read_bytes(), self.producer)
        self.assertFalse(recovery.readiness(self.path, self.cfg, self.receipt))
        self.version = self.upload["version"] = "two"
        self.upload["updated"] = read(self.file)["cutover"] + 1
        self.assertTrue(recovery.readiness(self.path, self.cfg, self.receipt))
        self.assertEqual(self.schedule(), req)
        revert = self.staged(None, reset=True)
        self.assertNotEqual(req["plan_sha256"], revert["plan_sha256"])
        self.fault = None
        self.producer = recovery.scripts()["produce.py"]
        with patch.object(host, "usable", return_value=True):
            result = self.staged(None, revert["plan_sha256"], reset=True)
        self.assertEqual(result["state"], "installed")
        self.assertEqual(self.target.read_bytes(), self.producer)
        self.assertFalse(recovery.readiness(self.path, self.cfg, self.receipt))

    def test_reverse_a_pending_activation_before_a_fresh_export_without_reporting_readiness(self):
        spec = self.staging()
        req = self.staged(spec)
        self.producer = recovery.scripts(spec)["produce.py"]
        with patch.object(host, "usable", return_value=True):
            self.staged(spec, req["plan_sha256"])
            self.assertFalse(recovery.readiness(self.path, self.cfg, self.receipt))
            with self.assertRaises(Invalid):
                self.staged(dict(spec, output_inode=9))
            self.producer = recovery.scripts()["produce.py"]
            revert = self.staged(None, reset=True)
            self.assertTrue(revert["proposal"]["change"]["withdraw_staging"])
            with self.assertRaisesRegex(Invalid, "approval_mismatch"):
                self.staged(None, req["plan_sha256"], reset=True)
            result = self.staged(None, revert["plan_sha256"], reset=True)
        self.assertEqual(result["state"], "installed")
        self.assertEqual(self.target.read_bytes(), self.producer)
        self.assertFalse(recovery.readiness(self.path, self.cfg, self.receipt))
        self.assertIsNone(recovery.last_drill(self.path, self.receipt))
        self.version = self.upload["version"] = "different"
        self.upload["updated"] = read(self.file)["cutover"] + 1
        self.assertTrue(recovery.readiness(self.path, self.cfg, self.receipt))

    def test_refuse_an_unsafe_return_and_reconcile_a_lost_rollback_reply_once(self):
        spec = self.staging()
        first = self.staged(spec)
        self.producer = recovery.scripts(spec)["produce.py"]
        with patch.object(host, "usable", return_value=True):
            self.staged(spec, first["plan_sha256"])
        installed = self.target.read_bytes()
        self.producer = recovery.scripts()["produce.py"]
        revert = self.staged(None, reset=True)
        with patch.object(host, "usable", return_value=False) as probe:
            refusal = self.staged(None, revert["plan_sha256"], reset=True)
        self.assertEqual(refusal["state"], "unchanged")
        self.assertEqual(probe.call_args.kwargs["return_plan"], spec)
        self.assertEqual(installed, self.target.read_bytes())
        self.assertFalse(recovery.readiness(self.path, self.cfg, self.receipt))
        again = self.staged(None, reset=True)
        self.assertNotEqual(revert["plan_sha256"], again["plan_sha256"])
        self.fault = "after"
        with patch.object(host, "usable", return_value=True) as probe:
            with self.assertRaises(Invalid):
                self.staged(None, again["plan_sha256"], reset=True)
            self.assertTrue(self.schedule()["pending_readback"])
            with self.assertRaises(Invalid):
                self.staged(spec)
            result = self.schedule(again["plan_sha256"])
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(result["state"], "installed")
        self.assertEqual(self.commands.count("upgrade"), 3)
        self.assertEqual(self.target.read_bytes(), self.producer)
        self.assertFalse(recovery.readiness(self.path, self.cfg, self.receipt))
        self.upload["updated"] = read(self.file)["cutover"] + 1
        self.assertFalse(recovery.readiness(self.path, self.cfg, self.receipt))
        self.upload["version"] = self.version = "restored"
        self.assertTrue(recovery.readiness(self.path, self.cfg, self.receipt))

    def test_only_the_proposed_producer_runs_as_the_controller_account_for_the_probe(self):
        spec = self.staging()
        policy = dict(spec, scratch=dict(spec["scratch"], directory="/mnt/spare/quoted ' and spaces"))
        files = recovery.scripts(policy)
        content = files["produce.py"]
        compile(content, "producer", "exec")
        self.assertNotIn(policy["scratch"]["directory"].encode(), content)
        self.assertEqual(files["upload.py"], recovery.scripts()["upload.py"])
        cfg = dict(recipient=self.recipient, controller=self.receipt["controller"])
        for code, message, ok in ((0, b"ready\n", True), (1, b"ready\n", False), (0, b"", False)):
            with patch.object(host.subprocess, "run", return_value=subprocess.CompletedProcess([], code, message)) as probe:
                self.assertEqual(self.local_probe(content, cfg), ok)
            command, = probe.call_args.args
            self.assertEqual(command[:4], ["runuser", "-u", "millwright", "--"])
            self.assertEqual(command[-3:], [self.recipient, self.receipt["controller"], "--probe"])
            self.assertEqual(probe.call_args.kwargs["input"], content)
            self.assertNotIn(self.old, content)


class Invocation(unittest.TestCase):
    def test_dispatched_id_can_only_poll_the_original_request(self):
        events = []
        def api(c, service, action, *args, **kw):
            events.append(action)
            if action == "send-command":
                return dict(Command=dict(CommandId="original"))
            self.assertEqual(action, "get-command-invocation")
            self.assertEqual(args[:4], ("--command-id", "original", "--instance-id", "host"))
            return dict(Status="Success", StandardOutputContent='{"state":"busy"}')
        cloud = recovery.cloud
        with patch.object(cloud, "confirm"), patch.object(cloud, "aws", api):
            receipt = dict(instance="host")
            result = cloud.remote({}, receipt, "placeholder", dispatched=events.append)
            self.assertEqual(cloud.remote_result({}, receipt, events[1]), result)
        self.assertEqual(events, ["send-command", "original", "get-command-invocation", "get-command-invocation"])
