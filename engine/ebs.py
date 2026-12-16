"""Nitro EBS first-use and per-boot attestation. Preflight uses only local, read-only evidence."""

import argparse
import datetime
import http.client
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
import uuid

ROOT = Path("/srv/millwright")
PROOF = Path("/run/millwright-ebs.json")
IDENTITY = Path("/var/lib/millwright-ebs.json")
BOOT = Path("/proc/sys/kernel/random/boot_id")
VOLUME = r"vol-[a-f0-9]{17}"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def command(*args, timeout=30, **options):
    return subprocess.check_output(args, text=True, timeout=timeout, **options).strip()


def identity():
    # A fixed address, no proxy or redirects, and no token in arguments or logs.
    def fetch(method, path, headers):
        con = http.client.HTTPConnection("169.254.169.254", timeout=4)
        try:
            con.request(method, "/latest/" + path, headers=headers)
            response = con.getresponse()
            require(response.status == 200, "IMDS request failed")
            return response.read(8192).decode()
        finally:
            con.close()

    token = fetch("PUT", "api/token", {"X-aws-ec2-metadata-token-ttl-seconds": "60"})
    return json.loads(fetch("GET", "dynamic/instance-identity/document", {"X-aws-ec2-metadata-token": token}))


def attachment(host, region, volume, response):
    require(host["region"] == region and re.fullmatch(r"i-[a-f0-9]{17}", host["instanceId"]), "wrong instance")
    disk, = response["Volumes"]
    require(disk["VolumeId"] == volume and disk["Encrypted"] is True and disk["State"] == "in-use"
            and disk["AvailabilityZone"] == host["availabilityZone"] and disk["VolumeType"] == "gp3",
            "unexpected or unencrypted volume")
    link, = disk["Attachments"]
    require(link["InstanceId"] == host["instanceId"] and link["VolumeId"] == volume
            and link["Device"] == "/dev/sdf" and link["State"] == "attached"
            and link["DeleteOnTermination"] is False, "wrong or non-retained attachment")
    return disk


def select_device(disk, devices):
    serial = disk["VolumeId"].replace("-", "")
    row, = [item for item in devices if item["serial"] == serial]
    require((row["model"] or "").strip() == "Amazon Elastic Block Store" and row["type"] == "disk" and row["ro"] is False
            and re.fullmatch(r"nvme[0-9]+n1", row["name"]) and row["size"] == disk["Size"] * 2**30
            and not row.get("children"), "unexpected NVMe device or partition")
    return row


def discover(region, volume):
    host = identity()
    info = json.loads(command("aws", "ec2", "describe-volumes", "--region", region, "--volume-ids", volume,
                              "--output", "json", "--no-cli-pager", "--cli-connect-timeout", "5",
                              "--cli-read-timeout", "8"))
    disk = attachment(host, region, volume, info)
    devices = json.loads(command("lsblk", "-Jb", "-o", "NAME,TYPE,MODEL,SERIAL,RO,SIZE,MAJ:MIN,MOUNTPOINTS"))
    row = select_device(disk, devices["blockdevices"])
    return disk, row


def mount_info(path):
    fields = command("findmnt", "-n", "-o", "TARGET,SOURCE,FSROOT,ID,MAJ:MIN,FSTYPE", "-T", str(path)).split()
    target, source, root, mount_id, number, fs = fields
    require(target == str(ROOT) and root == "/" and fs == "ext4", "unexpected mount")
    return dict(device=source, mount_id=mount_id, number=number)


def check_serial(device, volume):
    match = re.fullmatch(r"/dev/(nvme[0-9]+)n1", device)
    require(match and re.fullmatch(VOLUME, volume), "invalid device")
    serial = (Path("/sys/class/nvme") / match[1] / "serial").read_text().strip()
    require(serial == volume.replace("-", ""), "NVMe identity mismatch")


def mounted(path, volume):
    info = mount_info(path)
    check_serial(info["device"], volume)
    device = path.stat().st_dev
    require(info["number"] == f"{os.major(device)}:{os.minor(device)}", "unexpected filesystem")
    return dict(info, boot=BOOT.read_text().strip(), volume=volume, encrypted=True)


def protected(meta):
    return (stat.S_ISREG(meta.st_mode) and meta.st_uid == 0 and not meta.st_mode & 0o022
            and meta.st_nlink == 1 and meta.st_size <= 2048)


def attested(proof, current):
    return proof.get("encrypted") is True and proof == current


