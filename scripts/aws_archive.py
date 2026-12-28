"""SSM installs this root-owned uploader. Only the controller account produces encrypted backups."""

import base64
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys
import tempfile

BASE = Path("/opt/millwright-recovery")
LOCAL = Path("/srv/millwright/backups")
UNIT = "millwright-archive"
LAST = BASE / "last.json"
# Names the cause of the latest failed run for status. Removed when each run starts.
FAILURE = BASE / "failure.json"
# Larger exports go in parts. Only a stack with the abort grant and cleanup rule can approve this program.
SINGLE = 4 * 1024**3
PART = 256 * 1024**2
# Every part digest must fit in one status reply.
PARTS = 200
# Bounded reads. Memory does not grow with the part size.
CHUNK = 1024**2
# Longest upload ID or version ID kept. Every part digest and both IDs fit one SSM status reply.
ID = 1024
# The producer's last line for a stop status can name. No backup content is read.
STOPS = {b"inspect backup retention before retry": "retention_blocked"}
SERVICE = """[Unit]
Requires=millwright-storage.service millwright-guard.service
After=millwright-storage.service millwright-guard.service network-online.target user@{uid}.service
Wants=network-online.target user@{uid}.service
[Service]
Type=oneshot
UMask=0077
Environment=AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null AWS_IGNORE_CONFIGURED_ENDPOINT_URLS=true
ExecStart=/usr/bin/python3 -IB /opt/millwright-recovery/upload.py upload
TimeoutStartSec=1h
"""
TIMER = """[Timer]
OnCalendar=*-*-* 00,12:00:00 UTC
Persistent=true
[Install]
WantedBy=timers.target
"""


def check(ok):
    if not ok:
        raise RuntimeError("archive validation failed")


class Slice:
    """A seekable view of one part of an open file. Reads never leave the part."""

    def __init__(self, fd, offset, length):
        self.fd, self.offset, self.length, self.position = fd, offset, length, 0

    def read(self, size=-1):
        size = self.length - self.position if size is None or size < 0 else size
        data = os.pread(self.fd, max(0, min(size, self.length - self.position)), self.offset + self.position)
        self.position += len(data)
        return data

    def seek(self, position, whence=os.SEEK_SET):
        position += (0, self.position, self.length)[whence]
        check(0 <= position)
        self.position = min(position, self.length)
        return self.position

    def tell(self):
        return self.position


class Stop(RuntimeError):
    def __init__(self, reason, message, pending=None):
        super().__init__(message)
        self.reason, self.pending = reason, pending


def owner(*args):
    return json.loads(subprocess.check_output(["runuser", "-u", "millwright", "--", "env", "PATH=/usr/local/bin:/usr/bin:/bin", *args]))


def unit(*args):
    return subprocess.check_output(["systemctl", *args], text=True).strip()


def send(client, config, export, directory, uid):
    """Never follow a worker-supplied link or read a file under a different owner."""
    path = Path(export["output"])
    check(path.parent == directory and re.fullmatch(r"mw-[0-9a-f]{32}\.age", path.name))
    check(export["recipient"] == config["recipient"] and type(export["bytes"]) is int and 0 < export["bytes"])
    if export["bytes"] > PART * PARTS:
        raise Stop("archive_exceeds_upload_limit", "export exceeds the multipart upload limit")
    checksum = base64.b64encode(bytes.fromhex(export["sha256"])).decode()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        meta = os.fstat(stream.fileno())
        check(stat.S_ISREG(meta.st_mode) and meta.st_uid == uid and not meta.st_mode & 0o077
              and meta.st_nlink == 1 and meta.st_size == export["bytes"])
        check(stream.read(22) == b"age-encryption.org/v1\n")
        stream.seek(0)
        check(hashlib.file_digest(stream, "sha256").hexdigest() == export["sha256"])
        stream.seek(0)
        if export["bytes"] > SINGLE:
            return parts(client, config, export, stream)
        result = client.put_object(Bucket=config["bucket"], Key=config["key"], ExpectedBucketOwner=config["account"],
                                   Body=stream, ChecksumSHA256=checksum, ServerSideEncryption="AES256",
                                   Metadata={"controller": config["controller"], "recipient": config["recipient"]})
    version = result.get("VersionId")
    check(version and version != "null" and result.get("ChecksumSHA256") == checksum)
    return dict(version=version, sha256=export["sha256"], size=export["bytes"], updated=export["updated"],
                mode="single")


