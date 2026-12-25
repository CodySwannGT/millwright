"""Trusted PID 1 in a disposable Firecracker guest. No controller or credentials."""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def check(ok):
    if not ok:
        raise RuntimeError("guest check failed")


def main():
    check(os.getpid() == 1 and os.getuid() == 0 and Path("/input/request.json").is_file())
    sys.path.insert(0, "/input")
    import delivery_checks as checks
    from core import canonical, digest

    def call(*args):
        return subprocess.check_output(args, timeout=25, stderr=subprocess.DEVNULL).decode().strip()

    request = json.loads(Path("/input/request.json").read_bytes())
    artifact = Path("/input/artifact.tar")
    check(digest(artifact.read_bytes()) == request["artifact"])
    check(os.listdir("/sys/class/net") == ["lo"])
    call("ip", "link", "set", "lo", "up")
    os.umask(0o077)
    Path("/tmp").chmod(0o1777)
    if not Path("/lib/modules").exists():
        Path("/lib/modules").symlink_to("/usr/lib/modules")
    for mod in ("overlay", "bridge", "veth"):
        call("modprobe", mod)
    Path("/etc/docker").mkdir(exist_ok=True, parents=True)
    Path("/etc/docker/daemon.json").write_text('{"features":{"containerd-snapshotter":true}}')
    Path("/var/lib/containerd").mkdir(exist_ok=True, parents=True)
    if not Path("/var/run").exists():
        Path("/var/run").symlink_to("/run")
    if not Path("/dev/stdin").exists():
        Path("/dev/stdin").symlink_to("/proc/self/fd/0")
    os.environ.update(DOCKER_HOST="unix:///run/docker.sock", HOME="/root")
    daemon = subprocess.Popen(
        ["dockerd", "--bridge=none", "--ip-forward=false", "--ip-masq=false",
         "--iptables=false", "--ip6tables=false"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(100):
        if Path("/run/docker.sock").is_socket():
            try:
                identity = call("docker", "info", "--format", "{{.ID}}")
                break
            except subprocess.CalledProcessError:
                pass
        check(daemon.poll() is None)
        time.sleep(.1)
    else:
        raise RuntimeError("daemon unavailable")

    def empty():
        check(not call("docker", "ps", "-aq"))
        check(not call("docker", "volume", "ls", "-q"))
        check(not call("docker", "network", "ls", "--filter", "type=custom", "-q"))

    empty()
    check(not call("docker", "image", "ls", "-aq"))
    call("docker", "load", "-q", "-i", "/python.tar")
    refs = call("docker", "image", "inspect", "--format", "{{json .RepoDigests}}", checks.PYTHON)
    check(checks.PYTHON in json.loads(refs))
    name = "mw-" + request["nonce"]
    stdin = base64.b64decode(request["stdin"], validate=True)
    diagnostics = {} if stdin else None
    try:
        rc, output = checks.launch(artifact, request["policy"], request["argv"], request["cwd"],
                                   name=name, stdin=stdin, diagnostics=diagnostics)
    finally:
        checks.remove(name)
    empty()
    check(os.listdir("/sys/class/net") == ["lo"])
    daemon.terminate()
    check(daemon.wait(timeout=10) == 0)
    receipt = dict(request=digest(request), boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                   daemon=identity, image=checks.PYTHON, clean=True, rc=rc, output=output)
    if diagnostics:
        receipt["stderr"] = diagnostics
    print("MW_GUEST " + base64.b64encode(canonical(receipt).encode()).decode(), flush=True)


if __name__ == "__main__":
    if os.getpid() != 1 or not Path("/input/request.json").is_file():
        raise SystemExit("guest only")
    try:
        main()
    finally:
        os.execv("/sbin/poweroff", ["poweroff", "-f"])