def encrypted(home):
    """Require a root attestation for this exact mount in this kernel boot."""
    try:
        if not home.resolve().is_relative_to(ROOT) or not protected(PROOF.lstat()):
            return False
        proof = json.loads(PROOF.read_text())
        return attested(proof, mounted(home, proof["volume"]))
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError):
        return False


def initialize_allowed(disk, signatures, probe, stack, known):
    # New encrypted blocks can contain pseudorandom bytes. Require AWS-owned creation tags.
    tags = {t["Key"]: t["Value"] for t in disk.get("Tags", [])}
    return (bool(stack) and tags.get("aws:cloudformation:stack-id") == stack
            and tags.get("aws:cloudformation:logical-id") == "DataVolume"
            and known is None and not disk.get("SnapshotId") and signatures == [] and probe == 2
            and 0 <= time.time() - datetime.datetime.fromisoformat(disk["CreateTime"]).timestamp() <= 3600)


def existing(previous, volume, signatures, probe):
    attrs = dict(x.split("=", 1) for x in probe.stdout.splitlines() if "=" in x)
    return (previous and previous["volume"] == volume and probe.returncode == 0
            and signatures == [{"type": "ext4"}] and attrs.get("TYPE") == "ext4"
            and attrs.get("LABEL") == "millwright" and attrs.get("UUID") == previous["uuid"])


def prepare(disk, row, stack):
    device = "/dev/" + row["name"]
    volume = disk["VolumeId"]
    previous = json.loads(IDENTITY.read_text()) if IDENTITY.exists() else None
    signatures = json.loads(command("wipefs", "-nJ", "--output", "TYPE", device))["signatures"]
    probe = subprocess.run(["blkid", "-p", "-o", "export", device], capture_output=True, text=True, timeout=30)
    mounted_on = [path for path in row["mountpoints"] if path]
    if initialize_allowed(disk, signatures, probe.returncode, stack, previous):
        require(not mounted_on and not probe.stdout and not probe.stderr, "busy or indeterminate device")
        with open(device, "rb", buffering=0) as raw:
            meta = os.fstat(raw.fileno())
            require(stat.S_ISBLK(meta.st_mode) and row["maj:min"] ==
                    f"{os.major(meta.st_rdev)}:{os.minor(meta.st_rdev)}", "device changed")
            check_serial(device, volume)
            # Durable, exclusive format intent. A crash cannot turn a retry into a second format.
            fsid = str(uuid.uuid4())
            with IDENTITY.open("x") as out:
                json.dump(dict(volume=volume, uuid=fsid), out)
                out.flush()
                os.fsync(out.fileno())
            command("mkfs.ext4", "-q", "-U", fsid, "-L", "millwright", "/proc/self/fd/" + str(raw.fileno()),
                    pass_fds=(raw.fileno(),), timeout=900, stdin=subprocess.DEVNULL)
    else:
        require(existing(previous, volume, signatures, probe),
                "existing or unrecognized data, manual recovery required")
    if not mounted_on:
        check_serial(device, volume)
        ROOT.mkdir(mode=0o755, exist_ok=True)
        require(ROOT.resolve() == ROOT and not ROOT.is_mount() and not any(ROOT.iterdir()), "mountpoint occupied")
        command("mount", "-t", "ext4", "-o", "nodev,nosuid", device, str(ROOT))
    else:
        require(mounted_on == [str(ROOT)], "volume mounted elsewhere")
    proof = mounted(ROOT, volume)
    require(proof["device"] == device and proof["number"] == row["maj:min"], "device changed during mount")
    with tempfile.NamedTemporaryFile(dir=PROOF.parent, mode="w", delete=False) as out:
        json.dump(proof, out)
        os.fchmod(out.fileno(), 0o644)
    os.replace(out.name, PROOF)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("region")
    parser.add_argument("volume")
    parser.add_argument("--initialize", action="store_true")
    args = parser.parse_args()
    require(os.getuid() == 0 and re.fullmatch(VOLUME, args.volume)
            and re.fullmatch("[a-z0-9-]+", args.region), "invalid boot parameters")
    PROOF.unlink(missing_ok=True)
    # CloudFormation may still be attaching the volume as cloud-init starts.
    deadline = time.monotonic() + 300
    while True:
        try:
            disk, row = discover(args.region, args.volume)
            break
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(5)
    prepare(disk, row, os.environ.get("MW_STACK_ID") if args.initialize else None)
