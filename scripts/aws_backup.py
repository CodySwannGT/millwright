"""Run as the unprivileged controller owner for local and off-host application exports."""

import fcntl
import hashlib
import json
import os
import stat
from pathlib import Path
import re
import subprocess
import sys
import uuid


def call(*args):
    output = subprocess.check_output(["millwright", *args])
    return json.loads(output)["result"]


# Only hex-encoded storage plans are substituted.
STAGING = None
MANAGED = re.compile(r"mw-[0-9a-f]{32}\.age")


def bound(limit):
    return limit + (limit + 49) // 50 + (16 << 20)


def check_volume(path, device, inode, filesystem, need):
    s = path.lstat()
    if (path.resolve() != path or not stat.S_ISDIR(s.st_mode) or s.st_uid != os.getuid()
            or stat.S_IMODE(s.st_mode) != 0o700 or s.st_dev != device or s.st_ino != inode):
        raise SystemExit("approved backup volume changed")
    usage = os.statvfs(path)
    if getattr(usage, "f_fsid", None) != filesystem:
        raise SystemExit("approved backup filesystem changed")
    if usage.f_bavail * usage.f_frsize < need:
        raise SystemExit("insufficient backup capacity")


def check_storage(probe=False, done=False):
    returning = probe and len(sys.argv) == 5
    policy = json.loads(sys.argv[4]) if returning else STAGING
    if policy is None:
        if returning:
            raise SystemExit("missing prior storage plan")
        return
    scratch = policy["scratch"]
    folder = Path(scratch["directory"])
    limit = scratch["limit"]
    data = policy["data_device"]
    material = policy["material"]
    if not done:
        if not returning and not {"backup.staged", "backup.receipt"} <= call("--help")["operations"].keys():
            raise SystemExit("staged backup unavailable")
        db = (directory.parent / "home/state.db").lstat()
        if not stat.S_ISREG(db.st_mode) or db.st_dev != data or not 0 < db.st_size <= min(material, limit):
            raise SystemExit("recalculate backup bounds")
    check_volume(directory, data, policy["output_inode"], policy["data_filesystem"],
                 policy["data_reserve"] + (0 if done else material + bound(limit) + (limit if returning else 0)))
    if returning:
        return
    check_volume(folder, scratch["device"], scratch["inode"], STAGING["scratch_filesystem"],
                 scratch["reserve"] + (0 if done else limit))
    if probe:
        fd = os.open(folder, os.O_RDWR | os.O_TMPFILE | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            meta = os.fstat(fd)
            if meta.st_nlink or meta.st_dev != scratch["device"]:
                raise SystemExit("anonymous file unavailable")
            os.posix_fallocate(fd, 0, 4096)
        finally:
            os.close(fd)


def encode(v):
    return json.dumps(v, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def save_request(path, payload):
    with path.open("xb") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
        identity = os.fstat(f.fileno())
    sync_directory()
    return identity


def sync_directory():
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def request_body(key):
    material = dict(limit=STAGING["material"], reserve=STAGING["data_reserve"] + bound(STAGING["scratch"]["limit"]))
    return dict(schema=1, op="backup.staged", request="archive-" + key, target=sys.argv[2],
                args=dict(output=str(directory / ("mw-" + key + ".age")), recipient=sys.argv[1],
                          scratch=STAGING["scratch"], material=material))


def readback(body):
    # Resolve the original request without replaying it.
    query = dict(schema=1, op="backup.receipt", target=body["target"],
                 args={k: body[k] for k in ("op", "request", "args")})
    reply = json.loads(subprocess.check_output(["millwright", "rpc"], input=encode(query)))
    if reply["ok"] is not True or reply["instance"] != body["target"] or reply["target"] != query["op"]:
        raise SystemExit("unconfirmed staged export")
    result = reply["result"]
    scratch = body["args"]["scratch"]
    proof = result["scratch"]
    material = body["args"]["material"]
    used = result["material"]
    if (proof["plan"] != hashlib.sha256(encode(scratch)).hexdigest()
            or type(proof["bytes"]) is not int or not 0 < proof["bytes"] <= scratch["limit"]
            or used["plan"] != hashlib.sha256(encode(material)).hexdigest()
            or type(used["bytes"]) is not int or not 0 < used["bytes"] <= material["limit"]
            or result["recipient"] != sys.argv[1] or type(result["updated"]) is not int
            or type(result["bytes"]) is not int or not 0 < result["bytes"] <= bound(scratch["limit"])
            or result["output"] != body["args"]["output"]):
        raise SystemExit("invalid staged export")
    return result


def capture():
    if STAGING is None:
        return call("backup", "--recipient", sys.argv[1], "--output", str(target)), None
    body = request_body(unique)
    saved = save_request(pending, encode(body))
    process = subprocess.run(["millwright", "rpc"], input=encode(body), stdout=subprocess.PIPE)
    try:
        reply = json.loads(process.stdout)
    except ValueError:
        reply = None
    # Only pre-publication refusals without an output can clear the marker.
    refused = {"MATERIAL_LIMIT", "MATERIAL_CAPACITY", "MATERIAL_CHANGED", "SCRATCH_CAPACITY",
               "SCRATCH_LIMIT", "SCRATCH_CHANGED", "SCRATCH_UNAVAILABLE", "SNAPSHOT_CHANGED"}
    if (isinstance(reply, dict) and reply.get("ok") is False and reply.get("instance") == body["target"]
            and reply.get("request") == body["request"] and reply.get("target") == body["op"]
            and reply.get("reason") in refused and not os.path.lexists(target)):
        release(saved)
        raise SystemExit("staged export refused before publication " + body["request"] + " " + reply["reason"])
    receipt = readback(body)
    if reply is not None and (reply["ok"] is not True or reply["instance"] != body["target"]
                              or reply["request"] != body["request"] or reply["target"] != body["op"]
                              or encode(reply["result"]) != encode(receipt)):
        raise SystemExit("conflicting staged export reply")
    check_storage(done=True)
    return receipt, saved


def identity(meta):
    if (stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid() and meta.st_nlink == 1
            and meta.st_mode & stat.S_IRUSR and not meta.st_mode & 0o077):
        return meta.st_dev, meta.st_ino, meta.st_ctime_ns, meta.st_size


def current(path):
    try:
        return identity(path.lstat())
    except FileNotFoundError:
        return None


def verified(path, record):
    before = current(path)
    if (not before or record.get("output") != str(path) or type(record.get("bytes")) is not int
            or before[-1] != record["bytes"]):
        return None
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if (identity(os.fstat(stream.fileno())) == before
                and hashlib.file_digest(stream, "sha256").hexdigest() == record["sha256"]
                and current(path) == before):
            return before


def release(saved):
    if not identity(saved) or current(pending) != identity(saved):
        raise SystemExit("pending export changed")
    pending.unlink()
    sync_directory()


def reconcile():
    # Reconstruct the request locally. Never dispatch marker data.
    check_volume(directory, STAGING["data_device"], STAGING["output_inode"], STAGING["data_filesystem"], 0)
    with os.fdopen(os.open(pending, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        saved = os.fstat(stream.fileno())
        if not identity(saved) or not 0 < saved.st_size < 8192:
            raise SystemExit("invalid pending export")
        raw = stream.read(8192)
    request = json.loads(raw)["request"]
    if not re.fullmatch(r"archive-[0-9a-f]{32}", request):
        raise SystemExit("invalid pending export")
    body = request_body(request[8:])
    if raw != encode(body) or current(pending) != identity(saved):
        raise SystemExit("pending export changed")
    record = readback(body)
    if not verified(Path(body["args"]["output"]), record) or current(pending) != identity(saved):
        raise SystemExit("unverified pending export")
    if inspect:
        print(json.dumps(dict(request=request, receipt=record, state="confirmed_local")))
        raise SystemExit()
    # The marker precedes handoff to the uploader. Keep the verified local copy.
    release(saved)
    print("confirmed prior local export " + request, file=sys.stderr)


def records():
    rows = call("list", "--kind", "backup")
    if not isinstance(rows, list):
        raise ValueError("unreadable history")
    copies = {}
    for item in rows:
        if not isinstance(item, dict) or not isinstance(item.get("output"), str) or type(item.get("updated")) is not int:
            raise ValueError("incomplete history")
        path = Path(item["output"])
        if path.parent == directory and MANAGED.fullmatch(path.name) and os.path.lexists(path):
            copies[path] = item if path not in copies else None
    return copies


def classify(path, copies):
    if path not in copies:
        return "unmatched"
    item = copies[path]
    if item is None:
        return "ambiguous"
    if item["recipient"] != sys.argv[1]:
        return "other_recipient"
    return "matched" if verified(path, item) else "unverified"


os.umask(0o077)
probe = (len(sys.argv) == 4 or (len(sys.argv) == 5 and STAGING is None)) and sys.argv[3] == "--probe"
inspect = len(sys.argv) == 4 and sys.argv[3] == "--inspect-pending"
retention = STAGING is None and len(sys.argv) == 4 and sys.argv[3] == "--inspect-retention"
if len(sys.argv) not in (2, 3) and not (probe or inspect or retention):
    raise SystemExit("invalid producer arguments")
if len(sys.argv) >= 3 and call("status")["instance"]["uuid"] != sys.argv[2]:
    raise SystemExit("controller changed")
if STAGING is not None and len(sys.argv) < 3:
    raise SystemExit("staging needs a pinned controller")
directory = Path.home().parent / "backups"
if directory.is_symlink() or directory.stat().st_mode & 0o077:
    raise SystemExit("unsafe backup directory")
lock = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
pending = directory / ".pending-staged-export"
# A staged request may follow a confirmed local export. Counting every managed name here, before
# reconciling, keeps it from adding a sixth file; the pending record stays for --inspect-pending.
if STAGING is not None and not inspect:
    if sum(1 for name in os.listdir(lock) if MANAGED.fullmatch(name)) > 4:
        raise SystemExit("inspect backup retention before retry")
if os.path.lexists(pending):
    if probe or STAGING is None:
        raise SystemExit("reconcile the pending staged export before retry")
    reconcile()
if inspect:
    raise SystemExit("no pending staged export")
# Count orphans too. The fifth slot is for the next export.
if STAGING is None and len(sys.argv) >= 3:
    names = [n for n in os.listdir(lock) if MANAGED.fullmatch(n)]
    if retention:
        copies = records()
        files = {n: classify(directory / n, copies) for n in names}
        print(json.dumps(dict(blocked=len(names) > 4, files=files, upload="unknown")))
        raise SystemExit()
    if len(names) > 4:
        raise SystemExit("inspect backup retention before retry")
check_storage(probe)
if probe:
    print("ready")
    raise SystemExit()
unique = uuid.uuid4().hex
target = directory / ("mw-" + unique + ".age")
try:
    receipt, saved = capture()
except subprocess.CalledProcessError:
    raise SystemExit("backup unconfirmed, inspect local files and controller receipts before retry") from None


latest = verified(target, receipt)
if receipt.get("recipient") != sys.argv[1] or type(receipt.get("updated")) is not int or not latest:
    raise SystemExit("backup integrity failure")


# Keep the current export and three distinct verified predecessors.
def rotate():
    copies = records()
    if encode(copies.pop(target, None)) != encode(receipt):
        raise ValueError("unconfirmed current generation")
    if len(copies) >= 4:
        retained = {target: latest}
        for path, item in reversed(sorted(copies.items(), key=lambda pair: (pair[1] or {}).get("updated", 0))):
            # Preserve copies for other recipients.
            version = verified(path, item) if item and item.get("recipient") == receipt["recipient"] else None
            if not version:
                print("unverified local backup preserved for inspection", file=sys.stderr)
            elif len(retained) < 4:
                retained[path] = version
            elif (all(current(p) == v for p, v in retained.items()) and current(path) == version
                  and item["updated"] <= receipt["updated"]):
                path.unlink()


try:
    rotate()
except (OSError, ValueError, KeyError, subprocess.CalledProcessError):
    # A history failure must not suppress this verified upload.
    print("rotation stopped, older exports preserved for inspection", file=sys.stderr)
if current(target) != latest:
    raise SystemExit("backup changed during rotation")
if saved is not None:
    release(saved)
print(json.dumps({k: receipt[k] for k in ("output", "bytes", "sha256", "recipient", "updated")}))