def composite(digests):
    joined = b"".join(bytes.fromhex(d) for d in digests)
    return base64.b64encode(hashlib.sha256(joined).digest()).decode() + "-" + str(len(digests))


def parts(client, config, export, stream):
    """Parts stay invisible until one completion. Never resend it after an unknown reply."""
    size = export["bytes"]
    target = dict(Bucket=config["bucket"], Key=config["key"], ExpectedBucketOwner=config["account"])
    upload = client.create_multipart_upload(**target, ChecksumAlgorithm="SHA256", ServerSideEncryption="AES256",
                                            Metadata={"controller": config["controller"],
                                                      "recipient": config["recipient"]})["UploadId"]
    fd, whole, digests, listed = stream.fileno(), hashlib.sha256(), [], []
    try:
        check(isinstance(upload, str) and 0 < len(upload) <= ID)
        for number, offset in enumerate(range(0, size, PART), 1):
            length = min(PART, size - offset)
            part = hashlib.sha256()
            for start in range(offset, offset + length, CHUNK):
                data = os.pread(fd, min(CHUNK, offset + length - start), start)
                check(len(data) == min(CHUNK, offset + length - start))
                part.update(data)
                whole.update(data)
            encoded = base64.b64encode(part.digest()).decode()
            body = Slice(fd, offset, length)
            for attempt in range(3):
                body.seek(0)
                try:
                    # S3 rejects a part whose bytes no longer match this checksum.
                    reply = client.upload_part(**target, UploadId=upload, PartNumber=number, Body=body,
                                               ChecksumSHA256=encoded)
                    break
                except Exception:
                    if attempt == 2:
                        raise
            check(reply.get("ChecksumSHA256") == encoded and reply.get("ETag"))
            digests.append(part.hexdigest())
            listed.append(dict(PartNumber=number, ETag=reply["ETag"], ChecksumSHA256=encoded))
        # The parts must still form the verified export.
        check(os.fstat(fd).st_size == size and whole.hexdigest() == export["sha256"])
    except BaseException:
        try:
            client.abort_multipart_upload(**target, UploadId=upload)
        except Exception:
            print("abort failed, the lifecycle rule removes parts after a day", file=sys.stderr)
        raise
    receipt = dict(sha256=export["sha256"], size=size, updated=export["updated"], mode="multipart",
                   part_size=PART, parts=len(digests), part_sha256=digests)
    try:
        result = client.complete_multipart_upload(**target, UploadId=upload, MultipartUpload=dict(Parts=listed))
        version = result.get("VersionId")
        # A reply that does not prove this exact object counts as no reply.
        check(isinstance(version, str) and 0 < len(version) <= ID and version != "null"
              and result.get("ChecksumSHA256") == composite(digests))
    except Exception:
        # The object may exist, so never abort or resend. Only the operator's readback of the
        # composite checksum can settle it. The upload ID is kept as evidence.
        raise Stop("archive_unconfirmed", "multipart completion unconfirmed", dict(receipt, upload_id=upload)) from None
    return dict(receipt, version=version)


def writer(session):
    from botocore.config import Config

    # A timeout may follow a committed version. Redirects can bypass retry limits.
    client = session.client("s3", config=Config(retries={"total_max_attempts": 1}))
    sent = False

    def first(**kwargs):
        nonlocal sent
        if sent:
            raise RuntimeError("archive unconfirmed, refusing another send")
        sent = True

    # One commit per export: a single PUT or a single multipart completion.
    for operation in ("PutObject", "CompleteMultipartUpload"):
        client.meta.events.register_first("before-send.s3." + operation, first)
    return client


