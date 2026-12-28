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


def owner(*args):
    return json.loads(subprocess.check_output(["runuser", "-u", "millwright", "--", "env", "PATH=/usr/local/bin:/usr/bin:/bin", *args]))


def unit(*args):
    return subprocess.check_output(["systemctl", *args], text=True).strip()


def send(client, config, export, directory, uid):
    """Never follow a worker-supplied link or read a file under a different owner."""
    path = Path(export["output"])
    check(path.parent == directory and re.fullmatch(r"mw-[0-9a-f]{32}\.age", path.name))
    check(export["recipient"] == config["recipient"] and 0 < export["bytes"] <= 5 * 1024**3)
    checksum = base64.b64encode(bytes.fromhex(export["sha256"])).decode()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        meta = os.fstat(stream.fileno())
        check(stat.S_ISREG(meta.st_mode) and meta.st_uid == uid and not meta.st_mode & 0o077
              and meta.st_nlink == 1 and meta.st_size == export["bytes"])
        check(stream.read(22) == b"age-encryption.org/v1\n")
        stream.seek(0)
        check(hashlib.file_digest(stream, "sha256").hexdigest() == export["sha256"])
        stream.seek(0)
        result = client.put_object(Bucket=config["bucket"], Key=config["key"], ExpectedBucketOwner=config["account"],
                                   Body=stream, ChecksumSHA256=checksum, ServerSideEncryption="AES256",
                                   Metadata={"controller": config["controller"], "recipient": config["recipient"]})
    version = result.get("VersionId")
    check(version and version != "null" and result.get("ChecksumSHA256") == checksum)
    return dict(version=version, sha256=export["sha256"], size=export["bytes"], updated=export["updated"])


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

    client.meta.events.register_first("before-send.s3.PutObject", first)
    return client


def upload(uid):
    import boto3
    cfg = json.loads((BASE / "config.json").read_bytes())
    session = boto3.Session(region_name=cfg["region"])
    check(session.get_credentials().method == "iam-role")
    client = writer(session)
    export = owner("/usr/bin/python3", "-IB", str(BASE / "produce.py"), cfg["recipient"], cfg["controller"])
    result = send(client, cfg, export, LOCAL, uid)
    with tempfile.NamedTemporaryFile(dir=BASE, delete=False) as f:
        f.write(json.dumps(result).encode())
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, LAST)


def main(mode):
    os.umask(0o077)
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
        check(target.stat().st_uid == 0 and not target.stat().st_mode & 0o022 and target.read_bytes() == data)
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
    check(unit("show", UNIT + ".service", "-p", "Result", "--value") == "success")
    print(LAST.read_text())


if __name__ == "__main__":
    main(sys.argv[1])
