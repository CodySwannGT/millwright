"""Local policy checks and real disposable backup and Linux filesystem exercises."""

import datetime
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest

from helper import BIN, ROOT, Factory

sys.path.insert(0, str(ROOT / "engine"))
import ebs


SCRIPT = ROOT / "scripts/aws_bootstrap.sh"
HOST = dict(instanceId="i-0123456789abcdef0", region="us-east-1", availabilityZone="us-east-1d")
VOL = "vol-abcde01234567890a"
LINK = dict(VolumeId=VOL, InstanceId=HOST["instanceId"], State="attached", Device="/dev/sdf",
            DeleteOnTermination=False)
DISK = dict(Attachments=[LINK], Size=40, VolumeId=VOL, Encrypted=True, State="in-use",
            AvailabilityZone=HOST["availabilityZone"], VolumeType="gp3", SnapshotId="")
ROW = dict(serial=VOL.replace("-", ""), type="disk", ro=False, name="nvme2n1",
           model="Amazon Elastic Block Store", size=40 * 2**30)


class EBS(unittest.TestCase):
    def test_identity_and_retention(self):
        def check(disk):
            return ebs.attachment(HOST, HOST["region"], VOL, dict(Volumes=[disk]))

        self.assertEqual(check(DISK), DISK)
        for change in [dict(Device="/dev/sda1"), dict(InstanceId="another"), dict(State="detaching"),
                       dict(DeleteOnTermination=True), dict(VolumeId="wrong")]:
            with self.assertRaises(RuntimeError):
                check(dict(DISK, Attachments=[dict(LINK, **change)]))
        for change in [dict(Encrypted=False), dict(VolumeId="wrong"), dict(AvailabilityZone="elsewhere"),
                       dict(Attachments=[]), dict(Attachments=[LINK, LINK])]:
            with self.assertRaises((RuntimeError, ValueError)):
                check(dict(DISK, **change))
        other = dict(ROW, serial="other")
        self.assertEqual(ebs.select_device(DISK, [other, ROW]), ROW)
        for rows in [[other], [ROW, ROW], [dict(ROW, children=[other])], [dict(ROW, name="nvme0n1p1")],
                     [dict(ROW, model="instance store")], [dict(ROW, size=0)], [dict(ROW, ro=True)]]:
            with self.assertRaises((RuntimeError, ValueError)):
                ebs.select_device(DISK, rows)

    def test_first_use_and_reboot(self):
        tags = [dict(Key="aws:cloudformation:stack-id", Value="stack"),
                dict(Key="aws:cloudformation:logical-id", Value="DataVolume")]
        disk = dict(DISK, CreateTime=datetime.datetime.now(datetime.timezone.utc).isoformat(), Tags=tags)
        self.assertTrue(ebs.initialize_allowed(disk, [], 2, "stack", None))
        for args in [(disk, ["gpt"], 2, "stack", None), (disk, [], 2, None, None), (disk, [], 0, "stack", None),
                     (disk, [], 2, "other", None), (dict(disk, Tags=tags[:1]), [], 2, "stack", None),
                     (dict(disk, Tags=[]), [], 2, "stack", None), (disk, [], 2, "stack", {}),
                     (disk, [], 2, "stack", {"uuid": "prior"}), (dict(disk, SnapshotId="source"), [], 2, "stack", None),
                     (dict(disk, CreateTime="2020-01-01T00:00:00Z"), [], 2, "stack", None)]:
            self.assertFalse(ebs.initialize_allowed(*args))
        proof = dict(device="/dev/nvme2n1", number="259:2", boot="current", volume=VOL,
                     mount_id="27", encrypted=True)
        self.assertTrue(ebs.attested(proof, proof))
        for key in proof:
            self.assertFalse(ebs.attested(dict(proof, **{key: "other"}), proof))
        def metadata(mode, uid=0):
            return os.stat_result((mode, 1, 1, 1, uid, 0, 10, 0, 0, 0))
        self.assertTrue(ebs.protected(metadata(stat.S_IFREG | 0o644)))
        self.assertFalse(ebs.protected(metadata(stat.S_IFREG | 0o664)))
        self.assertFalse(ebs.protected(metadata(stat.S_IFREG | 0o644, 501)))
        self.assertFalse(ebs.protected(metadata(stat.S_IFLNK | 0o644)))
        self.assertFalse(ebs.encrypted(Path.home()))

    def test_ubuntu_filesystem_probes(self):
        if not shutil.which("docker") or subprocess.call(["docker", "image", "inspect", "ubuntu:24.04"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL):
            self.skipTest("optional offline Ubuntu 24.04 image unavailable")
        # Regular tmpfs file only. No devices, capabilities, host mounts or network.
        cmds = """
set -eu
f=$(mktemp)
truncate -s 32M "$f"
wipefs -nJ --output TYPE "$f"
blkid -p -o export "$f" || test $? = 2
exec 3<"$f"
mkfs.ext4 -q -U 7b08ff5b-3edf-44b2-b705-d9d774026fba -L millwright /proc/self/fd/3 </dev/null
wipefs -nJ --output TYPE "$f"
blkid -p -o export "$f"
"""
        result = subprocess.check_output(["docker", "run", "--rm", "--pull=never", "--network=none",
            "--cap-drop=ALL", "--read-only", "--tmpfs=/tmp", "--user=1001:1001",
            "ubuntu:24.04", "sh", "-c", cmds], text=True)
        decoder = json.JSONDecoder()
        blank, end = decoder.raw_decode(result)
        self.assertFalse(blank["signatures"])
        tail = result[end:].strip()
        table, end = decoder.raw_decode(tail)
        probe = subprocess.CompletedProcess(["blkid"], 0, tail[end:])
        previous = dict(volume=VOL, uuid="7b08ff5b-3edf-44b2-b705-d9d774026fba")
        self.assertTrue(ebs.existing(previous, VOL, table["signatures"], probe))
        self.assertFalse(ebs.existing(dict(previous, uuid="other"), VOL, table["signatures"], probe))
        self.assertFalse(ebs.existing(previous, "other", table["signatures"], probe))

    def test_private_archive_mount(self):
        import delivery_checks as checks
        from core import uid
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "proof"
            path.write_bytes(checks.tar({"ok": (0o644, b"visible")}))
            path.chmod(0o600)
            name = "mw-" + uid()
            try:
                code, output = checks.launch(path, {}, ["sh", "-ec",
                    "test $(id -u) = 65534 && test ! -w /input.tar && cat ok"], ".", name=name)
                self.assertEqual((code, output), (0, "visible"))
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            finally:
                checks.remove(name)
            self.assertFalse(checks.input_directory(name).exists())

    def test_backup_timer_program(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            account = root / "account"
            account.mkdir()
            backups = root / "backups"
            backups.mkdir(mode=0o700)
            f = Factory(root / "home")
            (f.home / "keys" / "release.pem").write_text("private-marker")
            identity = root / "age.private"
            subprocess.run(["age-keygen", "-o", identity], check=True, capture_output=True)
            recipient = subprocess.check_output(["age-keygen", "-y", identity], text=True).strip()
            job = SCRIPT.read_text().split("<<'BACKUP'\n")[1].split("\nBACKUP\n")[0]
            env = dict(os.environ, MW_HOME=str(f.home), HOME=str(account),
                       PATH=str(Path(BIN).resolve().parent) + os.pathsep + os.environ["PATH"])
            for _ in range(5):
                subprocess.run([sys.executable, "-IB", "-", recipient], input=job, env=env, check=True, text=True)
            self.assertEqual(len(list(backups.glob("*.age"))), 4)
            latest = f("list", kind="backup")[-1]
            plain = subprocess.check_output(["age", "-d", "-i", identity, latest["output"]])
            with tarfile.open(fileobj=io.BytesIO(plain)) as archive:
                self.assertIn("state.db", archive.getnames())
                for item in archive:
                    self.assertFalse(item.name.startswith(("keys/", "backups/")))
                    self.assertNotIn(b"private-marker", archive.extractfile(item).read())