def produce(cfg):
    run = subprocess.run(["runuser", "-u", "millwright", "--", "env", "PATH=/usr/local/bin:/usr/bin:/bin",
                          "/usr/bin/python3", "-IB", str(BASE / "produce.py"), cfg["recipient"], cfg["controller"]],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    sys.stderr.buffer.write(run.stderr)
    sys.stderr.flush()
    last = (run.stderr.strip().splitlines() or [b""])[-1].strip()
    if run.returncode and last in STOPS:
        raise Stop(STOPS[last], "producer stopped")
    run.check_returncode()
    return json.loads(run.stdout)


def save(path, value):
    with tempfile.NamedTemporaryFile(dir=BASE, delete=False) as f:
        f.write(json.dumps(value).encode())
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def upload(uid):
    import boto3
    cfg = json.loads((BASE / "config.json").read_bytes())
    session = boto3.Session(region_name=cfg["region"])
    check(session.get_credentials().method == "iam-role")
    client = writer(session)
    try:
        result = send(client, cfg, produce(cfg), LOCAL, uid)
    except Stop as stop:
        save(FAILURE, dict(reason=stop.reason, **({"pending": stop.pending} if stop.pending else {})))
        raise
    save(LAST, result)


def report(result):
    if result != "success":
        # A failed run can only name its stop. The operator still reads the bucket.
        if FAILURE.is_file() and not FAILURE.is_symlink():
            print(FAILURE.read_text())
            raise SystemExit(1)
        check(False)
    print(LAST.read_text())


def main(mode, *args):
    os.umask(0o077)
    # A reviewed replacement checks the new program against everything else installed.
    check(not args or (mode == "status" and len(args) == 2 and args[0] == "--replacing"
                       and re.fullmatch("[0-9a-f]{64}", args[1])))
    replacing = args[1] if args else None
    if mode == "upload":
        FAILURE.unlink(missing_ok=True)
    uid = pwd.getpwnam("millwright").pw_uid
    check(os.geteuid() == 0 and uid and os.path.ismount(LOCAL.parent) and LOCAL.parent.stat().st_uid == 0
          and not LOCAL.parent.stat().st_mode & 0o022 and LOCAL.parent.resolve() == LOCAL.parent)
    if mode == "apply" and not LOCAL.exists():
        LOCAL.mkdir(mode=0o700)
        os.chown(LOCAL, uid, -1)
    check(LOCAL.is_dir() and not LOCAL.is_symlink() and LOCAL.stat().st_uid == uid and not LOCAL.stat().st_mode & 0o077)
    if mode == "upload":
        upload(uid)
        return
    check(mode in ("apply", "status"))
    stage = Path(__file__).parent
    cfg = json.loads((stage / "config.json").read_bytes())
    check(owner("/usr/local/bin/millwright", "status")["result"]["instance"]["uuid"] == cfg["controller"])
    # Do not replace an unrelated unit or silently redirect custody.
    units = Path("/etc/systemd/system")
    files = {BASE / name: (stage / name).read_bytes() for name in ("config.json", "produce.py", "upload.py")}
    files[units / (UNIT + ".service")] = SERVICE.format(uid=uid).encode()
    files[units / (UNIT + ".timer")] = TIMER.encode()
    if mode == "apply":
        import boto3
        check(boto3.Session().get_credentials().method == "iam-role")
        if not BASE.exists():
            BASE.mkdir()
            BASE.chmod(0o755)
    check(BASE.resolve() == BASE and BASE.stat().st_uid == 0 and not BASE.stat().st_mode & 0o022)
    for target, data in files.items():
        check(not target.is_symlink())
        if mode == "apply" and not target.exists():
            with target.open("xb") as f:
                f.write(data)
                os.fchmod(f.fileno(), 0o644)
        check(target.stat().st_uid == 0 and not target.stat().st_mode & 0o022)
        if replacing and target == BASE / "upload.py":
            check(hashlib.sha256(target.read_bytes()).hexdigest() == replacing)
        else:
            check(target.read_bytes() == data)
    timer = UNIT + ".timer"
    if mode == "apply":
        unit("daemon-reload")
        if not LAST.exists():
            unit("start", UNIT + ".service")
        unit("enable", "--now", timer)
    check(unit("is-enabled", timer) == "enabled" and unit("is-active", timer) == "active")
    if cfg["local"]:
        controller = ["runuser", "-u", "millwright", "--", "env", f"XDG_RUNTIME_DIR=/run/user/{uid}",
                      "systemctl", "--user"]
        local = "millwright-backup.timer"
        if mode == "apply":
            subprocess.run([*controller, "disable", "--now", local], check=True, stdout=subprocess.DEVNULL)
        check(subprocess.run([*controller, "is-enabled", local], capture_output=True).stdout.strip() == b"disabled")
    report(unit("show", UNIT + ".service", "-p", "Result", "--value"))


if __name__ == "__main__":
    main(*sys.argv[1:])
