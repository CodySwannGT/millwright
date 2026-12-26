"""Optional Linux KVM adapter for a dedicated offline verifier. No host Docker calls."""
import base64
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import selectors
import stat
import subprocess
import tempfile
import time
import uuid

import delivery_checks as checks
from core import Error, canonical, digest, require, uid

KIT = Path("/opt/millwright/firecracker")
FILES = ("firecracker", "vmlinux", "initrd", "root.tar", "modules")
GUEST = ("execution_guest.py", "core.py", "delivery_checks.py", "delivery_inputs.py", "quality_assets.py")
ROOT = Path(__file__).resolve().parent
MAX_INPUT = 128 << 20


def host():
    """Readiness only. Qualification also seals content and executes a probe."""
    require(platform.system() == "Linux" and os.geteuid() != 0, "dedicated_linux_user_required")
    kvm = Path("/dev/kvm")
    require(kvm.exists() and stat.S_ISCHR(kvm.lstat().st_mode)
            and os.access(kvm, os.R_OK | os.W_OK), "kvm_required")
    for directory in (*KIT.parents, KIT):
        st = directory.lstat()
        require(stat.S_ISDIR(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022, "unsafe_kit")
    files = {}
    for name in FILES:
        path = KIT / name
        st = path.lstat()
        require(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o6022
                and st.st_nlink == 1 and 0 < st.st_size <= 2**31 and os.access(path, os.R_OK), "unsafe_kit")
        files[name] = [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
    require(os.access(KIT / "firecracker", os.X_OK), "unsafe_kit")
    return digest([files, os.geteuid(), platform.machine(), platform.release(),
                   Path("/proc/sys/kernel/random/boot_id").read_text()])


def seal():
    key = host()
    files = {}
    for name in FILES:
        with (KIT / name).open("rb") as f:
            files[name] = hashlib.file_digest(f, "sha256").hexdigest()
    require(host() == key, "kit_changed")
    return dict(host=key, files=files)


def boot():
    """Append the installed guest entry point to a Linux initramfs as a newc member."""
    buf = bytearray((KIT / "initrd").read_bytes())

    def append(name, data, mode):
        buf.extend(bytes(-len(buf) % 4))
        fields = [1, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(name) + 1, 0]
        buf.extend(b"070701" + b"".join(b"%08x" % k for k in fields) + name + b"\0")
        buf.extend(bytes(-len(buf) % 4))
        buf.extend(data)

    append(b"mw-init", (ROOT / "execution_boot.sh").read_bytes(), stat.S_IFREG | 0o755)
    append(b"TRAILER!!!", b"", 0)
    buf.extend(bytes(-len(buf) % 512))
    return buf


def command(directory, deadline):
    """Bound the serial stream, reap the VMM on every path and never retry implicitly."""
    with subprocess.Popen(
        [KIT / "firecracker", "--no-api", "--config-file", "vm.json"],
        cwd=directory, env={"PATH": "/usr/bin:/bin"}, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, close_fds=True,
    ) as child:
        try:
            output = bytearray()
            with selectors.DefaultSelector() as io:
                io.register(child.stdout, selectors.EVENT_READ)
                while True:
                    require(deadline > time.monotonic() and io.select(max(0, deadline-time.monotonic())),
                            "executor_unavailable", "guest timeout")
                    block = os.read(child.stdout.fileno(), 65536)
                    if not block:
                        break
                    output.extend(block)
                    require(len(output) <= 3 << 20, "excess_output")
            require(child.wait(timeout=max(0, deadline-time.monotonic())) == 0, "executor_unavailable")
            return bytes(output)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()


def decode(raw, request):
    rows = [b[9:] for b in raw.splitlines() if b.startswith(b"MW_GUEST ")]
    require(len(rows) == 1 and raw.count(b"MW_GUEST ") == 1, "unconfirmed_guest")
    data = base64.b64decode(rows[0], validate=True)
    r = json.loads(data)
    require(isinstance(r, dict) and canonical(r).encode() == data and
            set(r) - {"stderr"} == {"request", "image", "rc", "boot", "daemon", "output", "clean"}
            and r["request"] == digest(request) and r["image"] == checks.PYTHON
            and r["clean"] is True and type(r["rc"]) is int and 0 <= r["rc"] <= 255
            and isinstance(r["output"], str) and len(r["output"].encode()) <= 1 << 20,
            "unconfirmed_guest")
    if "stderr" in r:
        meta = r["stderr"]
        require(request.get("stdin") and isinstance(meta, dict) and set(meta) == {"bytes", "sha256"}
                and type(meta["bytes"]) is int and 0 < meta["bytes"] <= 1 << 20
                and isinstance(meta["sha256"], str) and re.fullmatch("[a-f0-9]{64}", meta["sha256"]),
                "unconfirmed_guest")
    for k in ("boot", "daemon"):
        require(isinstance(r[k], str) and str(uuid.UUID(r[k], version=4)) == r[k], "unconfirmed_guest")
    require(r["boot"] != r["daemon"], "unconfirmed_guest")
    return r.pop("rc"), r.pop("output"), r


def launch(kit, artifact, policy, argv, cwd, stdin, deadline, *, guard=None):
    require(checks.image(policy) == checks.PYTHON and len(stdin) <= 1 << 20, "unsupported_guest")
    try:
        require(host() == kit["host"], "executor_unavailable", "requalify this machine")
        require(artifact.stat().st_size <= MAX_INPUT, "artifact_size")
        source = artifact.read_bytes()
        request = dict(nonce=uid(), artifact=digest(source), argv=argv, cwd=cwd,
                       stdin=base64.b64encode(stdin).decode(),
                       policy={k: policy[k] for k in ("timeout", "check_memory_mib", "check_scratch_mib",
                                                     "check_scratch_exec") if k in policy})
        payload = {name: (0o444, (ROOT / name).read_bytes()) for name in GUEST}
        payload.update({"artifact.tar": (0o444, source), "request.json": (0o444, canonical(request).encode())})
        with tempfile.TemporaryDirectory(prefix="mw-guest-") as temp:
            private = Path(temp)
            (private / "request.tar").write_bytes(checks.tar(payload))
            (private / "initrd").write_bytes(boot())
            config = {
                "boot-source": {"kernel_image_path": str(KIT / "vmlinux"),
                                "initrd_path": str(private / "initrd"),
                                "boot_args": "console=ttyS0 reboot=k panic=1 rdinit=/mw-init loglevel=1"},
                "machine-config": {"vcpu_count": 1, "mem_size_mib": 1536},
                "drives": [dict(drive_id=name, path_on_host=str(path), is_read_only=True, is_root_device=False)
                           for name, path in (("image", KIT / "root.tar"), ("modules", KIT / "modules"),
                                             ("request", private / "request.tar"))],
            }
            (private / "vm.json").write_text(canonical(config))
            if guard:
                guard(request["artifact"])
            require(host() == kit["host"] and time.monotonic() < deadline, "executor_unavailable")
            result = decode(command(private, deadline), request)
        require(not private.exists() and host() == kit["host"] and time.monotonic() < deadline,
                "executor_unavailable")
        return result
    except (OSError, ValueError, subprocess.SubprocessError, RecursionError) as exc:
        raise Error("executor_unavailable", "guest failed or returned invalid evidence") from exc
